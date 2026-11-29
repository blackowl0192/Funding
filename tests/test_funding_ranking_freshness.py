from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_funding_candidate_service import NOW, _row, _stats

from funding_terminal.domain.enums import (
    CandidateRejectionReason,
    CandidateReliability,
    CandidateStatus,
)
from funding_terminal.domain.funding import (
    DataQuality,
    current_funding_quality,
    funding_inputs_quality,
    funding_statistics_quality,
)
from funding_terminal.services.funding_candidate_service import (
    evaluate_futures_venue,
    rejection_reason,
    reliability_for,
    score_components,
)
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS


@pytest.mark.parametrize(("hours", "rate"), [("1", "0.0000125"), ("4", "0.00005"), ("8", "0.0001")])
def test_equal_daily_funding_has_equal_strength(hours: str, rate: str) -> None:
    stats = replace(
        _stats(mean=Decimal(rate), median=Decimal(rate)),
        funding_interval_hours=Decimal(hours),
        estimated_events_per_day=Decimal("24") / Decimal(hours),
    )
    reference = score_components(_stats(mean=Decimal("0.0001"), median=Decimal("0.0001")))
    actual = score_components(stats)
    assert actual == reference
    assert actual["funding_strength"] == Decimal("33.33")


def test_higher_daily_income_wins_over_larger_per_event_rate() -> None:
    hourly = replace(
        _stats(mean=Decimal("0.00002"), median=Decimal("0.00002")),
        funding_interval_hours=Decimal("1"),
        estimated_events_per_day=Decimal("24"),
    )
    eight_hour = _stats(mean=Decimal("0.0001"), median=Decimal("0.0001"))
    assert hourly.mean_rate < eight_hour.mean_rate
    assert score_components(hourly)["total"] > score_components(eight_hour)["total"]


@pytest.mark.parametrize("rate", ["0", "-0.0001"])
def test_zero_and_negative_history_do_not_create_positive_strength(rate: str) -> None:
    stats = _stats(mean=Decimal(rate), median=Decimal(rate))
    assert score_components(stats)["funding_strength"] == 0


@pytest.mark.parametrize("frequency", ["0", "-1", "NaN", "Infinity"])
def test_unknown_frequency_cannot_produce_eligible_candidate(frequency: str) -> None:
    row = _row("BTC", futures_id=20)
    stats = replace(row.statistics_14d, estimated_events_per_day=Decimal(frequency))
    result = _evaluate(replace(row, statistics_14d=stats))
    assert result.status not in {
        CandidateStatus.FUNDING_ELIGIBLE,
        CandidateStatus.READY_FOR_ANALYSIS,
    }
    assert result.is_current is False


@pytest.mark.parametrize("quality", [DataQuality.STALE, DataQuality.INSUFFICIENT])
def test_relaxed_quality_setting_cannot_allow_critical_history(quality: DataQuality) -> None:
    settings = replace(DEFAULT_TRADING_SETTINGS, candidate_require_good_data_quality=False)
    stats = _stats(data_quality=quality)
    assert (
        rejection_reason(stats, Decimal("0.0001"), settings)
        == CandidateRejectionReason.POOR_DATA_QUALITY
    )
    assert reliability_for(stats, settings) == CandidateReliability.LOW


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"updated_at": NOW - timedelta(seconds=181)}, DataQuality.STALE),
        ({"updated_at": None}, DataQuality.INSUFFICIENT),
        ({"updated_at": NOW + timedelta(seconds=6)}, DataQuality.INSUFFICIENT),
        ({"next_funding_time": NOW - timedelta(seconds=6)}, DataQuality.STALE),
        ({"next_funding_time": None}, DataQuality.INSUFFICIENT),
        ({"next_funding_time": NOW + timedelta(days=2)}, DataQuality.INSUFFICIENT),
        ({"funding_interval_hours": None}, DataQuality.INSUFFICIENT),
        ({"funding_interval_hours": Decimal("0")}, DataQuality.INSUFFICIENT),
        ({"last_funding_rate": Decimal("NaN")}, DataQuality.INSUFFICIENT),
    ],
)
def test_current_snapshot_failures_are_blocked(changes: dict, expected: DataQuality) -> None:
    row = _row("BTC", futures_id=20)
    current = replace(row.current, **changes)
    assert current_funding_quality(current, now=NOW) == expected
    result = _evaluate(replace(row, current=current))
    assert not result.is_current
    assert result.status != CandidateStatus.FUNDING_ELIGIBLE
    assert result.reliability == CandidateReliability.LOW


