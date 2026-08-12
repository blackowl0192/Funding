from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

import funding_terminal.services.funding_candidate_service as candidate_service
from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    CandidateRefreshStatus,
    CandidateRejectionReason,
    CandidateReliability,
    CandidateStatus,
    Exchange,
    ExecutionBroker,
    RouteStatus,
)
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    FundingStatistics,
    FundingTableRow,
    FundingTrend,
)
from funding_terminal.domain.funding_candidates import (
    CandidateRefreshRun,
    FundingCandidate,
    FundingCandidateVenueEvaluation,
)
from funding_terminal.domain.models import TradingSettings
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.services.funding_candidate_service import (
    FundingCandidateDiscoveryService,
    evaluate_futures_venue,
    reliability_for,
    score_components,
)
from funding_terminal.services.settings_service import (
    DEFAULT_TRADING_SETTINGS,
    SettingsService,
)

NOW = datetime(2026, 8, 11, 12, tzinfo=UTC)


@pytest.mark.asyncio
async def test_cross_exchange_candidate_uses_futures_venue_funding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates, evaluations = await _evaluate(
        monkeypatch,
        base_assets=("ABC",),
        routes=(
            _route(
                "ABC",
                spot_exchange=Exchange.BINANCE,
                futures_exchange=Exchange.BYBIT,
                futures_id=21,
            ),
        ),
        rows=(_row("ABC", futures_id=21, exchange=Exchange.BYBIT),),
    )

    assert candidates[0].status == CandidateStatus.FUNDING_ELIGIBLE
    assert candidates[0].best_futures_exchange == Exchange.BYBIT
    assert evaluations[0].futures_exchange == Exchange.BYBIT


@pytest.mark.asyncio
async def test_asset_without_available_route_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates, evaluations = await _evaluate(
        monkeypatch,
        base_assets=("ABC",),
        routes=(),
        rows=(),
    )

    assert evaluations == ()
    assert candidates[0].status == CandidateStatus.REJECTED
    assert candidates[0].rejection_reason == CandidateRejectionReason.NO_AVAILABLE_ROUTE


@pytest.mark.asyncio
async def test_best_futures_venue_comes_from_best_eligible_venue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates, evaluations = await _evaluate(
        monkeypatch,
        base_assets=("ADA",),
        routes=(
            _route("ADA", futures_exchange=Exchange.BINANCE, futures_id=20),
            _route("ADA", futures_exchange=Exchange.BYBIT, futures_id=21),
        ),
        rows=(
            _row(
                "ADA",
                futures_id=20,
                exchange=Exchange.BINANCE,
                mean=Decimal("0.00004"),
                median=Decimal("0.00004"),
                positive_ratio=Decimal("0.60"),
                stability=Decimal("50"),
            ),
            _row(
                "ADA",
                futures_id=21,
                exchange=Exchange.BYBIT,
                mean=Decimal("0.00020"),
                median=Decimal("0.00020"),
                positive_ratio=Decimal("0.90"),
                stability=Decimal("85"),
            ),
        ),
    )

    by_exchange = {item.futures_exchange: item for item in evaluations}
    assert by_exchange[Exchange.BINANCE].status == CandidateStatus.REJECTED
    assert by_exchange[Exchange.BINANCE].rejection_reason == (
        CandidateRejectionReason.POSITIVE_RATIO_TOO_LOW
    )
    assert by_exchange[Exchange.BYBIT].status == CandidateStatus.FUNDING_ELIGIBLE
    assert candidates[0].status == CandidateStatus.FUNDING_ELIGIBLE
    assert candidates[0].best_futures_exchange == Exchange.BYBIT


