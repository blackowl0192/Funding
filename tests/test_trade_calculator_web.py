from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_simple_trading_web import TradingDb
from test_trade_calculator_service import calculator
from test_web_routes import _client

from funding_terminal.domain.enums import Exchange
from funding_terminal.web import routes
from funding_terminal.web.trade_calculator import copy_parameters, exact_quantity, parse_trade_form


class AssetDb(TradingDb):
    async def fetch(self, query, *args):
        if "SELECT id, base_asset" in query and "ADA" in (args[0] or []):
            return [{"id": 1, "base_asset": "ADA"}]
        return await super().fetch(query, *args)


def form(**changes):
    return {
        "total_budget": "1000",
        "spot_exchange": "BINANCE",
        "futures_instrument_id": "20",
        "leverage": "1",
        "reserve_percent": "10",
        "spot_execution": "TAKER",
        "futures_execution": "TAKER",
        "cross_asset_confirmed": "0",
        "bybit_order_cost_fee_percent": "",
        "bybit_order_cost_confirmed": "0",
        **changes,
    }


def prepared_client(monkeypatch, **options):
    service, adapter = asyncio.run(calculator(**options))
    monkeypatch.setattr(routes, "_calculator", lambda request: service)
    client = _client(AssetDb())
    return client, service, adapter


def test_successful_post_renders_typed_instruction_budget_and_exact_copy(monkeypatch):
    client, service, adapter = prepared_client(monkeypatch)
    response = client.post("/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    (result,) = response.context["calculations"]
    assert result.instruction_ready
    assert 'data-ready="true"' in response.text
    assert "BUY · LONG Spot" in response.text and "SELL · SHORT Futures" in response.text
    assert 'data-copy-value="4.500"' in response.text
    assert result.budget.total_allocated == Decimal(1000)
    assert len(adapter.calls) == 2
    token = result.token
    payload = {"input_signature": response.context["calculation_signature"]}
    assert client.post(f"/trade-calculations/{token}/validate", json=payload).json()["valid"]
    service.db.revision += 1
    assert not client.post(f"/trade-calculations/{token}/validate", json=payload).json()["valid"]


@pytest.mark.parametrize(
    "changes",
    [
        {"total_budget": "0"},
        {"total_budget": "NaN"},
        {"total_budget": "Infinity"},
        {"total_budget": "1e-1000000"},
        {"leverage": "3"},
        {"reserve_percent": "100"},
        {"futures_instrument_id": "None"},
        {"spot_exchange": "INVALID"},
    ],
)
def test_invalid_form_is_400_not_500_and_never_fetches_books(monkeypatch, changes):
    client, _, adapter = prepared_client(monkeypatch)
    response = client.post(
        "/coins/ADA/calculate", data=form(**changes), headers={"HX-Request": "true"}
    )
    assert response.status_code == 400
    assert response.context["calculation_error"]
    assert not adapter.calls and "data-copy-value=" not in response.text


def test_maker_and_unconfirmed_bybit_are_previews_without_copy(monkeypatch):
    client, _, _ = prepared_client(monkeypatch)
    response = client.post(
        "/coins/ADA/calculate", data=form(spot_execution="MAKER"), headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert "Предварительный сценарий" in response.text
    assert "data-copy-value=" not in response.text
    client, _, adapter = prepared_client(monkeypatch, future_exchange=Exchange.BYBIT)
    response = client.post(
        "/coins/ADA/calculate", data=form(cross_asset_confirmed="1"), headers={"HX-Request": "true"}
    )
    assert response.context["calculations"][0].status == "FEES_NOT_CONFIGURED"
    assert not adapter.calls
    response = client.post(
        "/coins/ADA/calculate",
        data=form(cross_asset_confirmed="1", bybit_order_cost_fee_percent="0.055"),
        headers={"HX-Request": "true"},
    )
    (result,) = response.context["calculations"]
    assert result.budget.additional_hold > 0 and not result.instruction_ready
    assert "data-copy-value=" not in response.text


def test_copy_validation_rejects_malformed_json_missing_and_unknown_tokens(monkeypatch):
    client, _, _ = prepared_client(monkeypatch)
    assert client.post("/trade-calculations/missing/validate", content="{").status_code == 400
    assert client.post("/trade-calculations/missing/validate", json={}).status_code == 400
    response = client.post("/trade-calculations/missing/validate", json={"input_signature": "same"})
    assert response.status_code == 200 and not response.json()["valid"]


def test_form_parses_percent_units_and_does_not_turn_empty_bybit_rate_into_zero():
    values = parse_trade_form(form(leverage="2", reserve_percent="10.5"))
    assert values.leverage == 2 and values.reserve_rate == Decimal("0.105")
    assert values.bybit_order_cost_fee_rate is None
    values = parse_trade_form(form(bybit_order_cost_fee_percent="0.055"))
    assert values.bybit_order_cost_fee_rate == Decimal("0.00055")


@pytest.mark.parametrize(
    "quantity,step,expected",
    [
        ("0.00123000", "0.00001", "0.00123"),
        ("1000", "1", "1000"),
        ("1.25", "0.25", "1.25"),
    ],
)
def test_exact_quantity_respects_instrument_step_without_rounding(quantity, step, expected):
    assert exact_quantity(Decimal(quantity), Decimal(step)) == expected
    with pytest.raises(ValueError):
        exact_quantity(Decimal(quantity) + Decimal(step) / 2, Decimal(step))


async def test_stale_typed_result_has_no_copy_values():
    service, _ = await calculator()
    (result,) = await service.calculate("ADA", parse_trade_form(form()))
    assert copy_parameters(result)
    expired = replace(result, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert not copy_parameters(expired)


def test_nonfinite_funding_does_not_crash_opening_result_template(monkeypatch):
    client, service, _ = prepared_client(monkeypatch)
    scan = service.scanner.scan

    async def invalid_rate(filters):
        snapshot = await scan(filters)
        snapshot.venues = tuple(
            replace(row, current=replace(row.current, last_funding_rate=Decimal("NaN")))
            for row in snapshot.venues
        )
        return snapshot

    service.scanner.scan = invalid_rate
    response = client.post(
        "/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert any("Funding" in warning for warning in response.context["calculations"][0].warnings)
