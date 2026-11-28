from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.domain.funding import (
    DataQuality,
    FundingEvent,
    calculate_funding_statistics,
    funding_statistics_quality,
)

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)


@pytest.mark.parametrize("hours", [1, 4, 8])
def test_stored_good_statistics_expire_at_the_instrument_interval(hours: int) -> None:
    events = [
        FundingEvent(1, "BTCUSDT", NOW - timedelta(hours=hours * i), Decimal("0.0001"))
        for i in range(42)
    ]
    statistics = calculate_funding_statistics(
        events,
        symbol_id=1,
        window_days=14,
        now=NOW,
        current_interval_hours=Decimal(hours),
    )
    statistics = replace(statistics, data_quality=DataQuality.GOOD)
    assert funding_statistics_quality(statistics, now=NOW) == DataQuality.GOOD
    assert (
        funding_statistics_quality(statistics, now=NOW + timedelta(hours=hours, seconds=301))
        == DataQuality.STALE
    )


def test_unknown_event_timestamp_is_not_good_data() -> None:
    statistics = calculate_funding_statistics([], symbol_id=1, window_days=14, now=NOW)
    statistics = replace(statistics, data_quality=DataQuality.GOOD, event_count=42)
    assert funding_statistics_quality(statistics, now=NOW) == DataQuality.INSUFFICIENT
