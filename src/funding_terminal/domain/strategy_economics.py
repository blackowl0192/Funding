from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from funding_terminal.domain.enums import BasisScenario, EconomicsStatus, FundingScenario
from funding_terminal.domain.funding import DataQuality

ZERO = Decimal("0")
ONE = Decimal("1")
STANDARD_HOLDING_DAYS = (Decimal("1"), Decimal("3"), Decimal("7"), Decimal("14"), Decimal("30"))


@dataclass(frozen=True, slots=True)
class StrategyEconomicsInput:
    route_id: int
    spot_entry_price: Decimal
    futures_entry_price: Decimal
    spot_quantity: Decimal
    futures_quantity: Decimal
    spot_notional: Decimal
    futures_notional: Decimal
    futures_margin: Decimal
    entry_basis_rate: Decimal
    funding_mean_rate: Decimal
    funding_median_rate: Decimal
    events_per_day: Decimal
    funding_data_quality: DataQuality
    spot_entry_fee: Decimal
    spot_exit_fee_rate: Decimal
    futures_entry_fee: Decimal
    futures_exit_fee_rate: Decimal
    used_capital: Decimal
    total_available_capital: Decimal
    adverse_basis_change_rate: Decimal
    marginal_net_return_rate: Decimal
    unavailable_reason: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ScenarioEconomicsResult:
    holding_days: Decimal
    funding_scenario: FundingScenario
    basis_scenario: BasisScenario
    funding_rate_per_event: Decimal
    expected_events: Decimal
    expected_funding_rate_total: Decimal
    funding_income: Decimal
    entry_basis_rate: Decimal
    exit_basis_rate: Decimal
    basis_pnl: Decimal
    spot_entry_fee: Decimal
    spot_exit_fee: Decimal
    futures_entry_fee: Decimal
    futures_exit_fee: Decimal
    entry_fees: Decimal
    exit_fees: Decimal
    total_fees: Decimal
    net_result: Decimal
    return_on_used_capital: Decimal | None
    return_on_total_capital: Decimal | None
    funding_yield_rate: Decimal | None
    fee_drag_rate: Decimal | None
    basis_contribution_rate: Decimal | None
    break_even_days: Decimal | None
    status: EconomicsStatus
    assumptions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StrategyEconomicsResult:
    route_id: int
    selected: ScenarioEconomicsResult
    comparison: tuple[ScenarioEconomicsResult, ...]
    scenarios: tuple[ScenarioEconomicsResult, ...]
    warnings: tuple[str, ...]


def calculate_strategy_economics(
    economics_input: StrategyEconomicsInput,
    *,
    holding_days: Decimal,
    funding_scenario: FundingScenario,
    basis_scenario: BasisScenario,
) -> StrategyEconomicsResult:
    warnings_list = [
        *_quality_warnings(economics_input.funding_data_quality),
        *economics_input.warnings,
    ]
    unavailable_reasons: list[str] = []
    if economics_input.funding_data_quality == DataQuality.INSUFFICIENT:
        unavailable_reasons.append("Insufficient funding history.")
    if economics_input.funding_data_quality == DataQuality.STALE:
        unavailable_reasons.append("Funding data is stale.")
    if economics_input.unavailable_reason:
        unavailable_reasons.append(economics_input.unavailable_reason)
    for reason in unavailable_reasons:
        if reason not in warnings_list:
            warnings_list.append(reason)
    scenarios = tuple(
        calculate_scenario(
            economics_input,
            holding_days=days,
            funding_scenario=funding,
            basis_scenario=basis,
        )
        for days in STANDARD_HOLDING_DAYS
        for funding in FundingScenario
        for basis in BasisScenario
    )
    comparison = tuple(
        calculate_scenario(
            economics_input,
            holding_days=days,
            funding_scenario=FundingScenario.BASE,
            basis_scenario=BasisScenario.UNCHANGED,
        )
        for days in STANDARD_HOLDING_DAYS
    )
    selected = calculate_scenario(
        economics_input,
        holding_days=holding_days,
        funding_scenario=funding_scenario,
        basis_scenario=basis_scenario,
    )
    if unavailable_reasons:
        unavailable_note = " ".join(unavailable_reasons)
        scenarios = tuple(_unavailable(item, unavailable_note) for item in scenarios)
        comparison = tuple(_unavailable(item, unavailable_note) for item in comparison)
        selected = _unavailable(selected, unavailable_note)
    return StrategyEconomicsResult(
        route_id=economics_input.route_id,
        selected=selected,
        comparison=comparison,
        scenarios=scenarios,
        warnings=tuple(warnings_list),
    )


