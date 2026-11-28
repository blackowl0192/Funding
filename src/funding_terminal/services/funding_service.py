from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

from funding_terminal.db.database import Database, optional_job_lock
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.errors import BinanceUnavailableError, FundingTerminalError
from funding_terminal.domain.funding import (
    WINDOW_DAYS,
    FundingCurrent,
    FundingEvent,
    FundingStatusSummary,
    FundingSymbol,
    FundingSyncError,
    FundingSyncResult,
    FundingTableRow,
    calculate_funding_statistics,
    decimal_or_none,
    format_money,
    format_rate_percent,
    format_ratio_percent,
    utc_from_millis,
)
from funding_terminal.exchange.base import (
    CurrentFundingSnapshot,
    ExchangeAdapter,
    NormalizedFundingEvent,
)
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository

logger = logging.getLogger(__name__)
BINANCE_FUNDING_LIMIT = 200
MAX_HISTORY_PAGES = 20
INCREMENTAL_OVERLAP_HOURS = 12


@dataclass(frozen=True, slots=True)
class FundingHistorySyncOutcome:
    symbol: FundingSymbol
    pages_requested: int
    events_received: int
    events_inserted: int
    events_existing: int
    statistics_updated: int


class FundingAnalyticsService:
    def __init__(
        self,
        events: FundingEventRepository,
        current: FundingCurrentRepository,
        statistics: FundingStatisticsRepository,
    ) -> None:
        self._events = events
        self._current = current
        self._statistics = statistics

    async def recalculate_symbol(
        self,
        symbol: FundingSymbol,
        *,
        now: datetime | None = None,
    ) -> int:
        calculated_at = _utc_now(now)
        start_at = calculated_at - timedelta(days=max(WINDOW_DAYS))
        if symbol.futures_instrument_id is None:
            events = await self._events.list_events(
                symbol.symbol_id,
                start_at=start_at,
                end_at=calculated_at,
            )
            current = await self._current.get(symbol.symbol_id)
        else:
            events = await self._events.list_events(
                symbol.symbol_id,
                futures_instrument_id=symbol.futures_instrument_id,
                start_at=start_at,
                end_at=calculated_at,
            )
            current = await self._current.get(
                symbol.symbol_id,
                futures_instrument_id=symbol.futures_instrument_id,
            )
        current_interval = current.funding_interval_hours if current else None
        snapshots = tuple(
            calculate_funding_statistics(
                events,
                symbol_id=symbol.symbol_id,
                window_days=window,
                now=calculated_at,
                current_interval_hours=current_interval,
                exchange=symbol.exchange,
                exchange_id=symbol.exchange_id,
                futures_instrument_id=symbol.futures_instrument_id,
            )
            for window in WINDOW_DAYS
        )
        return await self._statistics.upsert_many(snapshots)


