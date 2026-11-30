from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    BasisScenario,
    EconomicsStatus,
    Exchange,
    ExecutionBroker,
    FundingScenario,
    HedgeSizingStatus,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    FundingStatistics,
    FundingTableRow,
    FundingTrend,
)
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS
from funding_terminal.services.strategy_economics_service import StrategyEconomicsService


@pytest.mark.asyncio
async def test_economics_service_uses_futures_instrument_funding_source() -> None:
    stats_repo = FakeStatisticsRepo()
    computation = await _calculate(stats_repo=stats_repo)

    assert stats_repo.exchange_seen == Exchange.BYBIT
    assert computation.funding is not None
    assert computation.funding.exchange == Exchange.BYBIT
    assert computation.funding.futures_instrument_id == 20
    assert computation.economics.selected.funding_rate_per_event == Decimal("0.0003")


@pytest.mark.asyncio
async def test_critical_sizing_status_makes_economics_unavailable() -> None:
    computation = await _calculate(
        futures_step=Decimal("1"),
        spot_min_notional=Decimal("1000"),
        settings=Settings(
            database_url="postgresql://example",
            max_hedge_mismatch_rate=Decimal("0.0001"),
        ),
    )

    assert computation.sizing.result.status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH
    assert computation.economics.selected.status == EconomicsStatus.UNAVAILABLE
    assert any("HEDGE_MISMATCH_TOO_HIGH" in item for item in computation.economics.warnings)


async def test_reduced_rounded_hedge_reaches_economics_with_final_prices() -> None:
    computation = await _calculate(
        futures_step=Decimal("1"),
        settings=Settings(database_url="", max_hedge_mismatch_rate=Decimal("0.0001")),
    )
    result = computation.sizing.result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.gross_spot_base_quantity < Decimal("10")
    assert result.delta_mismatch_rate <= Decimal("0.0001")
    assert computation.economics.selected.status != EconomicsStatus.UNAVAILABLE
    assert (
        computation.sizing.analysis.futures_estimate.requested_base_quantity
        == result.futures_quantity
    )


@pytest.mark.asyncio
async def test_feasible_sizing_still_calculates_economics() -> None:
    computation = await _calculate()

    assert computation.sizing.result.status == HedgeSizingStatus.FEASIBLE
    assert computation.economics.selected.status != EconomicsStatus.UNAVAILABLE
    assert computation.economics.selected.funding_income > Decimal("0")


@pytest.mark.parametrize("missing", [False, True])
async def test_economics_blocks_expired_or_missing_current_funding(missing: bool) -> None:
    repo = FakeStatisticsRepo()
    repo.missing_current = missing
    repo.current_age_seconds = 181
    computation = await _calculate(stats_repo=repo)
    assert computation.economics.selected.status == EconomicsStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_tiger_binance_spot_fee_schedule_is_selected() -> None:
    computation = await _calculate(
        fee_schedules=(
            _spot_schedule(Decimal("0.25"), broker="OTHER"),
            _spot_schedule(Decimal("0.001")),
            _futures_schedule(Decimal("0.0005")),
        )
    )

    assert computation.sizing.result.status == HedgeSizingStatus.FEASIBLE
    assert computation.economics.selected.spot_entry_fee == Decimal("1.000")


@pytest.mark.asyncio
async def test_legacy_discount_does_not_reduce_economics_fees() -> None:
    computation = await _calculate(
        fee_schedules=(
            _spot_schedule(Decimal("0.001"), discount=Decimal("0.45")),
            _futures_schedule(Decimal("0.0005"), discount=Decimal("0.45")),
        )
    )

    expected_futures_fee = computation.sizing.result.futures_notional * Decimal("0.0005")
    assert computation.economics.selected.spot_entry_fee == Decimal("1.000")
    assert computation.economics.selected.futures_entry_fee == expected_futures_fee


@pytest.mark.asyncio
async def test_tiger_bybit_perpetual_fee_schedule_is_selected() -> None:
    computation = await _calculate(
        fee_schedules=(
            _spot_schedule(Decimal("0.001")),
            _futures_schedule(Decimal("0.25"), broker="OTHER"),
            _futures_schedule(Decimal("0.0005")),
        )
    )

    expected_fee = computation.sizing.result.futures_notional * Decimal("0.0005")
    assert computation.economics.selected.futures_entry_fee == expected_fee


@pytest.mark.asyncio
async def test_wrong_broker_fee_schedule_is_not_selected() -> None:
    computation = await _calculate(
        fee_schedules=(
            _spot_schedule(Decimal("0.001")),
            _futures_schedule(Decimal("0.0005"), broker="OTHER"),
        )
    )

    assert computation.economics.selected.status == EconomicsStatus.UNAVAILABLE
    assert any("Fee schedule unavailable" in item for item in computation.economics.warnings)


@pytest.mark.asyncio
async def test_missing_fee_schedule_makes_economics_unavailable() -> None:
    computation = await _calculate(fee_schedules=(_spot_schedule(Decimal("0.001")),))

    assert computation.economics.selected.status == EconomicsStatus.UNAVAILABLE
    assert any("TIGER BYBIT PERPETUAL" in item for item in computation.economics.warnings)


