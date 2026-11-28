from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal

import pytest
from test_web_routes import FakeDb, _client

from funding_terminal.repositories.funding_repository import FundingStatisticsRepository
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS


class FundingJoinDb(FakeDb):
    def __init__(self, state: str) -> None:
        super().__init__()
        self.state = state

    async def fetch(self, query: str, *args: object):
        if "FROM symbols s" not in query or "funding_statistics st" not in query:
            if self.state == "empty" and "FROM symbols" in query:
                return []
            return await super().fetch(query, *args)

        sample = (await super().fetch(query, *args))[0]
        statistics_14d = {
            key.removeprefix("st14_"): value
            for key, value in sample.items()
            if key.startswith("st14_")
        }
        statistics_30d = {
            key.removeprefix("st30_"): value
            for key, value in sample.items()
            if key.startswith("st30_")
        }
        for item in (statistics_14d, statistics_30d):
            item.update(exchange_id=2, futures_instrument_id=21)
        current = {
            key: sample[key]
            for key in (
                "mark_price",
                "index_price",
                "last_funding_rate",
                "next_funding_time",
                "interest_rate",
            )
        }
        current.update(
            symbol_id=sample["current_symbol_id"],
            futures_symbol=sample["current_futures_symbol"],
            funding_interval_hours=sample["current_interval_hours"],
            updated_at=sample["current_updated_at"],
            futures_instrument_id=21,
        )
        sync = {
            key: sample[key]
            for key in (
                "history_synced_at",
                "history_start_at",
                "history_end_at",
                "last_success_at",
                "last_error_at",
                "last_error",
                "events_synced",
            )
        }
        sync.update(symbol_id=1, futures_instrument_id=21)
        tables = {
            "symbols": [
                {
                    "id": 1,
                    "base_asset": "ETH" if self.state == "unmapped" else "BTC",
                    "quote_asset": "USDT",
                    "strategy_eligible": True,
                    "enabled": True,
                }
            ],
            "exchange_instruments": [
                {
                    "id": 21,
                    "exchange_id": 2,
                    "base_asset": "BTC",
                    "quote_asset": "USDT",
                    "exchange_symbol": "BTCUSDT",
                    "market_type": "PERPETUAL",
                    "contract_type": "PERPETUAL",
                    "margin_asset": "USDT",
                    "status": "TRADING",
                    "trading_allowed": True,
                }
            ],
            "exchanges": [{"id": 2, "code": "BYBIT", "enabled": True}],
            "funding_current": [current],
            "funding_statistics": [statistics_14d, statistics_30d],
            "funding_sync_state": [sync],
        }
        connection = sqlite3.connect(":memory:")
        try:
            for table, samples in tables.items():
                columns = tuple(samples[0])
                connection.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
                inserts = samples
                if self.state == "empty":
                    inserts = []
                elif self.state in {"no_funding", "current_only"}:
                    if table == "funding_current" and self.state == "current_only":
                        inserts = samples
                    elif table.startswith("funding_"):
                        inserts = []
                elif self.state == "missing_primary" and table == "funding_statistics":
                    inserts = [statistics_30d]
                placeholders = ", ".join("?" for _ in columns)
                connection.executemany(
                    f"INSERT INTO {table} VALUES ({placeholders})",
                    [
                        tuple(
                            value.isoformat()
                            if isinstance(value, datetime)
                            else str(value)
                            if isinstance(value, Decimal)
                            else value
                            for value in (item[column] for column in columns)
                        )
                        for item in inserts
                    ],
                )
            # The PostgreSQL cast is the only syntax adaptation for this in-memory JOIN test.
            cursor = connection.execute(
                query.replace("$2::text", "$2"),
                {str(index): value for index, value in enumerate(args, start=1)},
            )
            names = [column[0] for column in cursor.description]
            assert len(names) == len(set(names)), "Funding query returns duplicate column names"
            rows = [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]
            for row in rows:
                for key, value in row.items():
                    if isinstance(value, str) and (
                        key.endswith("_at") or key == "next_funding_time"
                    ):
                        row[key] = datetime.fromisoformat(value)
            return rows
        finally:
            connection.close()


@pytest.mark.parametrize(
    "state", ["empty", "no_funding", "current_only", "missing_primary", "normal", "unmapped"]
)
def test_symbols_with_real_join_and_partial_funding(state: str) -> None:
    response = _client(FundingJoinDb(state)).get("/symbols")

    assert response.status_code == 200
    if state != "empty":
        assert "BTC" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["empty", "no_funding", "current_only", "missing_primary", "normal", "unmapped"]
)
async def test_funding_table_join_preserves_canonical_identity(state: str) -> None:
    repo = FundingStatisticsRepository(FundingJoinDb(state))  # type: ignore[arg-type]
    rows = await repo.list_table_rows(DEFAULT_TRADING_SETTINGS)

    if state in {"empty", "unmapped"}:
        assert rows == ()
        return
    assert len(rows) == 1
    row = rows[0]
    assert row.symbol_id == 1
    assert row.base_asset == "BTC"
    assert row.futures_symbol == "BTCUSDT"
    assert row.futures_instrument_id == 21
    assert row.exchange.value == "BYBIT"
    assert (row.current is not None) == (state != "no_funding")
    assert (row.primary_statistics is not None) == (state == "normal")
    assert (row.statistics_14d is not None) == (state == "normal")
    assert (row.statistics_30d is not None) == (state in {"missing_primary", "normal"})
    if row.primary_statistics is not None:
        assert row.primary_statistics.symbol_id == 1
        assert row.primary_statistics.exchange_id == 2
        assert row.primary_statistics.futures_instrument_id == 21
        assert row.primary_statistics.mean_rate == Decimal("0.0001")
    for statistics in (row.statistics_14d, row.statistics_30d):
        if statistics is not None:
            assert statistics.exchange.value == "BYBIT"
            assert statistics.exchange_id == 2
            assert statistics.futures_instrument_id == 21
    if row.sync_state is not None:
        assert row.sync_state.symbol_id == 1
        assert row.sync_state.exchange_id == 2
        assert row.sync_state.futures_instrument_id == 21
