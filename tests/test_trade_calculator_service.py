from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_stable_funding import venue
from test_trade_budget import parameters, setup

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, ExecutionMode, MarketType
from funding_terminal.services.trade_calculator_service import SimpleTradeCalculator


class Db:
    def __init__(self):
        self.revision = 1

    async def fetchval(self, query, *args):
        return self.revision

    @asynccontextmanager
    async def job_lock(self, name):
        yield


class Routes:
    def __init__(self, rows):
        self.rows = rows
        self.gets = 0

    async def list_routes(self, **kwargs):
        return self.rows

    async def get_route(self, route_id):
        self.gets += 1
        return next((row for row in self.rows if row.id == route_id), None)


class Instruments:
    def __init__(self, records):
        self.records = records

    async def get_by_ids(self, ids):
        return tuple(row for row in self.records if row.id in ids)


async def calculator(*, future_exchange=Exchange.BINANCE, **options):
    budget_service, route, context, adapter = await setup(
        future_exchange=future_exchange, **options
    )
    now = datetime.now(UTC)
    spot = replace(
        context.spot_instrument, price_tick_size=Decimal("0.01"), metadata_updated_at=now
    )
    future = replace(
        context.futures_instrument, price_tick_size=Decimal("0.01"), metadata_updated_at=now
    )
    native = venue("ADA", exchange=future_exchange, instrument_id=20)
    native = replace(
        native,
        current=replace(native.current, updated_at=now, next_funding_time=now + timedelta(hours=1)),
    )

    class Scanner:
        async def scan(self, filters):
            return SimpleNamespace(venues=(native,))

        def history_version(self, instrument_id):
            return str(datetime.now(UTC).date()), 1, 95

    service = SimpleTradeCalculator(Db(), None, Settings(), Scanner())
    service.routes = Routes((route,))
    service.instruments = Instruments((spot, future))
    service._prepared_routes = budget_service._sizing._order_books._prepared_routes
    service.books = budget_service._sizing._order_books
    service.books._routes = service.routes
    service.sizing = budget_service._sizing
    service.budgets = budget_service
    fees = (
        context.spot_fee,
        replace(context.spot_fee, exchange=future_exchange, market_type=MarketType.PERPETUAL),
    )

    class Fees:
        async def list_schedules(self):
            return fees

    class Capital:
        async def list_allocations(self):
            return (
                (context.spot_capital,)
                if future_exchange == Exchange.BINANCE
                else (context.spot_capital, context.futures_capital)
            )

    service.fees, service.allocations = Fees(), Capital()

    class Current:
        async def get(self, *args, **kwargs):
            return next(
                (
                    row.current
                    for row in (await service.scanner.scan(None)).venues
                    if row.instrument_id == kwargs.get("futures_instrument_id")
                ),
                None,
            )

    class History:
        async def event_versions(self, ids):
            return dict.fromkeys(ids, (1, 95))

        async def provider_failures(self):
            return {}

    service.current, service.history = Current(), History()
    return service, adapter


async def test_selected_market_calculation_reuses_prepared_route_and_final_vwap():
    service, adapter = await calculator()
    (result,) = await service.calculate("ADA", parameters())
    assert result.instruction_ready
    assert result.computation.result.futures_notional == 450
    assert result.computation.analysis.spot_estimate.requested_base_quantity == Decimal("4.5")
    assert len(adapter.calls) == 2
    assert service.routes.gets == 0


async def test_financial_revision_invalidates_previously_valid_copy():
    service, _ = await calculator()
    (result,) = await service.calculate("ADA", parameters())
    service.remember(result, "inputs")
    assert (await service.validity(result.token, "inputs"))[0]
    service.db.revision = 2
    assert not (await service.validity(result.token, "inputs"))[0]


async def test_budget_input_change_invalidates_copy_even_before_market_expiry():
    service, _ = await calculator()
    (result,) = await service.calculate("ADA", parameters())
    service.remember(result, "budget1000")
    assert not (await service.validity(result.token, "budget2000"))[0]


async def test_expired_and_changed_instrument_metadata_invalidates_copy():
    service, _ = await calculator()
    (result,) = await service.calculate("ADA", parameters())
    service.remember(replace(result, expires_at=datetime.now(UTC) - timedelta(seconds=1)), "same")
    assert not (await service.validity(result.token, "same"))[0]
    service.remember(result, "same")
    service.instruments.records = tuple(
        replace(row, trading_allowed=False) for row in service.instruments.records
    )
    assert not (await service.validity(result.token, "same"))[0]


async def test_revision_changed_during_book_fetch_does_not_return_ready_result():
    service, adapter = await calculator()
    original = adapter.get_order_book

    async def changed(*args, **kwargs):
        service.db.revision += 1
        return await original(*args, **kwargs)

    adapter.get_order_book = changed
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "STALE" and not result.instruction_ready


async def test_failed_book_is_not_cached_forever_and_next_request_can_recover():
    service, adapter = await calculator()
    original = adapter.get_order_book

    async def unavailable(*args, **kwargs):
        from funding_terminal.domain.errors import FundingTerminalError

        raise FundingTerminalError("provider unavailable")

    adapter.get_order_book = unavailable
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "UNAVAILABLE" and not result.instruction_ready
    adapter.get_order_book = original
    (recovered,) = await service.calculate("ADA", parameters())
    assert recovered.instruction_ready


async def test_maker_is_conditional_no_copy_instruction():
    service, _ = await calculator()
    (result,) = await service.calculate("ADA", parameters(spot_execution=ExecutionMode.MAKER))
    assert result.status == "WARNING" and not result.instruction_ready
    assert any("Maker" in warning for warning in result.warnings)


