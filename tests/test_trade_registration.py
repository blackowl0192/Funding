from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_trade_economics import economics, opening

from funding_terminal.domain.enums import BasisScenario
from funding_terminal.domain.trade_economics import TradeEconomicsParameters
from funding_terminal.domain.trade_registration import (
    ActualFee,
    ActualLeg,
    ExecutionFacts,
    ForecastSnapshot,
    snapshot_json,
)
from funding_terminal.services.trade_registration_service import analyse_execution
from funding_terminal.web.trade_registration import (
    RegistrationPreview,
    comparison_rows,
    parse_facts,
    registration_defaults,
)

D = Decimal


async def saved_snapshot():
    result, _, _ = await opening()
    return ForecastSnapshot.from_calculation(economics(result)), result.funding


def actual_facts(**changes):
    now = datetime.now(UTC) - timedelta(minutes=10)
    spot = ActualLeg(
        quantity=D(10),
        net_quantity=D(10),
        price=D(100),
        notional=D(1000),
        opened_at=now - timedelta(minutes=5),
        fee=ActualFee(amount=D(".5"), currency="USDT"),
    )
    future = ActualLeg(
        quantity=D(10),
        net_quantity=D(10),
        price=D(101),
        notional=D(1010),
        opened_at=now,
        fee=ActualFee(amount=D(".65"), currency="USDT"),
        margin=D(505),
        leverage=D(2),
        margin_mode="ISOLATED",
        contracts=D(10),
    )
    return ExecutionFacts.model_validate(
        {
            "total_budget": D(2000),
            "reserve": D(100),
            "reserve_allocations": {"BINANCE_FUTURES": D(100)},
            "spot": spot,
            "futures": future,
            **changes,
        }
    )


def analyse(snapshot, facts, venue, **changes):
    return analyse_execution(
        snapshot,
        facts,
        tolerance=D(".001"),
        parameters=TradeEconomicsParameters(),
        venue=venue,
        spot_exit_rate=D(".001"),
        futures_exit_rate=D(".0005"),
        configuration_revision=snapshot.configuration_revision,
        stale_seconds=300,
        marginal_net_return_rate=D(".001"),
        **changes,
    )


async def test_snapshot_full_decimal_and_immutable_when_actual_facts_change():
    snapshot, venue = await saved_snapshot()
    raw = snapshot_json(snapshot)
    assert "assumptions" in raw and "limitations" in raw and "windows" in raw
    facts = actual_facts()
    result = analyse(snapshot, facts, venue)
    assert result.status == "ACTIVE" and result.hedge.quality == "MATCHED"
    assert result.economics.used_capital == D(1505)
    assert result.economics.costs.entry_fees == D("1.15")
    assert snapshot_json(snapshot) == raw
    restored = ForecastSnapshot.model_validate_json(raw)
    assert restored == snapshot
    with pytest.raises(ValueError):
        snapshot.asset = "OTHER"


async def test_actual_price_100_to_101_is_one_percent_not_all_slippage():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    facts = facts.model_copy(
        update={"spot": facts.spot.model_copy(update={"price": D(101), "notional": D(1010)})}
    )
    result = analyse(snapshot, facts, venue)
    rows = comparison_rows(
        snapshot, RegistrationPreview(snapshot.id, snapshot, facts, result, None, None, "")
    )
    spot = next(r for r in rows if r["label"] == "Цена Spot, USDT")
    assert spot["expected"] == 100 and spot["actual"] == 101
    assert spot["delta"] == 1 and spot["percent"] == D(".01")
    assert result.economics.used_capital == D(1515)


async def test_actual_fees_change_cost_and_payback_not_original():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    first = analyse(snapshot, facts, venue)
    larger = facts.model_copy(
        update={
            "spot": facts.spot.model_copy(
                update={"fee": ActualFee(amount=D(".65"), currency="USDT")}
            )
        }
    )
    second = analyse(snapshot, larger, venue)
    assert second.economics.costs.spot_entry_fee == D(".65")
    assert second.economics.costs.total_fees - first.economics.costs.total_fees == D(".15")
    assert (
        second.economics.funding[0].fee_payback.continuous_days
        > first.economics.funding[0].fee_payback.continuous_days
    )


