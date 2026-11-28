from __future__ import annotations

from decimal import Decimal

from funding_terminal.domain.enums import BasisScenario, EconomicsStatus, FundingScenario
from funding_terminal.domain.funding import DataQuality
from funding_terminal.domain.strategy_economics import (
    STANDARD_HOLDING_DAYS,
    StrategyEconomicsInput,
    calculate_basis_pnl,
    calculate_scenario,
    calculate_strategy_economics,
)


def test_funding_income_uses_events_per_day() -> None:
    result = calculate_scenario(
        _input(futures_notional=Decimal("2000"), events_per_day=Decimal("2")),
        holding_days=Decimal("5"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.expected_events == Decimal("10")
    assert result.funding_income == Decimal("2.0000")


def test_conservative_funding_preserves_negative_sign() -> None:
    result = calculate_scenario(
        _input(
            futures_notional=Decimal("2000"),
            funding_mean_rate=Decimal("-0.0001"),
            funding_median_rate=Decimal("-0.0002"),
            events_per_day=Decimal("2"),
        ),
        holding_days=Decimal("5"),
        funding_scenario=FundingScenario.CONSERVATIVE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.funding_rate_per_event == Decimal("-0.0002")
    assert result.funding_income == Decimal("-4.0000")


def test_standard_period_comparison_is_available() -> None:
    result = calculate_strategy_economics(
        _input(),
        holding_days=Decimal("7"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert tuple(item.holding_days for item in result.comparison) == STANDARD_HOLDING_DAYS


def test_entry_spot_fee_is_subtracted_once() -> None:
    result = calculate_scenario(
        _input(
            funding_mean_rate=Decimal("0"),
            spot_entry_fee=Decimal("2"),
            futures_entry_fee=Decimal("0"),
            spot_exit_fee_rate=Decimal("0"),
            futures_exit_fee_rate=Decimal("0"),
        ),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.entry_fees == Decimal("2")
    assert result.net_result == Decimal("-2")


def test_vwap_slippage_is_not_subtracted_again() -> None:
    result = calculate_scenario(
        _input(
            spot_entry_price=Decimal("100.10"),
            futures_entry_price=Decimal("100.10"),
            entry_basis_rate=Decimal("0"),
            funding_mean_rate=Decimal("0"),
            spot_entry_fee=Decimal("2"),
            futures_entry_fee=Decimal("1"),
            spot_exit_fee_rate=Decimal("0"),
            futures_exit_fee_rate=Decimal("0"),
        ),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.basis_pnl == Decimal("0.00")
    assert result.net_result == Decimal("-3.00")


def test_unchanged_basis_has_no_basis_pnl_for_matched_hedge() -> None:
    result = calculate_scenario(
        _input(
            spot_entry_price=Decimal("100"),
            futures_entry_price=Decimal("101"),
            entry_basis_rate=Decimal("0.01"),
            funding_mean_rate=Decimal("0"),
        ),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.basis_pnl == Decimal("0.00")


def test_convergence_and_adverse_basis_pnl() -> None:
    economics_input = _input(
        spot_entry_price=Decimal("100"),
        futures_entry_price=Decimal("101"),
        entry_basis_rate=Decimal("0.01"),
        funding_mean_rate=Decimal("0"),
        adverse_basis_change_rate=Decimal("0.005"),
    )

    convergence = calculate_scenario(
        economics_input,
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.CONVERGENCE,
    )
    adverse = calculate_scenario(
        economics_input,
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.ADVERSE,
    )

    assert convergence.basis_pnl == Decimal("20")
    assert adverse.basis_pnl == Decimal("-10.000")


def test_matched_hedge_basis_pnl_is_price_move_invariant() -> None:
    values = {
        calculate_basis_pnl(
            spot_entry_price=Decimal("100"),
            futures_entry_price=Decimal("101"),
            spot_quantity=Decimal("20"),
            futures_quantity=Decimal("20"),
            exit_basis_rate=Decimal("0"),
            exit_spot_move_rate=move,
        )
        for move in (Decimal("-0.2"), Decimal("0"), Decimal("0.2"))
    }

    assert values == {Decimal("20.0")}


def test_hedge_mismatch_keeps_price_move_exposure() -> None:
    flat = calculate_basis_pnl(
        spot_entry_price=Decimal("100"),
        futures_entry_price=Decimal("101"),
        spot_quantity=Decimal("20"),
        futures_quantity=Decimal("19"),
        exit_basis_rate=Decimal("0"),
        exit_spot_move_rate=Decimal("0"),
    )
    up = calculate_basis_pnl(
        spot_entry_price=Decimal("100"),
        futures_entry_price=Decimal("101"),
        spot_quantity=Decimal("20"),
        futures_quantity=Decimal("19"),
        exit_basis_rate=Decimal("0"),
        exit_spot_move_rate=Decimal("0.1"),
    )

    assert flat == Decimal("19")
    assert up == Decimal("29.0")


def test_break_even_days_uses_total_round_trip_fees() -> None:
    result = calculate_scenario(
        _input(
            spot_notional=Decimal("1000"),
            futures_notional=Decimal("1000"),
            funding_mean_rate=Decimal("0.001"),
            events_per_day=Decimal("1"),
            spot_entry_fee=Decimal("2"),
            futures_entry_fee=Decimal("1"),
            spot_exit_fee_rate=Decimal("0.001"),
            futures_exit_fee_rate=Decimal("0.001"),
        ),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.total_fees == Decimal("5.000")
    assert result.break_even_days == Decimal("5")


def test_break_even_days_unavailable_for_non_positive_daily_funding() -> None:
    zero = calculate_scenario(
        _input(funding_mean_rate=Decimal("0")),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )
    negative = calculate_scenario(
        _input(funding_mean_rate=Decimal("-0.001")),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert zero.break_even_days is None
    assert negative.break_even_days is None


def test_return_on_used_capital_uses_spot_quote_plus_futures_margin() -> None:
    result = calculate_scenario(
        _input(
            futures_notional=Decimal("1000"),
            funding_mean_rate=Decimal("0.001"),
            events_per_day=Decimal("10"),
            used_capital=Decimal("1500"),
            total_available_capital=Decimal("5000"),
        ),
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.funding_income == Decimal("10.000")
    assert result.return_on_used_capital == Decimal("0.006666666666666666666666666667")
    assert result.return_on_total_capital == Decimal("0.002")


def test_insufficient_funding_history_marks_selected_unavailable() -> None:
    result = calculate_strategy_economics(
        _input(funding_data_quality=DataQuality.INSUFFICIENT),
        holding_days=Decimal("7"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )

    assert result.selected.status == EconomicsStatus.UNAVAILABLE
    assert "Insufficient funding history." in result.warnings


def test_stale_funding_blocks_all_economics_scenarios() -> None:
    result = calculate_strategy_economics(
        _input(funding_data_quality=DataQuality.STALE),
        holding_days=Decimal("7"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )
    assert result.selected.status == EconomicsStatus.UNAVAILABLE
    assert all(row.status == EconomicsStatus.UNAVAILABLE for row in result.scenarios)
    assert "Funding data is stale." in result.warnings


def _input(
    *,
    spot_entry_price: Decimal = Decimal("100"),
    futures_entry_price: Decimal = Decimal("100"),
    spot_quantity: Decimal = Decimal("20"),
    futures_quantity: Decimal = Decimal("20"),
    spot_notional: Decimal = Decimal("2000"),
    futures_notional: Decimal = Decimal("2000"),
    futures_margin: Decimal = Decimal("1000"),
    entry_basis_rate: Decimal = Decimal("0"),
    funding_mean_rate: Decimal = Decimal("0.0001"),
    funding_median_rate: Decimal = Decimal("0.0001"),
    events_per_day: Decimal = Decimal("3"),
    funding_data_quality: DataQuality = DataQuality.GOOD,
    spot_entry_fee: Decimal = Decimal("0"),
    spot_exit_fee_rate: Decimal = Decimal("0"),
    futures_entry_fee: Decimal = Decimal("0"),
    futures_exit_fee_rate: Decimal = Decimal("0"),
    used_capital: Decimal = Decimal("3000"),
    total_available_capital: Decimal = Decimal("5000"),
    adverse_basis_change_rate: Decimal = Decimal("0.005"),
    marginal_net_return_rate: Decimal = Decimal("0.001"),
) -> StrategyEconomicsInput:
    return StrategyEconomicsInput(
        route_id=1,
        spot_entry_price=spot_entry_price,
        futures_entry_price=futures_entry_price,
        spot_quantity=spot_quantity,
        futures_quantity=futures_quantity,
        spot_notional=spot_notional,
        futures_notional=futures_notional,
        futures_margin=futures_margin,
        entry_basis_rate=entry_basis_rate,
        funding_mean_rate=funding_mean_rate,
        funding_median_rate=funding_median_rate,
        events_per_day=events_per_day,
        funding_data_quality=funding_data_quality,
        spot_entry_fee=spot_entry_fee,
        spot_exit_fee_rate=spot_exit_fee_rate,
        futures_entry_fee=futures_entry_fee,
        futures_exit_fee_rate=futures_exit_fee_rate,
        used_capital=used_capital,
        total_available_capital=total_available_capital,
        adverse_basis_change_rate=adverse_basis_change_rate,
        marginal_net_return_rate=marginal_net_return_rate,
    )