async def test_cross_venue_requires_identity_confirmation_before_fetching_books():
    service, adapter = await calculator(future_exchange=Exchange.BYBIT)
    (result,) = await service.calculate("ADA", parameters(bybit_order_cost_fee_rate="0.00055"))
    assert result.status == "UNAVAILABLE" and not adapter.calls
    (result,) = await service.calculate(
        "ADA", parameters(cross_asset_confirmed=True, bybit_order_cost_fee_rate="0.00055")
    )
    assert result.status == "WARNING" and not result.instruction_ready
    (confirmed,) = await service.calculate(
        "ADA",
        parameters(
            cross_asset_confirmed=True,
            bybit_order_cost_fee_rate="0.00055",
            bybit_order_cost_confirmed=True,
        ),
    )
    assert confirmed.instruction_ready
    assert confirmed.funding.exchange == Exchange.BYBIT
    assert confirmed.computation.route.futures_instrument_id == 20


async def test_inactive_instrument_never_fetches_books():
    service, adapter = await calculator()
    service.instruments.records = tuple(
        replace(row, trading_allowed=False) for row in service.instruments.records
    )
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "UNAVAILABLE" and not adapter.calls


async def test_unknown_multiplier_is_blocked_not_guessed_from_symbol():
    service, adapter = await calculator()
    service.routes.rows = tuple(replace(row, base_asset="1000ADA") for row in service.routes.rows)
    service.instruments.records = tuple(
        replace(row, base_asset="1000ADA") for row in service.instruments.records
    )
    (result,) = await service.calculate("1000ADA", parameters())
    assert result.status == "UNAVAILABLE" and not adapter.calls
    assert any("множитель" in warning for warning in result.warnings)


async def test_comparison_uses_at_most_four_books_and_native_funding_fees_filters():
    service, adapter = await calculator(future_exchange=Exchange.BYBIT)
    original = service.routes.rows[0]
    service.routes.rows = (
        original,
        replace(original, id=2, futures_exchange=Exchange.BINANCE, futures_instrument_id=21),
        replace(original, id=3, spot_exchange=Exchange.BYBIT, spot_instrument_id=11),
        replace(
            original,
            id=4,
            spot_exchange=Exchange.BYBIT,
            spot_instrument_id=11,
            futures_exchange=Exchange.BINANCE,
            futures_instrument_id=21,
        ),
    )
    spot, future = service.instruments.records
    service.instruments.records = (
        spot,
        replace(spot, id=11, exchange=Exchange.BYBIT),
        future,
        replace(future, id=21, exchange=Exchange.BINANCE, quantity_step_size=Decimal("0.01")),
    )
    saved = (await service.scanner.scan(None)).venues[0]
    saved = replace(saved, spot_exchanges=(Exchange.BINANCE, Exchange.BYBIT))
    binance = replace(
        saved,
        instrument_id=21,
        exchange=Exchange.BINANCE,
        current=replace(
            saved.current,
            exchange=Exchange.BINANCE,
            futures_instrument_id=21,
            last_funding_rate=Decimal("0.0002"),
        ),
    )

    async def scan(filters):
        return SimpleNamespace(venues=(saved, binance))

    base_fee = (await service.fees.list_schedules())[0]
    fees = tuple(
        replace(
            base_fee,
            exchange=exchange,
            market_type=market,
            taker_base_fee=Decimal("0.00075") if exchange == Exchange.BYBIT else Decimal("0.00035"),
        )
        for exchange in Exchange
        for market in (MarketType.SPOT, MarketType.PERPETUAL)
    )

    async def schedules():
        return fees

    service.scanner.scan = scan
    service.fees.list_schedules = schedules
    results = await service.calculate(
        "ADA",
        parameters(
            cross_asset_confirmed=True,
            bybit_order_cost_fee_rate="0.00055",
            bybit_order_cost_confirmed=True,
        ),
        compare=True,
    )
    assert len(results) == 4 and len(adapter.calls) == 4
    for result in results:
        assert result.instruction_ready and result.budget.within_limits
        assert result.funding.exchange == result.route.futures_exchange
        assert result.futures_fee.exchange == result.route.futures_exchange
        assert result.futures_fee.market_type == MarketType.PERPETUAL
        assert (
            result.computation.result.futures_quantity
            % result.futures_instrument.quantity_step_size
            == 0
        )
    assert sum(row.duration_seconds for row in results) > 0


async def test_unconfirmed_fee_and_unknown_route_fail_before_any_book_requests():
    service, adapter = await calculator()

    async def no_fees():
        return ()

    service.fees.list_schedules = no_fees
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "FEES_NOT_CONFIGURED" and not adapter.calls
    (result,) = await service.calculate(
        "ADA", parameters().model_copy(update={"futures_instrument_id": 99})
    )
    assert result.status == "UNAVAILABLE" and not adapter.calls


async def test_result_expired_before_batch_completed_is_explicitly_stale():
    service, _ = await calculator()
    calculate_one = service._calculate

    async def expired(*args):
        result = await calculate_one(*args)
        return replace(result, expires_at=datetime.now(UTC) - timedelta(seconds=1))

    service._calculate = expired
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "STALE" and not result.instruction_ready


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity"])
async def test_invalid_native_prices_never_create_ready_instruction(price):
    service, _ = await calculator(futures_price=price)
    (result,) = await service.calculate("ADA", parameters())
    assert result.status == "UNAVAILABLE" and not result.instruction_ready
