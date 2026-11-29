from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_funding_candidate_service import _stats
from test_postgres_integration import TransactionDb
from test_web_routes import _opportunity_row

from funding_terminal.domain.enums import CandidateRejectionReason, CandidateStatus, Exchange
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    FundingTableRow,
    funding_inputs_quality,
)
from funding_terminal.repositories.candidate_repository import FundingCandidateRepository
from funding_terminal.repositories.funding_freshness import funding_inputs_current_sql
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingStatisticsRepository,
)
from funding_terminal.repositories.opportunity_repository import (
    OpportunityRepository,
    _result_from_row,
)
from funding_terminal.services.funding_candidate_service import (
    _candidate_from_best,
    evaluate_futures_venue,
)
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS

pytest_plugins = ("test_postgres_integration",)


@pytest.fixture
async def fresh_candidates(postgres_db: TransactionDb):
    rows = await postgres_db.fetch(
        """
        SELECT DISTINCT ON (sr.symbol_id) sr.id AS route_id, sr.symbol_id, s.base_asset,
               fi.id AS instrument_id, fi.exchange_symbol, fi.exchange_id, e.code AS exchange,
               se.code AS spot_exchange
        FROM strategy_routes sr
        JOIN symbols s ON s.id=sr.symbol_id
        JOIN exchange_instruments fi ON fi.id=sr.futures_instrument_id
        JOIN exchange_instruments si ON si.id=sr.spot_instrument_id
        JOIN exchanges e ON e.id=fi.exchange_id
        JOIN exchanges se ON se.id=si.exchange_id
        WHERE sr.route_status='ACTIVE' AND sr.route_eligible AND s.enabled AND s.strategy_eligible
            AND fi.status='TRADING' AND fi.trading_allowed
            AND si.status='TRADING' AND si.trading_allowed
        ORDER BY sr.symbol_id, sr.id LIMIT 2
        """
    )
    assert len(rows) == 2
    now = await postgres_db.fetchval("SELECT NOW()")
    repo = FundingCandidateRepository(postgres_db)  # type: ignore[arg-type]
    for index, row in enumerate(rows):
        exchange = Exchange(row["exchange"])
        stats = replace(
            _stats(symbol_id=row["symbol_id"], futures_id=row["instrument_id"], exchange=exchange),
            calculated_at=now,
            last_event_at=now,
            first_event_at=now - timedelta(days=14) + timedelta(hours=8),
            exchange_id=row["exchange_id"],
        )
        current = FundingCurrent(
            symbol_id=row["symbol_id"],
            futures_symbol=row["exchange_symbol"],
            mark_price=Decimal("100"),
            index_price=Decimal("100"),
            last_funding_rate=Decimal("0.0001"),
            next_funding_time=now + timedelta(hours=8),
            interest_rate=None,
            funding_interval_hours=Decimal("8"),
            updated_at=now,
            exchange=exchange,
            exchange_id=row["exchange_id"],
            futures_instrument_id=row["instrument_id"],
        )
        await FundingStatisticsRepository(postgres_db).upsert_many((stats,))  # type: ignore[arg-type]
        await FundingCurrentRepository(postgres_db).upsert_many((current,))  # type: ignore[arg-type]
        funding = FundingTableRow(
            symbol_id=row["symbol_id"],
            base_asset=row["base_asset"],
            futures_symbol=row["exchange_symbol"],
            current=current,
            primary_statistics=stats,
            statistics_7d=None,
            statistics_14d=stats,
            statistics_30d=None,
            sync_state=None,
            gross_funding_estimate_30d=Decimal("0"),
            exchange=exchange,
            futures_instrument_id=row["instrument_id"],
        )
        venue = evaluate_futures_venue(
            symbol_id=row["symbol_id"],
            base_asset=row["base_asset"],
            futures_instrument_id=row["instrument_id"],
            futures_symbol=row["exchange_symbol"],
            futures_exchange=exchange,
            row=funding,
            settings=DEFAULT_TRADING_SETTINGS,
            evaluated_at=now,
        )
        venue = replace(venue, funding_score=Decimal("99") if index == 0 else Decimal("70"))
        assert venue.status == CandidateStatus.FUNDING_ELIGIBLE
        candidate = _candidate_from_best(
            venue,
            status=CandidateStatus.FUNDING_ELIGIBLE,
            available_routes_count=1,
            analysis_ready_routes_count=0,
        )
        await repo.upsert_venue_evaluations((venue,))
        await repo.upsert_candidates((candidate,))
    return rows, repo, now


