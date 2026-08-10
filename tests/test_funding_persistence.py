from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.domain.enums import (
    FundingRegime,
    HoldAssessmentStatus,
    HoldReasonCode,
)
from funding_terminal.domain.funding import (
    DataQuality,
    FundingEvent,
    FundingStatistics,
    FundingTrend,
)
from funding_terminal.domain.funding_persistence import (
    FundingPersistenceSettings,
    calculate_position_hold_assessment,
)

NOW = datetime(2026, 8, 10, 12, tzinfo=UTC)
DEFAULTS = FundingPersistenceSettings()


def test_persistence_metrics_and_zero_neutral_streak() -> None:
    assessment = _assess(
        _events(("0.0005", "0", "-0.0001", "-0.0002")),
        stats14=_stats(mean="0.00005", positive_ratio="0.50", event_count=12),
    )

    assert assessment.metrics_3.event_count == 3
    assert assessment.persistence_3 == Decimal("0")
    assert assessment.metrics_3.negative_event_ratio == Decimal("0.6666666666666666666666666667")
    assert assessment.consecutive_negative_events == 2


def test_single_negative_event_does_not_exit_when_short_mean_positive() -> None:
    assessment = _assess(
        _events(("0.0005", "0.0004", "0.0006", "0.0003", "-0.00005")),
        stats14=_stats(mean="0.0003", positive_ratio="0.85", event_count=42),
        futures_notional=Decimal("2000"),
    )

    assert assessment.short_mean > 0
    assert assessment.status != HoldAssessmentStatus.EXIT_CANDIDATE
    assert HoldReasonCode.LATEST_FUNDING_NEGATIVE in assessment.reason_codes


def test_persistent_negative_funding_becomes_exit_candidate() -> None:
    events = _events(
        ("0.0004", "0.0003", "0.0002", "-0.0001", "-0.0002", "-0.0003"),
        start=NOW - timedelta(hours=48),
    )

    assessment = _assess(
        events,
        stats14=_stats(mean="0.00005", positive_ratio="0.45", event_count=42),
        futures_notional=Decimal("2000"),
    )

    assert assessment.status == HoldAssessmentStatus.EXIT_CANDIDATE
    assert assessment.funding_regime == FundingRegime.PERSISTENT_NEGATIVE
    assert assessment.consecutive_negative_events == 3
    assert assessment.negative_regime_started_at == NOW - timedelta(hours=24)
    assert assessment.negative_duration_hours == Decimal("24")
    assert HoldReasonCode.MULTIPLE_NEGATIVE_EVENTS in assessment.reason_codes
    assert HoldReasonCode.NEGATIVE_INCREMENTAL_HOLD_VALUE in assessment.reason_codes


def test_falling_but_positive_funding_is_watch_not_exit() -> None:
    assessment = _assess(
        _events(("0.0005", "0.0004", "0.0003", "0.0002", "0.0001")),
        stats14=_stats(mean="0.0003", positive_ratio="1", event_count=42),
        futures_notional=Decimal("2000"),
    )

    assert assessment.funding_trend == FundingTrend.DETERIORATING
    assert assessment.short_mean > 0
    assert assessment.status == HoldAssessmentStatus.WATCH
    assert HoldReasonCode.FALLING_BUT_POSITIVE in assessment.reason_codes


def test_latest_negative_with_healthy_long_context_is_not_exit() -> None:
    rates = tuple("0.0002" for _ in range(11)) + ("-0.00001",)
    assessment = _assess(
        _events(rates),
        stats14=_stats(mean="0.00018", positive_ratio="0.85", event_count=42),
        futures_notional=Decimal("2000"),
    )

    assert assessment.consecutive_negative_events == 1
    assert assessment.persistence_14d == Decimal("0.85")
    assert assessment.status != HoldAssessmentStatus.EXIT_CANDIDATE


def test_healthy_positive_funding_is_keep() -> None:
    assessment = _assess(
        _events(tuple("0.0002" for _ in range(12))),
        stats14=_stats(mean="0.0002", positive_ratio="1", event_count=42),
        futures_notional=Decimal("2000"),
    )

    assert assessment.status == HoldAssessmentStatus.KEEP
    assert HoldReasonCode.HEALTHY_POSITIVE_FUNDING in assessment.reason_codes
    assert HoldReasonCode.HIGH_POSITIVE_PERSISTENCE in assessment.reason_codes


def test_stale_history_is_watch_not_keep_or_exit() -> None:
    assessment = _assess(
        _events(("0.0002", "0.0002", "0.0002")),
        stats14=_stats(
            mean="0.0002",
            positive_ratio="1",
            event_count=42,
            quality=DataQuality.STALE,
        ),
    )

    assert assessment.status == HoldAssessmentStatus.WATCH
    assert HoldReasonCode.STALE_FUNDING_DATA in assessment.reason_codes


