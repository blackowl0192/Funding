from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.config import Settings
from funding_terminal.db.database import Database, optional_job_lock
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import FundingCurrent, format_rate_percent
from funding_terminal.domain.funding_observer import (
    FundingObserverRunResult,
    FundingObserverSummary,
    FundingSettlementObservation,
)
from funding_terminal.exchange.base import NormalizedFundingEvent
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingSettlementObservationRepository,
    FundingSyncRepository,
)
from funding_terminal.services.funding_service import MultiExchangeFundingSyncService


class FundingSettlementObservationService:
    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        sync_repo: FundingSyncRepository,
        current_repo: FundingCurrentRepository,
        observations: FundingSettlementObservationRepository,
        current_sync: MultiExchangeFundingSyncService,
        settings: Settings,
        *, db: Database | None = None,
    ) -> None:
        self._registry = registry
        self._sync_repo = sync_repo
        self._current_repo = current_repo
        self._observations = observations
        self._current_sync = current_sync
        self._settings = settings
        self._db = db

    async def capture_due_promised_funding(
        self,
        *,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
        now: datetime | None = None,
    ) -> tuple[int, int, int, int, int, tuple[FundingCurrent, ...]]:
        evaluated_at = _utc_now(now)
        tracked = await self._sync_repo.list_enabled_eligible_symbols(symbols, exchanges)
        current_updated = await self._current_sync.sync_funding_universe(
            symbols=symbols,
            exchanges=exchanges,
            current_only=True,
        )
        currents = await self._current_repo.list_for_symbols(tracked)
        pending_created = await self._observations.ensure_pending(currents)
        captured = await self._capture_promised(currents, evaluated_at)
        missed = await self._observations.mark_missed_promised(evaluated_at)
        return (
            len(tracked),
            current_updated.current_updated,
            pending_created,
            captured,
            missed,
            currents,
        )

    async def confirm_due_realized_funding(
        self,
        *,
        now: datetime | None = None,
    ) -> tuple[int, int, int]:
        evaluated_at = _utc_now(now)
        confirmed = 0
        not_found = 0
        failed = 0
        due = await self._observations.list_due_realized(evaluated_at)
        for observation in due:
            if observation.exchange is None or observation.futures_symbol is None:
                await self._observations.mark_realized_failed(
                    futures_instrument_id=observation.futures_instrument_id,
                    funding_time=observation.funding_time,
                    observed_at=evaluated_at,
                )
                failed += 1
                continue
            try:
                event = await self._realized_event(observation, evaluated_at)
            except Exception:  # noqa: BLE001
                await self._observations.mark_realized_failed(
                    futures_instrument_id=observation.futures_instrument_id,
                    funding_time=observation.funding_time,
                    observed_at=evaluated_at,
                )
                failed += 1
                continue
            if event is None:
                await self._observations.mark_realized_not_found(
                    futures_instrument_id=observation.futures_instrument_id,
                    funding_time=observation.funding_time,
                    observed_at=evaluated_at,
                )
                not_found += 1
                continue
            await self._observations.confirm_realized(
                futures_instrument_id=observation.futures_instrument_id,
                funding_time=observation.funding_time,
                realized_funding_rate=event.funding_rate,
                observed_at=evaluated_at,
            )
            confirmed += 1
        return confirmed, not_found, failed

    async def run_once(
        self,
        *,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
        now: datetime | None = None,
    ) -> FundingObserverRunResult:
        async with optional_job_lock(self._db, "observer"):
            return await self._run_once(symbols=symbols, exchanges=exchanges, now=now)

    async def _run_once(
        self, *, symbols: Sequence[str] | None, exchanges: Sequence[Exchange] | None,
        now: datetime | None,
    ) -> FundingObserverRunResult:
        (
            tracked,
            current_updated,
            pending_created,
            promised_captured,
            promised_missed,
            current_candidates,
        ) = await self.capture_due_promised_funding(
            symbols=symbols,
            exchanges=exchanges,
            now=now,
        )
        realized_confirmed, realized_not_found, realized_failed = (
            await self.confirm_due_realized_funding(now=now)
        )
        latest = await self._observations.list_recent(limit=20)
        return FundingObserverRunResult(
            tracked_instruments=tracked,
            current_updated=current_updated,
            pending_created=pending_created,
            promised_captured=promised_captured,
            promised_missed=promised_missed,
            realized_confirmed=realized_confirmed,
            realized_not_found=realized_not_found,
            realized_failed=realized_failed,
            current_candidates=current_candidates,
            latest_observations=latest,
        )

    async def status(
        self,
        *,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
    ) -> FundingObserverSummary:
        tracked = await self._sync_repo.list_enabled_eligible_symbols(symbols, exchanges)
        return await self._observations.summary(tracked_instruments=len(tracked))

    async def recent(
        self,
        *,
        limit: int = 50,
        futures_instrument_id: int | None = None,
    ) -> tuple[FundingSettlementObservation, ...]:
        return await self._observations.list_recent(
            limit=limit,
            futures_instrument_id=futures_instrument_id,
        )

    async def run_forever(
        self,
        *,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
        poll_seconds: int | None = None,
    ) -> None:
        interval = poll_seconds or self._settings.funding_observer_poll_seconds
        while True:
            await self.run_once(symbols=symbols, exchanges=exchanges)
            await asyncio.sleep(interval)

    async def _capture_promised(
        self,
        currents: Sequence[FundingCurrent],
        evaluated_at: datetime,
    ) -> int:
        captured = 0
        capture_before = timedelta(
            minutes=self._settings.promised_funding_capture_minutes_before
        )
        for current in currents:
            if (
                current.futures_instrument_id is None
                or current.next_funding_time is None
                or current.last_funding_rate is None
            ):
                continue
            funding_time = _utc_now(current.next_funding_time)
            if not (funding_time - capture_before <= evaluated_at < funding_time):
                continue
            did_capture = await self._observations.capture_promised(
                futures_instrument_id=current.futures_instrument_id,
                funding_time=funding_time,
                promised_funding_rate=current.last_funding_rate,
                observed_at=evaluated_at,
            )
            captured += int(did_capture)
        return captured

    async def _realized_event(
        self,
        observation: FundingSettlementObservation,
        evaluated_at: datetime,
    ) -> NormalizedFundingEvent | None:
        if observation.exchange is None or observation.futures_symbol is None:
            return None
        adapter = self._registry.get(observation.exchange)
        start = observation.funding_time - timedelta(minutes=1)
        end = min(evaluated_at, observation.funding_time + timedelta(minutes=1))
        events = await adapter.get_funding_history(
            observation.futures_symbol,
            start=start,
            end=end,
        )
        target = _utc_now(observation.funding_time)
        return next((event for event in events if _utc_now(event.funding_time) == target), None)