def test_current_funding_spike_does_not_dominate_historical_score() -> None:
    permissive_settings = replace(
        DEFAULT_TRADING_SETTINGS,
        candidate_min_positive_ratio=Decimal("0.50"),
        candidate_min_stability_score=Decimal("0"),
    )
    spike = evaluate_futures_venue(
        symbol_id=1,
        base_asset="SPIKE",
        futures_instrument_id=20,
        futures_symbol="SPIKEUSDT",
        futures_exchange=Exchange.BINANCE,
        row=_row(
            "SPIKE",
            futures_id=20,
            current=Decimal("0.0030"),
            mean=Decimal("0.00005"),
            median=Decimal("0.00001"),
            positive_ratio=Decimal("0.52"),
            stability=Decimal("30"),
        ),
        settings=permissive_settings,
        evaluated_at=NOW,
    )
    stable = evaluate_futures_venue(
        symbol_id=2,
        base_asset="STABLE",
        futures_instrument_id=21,
        futures_symbol="STABLEUSDT",
        futures_exchange=Exchange.BYBIT,
        row=_row(
            "STABLE",
            futures_id=21,
            exchange=Exchange.BYBIT,
            current=Decimal("0.0004"),
            mean=Decimal("0.00025"),
            median=Decimal("0.00023"),
            positive_ratio=Decimal("0.96"),
            stability=Decimal("90"),
        ),
        settings=permissive_settings,
        evaluated_at=NOW,
    )

    assert stable.funding_score > spike.funding_score


def test_current_negative_tolerance_and_strong_negative_filter() -> None:
    slightly_negative = evaluate_futures_venue(
        symbol_id=1,
        base_asset="BTC",
        futures_instrument_id=20,
        futures_symbol="BTCUSDT",
        futures_exchange=Exchange.BINANCE,
        row=_row("BTC", futures_id=20, current=Decimal("-0.00005")),
        settings=DEFAULT_TRADING_SETTINGS,
        evaluated_at=NOW,
    )
    strongly_negative = evaluate_futures_venue(
        symbol_id=1,
        base_asset="BTC",
        futures_instrument_id=20,
        futures_symbol="BTCUSDT",
        futures_exchange=Exchange.BINANCE,
        row=_row("BTC", futures_id=20, current=Decimal("-0.0002")),
        settings=DEFAULT_TRADING_SETTINGS,
        evaluated_at=NOW,
    )

    assert slightly_negative.status == CandidateStatus.FUNDING_ELIGIBLE
    assert strongly_negative.status == CandidateStatus.REJECTED
    assert strongly_negative.rejection_reason == (
        CandidateRejectionReason.CURRENT_FUNDING_TOO_NEGATIVE
    )


@pytest.mark.parametrize(
    ("row_kwargs", "reason"),
    [
        (
            {"events": 8},
            CandidateRejectionReason.INSUFFICIENT_FUNDING_HISTORY,
        ),
        (
            {"mean": Decimal("0")},
            CandidateRejectionReason.MEAN_FUNDING_TOO_LOW,
        ),
        (
            {"median": Decimal("0")},
            CandidateRejectionReason.MEDIAN_FUNDING_TOO_LOW,
        ),
        (
            {"positive_ratio": Decimal("0.69")},
            CandidateRejectionReason.POSITIVE_RATIO_TOO_LOW,
        ),
        (
            {"stability": Decimal("59.99")},
            CandidateRejectionReason.STABILITY_TOO_LOW,
        ),
        (
            {"data_quality": DataQuality.PARTIAL},
            CandidateRejectionReason.POOR_DATA_QUALITY,
        ),
    ],
)
def test_rejection_reasons_are_explainable(
    row_kwargs: dict[str, object],
    reason: CandidateRejectionReason,
) -> None:
    evaluation = evaluate_futures_venue(
        symbol_id=1,
        base_asset="BTC",
        futures_instrument_id=20,
        futures_symbol="BTCUSDT",
        futures_exchange=Exchange.BINANCE,
        row=_row("BTC", futures_id=20, **row_kwargs),
        settings=DEFAULT_TRADING_SETTINGS,
        evaluated_at=NOW,
    )

    assert evaluation.status == CandidateStatus.REJECTED
    assert evaluation.rejection_reason == reason


