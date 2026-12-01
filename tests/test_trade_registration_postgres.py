from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from uuid import uuid4

import asyncpg
import pytest
from test_postgres_integration import TransactionDb
from test_postgres_integration import postgres_db as postgres_db
from test_trade_economics import economics, opening
from test_trade_registration import actual_facts, analyse

from funding_terminal.db.database import Database
from funding_terminal.domain.trade_registration import ForecastSnapshot, snapshot_json
from funding_terminal.repositories.exchange_repository import (
    ExchangeInstrumentRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.trade_repository import TradeConflict, TradeRepository


async def real_snapshot(db, *, with_calculation=False):
    result, _, _ = await opening()
    routes = await StrategyRouteRepository(db).list_routes(base_asset="ADA", eligible_only=True)
    route = next(
        r for r in routes if r.spot_exchange.value == r.futures_exchange.value == "BINANCE"
    )
    instruments = {
        i.id: i
        for i in await ExchangeInstrumentRepository(db).get_by_ids(
            (route.spot_instrument_id, route.futures_instrument_id)
        )
    }
    venue = replace(
        result.funding,
        instrument_id=route.futures_instrument_id,
        current=replace(
            result.funding.current,
            symbol_id=route.symbol_id,
            futures_instrument_id=route.futures_instrument_id,
        ),
    )
    result = replace(
        result,
        route=route,
        spot_instrument=instruments[route.spot_instrument_id],
        futures_instrument=instruments[route.futures_instrument_id],
        funding=venue,
    )
    full = economics(result)
    snapshot = ForecastSnapshot.from_calculation(full)
    return (snapshot, venue, full) if with_calculation else (snapshot, venue)


async def test_register_all_fields_and_restore_from_new_repository(postgres_db: TransactionDb):
    snapshot, venue = await real_snapshot(postgres_db)
    repo = TradeRepository(postgres_db)
    await repo.save_forecast(snapshot)
    facts = actual_facts()
    record = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    restored = await TradeRepository(postgres_db).get_unfinished()
    assert restored == record
    assert restored.facts == facts and restored.forecast == snapshot
    legs = await postgres_db.fetch(
        "SELECT * FROM trade_legs WHERE trade_id=$1 ORDER BY market_type", record.id
    )
    assert len(legs) == 2
    assert {leg["instrument_id"] for leg in legs} == {
        snapshot.spot_instrument_id,
        snapshot.futures_instrument_id,
    }
    assert all(leg["fee_usdt"] == leg["fee_amount"] for leg in legs)
    assert restored.registered_at != restored.opened_at
    assert len(await repo.events(record.id)) == 1


async def test_double_submission_idempotent_and_second_trade_rejected(postgres_db: TransactionDb):
    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts, key = TradeRepository(postgres_db), actual_facts(), uuid4()
    await repo.save_forecast(snapshot)
    first = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=key)
    second = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=key)
    assert second.id == first.id
    assert await postgres_db.fetchval("SELECT COUNT(*) FROM trades WHERE status <> 'CLOSED'") == 1
    assert len(await repo.events(first.id)) == 1
    other = snapshot.model_copy(update={"id": uuid4()})
    await repo.save_forecast(other)
    with pytest.raises(TradeConflict, match="незавершённая"):
        await repo.save(other, facts, analyse(other, facts, venue), request_id=uuid4())
    with pytest.raises(TradeConflict, match="других данных"):
        await repo.save(
            snapshot,
            facts.model_copy(update={"comment": "different"}),
            analyse(snapshot, facts, venue),
            request_id=key,
        )


