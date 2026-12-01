from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, HedgeSizingStatus
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.domain.trade_calculator import (
    CalculationStatus,
    OpeningBudget,
    TradeParameters,
    opening_budget,
)
from funding_terminal.services.hedge_sizing_service import (
    HedgeSizingComputation,
    HedgeSizingContext,
    HedgeSizingService,
)

MAX_BUDGET_TRIALS = 32


@dataclass(frozen=True, slots=True)
class BudgetSizingOutcome:
    computation: HedgeSizingComputation | None
    budget: OpeningBudget | None
    status: CalculationStatus
    trials: int
    warnings: tuple[str, ...] = ()


def sizing_status_for_ui(status: HedgeSizingStatus) -> CalculationStatus:
    if status == HedgeSizingStatus.FEASIBLE:
        return "CALCULATED"
    if status in {
        HedgeSizingStatus.LIMITED_BY_SPOT_CAPITAL,
        HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN,
    }:
        return "INSUFFICIENT_CAPITAL"
    if status in {
        HedgeSizingStatus.LIMITED_BY_SPOT_LIQUIDITY,
        HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
    }:
        return "INSUFFICIENT_LIQUIDITY"
    if status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH:
        return "HEDGE_MISMATCH"
    if status == HedgeSizingStatus.BELOW_MIN_NOTIONAL:
        return "BELOW_MINIMUM"
    return "UNAVAILABLE"


class TradeBudgetService:
    """An outer cash-budget constraint around the existing quantity/VWAP engine."""

    def __init__(self, sizing: HedgeSizingService) -> None:
        self._sizing = sizing

    async def size(
        self,
        route: StrategyRoute,
        context: HedgeSizingContext,
        parameters: TradeParameters,
        *,
        futures_fee_rate: Decimal,
        futures_taker_rate: Decimal,
    ) -> BudgetSizingOutcome:
        spot_available = context.spot_capital.spot_capital_usdt
        futures_available = context.futures_capital.futures_capital_usdt
        usable_futures = futures_available - parameters.reserve
        if spot_available <= 0 or usable_futures <= 0:
            return BudgetSizingOutcome(None, None, "INSUFFICIENT_CAPITAL", 0)

        leverage = Decimal(parameters.leverage)
        bybit = route.futures_exchange == Exchange.BYBIT
        if bybit and parameters.bybit_order_cost_fee_rate is None:
            return BudgetSizingOutcome(None, None, "FEES_NOT_CONFIGURED", 0)
        opening_rate = max(futures_fee_rate, futures_taker_rate) if bybit else futures_fee_rate
        closing_rate = (parameters.bybit_order_cost_fee_rate or Decimal(0)) if bybit else Decimal(0)
        # For each unit of margin, notional=L*margin. Bybit's SHORT closing
        # reservation adds (L+1)*margin*non-VIP fee, separate from paid fees.
        margin_limit = usable_futures / (
            1 + leverage * opening_rate + (leverage + 1) * closing_rate
        )
        original_futures = context.futures_capital
        constrained_futures = replace(original_futures, futures_margin_budget_limit=margin_limit)
        lower = Decimal(0)
        upper = min(parameters.working_capital, spot_available)
        best: tuple[HedgeSizingComputation, OpeningBudget] | None = None
        failure: HedgeSizingComputation | None = None
        trials = 0
        for trials in range(1, MAX_BUDGET_TRIALS + 1):
            cap = upper if trials == 1 else (lower + upper) / 2
            if cap <= 0 or (trials > 1 and cap in {lower, upper}):
                break
            prepared = replace(
                context,
                spot_capital=replace(context.spot_capital, spot_budget_limit=cap),
                futures_capital=constrained_futures,
            )
            computation = await self._sizing.size_prepared_route(
                route,
                prepared,
                spot_budget=cap,
                leverage=parameters.leverage,
                execution_mode=parameters.spot_execution,
            )
            sizing = computation.result
            if sizing.status == HedgeSizingStatus.FEASIBLE and sizing.fully_fillable:
                budget = opening_budget(
                    computation,
                    parameters,
                    futures_fee_rate=futures_fee_rate,
                    futures_taker_rate=futures_taker_rate,
                    spot_account=spot_available,
                    futures_account=futures_available,
                )
                if budget.within_limits:
                    if best is None or (sizing.net_spot_base_quantity, -abs(sizing.delta_base)) > (
                        best[0].result.net_spot_base_quantity,
                        -abs(best[0].result.delta_base),
                    ):
                        best = computation, budget
                    if trials == 1 or budget.total_allocated == parameters.total_budget:
                        break
                    lower = cap
                else:
                    upper = cap
            elif sizing.status == HedgeSizingStatus.BELOW_MIN_NOTIONAL:
                failure = computation
                lower = cap
            else:
                failure = computation
                upper = cap
        if best is None:
            failure_status = (
                sizing_status_for_ui(failure.result.status) if failure else "INSUFFICIENT_CAPITAL"
            )
            if failure is not None and failure.result.status == HedgeSizingStatus.FEASIBLE:
                failure_status = "INSUFFICIENT_LIQUIDITY"
            return BudgetSizingOutcome(
                failure,
                None,
                failure_status,
                trials,
            )
        computation, budget = best
        warnings: list[str] = []
        lot = context.spot_instrument.quantity_step_size or Decimal(0)
        price = computation.analysis.spot_estimate.vwap_price or Decimal(0)
        if budget.unused_trade_budget > max(lot * price * 3, Decimal("0.01")):
            warnings.append("Размер ограничен балансами, ликвидностью или допустимыми шагами.")
        if parameters.conditional_maker:
            warnings.append(
                "Maker: условный сценарий по Taker VWAP, не инструкция лимитного ордера."
            )
        return BudgetSizingOutcome(
            computation,
            budget,
            "WARNING" if warnings else "CALCULATED",
            trials,
            tuple(warnings),
        )
