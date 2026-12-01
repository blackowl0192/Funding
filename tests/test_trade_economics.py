from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_stable_funding import venue
from test_strategy_economics import _input
from test_trade_budget import parameters
from test_trade_calculator_service import calculator

from funding_terminal.domain.enums import (
    BasisScenario,
    FeeDeductionAsset,
    FundingScenario,
    MarketType,
)
from funding_terminal.domain.funding import DataQuality
from funding_terminal.domain.hedge_sizing import floor_to_step
from funding_terminal.domain.strategy_economics import calculate_scenario
from funding_terminal.domain.trade_economics import (
    FundingProjection,
    TradeEconomicsParameters,
    calculate_payback,
    calculate_trade_economics,
    ceil_payments,
    scheduled_payments,
)

D = Decimal


def test_payment_ceiling_does_not_lose_last_decimal_digit_at_integer_boundary():
    assert ceil_payments(D("3.0000000000000000000000000001"), D(1)) == 4
    assert ceil_payments(D("3"), D(1)) == 3
    assert ceil_payments(D("0"), D(1)) == 0


async def opening(*, base_fee=False, history_rate="0.0002", current_rate="0.0003", **options):
    service, adapter = await calculator(
        spot_fee="0.001",
        deduction=FeeDeductionAsset.BASE if base_fee else FeeDeductionAsset.QUOTE,
        **options,
    )
    fees = await service.fees.list_schedules()

    async def schedules():
        return tuple(
            replace(f, taker_base_fee=D("0.0005"), maker_base_fee=D("0.0005"))
            if f.market_type == MarketType.PERPETUAL
            else f
            for f in fees
        )

    native = venue("ADA", rate=history_rate, instrument_id=20)
    native = replace(
        native,
        current=replace(
            native.current,
            last_funding_rate=D(current_rate),
            updated_at=datetime.now(UTC),
            next_funding_time=datetime.now(UTC) + timedelta(hours=2),
        ),
    )

    async def scan(filters):
        from types import SimpleNamespace

        return SimpleNamespace(venues=(native,))

    service.fees.list_schedules, service.scanner.scan = schedules, scan
    (result,) = await service.calculate("ADA", parameters(total_budget="900.675", reserve_rate="0"))
    now = result.calculated_at
    result = replace(
        result,
        funding=replace(
            native,
            current=replace(
                native.current, updated_at=now, next_funding_time=now + timedelta(hours=2)
            ),
        ),
    )
    return result, service, adapter


def economics(result, **changes):
    return calculate_trade_economics(
        result,
        TradeEconomicsParameters(**changes),
        current_stale_seconds=300,
        now=result.calculated_at,
    )


async def test_four_fees_payment_income_and_discrete_payback():
    result, _, _ = await opening()
    full = economics(result)
    assert full.assumptions and full.limitations
    assert full.current_funding_stale_seconds == 300
    costs = full.costs
    assert result.computation.result.futures_notional == D(450)
    assert (
        costs.spot_entry_fee,
        costs.futures_entry_fee,
        costs.spot_exit_fee,
        costs.futures_exit_fee,
    ) == (D("0.45"), D("0.225"), D("0.45"), D("0.225"))
    assert costs.total_fees == D("1.35")
    current = full.scenario("CURRENT")
    assert current.income_per_payment == D("0.135") and current.daily_income == D("0.405")
    assert current.fee_payback.payments == 10
    assert current.fee_payback.at - full.evaluated_at == timedelta(hours=74)


def test_fractional_payment_count_is_always_rounded_up():
    now = datetime.now(UTC)
    projection = FundingProjection(
        "CURRENT", D("0.0008"), D("0.000266666666666"), D(8), now + timedelta(hours=2)
    )
    result = calculate_payback(D("1.35"), D("0.36"), D("0.12"), projection, now=now)
    assert result.payments == 12 and result.at - now == timedelta(hours=90)


def test_funding_uses_notional_not_two_times_margin():
    result = calculate_scenario(
        _input(
            futures_notional=D(600),
            futures_margin=D(300),
            funding_mean_rate=D("0.0003"),
            events_per_day=D(1),
        ),
        holding_days=D(1),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )
    assert result.funding_income == D("0.18")


