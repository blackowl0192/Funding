from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from funding_terminal.domain.enums import ExecutionSide, MarketDataStatus
from funding_terminal.domain.funding import ensure_utc
from funding_terminal.exchange.base.models import BestBidAsk, OrderBookLevel, OrderBookSnapshot

ZERO = Decimal("0")
ONE = Decimal("1")
DEPTH_BUCKETS = (Decimal("0.0010"), Decimal("0.0025"), Decimal("0.0050"))


@dataclass(frozen=True, slots=True)
class Freshness:
    age_seconds: Decimal | None
    status: MarketDataStatus


@dataclass(frozen=True, slots=True)
class DepthMetrics:
    best_level_quote_depth: Decimal
    quote_depth_10bps: Decimal
    quote_depth_25bps: Decimal
    quote_depth_50bps: Decimal


@dataclass(frozen=True, slots=True)
class ExecutionEstimate:
    side: ExecutionSide
    requested_quote_notional: Decimal | None
    requested_base_quantity: Decimal | None
    filled_base_quantity: Decimal
    vwap_price: Decimal | None
    best_price: Decimal | None
    slippage_rate: Decimal | None
    quote_used: Decimal
    levels_consumed: int
    fully_fillable: bool


@dataclass(frozen=True, slots=True)
class RouteMarketSnapshot:
    route_id: int
    spot_quote: BestBidAsk | None
    futures_quote: BestBidAsk | None
    spot_spread_rate: Decimal | None
    futures_spread_rate: Decimal | None
    entry_basis_rate: Decimal | None
    captured_at: datetime
    freshness: MarketDataStatus
    spot_age_seconds: Decimal | None
    futures_age_seconds: Decimal | None


@dataclass(frozen=True, slots=True)
class OrderBookAnalysis:
    route_id: int
    spot: OrderBookSnapshot
    futures: OrderBookSnapshot
    spot_estimate: ExecutionEstimate
    futures_estimate: ExecutionEstimate
    spot_depth: DepthMetrics
    futures_depth: DepthMetrics
    top_of_book_basis_rate: Decimal | None
    executable_vwap_basis_rate: Decimal | None
    captured_at: datetime


