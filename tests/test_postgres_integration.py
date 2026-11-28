from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.exchange.base.models import ExchangeInstrument
from funding_terminal.repositories.exchange_repository import (
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import FundingStatisticsRepository
from funding_terminal.repositories.market_repository import MarketQuoteRepository
from funding_terminal.repositories.opportunity_repository import OpportunityRepository
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.symbol_repository import SymbolRepository
from funding_terminal.services.collector_service import CollectorService, JobOutcome
from funding_terminal.services.financial_settings_service import save_financial_settings
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS


class TransactionDb:
    def __init__(self, connection: asyncpg.Connection) -> None:
        self.connection = connection

    async def fetch(self, query, *args):  # noqa: ANN001
        return await self.connection.fetch(query, *args)

    async def fetchrow(self, query, *args):  # noqa: ANN001
        return await self.connection.fetchrow(query, *args)

    async def fetchval(self, query, *args):  # noqa: ANN001
        return await self.connection.fetchval(query, *args)

    async def execute(self, query, *args):  # noqa: ANN001
        return await self.connection.execute(query, *args)

    async def executemany(self, query, args):  # noqa: ANN001
        return await self.connection.executemany(query, args)

    @asynccontextmanager
    async def transaction(self):
        async with self.connection.transaction():
            yield self.connection


@pytest.fixture
async def postgres_db():
    url = os.environ.get("FUNDING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Set FUNDING_TEST_DATABASE_URL to a funding_terminal_verify_* database.")
    name = unquote(urlsplit(url).path.lstrip("/"))
    if not name.startswith("funding_terminal_verify_"):
        pytest.fail("Integration tests refuse non-verification databases.")
    connection = await asyncpg.connect(url, timeout=5)
    transaction = connection.transaction()
    await transaction.start()
    try:
        yield TransactionDb(connection)
    finally:
        await transaction.rollback()
        await connection.close()


async def test_symbol_page_has_one_row_per_canonical_asset(postgres_db: TransactionDb) -> None:
    page = await SymbolRepository(postgres_db).list_symbols(  # type: ignore[arg-type]
        sort="funding_14d_stability", direction="desc"
    )
    assert len(page.entries) == len({entry.base_asset for entry in page.entries})


async def test_financial_settings_roll_back_as_one_unit(postgres_db: TransactionDb) -> None:
    settings_repo = SettingsRepository(postgres_db)  # type: ignore[arg-type]
    before = await settings_repo.get()
    revision = await OpportunityRepository(postgres_db).configuration_revision()  # type: ignore[arg-type]
    schedules = await FeeScheduleRepository(postgres_db).list_schedules()  # type: ignore[arg-type]
    invalid = replace(schedules[0], maker_base_fee=None)  # type: ignore[arg-type]
    with pytest.raises(asyncpg.NotNullViolationError):
        await save_financial_settings(
            postgres_db, replace(before, total_capital=Decimal("9999")), (invalid,), ()
        )  # type: ignore[arg-type]
    assert await settings_repo.get() == before
    assert await OpportunityRepository(postgres_db).configuration_revision() == revision  # type: ignore[arg-type]


async def test_configuration_change_invalidates_cached_ranking(postgres_db: TransactionDb) -> None:
    repo = OpportunityRepository(postgres_db)  # type: ignore[arg-type]
    revision = await repo.configuration_revision()
    await postgres_db.execute(
        "UPDATE route_opportunities SET configuration_revision=$1, attempt_status='COMPLETED'",
        revision,
    )
    await postgres_db.execute("UPDATE exchange_fee_schedules SET updated_at=NOW()")
    assert await repo.configuration_revision() > revision
    assert await repo.top_current(limit=100, stale_seconds=999999999) == ()


async def test_collector_failure_preserves_checkpoint_and_retries(
    postgres_db: TransactionDb,
) -> None:
    collector = CollectorService(postgres_db, None, None, None, None, None)  # type: ignore[arg-type]

    async def initial(checkpoint):  # noqa: ANN001
        assert checkpoint == {}
        return JobOutcome({"cursor": 42})

    await collector._run_job("test-recovery", 30, initial)
    row = await postgres_db.fetchrow("SELECT * FROM collector_jobs WHERE name='test-recovery'")
    assert row["status"] == "COMPLETED"
    last_success = row["last_success_at"]
    await postgres_db.execute(
        "UPDATE collector_jobs SET next_run_at=NOW() WHERE name='test-recovery'"
    )

    async def interrupted(checkpoint):  # noqa: ANN001
        assert checkpoint == {"cursor": 42}
        raise RuntimeError("simulated API failure")

    await collector._run_job("test-recovery", 30, interrupted)
    row = await postgres_db.fetchrow("SELECT * FROM collector_jobs WHERE name='test-recovery'")
    assert row["status"] == "PARTIAL"
    assert row["checkpoint"] == '{"cursor": 42}'
    assert row["last_success_at"] == last_success
    assert row["error"] == "simulated API failure"
    assert row["next_run_at"] > row["completed_at"]


async def test_api_cooldown_is_shared_in_database(postgres_db: TransactionDb) -> None:
    from funding_terminal.exchange.request_budget import PublicApiBudget

    budget = PublicApiBudget(postgres_db, Exchange.BINANCE, 1)  # type: ignore[arg-type]
    await budget.defer(60)
    remaining = await postgres_db.fetchval(
        "SELECT EXTRACT(epoch FROM next_allowed_at-clock_timestamp()) FROM public_api_budget "
        "WHERE exchange='BINANCE'"
    )
    assert 59 <= remaining <= 60


async def test_database_lock_prevents_two_collectors(postgres_db: TransactionDb) -> None:
    db = Database(os.environ["FUNDING_TEST_DATABASE_URL"])
    await db.connect()
    try:
        async with db.job_lock("test-collector-lock"):
            with pytest.raises(FundingTerminalError, match="already running"):
                async with db.job_lock("test-collector-lock"):
                    pytest.fail("a second connection must not acquire the same lock")
        async with db.job_lock("test-collector-lock"):
            pass
    finally:
        await db.close()


async def test_failed_attempt_keeps_last_result_but_not_current(postgres_db: TransactionDb) -> None:
    repo = OpportunityRepository(postgres_db)  # type: ignore[arg-type]
    route_id = await postgres_db.fetchval("SELECT MIN(route_id) FROM route_opportunities")
    assert route_id is not None
    before = await repo.get_by_route_id(route_id)
    assert before is not None
    await repo.mark_attempts((route_id,), error="simulated depth API failure")
    after = await repo.get_by_route_id(route_id)
    assert after is not None
    assert after.expected_net_result == before.expected_net_result
    assert not after.is_current
    assert after.last_error == "simulated depth API failure"


async def test_invalid_quote_does_not_rollback_valid_quotes_or_erase_history(
    postgres_db: TransactionDb,
) -> None:
    ids = tuple(
        row["instrument_id"]
        for row in await postgres_db.fetch(
            "SELECT instrument_id FROM market_quotes ORDER BY instrument_id LIMIT 2"
        )
    )
    assert len(ids) == 2
    repo = MarketQuoteRepository(postgres_db)  # type: ignore[arg-type]
    before = await repo.list_latest_for_instruments(ids)
    first, second = before[ids[0]], before[ids[1]]
    invalid = replace(first, bid_price=Decimal("0"), ask_price=Decimal("0"))
    assert await repo.upsert_many((invalid, second)) == 1
    row = await postgres_db.fetchrow(
        "SELECT bid_price, ask_price, received_at, is_valid FROM market_quotes "
        "WHERE instrument_id=$1",
        ids[0],
    )
    assert row["bid_price"] == first.bid_price
    assert row["ask_price"] == first.ask_price
    assert row["received_at"] == first.received_at
    assert row["is_valid"] is False
    assert set(await repo.list_latest_for_instruments(ids)) == {ids[1]}
    assert await repo.upsert_many((first,)) == 1
    assert set(await repo.list_latest_for_instruments(ids)) == set(ids)


async def test_missing_primary_statistics_keeps_real_instrument_ids(
    postgres_db: TransactionDb,
) -> None:
    row = await postgres_db.fetchrow(
        """
        SELECT fi.id, fi.exchange_id, s.id AS symbol_id
        FROM exchange_instruments fi JOIN symbols s ON s.base_asset=fi.base_asset
        WHERE fi.market_type='PERPETUAL' AND fi.status='TRADING' AND fi.trading_allowed
          AND fi.margin_asset='USDT' AND fi.quote_asset='USDT'
          AND s.enabled AND s.strategy_eligible
        ORDER BY s.base_asset LIMIT 1
        """
    )
    assert row is not None
    await postgres_db.execute(
        "DELETE FROM funding_statistics WHERE futures_instrument_id=$1", row["id"]
    )
    rows = await FundingStatisticsRepository(postgres_db).list_table_rows(  # type: ignore[arg-type]
        DEFAULT_TRADING_SETTINGS, limit=10000
    )
    result = next(item for item in rows if item.futures_instrument_id == row["id"])
    assert result.symbol_id == row["symbol_id"]
    assert result.primary_statistics is None
    if result.current:
        assert result.current.exchange_id == row["exchange_id"]


async def test_failed_route_replacement_rolls_back_active_state(postgres_db: TransactionDb) -> None:
    repo = StrategyRouteRepository(postgres_db)  # type: ignore[arg-type]
    route_id = await postgres_db.fetchval(
        "SELECT MIN(id) FROM strategy_routes WHERE route_eligible"
    )
    route = await repo.get_route(route_id)
    assert route is not None
    before = await postgres_db.fetchval("SELECT COUNT(*) FROM strategy_routes WHERE route_eligible")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await repo.replace_routes((replace(route, spot_instrument_id=9223372036854775800),))
    assert (
        await postgres_db.fetchval("SELECT COUNT(*) FROM strategy_routes WHERE route_eligible")
        == before
    )


async def test_inactive_routes_and_snapshots_are_retained(postgres_db: TransactionDb) -> None:
    before = await postgres_db.fetchval("SELECT COUNT(*) FROM route_market_snapshots")
    await StrategyRouteRepository(postgres_db).replace_routes(())  # type: ignore[arg-type]
    assert await postgres_db.fetchval("SELECT COUNT(*) FROM route_market_snapshots") == before
    assert await postgres_db.fetchval("SELECT COUNT(*) FROM strategy_routes") > 0


async def test_failed_instrument_snapshot_rolls_back(postgres_db: TransactionDb) -> None:
    before = await postgres_db.fetchval(
        "SELECT COUNT(*) FROM exchange_instruments WHERE trading_allowed"
    )
    invalid = ExchangeInstrument(
        exchange=Exchange.BINANCE,
        market_type=MarketType.SPOT,
        exchange_symbol="REL_TEST_INVALID",
        base_asset=None,  # type: ignore[arg-type]
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
    )
    with pytest.raises(asyncpg.NotNullViolationError):
        await ExchangeInstrumentRepository(postgres_db).replace_snapshot(  # type: ignore[arg-type]
            Exchange.BINANCE, (invalid,)
        )
    assert (
        await postgres_db.fetchval(
            "SELECT COUNT(*) FROM exchange_instruments WHERE trading_allowed"
        )
        == before
    )
