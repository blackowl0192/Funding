from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from test_trade_calculator_web import form, prepared_client


def test_economics_is_integrated_with_opening_and_has_three_scenarios(monkeypatch):
    client, _, _ = prepared_client(monkeypatch)
    response = client.post("/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"})
    assert response.status_code == 200
    (opening,) = response.context["calculations"]
    full = response.context["economic_calculations"][opening.token]
    assert full.instruction_ready
    assert len(full.funding) == 3 and len(full.forecasts) == 45
    for text in (
        "Окупаемость комиссий",
        "Все четыре комиссии",
        "ROI бюджет",
        "ROI Spot + margin",
        "Немедленный выход",
        "Минимальный funding",
        "Риск базиса",
    ):
        assert text in response.text
    assert 'data-economics-panel="HISTORICAL"' in response.text
    assert 'data-economics-tab="CURRENT"' in response.text


@pytest.mark.parametrize(
    "changes",
    [
        {"holding_days": "0"},
        {"holding_days": "NaN"},
        {"desired_break_even_days": "-1"},
        {"conservative_percent": "101"},
        {"conservative_percent": "1e1000000"},
        {"adverse_basis_percent": "-1"},
        {"exit_spot_move_percent": "-100"},
        {"futures_exit_execution": "INVALID"},
    ],
)
def test_invalid_economics_form_never_sizes_or_fetches(monkeypatch, changes):
    client, _, adapter = prepared_client(monkeypatch)
    response = client.post(
        "/coins/ADA/calculate", data=form(**changes), headers={"HX-Request": "true"}
    )
    assert response.status_code == 400 and not adapter.calls
    assert not response.context["calculations"]


def test_economics_only_update_reuses_opening_but_changes_signature_and_forecast(monkeypatch):
    client, _, adapter = prepared_client(monkeypatch)
    first = client.post("/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"})
    previous = first.context["calculations"][0]
    second = client.post(
        "/coins/ADA/calculate",
        data=form(holding_days="5", conservative_percent="25"),
        headers={"HX-Request": "true"},
    )
    current = second.context["calculations"][0]
    full = second.context["economic_calculations"][current.token]
    assert len(adapter.calls) == 2 and current.sizing_reused
    assert current.computation is previous.computation and current.expires_at == previous.expires_at
    assert full.forecast("CONSERVATIVE", Decimal(5))
    assert first.context["calculation_signature"] != second.context["calculation_signature"]
    assert not client.post(
        f"/trade-calculations/{previous.token}/validate",
        json={"input_signature": second.context["calculation_signature"]},
    ).json()["valid"]


def test_maker_exit_is_conditional_and_copy_guard_differs_from_display_guard(monkeypatch):
    client, _, _ = prepared_client(monkeypatch)
    response = client.post(
        "/coins/ADA/calculate",
        data=form(futures_exit_execution="MAKER"),
        headers={"HX-Request": "true"},
    )
    (opening,) = response.context["calculations"]
    full = response.context["economic_calculations"][opening.token]
    assert full.conditional and not full.instruction_ready
    assert "data-copy-value=" not in response.text
    payload = {"input_signature": response.context["calculation_signature"]}
    assert not client.post(f"/trade-calculations/{opening.token}/validate", json=payload).json()[
        "valid"
    ]
    payload["for_copy"] = False
    assert client.post(f"/trade-calculations/{opening.token}/validate", json=payload).json()[
        "valid"
    ]


@pytest.mark.parametrize("value", [None, Decimal("NaN"), Decimal("Infinity")])
def test_missing_or_nonfinite_current_funding_does_not_crash_economics(monkeypatch, value):
    client, service, _ = prepared_client(monkeypatch)
    scan = service.scanner.scan

    async def invalid(filters):
        snapshot = await scan(filters)
        snapshot.venues = tuple(
            replace(row, current=replace(row.current, last_funding_rate=value))
            for row in snapshot.venues
        )
        return snapshot

    service.scanner.scan = invalid
    response = client.post("/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"})
    assert response.status_code == 200
    (result,) = response.context["calculations"]
    full = response.context["economic_calculations"][result.token]
    assert not full.scenario("CURRENT").projection.available
    assert full.scenario("HISTORICAL").projection.available
    assert full.forecast("CURRENT", Decimal(7)) is None
    assert "data-copy-value=" not in response.text


def test_extremely_small_funding_has_safe_unrepresentable_payback_date(monkeypatch):
    client, service, _ = prepared_client(monkeypatch, spot_fee="0.001")
    scan = service.scanner.scan

    async def tiny(filters):
        snapshot = await scan(filters)
        snapshot.venues = tuple(
            replace(row, current=replace(row.current, last_funding_rate=Decimal("1e-40")))
            for row in snapshot.venues
        )
        return snapshot

    service.scanner.scan = tiny
    response = client.post("/coins/ADA/calculate", data=form(), headers={"HX-Request": "true"})
    assert response.status_code == 200
    (opening,) = response.context["calculations"]
    current = response.context["economic_calculations"][opening.token].scenario("CURRENT")
    assert current.fee_payback.continuous_days > Decimal("1e30")
    assert current.fee_payback.at is None
