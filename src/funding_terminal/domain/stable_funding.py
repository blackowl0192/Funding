from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    current_funding_quality,
    ensure_utc,
)

ZERO = Decimal(0)
DAY = Decimal(86400)


def seconds(value: timedelta) -> Decimal:
    return Decimal(value.days * 86400 + value.seconds) + Decimal(value.microseconds) / 1000000


@dataclass(frozen=True, slots=True)
class RealizedPayment:
    at: datetime
    rate: Decimal


@dataclass(frozen=True, slots=True)
class DailyFunding:
    at: datetime
    observed_sum: Decimal | None
    complete: bool


@dataclass(frozen=True, slots=True)
class FundingWindow:
    days: int
    cumulative: Decimal | None
    mean_daily: Decimal | None
    median_daily: Decimal | None
    positive_days: int
    negative_days: int
    neutral_days: int
    complete_days: int
    positive_payments: int
    payment_count: int
    quality: DataQuality
    cadence_seconds: int | None
    daily: tuple[DailyFunding, ...]

    @property
    def positive_day_ratio(self) -> Decimal | None:
        return Decimal(self.positive_days) / self.days if self.quality == DataQuality.GOOD else None

    @property
    def positive_payment_ratio(self) -> Decimal | None:
        return Decimal(self.positive_payments) / self.payment_count if self.payment_count else None


@dataclass(frozen=True, slots=True)
class PositiveStreak:
    count: int = 0
    duration_hours: Decimal = ZERO
    first_at: datetime | None = None
    last_at: datetime | None = None

    @property
    def duration_days(self) -> Decimal:
        return self.duration_hours / 24


@dataclass(frozen=True, slots=True)
class StableHistory:
    windows: tuple[FundingWindow, ...]
    current_streak: PositiveStreak
    longest_streak: PositiveStreak
    first_at: datetime | None
    last_at: datetime | None
    recent: tuple[RealizedPayment, ...]
    ambiguous: bool

    def window(self, days: int) -> FundingWindow:
        return next(item for item in self.windows if item.days == days)


@dataclass(frozen=True, slots=True)
class ScannerFilters:
    days: int = 14
    min_positive_ratio: Decimal = Decimal("0.8")
    min_mean_daily: Decimal = ZERO
    min_median_daily: Decimal = ZERO
    min_streak_days: Decimal = Decimal(3)
    positive_current: bool = True
    limit: int = 30
    exchanges: tuple[Exchange, ...] = (Exchange.BINANCE, Exchange.BYBIT)

    def __post_init__(self) -> None:
        if self.days not in (7, 14, 30) or not 1 <= self.limit <= 30:
            raise ValueError("Invalid scanner period or limit")
        values = (
            self.min_positive_ratio,
            self.min_mean_daily,
            self.min_median_daily,
            self.min_streak_days,
        )
        if any(not value.is_finite() or value < 0 for value in values):
            raise ValueError("Scanner thresholds must be finite and nonnegative")
        if self.min_positive_ratio > 1 or self.min_streak_days > 365:
            raise ValueError("Scanner threshold outside supported range")
        if any(item not in (Exchange.BINANCE, Exchange.BYBIT) for item in self.exchanges):
            raise ValueError("Unsupported scanner exchange")


@dataclass(frozen=True, slots=True)
class StableVenue:
    base_asset: str
    instrument_id: int
    exchange: Exchange
    futures_symbol: str
    spot_exchanges: tuple[Exchange, ...]
    history: StableHistory
    current: FundingCurrent | None

    @property
    def forecast_daily(self) -> Decimal | None:
        if (
            self.current is None
            or self.current.last_funding_rate is None
            or not self.current.last_funding_rate.is_finite()
            or self.current.funding_interval_hours is None
            or not self.current.funding_interval_hours.is_finite()
            or self.current.funding_interval_hours <= 0
        ):
            return None
        return self.current.last_funding_rate * 24 / self.current.funding_interval_hours


