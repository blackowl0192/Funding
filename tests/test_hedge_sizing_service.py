from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    CapitalBottleneck,
    Exchange,
    ExecutionBroker,
    HedgeSizingStatus,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.market import order_book_is_fresh
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot
from funding_terminal.services.hedge_sizing_service import HedgeSizingService
from funding_terminal.services.market_service import OrderBookService


class FakeRouteRepo:
    async def get_route(self, route_id: int) -> StrategyRoute | None:
        return StrategyRoute(
            id=route_id,
            symbol_id=1,
            base_asset="ADA",
            quote_asset="USDT",
            spot_exchange=Exchange.BINANCE,
            spot_symbol="ADAUSDT",
            spot_instrument_id=10,
            futures_exchange=Exchange.BYBIT,
            futures_symbol="ADAUSDT",
            futures_instrument_id=20,
            execution_broker=ExecutionBroker.TIGER,
            route_status=RouteStatus.ACTIVE,
            route_eligible=True,
        )


class FakeInstrumentRepo:
    async def get_by_ids(self, instrument_ids):  # noqa: ANN001
        return (
            _instrument(10, Exchange.BINANCE, MarketType.SPOT),
            _instrument(20, Exchange.BYBIT, MarketType.PERPETUAL),
        )


class FakeCapitalRepo:
    async def list_allocations(self):
        return (
            ExchangeCapitalAllocation(
                exchange=Exchange.BINANCE,
                available_capital_usdt=Decimal("5000"),
                spot_budget_limit=Decimal("5000"),
                futures_margin_budget_limit=Decimal("0"),
                reserve_usdt=Decimal("0"),
                futures_leverage=1,
                enabled=True,
            ),
            ExchangeCapitalAllocation(
                exchange=Exchange.BYBIT,
                available_capital_usdt=Decimal("1000"),
                spot_budget_limit=Decimal("0"),
                futures_margin_budget_limit=Decimal("1000"),
                reserve_usdt=Decimal("0"),
                futures_leverage=2,
                enabled=True,
            ),
        )


class CrossExchangeCapitalRepo:
    async def list_allocations(self):
        return (
            ExchangeCapitalAllocation(
                exchange=Exchange.BINANCE,
                available_capital_usdt=Decimal("2300"),
                spot_budget_limit=Decimal("2000"),
                futures_margin_budget_limit=Decimal("300"),
                reserve_usdt=Decimal("0"),
                futures_leverage=2,
                enabled=True,
            ),
            ExchangeCapitalAllocation(
                exchange=Exchange.BYBIT,
                available_capital_usdt=Decimal("1300"),
                spot_budget_limit=Decimal("500"),
                futures_margin_budget_limit=Decimal("800"),
                reserve_usdt=Decimal("0"),
                futures_leverage=2,
                enabled=True,
            ),
        )


class FakeFeeRepo:
    async def list_schedules(self):
        return (
            FeeSchedule(
                execution_broker=ExecutionBroker.TIGER,
                exchange=Exchange.BINANCE,
                market_type=MarketType.SPOT,
                maker_base_fee=Decimal("0"),
                taker_base_fee=Decimal("0"),
                discount_rate=Decimal("0"),
                rebate_rate=None,
                fee_review_required=False,
            ),
        )


class FakeAdapter:
    def __init__(self, exchange: Exchange) -> None:
        self.exchange = exchange

    async def get_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        limit: int = 100,
    ) -> OrderBookSnapshot:
        quantity = Decimal("10000")
        return OrderBookSnapshot(
            exchange=self.exchange,
            market_type=market_type,
            instrument_id=None,
            symbol=symbol,
            bids=(OrderBookLevel(Decimal("1"), quantity),),
            asks=(OrderBookLevel(Decimal("1"), quantity),),
            exchange_timestamp=None,
            received_at=datetime.now(UTC),
        )


