from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.domain.enums import FundingRegime, HoldAssessmentStatus, HoldReasonCode
from funding_terminal.domain.funding import (
    DataQuality,
    FundingEvent,
    FundingStatistics,
    FundingTrend,
)

ZERO = Decimal("0")
HOLD_HORIZON_DAYS = (Decimal("1"), Decimal("3"), Decimal("7"))


@dataclass(frozen=True, slots=True)
class FundingPersistenceSettings:
    exit_negative_events_threshold: int = 3
    exit_min_positive_persistence: Decimal = Decimal("0.50")
    exit_short_window_events: int = 3
    watch_short_mean_threshold: Decimal = Decimal("0.00005")
    funding_trend_tolerance_rate: Decimal = Decimal("0.00005")


@dataclass(frozen=True, slots=True)
class PositionContext:
    opened_at: datetime | None
    spot_quantity: Decimal
    futures_quantity: Decimal
    spot_entry_price: Decimal
    futures_entry_price: Decimal
    entry_basis: Decimal


@dataclass(frozen=True, slots=True)
class FundingWindowMetrics:
    label: str
    event_count: int
    mean_funding_rate: Decimal
    median_funding_rate: Decimal
    positive_event_ratio: Decimal
    negative_event_ratio: Decimal
    cumulative_funding_rate: Decimal
    latest_funding_rate: Decimal | None
    previous_funding_rate: Decimal | None
    consecutive_positive_events: int
    consecutive_negative_events: int
    funding_change: Decimal | None
    short_term_vs_long_term_ratio: Decimal | None


@dataclass(frozen=True, slots=True)
class IncrementalHoldValue:
    horizon_days: Decimal
    expected_future_funding: Decimal
    expected_future_basis_effect: Decimal
    expected_future_exit_costs: Decimal
    incremental_hold_value: Decimal


@dataclass(frozen=True, slots=True)
class PositionHoldAssessment:
    route_id: int
    status: HoldAssessmentStatus
    funding_regime: FundingRegime
    funding_trend: FundingTrend
    latest_funding_rate: Decimal | None
    short_mean: Decimal
    medium_mean: Decimal
    long_mean: Decimal
    persistence_3: Decimal
    persistence_6: Decimal
    persistence_12: Decimal
    persistence_7d: Decimal
    persistence_14d: Decimal
    consecutive_negative_events: int
    negative_regime_started_at: datetime | None
    negative_duration_hours: Decimal
    hold_value_1d: IncrementalHoldValue
    hold_value_3d: IncrementalHoldValue
    hold_value_7d: IncrementalHoldValue
    metrics_3: FundingWindowMetrics
    metrics_6: FundingWindowMetrics
    metrics_12: FundingWindowMetrics
    metrics_7d: FundingWindowMetrics
    metrics_14d: FundingWindowMetrics
    reason_codes: tuple[HoldReasonCode, ...]
    warnings: tuple[str, ...]
    data_quality: DataQuality
    evaluated_at: datetime
    position_context: PositionContext | None = None