@dataclass(frozen=True, slots=True)
class ScannerResult:
    rows: tuple[StableVenue, ...]
    venues: tuple[StableVenue, ...]
    checked: int
    passed: int
    rejections: dict[str, int]
    as_of: datetime


def _slot(at: datetime) -> datetime | None:
    at = ensure_utc(at)
    minute = at.replace(second=0, microsecond=0)
    offset = seconds(at - minute)
    if offset <= 5:
        return minute
    if offset >= 55:
        return minute + timedelta(minutes=1)
    return None


def _cadences(payments: Sequence[RealizedPayment]) -> set[int]:
    slots = [_slot(item.at) for item in payments]
    gaps: set[int] = set()
    for before, after in zip(slots, slots[1:], strict=False):
        if before is None or after is None:
            gaps.add(0)
        else:
            gaps.add(int(seconds(after - before)))
    return gaps


def _window(payments: Sequence[RealizedPayment], end: datetime, days: int) -> FundingWindow:
    start = end - timedelta(days=days)
    inside = [item for item in payments if start <= item.at < end]
    before = next((item for item in reversed(payments) if item.at < start), None)
    after = next((item for item in payments if item.at >= end), None)
    edges = ([before] if before else []) + inside + ([after] if after else [])
    gaps = _cadences(edges)
    valid_gaps = [gap for gap in gaps if 0 < gap <= 86400 and 86400 % gap == 0]
    cadence = min(valid_gaps) if valid_gaps else None
    slots = {_slot(item.at) for item in inside}
    sums: dict[datetime, Decimal] = {}
    daily_slots: dict[datetime, set[datetime]] = {}
    day_counts: Counter[datetime] = Counter()
    invalid_days: set[datetime] = set()
    for item in inside:
        day = item.at.replace(hour=0, minute=0, second=0, microsecond=0)
        sums[day] = sums.get(day, ZERO) + item.rate
        day_counts[day] += 1
        slot = _slot(item.at)
        if slot is not None:
            slot_day = slot.replace(hour=0, minute=0, second=0, microsecond=0)
            daily_slots.setdefault(slot_day, set()).add(slot)
            if slot_day != day:
                invalid_days.add(day)
        else:
            invalid_days.add(day)
    phase = _slot(edges[0].at) if edges else None
    daily: list[DailyFunding] = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        complete = False
        if cadence is not None and phase is not None and None not in slots:
            remainder = int(seconds(phase - day)) % cadence
            expected = {
                day + timedelta(seconds=value) for value in range(remainder, 86400, cadence)
            }
            actual = daily_slots.get(day, set())
            complete = (
                actual == expected and day_counts[day] == len(expected) and day not in invalid_days
            )
        daily.append(DailyFunding(day, sums.get(day), complete))
    complete_days = sum(item.complete for item in daily)
    quality = (
        DataQuality.GOOD
        if complete_days == days and gaps == {cadence}
        else DataQuality.PARTIAL
        if inside
        else DataQuality.INSUFFICIENT
    )
    totals = [
        item.observed_sum for item in daily if item.complete and item.observed_sum is not None
    ]
    cumulative = sum((item.rate for item in inside), ZERO) if inside else None
    ordered = sorted(totals)
    median = None
    if quality == DataQuality.GOOD:
        middle = days // 2
        median = ordered[middle] if days % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return FundingWindow(
        days,
        cumulative,
        cumulative / days if quality == DataQuality.GOOD and cumulative is not None else None,
        median,
        sum(value > 0 for value in totals),
        sum(value < 0 for value in totals),
        sum(value == 0 for value in totals),
        complete_days,
        sum(item.rate > 0 for item in inside),
        len(inside),
        quality,
        cadence,
        tuple(daily),
    )


