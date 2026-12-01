from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import DataQuality, FundingCurrent
from funding_terminal.domain.stable_funding import (
    RealizedPayment,
    ScannerFilters,
    StableVenue,
    calculate_stable_history,
    rejection_reasons,
    rolling_funding,
    select_stable_assets,
    today_funding,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
MIDNIGHT = NOW.replace(hour=0)


def payments(interval=8, rate="0.0003", days=31):
    at = MIDNIGHT - timedelta(days=days)
    result = []
    while at <= NOW:
        result.append(RealizedPayment(at, Decimal(rate)))
        at += timedelta(hours=interval)
    return result


def venue(
    asset="BTC",
    *,
    exchange=Exchange.BINANCE,
    interval=8,
    rate="0.0003",
    events=None,
    instrument_id=1,
):
    current = FundingCurrent(
        1,
        f"{asset}USDT",
        None,
        None,
        Decimal(rate),
        NOW + timedelta(hours=1),
        None,
        Decimal(interval),
        NOW,
        exchange,
        futures_instrument_id=instrument_id,
    )
    return StableVenue(
        asset,
        instrument_id,
        exchange,
        f"{asset}USDT",
        (Exchange.BINANCE,),
        calculate_stable_history(
            events if events is not None else payments(interval, rate), now=NOW
        ),
        current,
    )


def test_actual_daily_rates_compare_hourly_and_eight_hour_payments():
    eight = venue("A")
    hourly = venue("B", interval=1, rate="0.0001", instrument_id=2)
    assert eight.history.window(14).mean_daily == Decimal("0.0009")
    assert hourly.history.window(14).mean_daily == Decimal("0.0024")
    result = select_stable_assets((eight, hourly), ScannerFilters(), now=NOW)
    assert [item.base_asset for item in result.rows] == ["B", "A"]


def test_forecast_spike_does_not_rescue_negative_history():
    stable = venue("A")
    spike = venue("B", events=payments(rate="-0.0001"), rate="0.01", instrument_id=2)
    result = select_stable_assets((stable, spike), ScannerFilters(), now=NOW)
    assert [item.base_asset for item in result.rows] == ["A"]


def test_changed_interval_keeps_exact_sum_but_excludes_ambiguous_window():
    events = payments(interval=8)
    change = MIDNIGHT - timedelta(days=5)
    events = [item for item in events if item.at < change]
    at = change
    while at <= NOW:
        events.append(RealizedPayment(at, Decimal("0.0002")))
        at += timedelta(hours=4)
    item = venue(interval=4, events=events)
    window = item.history.window(14)
    expected = sum(
        (event.rate for event in events if MIDNIGHT - timedelta(days=14) <= event.at < MIDNIGHT),
        Decimal(0),
    )
    assert window.cumulative == expected == Decimal("0.0141")
    assert window.quality == DataQuality.PARTIAL
    assert window.mean_daily is None
    assert not select_stable_assets((item,), ScannerFilters(), now=NOW).rows


def test_day_sign_is_sum_of_all_realized_payments_not_payment_ratio():
    events = payments()
    day = MIDNIGHT - timedelta(days=1)
    rates = {
        day: "0.0003",
        day + timedelta(hours=8): "0.0002",
        day + timedelta(hours=16): "-0.0001",
    }
    events = [
        RealizedPayment(item.at, Decimal(rates.get(item.at, str(item.rate)))) for item in events
    ]
    window = calculate_stable_history(events, now=NOW).window(14)
    assert window.daily[-1].observed_sum == Decimal("0.0004")
    assert window.positive_days == 14
    assert window.positive_day_ratio == 1
    assert window.positive_payments == 41
    assert window.positive_payment_ratio == Decimal(41) / 42


@pytest.mark.parametrize("breaker", ["-0.0001", "0"])
def test_only_last_two_actual_positive_payments_are_in_current_streak(breaker):
    values = ("0.0001", "0.0002", breaker, "0.0003", "0.0004")
    events = [
        RealizedPayment(NOW - timedelta(hours=(4 - i) * 8), Decimal(value))
        for i, value in enumerate(values)
    ]
    history = calculate_stable_history(events, now=NOW)
    assert history.current_streak.count == 2
    assert history.current_streak.duration_hours == 8
    assert history.current_streak.first_at == NOW - timedelta(hours=8)


def test_same_canonical_asset_chooses_only_best_qualifying_futures_venue():
    binance = venue("SOL", rate="0.0001")
    bybit = venue("SOL", exchange=Exchange.BYBIT, rate="0.0002", instrument_id=2)
    result = select_stable_assets((binance, bybit), ScannerFilters(), now=NOW)
    assert len(result.rows) == result.passed == result.checked == 1
    assert result.rows[0].exchange == Exchange.BYBIT


def test_missing_payment_is_not_neutral_and_breaks_streak():
    events = payments()
    missing = MIDNIGHT - timedelta(hours=16)
    events = [item for item in events if item.at != missing]
    history = calculate_stable_history(events, now=NOW)
    assert history.window(14).quality == DataQuality.PARTIAL
    assert history.window(14).neutral_days == 0
    assert history.window(14).positive_day_ratio is None
    assert history.current_streak.first_at == MIDNIGHT - timedelta(hours=8)
    assert history.current_streak.duration_hours == 16


def test_today_is_separate_and_cannot_change_completed_day_statistics():
    events = payments()
    events = [
        RealizedPayment(item.at, Decimal("-0.5") if item.at >= MIDNIGHT else item.rate)
        for item in events
    ]
    history = calculate_stable_history(events, now=NOW)
    assert history.window(14).positive_days == 14
    assert history.window(14).mean_daily == Decimal("0.0009")
    assert today_funding(history, now=NOW) == Decimal("-1.0")
    assert rolling_funding(history, now=NOW) == Decimal("-0.9997")


def test_twelve_candidates_are_not_padded_to_thirty():
    venues = [venue(f"COIN{i:02}", instrument_id=i + 1) for i in range(12)]
    result = select_stable_assets(venues, ScannerFilters(), now=NOW)
    assert len(result.rows) == result.passed == 12


def test_old_faster_cadence_does_not_reset_a_proven_current_fourteen_day_series():
    events = payments(interval=1, days=31)
    switch = MIDNIGHT - timedelta(days=16)
    events = [item for item in events if item.at < switch]
    events += payments(interval=8, days=16)
    item = venue(events=events)
    assert item.history.window(14).quality == DataQuality.GOOD
    assert item.history.current_streak.duration_hours > 14 * 24
    assert select_stable_assets((item,), ScannerFilters(), now=NOW).passed == 1


def test_missing_today_payment_is_not_hidden_by_complete_calendar_windows():
    events = [item for item in payments(interval=4) if item.at != MIDNIGHT + timedelta(hours=4)]
    item = venue(interval=4, events=events)
    assert item.history.window(14).quality == DataQuality.GOOD
    assert "RECENT_HISTORY_PARTIAL" in rejection_reasons(item, ScannerFilters(), now=NOW)


def test_two_events_in_same_settlement_slot_are_partial_not_double_counted_as_good():
    events = payments()
    events.append(RealizedPayment(events[-4].at + timedelta(milliseconds=2), Decimal("0.0003")))
    history = calculate_stable_history(events, now=NOW)
    assert history.window(14).quality == DataQuality.PARTIAL


def test_positive_day_and_payment_ratios_are_distinct_for_zero_and_negative_days():
    events = payments()
    zero_day, negative_day = MIDNIGHT - timedelta(days=1), MIDNIGHT - timedelta(days=2)
    adjusted = []
    for item in events:
        day = item.at.replace(hour=0)
        rate = (
            Decimal(0)
            if day == zero_day
            else (Decimal("-0.0001") if day == negative_day else item.rate)
        )
        adjusted.append(RealizedPayment(item.at, rate))
    window = calculate_stable_history(adjusted, now=NOW).window(14)
    assert window.positive_days == 12 and window.negative_days == window.neutral_days == 1
    assert window.positive_day_ratio == Decimal(12) / 14


def test_stale_forecast_excluded_even_when_realized_history_is_good():
    item = venue()
    item = replace(item, current=replace(item.current, updated_at=NOW - timedelta(minutes=10)))
    assert "CURRENT_STALE" in rejection_reasons(item, ScannerFilters(), now=NOW)
    assert not select_stable_assets((item,), ScannerFilters(), now=NOW).rows


@pytest.mark.parametrize(
    "changes",
    [
        {"last_funding_rate": Decimal("NaN")},
        {"funding_interval_hours": Decimal("NaN")},
        {"funding_interval_hours": Decimal("Infinity")},
    ],
)
def test_nonfinite_native_forecast_cannot_become_a_daily_estimate(changes):
    item = venue()
    item = replace(item, current=replace(item.current, **changes))
    assert item.forecast_daily is None
    assert not select_stable_assets((item,), ScannerFilters(), now=NOW).rows


def test_missing_history_and_missing_spot_have_explicit_reasons():
    item = replace(venue(events=[]), spot_exchanges=())
    reasons = rejection_reasons(item, ScannerFilters(), now=NOW)
    assert "NO_SPOT" in reasons and "HISTORY_INCOMPLETE_OR_AMBIGUOUS" in reasons
    assert item.history.window(14).cumulative is None
    assert item.history.window(14).neutral_days == 0


def test_duplicate_timestamp_and_conflicting_rates_are_not_silently_counted_twice():
    events = payments()
    same = calculate_stable_history([*events, events[-1]], now=NOW)
    assert same.window(14).cumulative == Decimal("0.0126")
    conflict = calculate_stable_history(
        [*events, RealizedPayment(events[-1].at, Decimal("9"))],
        now=NOW,
    )
    assert conflict.ambiguous


def test_default_sort_ties_are_deterministic_and_missing_30d_does_not_become_zero():
    a = venue("A", events=payments(days=15), instrument_id=1)
    b = venue("B", instrument_id=2)
    result = select_stable_assets((a, b), ScannerFilters(), now=NOW)
    assert [item.base_asset for item in result.rows] == ["B", "A"]
    assert a.history.window(30).mean_daily is None


@pytest.mark.parametrize(
    "changes",
    [
        {"days": 0},
        {"limit": 31},
        {"min_positive_ratio": Decimal("1.1")},
        {"min_mean_daily": Decimal("NaN")},
        {"min_streak_days": Decimal("Infinity")},
        {"min_median_daily": Decimal("-0.1")},
    ],
)
def test_filters_reject_nonfinite_and_out_of_range_values(changes):
    with pytest.raises(ValueError):
        ScannerFilters(**changes)