class FundingHistoryService:
    def __init__(
        self,
        client: BinancePublicClient | ExchangeAdapter,
        events: FundingEventRepository,
        sync_state: FundingSyncRepository,
        analytics: FundingAnalyticsService,
    ) -> None:
        self._client = client
        self._events = events
        self._sync_state = sync_state
        self._analytics = analytics

    async def sync_symbol(
        self,
        symbol: FundingSymbol,
        *,
        days: int = 30,
        now: datetime | None = None,
        backfill: bool = False,
    ) -> FundingHistorySyncOutcome:
        end_at = _utc_now(now)
        start_at = (end_at - timedelta(days=days) if backfill
                    else await self._history_start_at(symbol, days=days, end_at=end_at))
        logger.info(
            "funding history sync started symbol=%s start=%s end=%s",
            symbol.futures_symbol,
            start_at,
            end_at,
        )
        page_events, pages_requested = await self._load_history_pages(
            symbol,
            start_at=start_at,
            end_at=end_at,
        )
        inserted, existing = await self._events.upsert_events(page_events)
        statistics_updated = await self._analytics.recalculate_symbol(symbol, now=end_at)
        if symbol.futures_instrument_id is None:
            await self._sync_state.mark_history_success(
                symbol.symbol_id,
                history_start_at=start_at,
                history_end_at=end_at,
                events_synced=inserted,
            )
        else:
            await self._sync_state.mark_history_success(
                symbol.symbol_id,
                history_start_at=start_at,
                history_end_at=end_at,
                events_synced=inserted,
                exchange_id=symbol.exchange_id,
                futures_instrument_id=symbol.futures_instrument_id,
            )
        logger.info(
            "funding history sync completed symbol=%s pages=%s received=%s inserted=%s existing=%s",
            symbol.futures_symbol,
            pages_requested,
            len(page_events),
            inserted,
            existing,
        )
        return FundingHistorySyncOutcome(
            symbol=symbol,
            pages_requested=pages_requested,
            events_received=len(page_events),
            events_inserted=inserted,
            events_existing=existing,
            statistics_updated=statistics_updated,
        )

    async def _history_start_at(
        self,
        symbol: FundingSymbol,
        *,
        days: int,
        end_at: datetime,
    ) -> datetime:
        full_start_at = end_at - timedelta(days=days)
        if symbol.futures_instrument_id is None:
            latest = await self._events.latest_event(symbol.symbol_id)
        else:
            latest = await self._events.latest_event(
                symbol.symbol_id,
                futures_instrument_id=symbol.futures_instrument_id,
            )
        if latest is None:
            return full_start_at
        incremental_start = latest.funding_time - timedelta(hours=INCREMENTAL_OVERLAP_HOURS)
        return max(full_start_at, incremental_start)

    async def _load_history_pages(
        self,
        symbol: FundingSymbol,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> tuple[tuple[FundingEvent, ...], int]:
        all_events: list[FundingEvent] = []
        adapter_history = getattr(self._client, "get_funding_history", None)
        if callable(adapter_history) and not hasattr(self._client, "get_funding_rate_history"):
            normalized_events = await adapter_history(
                symbol.futures_symbol,
                start=start_at,
                end=end_at,
            )
            return (
                tuple(_event_from_normalized(symbol, item) for item in normalized_events),
                1,
            )
        binance_client = cast(BinancePublicClient, self._client)
        cursor_ms = _millis(start_at)
        end_ms = _millis(end_at)
        previous_last_ms: int | None = None
        pages_requested = 0

        while cursor_ms <= end_ms and pages_requested < MAX_HISTORY_PAGES:
            payload = await binance_client.get_funding_rate_history(
                symbol.futures_symbol,
                start_time_ms=cursor_ms,
                end_time_ms=end_ms,
                limit=BINANCE_FUNDING_LIMIT,
            )
            pages_requested += 1
            if not payload:
                break
            page_events = tuple(parse_funding_history_event(symbol, item) for item in payload)
            all_events.extend(page_events)
            latest_ms = max(_millis(event.funding_time) for event in page_events)
            if previous_last_ms is not None and latest_ms <= previous_last_ms:
                logger.warning(
                    "funding pagination stopped: non-advancing timestamp symbol=%s",
                    symbol.futures_symbol,
                )
                break
            previous_last_ms = latest_ms
            next_cursor_ms = latest_ms + 1
            if next_cursor_ms <= cursor_ms:
                logger.warning(
                    "funding pagination stopped: cursor did not advance symbol=%s",
                    symbol.futures_symbol,
                )
                break
            cursor_ms = next_cursor_ms
            if len(payload) < BINANCE_FUNDING_LIMIT:
                break

        return tuple(all_events), pages_requested


class FundingCurrentService:
    def __init__(
        self,
        client: BinancePublicClient | ExchangeAdapter,
        current: FundingCurrentRepository,
    ) -> None:
        self._client = client
        self._current = current

    async def sync_current(self, symbols: Sequence[FundingSymbol]) -> int:
        if not symbols:
            return 0
        logger.info("funding current sync started symbols=%s", len(symbols))
        adapter_current = getattr(self._client, "get_current_funding", None)
        if callable(adapter_current) and not hasattr(self._client, "get_premium_index"):
            snapshots = await adapter_current()
            adapter_current_items = tuple(
                _current_from_snapshot(symbol, snapshot)
                for symbol in symbols
                if (snapshot := snapshots.get(symbol.futures_symbol)) is not None
            )
            updated = await self._current.upsert_many(adapter_current_items)
            logger.info("funding current sync completed updated=%s", updated)
            return updated
        binance_client = cast(BinancePublicClient, self._client)
        premium_payload = await binance_client.get_premium_index()
        funding_info_payload = await self._safe_funding_info(binance_client)
        premium_by_symbol = {
            str(item.get("symbol", "")).upper(): item
            for item in premium_payload
            if isinstance(item, Mapping)
        }
        interval_by_symbol = _funding_interval_map(funding_info_payload)
        current_items: list[FundingCurrent] = []
        for symbol in symbols:
            premium = premium_by_symbol.get(symbol.futures_symbol)
            if premium is None:
                logger.warning(
                    "funding current missing premiumIndex symbol=%s",
                    symbol.futures_symbol,
                )
                continue
            current = parse_funding_current(
                symbol,
                premium,
                funding_interval_hours=interval_by_symbol.get(symbol.futures_symbol),
            )
            current_items.append(current)
        updated = await self._current.upsert_many(tuple(current_items))
        logger.info("funding current sync completed updated=%s", updated)
        return updated

    async def _safe_funding_info(
        self,
        client: BinancePublicClient,
    ) -> Sequence[Mapping[str, object]]:
        try:
            return await client.get_funding_info()
        except BinanceUnavailableError as exc:
            logger.warning(
                "fundingInfo unavailable, interval will be inferred from history: %s",
                exc,
            )
            return ()


class FundingSyncService:
    def __init__(
        self,
        sync_repo: FundingSyncRepository,
        history_service: FundingHistoryService,
        current_service: FundingCurrentService,
    ) -> None:
        self._sync_repo = sync_repo
        self._history_service = history_service
        self._current_service = current_service

    async def sync_funding_universe(
        self,
        *,
        days: int = 30,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
        current_only: bool = False,
        history_only: bool = False,
    ) -> FundingSyncResult:
        tracked_symbols = await self._sync_repo.list_enabled_eligible_symbols(symbols, exchanges)
        current_updated = 0
        errors: list[FundingSyncError] = []
        success = 0
        failed = 0
        events_inserted = 0
        events_existing = 0
        statistics_updated = 0

        if tracked_symbols and not history_only:
            try:
                current_updated = await self._current_service.sync_current(tracked_symbols)
            except FundingTerminalError as exc:
                failed += len(tracked_symbols) if current_only else 0
                errors.append(FundingSyncError("CURRENT", str(exc)))
                logger.warning("funding current sync failed: %s", exc)
            else:
                if current_only:
                    success = len(tracked_symbols)

        if not current_only:
            for symbol in tracked_symbols:
                try:
                    outcome = await self._history_service.sync_symbol(symbol, days=days)
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    errors.append(FundingSyncError(symbol.base_asset, str(exc)))
                    if symbol.futures_instrument_id is None:
                        await self._sync_repo.mark_error(symbol.symbol_id, str(exc))
                    else:
                        await self._sync_repo.mark_error(
                            symbol.symbol_id,
                            str(exc),
                            exchange_id=symbol.exchange_id,
                            futures_instrument_id=symbol.futures_instrument_id,
                        )
                    logger.warning(
                        "funding history sync failed symbol=%s error=%s",
                        symbol.futures_symbol,
                        exc,
                    )
                    continue
                success += 1
                events_inserted += outcome.events_inserted
                events_existing += outcome.events_existing
                statistics_updated += outcome.statistics_updated

        return FundingSyncResult(
            total=len(tracked_symbols),
            success=success,
            failed=failed,
            events_inserted=events_inserted,
            events_existing=events_existing,
            statistics_updated=statistics_updated,
            current_updated=current_updated,
            errors=tuple(errors),
        )


class MultiExchangeFundingSyncService:
    def __init__(
        self,
        sync_repo: FundingSyncRepository,
        events: FundingEventRepository,
        current: FundingCurrentRepository,
        statistics: FundingStatisticsRepository,
        registry: ExchangeAdapterRegistry,
        *, db: Database | None = None,
    ) -> None:
        self._sync_repo = sync_repo
        self._events = events
        self._current = current
        self._statistics = statistics
        self._registry = registry
        self._db = db

    async def sync_funding_universe(
        self,
        *,
        days: int = 30,
        symbols: Sequence[str] | None = None,
        exchanges: Sequence[Exchange] | None = None,
        current_only: bool = False,
        history_only: bool = False,
    ) -> FundingSyncResult:
        name = "funding-current" if current_only else "funding-history"
        async with optional_job_lock(self._db, name):
            return await self._sync(days=days, symbols=symbols, exchanges=exchanges,
                                    current_only=current_only, history_only=history_only)

    async def _sync(
        self, *, days: int, symbols: Sequence[str] | None,
        exchanges: Sequence[Exchange] | None, current_only: bool, history_only: bool,
    ) -> FundingSyncResult:
        results: list[FundingSyncResult] = []
        for adapter in self._registry.select(exchanges):
            analytics = FundingAnalyticsService(self._events, self._current, self._statistics)
            history = FundingHistoryService(adapter, self._events, self._sync_repo, analytics)
            current_service = FundingCurrentService(adapter, self._current)
            result = await FundingSyncService(
                self._sync_repo,
                history,
                current_service,
            ).sync_funding_universe(
                days=days,
                symbols=symbols,
                exchanges=(adapter.exchange,),
                current_only=current_only,
                history_only=history_only,
            )
            results.append(result)
        return _merge_sync_results(results)


class FundingReportService:
    def __init__(
        self,
        settings_repo: SettingsRepository,
        statistics_repo: FundingStatisticsRepository,
        sync_repo: FundingSyncRepository,
    ) -> None:
        self._settings_repo = settings_repo
        self._statistics_repo = statistics_repo
        self._sync_repo = sync_repo

    async def status_summary(
        self,
        *,
        exchanges: Sequence[Exchange] | None = None,
    ) -> FundingStatusSummary:
        return await self._sync_repo.status_summary(exchanges=exchanges)

    async def table_rows(
        self,
        *,
        window_days: int = 14,
        sort: str = "stability",
        direction: str = "desc",
        limit: int = 200,
        offset: int = 0,
        exchange: Exchange | None = None,
    ) -> tuple[FundingTableRow, ...]:
        settings = await self._settings_repo.get()
        return await self._statistics_repo.list_table_rows(
            settings,
            window_days=window_days,
            sort=sort,
            direction=direction,
            limit=limit,
            offset=offset,
            exchange=exchange,
        )

    async def table_count(
        self,
        *,
        exchange: Exchange | None = None,
    ) -> int:
        return await self._statistics_repo.count_table_rows(exchange=exchange)


def parse_funding_history_event(
    symbol: FundingSymbol,
    payload: Mapping[str, object],
) -> FundingEvent:
    payload_symbol = str(payload.get("symbol", "")).upper()
    if payload_symbol != symbol.futures_symbol:
        raise BinanceUnavailableError(
            f"Funding history returned {payload_symbol or 'unknown'} for {symbol.futures_symbol}."
        )
    funding_rate = decimal_or_none(payload.get("fundingRate"))
    funding_time = payload.get("fundingTime")
    if funding_rate is None or funding_time is None:
        raise BinanceUnavailableError(
            f"Funding history payload malformed for {symbol.futures_symbol}."
        )
    return FundingEvent(
        symbol_id=symbol.symbol_id,
        futures_symbol=symbol.futures_symbol,
        funding_time=utc_from_millis(_timestamp_value(funding_time, symbol.futures_symbol)),
        funding_rate=funding_rate,
        mark_price=decimal_or_none(payload.get("markPrice")),
        exchange=symbol.exchange,
        exchange_id=symbol.exchange_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )


def parse_funding_current(
    symbol: FundingSymbol,
    payload: Mapping[str, object],
    *,
    funding_interval_hours: Decimal | None,
) -> FundingCurrent:
    payload_symbol = str(payload.get("symbol", "")).upper()
    if payload_symbol != symbol.futures_symbol:
        raise BinanceUnavailableError(
            f"Premium index returned {payload_symbol or 'unknown'} for {symbol.futures_symbol}."
        )
    next_funding_time = payload.get("nextFundingTime")
    return FundingCurrent(
        symbol_id=symbol.symbol_id,
        futures_symbol=symbol.futures_symbol,
        mark_price=decimal_or_none(payload.get("markPrice")),
        index_price=decimal_or_none(payload.get("indexPrice")),
        last_funding_rate=decimal_or_none(payload.get("lastFundingRate")),
        next_funding_time=(
            utc_from_millis(_timestamp_value(next_funding_time, symbol.futures_symbol))
            if next_funding_time
            else None
        ),
        interest_rate=decimal_or_none(payload.get("interestRate")),
        funding_interval_hours=funding_interval_hours,
        exchange=symbol.exchange,
        exchange_id=symbol.exchange_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )


def _event_from_normalized(
    symbol: FundingSymbol,
    event: NormalizedFundingEvent,
) -> FundingEvent:
    return FundingEvent(
        symbol_id=symbol.symbol_id,
        futures_symbol=symbol.futures_symbol,
        funding_time=event.funding_time,
        funding_rate=event.funding_rate,
        mark_price=event.mark_price,
        source=event.source or f"{event.exchange.value}_API",
        exchange=event.exchange,
        exchange_id=symbol.exchange_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )


def _current_from_snapshot(
    symbol: FundingSymbol,
    snapshot: CurrentFundingSnapshot,
) -> FundingCurrent:
    return FundingCurrent(
        symbol_id=symbol.symbol_id,
        futures_symbol=symbol.futures_symbol,
        mark_price=snapshot.mark_price,
        index_price=snapshot.index_price,
        last_funding_rate=snapshot.last_funding_rate,
        next_funding_time=snapshot.next_funding_time,
        interest_rate=snapshot.interest_rate,
        funding_interval_hours=snapshot.funding_interval_hours,
        exchange=snapshot.exchange,
        exchange_id=symbol.exchange_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )


def _merge_sync_results(results: Sequence[FundingSyncResult]) -> FundingSyncResult:
    return FundingSyncResult(
        total=sum(item.total for item in results),
        success=sum(item.success for item in results),
        failed=sum(item.failed for item in results),
        events_inserted=sum(item.events_inserted for item in results),
        events_existing=sum(item.events_existing for item in results),
        statistics_updated=sum(item.statistics_updated for item in results),
        current_updated=sum(item.current_updated for item in results),
        errors=tuple(error for item in results for error in item.errors),
    )


def format_funding_report_lines(
    rows: Sequence[FundingTableRow],
    *,
    quote_asset: str = "USDT",
) -> list[str]:
    lines = [
        "EXCHANGE  SYMBOL     MEAN       MEDIAN     POSITIVE  STREAK  "
        "STABILITY  30D_EST    PLANNING_GROSS  QUALITY"
    ]
    for row in rows:
        stats = row.primary_statistics
        stats_30d = row.statistics_30d
        if stats is None:
            lines.append(
                f"{row.exchange.value:<9} {row.base_asset:<10} {'-':<10} {'-':<10} {'-':<9} "
                f"{'-':<7} {'-':<10} {'-':<10} {'-':<15} -"
            )
            continue
        estimate_30d = stats_30d.estimated_30d_rate if stats_30d else stats.estimated_30d_rate
        lines.append(
            f"{row.exchange.value:<9} "
            f"{row.base_asset:<10} "
            f"{format_rate_percent(stats.mean_rate):<10} "
            f"{format_rate_percent(stats.median_rate):<10} "
            f"{format_ratio_percent(stats.positive_ratio):<9} "
            f"{stats.current_positive_streak:<7} "
            f"{stats.stability_score:<10} "
            f"{format_rate_percent(estimate_30d):<10} "
            f"{format_money(row.gross_funding_estimate_30d, quote_asset):<15} "
            f"{stats.data_quality.value}"
        )
    return lines


def _funding_interval_map(payload: Sequence[Mapping[str, object]]) -> dict[str, Decimal]:
    intervals: dict[str, Decimal] = {}
    for item in payload:
        symbol = str(item.get("symbol", "")).upper()
        interval = decimal_or_none(item.get("fundingIntervalHours"))
        if symbol and interval is not None and interval > 0:
            intervals[symbol] = interval
    return intervals


def _timestamp_value(value: object, symbol: str) -> int | str:
    if isinstance(value, int | str):
        return value
    raise BinanceUnavailableError(f"Funding timestamp malformed for {symbol}.")


def _millis(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _utc_now(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
