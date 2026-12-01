from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, MarketDataStatus, MarketType
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.funding import format_money, format_rate_percent
from funding_terminal.domain.market import (
    OrderBookAnalysis,
    ask_quote_depth,
    bid_quote_depth,
    calculate_entry_basis_rate,
    estimate_buy_by_quote_budget,
    estimate_sell_by_base_quantity,
    order_book_is_fresh,
    route_market_snapshot,
)
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    StrategyRoute,
)
from funding_terminal.exchange.base.models import BestBidAsk, OrderBookSnapshot
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    MarketStatusSummary,
    RouteMarketRow,
    RouteMarketSnapshotRepository,
    market_status_summary,
)
from funding_terminal.services.settings_service import format_decimal

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MarketSyncExchangeResult:
    exchange: Exchange
    spot_quotes: int
    perpetual_quotes: int
    upserted_count: int
    error: str | None = None


@dataclass(frozen=True, slots=True)
class MarketSyncResult:
    total_exchanges: int
    success: int
    failed: int
    quotes_upserted: int
    route_snapshots_updated: int
    results: tuple[MarketSyncExchangeResult, ...]


class MarketDataService:
    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        instruments: ExchangeInstrumentRepository,
        quotes: MarketQuoteRepository,
    ) -> None:
        self._registry = registry
        self._instruments = instruments
        self._quotes = quotes

    async def sync_market_quotes(
        self,
        exchanges: Sequence[Exchange] | None = None,
    ) -> MarketSyncResult:
        selected = self._registry.select(exchanges)
        results: list[MarketSyncExchangeResult] = []
        success = 0
        failed = 0
        upserted_total = 0
        for adapter in selected:
            try:
                spot_instruments, perpetual_instruments = await asyncio.gather(
                    self._instruments.list_active_usdt(
                        MarketType.SPOT,
                        exchanges=(adapter.exchange,),
                    ),
                    self._instruments.list_active_usdt(
                        MarketType.PERPETUAL,
                        exchanges=(adapter.exchange,),
                    ),
                )
                spot_quotes, perpetual_quotes = await asyncio.gather(
                    adapter.get_best_bid_ask(MarketType.SPOT),
                    adapter.get_best_bid_ask(MarketType.PERPETUAL),
                )
                normalized = (
                    *_match_quotes(spot_instruments, spot_quotes),
                    *_match_quotes(perpetual_instruments, perpetual_quotes),
                )
                upserted = await self._quotes.upsert_many(normalized)
            except Exception as exc:  # noqa: BLE001
                logger.warning("market sync failed exchange=%s error=%s", adapter.exchange, exc)
                failed += 1
                results.append(
                    MarketSyncExchangeResult(adapter.exchange, 0, 0, 0, error=str(exc))
                )
                continue
            success += 1
            upserted_total += upserted
            results.append(
                MarketSyncExchangeResult(
                    exchange=adapter.exchange,
                    spot_quotes=len(spot_quotes),
                    perpetual_quotes=len(perpetual_quotes),
                    upserted_count=upserted,
                )
            )
        return MarketSyncResult(
            total_exchanges=len(results),
            success=success,
            failed=failed,
            quotes_upserted=upserted_total,
            route_snapshots_updated=0,
            results=tuple(results),
        )


class RouteMarketService:
    def __init__(
        self,
        routes: StrategyRouteRepository,
        quotes: MarketQuoteRepository,
        snapshots: RouteMarketSnapshotRepository,
        settings: Settings,
    ) -> None:
        self._routes = routes
        self._quotes = quotes
        self._snapshots = snapshots
        self._settings = settings

    async def rebuild_snapshots(
        self,
        *,
        base_asset: str | None = None,
    ) -> int:
        routes = await self._routes.list_routes(base_asset=base_asset, eligible_only=True)
        instrument_ids = tuple(
            {
                instrument_id
                for route in routes
                for instrument_id in (route.spot_instrument_id, route.futures_instrument_id)
            }
        )
        quotes_by_instrument = await self._quotes.list_latest_for_instruments(instrument_ids)
        snapshots = []
        for route in routes:
            if route.id is None:
                continue
            snapshots.append(
                route_market_snapshot(
                    route_id=route.id,
                    spot_quote=quotes_by_instrument.get(route.spot_instrument_id),
                    futures_quote=quotes_by_instrument.get(route.futures_instrument_id),
                    stale_seconds=self._settings.market_data_stale_seconds,
                )
            )
        return await self._snapshots.upsert_many(tuple(snapshots))


class MarketWorkflowService:
    def __init__(
        self,
        market_data: MarketDataService,
        route_market: RouteMarketService,
    ) -> None:
        self._market_data = market_data
        self._route_market = route_market

    async def sync_and_rebuild(
        self,
        exchanges: Sequence[Exchange] | None = None,
    ) -> MarketSyncResult:
        sync_result = await self._market_data.sync_market_quotes(exchanges)
        snapshots = await self._route_market.rebuild_snapshots()
        return replace(sync_result, route_snapshots_updated=snapshots)