@pytest.mark.asyncio
async def test_review_required_bybit_fee_blocks_economics() -> None:
    computation = await _calculate(
        fee_schedules=(
            _spot_schedule(Decimal("0.001")),
            _futures_schedule(Decimal("0"), review_required=True),
        )
    )

    assert computation.economics.selected.status == EconomicsStatus.UNAVAILABLE
    assert any("FEE_SCHEDULE_REVIEW_REQUIRED" in item for item in computation.economics.warnings)


async def _calculate(
    *,
    fee_schedules: tuple[FeeSchedule, ...] | None = None,
    futures_step: Decimal = Decimal("0.0001"),
    spot_min_notional: Decimal = Decimal("1"),
    settings: Settings | None = None,
    stats_repo: FakeStatisticsRepo | None = None,
):
    return await StrategyEconomicsService(
        FakeRegistry(),  # type: ignore[arg-type]
        FakeRouteRepo(),  # type: ignore[arg-type]
        FakeInstrumentRepo(  # type: ignore[arg-type]
            futures_step=futures_step,
            spot_min_notional=spot_min_notional,
        ),
        FakeCapitalRepo(),  # type: ignore[arg-type]
        FakeFeeRepo(fee_schedules),  # type: ignore[arg-type]
        FakeSettingsRepo(),  # type: ignore[arg-type]
        stats_repo or FakeStatisticsRepo(),  # type: ignore[arg-type]
        FakeSyncRepo(),  # type: ignore[arg-type]
        settings or Settings(database_url="postgresql://example"),
    ).calculate(
        1,
        spot_budget=Decimal("1000"),
        leverage=2,
        holding_days=Decimal("1"),
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
    )


class FakeRouteRepo:
    async def get_route(self, route_id: int) -> StrategyRoute | None:
        return StrategyRoute(
            id=route_id,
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


class FakeInstrumentRepo:
    def __init__(
        self,
        *,
        futures_step: Decimal = Decimal("0.0001"),
        spot_min_notional: Decimal = Decimal("1"),
    ) -> None:
        self._futures_step = futures_step
        self._spot_min_notional = spot_min_notional

    async def get_by_ids(self, instrument_ids):  # noqa: ANN001
        return (
            replace(
                _instrument(10, Exchange.BINANCE, MarketType.SPOT),
                minimum_notional=self._spot_min_notional,
            ),
            _instrument(
                20,
                Exchange.BYBIT,
                MarketType.PERPETUAL,
                quantity_step_size=self._futures_step,
            ),
        )


class FakeCapitalRepo:
    async def list_allocations(self):
        return (
            ExchangeCapitalAllocation(
                exchange=Exchange.BINANCE,
                available_capital_usdt=Decimal("4000"),
                spot_budget_limit=Decimal("4000"),
                futures_margin_budget_limit=Decimal("0"),
                reserve_usdt=Decimal("0"),
                futures_leverage=1,
                enabled=True,
            ),
            ExchangeCapitalAllocation(
                exchange=Exchange.BYBIT,
                available_capital_usdt=Decimal("2000"),
                spot_budget_limit=Decimal("0"),
                futures_margin_budget_limit=Decimal("2000"),
                reserve_usdt=Decimal("0"),
                futures_leverage=2,
                enabled=True,
            ),
        )


class FakeFeeRepo:
    def __init__(self, schedules: tuple[FeeSchedule, ...] | None = None) -> None:
        self._schedules = schedules

    async def list_schedules(self):
        return self._schedules or (
            _spot_schedule(Decimal("0.001")),
            _futures_schedule(Decimal("0.0005")),
        )


class FakeSettingsRepo:
    async def get(self):
        return DEFAULT_TRADING_SETTINGS


class FakeStatisticsRepo:
    def __init__(self) -> None:
        self.exchange_seen: Exchange | None = None
        self.current_age_seconds = 0
        self.missing_current = False

    def _current(self, instrument_id: int, exchange: Exchange) -> FundingCurrent | None:
        if self.missing_current:
            return None
        now = datetime.now(UTC)
        return FundingCurrent(
            symbol_id=1,
            futures_symbol="ADAUSDT",
            mark_price=Decimal("100"),
            index_price=Decimal("100"),
            last_funding_rate=Decimal("0.0001"),
            next_funding_time=now + timedelta(hours=8),
            interest_rate=None,
            funding_interval_hours=Decimal("8"),
            updated_at=now - timedelta(seconds=self.current_age_seconds),
            exchange=exchange,
            futures_instrument_id=instrument_id,
        )

    async def list_table_rows(self, settings, **kwargs):  # noqa: ANN001
        self.exchange_seen = kwargs["exchange"]
        return (
            FundingTableRow(
                symbol_id=1,
                base_asset="ADA",
                futures_symbol="ADAUSDT",
                futures_instrument_id=30,
                current=self._current(30, Exchange.BINANCE),
                primary_statistics=_stats(Decimal("0.0001")),
                statistics_7d=None,
                statistics_14d=_stats(Decimal("0.0001")),
                statistics_30d=None,
                sync_state=None,
                gross_funding_estimate_30d=Decimal("0"),
                exchange=Exchange.BINANCE,
            ),
            FundingTableRow(
                symbol_id=1,
                base_asset="ADA",
                futures_symbol="ADAUSDT",
                futures_instrument_id=20,
                current=self._current(20, Exchange.BYBIT),
                primary_statistics=_stats(Decimal("0.0003")),
                statistics_7d=None,
                statistics_14d=_stats(Decimal("0.0003")),
                statistics_30d=None,
                sync_state=None,
                gross_funding_estimate_30d=Decimal("0"),
                exchange=Exchange.BYBIT,
            ),
        )


class FakeSyncRepo:
    pass


class FakeAdapter:
    def __init__(self, exchange: Exchange) -> None:
        self.exchange = exchange

    async def get_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        limit: int = 100,
    ) -> OrderBookSnapshot:
        if market_type == MarketType.SPOT:
            bids = (OrderBookLevel(Decimal("99"), Decimal("100")),)
            asks = (OrderBookLevel(Decimal("100"), Decimal("100")),)
        else:
            bids = (OrderBookLevel(Decimal("101"), Decimal("100")),)
            asks = (OrderBookLevel(Decimal("102"), Decimal("100")),)
        return OrderBookSnapshot(
            exchange=self.exchange,
            market_type=market_type,
            instrument_id=None,
            symbol=symbol,
            bids=bids,
            asks=asks,
            exchange_timestamp=None,
            received_at=datetime.now(UTC),
        )


