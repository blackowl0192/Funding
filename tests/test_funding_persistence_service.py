from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.domain.enums import (
    EconomicsStatus,
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    ExecutionSide,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.funding import (
    DataQuality,
    FundingEvent,
    FundingStatistics,
    FundingTrend,
)
from funding_terminal.domain.funding_persistence import PositionContext
from funding_terminal.domain.routes import FeeSchedule, StrategyRoute
from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot
from funding_terminal.services.funding_persistence_service import FundingPersistenceService
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS

NOW = datetime(2026, 8, 10, 12, tzinfo=UTC)


@pytest.mark.asyncio
async def test_funding_health_uses_futures_instrument_for_cross_exchange_route() -> None:
    events = FakeEventRepo()
    statistics = FakeStatisticsRepo()

    computation = await FundingPersistenceService(
        FakeRouteRepo(),  # type: ignore[arg-type]
        FakeSettingsRepo(),  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        FakeCurrentRepo(),  # type: ignore[arg-type]
        statistics,  # type: ignore[arg-type]
        FakeFeeRepo(),  # type: ignore[arg-type]
    ).assess_route(1, evaluated_at=NOW)

    assert events.queried_futures_instrument_id == 20
    assert statistics.queried_futures_instrument_id == 20
    assert computation.route.spot_exchange == Exchange.BINANCE
    assert computation.route.futures_exchange == Exchange.BYBIT
    assert computation.assessment.metrics_14d.event_count == 42


@pytest.mark.asyncio
async def test_exit_preview_uses_spot_bids_and_futures_asks_for_cross_exchange_route() -> None:
    events = FakeEventRepo()
    registry = FakeRegistry()
    position = PositionContext(
        opened_at=NOW - timedelta(hours=16),
        spot_quantity=Decimal("1"),
        futures_quantity=Decimal("1"),
        spot_entry_price=Decimal("98"),
        futures_entry_price=Decimal("103"),
        entry_basis=Decimal("0.05102040816326530612244898"),
    )

    preview = await FundingPersistenceService(
        FakeRouteRepo(),  # type: ignore[arg-type]
        FakeSettingsRepo(),  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        FakeCurrentRepo(),  # type: ignore[arg-type]
        FakeStatisticsRepo(),  # type: ignore[arg-type]
        FakeFeeRepo(),  # type: ignore[arg-type]
        registry,  # type: ignore[arg-type]
    ).exit_preview(1, position=position, execution_mode=ExecutionMode.TAKER, evaluated_at=NOW)

    assert tuple(registry.calls) == (
        (Exchange.BINANCE, "BTCUSDT", MarketType.SPOT),
        (Exchange.BYBIT, "BTCUSDT", MarketType.PERPETUAL),
    )
    assert preview.spot_exit.side == ExecutionSide.SELL
    assert preview.futures_exit.side == ExecutionSide.BUY
    assert preview.spot_exit.vwap_price == Decimal("99")
    assert preview.futures_exit.vwap_price == Decimal("102")
    assert preview.current_exit_basis_rate == Decimal("102") / Decimal("99") - Decimal("1")
    assert events.queried_futures_instrument_id == 20
    assert preview.estimated_funding_since_entry == Decimal("0.0800")
    assert preview.exit_fees == Decimal("0.1500")
    assert preview.estimated_close_result == Decimal("1.9300")


@pytest.mark.asyncio
@pytest.mark.parametrize(("spot", "futures"), [("10", "10"), ("10", "1"), ("1", "10")])
async def test_partial_exit_never_reports_full_position_profit(spot: str, futures: str) -> None:
    position = PositionContext(
        opened_at=None,
        spot_quantity=Decimal(spot),
        futures_quantity=Decimal(futures),
        spot_entry_price=Decimal("98"),
        futures_entry_price=Decimal("103"),
        entry_basis=Decimal("0"),
    )
    preview = await FundingPersistenceService(
        FakeRouteRepo(), FakeSettingsRepo(), FakeEventRepo(), FakeCurrentRepo(),
        FakeStatisticsRepo(), FakeFeeRepo(), FakeRegistry(),  # type: ignore[arg-type]
    ).exit_preview(1, position=position, evaluated_at=NOW)

    assert preview.status == EconomicsStatus.UNAVAILABLE
    assert preview.estimated_close_result is None
    assert preview.spot_pnl is None
    assert preview.futures_pnl is None
    assert preview.warnings
    if spot == futures == "10":
        assert preview.spot_exit.filled_base_quantity == Decimal("2")
        assert preview.futures_exit.filled_base_quantity == Decimal("2")
        assert preview.exit_fees == Decimal("0.3000")


@pytest.mark.asyncio
async def test_unreviewed_exit_fees_are_rejected() -> None:
    class UnreviewedFees(FakeFeeRepo):
        async def list_schedules(self):
            return tuple(
                replace(row, fee_review_required=True) for row in await super().list_schedules()
            )

    position = PositionContext(
        None, Decimal("1"), Decimal("1"), Decimal("98"), Decimal("103"), Decimal("0")
    )

    with pytest.raises(FundingTerminalError, match="FEE_SCHEDULE_REVIEW_REQUIRED"):
        await FundingPersistenceService(
            FakeRouteRepo(), FakeSettingsRepo(), FakeEventRepo(), FakeCurrentRepo(),
            FakeStatisticsRepo(), UnreviewedFees(), FakeRegistry(),  # type: ignore[arg-type]
        ).exit_preview(1, position=position, evaluated_at=NOW)


class FakeRouteRepo:
    async def get_route(self, route_id: int) -> StrategyRoute | None:
        return StrategyRoute(
            id=route_id,
            symbol_id=1,
            base_asset="BTC",
            quote_asset="USDT",
            spot_exchange=Exchange.BINANCE,
            spot_symbol="BTCUSDT",
            spot_instrument_id=10,
            futures_exchange=Exchange.BYBIT,
            futures_symbol="BTCUSDT",
            futures_instrument_id=20,
            execution_broker=ExecutionBroker.TIGER,
            route_status=RouteStatus.ACTIVE,
            route_eligible=True,
        )


class FakeSettingsRepo:
    async def get(self):
        return DEFAULT_TRADING_SETTINGS


class FakeEventRepo:
    def __init__(self) -> None:
        self.queried_futures_instrument_id: int | None = None

    async def list_events(self, symbol_id: int, **kwargs):  # noqa: ANN001, ARG002
        self.queried_futures_instrument_id = kwargs["futures_instrument_id"]
        start_at = kwargs.get("start_at")
        if start_at == NOW - timedelta(hours=16):
            return (
                _event(NOW - timedelta(hours=16), Decimal("0.001")),
                _event(NOW - timedelta(hours=8), Decimal("-0.0002")),
            )
        return (
            _event(NOW - timedelta(hours=16), Decimal("0.0002")),
            _event(NOW - timedelta(hours=8), Decimal("0.0002")),
            _event(NOW, Decimal("0.0002")),
        )


class FakeCurrentRepo:
    async def get(self, symbol_id: int, **kwargs):  # noqa: ANN001, ARG002
        return None


class FakeStatisticsRepo:
    def __init__(self) -> None:
        self.queried_futures_instrument_id: int | None = None

    async def list_by_symbol(self, symbol_id: int, **kwargs):  # noqa: ANN001, ARG002
        self.queried_futures_instrument_id = kwargs["futures_instrument_id"]
        return (_stats(14),)


class FakeFeeRepo:
    async def list_schedules(self):
        return (
            FeeSchedule(
                execution_broker=ExecutionBroker.TIGER,
                exchange=Exchange.BINANCE,
                market_type=MarketType.SPOT,
                maker_base_fee=Decimal("0.001"),
                taker_base_fee=Decimal("0.001"),
                discount_rate=Decimal("0"),
                rebate_rate=None,
                fee_review_required=False,
            ),
            FeeSchedule(
                execution_broker=ExecutionBroker.TIGER,
                exchange=Exchange.BYBIT,
                market_type=MarketType.PERPETUAL,
                maker_base_fee=Decimal("0.0002"),
                taker_base_fee=Decimal("0.0005"),
                discount_rate=Decimal("0"),
                rebate_rate=None,
                fee_review_required=False,
            ),
        )


class FakeRegistry:
    def __init__(self) -> None:
        self.calls: list[tuple[Exchange, str, MarketType]] = []
        self.adapters = {
            Exchange.BINANCE: FakeAdapter(Exchange.BINANCE, self.calls),
            Exchange.BYBIT: FakeAdapter(Exchange.BYBIT, self.calls),
        }

    def get(self, exchange):  # noqa: ANN001
        return self.adapters[exchange]


class FakeAdapter:
    def __init__(self, exchange: Exchange, calls: list[tuple[Exchange, str, MarketType]]) -> None:
        self.exchange = exchange
        self._calls = calls

    async def get_order_book(self, symbol: str, market_type: MarketType, *, limit: int = 100):
        self._calls.append((self.exchange, symbol, market_type))
        if market_type == MarketType.SPOT:
            return OrderBookSnapshot(
                exchange=self.exchange,
                market_type=market_type,
                instrument_id=10,
                symbol=symbol,
                bids=(OrderBookLevel(Decimal("99"), Decimal("2")),),
                asks=(OrderBookLevel(Decimal("101"), Decimal("2")),),
                exchange_timestamp=None,
                received_at=NOW,
            )
        return OrderBookSnapshot(
            exchange=self.exchange,
            market_type=market_type,
            instrument_id=20,
            symbol=symbol,
            bids=(OrderBookLevel(Decimal("100"), Decimal("2")),),
            asks=(OrderBookLevel(Decimal("102"), Decimal("2")),),
            exchange_timestamp=None,
            received_at=NOW,
        )


def _event(time: datetime, rate: Decimal) -> FundingEvent:
    return FundingEvent(
        symbol_id=1,
        futures_symbol="BTCUSDT",
        funding_time=time,
        funding_rate=rate,
        mark_price=Decimal("100"),
        source="BYBIT_API",
        exchange=Exchange.BYBIT,
        futures_instrument_id=20,
    )


def _stats(window: int) -> FundingStatistics:
    return FundingStatistics(
        symbol_id=1,
        window_days=window,
        calculated_at=NOW,
        event_count=42,
        first_event_at=NOW - timedelta(days=14),
        last_event_at=NOW,
        mean_rate=Decimal("0.0002"),
        median_rate=Decimal("0.0002"),
        min_rate=Decimal("0.0002"),
        max_rate=Decimal("0.0002"),
        stddev_rate=Decimal("0"),
        cumulative_rate=Decimal("0.0084"),
        positive_count=42,
        negative_count=0,
        zero_count=0,
        positive_ratio=Decimal("1"),
        negative_ratio=Decimal("0"),
        current_positive_streak=42,
        longest_positive_streak=42,
        current_negative_streak=0,
        longest_negative_streak=0,
        average_positive_rate=Decimal("0.0002"),
        average_negative_rate=Decimal("0"),
        funding_interval_hours=Decimal("8"),
        estimated_events_per_day=Decimal("3"),
        estimated_daily_rate=Decimal("0.0006"),
        estimated_30d_rate=Decimal("0.018"),
        negative_events_last_24h=0,
        negative_events_last_3d=0,
        stability_score=Decimal("90"),
        trend=FundingTrend.STABLE,
        reversal_warning=False,
        data_quality=DataQuality.GOOD,
        exchange=Exchange.BYBIT,
        futures_instrument_id=20,
    )
