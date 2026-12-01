from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from test_hedge_sizing_service import FakeRouteRepo

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, ExecutionMode, FeeDeductionAsset, MarketType
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
)
from funding_terminal.domain.trade_calculator import ContractUnits, TradeParameters
from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.services.hedge_sizing_service import HedgeSizingContext, HedgeSizingService
from funding_terminal.services.market_service import OrderBookService
from funding_terminal.services.trade_budget_service import TradeBudgetService


def parameters(**changes):
    return TradeParameters(
        total_budget=changes.pop("total_budget", "1000"),
        spot_exchange=Exchange.BINANCE,
        futures_instrument_id=20,
        **changes,
    )


class RouteRepo(FakeRouteRepo):
    def __init__(self, future_exchange=Exchange.BINANCE):
        self.future_exchange = future_exchange

    async def get_route(self, route_id):
        return replace(await super().get_route(route_id), futures_exchange=self.future_exchange)


class Books:
    exchange = Exchange.BINANCE

    def __init__(self, *, futures_price="100", depth="10000", stale=False, empty=False):
        self.futures_price = Decimal(futures_price)
        self.depth = Decimal(depth)
        self.stale = stale
        self.empty = empty
        self.calls = []

    async def get_order_book(self, symbol, market, *, limit=100):
        self.calls.append((symbol, market))
        price = Decimal(100) if market == MarketType.SPOT else self.futures_price
        now = datetime.now(UTC) - timedelta(seconds=60 if self.stale else 0)
        levels = () if self.empty else (OrderBookLevel(price, self.depth),)
        return OrderBookSnapshot(self.exchange, market, None, symbol, levels, levels, now, now)


async def setup(
    *,
    spot_fee="0",
    deduction=FeeDeductionAsset.BASE,
    step="0.001",
    futures_step="0.001",
    minimum="0",
    spot_cap="10000",
    futures_cap="10000",
    future_exchange=Exchange.BINANCE,
    **book_options,
):
    routes = RouteRepo(future_exchange)
    route = await routes.get_route(1)
    adapter = Books(**book_options)
    future_adapter = Books(**book_options)
    future_adapter.exchange = future_exchange
    future_adapter.calls = adapter.calls
    adapters = {Exchange.BINANCE: adapter}
    if future_exchange != Exchange.BINANCE:
        adapters[future_exchange] = future_adapter
    registry = ExchangeAdapterRegistry(adapters)
    books = OrderBookService(registry, routes)
    settings = Settings(spot_fee_deduction_asset=deduction)
    sizing = HedgeSizingService(registry, routes, None, None, None, settings, order_books=books)
    allocation = ExchangeCapitalAllocation(
        Exchange.BINANCE,
        Decimal(spot_cap) + Decimal(futures_cap),
        Decimal(spot_cap),
        Decimal(futures_cap),
        Decimal(0),
        1,
        True,
    )
    instrument = ExchangeInstrumentRecord(
        10,
        Exchange.BINANCE,
        1,
        MarketType.SPOT,
        "ADAUSDT",
        "ADA",
        "USDT",
        "TRADING",
        True,
        quantity_step_size=Decimal(step),
        minimum_quantity=Decimal(0),
        minimum_notional=Decimal(minimum),
    )
    future = replace(
        instrument,
        id=20,
        market_type=MarketType.PERPETUAL,
        exchange=future_exchange,
        quantity_step_size=Decimal(futures_step),
        contract_type="PERPETUAL",
        margin_asset="USDT",
    )
    fee = FeeSchedule(
        route.execution_broker,
        Exchange.BINANCE,
        MarketType.SPOT,
        Decimal(spot_fee),
        Decimal(spot_fee),
        Decimal(0),
        None,
        False,
    )
    context = HedgeSizingContext(
        instrument, future, allocation, replace(allocation, exchange=future_exchange), fee
    )
    return TradeBudgetService(sizing), route, context, adapter


@pytest.mark.parametrize("leverage,spot,margin", [(1, "450", "450"), (2, "600", "300")])
async def test_total_budget_reference_examples(leverage, spot, margin):
    service, route, context, adapter = await setup()
    result = await service.size(
        route,
        context,
        parameters(leverage=leverage),
        futures_fee_rate=Decimal(0),
        futures_taker_rate=Decimal(0),
    )
    assert result.budget.spot_notional == Decimal(spot)
    assert result.budget.futures_margin == Decimal(margin)
    assert result.computation.result.futures_notional == Decimal(spot)
    assert result.budget.reserve == Decimal(100)
    assert result.budget.total_allocated == Decimal(1000)
    assert len(adapter.calls) == 2


async def test_different_prices_hedge_quantity_not_equal_notionals():
    service, route, context, _ = await setup(futures_price="101")
    result = await service.size(
        route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
    )
    sizing = result.computation.result
    assert sizing.net_spot_base_quantity == sizing.futures_quantity
    assert sizing.spot_notional != sizing.futures_notional
    assert result.budget.within_limits


async def test_opening_quote_fees_are_inside_budget_and_not_counted_twice():
    service, route, context, _ = await setup(spot_fee="0.001", deduction=FeeDeductionAsset.QUOTE)
    result = await service.size(
        route,
        context,
        parameters(),
        futures_fee_rate=Decimal("0.0005"),
        futures_taker_rate=Decimal("0.0005"),
    )
    b = result.budget
    assert b.spot_fee_cash == b.spot_notional * Decimal("0.001")
    assert (
        b.opening_cash_outflow
        == b.spot_notional + b.spot_fee_cash + b.futures_margin + b.futures_entry_fee
    )
    assert b.total_allocated <= 1000 and b.within_limits


