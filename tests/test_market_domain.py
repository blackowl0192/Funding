from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, ExecutionSide, MarketDataStatus, MarketType
from funding_terminal.domain.market import (
    ask_quote_depth,
    bid_quote_depth,
    calculate_entry_basis_rate,
    calculate_spread_rate,
    estimate_buy_by_base_quantity,
    estimate_buy_by_quote_budget,
    estimate_sell_by_base_quantity,
    freshness_for,
    route_market_snapshot,
)
from funding_terminal.exchange.base.models import BestBidAsk, OrderBookLevel, OrderBookSnapshot

NOW = datetime(2026, 8, 7, 12, tzinfo=UTC)


def test_spread_calculation_uses_mid_price() -> None:
    assert calculate_spread_rate(Decimal("99"), Decimal("101")) == Decimal("0.02")


def test_spread_rejects_invalid_or_crossed_book() -> None:
    assert calculate_spread_rate(Decimal("0"), Decimal("101")) is None
    assert calculate_spread_rate(Decimal("102"), Decimal("101")) is None


def test_entry_basis_positive_negative_and_cross_exchange() -> None:
    assert calculate_entry_basis_rate(
        spot_entry_price=Decimal("100"),
        futures_entry_price=Decimal("100.30"),
    ) == Decimal("0.003")
    assert calculate_entry_basis_rate(
        spot_entry_price=Decimal("100"),
        futures_entry_price=Decimal("99.50"),
    ) == Decimal("-0.005")
    assert calculate_entry_basis_rate(
        spot_entry_price=Decimal("0.7000"),
        futures_entry_price=Decimal("0.7015"),
    ) == Decimal("0.002142857142857142857142857")


def test_spot_buy_vwap_consumes_asks_by_quote_budget() -> None:
    book = _book(
        asks=(("100", "5"), ("101", "5")),
        bids=(("99", "5"),),
    )

    estimate = estimate_buy_by_quote_budget(book, Decimal("750"))

    expected_base = Decimal("5") + Decimal("250") / Decimal("101")
    assert estimate.side == ExecutionSide.BUY
    assert estimate.filled_base_quantity == expected_base
    assert estimate.vwap_price == Decimal("750") / expected_base
    assert estimate.quote_used == Decimal("750")
    assert estimate.levels_consumed == 2
    assert estimate.fully_fillable is True


def test_futures_sell_vwap_consumes_bids_by_base_quantity() -> None:
    book = _book(
        bids=(("100", "5"), ("99", "5")),
        asks=(("101", "5"),),
    )

    estimate = estimate_sell_by_base_quantity(book, Decimal("7"))

    assert estimate.side == ExecutionSide.SELL
    assert estimate.filled_base_quantity == Decimal("7")
    assert estimate.quote_used == Decimal("698")
    assert estimate.vwap_price == Decimal("698") / Decimal("7")
    assert estimate.slippage_rate == Decimal("100") / (Decimal("698") / Decimal("7")) - 1
    assert estimate.levels_consumed == 2
    assert estimate.fully_fillable is True


def test_futures_buy_to_close_vwap_consumes_asks_by_base_quantity() -> None:
    book = _book(
        bids=(("99", "5"),),
        asks=(("100", "5"), ("101", "5")),
    )

    estimate = estimate_buy_by_base_quantity(book, Decimal("7"))

    assert estimate.side == ExecutionSide.BUY
    assert estimate.filled_base_quantity == Decimal("7")
    assert estimate.quote_used == Decimal("702")
    assert estimate.vwap_price == Decimal("702") / Decimal("7")
    assert estimate.slippage_rate == (Decimal("702") / Decimal("7")) / Decimal("100") - 1
    assert estimate.levels_consumed == 2
    assert estimate.fully_fillable is True


def test_exact_level_fill_and_zero_slippage() -> None:
    book = _book(asks=(("100", "5"),), bids=(("100", "5"),))

    buy = estimate_buy_by_quote_budget(book, Decimal("500"))
    sell = estimate_sell_by_base_quantity(book, Decimal("5"))
    buy_to_close = estimate_buy_by_base_quantity(book, Decimal("5"))

    assert buy.vwap_price == Decimal("100")
    assert buy.slippage_rate == Decimal("0")
    assert buy.levels_consumed == 1
    assert sell.vwap_price == Decimal("100")
    assert sell.slippage_rate == Decimal("0")
    assert sell.levels_consumed == 1
    assert buy_to_close.vwap_price == Decimal("100")
    assert buy_to_close.slippage_rate == Decimal("0")
    assert buy_to_close.levels_consumed == 1


