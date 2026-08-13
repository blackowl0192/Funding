from __future__ import annotations

from decimal import Decimal

import pytest

from funding_terminal.domain.enums import Exchange, ExecutionBroker, MarketType, RouteStatus
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
)
from funding_terminal.repositories.exchange_repository import (
    CanonicalAssetRecord,
    FeeScheduleRepository,
)
from funding_terminal.services.exchange_service import RouteGenerationService


class FakeInstrumentRepo:
    def __init__(
        self,
        *,
        assets: tuple[CanonicalAssetRecord, ...],
        spots: tuple[ExchangeInstrumentRecord, ...],
        perpetuals: tuple[ExchangeInstrumentRecord, ...],
    ) -> None:
        self.assets = assets
        self.spots = spots
        self.perpetuals = perpetuals

    async def list_enabled_assets(self) -> tuple[CanonicalAssetRecord, ...]:
        return self.assets

    async def list_active_usdt(
        self,
        market_type: MarketType,
        *,
        exchanges=None,  # noqa: ANN001
    ) -> tuple[ExchangeInstrumentRecord, ...]:
        if market_type == MarketType.SPOT:
            return self.spots
        return self.perpetuals


class FakeRouteRepo:
    def __init__(self) -> None:
        self.routes = ()

    async def replace_routes(self, routes):
        self.routes = routes
        return len(routes)


@pytest.mark.asyncio
async def test_route_generation_builds_four_routes_for_two_by_two_availability() -> None:
    repo = FakeInstrumentRepo(
        assets=(CanonicalAssetRecord(1, "ADA", "USDT"),),
        spots=(
            _instrument(10, Exchange.BINANCE, MarketType.SPOT),
            _instrument(11, Exchange.BYBIT, MarketType.SPOT),
        ),
        perpetuals=(
            _instrument(20, Exchange.BINANCE, MarketType.PERPETUAL),
            _instrument(21, Exchange.BYBIT, MarketType.PERPETUAL),
        ),
    )
    route_repo = FakeRouteRepo()

    result = await RouteGenerationService(repo, route_repo).generate_routes()  # type: ignore[arg-type]

    assert result.total_routes == 4
    assert result.eligible_routes == 4
    assert {(route.spot_exchange, route.futures_exchange) for route in result.routes} == {
        (Exchange.BINANCE, Exchange.BINANCE),
        (Exchange.BINANCE, Exchange.BYBIT),
        (Exchange.BYBIT, Exchange.BINANCE),
        (Exchange.BYBIT, Exchange.BYBIT),
    }
    assert all(route.execution_broker == ExecutionBroker.TIGER for route in result.routes)
    assert all(route.route_status == RouteStatus.ACTIVE for route in result.routes)
    assert all(route.funding_exchange == route.futures_exchange for route in result.routes)


@pytest.mark.asyncio
async def test_route_generation_requires_spot_and_perpetual() -> None:
    repo = FakeInstrumentRepo(
        assets=(CanonicalAssetRecord(1, "SOL", "USDT"),),
        spots=(_instrument(10, Exchange.BINANCE, MarketType.SPOT, base_asset="SOL"),),
        perpetuals=(),
    )

    result = await RouteGenerationService(
        repo,  # type: ignore[arg-type]
        FakeRouteRepo(),
    ).generate_routes()

    assert result.total_routes == 0
    assert result.routes == ()


@pytest.mark.asyncio
async def test_route_generation_allows_spot_on_one_exchange_and_perp_on_another() -> None:
    repo = FakeInstrumentRepo(
        assets=(CanonicalAssetRecord(1, "ABC", "USDT"),),
        spots=(_instrument(10, Exchange.BINANCE, MarketType.SPOT, base_asset="ABC"),),
        perpetuals=(_instrument(21, Exchange.BYBIT, MarketType.PERPETUAL, base_asset="ABC"),),
    )

    result = await RouteGenerationService(
        repo,  # type: ignore[arg-type]
        FakeRouteRepo(),
    ).generate_routes()

    assert result.total_routes == 1
    assert result.routes[0].spot_exchange == Exchange.BINANCE
    assert result.routes[0].futures_exchange == Exchange.BYBIT
    assert result.routes[0].funding_exchange == Exchange.BYBIT


def test_fee_schedule_effective_fees_are_derived() -> None:
    schedule = FeeSchedule(
        execution_broker=ExecutionBroker.TIGER,
        exchange=Exchange.BINANCE,
        market_type=MarketType.PERPETUAL,
        maker_base_fee=Decimal("0.0002"),
        taker_base_fee=Decimal("0.0005"),
        discount_rate=Decimal("0.45"),
        rebate_rate=None,
        fee_review_required=False,
    )

    assert schedule.effective_maker_fee == Decimal("0.0002")
    assert schedule.effective_taker_fee == Decimal("0.0005")


@pytest.mark.asyncio
async def test_fee_schedule_repository_marks_legacy_discount_for_review() -> None:
    schedules = await FeeScheduleRepository(FakeFeeDb()).list_schedules()  # type: ignore[arg-type]

    assert schedules[0].discount_rate == Decimal("0.45")
    assert schedules[0].fee_review_required is True
    assert schedules[0].effective_taker_fee == Decimal("0.001")


def test_capital_allocation_is_per_exchange_source_of_truth() -> None:
    allocation = ExchangeCapitalAllocation(
        exchange=Exchange.BYBIT,
        available_capital_usdt=Decimal("0"),
        spot_budget_limit=Decimal("0"),
        futures_margin_budget_limit=Decimal("0"),
        reserve_usdt=Decimal("0"),
        futures_leverage=1,
        enabled=True,
    )

    assert allocation.exchange == Exchange.BYBIT
    assert allocation.available_capital_usdt == Decimal("0")


class FakeFeeDb:
    async def fetch(self, query: str, *args: object):
        return [
            {
                "exchange_code": "BINANCE",
                "execution_broker": "TIGER",
                "market_type": "SPOT",
                "maker_base_fee": Decimal("0.001"),
                "taker_base_fee": Decimal("0.001"),
                "discount_rate": Decimal("0.45"),
                "rebate_rate": None,
                "fee_review_required": False,
            }
        ]


def _instrument(
    identifier: int,
    exchange: Exchange,
    market_type: MarketType,
    *,
    base_asset: str = "ADA",
) -> ExchangeInstrumentRecord:
    return ExchangeInstrumentRecord(
        id=identifier,
        exchange=exchange,
        exchange_id=1 if exchange == Exchange.BINANCE else 2,
        market_type=market_type,
        exchange_symbol=f"{base_asset}USDT",
        base_asset=base_asset,
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
        contract_type="PERPETUAL" if market_type == MarketType.PERPETUAL else None,
        margin_asset="USDT" if market_type == MarketType.PERPETUAL else None,
    )