async def test_expired_high_score_is_filtered_before_limit(
    postgres_db: TransactionDb, fresh_candidates
) -> None:
    rows, repo, now = fresh_candidates
    count_before = await postgres_db.fetchval("SELECT COUNT(*) FROM funding_candidates")
    await postgres_db.execute(
        "UPDATE funding_current SET updated_at=$2 WHERE futures_instrument_id=$1",
        rows[0]["instrument_id"],
        now - timedelta(seconds=181),
    )
    found = await repo.list_candidates(limit=1)
    assert [item.symbol_id for item in found] == [rows[1]["symbol_id"]]
    assert await repo.count_candidates() == 1
    assert (await repo.status_summary()).funding_eligible == 1
    venues = await repo.list_eligible_venue_evaluations(tuple(row["symbol_id"] for row in rows))
    assert [item.futures_instrument_id for item in venues] == [rows[1]["instrument_id"]]
    old = (await repo.list_by_base_assets((rows[0]["base_asset"],)))[0]
    assert old.status == CandidateStatus.REJECTED
    assert old.rejection_reason == CandidateRejectionReason.DATA_UNAVAILABLE
    assert old.funding_score == 99 and not old.is_current
    assert await postgres_db.fetchval("SELECT COUNT(*) FROM funding_candidates") == count_before


@pytest.mark.parametrize("table", ["funding_candidates", "funding_candidate_venue_evaluations"])
async def test_legacy_scoring_version_is_not_selected(
    postgres_db: TransactionDb, fresh_candidates, table: str
) -> None:
    rows, repo, _now = fresh_candidates
    await postgres_db.execute(
        f"UPDATE {table} SET score_version=1 WHERE symbol_id=$1", rows[0]["symbol_id"]
    )
    found = await repo.list_candidates(limit=1)
    assert [item.symbol_id for item in found] == [rows[1]["symbol_id"]]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE funding_current SET updated_at=NOW()-interval '181 seconds'",
        "UPDATE funding_current SET updated_at=NOW()+interval '6 seconds'",
        "UPDATE funding_current SET next_funding_time=NOW()-interval '6 seconds'",
        "UPDATE funding_current SET next_funding_time=NOW()+interval '2 days'",
        "UPDATE funding_current SET funding_interval_hours=NULL",
        "UPDATE funding_current SET funding_interval_hours=1",
        "UPDATE funding_current SET last_funding_rate='NaN'::numeric",
    ],
)
async def test_sql_and_python_reject_same_bad_current_inputs(
    postgres_db: TransactionDb, fresh_candidates, change: str
) -> None:
    rows, _repo, now = fresh_candidates
    instrument_id = rows[0]["instrument_id"]
    await postgres_db.execute(change + " WHERE futures_instrument_id=$1", instrument_id)
    current = await FundingCurrentRepository(postgres_db).get(
        rows[0]["symbol_id"], futures_instrument_id=instrument_id
    )  # type: ignore[arg-type]
    statistics = await FundingStatisticsRepository(postgres_db).list_by_symbol(
        rows[0]["symbol_id"], futures_instrument_id=instrument_id
    )  # type: ignore[arg-type]
    stats = next(item for item in statistics if item.window_days == 14)
    assert funding_inputs_quality(stats, current, now=now) != DataQuality.GOOD
    predicate = funding_inputs_current_sql(str(instrument_id))
    assert await postgres_db.fetchval("SELECT (" + predicate + ")") is False