async def test_partial_completion_and_corrections_do_not_change_forecast(
    postgres_db: TransactionDb,
):
    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts = TradeRepository(postgres_db), actual_facts(futures=None)
    await repo.save_forecast(snapshot)
    before = snapshot_json(await repo.get_forecast(snapshot.id))
    record = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    assert record.status == "INCOMPLETE"
    actual = actual_facts().model_copy(update={"spot": facts.spot})
    key = uuid4()
    corrected = await repo.save(
        snapshot,
        actual,
        analyse(snapshot, actual, venue),
        request_id=key,
        trade_id=record.id,
        expected_revision=1,
        correction_reason="Заполнил вторую ногу",
        change_kind="COMPLETE_INITIAL_EXECUTION",
    )
    assert corrected.status == "ACTIVE" and corrected.revision == 2
    assert snapshot_json(await repo.get_forecast(snapshot.id)) == before
    assert (
        await postgres_db.fetchval("SELECT COUNT(*) FROM trade_legs WHERE trade_id=$1", record.id)
        == 2
    )
    events = await repo.events(record.id)
    assert events[1]["previous_values"]["facts"]["futures"] is None
    assert events[1]["new_values"]["change_kind"] == "COMPLETE_INITIAL_EXECUTION"
    assert events[1]["new_values"]["facts"]["futures"]["quantity"] == "10"
    replay = await repo.save(
        snapshot,
        actual,
        analyse(snapshot, actual, venue),
        request_id=key,
        trade_id=record.id,
        expected_revision=1,
        correction_reason="Заполнил вторую ногу",
        change_kind="COMPLETE_INITIAL_EXECUTION",
    )
    assert replay.revision == 2 and len(await repo.events(record.id)) == 2
    with pytest.raises(TradeConflict, match="изменилась"):
        await repo.save(
            snapshot,
            actual,
            analyse(snapshot, actual, venue),
            request_id=uuid4(),
            trade_id=record.id,
            expected_revision=1,
            correction_reason="stale edit",
        )


async def test_transaction_failure_leaves_no_partial_trade_legs_events(
    postgres_db: TransactionDb, monkeypatch
):
    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts = TradeRepository(postgres_db), actual_facts()
    await repo.save_forecast(snapshot)
    counts_before = {
        table: await postgres_db.fetchval(f"SELECT COUNT(*) FROM {table}")
        for table in ("trades", "trade_legs", "trade_events")
    }
    original = repo._save_legs

    async def fail(c, trade_id, snapshot, facts):
        await original(c, trade_id, snapshot, facts)
        await c.execute(
            "UPDATE trade_legs SET quantity=-1 WHERE trade_id=$1 AND market_type='PERPETUAL'",
            trade_id,
        )

    monkeypatch.setattr(repo, "_save_legs", fail)
    with pytest.raises(asyncpg.CheckViolationError):
        await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    for table in ("trades", "trade_legs", "trade_events"):
        assert await postgres_db.fetchval(f"SELECT COUNT(*) FROM {table}") == counts_before[table]
    assert await repo.get_forecast(snapshot.id) == snapshot


async def test_db_immutability_restrict_fks_and_instrument_deactivation(postgres_db: TransactionDb):
    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts = TradeRepository(postgres_db), actual_facts()
    await repo.save_forecast(snapshot)
    record = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    await postgres_db.execute(
        "UPDATE exchange_instruments SET trading_allowed=FALSE,status='DELISTED' WHERE id=$1",
        snapshot.futures_instrument_id,
    )
    assert await repo.get_unfinished() == record
    for query, arg in (
        ("UPDATE trade_forecasts SET asset='OTHER' WHERE id=$1", snapshot.id),
        ("UPDATE trade_events SET comment='changed' WHERE trade_id=$1", record.id),
        ("UPDATE trades SET base_asset='OTHER' WHERE id=$1", record.id),
    ):
        async with postgres_db.transaction():
            with pytest.raises(asyncpg.CheckViolationError):
                async with postgres_db.transaction():
                    await postgres_db.execute(query, arg)
    fks = await postgres_db.fetch(
        "SELECT confdeltype FROM pg_constraint WHERE contype='f' AND conrelid IN "
        "('trades'::regclass,'trade_legs'::regclass,'trade_events'::regclass,'trade_forecasts'::regclass)"
    )
    assert fks and all(r["confdeltype"] == b"r" or r["confdeltype"] == "r" for r in fks)