@pytest.mark.parametrize("spot_move", [D("-.2"), D(0), D(".2")])
async def test_base_fee_net_999_and_cash_wealth_reconciliation(spot_move):
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    fee = ActualFee(
        amount=D(".01"),
        currency="ADA",
        conversion_rate=D(100),
        conversion_source="Actual execution average",
        conversion_at=facts.spot.opened_at,
    )
    spot = facts.spot.model_copy(update={"net_quantity": D("9.99"), "fee": fee})
    future = facts.futures.model_copy(
        update={
            "quantity": D("9.99"),
            "net_quantity": D("9.99"),
            "contracts": D("9.99"),
            "notional": D("1008.99"),
        }
    )
    facts = facts.model_copy(update={"spot": spot, "futures": future})
    result = analyse_execution(
        snapshot,
        facts,
        tolerance=D(".001"),
        venue=venue,
        parameters=TradeEconomicsParameters(exit_spot_move_rate=spot_move),
        spot_exit_rate=D(".001"),
        futures_exit_rate=D(".0005"),
        configuration_revision=1,
        stale_seconds=300,
        marginal_net_return_rate=D(".001"),
    )
    assert result.hedge.delta_quantity == 0
    for row in result.economics.forecasts:
        if row.basis != BasisScenario.UNCHANGED:
            continue
        r, exit_prices = row.result, row.result.exit_prices
        expected = (
            D("9.99") * exit_prices.spot
            - D(1000)
            + D("9.99") * (D(101) - exit_prices.futures)
            - D(".65")
            - r.exit_fees
            + r.funding_income
        )
        assert abs(r.net_result - expected) < D("1e-22")


async def test_bnb_fee_conversion_and_unknown_value_are_not_zero():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    fee = ActualFee(
        amount=D(".001"),
        currency="BNB",
        conversion_rate=D(650),
        conversion_source="Tiger execution fee conversion",
        conversion_at=facts.spot.opened_at,
    )
    result = analyse(
        snapshot,
        facts.model_copy(update={"spot": facts.spot.model_copy(update={"fee": fee})}),
        venue,
    )
    assert result.economics.costs.spot_entry_fee == D(".65")
    unknown = fee.model_copy(
        update={"conversion_rate": None, "conversion_source": None, "conversion_at": None}
    )
    result = analyse(
        snapshot,
        facts.model_copy(update={"spot": facts.spot.model_copy(update={"fee": unknown})}),
        venue,
    )
    assert unknown.usdt_value is None and result.economics.costs is None
    assert result.status == "INCOMPLETE"


@pytest.mark.parametrize("missing", ["spot", "futures"])
async def test_one_leg_can_be_recorded_incomplete(missing):
    snapshot, venue = await saved_snapshot()
    result = analyse(snapshot, actual_facts(**{missing: None}), venue)
    assert result.status == "INCOMPLETE" and result.economics.costs is None
    assert result.hedge.direction == ("SHORT" if missing == "spot" else "LONG")
    assert any("не полностью хеджирована" in w for w in result.warnings)


async def test_mismatch_does_not_hide_exposure_and_uses_existing_threshold():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    facts = facts.model_copy(
        update={
            "futures": facts.futures.model_copy(
                update={
                    "quantity": D("9.98"),
                    "net_quantity": D("9.98"),
                    "contracts": D("9.98"),
                    "notional": D("1007.98"),
                }
            )
        }
    )
    result = analyse(snapshot, facts, venue)
    assert result.status == "INCOMPLETE" and result.hedge.quality == "MISMATCH"
    assert result.hedge.delta_quantity == D(".02") and result.hedge.mismatch_rate == D(".002")
    assert result.hedge.exposure_usdt == 2 and result.hedge.tolerance == D(".001")
    assert result.economics.costs is not None


async def test_stale_and_budget_exceeded_still_allow_recording():
    snapshot, venue = await saved_snapshot()
    snapshot = snapshot.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(days=1)})
    result = analyse(snapshot, actual_facts(total_budget=D(100)), venue)
    assert result.status == "ACTIVE"
    assert any("устарел" in w for w in result.warnings)
    assert any("превышают" in w for w in result.warnings)