def format_observer_status_lines(summary: FundingObserverSummary) -> list[str]:
    return [
        f"tracked_instruments: {summary.tracked_instruments}",
        f"pending_promised: {summary.pending_promised}",
        f"captured_promised: {summary.captured_promised}",
        f"missed_promised: {summary.missed_promised}",
        f"pending_realized: {summary.pending_realized}",
        f"confirmed_realized: {summary.confirmed_realized}",
        f"last_observation: {summary.last_observation or 'never'}",
        f"next_due_settlement: {summary.next_due_settlement or 'none'}",
    ]


def format_observer_run_lines(result: FundingObserverRunResult) -> list[str]:
    lines = [
        f"tracked_instruments: {result.tracked_instruments}",
        f"current_updated: {result.current_updated}",
        f"pending_created: {result.pending_created}",
        f"promised_captured: {result.promised_captured}",
        f"promised_missed: {result.promised_missed}",
        f"realized_confirmed: {result.realized_confirmed}",
        f"realized_not_found: {result.realized_not_found}",
        f"realized_failed: {result.realized_failed}",
    ]
    lines.extend(format_current_candidate_lines(result.current_candidates))
    lines.extend(format_observation_lines(result.latest_observations))
    return lines


def format_current_candidate_lines(candidates: Sequence[FundingCurrent]) -> list[str]:
    lines = [
        "CURRENT PROMISED CANDIDATES",
        "EXCHANGE  SYMBOL      NEXT_FUNDING                 CURRENT_RATE",
    ]
    for item in candidates:
        lines.append(
            f"{item.exchange.value:<9} "
            f"{item.futures_symbol:<11} "
            f"{str(item.next_funding_time or '-'):<28} "
            f"{_rate(item.last_funding_rate)}"
        )
    return lines


def format_observation_lines(observations: Sequence[FundingSettlementObservation]) -> list[str]:
    lines = [
        "BASE  EXCHANGE  SYMBOL      FUNDING_TIME                 PROMISED    "
        "REALIZED    DIFF       STATUS"
    ]
    for item in observations:
        status = f"{item.promised_status.value}/{item.realized_status.value}"
        lines.append(
            f"{(item.base_asset or '-'):<5} "
            f"{(item.exchange.value if item.exchange else '-'):<9} "
            f"{(item.futures_symbol or '-'):<11} "
            f"{str(item.funding_time):<28} "
            f"{_rate(item.promised_funding_rate):<11} "
            f"{_rate(item.realized_funding_rate):<11} "
            f"{_rate(item.funding_difference):<10} "
            f"{status}"
        )
    return lines


def _rate(value: Decimal | None) -> str:
    return format_rate_percent(value) if value is not None else "-"


def _utc_now(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
