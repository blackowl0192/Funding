from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from funding_terminal.domain.enums import (
    Exchange,
    ExecutionBroker,
    MarketDataStatus,
    MarketType,
    PlanningFeasibilityStatus,
    RouteStatus,
)
from funding_terminal.domain.routes import ExchangeCapitalAllocation, FeeSchedule, StrategyRoute
from funding_terminal.repositories.market_repository import RouteMarketSnapshotRecord
from funding_terminal.services.route_feasibility_service import planning_feasibility_status


def test_available_route_with_zero_capital_is_not_ready_for_analysis() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(
                Exchange.BYBIT,
                available=Decimal("0"),
                futures_limit=Decimal("0"),
            ),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.CAPITAL_NOT_CONFIGURED


def test_available_route_with_review_fee_is_not_ready_for_analysis() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL, review_required=True),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(Exchange.BYBIT, futures_limit=Decimal("2000")),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.FEE_NOT_CONFIGURED


def test_available_route_with_stale_market_is_not_ready_for_analysis() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(Exchange.BYBIT, futures_limit=Decimal("2000")),
        ),
        market=_market(status=MarketDataStatus.STALE),
    )

    assert status == PlanningFeasibilityStatus.MARKET_DATA_STALE


def test_available_route_with_configured_inputs_is_ready_for_analysis() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(Exchange.BYBIT, futures_limit=Decimal("2000")),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.READY_FOR_ANALYSIS


def test_cross_exchange_uses_only_route_leg_capital_and_fees() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(
                Exchange.BINANCE,
                spot_limit=Decimal("2000"),
                futures_limit=Decimal("0"),
            ),
            _allocation(
                Exchange.BYBIT,
                spot_limit=Decimal("0"),
                futures_limit=Decimal("1000"),
            ),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.READY_FOR_ANALYSIS


def test_missing_unused_fee_does_not_block_cross_exchange_route() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(Exchange.BYBIT, futures_limit=Decimal("1000")),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.READY_FOR_ANALYSIS


def test_missing_used_leg_fee_blocks_cross_exchange_route() -> None:
    status = planning_feasibility_status(
        _route(),
        fee_schedules=(_fee(Exchange.BINANCE, MarketType.SPOT),),
        allocations=(
            _allocation(Exchange.BINANCE, spot_limit=Decimal("2000")),
            _allocation(Exchange.BYBIT, futures_limit=Decimal("1000")),
        ),
        market=_market(),
    )

    assert status == PlanningFeasibilityStatus.FEE_NOT_CONFIGURED


def _route() -> StrategyRoute:
    return StrategyRoute(
        id=1,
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


def _fee(
    exchange: Exchange,
    market_type: MarketType,
    *,
    review_required: bool = False,
) -> FeeSchedule:
    return FeeSchedule(
        execution_broker=ExecutionBroker.TIGER,
        exchange=exchange,
        market_type=market_type,
        maker_base_fee=Decimal("0.001"),
        taker_base_fee=Decimal("0.001"),
        discount_rate=Decimal("0"),
        rebate_rate=None,
        fee_review_required=review_required,
    )


def _allocation(
    exchange: Exchange,
    *,
    available: Decimal = Decimal("4000"),
    spot_limit: Decimal = Decimal("0"),
    futures_limit: Decimal = Decimal("0"),
) -> ExchangeCapitalAllocation:
    return ExchangeCapitalAllocation(
        exchange=exchange,
        available_capital_usdt=available,
        spot_budget_limit=spot_limit,
        futures_margin_budget_limit=futures_limit,
        reserve_usdt=Decimal("0"),
        futures_leverage=2,
        enabled=True,
    )


def _market(
    *,
    status: MarketDataStatus = MarketDataStatus.FRESH,
) -> RouteMarketSnapshotRecord:
    return RouteMarketSnapshotRecord(
        route_id=1,
        spot_bid=Decimal("0.7000"),
        spot_ask=Decimal("0.7001"),
        futures_bid=Decimal("0.7015"),
        futures_ask=Decimal("0.7016"),
        spot_spread_rate=Decimal("0.0001"),
        futures_spread_rate=Decimal("0.0001"),
        entry_basis_rate=Decimal("0.002"),
        captured_at=datetime.now(UTC),
        data_quality=status,
        spot_quote_age_seconds=Decimal("1"),
        futures_quote_age_seconds=Decimal("1"),
    )
