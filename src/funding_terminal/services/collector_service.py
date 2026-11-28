from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from time import perf_counter

import asyncpg

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.candidate_repository import FundingCandidateRepository
from funding_terminal.repositories.exchange_repository import (
    ExchangeInstrumentRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.symbol_repository import SymbolRepository
from funding_terminal.services.exchange_service import InstrumentSyncService, RouteGenerationService
from funding_terminal.services.funding_candidate_service import FundingCandidateDiscoveryService
from funding_terminal.services.funding_observer_service import FundingSettlementObservationService
from funding_terminal.services.funding_service import FundingAnalyticsService, FundingHistoryService
from funding_terminal.services.opportunity_service import OpportunityRankingService

logger = logging.getLogger(__name__)


class CollectorLeaseLost(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class JobOutcome:
    checkpoint: Mapping[str, object]
    errors: tuple[str, ...] = ()
    delay_seconds: int | None = None


type Job = Callable[[Mapping[str, object]], Awaitable[JobOutcome]]


class CollectorService:
    def __init__(
        self,
        db: Database,
        registry: ExchangeAdapterRegistry,
        settings: Settings,
        discovery: FundingCandidateDiscoveryService,
        observer: FundingSettlementObservationService,
        ranking: OpportunityRankingService,
    ) -> None:
        self._db = db
        self._registry = registry
        self._settings = settings
        self._discovery = discovery
        self._observer = observer
        self._ranking = ranking

    async def run(self, *, once: bool = False) -> None:
        while True:
            try:
                await self._run_locked(once=once)
                return
            except (CollectorLeaseLost, OSError, TimeoutError, asyncpg.PostgresConnectionError):
                if once:
                    raise
                logger.exception("collector lost its database lease; reconnecting")
                await asyncio.sleep(self._settings.collector_poll_seconds)

    async def _run_locked(self, *, once: bool) -> None:
        async with self._db.job_lock("collector") as lease:
            heartbeat = asyncio.create_task(self._keepalive())
            owner = asyncio.current_task()
            shutdown = asyncio.create_task(self._watch_shutdown(owner))
            operations: list[Callable[[], Awaitable[None]]] = [
                partial(self._run_job, "observer", self._settings.funding_observer_poll_seconds,
                        self._observe),
                partial(self._run_job, "metadata", self._settings.collector_metadata_seconds,
                        self._metadata),
                self._history_jobs,
                partial(self._run_job, "candidates", self._settings.collector_candidates_seconds,
                        self._candidates),
                partial(self._run_job, "ranking", self._settings.collector_ranking_seconds,
                        self._rank),
            ]
            workers: list[asyncio.Task[None]] = []
            try:
                if once:
                    results = await asyncio.gather(*(job() for job in operations),
                                                   return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException):
                            logger.error("collector scheduling error: %s", result)
                    return
                workers = [asyncio.create_task(self._poll(job)) for job in operations]
                while True:
                    if lease.is_closed():
                        raise CollectorLeaseLost("Collector lock connection closed.")
                    await asyncio.sleep(self._settings.collector_poll_seconds)
            except asyncio.CancelledError:
                logger.info("collector stopping; incomplete jobs will resume from checkpoints")
            finally:
                heartbeat.cancel()
                shutdown.cancel()
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(heartbeat, shutdown, *workers, return_exceptions=True)
                if not lease.is_closed():
                    await self._db.execute(
                        "UPDATE collector_jobs SET status='STOPPED' WHERE name='heartbeat'"
                    )

    async def _poll(self, operation: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                await operation()
            except Exception:  # noqa: BLE001
                logger.exception("collector scheduling operation failed")
            await asyncio.sleep(self._settings.collector_poll_seconds)

    async def _watch_shutdown(self, owner: asyncio.Task[object] | None) -> None:
        stop_file = self._settings.project_root / "runtime" / "collector.stop"
        while True:
            if await asyncio.to_thread(stop_file.exists):
                if owner is not None:
                    owner.cancel()
                return
            await asyncio.sleep(self._settings.collector_poll_seconds)

    async def _keepalive(self) -> None:
        while True:
            try:
                await self._heartbeat()
            except (OSError, TimeoutError, asyncpg.PostgresConnectionError):
                logger.warning("Collector heartbeat delayed by database connectivity.")
            await asyncio.sleep(self._settings.collector_poll_seconds)

    async def _history_jobs(self) -> None:
        await self._run_job("history", self._settings.collector_history_seconds, self._history)
        await self._run_job("backfill", self._settings.collector_history_seconds, self._backfill)

    async def _heartbeat(self) -> None:
        await self._db.execute(
            """
            INSERT INTO collector_jobs (name, status, last_success_at)
            VALUES ('heartbeat', 'RUNNING', NOW())
            ON CONFLICT (name) DO UPDATE SET status='RUNNING', last_success_at=NOW()
            """
        )

    async def _run_job(self, name: str, interval: int, job: Job) -> None:
        # The collector session lock owns scheduling; services own operation locks.
        await self._db.execute(
            "INSERT INTO collector_jobs (name) VALUES ($1) ON CONFLICT DO NOTHING", name
        )
        row = await self._db.fetchrow(
            "SELECT * FROM collector_jobs WHERE name=$1 AND next_run_at <= NOW()", name
        )
        if row is None:
            return
        checkpoint = json.loads(str(row["checkpoint"]))
        await self._db.execute(
            "UPDATE collector_jobs SET status='RUNNING', started_at=NOW() WHERE name=$1", name
        )
        started = perf_counter()
        try:
            outcome = await job(checkpoint)
        except Exception as exc:  # noqa: BLE001
            logger.exception("collector job failed: %s", name)
            outcome = JobOutcome(checkpoint, (str(exc),))
        await self._db.execute(
            """
            UPDATE collector_jobs SET status=$2, completed_at=NOW(),
                last_success_at=CASE WHEN $2='COMPLETED' THEN NOW() ELSE last_success_at END,
                next_run_at=NOW() + $3 * interval '1 second',
                duration_seconds=$4, error=$5, checkpoint=$6::jsonb
            WHERE name=$1
            """,
            name,
            "PARTIAL" if outcome.errors else "COMPLETED",
            outcome.delay_seconds if outcome.delay_seconds is not None else interval,
            perf_counter() - started,
            "; ".join(outcome.errors)[:2000] or None,
            json.dumps(dict(outcome.checkpoint)),
        )

    async def _metadata(self, _checkpoint: Mapping[str, object]) -> JobOutcome:
        async with self._db.job_lock("metadata"):
            instruments = ExchangeInstrumentRepository(self._db)
            routes = StrategyRouteRepository(self._db)
            symbols = SymbolRepository(self._db)
            result = await InstrumentSyncService(self._registry, instruments).sync_instruments()
            errors = tuple(
                f"{item.exchange.value}: {item.error}" for item in result.results if item.error
            )
            if errors:
                return JobOutcome({}, errors)
            await symbols.upsert_discovered_assets(await instruments.list_discovered_base_assets())
            generated = await RouteGenerationService(instruments, routes).generate_routes()
            persisted = await routes.list_routes(eligible_only=True)
            await symbols.update_route_eligibility(tuple({route.base_asset for route in persisted}))
            return JobOutcome({"routes": len(persisted), "generated": generated.total_routes})

    async def _observe(self, _checkpoint: Mapping[str, object]) -> JobOutcome:
        result = await self._observer.run_once()
        errors = (f"realized_failed={result.realized_failed}",) if result.realized_failed else ()
        return JobOutcome(
            {
                "captured": result.promised_captured,
                "confirmed": result.realized_confirmed,
                "missed": result.promised_missed,
            },
            errors,
        )

    async def _history(self, _checkpoint: Mapping[str, object]) -> JobOutcome:
        async with self._db.job_lock("funding-history"):
            rows = await self._db.fetch(
                """
                SELECT ei.id FROM exchange_instruments ei
                JOIN strategy_routes sr ON sr.futures_instrument_id=ei.id
                LEFT JOIN funding_sync_state ss ON ss.futures_instrument_id=ei.id
                LEFT JOIN funding_statistics st ON st.futures_instrument_id=ei.id
                    AND st.window_days=14
                JOIN symbols s ON s.id=sr.symbol_id
                WHERE sr.route_status='ACTIVE' AND sr.route_eligible AND s.enabled
                  AND (ss.history_synced_at IS NULL OR (
                    COALESCE(st.last_event_at, 'epoch'::timestamptz)
                        + COALESCE(st.funding_interval_hours, 1) * interval '1 hour'
                        + interval '30 seconds' <= NOW()
                    AND ss.history_synced_at < NOW() - interval '10 minutes'))
                GROUP BY ei.id, ss.history_synced_at, ss.last_error_at
                ORDER BY COALESCE(ss.last_error_at, ss.history_synced_at, 'epoch')
                LIMIT $1
                """,
                self._settings.collector_history_batch_size,
            )
            return await self._sync_ids({int(row["id"]) for row in rows}, backfill=False)

    async def _backfill(self, checkpoint: Mapping[str, object]) -> JobOutcome:
        async with self._db.job_lock("funding-history"):
            cursor = int(str(checkpoint.get("cursor", 0)))
            rows = await self._db.fetch(
                """
                SELECT DISTINCT futures_instrument_id AS id FROM strategy_routes sr
                JOIN symbols s ON s.id=sr.symbol_id
                WHERE sr.route_status='ACTIVE' AND sr.route_eligible AND s.enabled
                    AND sr.futures_instrument_id > $1
                ORDER BY id LIMIT $2
                """,
                cursor,
                self._settings.collector_history_batch_size,
            )
            if not rows:
                return JobOutcome(
                    {"cursor": 0, "cycle_completed_at": datetime.now(UTC).isoformat()},
                    delay_seconds=86400,
                )
            outcome = await self._sync_ids({int(row["id"]) for row in rows}, backfill=True)
            return JobOutcome(
                {**outcome.checkpoint, "cursor": max(int(row["id"]) for row in rows)},
                outcome.errors,
            )

    async def _sync_ids(self, ids: set[int], *, backfill: bool) -> JobOutcome:
        state = FundingSyncRepository(self._db)
        events = FundingEventRepository(self._db)
        analytics = FundingAnalyticsService(
            events, FundingCurrentRepository(self._db), FundingStatisticsRepository(self._db)
        )
        tracked = await state.list_enabled_eligible_symbols()
        errors: list[str] = []
        inserted = 0
        processed = 0
        for symbol in tracked:
            if symbol.futures_instrument_id not in ids:
                continue
            try:
                result = await FundingHistoryService(
                    self._registry.get(symbol.exchange), events, state, analytics
                ).sync_symbol(symbol, days=30, backfill=backfill)
                inserted += result.events_inserted
                processed += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{symbol.exchange.value}:{symbol.futures_symbol}: {exc}")
                await state.mark_error(
                    symbol.symbol_id,
                    str(exc),
                    exchange_id=symbol.exchange_id,
                    futures_instrument_id=symbol.futures_instrument_id,
                )
        return JobOutcome({"processed": processed, "inserted": inserted}, tuple(errors))

    async def _candidates(self, _checkpoint: Mapping[str, object]) -> JobOutcome:
        async with self._db.job_lock("candidates"):
            assets = tuple(
                asset for _, asset in await SymbolRepository(self._db).list_canonical_assets()
            )
            routes = await StrategyRouteRepository(self._db).list_routes(eligible_only=True)
            candidates, evaluations = await self._discovery.evaluate_candidates(
                await SettingsRepository(self._db).get(),
                base_assets=assets,
                routes=routes,
                evaluated_at=datetime.now(UTC),
            )
            repo = FundingCandidateRepository(self._db)
            async with self._db.transaction() as connection:
                # Both publications use one transaction-bound connection.
                repo = FundingCandidateRepository(connection)
                await repo.upsert_venue_evaluations(evaluations)
                await repo.upsert_candidates(candidates)
            return JobOutcome({"assets": len(candidates), "venues": len(evaluations)})

    async def _rank(self, _checkpoint: Mapping[str, object]) -> JobOutcome:
        result = await self._ranking.refresh()
        errors = (f"ranking errors={result.error_count}",) if result.error_count else ()
        return JobOutcome(
            {"routes": result.routes_analyzed, "positive": result.opportunities_positive}, errors
        )
