from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_simple_trading_web import TradingDb
from test_web_routes import _client

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.stable_funding import ScannerFilters
from funding_terminal.repositories.stable_funding_repository import StableFundingRepository
from funding_terminal.services.readiness_service import readiness_snapshot
from funding_terminal.services.stable_funding_service import StableFundingService
from funding_terminal.web import routes
from funding_terminal.web.stable_scanner import parse_scanner_query


async def test_cache_reuses_history_but_rechecks_forecast_freshness():
    db = TradingDb()
    service = StableFundingService(StableFundingRepository(db), Settings())
    first = await service.scan(ScannerFilters())
    assert first.passed == 1
    db.stale = True
    second = await service.scan(ScannerFilters())
    assert second.passed == 0
    assert service.history_loads == 1
    assert sum("stable_scanner_history" in query for query in db.reads) == 1


async def test_provider_error_does_not_allow_old_snapshot_but_newer_capture_recovers():
    db = TradingDb()
    failure_at = datetime.now(UTC) + timedelta(seconds=30)
    db.refresh = {
        "status": "PARTIAL",
        "checkpoint": {"provider_failures": {"BYBIT": failure_at.isoformat()}},
    }
    service = StableFundingService(StableFundingRepository(db), Settings())
    assert (await service.scan(ScannerFilters())).passed == 0
    db.refresh["checkpoint"]["provider_failures"]["BYBIT"] = (
        datetime.now(UTC) - timedelta(seconds=30)
    ).isoformat()
    assert (await service.scan(ScannerFilters())).passed == 1


async def test_ready_only_ignores_intentionally_disabled_ranking():
    class Db(TradingDb):
        async def fetch(self, query, *args):
            if "FROM collector_jobs WHERE name <>" in query:
                return [{"name": "ranking", "status": "PARTIAL", "error": "old error"}]
            return await super().fetch(query, *args)

    db = Db()
    simple = await readiness_snapshot(db, Settings(simple_trading_mode=True))
    assert simple["status"] == "ok"
    assert simple["jobs"][0]["status"] == "DISABLED"
    assert simple["jobs"][0]["previous_error"] == "old error"
    advanced = await readiness_snapshot(db, Settings(simple_trading_mode=False))
    assert advanced["status"] == "degraded"


@pytest.mark.parametrize(
    "params",
    [
        {"days": "8"},
        {"limit": "31"},
        {"limit": "1.5"},
        {"min_positive": "101"},
        {"min_mean": "NaN"},
        {"min_mean": "1e9999999"},
        {"min_median": "1e-9999999"},
        {"min_mean": "1000001"},
        {"min_median": "Infinity"},
        {"min_streak": "-1"},
        {"binance": "true"},
        {"sort": "score"},
        {"direction": "sideways"},
    ],
)
def test_server_rejects_invalid_filters_before_reading_data(params):
    db = TradingDb()
    response = _client(db).get("/", params=params)
    assert response.status_code == 400
    assert not db.reads and not db.writes


def test_percent_input_is_converted_exactly_once_and_both_venues_can_be_disabled():
    query = parse_scanner_query(
        {"min_mean": "0.03", "min_positive": "80", "binance": "0", "bybit": "0"}
    )
    assert query.filters.min_mean_daily == Decimal("0.0003")
    assert query.filters.min_positive_ratio == Decimal("0.8")
    assert query.filters.exchanges == ()
    assert "min_mean=0.0300" in query.encoded


def test_numeric_sort_keeps_same_unique_top_selection():
    response = _client(TradingDb()).get("/?sort=mean7&direction=asc&limit=12")
    assert response.status_code == 200
    assert response.context["query"].filters.limit == 12
    assert response.context["rows"][0].exchange == Exchange.BYBIT


async def test_late_insert_with_unchanged_max_id_invalidates_history_cache():
    db = TradingDb()
    service = StableFundingService(StableFundingRepository(db), Settings())
    await service.scan(ScannerFilters())
    versions = service._versions
    service._versions = {key: (value[0], value[1] - 1) for key, value in versions.items()}
    await service.scan(ScannerFilters())
    assert service.history_loads == 2


def test_coin_rejects_unavailable_instrument_instead_of_substituting_another():
    response = _client(TradingDb()).get(
        "/coins/BTC?futures_exchange=BYBIT&futures_instrument_id=999999",
    )
    assert response.status_code == 404


def test_main_coin_link_keeps_exact_instrument_identity():
    response = _client(TradingDb()).get("/")
    assert "futures_exchange=BYBIT&amp;futures_instrument_id=21" in response.text


def test_two_futures_instruments_on_same_venue_are_not_mixed(monkeypatch):
    from test_stable_funding import venue

    now = datetime.now(UTC)
    one = venue(exchange=Exchange.BYBIT, instrument_id=21)
    two = replace(one, instrument_id=22, futures_symbol="BTC_ALTERNATE")
    two = replace(
        two,
        current=replace(two.current, updated_at=now, next_funding_time=now + timedelta(hours=1)),
    )

    class Scanner:
        async def scan(self, filters):
            return SimpleNamespace(venues=(one, two), as_of=now)

    monkeypatch.setattr(routes, "_scanner", lambda request: Scanner())
    response = _client(TradingDb()).get(
        "/coins/BTC?futures_exchange=BYBIT&futures_instrument_id=22",
    )
    assert response.status_code == 200
    assert response.context["funding"].instrument_id == 22
    assert response.context["selected"] is None
    assert "BTC_ALTERNATE" in response.text