class FakeRegistry:
    def __init__(self) -> None:
        self.adapters = {
            Exchange.BINANCE: FakeAdapter(Exchange.BINANCE),
            Exchange.BYBIT: FakeAdapter(Exchange.BYBIT),
        }

    def get(self, exchange: Exchange):
        return self.adapters[exchange]


async def test_order_books_are_shared_across_sizing_attempts() -> None:
    books = OrderBookService(FakeRegistry(), FakeRouteRepo())  # type: ignore[arg-type]
    first = await books.analyze_route(1, spot_budget=Decimal("3000"))
    second = await books.analyze_route(1, spot_budget=Decimal("1000"))
    assert first.spot.received_at == second.spot.received_at
    assert books.request_counts == {Exchange.BINANCE: 1, Exchange.BYBIT: 1}
    assert second.spot_estimate.quote_used == Decimal("1000")


async def test_stale_exchange_timestamp_is_not_masked_by_recent_receipt() -> None:
    book = await FakeAdapter(Exchange.BINANCE).get_order_book("ADAUSDT", MarketType.SPOT)
    stale = replace(book, exchange_timestamp=datetime.now(UTC) - timedelta(seconds=60))
    assert order_book_is_fresh(book, stale_seconds=10)
    assert not order_book_is_fresh(stale, stale_seconds=10)


@pytest.mark.asyncio
async def test_hedge_sizing_service_reduces_to_futures_margin_capacity() -> None:
    computation = await HedgeSizingService(
        FakeRegistry(),  # type: ignore[arg-type]
        FakeRouteRepo(),  # type: ignore[arg-type]
        FakeInstrumentRepo(),  # type: ignore[arg-type]
        FakeCapitalRepo(),  # type: ignore[arg-type]
        FakeFeeRepo(),  # type: ignore[arg-type]
        Settings(database_url="postgresql://example"),
    ).size_route(1, spot_budget=Decimal("3000"), leverage=2)

    assert computation.result.status == HedgeSizingStatus.FEASIBLE
    assert computation.result.spot_quote_used <= Decimal("2000")
    assert computation.result.futures_margin_required <= Decimal("1000")
    assert computation.result.futures_quantity == computation.result.net_spot_base_quantity


@pytest.mark.asyncio
async def test_cross_exchange_sizing_uses_spot_venue_spot_and_futures_venue_margin() -> None:
    computation = await HedgeSizingService(
        FakeRegistry(),  # type: ignore[arg-type]
        FakeRouteRepo(),  # type: ignore[arg-type]
        FakeInstrumentRepo(),  # type: ignore[arg-type]
        CrossExchangeCapitalRepo(),  # type: ignore[arg-type]
        FakeFeeRepo(),  # type: ignore[arg-type]
        Settings(database_url="postgresql://example"),
    ).size_route(1, spot_budget=Decimal("2000"), leverage=2)

    assert computation.result.status == HedgeSizingStatus.FEASIBLE
    assert computation.result.spot_budget_available == Decimal("2000")
    assert computation.result.spot_quote_used <= Decimal("1600")
    assert computation.result.futures_margin_available == Decimal("800")
    assert computation.result.futures_margin_required <= Decimal("800")
    assert computation.result.capital_bottleneck == CapitalBottleneck.FUTURES_MARGIN


def _instrument(
    identifier: int,
    exchange: Exchange,
    market_type: MarketType,
) -> ExchangeInstrumentRecord:
    return ExchangeInstrumentRecord(
        id=identifier,
        exchange=exchange,
        exchange_id=1,
        market_type=market_type,
        exchange_symbol="ADAUSDT",
        base_asset="ADA",
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
        contract_type="PERPETUAL" if market_type == MarketType.PERPETUAL else None,
        margin_asset="USDT" if market_type == MarketType.PERPETUAL else None,
        quantity_step_size=Decimal("0.0001"),
        minimum_quantity=Decimal("0.0001"),
        minimum_notional=Decimal("1"),
    )
