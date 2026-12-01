from __future__ import annotations

import json

from test_postgres_integration import TransactionDb
from test_postgres_integration import postgres_db as postgres_db

from funding_terminal.repositories.stable_funding_repository import StableFundingRepository


async def test_scanner_universe_and_history_queries_match_current_schema(
    postgres_db: TransactionDb,
):
    repo = StableFundingRepository(postgres_db)
    universe = await repo.universe()
    assert len(universe.assets) == len(set(universe.assets))
    ids = tuple(item.futures_instrument_id for item in universe.symbols)
    assert all(isinstance(value, int) and value > 0 for value in ids)
    assert len(ids) == len(set(ids))
    versions = await repo.event_versions(ids)
    subset = tuple(sorted(versions)[:2])
    watermark = max((value[0] for value in versions.values()), default=0)
    histories = await repo.histories(subset, watermark)
    assert all(key in subset for key in histories)
    for key in histories:
        assert len(histories[key]) == versions[key][1]
    assert set(await repo.due_history_ids(ids)) <= set(ids)


async def test_refresh_request_is_atomic_and_cannot_reset_running_checkpoint(
    postgres_db: TransactionDb,
):
    repo = StableFundingRepository(postgres_db)
    first = await repo.request_refresh()
    started = first["started_at"]
    await repo.save_refresh({"phase": "history", "cursor": 5, "history_ids": [11, 21]})
    second = await repo.request_refresh()
    assert second["status"] == "RUNNING"
    assert second["started_at"] == started
    assert second["checkpoint"]["cursor"] == 5
    await repo.save_refresh({"phase": "done", "errors": ["BYBIT: temporary"]}, status="PARTIAL")
    third = await repo.request_refresh()
    assert third["status"] == "PENDING"
    assert third["error"] is None
    assert third["checkpoint"]["phase"] == "current"


async def test_scanner_does_not_use_legacy_candidate_eligibility(postgres_db: TransactionDb):
    repo = StableFundingRepository(postgres_db)
    before = await repo.universe()
    assert before.assets
    await postgres_db.execute("UPDATE symbols SET strategy_eligible=FALSE")
    after = await repo.universe()
    assert before == after


async def test_provider_failure_checkpoint_survives_new_request(postgres_db: TransactionDb):
    repo = StableFundingRepository(postgres_db)
    await repo.request_refresh()
    failure = {"BYBIT": "2026-11-30T00:00:00+00:00"}
    await repo.save_refresh({"phase": "done", "provider_failures": failure}, status="PARTIAL")
    state = await repo.request_refresh()
    assert state["checkpoint"]["provider_failures"] == failure
    row = await postgres_db.fetchrow(
        "SELECT checkpoint FROM collector_jobs WHERE name='stable-funding-refresh'"
    )
    assert json.loads(row["checkpoint"])["phase"] == "current"