@pytest.mark.parametrize("interval", [1, 2, 4, 8])
async def test_same_daily_income_same_continuous_payback_but_different_payments(interval):
    result, _, _ = await opening()
    snapshot = replace(
        result.funding.current,
        funding_interval_hours=D(interval),
        last_funding_rate=D("0.0009") * interval / 24,
        next_funding_time=result.calculated_at + timedelta(minutes=30),
    )
    full = economics(replace(result, funding=replace(result.funding, current=snapshot)))
    current = full.scenario("CURRENT")
    assert current.daily_income == D("0.405")
    assert current.fee_payback.continuous_days == D("1.35") / D("0.405")
    assert current.fee_payback.payments == int(
        (D(80) / interval).to_integral_value(rounding="ROUND_CEILING")
    )


@pytest.mark.parametrize("rate", ["0", "-0.0003"])
async def test_zero_and_negative_funding_have_no_fee_payback(rate):
    result, _, _ = await opening(current_rate=rate)
    current = economics(result).scenario("CURRENT")
    assert current.daily_income <= 0
    assert current.fee_payback.payments is None
    assert current.fee_payback.continuous_days is None and current.fee_payback.at is None


async def test_historical_daily_funding_conservative_and_minimum_required_rate():
    result, _, _ = await opening()
    full = economics(result, holding_days=D(5))
    historical, conservative = full.scenario("HISTORICAL"), full.scenario("CONSERVATIVE")
    assert historical.projection.daily_rate == D("0.0006")
    assert historical.daily_income == D("0.27")
    assert historical.fee_payback.continuous_days == 5
    assert conservative.projection.daily_rate == D("0.0003")
    assert conservative.daily_income == D("0.135")
    assert conservative.fee_payback.continuous_days == 10
    assert full.required.daily_fee_rate == D("0.0006")
    assert full.required.equivalent_payment_fee_rate == D("0.0002")


async def test_negative_history_is_not_scaled_toward_zero():
    result, _, _ = await opening(history_rate="-0.0002")
    full = economics(result, conservative_factor=D("0.5"))
    assert full.scenario("HISTORICAL").daily_income == D("-0.27")
    assert full.scenario("CONSERVATIVE").daily_income == D("-0.27")


@pytest.mark.parametrize(
    "basis,expected", [(BasisScenario.UNCHANGED, "8.65"), (BasisScenario.ADVERSE, "3.65")]
)
def test_net_result_uses_two_leg_pnl_once(basis, expected):
    result = calculate_scenario(
        _input(
            spot_quantity=D(1),
            futures_quantity=D(1),
            spot_entry_price=D(100),
            futures_entry_price=D(100),
            spot_notional=D(100),
            futures_notional=D(100),
            entry_basis_rate=D(0),
            adverse_basis_change_rate=D("0.05"),
            spot_entry_fee=D("1.35"),
            futures_entry_fee=D(0),
            spot_exit_fee_rate=D(0),
            futures_exit_fee_rate=D(0),
            funding_mean_rate=D("0.1"),
            events_per_day=D(1),
        ),
        holding_days=D(1),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=basis,
    )
    assert result.net_result == D(expected)


async def test_current_forecasts_count_actual_future_settlements_and_bounds():
    result, _, _ = await opening()
    full = economics(result, holding_days=D("0.05"))
    assert full.forecast("CURRENT", D("0.05")).result.funding_income == 0
    assert full.required.scheduled_payments == 0
    assert full.required.scheduled_payment_fee_rate is None
    start = result.calculated_at
    assert scheduled_payments(start, start + timedelta(hours=2), D(8), D(1)) == 3
    assert scheduled_payments(start, start + timedelta(hours=2), D(8), D("0.083333")) == 0
    assert scheduled_payments(start, start, D(8), D(1)) is None


async def test_partial_history_never_falls_back_to_current_rate():
    result, _, _ = await opening(current_rate="0.01")
    history = replace(
        result.funding.history,
        windows=tuple(
            replace(w, quality=DataQuality.PARTIAL, mean_daily=None)
            for w in result.funding.history.windows
        ),
    )
    full = economics(replace(result, funding=replace(result.funding, history=history)))
    assert full.scenario("CURRENT").projection.available
    assert not full.scenario("HISTORICAL").projection.available
    assert not full.scenario("CONSERVATIVE").projection.available
    assert full.forecast("HISTORICAL", D(7)) is None