def calculate_position_hold_assessment(
    *,
    route_id: int,
    events: tuple[FundingEvent, ...],
    statistics_7d: FundingStatistics | None,
    statistics_14d: FundingStatistics | None,
    settings: FundingPersistenceSettings,
    futures_notional: Decimal = ZERO,
    estimated_future_exit_costs: Decimal = ZERO,
    position_context: PositionContext | None = None,
    evaluated_at: datetime | None = None,
) -> PositionHoldAssessment:
    now = _ensure_utc(evaluated_at or datetime.now(UTC))
    sorted_events = tuple(sorted(events, key=lambda item: _ensure_utc(item.funding_time)))

    metrics_12 = _event_metrics("last_12_events", sorted_events[-12:], ZERO)
    long_mean = (
        statistics_14d.mean_rate if statistics_14d is not None else metrics_12.mean_funding_rate
    )
    metrics_3 = _event_metrics("last_3_events", sorted_events[-3:], long_mean)
    metrics_6 = _event_metrics("last_6_events", sorted_events[-6:], long_mean)
    metrics_12 = _event_metrics("last_12_events", sorted_events[-12:], long_mean)
    metrics_7d = _period_metrics(
        "7d",
        sorted_events,
        days=7,
        evaluated_at=now,
        statistics=statistics_7d,
        long_mean=long_mean,
    )
    metrics_14d = _period_metrics(
        "14d",
        sorted_events,
        days=14,
        evaluated_at=now,
        statistics=statistics_14d,
        long_mean=long_mean,
    )

    short_window = max(settings.exit_short_window_events, 1)
    short_metrics = _event_metrics(
        f"last_{short_window}_events",
        sorted_events[-short_window:],
        long_mean,
    )
    medium_metrics = metrics_6 if metrics_6.event_count else metrics_12
    trend = _trend(
        short_metrics.mean_funding_rate,
        medium_metrics.mean_funding_rate,
        long_mean,
        settings.funding_trend_tolerance_rate,
        short_metrics.event_count,
        medium_metrics.event_count,
        metrics_14d.event_count,
    )
    data_quality = _data_quality(sorted_events, statistics_14d, settings)
    latest = sorted_events[-1].funding_rate if sorted_events else None
    negative_started_at = _negative_regime_started_at(sorted_events)
    negative_duration = _negative_duration_hours(negative_started_at, now)
    persistence_reference = _persistence_reference(metrics_12, metrics_14d)
    regime = _regime(
        short_metrics.mean_funding_rate,
        persistence_reference,
        metrics_12.consecutive_negative_events,
        settings,
    )
    events_per_day = _events_per_day(sorted_events, statistics_14d)
    hold_values = _hold_values(
        funding_rate_per_event=(
            short_metrics.mean_funding_rate
            if data_quality not in {DataQuality.INSUFFICIENT, DataQuality.STALE}
            else ZERO
        ),
        events_per_day=events_per_day,
        futures_notional=futures_notional,
        estimated_future_exit_costs=estimated_future_exit_costs,
    )

    reasons, warnings = _reasons(
        data_quality=data_quality,
        event_count=short_metrics.event_count,
        latest=latest,
        short_mean=short_metrics.mean_funding_rate,
        persistence=persistence_reference,
        negative_streak=metrics_12.consecutive_negative_events,
        trend=trend,
        regime=regime,
        hold_value_3d=hold_values[Decimal("3")],
        settings=settings,
    )
    status = _status_from_reasons(
        data_quality=data_quality,
        reasons=reasons,
        short_mean=short_metrics.mean_funding_rate,
        persistence=persistence_reference,
        negative_streak=metrics_12.consecutive_negative_events,
        trend=trend,
        hold_value_3d=hold_values[Decimal("3")],
        settings=settings,
    )

    return PositionHoldAssessment(
        route_id=route_id,
        status=status,
        funding_regime=regime,
        funding_trend=trend,
        latest_funding_rate=latest,
        short_mean=short_metrics.mean_funding_rate,
        medium_mean=medium_metrics.mean_funding_rate,
        long_mean=long_mean,
        persistence_3=metrics_3.positive_event_ratio,
        persistence_6=metrics_6.positive_event_ratio,
        persistence_12=metrics_12.positive_event_ratio,
        persistence_7d=metrics_7d.positive_event_ratio,
        persistence_14d=metrics_14d.positive_event_ratio,
        consecutive_negative_events=metrics_12.consecutive_negative_events,
        negative_regime_started_at=negative_started_at,
        negative_duration_hours=negative_duration,
        hold_value_1d=hold_values[Decimal("1")],
        hold_value_3d=hold_values[Decimal("3")],
        hold_value_7d=hold_values[Decimal("7")],
        metrics_3=metrics_3,
        metrics_6=metrics_6,
        metrics_12=metrics_12,
        metrics_7d=metrics_7d,
        metrics_14d=metrics_14d,
        reason_codes=tuple(dict.fromkeys(reasons)),
        warnings=tuple(dict.fromkeys(warnings)),
        data_quality=data_quality,
        evaluated_at=now,
        position_context=position_context,
    )


