from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_web_routes import FakeDb, _client

from funding_terminal.domain.enums import Exchange


class TradingDb(FakeDb):
    def __init__(self, *, candidate_count=2, missing=False, stale=False):
        super().__init__(candidate_count=candidate_count)
        self.missing, self.stale = missing, stale
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.refresh = None

    async def fetch(self, query, *args):
        self.reads.append(query)
        if "stable_scanner_universe" in query:
            return (
                [
                    {
                        "symbol_id": 1,
                        "base_asset": "BTC",
                        "instrument_id": 21,
                        "exchange_id": 2,
                        "exchange_symbol": "BTCUSDT",
                        "code": "BYBIT",
                        "spot_venues": ["BINANCE"],
                    }
                ]
                if self.candidate_count
                else []
            )
        if "stable_scanner_versions" in query:
            return (
                [{"futures_instrument_id": 21, "last_id": 1000, "event_count": 95}]
                if not self.missing
                else []
            )
        if "stable_scanner_history" in query:
            if self.missing:
                return []
            at = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            start = at - timedelta(days=31)
            items = []
            while start <= datetime.now(UTC):
                items.append(
                    {
                        "futures_instrument_id": 21,
                        "funding_time": start,
                        "funding_rate": Decimal("0.0001"),
                    }
                )
                start += timedelta(hours=8)
            return items
        if "FROM funding_candidates" in query and self.candidate_count == 0:
            return []
        if "SELECT id, base_asset" in query:
            return [{"id": 1, "base_asset": "BTC"}] if "BTC" in (args[0] or []) else []
        if self.missing and ("FROM funding_current" in query or "FROM funding_statistics" in query):
            return []
        rows = await super().fetch(query, *args)
        if "FROM funding_current c" in query:
            for row in rows:
                row["next_funding_time"] = datetime.now(UTC) + timedelta(hours=1)
                if self.stale:
                    row["updated_at"] = datetime.now(UTC) - timedelta(hours=1)
        return rows

    async def fetchrow(self, query, *args):
        self.reads.append(query)
        if "FROM collector_jobs WHERE name=$1" in query:
            return self.refresh
        if "FROM collector_jobs" in query:
            return {"status": "RUNNING", "last_success_at": datetime.now(UTC)}
        if "AS funding_venues" in query:
            return {"funding_venues": 2, "newest_funding_at": datetime.now(UTC)}
        result = await super().fetchrow(query, *args)
        if "FROM funding_candidates" in query and self.candidate_count == 0:
            result = {**result, "funding_eligible": 0, "ready_for_analysis": 0}
        return result

    async def execute(self, query, *args):
        self.writes.append(query)
        if (
            "INSERT INTO collector_jobs" in query
            and args == ("stable-funding-refresh",)
            and (not self.refresh or self.refresh["status"] not in {"PENDING", "RUNNING"})
        ):
            self.refresh = {"status": "PENDING", "checkpoint": {"phase": "current"}}
        return await super().execute(query, *args)

    async def executemany(self, query, args):
        self.writes.append(query)
        return await super().executemany(query, args)


def _forbid_exchange_calls(client):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Page loading must not query exchanges")

    client.app.state.binance_client.check_spot = forbidden
    client.app.state.binance_client.check_futures = forbidden
    for adapter in client.app.state.exchange_registry.adapters.values():
        adapter.health_check = forbidden
        adapter.get_order_book = forbidden
        adapter.get_best_bid_ask = forbidden


def test_root_is_saved_data_coins_without_exchange_calls_or_writes() -> None:
    db = TradingDb()
    client = _client(db)
    _forbid_exchange_calls(client)
    result = client.get("/")
    assert result.status_code == 200
    assert result.context["active"] == "coins"
    assert "Обновить фандинг" in result.text
    assert "BTC" in result.text and "Рассчитать сделку" in result.text
    assert "Лучшие возможности" not in result.text
    assert "Funding Candidate Score" not in result.text
    assert not db.writes
    assert sum("FROM funding_current c" in query for query in db.reads) == 1
    assert sum("stable_scanner_history" in query for query in db.reads) == 1
    assert not any("FROM funding_candidates" in query for query in db.reads)


def test_primary_navigation_and_collapsed_analytics() -> None:
    response = _client(TradingDb()).get("/")
    for href in (
        'href="/"',
        'href="/active-trade"',
        'href="/trade-history"',
        'href="/settings"',
        'href="/dashboard"',
        'href="/funding"',
        'href="/routes"',
        'href="/symbols"',
    ):
        assert href in response.text
    assert '<details class="nav-advanced" data-advanced-menu>' in response.text
    assert "Расширенная аналитика" in response.text


def test_daily_statistics_are_not_substituted_with_event_statistics() -> None:
    response = _client(TradingDb()).get("/")
    assert "Средний FR 14д" in response.text
    assert "Положительных дней" in response.text
    assert "0.0300%" in response.text
    row = response.context["rows"][0]
    assert row.history.window(14).mean_daily == Decimal("0.0003")
    assert row.history.window(14).positive_days == 14


