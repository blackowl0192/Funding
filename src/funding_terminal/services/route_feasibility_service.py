from __future__ import annotations

from collections.abc import Mapping, Sequence

from funding_terminal.domain.enums import (
    Exchange,
    MarketDataStatus,
    MarketType,
    PlanningFeasibilityStatus,
)
from funding_terminal.domain.routes import ExchangeCapitalAllocation, FeeSchedule, StrategyRoute
from funding_terminal.repositories.market_repository import RouteMarketSnapshotRecord


def planning_feasibility_status(
    route: StrategyRoute,
    *,
    fee_schedules: Sequence[FeeSchedule],
    allocations: Sequence[ExchangeCapitalAllocation],
    market: RouteMarketSnapshotRecord | None,
) -> PlanningFeasibilityStatus:
    if not route.route_eligible:
        return PlanningFeasibilityStatus.AVAILABLE
    fees = {
        (item.execution_broker, item.exchange, item.market_type): item
        for item in fee_schedules
    }
    spot_fee = fees.get((route.execution_broker, route.spot_exchange, MarketType.SPOT))
    futures_fee = fees.get(
        (route.execution_broker, route.futures_exchange, MarketType.PERPETUAL)
    )
    if (
        spot_fee is None
        or futures_fee is None
        or spot_fee.fee_review_required
        or futures_fee.fee_review_required
    ):
        return PlanningFeasibilityStatus.FEE_NOT_CONFIGURED

    allocations_by_exchange: Mapping[Exchange, ExchangeCapitalAllocation] = {
        item.exchange: item for item in allocations if item.enabled
    }
    spot_allocation = allocations_by_exchange.get(route.spot_exchange)
    futures_allocation = allocations_by_exchange.get(route.futures_exchange)
    if (
        spot_allocation is None
        or futures_allocation is None
        or spot_allocation.available_capital_usdt <= 0
        or spot_allocation.spot_budget_limit <= 0
        or futures_allocation.available_capital_usdt - futures_allocation.reserve_usdt <= 0
        or futures_allocation.futures_margin_budget_limit <= 0
    ):
        return PlanningFeasibilityStatus.CAPITAL_NOT_CONFIGURED

    if market is None or market.data_quality != MarketDataStatus.FRESH:
        return PlanningFeasibilityStatus.MARKET_DATA_STALE
    return PlanningFeasibilityStatus.READY_FOR_ANALYSIS


def planning_feasibility_map(
    routes: Sequence[StrategyRoute],
    *,
    fee_schedules: Sequence[FeeSchedule],
    allocations: Sequence[ExchangeCapitalAllocation],
    markets: Mapping[int, RouteMarketSnapshotRecord],
) -> dict[int, PlanningFeasibilityStatus]:
    result: dict[int, PlanningFeasibilityStatus] = {}
    for route in routes:
        if route.id is None:
            continue
        result[route.id] = planning_feasibility_status(
            route,
            fee_schedules=fee_schedules,
            allocations=allocations,
            market=markets.get(route.id),
        )
    return result
