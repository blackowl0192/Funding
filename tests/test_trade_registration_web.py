from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from test_postgres_integration import postgres_db as postgres_db
from test_trade_registration import actual_facts, analyse
from test_trade_registration_postgres import real_snapshot

from funding_terminal.config import Settings
from funding_terminal.domain.trade_registration import snapshot_json
from funding_terminal.repositories.trade_repository import TradeRepository
from funding_terminal.services.trade_registration_service import TradeRegistrationService
from funding_terminal.web.routes import router
from funding_terminal.web.trade_registration import registration_defaults


def application(db, *, full=None, venue=None):
    app = FastAPI()
    app.mount(
        "/static", StaticFiles(directory=Path("src/funding_terminal/web/static")), name="static"
    )
    app.state.db, app.state.settings = db, Settings()
    if full:

        async def validity(*args, **kwargs):
            return False, "Расчёт устарел"

        app.state.simple_trade_calculator = SimpleNamespace(
            results={
                full.opening.token: SimpleNamespace(economics=full, input_signature="server-input")
            },
            validity=validity,
        )
    if venue:

        class Service:
            async def analyse(self, snapshot, facts):
                return analyse(snapshot, facts, venue)

        app.state.trade_registration_service = Service()
    app.include_router(router)
    return app


def submitted(snapshot, **changes):
    f = actual_facts()
    return {
        **registration_defaults(snapshot),
        "total_budget": "1000",
        "spot_quantity": "10",
        "spot_net_quantity": "10",
        "spot_price": "101",
        "spot_notional": "1010",
        "spot_opened_at": f.spot.opened_at.isoformat(),
        "spot_fee_amount": ".65",
        "spot_fee_currency": "USDT",
        "spot_fee_confirmed": "1",
        "futures_quantity": "10",
        "futures_price": "101",
        "futures_notional": "1010",
        "futures_margin": "505",
        "futures_leverage": "2",
        "futures_margin_mode": "ISOLATED",
        "futures_opened_at": f.futures.opened_at.isoformat(),
        "futures_fee_amount": ".65",
        "futures_fee_currency": "USDT",
        "futures_fee_confirmed": "1",
        "comment": "<script>not executable</script>",
        **changes,
    }


def confirmation_path(response):
    return re.search(r'action="(/trade-registration/[^"/]+/confirm)"', response.text).group(1)


async def test_http_full_registration_restart_edit_and_original_preserved(postgres_db):
    snapshot, venue, full = await real_snapshot(postgres_db, with_calculation=True)
    app = application(postgres_db, full=full, venue=venue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        start = await client.post(
            f"/trade-calculations/{snapshot.id}/save-forecast",
            data={"input_signature": "server-input", "asset": "FAKE", "budget": "0"},
        )
        assert start.status_code == 303
        path = start.headers["location"]
        page = await client.get(path)
        assert page.status_code == 200 and "Открытая сделка ещё не зарегистрирована" in page.text
        repo = TradeRepository(postgres_db)
        saved = await repo.get_forecast(snapshot.id)
        assert saved.asset == "ADA" and "Расчёт устарел" in saved.warnings
        original = snapshot_json(saved)
        assert await repo.get_unfinished() is None
        preview = await client.post(f"{path}/preview", data=submitted(snapshot))
        assert preview.status_code == 200 and "1.0000%" in preview.text
        assert "превышают" in preview.text and "<script>not executable</script>" not in preview.text
        confirm = confirmation_path(preview)
        assert (await client.post(confirm)).status_code == 400
        assert await repo.get_unfinished() is None
        assert (await client.post(confirm, data={"facts_confirmed": "1"})).status_code == 303
        record = await repo.get_unfinished()
        assert record.facts.spot.price == 101 and record.economics.costs.spot_entry_fee.as_tuple()
        assert (await client.post(confirm, data={"facts_confirmed": "1"})).status_code == 303
        assert len(await repo.events(record.id)) == 1
        active = await client.get("/active-trade")
        assert active.status_code == 200
        assert "Автоматический мониторинг будет подключён на Stage 6.6" in active.text
        assert "Накопленный фактический funding: не проверен" in active.text
        assert "Мониторинг работает" not in active.text
    restarted = application(postgres_db, venue=venue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restarted), base_url="http://test"
    ) as client:
        assert (await client.get("/active-trade")).status_code == 200
        assert (await client.post(confirm, data={"facts_confirmed": "1"})).status_code == 400
        edit = await client.get("/active-trade/edit")
        assert edit.status_code == 200 and "Причина исправления данных" in edit.text
        values = submitted(
            snapshot,
            trade_id=str(record.id),
            revision="1",
            correction_confirmed="1",
            correction_reason="Опечатка в комиссии",
            spot_fee_amount=".75",
        )
        preview = await client.post(f"{path}/preview", data=values)
        assert preview.status_code == 200
        assert (
            await client.post(confirmation_path(preview), data={"facts_confirmed": "1"})
        ).status_code == 303
        changed = await repo.get_unfinished()
        assert (
            changed.revision == 2
            and changed.facts.spot.fee.amount == changed.economics.costs.spot_entry_fee
        )
        assert snapshot_json(await repo.get_forecast(snapshot.id)) == original
        assert len(await repo.events(record.id)) == 2
        assert (await client.get(path)).status_code == 409


async def test_actual_service_uses_saved_future_venue_and_no_external_api(postgres_db):
    snapshot, _, _ = await real_snapshot(postgres_db, with_calculation=True)
    service = TradeRegistrationService(postgres_db, Settings())
    result = await service.analyse(snapshot, actual_facts())
    assert result.economics.costs is not None
    assert result.economics.costs.futures_entry_fee == actual_facts().futures.fee.usdt_value
    assert result.economics.funding[1].projection.kind == "HISTORICAL"
    assert result.economics.used_capital == 1505


async def test_missing_forecast_forged_signature_and_cross_origin_are_rejected(postgres_db):
    snapshot, venue, full = await real_snapshot(postgres_db, with_calculation=True)
    app = application(postgres_db, full=full, venue=venue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(f"/trade-forecasts/{uuid4()}")).status_code == 404
        path = f"/trade-calculations/{snapshot.id}/save-forecast"
        assert (await client.post(path, data={"input_signature": "forged"})).status_code == 400
        assert (
            await client.post(
                path,
                data={"input_signature": "server-input"},
                headers={"Origin": "https://untrusted.example"},
            )
        ).status_code == 403
        assert await TradeRepository(postgres_db).get_forecast(snapshot.id) is None


async def test_pending_production_migration_is_explicit_not_500():
    class Pending:
        async def available(self):
            return False

    app = application(None)
    app.state.trade_repository = Pending()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/active-trade")
        assert response.status_code == 200 and "миграция 016 ожидает" in response.text
        assert (await client.get(f"/trade-forecasts/{uuid4()}")).status_code == 503