def test_new_current_interval_requires_recalculated_history() -> None:
    row = _row("BTC", futures_id=20)
    current = replace(row.current, funding_interval_hours=Decimal("1"))
    assert funding_inputs_quality(row.statistics_14d, current, now=NOW) == DataQuality.INSUFFICIENT
    assert not _evaluate(replace(row, current=current)).is_current


def test_future_statistics_calculation_time_is_invalid() -> None:
    stats = replace(_stats(), calculated_at=NOW + timedelta(seconds=6))
    assert funding_statistics_quality(stats, now=NOW) == DataQuality.INSUFFICIENT


def test_current_zero_rate_is_valid_and_does_not_change_history_score() -> None:
    row = _row("BTC", futures_id=20, current=Decimal("0"))
    result = _evaluate(row)
    assert result.status == CandidateStatus.FUNDING_ELIGIBLE
    assert result.funding_score == score_components(row.statistics_14d)["total"]


def _evaluate(row):
    return evaluate_futures_venue(
        symbol_id=row.symbol_id,
        base_asset=row.base_asset,
        futures_instrument_id=row.futures_instrument_id,
        futures_symbol=row.futures_symbol,
        futures_exchange=row.exchange,
        row=row,
        settings=DEFAULT_TRADING_SETTINGS,
        evaluated_at=NOW,
    )


async def test_saved_reevaluation_does_not_call_discovery_or_external_apis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from test_funding_candidate_service import (
        FakeCapitalAllocations,
        FakeFeeSchedules,
        FakeFundingReport,
        FakeRouteMarkets,
        FakeSettingsRepository,
        _route,
    )

    from funding_terminal.config import Settings
    from funding_terminal.services import funding_candidate_service as module

    now = datetime.now(UTC)
    row = _row("BTC", futures_id=20)
    row = replace(
        row,
        current=replace(row.current, updated_at=now, next_funding_time=now + timedelta(hours=8)),
        statistics_14d=replace(row.statistics_14d, calculated_at=now, last_event_at=now),
    )
    monkeypatch.setattr(module, "FundingReportService", lambda *args: FakeFundingReport((row,)))

    class Symbols:
        async def list_canonical_assets(self, assets=None):
            return ((1, "BTC"),)

    class Routes:
        async def list_routes(self, **kwargs):
            return (_route("BTC", futures_id=20),)

    class Candidates:
        def __init__(self):
            self.candidates, self.venues = (), ()

        async def upsert_candidates(self, values):
            self.candidates = values

        async def upsert_venue_evaluations(self, values):
            self.venues = values

    candidates = Candidates()
    service = module.FundingCandidateDiscoveryService(
        settings=Settings(database_url=""),
        registry=object(),
        symbols=Symbols(),
        instruments=object(),
        routes=Routes(),
        settings_repo=FakeSettingsRepository(),
        candidates=candidates,
        funding_sync=object(),
        funding_statistics=object(),
        funding_sync_repo=object(),
        fee_schedules=FakeFeeSchedules(),
        capital_allocations=FakeCapitalAllocations(),
        route_markets=FakeRouteMarkets(),
    )
    result, venues = await service.refresh_saved()
    assert len(result) == len(venues) == 1
    assert candidates.candidates == result and candidates.venues == venues
    assert result[0].score_version == 2