class OrderBookService:
    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        routes: StrategyRouteRepository,
        *, stale_seconds: int = 10,
        prepared_routes: Mapping[int, StrategyRoute] | None = None,
    ) -> None:
        self._registry = registry
        self._routes = routes
        self._stale_seconds = stale_seconds
        self._prepared_routes = prepared_routes if prepared_routes is not None else {}
        self._books: dict[
            tuple[Exchange, MarketType, str, int], asyncio.Task[OrderBookSnapshot]
        ] = {}
        self.request_counts: dict[Exchange, int] = {}

    async def _book(
        self, exchange: Exchange, market: MarketType, symbol: str, limit: int,
    ) -> OrderBookSnapshot:
        key = (exchange, market, symbol, limit)
        task = self._books.get(key)
        if task is not None and task.done() and (
            task.cancelled() or task.exception() is not None
            or not order_book_is_fresh(task.result(), stale_seconds=self._stale_seconds)
        ):
            task = None
        if task is None:
            self.request_counts[exchange] = self.request_counts.get(exchange, 0) + 1
            task = asyncio.create_task(
                self._registry.get(exchange).get_order_book(symbol, market, limit=limit)
            )
            self._books[key] = task
        return await task

    async def analyze_route(
        self,
        route_id: int,
        *,
        spot_budget: Decimal,
        limit: int = 100,
    ) -> OrderBookAnalysis:
        route = self._prepared_routes.get(route_id)
        if route is None:
            route = await self._routes.get_route(route_id)
        if route is None:
            raise FundingTerminalError(f"Route {route_id} not found.")
        spot_book, futures_book = await asyncio.gather(
            self._book(route.spot_exchange, MarketType.SPOT, route.spot_symbol, limit),
            self._book(route.futures_exchange, MarketType.PERPETUAL, route.futures_symbol, limit),
        )
        if not all(order_book_is_fresh(book, stale_seconds=self._stale_seconds)
                   for book in (spot_book, futures_book)):
            raise FundingTerminalError("Order book is stale or its timestamp is invalid.")
        spot_book = replace(spot_book, instrument_id=route.spot_instrument_id)
        futures_book = replace(futures_book, instrument_id=route.futures_instrument_id)
        spot_estimate = estimate_buy_by_quote_budget(spot_book, spot_budget)
        futures_estimate = estimate_sell_by_base_quantity(
            futures_book,
            spot_estimate.filled_base_quantity,
        )
        top_basis = calculate_entry_basis_rate(
            spot_entry_price=spot_estimate.best_price,
            futures_entry_price=futures_estimate.best_price,
        )
        executable_basis = calculate_entry_basis_rate(
            spot_entry_price=spot_estimate.vwap_price,
            futures_entry_price=futures_estimate.vwap_price,
        )
        return OrderBookAnalysis(
            route_id=route_id,
            spot=spot_book,
            futures=futures_book,
            spot_estimate=spot_estimate,
            futures_estimate=futures_estimate,
            spot_depth=ask_quote_depth(spot_book),
            futures_depth=bid_quote_depth(futures_book),
            top_of_book_basis_rate=top_basis,
            executable_vwap_basis_rate=executable_basis,
            captured_at=max(spot_book.received_at, futures_book.received_at),
        )


async def load_market_status(
    quotes: MarketQuoteRepository,
    snapshots: RouteMarketSnapshotRepository,
    *,
    stale_seconds: int = 10,
) -> MarketStatusSummary:
    return await market_status_summary(quotes, snapshots, stale_seconds=stale_seconds)


async def default_spot_budget(
    allocations: CapitalAllocationRepository,
    exchange: Exchange,
) -> Decimal:
    rows = await allocations.list_allocations()
    by_exchange = {item.exchange: item for item in rows}
    allocation = by_exchange.get(exchange)
    if allocation is None:
        return Decimal("2000")
    return _spot_budget_from_allocation(allocation)


def format_market_sync_lines(result: MarketSyncResult) -> list[str]:
    lines = [
        f"exchanges: {result.total_exchanges}",
        f"success: {result.success}",
        f"failed: {result.failed}",
        f"quotes_upserted: {result.quotes_upserted}",
        f"route_snapshots_updated: {result.route_snapshots_updated}",
    ]
    for item in result.results:
        lines.append(
            f"{item.exchange.value}: spot_quotes={item.spot_quotes} "
            f"perpetual_quotes={item.perpetual_quotes} upserted={item.upserted_count}"
        )
        if item.error:
            lines.append(f"error {item.exchange.value}: {item.error}")
    return lines


def format_market_status_lines(summary: MarketStatusSummary) -> list[str]:
    return [
        f"market_quotes: {summary.quotes}",
        f"route_market_snapshots: {summary.route_snapshots}",
        f"fresh_routes: {summary.fresh_routes}",
        f"stale_routes: {summary.stale_routes}",
        f"invalid_routes: {summary.invalid_routes}",
        f"newest_quote_at: {summary.newest_quote_at or 'never'}",
        f"newest_snapshot_at: {summary.newest_snapshot_at or 'never'}",
    ]