async def test_changed_current_rate_invalidates_cached_eligibility(
    postgres_db: TransactionDb, fresh_candidates
) -> None:
    rows, repo, _now = fresh_candidates
    await postgres_db.execute(
        "UPDATE funding_current SET last_funding_rate=-0.0002 WHERE futures_instrument_id=$1",
        rows[0]["instrument_id"],
    )
    found = await repo.list_candidates(limit=1)
    assert [item.symbol_id for item in found] == [rows[1]["symbol_id"]]


async def test_configured_current_ttl_is_used_by_sql_and_python(
    postgres_db: TransactionDb,
    fresh_candidates,
) -> None:
    rows, _repo, now = fresh_candidates
    instrument_id = rows[0]["instrument_id"]
    await postgres_db.execute(
        "UPDATE funding_current SET updated_at=NOW()-interval '240 seconds' "
        ", next_funding_time=NOW()+interval '7 hours' "
        "WHERE futures_instrument_id=$1",
        instrument_id,
    )
    current = await FundingCurrentRepository(postgres_db).get(  # type: ignore[arg-type]
        rows[0]["symbol_id"],
        futures_instrument_id=instrument_id,
    )
    statistics = await FundingStatisticsRepository(postgres_db).list_by_symbol(  # type: ignore[arg-type]
        rows[0]["symbol_id"],
        futures_instrument_id=instrument_id,
    )
    stats = next(item for item in statistics if item.window_days == 14)
    assert (
        funding_inputs_quality(stats, current, now=now, current_stale_seconds=300)
        == DataQuality.GOOD
    )
    predicate = funding_inputs_current_sql(str(instrument_id), current_stale_seconds=300)
    assert await postgres_db.fetchval("SELECT (" + predicate + ")") is True
    repo = FundingCandidateRepository(postgres_db, current_stale_seconds=300)  # type: ignore[arg-type]
    assert (await repo.list_candidates(limit=1))[0].symbol_id == rows[0]["symbol_id"]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE funding_statistics SET last_event_at=NOW()-interval '9 hours'",
        "UPDATE funding_statistics SET calculated_at=NOW()+interval '6 seconds'",
        "UPDATE funding_statistics SET estimated_events_per_day=0",
        "UPDATE funding_statistics SET mean_rate='NaN'::numeric",
    ],
)
async def test_bad_history_is_excluded_before_limit(
    postgres_db: TransactionDb,
    fresh_candidates,
    change: str,
) -> None:
    rows, repo, _now = fresh_candidates
    await postgres_db.execute(
        change + " WHERE futures_instrument_id=$1 AND window_days=14",
        rows[0]["instrument_id"],
    )
    assert (await repo.list_candidates(limit=1))[0].symbol_id == rows[1]["symbol_id"]


async def test_funding_expiry_removes_current_cache_without_erasing_result(
    postgres_db: TransactionDb, fresh_candidates
) -> None:
    rows, _repo, now = fresh_candidates
    route = rows[0]
    repo = OpportunityRepository(postgres_db)  # type: ignore[arg-type]
    raw = _opportunity_row()
    raw.update(
        route_id=route["route_id"],
        asset=route["base_asset"],
        evaluated_at=now,
        futures_exchange=route["exchange"],
        spot_exchange=route["spot_exchange"],
        configuration_revision=await repo.configuration_revision(),
    )
    result = _result_from_row(raw)
    await repo.upsert_results((result,))
    assert (await repo.get_by_route_id(route["route_id"])).is_current
    await postgres_db.execute(
        "UPDATE funding_current SET updated_at=NOW()-interval '181 seconds' "
        "WHERE futures_instrument_id=$1",
        route["instrument_id"],
    )
    expired = await repo.get_by_route_id(route["route_id"])
    assert not expired.is_current
    assert expired.expected_net_result == result.expected_net_result
    assert await repo.top_current(limit=10, stale_seconds=300) == ()