async def test_opening_times_are_distinct_and_no_past_funding_is_faked():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    result = analyse(snapshot, facts, venue)
    assert result.opened_at == facts.spot.opened_at
    assert result.hedge_completed_at == facts.futures.opened_at
    assert result.economics.futures_opened_at == facts.futures.opened_at
    assert result.economics.forecast_from >= facts.futures.opened_at
    assert result.economics.forecast_from == result.economics.evaluated_at


async def test_future_time_and_impossible_net_quantity_are_rejected():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    with pytest.raises(ValueError, match="будущем"):
        analyse(
            snapshot,
            facts.model_copy(
                update={
                    "spot": facts.spot.model_copy(
                        update={"opened_at": datetime.now(UTC) + timedelta(days=1)}
                    )
                }
            ),
            venue,
        )
    with pytest.raises(ValueError, match="Net Spot"):
        analyse(
            snapshot,
            facts.model_copy(
                update={
                    "spot": facts.spot.model_copy(
                        update={"fee": ActualFee(amount=D(".01"), currency="ADA")}
                    )
                }
            ),
            venue,
        )


async def test_form_defaults_do_not_promote_forecast_fees_and_require_actual_time():
    snapshot, _ = await saved_snapshot()
    values = registration_defaults(snapshot)
    assert values["spot_fee_amount"] == values["futures_fee_amount"] == ""
    assert values["spot_opened_at"] == values["futures_opened_at"] == ""
    with pytest.raises(ValueError):
        parse_facts(values)
    at = (datetime.now(UTC) - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    values.update(
        spot_opened_at=at,
        futures_opened_at=at,
        spot_opened_at_offset="+02:00",
        futures_opened_at_offset="+02:00",
    )
    facts = parse_facts(values)
    assert facts.spot.opened_at.hour == (datetime.fromisoformat(at).hour - 2) % 24
    assert facts.spot.fee.usdt_value is None
    values.update(spot_fee_amount="0")
    with pytest.raises(ValueError, match="Подтвердите"):
        parse_facts(values)


async def test_partial_flag_and_wrong_funding_source_are_not_reported_as_ready():
    snapshot, venue = await saved_snapshot()
    facts = actual_facts()
    incomplete = facts.model_copy(
        update={"futures": facts.futures.model_copy(update={"execution_complete": False})}
    )
    result = analyse(snapshot, incomplete, venue)
    assert result.status == "INCOMPLETE" and result.hedge.quality == "INCOMPLETE"
    result = analyse(snapshot, facts, replace(venue, instrument_id=9999))
    assert result.economics.costs is not None
    assert all(f.daily_income is None for f in result.economics.funding)
    assert any("Источник funding" in warning for warning in result.warnings)


def test_initial_execution_completion_is_distinct_from_correction_and_scaling():
    from funding_terminal.domain.trade_registration import validate_execution_change

    old = actual_facts(futures=None)
    new = actual_facts().model_copy(update={"spot": old.spot})
    validate_execution_change(old, new, "COMPLETE_INITIAL_EXECUTION")
    with pytest.raises(ValueError, match="уже завершённую ногу"):
        validate_execution_change(
            old,
            new.model_copy(
                update={"spot": old.spot.model_copy(update={"price": D(101), "notional": D(1010)})}
            ),
            "COMPLETE_INITIAL_EXECUTION",
        )
    with pytest.raises(ValueError, match="уже завершено"):
        validate_execution_change(new, new, "COMPLETE_INITIAL_EXECUTION")


async def test_clearing_paid_fee_drops_old_conversion_not_unknown_fee_to_zero():
    snapshot, _ = await saved_snapshot()
    values = registration_defaults(snapshot)
    facts = actual_facts()
    values.update(
        spot_opened_at=facts.spot.opened_at.isoformat(),
        futures_opened_at=facts.futures.opened_at.isoformat(),
        spot_fee_amount="",
        spot_fee_conversion_rate="1",
        spot_fee_conversion_source="USDT denomination",
        spot_fee_conversion_at=facts.spot.opened_at.isoformat(),
    )
    parsed = parse_facts(values)
    assert parsed.spot.fee.amount is None and parsed.spot.fee.usdt_value is None
    assert parsed.spot.fee.conversion_rate is None