def _event_metrics(
    label: str,
    events: tuple[FundingEvent, ...],
    long_mean: Decimal,
) -> FundingWindowMetrics:
    rates = tuple(event.funding_rate for event in events)
    event_count = len(rates)
    mean = _mean(rates)
    latest = rates[-1] if rates else None
    previous = rates[-2] if len(rates) > 1 else None
    positives = sum(1 for rate in rates if rate > ZERO)
    negatives = sum(1 for rate in rates if rate < ZERO)
    return FundingWindowMetrics(
        label=label,
        event_count=event_count,
        mean_funding_rate=mean,
        median_funding_rate=_median(rates),
        positive_event_ratio=_ratio(Decimal(positives), Decimal(event_count)),
        negative_event_ratio=_ratio(Decimal(negatives), Decimal(event_count)),
        cumulative_funding_rate=sum(rates, ZERO),
        latest_funding_rate=latest,
        previous_funding_rate=previous,
        consecutive_positive_events=_trailing_streak(rates, positive=True),
        consecutive_negative_events=_trailing_streak(rates, positive=False),
        funding_change=(latest - previous if latest is not None and previous is not None else None),
        short_term_vs_long_term_ratio=_ratio(mean, long_mean),
    )


def _period_metrics(
    label: str,
    events: tuple[FundingEvent, ...],
    *,
    days: int,
    evaluated_at: datetime,
    statistics: FundingStatistics | None,
    long_mean: Decimal,
) -> FundingWindowMetrics:
    if statistics is not None:
        latest = events[-1].funding_rate if events else None
        previous = events[-2].funding_rate if len(events) > 1 else None
        return FundingWindowMetrics(
            label=label,
            event_count=statistics.event_count,
            mean_funding_rate=statistics.mean_rate,
            median_funding_rate=statistics.median_rate,
            positive_event_ratio=statistics.positive_ratio,
            negative_event_ratio=statistics.negative_ratio,
            cumulative_funding_rate=statistics.cumulative_rate,
            latest_funding_rate=latest,
            previous_funding_rate=previous,
            consecutive_positive_events=statistics.current_positive_streak,
            consecutive_negative_events=statistics.current_negative_streak,
            funding_change=(
                latest - previous if latest is not None and previous is not None else None
            ),
            short_term_vs_long_term_ratio=_ratio(statistics.mean_rate, long_mean),
        )
    start_at = evaluated_at - timedelta(days=days)
    period_events = tuple(
        event for event in events if _ensure_utc(event.funding_time) >= start_at
    )
    return _event_metrics(label, period_events, long_mean)


def _data_quality(
    events: tuple[FundingEvent, ...],
    statistics_14d: FundingStatistics | None,
    settings: FundingPersistenceSettings,
) -> DataQuality:
    event_count = len(events)
    if event_count < settings.exit_short_window_events:
        return DataQuality.INSUFFICIENT
    if statistics_14d is None:
        return DataQuality.PARTIAL
    if statistics_14d.data_quality in {DataQuality.INSUFFICIENT, DataQuality.STALE}:
        return statistics_14d.data_quality
    if statistics_14d.event_count < settings.exit_short_window_events:
        return DataQuality.INSUFFICIENT
    return statistics_14d.data_quality


def _trend(
    short_mean: Decimal,
    medium_mean: Decimal,
    long_mean: Decimal,
    tolerance: Decimal,
    short_count: int,
    medium_count: int,
    long_count: int,
) -> FundingTrend:
    if short_count == 0 or medium_count == 0 or long_count == 0:
        return FundingTrend.UNKNOWN
    short_vs_medium = short_mean - medium_mean
    short_vs_long = short_mean - long_mean
    if abs(short_vs_medium) <= tolerance and abs(short_vs_long) <= tolerance:
        return FundingTrend.STABLE
    if short_vs_medium > tolerance and short_vs_long >= -tolerance:
        return FundingTrend.IMPROVING
    if short_vs_medium < -tolerance and short_vs_long <= tolerance:
        return FundingTrend.DETERIORATING
    if short_vs_long > tolerance:
        return FundingTrend.IMPROVING
    if short_vs_long < -tolerance:
        return FundingTrend.DETERIORATING
    return FundingTrend.STABLE