def test_score_components_are_bounded_and_reliability_is_separate() -> None:
    stats = _stats(
        mean=Decimal("0.01"),
        median=Decimal("0.01"),
        positive_ratio=Decimal("2"),
        stability=Decimal("200"),
        events=60,
        trend=FundingTrend.IMPROVING,
    )

    components = score_components(stats)

    assert components["stability"] == Decimal("100.00")
    assert components["positive_ratio"] == Decimal("100.00")
    assert components["funding_strength"] == Decimal("100.00")
    assert components["total"] == Decimal("100.00")
    assert reliability_for(stats, DEFAULT_TRADING_SETTINGS) == CandidateReliability.HIGH


def test_percent_inputs_use_percent_units_for_candidate_settings() -> None:
    settings = SettingsService().build_settings(
        total_capital="4000",
        spot_budget="2000",
        futures_margin_budget="2000",
        futures_leverage="1",
        quote_asset="USDT",
        spot_maker_base_fee_percent="0.1",
        spot_taker_base_fee_percent="0.1",
        futures_maker_base_fee_percent="0.02",
        futures_taker_base_fee_percent="0.05",
        fee_discount_percent="45",
        candidate_min_mean_funding_rate_percent="0.03",
        candidate_min_median_funding_rate_percent="0.02",
        candidate_min_positive_ratio_percent="70",
        candidate_max_current_negative_rate_percent="-0.01",
    )

    assert settings.candidate_min_mean_funding_rate == Decimal("0.0003")
    assert settings.candidate_min_median_funding_rate == Decimal("0.0002")
    assert settings.candidate_min_positive_ratio == Decimal("0.70")
    assert settings.candidate_max_current_negative_rate == Decimal("-0.0001")


@pytest.mark.asyncio
async def test_failed_refresh_does_not_upsert_or_wipe_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate_repo = FakeCandidateRepository()
    service = FundingCandidateDiscoveryService(
        settings=Settings(database_url="postgresql://example"),
        registry=object(),  # type: ignore[arg-type]
        symbols=object(),  # type: ignore[arg-type]
        instruments=object(),  # type: ignore[arg-type]
        routes=object(),  # type: ignore[arg-type]
        settings_repo=FakeSettingsRepository(),  # type: ignore[arg-type]
        candidates=candidate_repo,  # type: ignore[arg-type]
        funding_sync=object(),  # type: ignore[arg-type]
        funding_statistics=object(),  # type: ignore[arg-type]
        funding_sync_repo=object(),  # type: ignore[arg-type]
        fee_schedules=object(),  # type: ignore[arg-type]
        capital_allocations=object(),  # type: ignore[arg-type]
        route_markets=object(),  # type: ignore[arg-type]
    )

    class FailingInstrumentSyncService:
        def __init__(self, *args: object) -> None:
            pass

        async def sync_instruments(self, exchanges=None):  # noqa: ANN001
            raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(
        candidate_service,
        "InstrumentSyncService",
        FailingInstrumentSyncService,
    )

    with pytest.raises(RuntimeError, match="metadata unavailable"):
        await service.refresh()

    assert candidate_repo.upsert_candidates_called is False
    assert candidate_repo.finish_status == CandidateRefreshStatus.FAILED