async def test_base_asset_fee_targets_net_coins_without_extra_quote_debit():
    service, route, context, _ = await setup(spot_fee="0.001", step="0.01")
    result = await service.size(
        route,
        context,
        parameters(total_budget="1999", reserve_rate="0"),
        futures_fee_rate=Decimal(0),
        futures_taker_rate=Decimal(0),
    )
    sizing = result.computation.result
    assert sizing.gross_spot_base_quantity == Decimal(10)
    assert sizing.net_spot_base_quantity == sizing.futures_quantity == Decimal("9.99")
    assert result.budget.spot_fee_value == Decimal(1)
    assert result.budget.spot_fee_cash == 0
    assert result.budget.total_allocated == Decimal(1999)


async def test_manual_spot_account_limits_size_and_never_uses_other_wallet():
    service, route, context, _ = await setup(spot_cap="300", futures_cap="1000")
    result = await service.size(
        route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
    )
    assert result.budget.spot_notional == 300
    assert result.budget.futures_margin <= 900
    assert result.budget.total_allocated <= 1000
    assert result.warnings


async def test_liquidity_limits_can_reduce_position_but_never_create_prices():
    service, route, context, _ = await setup(depth="1")
    result = await service.size(
        route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
    )
    assert result.computation.result.fully_fillable
    assert result.computation.result.gross_spot_base_quantity <= 1
    assert result.warnings and result.budget.within_limits


async def test_different_lot_steps_obey_budget_and_existing_mismatch_threshold():
    service, route, context, _ = await setup(step="0.00001", futures_step="0.01", spot_fee="0.001")
    result = await service.size(
        route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
    )
    sizing = result.computation.result
    assert sizing.gross_spot_base_quantity % Decimal("0.00001") == 0
    assert sizing.futures_quantity % Decimal("0.01") == 0
    assert sizing.delta_mismatch_rate <= Settings().max_hedge_mismatch_rate
    assert result.budget.within_limits


async def test_below_minimum_is_not_an_opening_instruction():
    service, route, context, _ = await setup(minimum="100")
    result = await service.size(
        route,
        context,
        parameters(total_budget="1"),
        futures_fee_rate=Decimal(0),
        futures_taker_rate=Decimal(0),
    )
    assert result.status == "BELOW_MINIMUM"
    assert result.budget is None


async def test_stale_book_is_not_used_for_instruction():
    service, route, context, _ = await setup(stale=True)
    with pytest.raises(Exception, match="stale"):
        await service.size(
            route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
        )


async def test_reserve_is_not_spent_and_requires_selected_futures_wallet():
    service, route, context, _ = await setup(futures_cap="99", spot_cap="10000")
    result = await service.size(
        route, context, parameters(), futures_fee_rate=Decimal(0), futures_taker_rate=Decimal(0)
    )
    assert result.status == "INSUFFICIENT_CAPITAL" and result.budget is None


async def test_per_trade_caps_never_mutate_global_allocation_objects():
    service, route, context, _ = await setup()
    before = context
    await service.size(
        route,
        context,
        parameters(total_budget="300"),
        futures_fee_rate=Decimal(0),
        futures_taker_rate=Decimal(0),
    )
    assert context == before
    assert context.spot_capital.spot_capital_usdt == Decimal(10000)


def test_confirmed_contract_multiplier_conserves_underlying_quantity():
    units = ContractUnits("PEPE", Decimal(1000), "verified specification fixture", True)
    assert units.to_base(Decimal(3)) == 3000
    assert units.to_native(Decimal(3000)) == 3
    with pytest.raises(ValueError):
        replace(units, confirmed=False).to_base(Decimal(3))


@pytest.mark.parametrize(
    "changes",
    [
        {"total_budget": "0"},
        {"total_budget": "-1"},
        {"total_budget": "NaN"},
        {"total_budget": "1e9999999"},
        {"reserve_rate": "1"},
        {"reserve_rate": "-0.1"},
        {"leverage": 3},
        {"bybit_order_cost_fee_rate": "Infinity"},
    ],
)
def test_invalid_parameters_fail_before_market_requests(changes):
    with pytest.raises(ValidationError):
        parameters(**changes)


def test_changed_budget_has_different_financial_fingerprint():
    assert parameters().fingerprint != parameters(total_budget="2000").fingerprint


def test_maker_is_identified_as_conditional_not_guaranteed_taker_execution():
    assert parameters(spot_execution=ExecutionMode.MAKER).conditional_maker


async def test_bybit_closing_hold_is_not_a_paid_fee_and_stays_inside_budget():
    service, route, context, _ = await setup(future_exchange=Exchange.BYBIT)
    params = parameters(bybit_order_cost_fee_rate="0.00055", bybit_order_cost_confirmed=True)
    result = await service.size(
        route,
        context,
        params,
        futures_fee_rate=Decimal("0.00075"),
        futures_taker_rate=Decimal("0.00075"),
    )
    notional = result.computation.result.futures_notional
    assert result.budget.futures_closing_hold == notional * 2 * Decimal("0.00055")
    assert result.budget.futures_entry_fee == notional * Decimal("0.00075")
    assert result.budget.initial_funds_required == (
        result.budget.opening_cash_outflow + result.budget.futures_closing_hold
    )
    assert result.budget.within_limits


async def test_unknown_bybit_hold_is_not_silently_zero_and_needs_no_book_requests():
    service, route, context, adapter = await setup(future_exchange=Exchange.BYBIT)
    result = await service.size(
        route,
        context,
        parameters(),
        futures_fee_rate=Decimal("0.00075"),
        futures_taker_rate=Decimal("0.00075"),
    )
    assert result.status == "FEES_NOT_CONFIGURED" and result.budget is None
    assert not adapter.calls