def _regime(
    short_mean: Decimal,
    persistence: Decimal,
    negative_streak: int,
    settings: FundingPersistenceSettings,
) -> FundingRegime:
    if negative_streak >= settings.exit_negative_events_threshold and short_mean < ZERO:
        return FundingRegime.PERSISTENT_NEGATIVE
    if short_mean < ZERO:
        return FundingRegime.NEGATIVE
    if (
        short_mean > settings.watch_short_mean_threshold
        and persistence >= Decimal("0.80")
        and negative_streak == 0
    ):
        return FundingRegime.STRONG_POSITIVE
    if short_mean > ZERO and persistence >= settings.exit_min_positive_persistence:
        return FundingRegime.POSITIVE
    return FundingRegime.WEAK


def _hold_values(
    *,
    funding_rate_per_event: Decimal,
    events_per_day: Decimal,
    futures_notional: Decimal,
    estimated_future_exit_costs: Decimal,
) -> dict[Decimal, IncrementalHoldValue]:
    values: dict[Decimal, IncrementalHoldValue] = {}
    for days in HOLD_HORIZON_DAYS:
        expected_funding = futures_notional * funding_rate_per_event * events_per_day * days
        basis_effect = ZERO
        incremental = expected_funding + basis_effect - estimated_future_exit_costs
        values[days] = IncrementalHoldValue(
            horizon_days=days,
            expected_future_funding=expected_funding,
            expected_future_basis_effect=basis_effect,
            expected_future_exit_costs=estimated_future_exit_costs,
            incremental_hold_value=incremental,
        )
    return values


def _reasons(
    *,
    data_quality: DataQuality,
    event_count: int,
    latest: Decimal | None,
    short_mean: Decimal,
    persistence: Decimal,
    negative_streak: int,
    trend: FundingTrend,
    regime: FundingRegime,
    hold_value_3d: IncrementalHoldValue,
    settings: FundingPersistenceSettings,
) -> tuple[list[HoldReasonCode], list[str]]:
    reasons: list[HoldReasonCode] = []
    warnings: list[str] = []
    if data_quality == DataQuality.INSUFFICIENT or event_count < settings.exit_short_window_events:
        reasons.append(HoldReasonCode.INSUFFICIENT_HISTORY)
        warnings.append("Funding history is insufficient for a confident hold decision.")
    if data_quality == DataQuality.STALE:
        reasons.append(HoldReasonCode.STALE_FUNDING_DATA)
        warnings.append("Funding history is stale; decision is downgraded to WATCH.")
    if latest is not None and latest < ZERO:
        reasons.append(HoldReasonCode.LATEST_FUNDING_NEGATIVE)
    if negative_streak >= settings.exit_negative_events_threshold:
        reasons.append(HoldReasonCode.MULTIPLE_NEGATIVE_EVENTS)
    if regime == FundingRegime.PERSISTENT_NEGATIVE:
        reasons.append(HoldReasonCode.PERSISTENT_NEGATIVE_FUNDING)
    if trend == FundingTrend.DETERIORATING:
        reasons.append(HoldReasonCode.FUNDING_DETERIORATING)
        if short_mean > ZERO:
            reasons.append(HoldReasonCode.FALLING_BUT_POSITIVE)
    if persistence < settings.exit_min_positive_persistence:
        reasons.append(HoldReasonCode.LOW_POSITIVE_PERSISTENCE)
    if short_mean > settings.watch_short_mean_threshold:
        reasons.append(HoldReasonCode.SHORT_MEAN_POSITIVE)
    else:
        reasons.append(HoldReasonCode.SHORT_MEAN_WEAK)
    if hold_value_3d.incremental_hold_value < ZERO:
        reasons.append(HoldReasonCode.NEGATIVE_INCREMENTAL_HOLD_VALUE)
    elif hold_value_3d.incremental_hold_value > ZERO:
        reasons.append(HoldReasonCode.POSITIVE_INCREMENTAL_HOLD_VALUE)
    if not _has_warning_reason(reasons):
        reasons.append(HoldReasonCode.HEALTHY_POSITIVE_FUNDING)
        reasons.append(HoldReasonCode.HIGH_POSITIVE_PERSISTENCE)
    return reasons, warnings