async def _evaluate(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_assets: tuple[str, ...],
    routes: tuple[StrategyRoute, ...],
    rows: tuple[FundingTableRow, ...],
) -> tuple[tuple[FundingCandidate, ...], tuple[FundingCandidateVenueEvaluation, ...]]:
    monkeypatch.setattr(
        candidate_service,
        "FundingReportService",
        lambda *args: FakeFundingReport(rows),
    )
    service = FundingCandidateDiscoveryService(
        settings=Settings(database_url="postgresql://example"),
        registry=object(),  # type: ignore[arg-type]
        symbols=FakeSymbols(),  # type: ignore[arg-type]
        instruments=object(),  # type: ignore[arg-type]
        routes=object(),  # type: ignore[arg-type]
        settings_repo=object(),  # type: ignore[arg-type]
        candidates=object(),  # type: ignore[arg-type]
        funding_sync=object(),  # type: ignore[arg-type]
        funding_statistics=object(),  # type: ignore[arg-type]
        funding_sync_repo=object(),  # type: ignore[arg-type]
        fee_schedules=FakeFeeSchedules(),  # type: ignore[arg-type]
        capital_allocations=FakeCapitalAllocations(),  # type: ignore[arg-type]
        route_markets=FakeRouteMarkets(),  # type: ignore[arg-type]
    )
    return await service.evaluate_candidates(
        DEFAULT_TRADING_SETTINGS,
        base_assets=base_assets,
        routes=routes,
        evaluated_at=NOW,
    )


class FakeFundingReport:
    def __init__(self, rows: tuple[FundingTableRow, ...]) -> None:
        self._rows = rows

    async def table_rows(self, **kwargs: object) -> tuple[FundingTableRow, ...]:
        return self._rows


class FakeSymbols:
    async def list_canonical_assets(
        self,
        base_assets: tuple[str, ...] | None = None,
    ) -> tuple[tuple[int, str], ...]:
        return tuple(
            (index + 1, base_asset)
            for index, base_asset in enumerate(base_assets or ())
        )


class FakeFeeSchedules:
    async def list_schedules(self) -> tuple[object, ...]:
        return ()


class FakeCapitalAllocations:
    async def list_allocations(self) -> tuple[object, ...]:
        return ()


class FakeRouteMarkets:
    async def list_snapshots(self, *args: object, **kwargs: object) -> dict[int, object]:
        return {}


class FakeSettingsRepository:
    async def get(self) -> TradingSettings:
        return DEFAULT_TRADING_SETTINGS


class FakeCandidateRepository:
    def __init__(self) -> None:
        self.upsert_candidates_called = False
        self.finish_status: CandidateRefreshStatus | None = None

    async def start_run(self) -> CandidateRefreshRun:
        return CandidateRefreshRun(
            id=1,
            status=CandidateRefreshStatus.RUNNING,
            started_at=NOW,
            completed_at=None,
            assets_discovered=0,
            assets_with_routes=0,
            venues_evaluated=0,
            eligible_assets=0,
            ready_for_analysis=0,
            rejected_assets=0,
            error_count=0,
        )

    async def finish_run(
        self,
        run_id: int | None,
        **kwargs: object,
    ) -> CandidateRefreshRun:
        self.finish_status = kwargs["status"]
        status = kwargs["status"]
        if not isinstance(status, CandidateRefreshStatus):
            raise TypeError("expected candidate refresh status")
        return CandidateRefreshRun(
            id=run_id,
            status=status,
            started_at=NOW,
            completed_at=NOW,
            assets_discovered=0,
            assets_with_routes=0,
            venues_evaluated=0,
            eligible_assets=0,
            ready_for_analysis=0,
            rejected_assets=0,
            error_count=1,
            errors=("metadata unavailable",),
        )

    async def upsert_candidates(self, candidates: object) -> int:
        self.upsert_candidates_called = True
        return 0

    async def upsert_venue_evaluations(self, evaluations: object) -> int:
        return 0


def _route(
    base_asset: str,
    *,
    route_id: int = 1,
    spot_exchange: Exchange = Exchange.BINANCE,
    futures_exchange: Exchange = Exchange.BINANCE,
    futures_id: int = 20,
) -> StrategyRoute:
    return StrategyRoute(
        id=route_id,
        symbol_id=1,
        base_asset=base_asset,
        quote_asset="USDT",
        spot_exchange=spot_exchange,
        spot_symbol=f"{base_asset}USDT",
        spot_instrument_id=10,
        futures_exchange=futures_exchange,
        futures_symbol=f"{base_asset}USDT",
        futures_instrument_id=futures_id,
        execution_broker=ExecutionBroker.TIGER,
        route_status=RouteStatus.ACTIVE,
        route_eligible=True,
    )