def _streaks(payments: Sequence[RealizedPayment]) -> tuple[PositiveStreak, PositiveStreak]:
    gaps = _cadences(payments)
    valid = [gap for gap in gaps if 0 < gap <= 86400 and 86400 % gap == 0]
    # Without interval history, the shortest observed cadence gives a conservative
    # lower bound: larger gaps (including uncertain regime changes) break a run.
    cadence = min(valid) if valid else None
    current = longest = PositiveStreak()
    previous: RealizedPayment | None = None
    for payment in payments:
        if payment.rate <= 0:
            current = PositiveStreak()
        else:
            gap = _cadences((previous, payment)) if previous else set()
            first = (
                current.first_at
                if current.first_at is not None and current.count and gap == {cadence}
                else payment.at
            )
            count = current.count + 1 if current.count and gap == {cadence} else 1
            current = PositiveStreak(count, seconds(payment.at - first) / 3600, first, payment.at)
            if (current.duration_hours, current.count) > (longest.duration_hours, longest.count):
                longest = current
        previous = payment
    return current, longest


def calculate_stable_history(
    payments: Sequence[RealizedPayment],
    *,
    now: datetime,
) -> StableHistory:
    now = ensure_utc(now)
    # Duplicate timestamps with conflicting rates are not a usable history.
    unique: dict[datetime, Decimal] = {}
    conflict = False
    for item in payments:
        at = ensure_utc(item.at)
        if not item.rate.is_finite() or at > now + timedelta(seconds=5):
            conflict = True
            continue
        if at in unique and unique[at] != item.rate:
            conflict = True
        unique[at] = item.rate
    ordered = tuple(RealizedPayment(at, rate) for at, rate in sorted(unique.items()))
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    _, longest = _streaks(ordered)
    recent_gaps = _cadences(tuple(item for item in ordered if item.at >= end - timedelta(days=14)))
    valid_gaps = [gap for gap in recent_gaps if 0 < gap <= 86400 and 86400 % gap == 0]
    cadence = min(valid_gaps) if valid_gaps else None
    positive: list[RealizedPayment] = []
    for payment in reversed(ordered):
        if payment.rate <= 0:
            break
        if positive and _cadences((payment, positive[-1])) != {cadence}:
            break
        positive.append(payment)
    current = (
        PositiveStreak(
            len(positive),
            seconds(positive[0].at - positive[-1].at) / 3600,
            positive[-1].at,
            positive[0].at,
        )
        if positive
        else PositiveStreak()
    )
    return StableHistory(
        tuple(_window(ordered, end, days) for days in (7, 14, 30)),
        current,
        longest,
        ordered[0].at if ordered else None,
        ordered[-1].at if ordered else None,
        tuple(item for item in ordered if item.at >= end - timedelta(days=1)),
        conflict,
    )


def rolling_funding(history: StableHistory, *, now: datetime) -> Decimal | None:
    rates = [item.rate for item in history.recent if now - timedelta(days=1) < item.at <= now]
    return sum(rates, ZERO) if rates else None


def today_funding(history: StableHistory, *, now: datetime) -> Decimal | None:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rates = [item.rate for item in history.recent if start <= item.at <= now]
    return sum(rates, ZERO) if rates else None


def recent_history_complete(history: StableHistory, *, now: datetime) -> bool:
    cadence = history.window(7).cadence_seconds
    if cadence is None or not history.recent:
        return False
    phase = _slot(history.recent[0].at)
    if phase is None:
        return False
    start, end = now - timedelta(days=1), now - timedelta(seconds=30)
    expected: set[datetime] = set()
    at = phase
    while at <= end:
        if at > start:
            expected.add(at)
        at += timedelta(seconds=cadence)
    actual = {_slot(item.at) for item in history.recent if start < item.at <= end}
    return bool(expected) and actual == expected