def calculate_spread_rate(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None:
        return None
    if bid <= ZERO or ask <= ZERO:
        return None
    if ask < bid:
        return None
    mid = (bid + ask) / Decimal("2")
    if mid <= ZERO:
        return None
    return (ask - bid) / mid


def order_book_is_fresh(
    book: OrderBookSnapshot, *, stale_seconds: int, now: datetime | None = None,
) -> bool:
    evaluated_at = ensure_utc(now or datetime.now(UTC))
    timestamps = (book.received_at, book.exchange_timestamp)
    return all(
        -5 <= (evaluated_at - ensure_utc(timestamp)).total_seconds() <= stale_seconds
        for timestamp in timestamps if timestamp is not None
    )


def calculate_entry_basis_rate(
    *,
    spot_entry_price: Decimal | None,
    futures_entry_price: Decimal | None,
) -> Decimal | None:
    if spot_entry_price is None or futures_entry_price is None:
        return None
    if spot_entry_price <= ZERO or futures_entry_price <= ZERO:
        return None
    return futures_entry_price / spot_entry_price - ONE


def freshness_for(
    quote: BestBidAsk | None,
    *,
    now: datetime | None = None,
    stale_seconds: int,
) -> Freshness:
    if quote is None or not quote_is_valid(quote):
        return Freshness(None, MarketDataStatus.INVALID)
    captured_at = ensure_utc(now or datetime.now(UTC))
    received_at = ensure_utc(quote.received_at)
    age = Decimal(str(max((captured_at - received_at).total_seconds(), 0.0)))
    status = MarketDataStatus.FRESH if age <= Decimal(stale_seconds) else MarketDataStatus.STALE
    return Freshness(age, status)


def quote_is_valid(quote: BestBidAsk) -> bool:
    return (
        quote.bid_price > ZERO
        and quote.ask_price > ZERO
        and quote.bid_quantity >= ZERO
        and quote.ask_quantity >= ZERO
        and quote.ask_price >= quote.bid_price
    )


def route_market_snapshot(
    *,
    route_id: int,
    spot_quote: BestBidAsk | None,
    futures_quote: BestBidAsk | None,
    now: datetime | None = None,
    stale_seconds: int,
) -> RouteMarketSnapshot:
    captured_at = ensure_utc(now or datetime.now(UTC))
    spot_freshness = freshness_for(spot_quote, now=captured_at, stale_seconds=stale_seconds)
    futures_freshness = freshness_for(futures_quote, now=captured_at, stale_seconds=stale_seconds)
    if MarketDataStatus.INVALID in {spot_freshness.status, futures_freshness.status}:
        status = MarketDataStatus.INVALID
    elif MarketDataStatus.STALE in {spot_freshness.status, futures_freshness.status}:
        status = MarketDataStatus.STALE
    else:
        status = MarketDataStatus.FRESH
    return RouteMarketSnapshot(
        route_id=route_id,
        spot_quote=spot_quote,
        futures_quote=futures_quote,
        spot_spread_rate=(
            calculate_spread_rate(spot_quote.bid_price, spot_quote.ask_price)
            if spot_quote is not None
            else None
        ),
        futures_spread_rate=(
            calculate_spread_rate(futures_quote.bid_price, futures_quote.ask_price)
            if futures_quote is not None
            else None
        ),
        entry_basis_rate=(
            calculate_entry_basis_rate(
                spot_entry_price=spot_quote.ask_price,
                futures_entry_price=futures_quote.bid_price,
            )
            if spot_quote is not None and futures_quote is not None
            else None
        ),
        captured_at=captured_at,
        freshness=status,
        spot_age_seconds=spot_freshness.age_seconds,
        futures_age_seconds=futures_freshness.age_seconds,
    )


def estimate_buy_by_quote_budget(
    order_book: OrderBookSnapshot,
    quote_budget: Decimal,
) -> ExecutionEstimate:
    if quote_budget <= ZERO:
        raise ValueError("quote_budget must be positive.")
    asks = tuple(sorted(_valid_levels(order_book.asks), key=lambda item: item.price))
    best_price = asks[0].price if asks else None
    remaining_quote = quote_budget
    quote_used = ZERO
    base_filled = ZERO
    levels_consumed = 0
    for level in asks:
        if remaining_quote <= ZERO:
            break
        level_quote = level.price * level.quantity
        fill_quote = min(remaining_quote, level_quote)
        if fill_quote <= ZERO:
            continue
        base_filled += fill_quote / level.price
        quote_used += fill_quote
        remaining_quote -= fill_quote
        levels_consumed += 1
    vwap = quote_used / base_filled if base_filled > ZERO else None
    slippage = vwap / best_price - ONE if vwap is not None and best_price else None
    return ExecutionEstimate(
        side=ExecutionSide.BUY,
        requested_quote_notional=quote_budget,
        requested_base_quantity=None,
        filled_base_quantity=base_filled,
        vwap_price=vwap,
        best_price=best_price,
        slippage_rate=slippage,
        quote_used=quote_used,
        levels_consumed=levels_consumed,
        fully_fillable=quote_used == quote_budget,
    )


def estimate_sell_by_base_quantity(
    order_book: OrderBookSnapshot,
    base_quantity: Decimal,
) -> ExecutionEstimate:
    bids = tuple(sorted(_valid_levels(order_book.bids), key=lambda item: item.price, reverse=True))
    best_price = bids[0].price if bids else None
    if base_quantity <= ZERO:
        return ExecutionEstimate(
            side=ExecutionSide.SELL,
            requested_quote_notional=None,
            requested_base_quantity=base_quantity,
            filled_base_quantity=ZERO,
            vwap_price=None,
            best_price=best_price,
            slippage_rate=None,
            quote_used=ZERO,
            levels_consumed=0,
            fully_fillable=False,
        )
    remaining_base = base_quantity
    quote_used = ZERO
    base_filled = ZERO
    levels_consumed = 0
    for level in bids:
        if remaining_base <= ZERO:
            break
        fill_base = min(remaining_base, level.quantity)
        if fill_base <= ZERO:
            continue
        base_filled += fill_base
        quote_used += fill_base * level.price
        remaining_base -= fill_base
        levels_consumed += 1
    vwap = quote_used / base_filled if base_filled > ZERO else None
    slippage = best_price / vwap - ONE if vwap is not None and best_price else None
    return ExecutionEstimate(
        side=ExecutionSide.SELL,
        requested_quote_notional=None,
        requested_base_quantity=base_quantity,
        filled_base_quantity=base_filled,
        vwap_price=vwap,
        best_price=best_price,
        slippage_rate=slippage,
        quote_used=quote_used,
        levels_consumed=levels_consumed,
        fully_fillable=base_filled == base_quantity,
    )


def estimate_buy_by_base_quantity(
    order_book: OrderBookSnapshot,
    base_quantity: Decimal,
) -> ExecutionEstimate:
    asks = tuple(sorted(_valid_levels(order_book.asks), key=lambda item: item.price))
    best_price = asks[0].price if asks else None
    if base_quantity <= ZERO:
        return ExecutionEstimate(
            side=ExecutionSide.BUY,
            requested_quote_notional=None,
            requested_base_quantity=base_quantity,
            filled_base_quantity=ZERO,
            vwap_price=None,
            best_price=best_price,
            slippage_rate=None,
            quote_used=ZERO,
            levels_consumed=0,
            fully_fillable=False,
        )
    remaining_base = base_quantity
    quote_used = ZERO
    base_filled = ZERO
    levels_consumed = 0
    for level in asks:
        if remaining_base <= ZERO:
            break
        fill_base = min(remaining_base, level.quantity)
        if fill_base <= ZERO:
            continue
        base_filled += fill_base
        quote_used += fill_base * level.price
        remaining_base -= fill_base
        levels_consumed += 1
    vwap = quote_used / base_filled if base_filled > ZERO else None
    slippage = vwap / best_price - ONE if vwap is not None and best_price else None
    return ExecutionEstimate(
        side=ExecutionSide.BUY,
        requested_quote_notional=None,
        requested_base_quantity=base_quantity,
        filled_base_quantity=base_filled,
        vwap_price=vwap,
        best_price=best_price,
        slippage_rate=slippage,
        quote_used=quote_used,
        levels_consumed=levels_consumed,
        fully_fillable=base_filled == base_quantity,
    )


def ask_quote_depth(order_book: OrderBookSnapshot) -> DepthMetrics:
    asks = tuple(sorted(_valid_levels(order_book.asks), key=lambda item: item.price))
    return _depth_metrics(asks, is_ask=True)


def bid_quote_depth(order_book: OrderBookSnapshot) -> DepthMetrics:
    bids = tuple(sorted(_valid_levels(order_book.bids), key=lambda item: item.price, reverse=True))
    return _depth_metrics(bids, is_ask=False)


def _depth_metrics(levels: tuple[OrderBookLevel, ...], *, is_ask: bool) -> DepthMetrics:
    best_price = levels[0].price if levels else None
    depths = {
        Decimal("0.0010"): ZERO,
        Decimal("0.0025"): ZERO,
        Decimal("0.0050"): ZERO,
    }
    best_level_quote_depth = ZERO
    if best_price is None:
        return DepthMetrics(ZERO, ZERO, ZERO, ZERO)
    for index, level in enumerate(levels):
        quote_value = level.price * level.quantity
        if index == 0:
            best_level_quote_depth = quote_value
        distance = (
            (level.price / best_price - ONE)
            if is_ask
            else (ONE - level.price / best_price)
        )
        for bucket in depths:
            if distance <= bucket:
                depths[bucket] += quote_value
    return DepthMetrics(
        best_level_quote_depth=best_level_quote_depth,
        quote_depth_10bps=depths[Decimal("0.0010")],
        quote_depth_25bps=depths[Decimal("0.0025")],
        quote_depth_50bps=depths[Decimal("0.0050")],
    )


def _valid_levels(levels: tuple[OrderBookLevel, ...]) -> tuple[OrderBookLevel, ...]:
    return tuple(level for level in levels if level.price > ZERO and level.quantity > ZERO)