def test_insufficient_depth_does_not_extrapolate() -> None:
    book = _book(asks=(("100", "1"),), bids=(("99", "1"),))

    buy = estimate_buy_by_quote_budget(book, Decimal("200"))
    sell = estimate_sell_by_base_quantity(book, Decimal("2"))
    buy_to_close = estimate_buy_by_base_quantity(book, Decimal("2"))

    assert buy.quote_used == Decimal("100")
    assert buy.fully_fillable is False
    assert sell.filled_base_quantity == Decimal("1")
    assert sell.quote_used == Decimal("99")
    assert sell.fully_fillable is False
    assert buy_to_close.filled_base_quantity == Decimal("1")
    assert buy_to_close.quote_used == Decimal("100")
    assert buy_to_close.fully_fillable is False


def test_depth_buckets_use_quote_notional_within_distance() -> None:
    ask_book = _book(
        asks=(("100", "1"), ("100.10", "1"), ("100.25", "1"), ("100.50", "1"), ("100.60", "1")),
        bids=(("99", "1"),),
    )
    bid_book = _book(
        bids=(("100", "1"), ("99.90", "1"), ("99.75", "1"), ("99.50", "1"), ("99.40", "1")),
        asks=(("101", "1"),),
    )

    ask_depth = ask_quote_depth(ask_book)
    bid_depth = bid_quote_depth(bid_book)

    assert ask_depth.best_level_quote_depth == Decimal("100")
    assert ask_depth.quote_depth_10bps == Decimal("200.10")
    assert ask_depth.quote_depth_25bps == Decimal("300.35")
    assert ask_depth.quote_depth_50bps == Decimal("400.85")
    assert bid_depth.quote_depth_10bps == Decimal("199.90")
    assert bid_depth.quote_depth_25bps == Decimal("299.65")
    assert bid_depth.quote_depth_50bps == Decimal("399.15")


def test_freshness_marks_fresh_stale_and_invalid() -> None:
    fresh = _quote(received_at=NOW - timedelta(seconds=5))
    stale = _quote(received_at=NOW - timedelta(seconds=11))
    invalid = _quote(bid=Decimal("101"), ask=Decimal("100"), received_at=NOW)

    assert freshness_for(fresh, now=NOW, stale_seconds=10).status == MarketDataStatus.FRESH
    assert freshness_for(stale, now=NOW, stale_seconds=10).status == MarketDataStatus.STALE
    assert freshness_for(invalid, now=NOW, stale_seconds=10).status == MarketDataStatus.INVALID


def test_route_market_snapshot_combines_spreads_basis_and_freshness() -> None:
    spot = _quote(exchange=Exchange.BINANCE, bid=Decimal("99.90"), ask=Decimal("100"))
    futures = _quote(exchange=Exchange.BYBIT, bid=Decimal("100.30"), ask=Decimal("100.40"))

    snapshot = route_market_snapshot(
        route_id=1,
        spot_quote=spot,
        futures_quote=futures,
        now=NOW,
        stale_seconds=10,
    )

    assert snapshot.freshness == MarketDataStatus.FRESH
    assert snapshot.entry_basis_rate == Decimal("0.003")
    assert snapshot.spot_spread_rate == Decimal("0.10") / Decimal("99.95")
    assert snapshot.futures_spread_rate == Decimal("0.10") / Decimal("100.35")


def _book(
    *,
    bids: tuple[tuple[str, str], ...],
    asks: tuple[tuple[str, str], ...],
) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        exchange=Exchange.BINANCE,
        market_type=MarketType.SPOT,
        instrument_id=1,
        symbol="BTCUSDT",
        bids=tuple(OrderBookLevel(Decimal(price), Decimal(quantity)) for price, quantity in bids),
        asks=tuple(OrderBookLevel(Decimal(price), Decimal(quantity)) for price, quantity in asks),
        exchange_timestamp=None,
        received_at=NOW,
    )


def _quote(
    *,
    exchange: Exchange = Exchange.BINANCE,
    bid: Decimal = Decimal("99.90"),
    ask: Decimal = Decimal("100"),
    received_at: datetime = NOW,
) -> BestBidAsk:
    return BestBidAsk(
        exchange=exchange,
        market_type=MarketType.SPOT,
        instrument_id=1,
        symbol="BTCUSDT",
        bid_price=bid,
        bid_quantity=Decimal("1"),
        ask_price=ask,
        ask_quantity=Decimal("1"),
        timestamp=None,
        received_at=received_at,
    )