def calculate_scenario(
    economics_input: StrategyEconomicsInput,
    *,
    holding_days: Decimal,
    funding_scenario: FundingScenario,
    basis_scenario: BasisScenario,
    exit_spot_move_rate: Decimal = ZERO,
) -> ScenarioEconomicsResult:
    funding_rate = _funding_rate(economics_input, funding_scenario)
    expected_events = holding_days * economics_input.events_per_day
    funding_rate_total = funding_rate * expected_events
    funding_income = economics_input.futures_notional * funding_rate_total
    exit_basis = _exit_basis(economics_input, basis_scenario)
    basis_pnl = calculate_basis_pnl(
        spot_entry_price=economics_input.spot_entry_price,
        futures_entry_price=economics_input.futures_entry_price,
        spot_quantity=economics_input.spot_quantity,
        futures_quantity=economics_input.futures_quantity,
        exit_basis_rate=exit_basis,
        exit_spot_move_rate=exit_spot_move_rate,
    )
    spot_exit_fee = economics_input.spot_notional * economics_input.spot_exit_fee_rate
    futures_exit_fee = economics_input.futures_notional * economics_input.futures_exit_fee_rate
    entry_fees = economics_input.spot_entry_fee + economics_input.futures_entry_fee
    exit_fees = spot_exit_fee + futures_exit_fee
    total_fees = entry_fees + exit_fees
    net_result = funding_income + basis_pnl - total_fees
    daily_funding_income = (
        economics_input.futures_notional * funding_rate * economics_input.events_per_day
    )
    break_even = total_fees / daily_funding_income if daily_funding_income > ZERO else None
    return ScenarioEconomicsResult(
        holding_days=holding_days,
        funding_scenario=funding_scenario,
        basis_scenario=basis_scenario,
        funding_rate_per_event=funding_rate,
        expected_events=expected_events,
        expected_funding_rate_total=funding_rate_total,
        funding_income=funding_income,
        entry_basis_rate=economics_input.entry_basis_rate,
        exit_basis_rate=exit_basis,
        basis_pnl=basis_pnl,
        spot_entry_fee=economics_input.spot_entry_fee,
        spot_exit_fee=spot_exit_fee,
        futures_entry_fee=economics_input.futures_entry_fee,
        futures_exit_fee=futures_exit_fee,
        entry_fees=entry_fees,
        exit_fees=exit_fees,
        total_fees=total_fees,
        net_result=net_result,
        return_on_used_capital=_ratio(net_result, economics_input.used_capital),
        return_on_total_capital=_ratio(net_result, economics_input.total_available_capital),
        funding_yield_rate=_ratio(funding_income, economics_input.used_capital),
        fee_drag_rate=_ratio(total_fees, economics_input.used_capital),
        basis_contribution_rate=_ratio(basis_pnl, economics_input.used_capital),
        break_even_days=break_even,
        status=_status(net_result, economics_input),
        assumptions=(
            "Funding uses entry futures notional as planning approximation.",
            "Exit fees use entry notional because exact exit prices are unknown.",
            "Entry VWAP already includes spread and slippage; slippage is not subtracted again.",
        ),
    )


def calculate_basis_pnl(
    *,
    spot_entry_price: Decimal,
    futures_entry_price: Decimal,
    spot_quantity: Decimal,
    futures_quantity: Decimal,
    exit_basis_rate: Decimal,
    exit_spot_move_rate: Decimal = ZERO,
) -> Decimal:
    exit_spot_price = spot_entry_price * (ONE + exit_spot_move_rate)
    exit_futures_price = exit_spot_price * (ONE + exit_basis_rate)
    spot_pnl = spot_quantity * (exit_spot_price - spot_entry_price)
    futures_pnl = futures_quantity * (futures_entry_price - exit_futures_price)
    return spot_pnl + futures_pnl


def _funding_rate(
    economics_input: StrategyEconomicsInput,
    scenario: FundingScenario,
) -> Decimal:
    if scenario == FundingScenario.CONSERVATIVE:
        return min(economics_input.funding_mean_rate, economics_input.funding_median_rate)
    return economics_input.funding_mean_rate


def _exit_basis(
    economics_input: StrategyEconomicsInput,
    scenario: BasisScenario,
) -> Decimal:
    if scenario == BasisScenario.CONVERGENCE:
        return ZERO
    if scenario == BasisScenario.ADVERSE:
        return economics_input.entry_basis_rate + economics_input.adverse_basis_change_rate
    return economics_input.entry_basis_rate


def _ratio(value: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator <= ZERO:
        return None
    return value / denominator


def _status(
    net_result: Decimal,
    economics_input: StrategyEconomicsInput,
) -> EconomicsStatus:
    rate = _ratio(net_result, economics_input.used_capital)
    if rate is None:
        return EconomicsStatus.UNAVAILABLE
    if rate >= economics_input.marginal_net_return_rate:
        return EconomicsStatus.POSITIVE
    if rate <= -economics_input.marginal_net_return_rate:
        return EconomicsStatus.NEGATIVE
    return EconomicsStatus.MARGINAL


def _quality_warnings(data_quality: DataQuality) -> tuple[str, ...]:
    if data_quality == DataQuality.INSUFFICIENT:
        return ("Insufficient funding history.",)
    if data_quality == DataQuality.STALE:
        return ("Funding data is stale.",)
    if data_quality == DataQuality.PARTIAL:
        return ("Funding data is partial.",)
    return ()


def _unavailable(
    result: ScenarioEconomicsResult,
    warning: str,
) -> ScenarioEconomicsResult:
    return ScenarioEconomicsResult(
        holding_days=result.holding_days,
        funding_scenario=result.funding_scenario,
        basis_scenario=result.basis_scenario,
        funding_rate_per_event=result.funding_rate_per_event,
        expected_events=result.expected_events,
        expected_funding_rate_total=result.expected_funding_rate_total,
        funding_income=result.funding_income,
        entry_basis_rate=result.entry_basis_rate,
        exit_basis_rate=result.exit_basis_rate,
        basis_pnl=result.basis_pnl,
        spot_entry_fee=result.spot_entry_fee,
        spot_exit_fee=result.spot_exit_fee,
        futures_entry_fee=result.futures_entry_fee,
        futures_exit_fee=result.futures_exit_fee,
        entry_fees=result.entry_fees,
        exit_fees=result.exit_fees,
        total_fees=result.total_fees,
        net_result=result.net_result,
        return_on_used_capital=result.return_on_used_capital,
        return_on_total_capital=result.return_on_total_capital,
        funding_yield_rate=result.funding_yield_rate,
        fee_drag_rate=result.fee_drag_rate,
        basis_contribution_rate=result.basis_contribution_rate,
        break_even_days=result.break_even_days,
        status=EconomicsStatus.UNAVAILABLE,
        assumptions=(*result.assumptions, warning),
    )