class FakeRegistry:
    def __init__(self) -> None:
        self.adapters = {
            Exchange.BINANCE: FakeAdapter(Exchange.BINANCE),
            Exchange.BYBIT: FakeAdapter(Exchange.BYBIT),
        }

    def get(self, exchange: Exchange):
        return self.adapters[exchange]


def _instrument(
    identifier: int,
    exchange: Exchange,
    market_type: MarketType,
    *,
    quantity_step_size: Decimal = Decimal("0.0001"),
) -> ExchangeInstrumentRecord:
    return ExchangeInstrumentRecord(
        id=identifier,
        exchange=exchange,
        exchange_id=1 if exchange == Exchange.BINANCE else 2,
        market_type=market_type,
        exchange_symbol="ADAUSDT",
        base_asset="ADA",
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
        contract_type="PERPETUAL" if market_type == MarketType.PERPETUAL else None,
        margin_asset="USDT" if market_type == MarketType.PERPETUAL else None,
        quantity_step_size=quantity_step_size,
        minimum_quantity=Decimal("0.0001"),
        minimum_notional=Decimal("1"),
    )


def _stats(rate: Decimal) -> FundingStatistics:
    return FundingStatistics(
        symbol_id=1,
        window_days=14,
        calculated_at=datetime.now(UTC),
        event_count=42,
        first_event_at=None,
        last_event_at=datetime.now(UTC),
        mean_rate=rate,
        median_rate=rate,
        min_rate=rate,
        max_rate=rate,
        stddev_rate=Decimal("0"),
        cumulative_rate=rate * Decimal("42"),
        positive_count=42,
        negative_count=0,
        zero_count=0,
        positive_ratio=Decimal("1"),
        negative_ratio=Decimal("0"),
        current_positive_streak=42,
        longest_positive_streak=42,
        current_negative_streak=0,
        longest_negative_streak=0,
        average_positive_rate=rate,
        average_negative_rate=Decimal("0"),
        funding_interval_hours=Decimal("8"),
        estimated_events_per_day=Decimal("3"),
        estimated_daily_rate=rate * Decimal("3"),
        estimated_30d_rate=rate * Decimal("90"),
        negative_events_last_24h=0,
        negative_events_last_3d=0,
        stability_score=Decimal("99"),
        trend=FundingTrend.STABLE,
        reversal_warning=False,
        data_quality=DataQuality.GOOD,
    )


def _spot_schedule(
    taker_fee: Decimal,
    *,
    broker=ExecutionBroker.TIGER,  # noqa: ANN001
    discount: Decimal = Decimal("0"),
) -> FeeSchedule:
    return FeeSchedule(
        execution_broker=broker,
        exchange=Exchange.BINANCE,
        market_type=MarketType.SPOT,
        maker_base_fee=taker_fee,
        taker_base_fee=taker_fee,
        discount_rate=discount,
        rebate_rate=None,
        fee_review_required=False,
    )


def _futures_schedule(
    taker_fee: Decimal,
    *,
    broker=ExecutionBroker.TIGER,  # noqa: ANN001
    review_required: bool = False,
    discount: Decimal = Decimal("0"),
) -> FeeSchedule:
    return FeeSchedule(
        execution_broker=broker,
        exchange=Exchange.BYBIT,
        market_type=MarketType.PERPETUAL,
        maker_base_fee=taker_fee,
        taker_base_fee=taker_fee,
        discount_rate=discount,
        rebate_rate=None,
        fee_review_required=review_required,
    )