async def test_unknown_fee_preserved_in_numeric_columns(postgres_db: TransactionDb):
    from funding_terminal.domain.trade_registration import ActualFee

    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts = TradeRepository(postgres_db), actual_facts()
    facts = facts.model_copy(
        update={
            "spot": facts.spot.model_copy(update={"fee": ActualFee(amount="0.001", currency="BNB")})
        }
    )
    await repo.save_forecast(snapshot)
    record = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    row = await postgres_db.fetchrow(
        "SELECT fee_amount,fee_currency,fee_usdt FROM trade_legs "
        "WHERE trade_id=$1 AND market_type='SPOT'",
        record.id,
    )
    assert row["fee_amount"] == facts.spot.fee.amount and row["fee_currency"] == "BNB"
    assert row["fee_usdt"] is None and record.status == "INCOMPLETE"


async def test_bnb_original_fee_and_conversion_are_persisted(postgres_db):
    from decimal import Decimal

    from funding_terminal.domain.trade_registration import ActualFee

    snapshot, venue = await real_snapshot(postgres_db)
    repo, facts = TradeRepository(postgres_db), actual_facts()
    fee = ActualFee(
        amount=Decimal(".001"),
        currency="BNB",
        conversion_rate=Decimal(650),
        conversion_source="Manual Tiger fee statement",
        conversion_at=facts.spot.opened_at,
    )
    facts = facts.model_copy(update={"spot": facts.spot.model_copy(update={"fee": fee})})
    await repo.save_forecast(snapshot)
    record = await repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4())
    row = await postgres_db.fetchrow(
        "SELECT * FROM trade_legs WHERE trade_id=$1 AND market_type='SPOT'", record.id
    )
    assert row["fee_amount"] == Decimal(".001") and row["fee_currency"] == "BNB"
    assert row["fee_usdt"] == Decimal(".65") and row["fee_conversion_rate"] == Decimal(650)
    assert row["fee_conversion_source"] == fee.conversion_source
    assert row["fee_conversion_at"] == fee.conversion_at


async def test_two_independent_connections_cannot_create_two_unfinished_trades(postgres_db):
    # This one test commits only NEW fixtures in the explicitly guarded verification
    # DB to exercise true cross-connection concurrency. No production connection.
    db = Database(os.environ["FUNDING_TEST_DATABASE_URL"])
    await db.connect()
    created = None
    try:
        repo = TradeRepository(db)
        snapshot, venue = await real_snapshot(db)
        other = snapshot.model_copy(update={"id": uuid4()})
        await repo.save_forecast(snapshot)
        await repo.save_forecast(other)
        facts = actual_facts()
        results = await asyncio.gather(
            repo.save(snapshot, facts, analyse(snapshot, facts, venue), request_id=uuid4()),
            repo.save(other, facts, analyse(other, facts, venue), request_id=uuid4()),
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, Exception)]
        assert len(successes) == 1 and sum(isinstance(r, TradeConflict) for r in results) == 1
        created = successes[0].id
        assert (
            await db.fetchval("SELECT COUNT(*) FROM trades WHERE status IN ('ACTIVE','INCOMPLETE')")
            == 1
        )
        # Also prove the DB constraint itself, without the server's advisory lock.
        with pytest.raises(asyncpg.UniqueViolationError):
            async with db.transaction() as c:
                await c.execute(
                    """INSERT INTO trades(forecast_id,request_id,request_hash,symbol_id,route_id,
                    base_asset,status,total_budget,reserve,reserve_allocations,delta_quantity,
                    hedge_quality,hedge_tolerance,opened_at,reason,comment,actual_snapshot,analysis_snapshot)
                    SELECT $1,$2,'different',symbol_id,route_id,base_asset,status,total_budget,
                    reserve,
                    reserve_allocations,delta_quantity,hedge_quality,hedge_tolerance,opened_at,reason,
                    comment,actual_snapshot,analysis_snapshot FROM trades WHERE id=$3""",
                    other.id if successes[0].forecast.id == snapshot.id else snapshot.id,
                    uuid4(),
                    created,
                )
    finally:
        # Keep audit/history intact. Mark this synthetic fixture terminal only in
        # the verification DB; no closing feature or orders are implemented.
        if created:
            await db.execute("UPDATE trades SET status='CLOSED' WHERE id=$1", created)
        await db.close()