def rejection_reasons(
    venue: StableVenue,
    filters: ScannerFilters,
    *,
    now: datetime,
    stale_seconds: int = 180,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if venue.exchange not in filters.exchanges:
        reasons.append("EXCHANGE_DISABLED")
    if not venue.spot_exchanges:
        reasons.append("NO_SPOT")
    quality = current_funding_quality(venue.current, now=now, stale_seconds=stale_seconds)
    if quality != DataQuality.GOOD:
        reasons.append(f"CURRENT_{quality.value}")
    history = venue.history
    required = {7, 14, filters.days}
    if history.ambiguous or any(
        history.window(days).quality != DataQuality.GOOD for days in required
    ):
        reasons.append("HISTORY_INCOMPLETE_OR_AMBIGUOUS")
    if not recent_history_complete(history, now=now):
        reasons.append("RECENT_HISTORY_PARTIAL")
    current = venue.current
    if current is not None and current.funding_interval_hours is not None:
        interval = current.funding_interval_hours
        if interval.is_finite() and interval > 0:
            if history.window(7).cadence_seconds != interval * 3600:
                reasons.append("INTERVAL_UNCERTAIN")
            if history.last_at is None or seconds(now - history.last_at) > interval * 3600 + 300:
                reasons.append("HISTORY_STALE")
    for days in (7, 14):
        mean = history.window(days).mean_daily
        if mean is None or mean <= 0:
            reasons.append(f"NON_POSITIVE_MEAN_{days}D")
    window = history.window(filters.days)
    if (
        window.mean_daily is None
        or window.mean_daily <= 0
        or window.mean_daily < filters.min_mean_daily
    ):
        reasons.append("MEAN_BELOW_THRESHOLD")
    if (
        window.median_daily is None
        or window.median_daily <= 0
        or window.median_daily < filters.min_median_daily
        or (history.window(14).median_daily or ZERO) <= 0
    ):
        reasons.append("MEDIAN_BELOW_THRESHOLD")
    if window.positive_day_ratio is None or window.positive_day_ratio < filters.min_positive_ratio:
        reasons.append("POSITIVE_DAYS_BELOW_THRESHOLD")
    if history.current_streak.duration_days < filters.min_streak_days:
        reasons.append("POSITIVE_STREAK_TOO_SHORT")
    rate = current.last_funding_rate if current else None
    if filters.positive_current and (rate is None or not rate.is_finite() or rate <= 0):
        reasons.append("CURRENT_NOT_POSITIVE")
    return tuple(reasons)


def venue_sort_key(
    venue: StableVenue,
) -> tuple[Decimal, Decimal, Decimal, Decimal, bool, Decimal, str, str, str, int]:
    window = venue.history.window(14)
    mean30 = venue.history.window(30).mean_daily
    return (
        -(window.mean_daily or ZERO),
        -(window.median_daily or ZERO),
        -(window.positive_day_ratio or ZERO),
        -venue.history.current_streak.duration_hours,
        mean30 is None,
        -(mean30 or ZERO),
        venue.base_asset,
        venue.exchange.value,
        venue.futures_symbol,
        venue.instrument_id,
    )


def select_stable_assets(
    venues: Sequence[StableVenue],
    filters: ScannerFilters,
    *,
    now: datetime,
    canonical_assets: Sequence[str] | None = None,
    stale_seconds: int = 180,
) -> ScannerResult:
    by_asset: dict[str, list[tuple[StableVenue, tuple[str, ...]]]] = {}
    for venue in venues:
        by_asset.setdefault(venue.base_asset, []).append(
            (
                venue,
                rejection_reasons(
                    venue,
                    filters,
                    now=now,
                    stale_seconds=stale_seconds,
                ),
            )
        )
    assets = set(canonical_assets) if canonical_assets is not None else set(by_asset)
    rejected: Counter[str] = Counter()
    passed: list[StableVenue] = []
    for asset in sorted(assets):
        evaluated = by_asset.get(asset, [])
        eligible = [venue for venue, reasons in evaluated if not reasons]
        if eligible:
            passed.append(min(eligible, key=venue_sort_key))
        elif not evaluated:
            rejected["NO_ACTIVE_FUTURES"] += 1
        else:
            for reason in {reason for _, reasons in evaluated for reason in reasons}:
                rejected[reason] += 1
    ordered = sorted(passed, key=venue_sort_key)
    return ScannerResult(
        tuple(ordered[: filters.limit]),
        tuple(venues),
        len(assets),
        len(ordered),
        dict(sorted(rejected.items())),
        now,
    )
