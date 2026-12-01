from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_trade_budget import parameters
from test_trade_calculator_service import calculator

from funding_terminal.domain.trade_economics import TradeEconomicsParameters
from funding_terminal.services.strategy_economics_service import StrategyEconomicsService


def prepared(opening, **changes):
    return StrategyEconomicsService.calculate_prepared_trade(
        opening,
        TradeEconomicsParameters(**changes),
        current_stale_seconds=300,
    )


async def test_only_economics_changes_reuse_sizing_books_and_original_expiry():
    service, adapter = await calculator()
    (old,) = await service.calculate("ADA", parameters())
    service.remember(old, "old", economics=prepared(old))

    async def forbidden(*args, **kwargs):
        raise AssertionError("Fresh opening must not be sized or fetched again")

    service.budgets.size = forbidden
    adapter.get_order_book = forbidden
    (new,) = await service.calculate("ADA", parameters())
    result = prepared(new, holding_days=Decimal(5), conservative_factor=Decimal("0.25"))
    assert new.sizing_reused and new.computation is old.computation
    assert new.expires_at == old.expires_at and new.calculated_at == old.calculated_at
    assert new.token != old.token and new.http_attempts == ()
    assert result.parameters.holding_days == 5 and result.duration_seconds >= 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("last_funding_rate", Decimal("0.0005")),
        ("funding_interval_hours", Decimal(4)),
        ("next_funding_time", None),
        ("last_funding_rate", None),
    ],
)
async def test_funding_or_schedule_change_invalidates_cached_full_calculation(field, value):
    service, _ = await calculator()
    (opening,) = await service.calculate("ADA", parameters())
    service.remember(opening, "same", economics=prepared(opening))
    assert (await service.validity(opening.token, "same"))[0]
    original = service.current.get

    async def changed(*args, **kwargs):
        return replace(await original(*args, **kwargs), **{field: value})

    service.current.get = changed
    valid, reason = await service.validity(opening.token, "same")
    assert not valid and "Funding" in reason


async def test_late_realized_event_invalidates_full_result_without_loading_history():
    service, _ = await calculator()
    (opening,) = await service.calculate("ADA", parameters())
    service.remember(opening, "same", economics=prepared(opening))

    async def changed(ids):
        return dict.fromkeys(ids, (2, 96))

    service.history.event_versions = changed
    valid, reason = await service.validity(opening.token, "same")
    assert not valid and "История" in reason


async def test_source_error_and_stale_funding_fail_closed_for_copy():
    service, _ = await calculator()
    (opening,) = await service.calculate("ADA", parameters())
    service.remember(opening, "same", economics=prepared(opening))

    async def failed():
        return {opening.route.futures_exchange: opening.calculated_at + timedelta(seconds=1)}

    service.history.provider_failures = failed
    assert not (await service.validity(opening.token, "same"))[0]


async def test_reused_sizing_but_updated_funding_has_new_economics():
    service, _ = await calculator()
    (opening,) = await service.calculate("ADA", parameters())
    service.remember(opening, "old", economics=prepared(opening))
    original = service.scanner.scan

    async def changed(filters):
        snapshot = await original(filters)
        snapshot.venues = tuple(
            replace(v, current=replace(v.current, last_funding_rate=Decimal("0.001")))
            for v in snapshot.venues
        )
        return snapshot

    service.scanner.scan = changed
    (new,) = await service.calculate("ADA", parameters())
    assert new.sizing_reused and new.computation is opening.computation
    assert (
        prepared(new).scenario("CURRENT").daily_income
        > prepared(opening).scenario("CURRENT").daily_income
    )


async def test_fee_change_without_revision_still_invalidates_full_result():
    service, _ = await calculator()
    (opening,) = await service.calculate("ADA", parameters())
    service.remember(opening, "same", economics=prepared(opening))
    fees = await service.fees.list_schedules()

    async def changed():
        return tuple(replace(fee, taker_base_fee=Decimal("0.001")) for fee in fees)

    service.fees.list_schedules = changed
    valid, reason = await service.validity(opening.token, "same")
    assert not valid and "Комиссии" in reason
