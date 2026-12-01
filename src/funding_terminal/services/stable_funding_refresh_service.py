from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.errors import JobAlreadyRunningError
from funding_terminal.domain.funding import FundingSymbol
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.stable_funding_repository import StableFundingRepository
from funding_terminal.services.funding_service import (
    FundingAnalyticsService,
    FundingCurrentService,
    FundingHistoryService,
)


class StableFundingRefreshService:
    """A requested refresh is a durable collector job, not a Web background task."""

    def __init__(
        self,
        repo: StableFundingRepository,
        registry: ExchangeAdapterRegistry,
        settings: Settings,
    ) -> None:
        self.repo, self.registry, self.settings = repo, registry, settings

    async def run_pending(self) -> None:
        try:
            async with self.repo.db.job_lock("stable-funding-refresh"):
                state = await self.repo.refresh_state()
                if state["status"] not in {"PENDING", "RUNNING"}:
                    return
                saved = state.get("checkpoint")
                checkpoint = dict(saved) if isinstance(saved, dict) else {}
                universe = await self.repo.universe()
                available = {instrument_id for instrument_id, spots in universe.spots if spots}
                symbols = tuple(
                    symbol
                    for symbol in universe.symbols
                    if symbol.futures_instrument_id in available
                )
                phase = checkpoint.get("phase", "current")
                if phase == "current":
                    await self._current(checkpoint, symbols)
                else:
                    await self._history(checkpoint, symbols)
        except JobAlreadyRunningError:
            return

    async def _current(
        self,
        checkpoint: dict[str, Any],
        symbols: tuple[FundingSymbol, ...],
    ) -> None:
        exchanges = (Exchange.BINANCE, Exchange.BYBIT)
        index = int(checkpoint.get("exchange_index", 0))
        if index < len(exchanges):
            exchange = exchanges[index]
            tracked = tuple(symbol for symbol in symbols if symbol.exchange == exchange)
            try:
                async with self.repo.db.job_lock("funding-current"):
                    updated = await FundingCurrentService(
                        self.registry.get(exchange),
                        FundingCurrentRepository(self.repo.db),
                    ).sync_current(tracked)
                    if updated < len(tracked):
                        raise ValueError(f"current snapshots missing: {len(tracked) - updated}")
                    checkpoint["current_updated"] = (
                        int(checkpoint.get("current_updated", 0)) + updated
                    )
                    checkpoint.setdefault("provider_failures", {}).pop(exchange.value, None)
            except JobAlreadyRunningError:
                return
            except Exception as exc:  # noqa: BLE001
                self._error(checkpoint, exchange, str(exc))
            checkpoint["exchange_index"] = index + 1
            await self.repo.save_refresh(checkpoint)
            return
        ids = tuple(
            symbol.futures_instrument_id
            for symbol in symbols
            if symbol.futures_instrument_id is not None
        )
        due = await self.repo.due_history_ids(ids)
        checkpoint.update(phase="history", history_ids=list(due), cursor=0, history_total=len(due))
        await self.repo.save_refresh(checkpoint)

    async def _history(
        self,
        checkpoint: dict[str, Any],
        symbols: tuple[FundingSymbol, ...],
    ) -> None:
        ids = checkpoint.get("history_ids", [])
        cursor = int(checkpoint.get("cursor", 0))
        tracked = {symbol.futures_instrument_id: symbol for symbol in symbols}
        db = self.repo.db
        events, current = FundingEventRepository(db), FundingCurrentRepository(db)
        sync = FundingSyncRepository(db)
        analytics = FundingAnalyticsService(events, current, FundingStatisticsRepository(db))
        try:
            async with db.job_lock("funding-history"):
                stop = min(cursor + self.settings.collector_history_batch_size, len(ids))
                # Background history sync may have caught up since this request was queued.
                due = set(await self.repo.due_history_ids(tuple(ids[cursor:stop])))
                for position in range(cursor, stop):
                    symbol = tracked.get(ids[position])
                    failures = checkpoint.get("provider_failures", {})
                    if (
                        ids[position] in due
                        and symbol is not None
                        and symbol.exchange.value not in failures
                    ):
                        try:
                            outcome = await FundingHistoryService(
                                self.registry.get(symbol.exchange),
                                events,
                                sync,
                                analytics,
                            ).sync_symbol(symbol, days=30, backfill=False)
                            for key, amount in (
                                ("inserted", outcome.events_inserted),
                                ("history_pages", outcome.pages_requested),
                                ("history_processed", 1),
                            ):
                                checkpoint[key] = int(checkpoint.get(key, 0)) + amount
                        except Exception as exc:  # noqa: BLE001
                            self._error(
                                checkpoint,
                                symbol.exchange,
                                f"{symbol.futures_symbol}: {exc}",
                            )
                            await sync.mark_error(
                                symbol.symbol_id,
                                str(exc),
                                exchange_id=symbol.exchange_id,
                                futures_instrument_id=symbol.futures_instrument_id,
                            )
                    checkpoint["cursor"] = position + 1
                    # Each completed instrument is a restart checkpoint; an interrupted
                    # in-flight sync safely repeats through the existing unique key.
                    await self.repo.save_refresh(checkpoint)
        except JobAlreadyRunningError:
            return
        if int(checkpoint.get("cursor", 0)) >= len(ids):
            checkpoint["phase"] = "done"
            await self.repo.save_refresh(
                checkpoint,
                status="PARTIAL" if checkpoint.get("errors") else "COMPLETED",
            )

    @staticmethod
    def _error(checkpoint: dict[str, Any], exchange: Exchange, message: str) -> None:
        checkpoint.setdefault("errors", []).append(f"{exchange.value}: {message}")
        failures = checkpoint.setdefault("provider_failures", {})
        failures[exchange.value] = datetime.now(UTC).isoformat()