def test_existing_selection_is_limited_to_thirty_without_new_scoring() -> None:
    response = _client(TradingDb(candidate_count=80)).get("/?sort=base_asset&direction=asc")
    assert response.status_code == 200
    assert len(response.context["rows"]) <= 30
    assert response.context["sort"] == "base_asset"
    assert response.context["direction"] == "asc"


@pytest.mark.parametrize("options", [{"candidate_count": 0}, {"missing": True}, {"stale": True}])
def test_empty_missing_and_stale_funding_do_not_cause_500(options: dict) -> None:
    response = _client(TradingDb(**options)).get("/")
    assert response.status_code == 200
    if options.get("candidate_count") == 0:
        assert "Подходящих монет пока нет" in response.text
    else:
        assert "0.0100%" not in response.text


def test_coin_page_keeps_futures_source_and_has_no_implicit_calculation() -> None:
    db = TradingDb()
    client = _client(db)
    _forbid_exchange_calls(client)
    response = client.get("/coins/BTC?futures_exchange=BYBIT")
    assert response.status_code == 200
    assert response.context["selected"].futures_exchange == Exchange.BYBIT
    assert response.context["funding"].exchange == Exchange.BYBIT
    assert "Последние реализованные выплаты" in response.text
    assert "Общий бюджет, USDT" in response.text
    assert "Расширенный расчёт бюджета Spot" in response.text
    assert 'href="/routes/1"' in response.text
    assert "Автоматический мониторинг будет подключён на Stage 6.6" in response.text
    assert not db.writes


def test_unknown_coin_is_404_and_unknown_venue_is_400() -> None:
    client = _client(TradingDb())
    assert client.get("/coins/UNKNOWN").status_code == 404
    assert client.get("/coins/BTC?futures_exchange=INVALID").status_code == 400


def test_unavailable_route_is_not_replaced_by_random_route() -> None:
    response = _client(TradingDb()).get("/coins/BTC?spot_exchange=BYBIT&futures_exchange=BINANCE")
    assert response.status_code == 200
    assert response.context["selected"] is None
    assert "маршрут недоступен" in response.text


def test_coin_without_routes_still_has_an_honest_empty_page() -> None:
    class NoRoutes(TradingDb):
        async def fetch(self, query, *args):
            if "FROM strategy_routes" in query:
                return []
            return await super().fetch(query, *args)

    response = _client(NoRoutes()).get("/coins/BTC")
    assert response.status_code == 200
    assert response.context["selected"] is None
    assert response.context["funding"].exchange == Exchange.BYBIT
    assert response.context["funding_current_good"]
    assert "Нет маршрутов" in response.text


def test_search_text_is_escaped() -> None:
    response = _client(TradingDb()).get("/", params={"search": "<script>alert(1)</script>"})
    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


@pytest.mark.parametrize("path", ["/active-trade", "/trade-history"])
def test_future_trade_pages_do_not_read_or_write_positions(path: str) -> None:
    db = TradingDb()
    client = _client(db)
    _forbid_exchange_calls(client)
    response = client.get(path)
    assert response.status_code == 200
    assert (
        "миграция 016 ожидает" if path == "/active-trade" else "ещё не подключен"
    ) in response.text
    assert not db.reads and not db.writes


def test_refresh_queues_durable_job_without_exchange_calls() -> None:
    db = TradingDb()
    client = _client(db)
    _forbid_exchange_calls(client)
    response = client.post("/coins/refresh", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert db.refresh["status"] == "PENDING"
    assert "в очереди Collector" in response.text
    assert 'id="funding-refresh-status"' in response.text
    assert 'hx-trigger="every 2s"' in response.text
    assert "<!doctype" not in response.text


def test_refresh_works_without_javascript() -> None:
    response = _client(TradingDb()).post("/coins/refresh", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?days=14")


def test_refresh_partial_state_and_errors_are_visible() -> None:
    db = TradingDb()
    db.refresh = {
        "status": "PARTIAL",
        "checkpoint": {},
        "error": "BYBIT: timeout",
        "completed_at": datetime.now(UTC),
    }
    response = _client(db).get("/coins/refresh-status", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "частично" in response.text and "BYBIT: timeout" in response.text
    assert response.headers["HX-Trigger"] == "funding-refreshed"


def test_settings_keep_original_fields_in_collapsible_groups() -> None:
    response = _client(TradingDb()).get("/settings")
    assert response.status_code == 200
    assert response.text.count('<details class="settings-section"') == 6
    assert response.text.count('<details class="settings-section" open>') == 3
    for name in (
        "binance_spot_capital",
        "bybit_futures_capital",
        "binance_spot_taker_fee",
        "bybit_futures_maker_fee",
        "candidate_min_mean_funding_rate",
        "futures_leverage",
        "exit_negative_events_threshold",
        "default_execution_mode",
    ):
        assert f'name="{name}"' in response.text