def _status_from_reasons(
    *,
    data_quality: DataQuality,
    reasons: list[HoldReasonCode],
    short_mean: Decimal,
    persistence: Decimal,
    negative_streak: int,
    trend: FundingTrend,
    hold_value_3d: IncrementalHoldValue,
    settings: FundingPersistenceSettings,
) -> HoldAssessmentStatus:
    if data_quality in {DataQuality.INSUFFICIENT, DataQuality.STALE}:
        return HoldAssessmentStatus.WATCH
    persistent_streak = (
        negative_streak >= settings.exit_negative_events_threshold
        and short_mean < ZERO
    )
    confirmed_deterioration = (
        short_mean < ZERO
        and trend == FundingTrend.DETERIORATING
        and persistence < settings.exit_min_positive_persistence
    )
    negative_hold_confirmed = (
        hold_value_3d.incremental_hold_value < ZERO
        and (persistent_streak or confirmed_deterioration or short_mean < ZERO)
    )
    if persistent_streak or confirmed_deterioration or negative_hold_confirmed:
        return HoldAssessmentStatus.EXIT_CANDIDATE
    if _has_warning_reason(reasons):
        return HoldAssessmentStatus.WATCH
    return HoldAssessmentStatus.KEEP


def _has_warning_reason(reasons: list[HoldReasonCode]) -> bool:
    warning_reasons = {
        HoldReasonCode.FUNDING_DETERIORATING,
        HoldReasonCode.LATEST_FUNDING_NEGATIVE,
        HoldReasonCode.MULTIPLE_NEGATIVE_EVENTS,
        HoldReasonCode.PERSISTENT_NEGATIVE_FUNDING,
        HoldReasonCode.LOW_POSITIVE_PERSISTENCE,
        HoldReasonCode.NEGATIVE_INCREMENTAL_HOLD_VALUE,
        HoldReasonCode.INSUFFICIENT_HISTORY,
        HoldReasonCode.STALE_FUNDING_DATA,
        HoldReasonCode.SHORT_MEAN_WEAK,
        HoldReasonCode.FALLING_BUT_POSITIVE,
    }
    return any(reason in warning_reasons for reason in reasons)


def _persistence_reference(
    metrics_12: FundingWindowMetrics,
    metrics_14d: FundingWindowMetrics,
) -> Decimal:
    if metrics_12.event_count:
        return metrics_12.positive_event_ratio
    return metrics_14d.positive_event_ratio


def _events_per_day(
    events: tuple[FundingEvent, ...],
    statistics_14d: FundingStatistics | None,
) -> Decimal:
    if statistics_14d is not None and statistics_14d.estimated_events_per_day > ZERO:
        return statistics_14d.estimated_events_per_day
    if len(events) < 2:
        return ZERO
    intervals = []
    for previous, current in zip(events, events[1:], strict=False):
        hours = _hours_between(previous.funding_time, current.funding_time)
        if hours > ZERO:
            intervals.append(hours)
    median_interval = _median(tuple(intervals))
    if median_interval <= ZERO:
        return ZERO
    return Decimal("24") / median_interval


def _negative_regime_started_at(events: tuple[FundingEvent, ...]) -> datetime | None:
    started_at: datetime | None = None
    for event in reversed(events):
        if event.funding_rate >= ZERO:
            break
        started_at = _ensure_utc(event.funding_time)
    return started_at


def _negative_duration_hours(started_at: datetime | None, evaluated_at: datetime) -> Decimal:
    if started_at is None:
        return ZERO
    return max(_hours_between(started_at, evaluated_at), ZERO)


def _trailing_streak(rates: tuple[Decimal, ...], *, positive: bool) -> int:
    count = 0
    for rate in reversed(rates):
        if (positive and rate > ZERO) or (not positive and rate < ZERO):
            count += 1
        else:
            break
    return count


def _mean(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        return ZERO
    return sum(values, ZERO) / Decimal(len(values))


def _median(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        return ZERO
    sorted_values = tuple(sorted(values))
    middle = len(sorted_values) // 2
    if len(sorted_values) % 2 == 1:
        return sorted_values[middle]
    return (sorted_values[middle - 1] + sorted_values[middle]) / Decimal("2")


def _ratio(value: Decimal, denominator: Decimal) -> Decimal:
    if denominator == ZERO:
        return ZERO
    return value / denominator


def _hours_between(start: datetime, end: datetime) -> Decimal:
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    return Decimal(str((end_utc - start_utc).total_seconds())) / Decimal("3600")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