async def test_schedule_change_does_not_rewrite_realized_daily_history():
    result, _, _ = await opening()
    old = economics(result).scenario("HISTORICAL")
    current = replace(
        result.funding.current,
        funding_interval_hours=D(1),
        next_funding_time=result.calculated_at + timedelta(minutes=30),
    )
    new = economics(replace(result, funding=replace(result.funding, current=current))).scenario(
        "HISTORICAL"
    )
    assert old.daily_income == new.daily_income == D("0.27")
    assert old.fee_payback.continuous_days == new.fee_payback.continuous_days
    assert old.fee_payback.payments != new.fee_payback.payments


async def test_stale_prices_and_stale_current_funding_are_separate():
    result, _, _ = await opening()
    expired = replace(result, expires_at=result.calculated_at - timedelta(seconds=1))
    assert economics(expired).costs is None
    stale_current = replace(
        result.funding.current, updated_at=result.calculated_at - timedelta(hours=1)
    )
    full = economics(replace(result, funding=replace(result.funding, current=stale_current)))
    assert not full.scenario("CURRENT").projection.available
    assert full.scenario("HISTORICAL").projection.available
    assert full.scenario("HISTORICAL").income_per_payment is None
    assert full.scenario("HISTORICAL").fee_payback.at is None


@pytest.mark.parametrize("base_fee", [False, True])
@pytest.mark.parametrize("move", ["-0.2", "0", "0.2"])
async def test_two_leg_net_reconciles_cash_and_residual_inventory(base_fee, move):
    result, _, _ = await opening(base_fee=base_fee)
    full = economics(result, exit_spot_move_rate=D(move))
    row = full.forecast("HISTORICAL", D(7)).result
    s, b, prices = result.computation.result, result.budget, row.exit_prices
    sell = full.immediate_exit.spot_sell_quantity
    dust = s.net_spot_base_quantity - sell
    cash_and_inventory = (
        sell * prices.spot
        - row.spot_exit_fee
        + dust * prices.spot
        - b.spot_notional
        - b.spot_fee_cash
        + s.futures_quantity
        * (result.computation.analysis.futures_estimate.vwap_price - prices.futures)
        - b.futures_entry_fee
        - row.futures_exit_fee
        + row.funding_income
    )
    assert abs(row.net_result - cash_and_inventory) < D("1e-20")
    assert sell == floor_to_step(
        s.net_spot_base_quantity, result.spot_instrument.quantity_step_size
    )
    assert row.spot_exit_fee == sell * prices.spot * result.spot_fee.effective_taker_fee
    assert row.return_on_used_capital == row.net_result / b.position_capital
    assert row.return_on_total_capital == row.net_result / b.total_budget


async def test_immediate_close_uses_opposite_books_and_never_double_subtracts_slippage():
    result, _, _ = await opening()
    book = result.computation.analysis.spot
    from funding_terminal.exchange.base.models import OrderBookLevel

    changed = replace(book, bids=(OrderBookLevel(D(99), D(100)),))
    computation = replace(
        result.computation, analysis=replace(result.computation.analysis, spot=changed)
    )
    result = replace(result, computation=computation)
    full = economics(result)
    immediate = full.immediate_exit
    assert immediate.spot_sell_vwap == 99
    assert immediate.result.spot_pnl == D("-4.5")
    assert immediate.result.net_result == -immediate.result.total_fees - D("4.5")
    assert immediate.execution_drag == D("4.5")
    assert full.scenario("HISTORICAL").execution_payback.cost == immediate.result.total_fees + D(
        "4.5"
    )
    assert full.forecast("HISTORICAL", D(7)).result.basis_pnl == 0


async def test_insufficient_exit_depth_has_no_fictitious_immediate_result():
    result, _, _ = await opening()
    from funding_terminal.exchange.base.models import OrderBookLevel

    book = replace(result.computation.analysis.futures, asks=(OrderBookLevel(D(100), D(1)),))
    result = replace(
        result,
        computation=replace(
            result.computation, analysis=replace(result.computation.analysis, futures=book)
        ),
    )
    full = economics(result)
    assert full.immediate_exit.result is None and not full.instruction_ready
    assert full.scenario("HISTORICAL").execution_payback is None
    assert full.required.daily_execution_rate is None


async def test_wrong_futures_funding_source_and_unreviewed_fee_are_unavailable():
    result, _, _ = await opening()
    wrong = replace(result, funding=replace(result.funding, instrument_id=999))
    assert economics(wrong).costs is None
    wrong = replace(result, spot_fee=replace(result.spot_fee, fee_review_required=True))
    assert economics(wrong).costs is None and not economics(wrong).instruction_ready
