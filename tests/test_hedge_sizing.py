from __future__ import annotations

from decimal import Decimal

from funding_terminal.domain.enums import (
    CapitalBottleneck,
    Exchange,
    ExecutionMode,
    ExecutionSide,
    FeeDeductionAsset,
    HedgeSizingStatus,
)
from funding_terminal.domain.hedge_sizing import (
    CapitalInput,
    HedgeSizingInput,
    InstrumentFilterInput,
    calculate_max_feasible_hedge,
    ceil_to_step,
    floor_to_step,
    spot_trade_quote_budget_for_cap,
)
from funding_terminal.domain.market import ExecutionEstimate


def test_base_fee_reduces_net_spot_quantity_to_hedge() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("1000"),
            spot_quote_used=Decimal("1000"),
            spot_base=Decimal("1000"),
            futures_base=Decimal("999"),
            spot_fee_rate=Decimal("0.001"),
            fee_asset=FeeDeductionAsset.BASE,
        )
    )

    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.gross_spot_base_quantity == Decimal("1000")
    assert result.spot_fee == Decimal("1.000")
    assert result.net_spot_base_quantity == Decimal("999.000")
    assert result.futures_quantity == Decimal("999.000")


def test_quote_fee_reduces_trade_quote_so_budget_includes_fee() -> None:
    trade_quote = spot_trade_quote_budget_for_cap(
        Decimal("1000"),
        Decimal("0.001"),
        FeeDeductionAsset.QUOTE,
    )

    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("1000"),
            spot_quote_used=trade_quote,
            spot_base=trade_quote,
            futures_base=trade_quote,
            spot_fee_rate=Decimal("0.001"),
            fee_asset=FeeDeductionAsset.QUOTE,
        )
    )

    assert trade_quote == Decimal("1000") / Decimal("1.001")
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.spot_quote_used == Decimal("1000.000000000000000000000000")
    assert result.net_spot_base_quantity == trade_quote


def test_two_x_margin_capacity_allows_matching_short() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("2400"),
            spot_quote_used=Decimal("2400"),
            spot_base=Decimal("2400"),
            futures_base=Decimal("2400"),
            futures_margin_limit=Decimal("1400"),
            leverage=2,
        )
    )

    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_notional == Decimal("2400")
    assert result.futures_margin_required == Decimal("1200")
    assert result.futures_margin_remaining == Decimal("200")


def test_futures_margin_limit_requests_spot_reduction() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("3000"),
            spot_quote_used=Decimal("3000"),
            spot_base=Decimal("3000"),
            futures_base=Decimal("3000"),
            futures_margin_limit=Decimal("1000"),
            leverage=2,
        )
    )

    assert result.status == HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN
    assert result.suggested_spot_trade_quote_budget is not None
    assert result.suggested_spot_trade_quote_budget < Decimal("3000")


def test_floor_and_ceil_rounding_to_step() -> None:
    assert floor_to_step(Decimal("1000.37"), Decimal("1")) == Decimal("1000")
    assert ceil_to_step(Decimal("1000.37"), Decimal("1")) == Decimal("1001")

    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("1000.37"),
            spot_quote_used=Decimal("1000.37"),
            spot_base=Decimal("1000.37"),
            futures_base=Decimal("1000.37"),
            futures_step=Decimal("1"),
            mismatch_rate=Decimal("0.01"),
        )
    )

    assert result.futures_quantity == Decimal("1000")
    assert result.delta_base == Decimal("0.37")


def test_cross_exchange_does_not_use_spot_venue_capital_for_futures_margin() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_exchange=Exchange.BINANCE,
            futures_exchange=Exchange.BYBIT,
            spot_budget=Decimal("2500"),
            spot_quote_used=Decimal("2500"),
            spot_base=Decimal("2500"),
            futures_base=Decimal("2500"),
            spot_available=Decimal("2500"),
            futures_available=Decimal("1000"),
            futures_margin_limit=Decimal("1000"),
            leverage=2,
        )
    )

    assert result.status == HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN


def test_same_exchange_uses_independent_spot_and_futures_wallets() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_exchange=Exchange.BINANCE,
            futures_exchange=Exchange.BINANCE,
            spot_budget=Decimal("3000"),
            spot_quote_used=Decimal("3000"),
            spot_base=Decimal("3000"),
            futures_base=Decimal("3000"),
            spot_available=Decimal("4000"),
            futures_available=Decimal("4000"),
            reserve=Decimal("500"),
            futures_margin_limit=Decimal("1500"),
            leverage=2,
        )
    )

    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.spot_quote_used == Decimal("3000")
    assert result.futures_margin_required == Decimal("1500")
    assert result.total_capital_used == Decimal("4500")
    assert result.capital_bottleneck == CapitalBottleneck.FUTURES_MARGIN