def _row(
    base_asset: str,
    *,
    futures_id: int,
    exchange: Exchange = Exchange.BINANCE,
    current: Decimal = Decimal("0.0001"),
    mean: Decimal = Decimal("0.0001"),
    median: Decimal = Decimal("0.0001"),
    positive_ratio: Decimal = Decimal("1"),
    stability: Decimal = Decimal("90"),
    events: int = 42,
    data_quality: DataQuality = DataQuality.GOOD,
) -> FundingTableRow:
    stats = _stats(
        symbol_id=1,
        futures_id=futures_id,
        exchange=exchange,
        mean=mean,
        median=median,
        positive_ratio=positive_ratio,
        stability=stability,
        events=events,
        data_quality=data_quality,
    )
    return FundingTableRow(
        symbol_id=1,
        base_asset=base_asset,
        futures_symbol=f"{base_asset}USDT",
        current=FundingCurrent(
            symbol_id=1,
            futures_symbol=f"{base_asset}USDT",
            mark_price=Decimal("100"),
            index_price=Decimal("100"),
            last_funding_rate=current,
            next_funding_time=NOW,
            interest_rate=Decimal("0.0001"),
            funding_interval_hours=Decimal("8"),
            updated_at=NOW,
            exchange=exchange,
            exchange_id=1 if exchange == Exchange.BINANCE else 2,
            futures_instrument_id=futures_id,
        ),
        primary_statistics=stats,
        statistics_7d=None,
        statistics_14d=stats,
        statistics_30d=None,
        sync_state=None,
        gross_funding_estimate_30d=Decimal("0"),
        exchange=exchange,
        futures_instrument_id=futures_id,
    )


def _stats(
    *,
    symbol_id: int = 1,
    futures_id: int = 20,
    exchange: Exchange = Exchange.BINANCE,
    mean: Decimal = Decimal("0.0001"),
    median: Decimal = Decimal("0.0001"),
    positive_ratio: Decimal = Decimal("1"),
    stability: Decimal = Decimal("90"),
    events: int = 42,
    trend: FundingTrend = FundingTrend.STABLE,
    data_quality: DataQuality = DataQuality.GOOD,
) -> FundingStatistics:
    normalized_positive_ratio = min(max(positive_ratio, Decimal("0")), Decimal("1"))
    positive_count = int(Decimal(events) * normalized_positive_ratio)
    negative_count = events - positive_count
    return FundingStatistics(
        symbol_id=symbol_id,
        window_days=14,
        calculated_at=NOW,
        event_count=events,
        first_event_at=NOW,
        last_event_at=NOW,
        mean_rate=mean,
        median_rate=median,
        min_rate=mean,
        max_rate=mean,
        stddev_rate=Decimal("0"),
        cumulative_rate=mean * Decimal(events),
        positive_count=positive_count,
        negative_count=negative_count,
        zero_count=0,
        positive_ratio=positive_ratio,
        negative_ratio=Decimal("1") - normalized_positive_ratio,
        current_positive_streak=positive_count,
        longest_positive_streak=positive_count,
        current_negative_streak=negative_count,
        longest_negative_streak=negative_count,
        average_positive_rate=mean,
        average_negative_rate=Decimal("0"),
        funding_interval_hours=Decimal("8"),
        estimated_events_per_day=Decimal("3"),
        estimated_daily_rate=mean * Decimal("3"),
        estimated_30d_rate=mean * Decimal("90"),
        negative_events_last_24h=0,
        negative_events_last_3d=0,
        stability_score=stability,
        trend=trend,
        reversal_warning=False,
        data_quality=data_quality,
        exchange=exchange,
        exchange_id=1 if exchange == Exchange.BINANCE else 2,
        futures_instrument_id=futures_id,
    )