def format_route_market_lines(rows: Sequence[RouteMarketRow]) -> list[str]:
    lines = [
        "ID    BASE  SPOT       FUTURES    SPOT_ASK      FUT_BID       "
        "BASIS       SPOT_SPRD  FUT_SPRD   AGE     STATUS"
    ]
    for row in rows:
        market = row.market
        spot_ask = _decimal_text(market.spot_ask if market else None)
        futures_bid = _decimal_text(market.futures_bid if market else None)
        basis = _rate_text(market.entry_basis_rate if market else None)
        spot_spread = _rate_text(market.spot_spread_rate if market else None)
        futures_spread = _rate_text(market.futures_spread_rate if market else None)
        age = _age_text(market) if market else "-"
        status = market.data_quality.value if market else MarketDataStatus.INVALID.value
        route_id = row.route.id if row.route.id is not None else "-"
        lines.append(
            f"{str(route_id):<5} "
            f"{row.route.base_asset:<5} "
            f"{row.route.spot_exchange.value}:{row.route.spot_symbol:<10} "
            f"{row.route.futures_exchange.value}:{row.route.futures_symbol:<10} "
            f"{spot_ask:<13} "
            f"{futures_bid:<13} "
            f"{basis:<11} "
            f"{spot_spread:<10} "
            f"{futures_spread:<10} "
            f"{age:<7} "
            f"{status}"
        )
    return lines


def format_order_book_analysis_lines(analysis: OrderBookAnalysis) -> list[str]:
    return [
        f"route_id: {analysis.route_id}",
        f"spot: {analysis.spot.exchange.value}:{analysis.spot.symbol}",
        f"futures: {analysis.futures.exchange.value}:{analysis.futures.symbol}",
        f"top_of_book_basis: {_rate_text(analysis.top_of_book_basis_rate)}",
        f"executable_vwap_basis: {_rate_text(analysis.executable_vwap_basis_rate)}",
        "spot_buy:",
        f"  budget: {format_money(analysis.spot_estimate.requested_quote_notional)}",
        f"  best_ask: {_decimal_text(analysis.spot_estimate.best_price)}",
        f"  vwap: {_decimal_text(analysis.spot_estimate.vwap_price)}",
        f"  base_qty: {_decimal_text(analysis.spot_estimate.filled_base_quantity)}",
        f"  slippage: {_rate_text(analysis.spot_estimate.slippage_rate)}",
        f"  levels: {analysis.spot_estimate.levels_consumed}",
        f"  fully_fillable: {analysis.spot_estimate.fully_fillable}",
        "futures_short:",
        f"  base_qty: {_decimal_text(analysis.futures_estimate.requested_base_quantity)}",
        f"  best_bid: {_decimal_text(analysis.futures_estimate.best_price)}",
        f"  vwap: {_decimal_text(analysis.futures_estimate.vwap_price)}",
        f"  quote_notional: {format_money(analysis.futures_estimate.quote_used)}",
        f"  slippage: {_rate_text(analysis.futures_estimate.slippage_rate)}",
        f"  levels: {analysis.futures_estimate.levels_consumed}",
        f"  fully_fillable: {analysis.futures_estimate.fully_fillable}",
        "depth_quote_notional:",
        f"  spot_best_level: {format_money(analysis.spot_depth.best_level_quote_depth)}",
        f"  spot_10bps: {format_money(analysis.spot_depth.quote_depth_10bps)}",
        f"  spot_25bps: {format_money(analysis.spot_depth.quote_depth_25bps)}",
        f"  spot_50bps: {format_money(analysis.spot_depth.quote_depth_50bps)}",
        f"  futures_best_level: {format_money(analysis.futures_depth.best_level_quote_depth)}",
        f"  futures_10bps: {format_money(analysis.futures_depth.quote_depth_10bps)}",
        f"  futures_25bps: {format_money(analysis.futures_depth.quote_depth_25bps)}",
        f"  futures_50bps: {format_money(analysis.futures_depth.quote_depth_50bps)}",
    ]


def _match_quotes(
    instruments: Sequence[ExchangeInstrumentRecord],
    quotes_by_symbol: Mapping[str, BestBidAsk],
) -> tuple[BestBidAsk, ...]:
    matched: list[BestBidAsk] = []
    for instrument in instruments:
        if instrument.id is None:
            continue
        quote = quotes_by_symbol.get(instrument.exchange_symbol)
        if quote is None:
            continue
        matched.append(replace(quote, instrument_id=instrument.id))
    return tuple(matched)


def _spot_budget_from_allocation(allocation: ExchangeCapitalAllocation) -> Decimal:
    if not allocation.enabled or allocation.spot_budget_limit <= 0:
        return Decimal("2000")
    return allocation.spot_budget_limit


def _rate_text(value: Decimal | None) -> str:
    return format_rate_percent(value, decimals=4)


def _decimal_text(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format_decimal(value)


def _age_text(market: object) -> str:
    spot_age = getattr(market, "spot_quote_age_seconds", None)
    futures_age = getattr(market, "futures_quote_age_seconds", None)
    ages = [age for age in (spot_age, futures_age) if isinstance(age, Decimal)]
    if not ages:
        return "-"
    return f"{format_decimal(max(ages))}s"