def test_min_quantity_or_notional_marks_infeasible() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("4"),
            spot_quote_used=Decimal("4"),
            spot_base=Decimal("4"),
            futures_base=Decimal("4"),
            spot_min_notional=Decimal("5"),
        )
    )

    assert result.status == HedgeSizingStatus.BELOW_MIN_NOTIONAL


def test_hedge_mismatch_above_threshold_is_reported() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=Decimal("1004"),
            spot_quote_used=Decimal("1004"),
            spot_base=Decimal("1004"),
            futures_base=Decimal("1004"),
            futures_step=Decimal("10"),
            mismatch_rate=Decimal("0.001"),
        )
    )

    assert result.status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH
    assert result.futures_quantity == Decimal("1000")
    assert result.delta_mismatch_rate == Decimal("4") / Decimal("1004")


def _sizing_input(
    *,
    spot_exchange: Exchange = Exchange.BINANCE,
    futures_exchange: Exchange = Exchange.BINANCE,
    spot_budget: Decimal,
    spot_quote_used: Decimal,
    spot_base: Decimal,
    futures_base: Decimal,
    spot_fee_rate: Decimal = Decimal("0"),
    fee_asset: FeeDeductionAsset = FeeDeductionAsset.BASE,
    spot_available: Decimal = Decimal("10000"),
    futures_available: Decimal = Decimal("10000"),
    reserve: Decimal = Decimal("0"),
    futures_margin_limit: Decimal = Decimal("10000"),
    leverage: int = 1,
    spot_step: Decimal | None = None,
    futures_step: Decimal | None = None,
    spot_min_notional: Decimal | None = None,
    mismatch_rate: Decimal = Decimal("0.001"),
) -> HedgeSizingInput:
    return HedgeSizingInput(
        route_id=1,
        spot_exchange=spot_exchange,
        futures_exchange=futures_exchange,
        spot_budget_requested=spot_budget,
        spot_budget_available=spot_budget,
        spot_execution=_buy(spot_quote_used, spot_base),
        futures_execution=_sell(futures_base),
        spot_capital=CapitalInput(
            exchange=spot_exchange,
            available_capital_usdt=spot_available,
            spot_budget_limit=spot_budget,
            futures_margin_budget_limit=futures_margin_limit,
            reserve_usdt=reserve,
        ),
        futures_capital=CapitalInput(
            exchange=futures_exchange,
            available_capital_usdt=futures_available,
            spot_budget_limit=spot_budget,
            futures_margin_budget_limit=futures_margin_limit,
            reserve_usdt=reserve,
        ),
        spot_filter=InstrumentFilterInput(
            quantity_step_size=spot_step,
            minimum_quantity=None,
            minimum_notional=spot_min_notional,
        ),
        futures_filter=InstrumentFilterInput(
            quantity_step_size=futures_step,
            minimum_quantity=None,
            minimum_notional=None,
        ),
        spot_fee_rate=spot_fee_rate,
        fee_deduction_asset=fee_asset,
        leverage=leverage,
        max_hedge_mismatch_rate=mismatch_rate,
        execution_mode=ExecutionMode.TAKER,
    )


def _buy(quote_used: Decimal, base: Decimal) -> ExecutionEstimate:
    price = quote_used / base
    return ExecutionEstimate(
        side=ExecutionSide.BUY,
        requested_quote_notional=quote_used,
        requested_base_quantity=None,
        filled_base_quantity=base,
        vwap_price=price,
        best_price=price,
        slippage_rate=Decimal("0"),
        quote_used=quote_used,
        levels_consumed=1,
        fully_fillable=True,
    )


def _sell(base: Decimal) -> ExecutionEstimate:
    return ExecutionEstimate(
        side=ExecutionSide.SELL,
        requested_quote_notional=None,
        requested_base_quantity=base,
        filled_base_quantity=base,
        vwap_price=Decimal("1"),
        best_price=Decimal("1"),
        slippage_rate=Decimal("0"),
        quote_used=base,
        levels_consumed=1,
        fully_fillable=True,
    )