def test_insufficient_history_is_watch() -> None:
    assessment = _assess(
        _events(("0.0002", "-0.0001")),
        stats14=_stats(mean="0.0001", positive_ratio="0.50", event_count=2),
    )

    assert assessment.status == HoldAssessmentStatus.WATCH
    assert HoldReasonCode.INSUFFICIENT_HISTORY in assessment.reason_codes


def test_trend_tolerance_keeps_small_changes_stable() -> None:
    settings = FundingPersistenceSettings(funding_trend_tolerance_rate=Decimal("0.00005"))
    assessment = _assess(
        _events(("0.00010", "0.00012", "0.00009", "0.00011", "0.00010", "0.00012")),
        stats14=_stats(mean="0.00010", positive_ratio="1", event_count=42),
        settings=settings,
    )

    assert assessment.funding_trend == FundingTrend.STABLE


def test_incremental_hold_economics_excludes_sunk_entry_fees() -> None:
    rate = Decimal("0.0003333333333333333333333333")
    assessment = _assess(
        _events(tuple(str(rate) for _ in range(6))),
        stats14=_stats(
            mean=str(rate),
            positive_ratio="1",
            event_count=42,
            events_per_day=Decimal("1"),
        ),
        futures_notional=Decimal("10000"),
        exit_costs=Decimal("5"),
    )

    assert assessment.hold_value_3d.expected_future_funding.quantize(
        Decimal("0.000001")
    ) == Decimal("10.000000")
    assert assessment.hold_value_3d.expected_future_exit_costs == Decimal("5")
    assert assessment.hold_value_3d.incremental_hold_value.quantize(
        Decimal("0.000001")
    ) == Decimal("5.000000")


def _assess(
    events: tuple[FundingEvent, ...],
    *,
    stats14: FundingStatistics | None,
    settings: FundingPersistenceSettings = DEFAULTS,
    futures_notional: Decimal = Decimal("0"),
    exit_costs: Decimal = Decimal("0"),
):
    return calculate_position_hold_assessment(
        route_id=1,
        events=events,
        statistics_7d=None,
        statistics_14d=stats14,
        settings=settings,
        futures_notional=futures_notional,
        estimated_future_exit_costs=exit_costs,
        evaluated_at=NOW,
    )


def _events(
    rates: tuple[str, ...],
    *,
    start: datetime | None = None,
) -> tuple[FundingEvent, ...]:
    first = start or (NOW - timedelta(hours=8 * (len(rates) - 1)))
    return tuple(
        FundingEvent(
            symbol_id=1,
            futures_symbol="BTCUSDT",
            funding_time=first + timedelta(hours=8 * index),
            funding_rate=Decimal(rate),
            mark_price=Decimal("100"),
            source="BYBIT_API",
            futures_instrument_id=20,
        )
        for index, rate in enumerate(rates)
    )


def _stats(
    *,
    mean: str,
    positive_ratio: str,
    event_count: int,
    quality: DataQuality = DataQuality.GOOD,
    events_per_day: Decimal = Decimal("3"),
) -> FundingStatistics:
    mean_rate = Decimal(mean)
    positive = int(Decimal(event_count) * Decimal(positive_ratio))
    negative = event_count - positive
    return FundingStatistics(
        symbol_id=1,
        window_days=14,
        calculated_at=NOW,
        event_count=event_count,
        first_event_at=NOW - timedelta(days=14),
        last_event_at=NOW - timedelta(hours=8),
        mean_rate=mean_rate,
        median_rate=mean_rate,
        min_rate=mean_rate,
        max_rate=mean_rate,
        stddev_rate=Decimal("0"),
        cumulative_rate=mean_rate * Decimal(event_count),
        positive_count=positive,
        negative_count=negative,
        zero_count=0,
        positive_ratio=Decimal(positive_ratio),
        negative_ratio=Decimal(negative) / Decimal(event_count),
        current_positive_streak=positive,
        longest_positive_streak=positive,
        current_negative_streak=negative,
        longest_negative_streak=negative,
        average_positive_rate=mean_rate if mean_rate > 0 else Decimal("0"),
        average_negative_rate=mean_rate if mean_rate < 0 else Decimal("0"),
        funding_interval_hours=Decimal("24") / events_per_day,
        estimated_events_per_day=events_per_day,
        estimated_daily_rate=mean_rate * events_per_day,
        estimated_30d_rate=mean_rate * events_per_day * Decimal("30"),
        negative_events_last_24h=0,
        negative_events_last_3d=0,
        stability_score=Decimal("90"),
        trend=FundingTrend.STABLE,
        reversal_warning=False,
        data_quality=quality,
        futures_instrument_id=20,
    )
