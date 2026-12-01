from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, DecimalException

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.domain.hedge_sizing import ceil_to_step, floor_to_step
from funding_terminal.domain.routes import FeeSchedule, StrategyRoute
from funding_terminal.domain.trade_calculator import TradeCalculation, TradeParameters
from funding_terminal.domain.trade_economics import TradeEconomicsParameters
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
)
from funding_terminal.services.trade_calculator_service import (
    fee_is_confirmed,
    route_issues,
    selected_fee,
)

STATUS_LABELS = {
    "CALCULATED": "Расчёт выполнен",
    "WARNING": "Расчёт с предупреждениями",
    "INSUFFICIENT_CAPITAL": "Недостаточно капитала",
    "INSUFFICIENT_LIQUIDITY": "Недостаточно ликвидности",
    "HEDGE_MISMATCH": "Недопустимое расхождение позиций",
    "BELOW_MINIMUM": "Размер ниже минимума биржи",
    "STALE": "Расчёт устарел",
    "FEES_NOT_CONFIGURED": "Комиссии не подтверждены",
    "UNAVAILABLE": "Расчёт недоступен",
}
OPENING_FIELDS = (
    "total_budget",
    "spot_exchange",
    "futures_instrument_id",
    "leverage",
    "reserve_percent",
    "spot_execution",
    "futures_execution",
    "cross_asset_confirmed",
    "bybit_order_cost_fee_percent",
    "bybit_order_cost_confirmed",
)
ECONOMIC_FIELDS = (
    "spot_exit_execution",
    "futures_exit_execution",
    "conservative_percent",
    "holding_days",
    "desired_break_even_days",
    "adverse_basis_percent",
    "exit_spot_move_percent",
)
FORM_FIELDS = (*OPENING_FIELDS, *ECONOMIC_FIELDS)


def economics_form_defaults(settings: Settings) -> dict[str, str]:
    return {
        "spot_exit_execution": "TAKER",
        "futures_exit_execution": "TAKER",
        "conservative_percent": "50",
        "holding_days": "7",
        "desired_break_even_days": "5",
        "adverse_basis_percent": format(settings.adverse_basis_change_rate * 100, "f"),
        "exit_spot_move_percent": "0",
    }


def input_signature(values: Mapping[str, str]) -> str:
    return json.dumps(
        [[key, values.get(key, "")] for key in sorted(FORM_FIELDS)],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decimal(values: Mapping[str, str], name: str, *, optional: bool = False) -> Decimal | None:
    raw = values.get(name, "")
    if optional and raw == "":
        return None
    try:
        value = Decimal(raw) if len(raw) <= 40 else Decimal("NaN")
    except DecimalException as exc:
        raise ValueError("Некорректное число в параметрах сделки.") from exc
    if (
        not value.is_finite()
        or value.copy_abs() > Decimal("1000000000")
        or (value and value.copy_abs() < Decimal("1e-16"))
    ):
        raise ValueError("Число сделки вне допустимого диапазона.")
    return value


def parse_trade_form(values: Mapping[str, str]) -> TradeParameters:
    total, reserve = _decimal(values, "total_budget"), _decimal(values, "reserve_percent")
    hold = _decimal(values, "bybit_order_cost_fee_percent", optional=True)
    assert total is not None and reserve is not None
    return TradeParameters.model_validate(
        {
            "total_budget": total,
            "reserve_rate": reserve / 100,
            "spot_exchange": values.get("spot_exchange"),
            "futures_instrument_id": int(values.get("futures_instrument_id", "0")),
            "leverage": int(values.get("leverage", "1")),
            "spot_execution": values.get("spot_execution", "TAKER"),
            "futures_execution": values.get("futures_execution", "TAKER"),
            "cross_asset_confirmed": values.get("cross_asset_confirmed", "0"),
            "bybit_order_cost_fee_rate": None if hold is None else hold / 100,
            "bybit_order_cost_confirmed": values.get("bybit_order_cost_confirmed", "0"),
        }
    )


def parse_economics_form(values: Mapping[str, str]) -> TradeEconomicsParameters:
    fields = {}
    for name, key, percent in (
        ("conservative_percent", "conservative_factor", True),
        ("holding_days", "holding_days", False),
        ("desired_break_even_days", "desired_break_even_days", False),
        ("adverse_basis_percent", "adverse_basis_change_rate", True),
        ("exit_spot_move_percent", "exit_spot_move_rate", True),
    ):
        value = _decimal(values, name)
        assert value is not None
        fields[key] = value / 100 if percent else value
    return TradeEconomicsParameters.model_validate(
        {
            **fields,
            "spot_exit_execution": values.get("spot_exit_execution", "TAKER"),
            "futures_exit_execution": values.get("futures_exit_execution", "TAKER"),
        }
    )


async def calculator_options(
    db: Database,
    settings: Settings,
    routes: Sequence[StrategyRoute],
    futures_id: int | None,
    spot_exchange: Exchange | None,
    fees: tuple[FeeSchedule, ...],
) -> dict[str, object]:
    ids = tuple(
        {
            value
            for route in routes
            for value in (route.spot_instrument_id, route.futures_instrument_id)
        }
    )
    instruments = {
        row.id: row
        for row in await ExchangeInstrumentRepository(db).get_by_ids(ids)
        if row.id is not None
    }
    valid: list[StrategyRoute] = []
    issues: list[str] = []
    for route in routes:
        errors = route_issues(
            route,
            instruments,
            now=datetime.now(UTC),
            metadata_stale_seconds=settings.collector_metadata_seconds,
        )
        if errors:
            issues.extend(errors)
        else:
            valid.append(route)
    available = tuple(route for route in valid if route.futures_instrument_id == futures_id)
    spots = tuple(dict.fromkeys(route.spot_exchange for route in available))
    chosen_spot = (
        spot_exchange
        if spot_exchange in spots
        else (
            next(
                (
                    route.spot_exchange
                    for route in available
                    if route.spot_exchange == route.futures_exchange
                ),
                spots[0] if spots else None,
            )
        )
    )
    chosen = next((route for route in available if route.spot_exchange == chosen_spot), None)
    futures_choices = {
        route.futures_instrument_id: instruments[route.futures_instrument_id] for route in valid
    }
    allocations = {
        row.exchange: row
        for row in await CapitalAllocationRepository(db).list_allocations()
        if row.enabled
    }
    spot_fee = selected_fee(fees, chosen, MarketType.SPOT) if chosen else None
    future_fee = selected_fee(fees, chosen, MarketType.PERPETUAL) if chosen else None
    values = {
        **economics_form_defaults(settings),
        "total_budget": "",
        "leverage": "1",
        "reserve_percent": "10",
        "spot_exchange": chosen_spot.value if chosen_spot else "",
        "futures_instrument_id": str(futures_id) if futures_id is not None else "",
        "spot_execution": "TAKER",
        "futures_execution": "TAKER",
        "cross_asset_confirmed": "0",
        "bybit_order_cost_fee_percent": "",
        "bybit_order_cost_confirmed": "0",
    }
    return {
        "calculator_routes": tuple(valid),
        "calculator_futures": tuple(futures_choices.values()),
        "calculator_cross_available": any(
            route.spot_exchange != route.futures_exchange for route in valid
        ),
        "calculator_bybit_available": any(
            route.futures_exchange == Exchange.BYBIT for route in valid
        ),
        "calculator_spots": spots,
        "calculator_spot": chosen_spot,
        "calculator_route": chosen,
        "calculator_values": values,
        "calculator_issues": tuple(dict.fromkeys(issues)),
        "calculator_spot_fee": spot_fee,
        "calculator_futures_fee": future_fee,
        "calculator_spot_fee_good": fee_is_confirmed(spot_fee),
        "calculator_futures_fee_good": fee_is_confirmed(future_fee),
        "calculator_allocations": allocations,
        "calculator_status_labels": STATUS_LABELS,
    }


def exact_quantity(value: Decimal, step: Decimal) -> str:
    if not value.is_finite() or not step.is_finite() or step <= 0 or value % step != 0:
        raise ValueError("Количество не соответствует подтверждённому шагу инструмента.")
    places = max(0, -int(step.normalize().as_tuple().exponent))
    return f"{value:.{places}f}"


def copy_parameters(result: TradeCalculation) -> tuple[tuple[str, str], ...]:
    if not result.instruction_ready:
        return ()
    assert (
        result.computation and result.spot_instrument and result.futures_instrument and result.route
    )
    sizing = result.computation.result
    spot, future = result.spot_instrument, result.futures_instrument
    native = result.futures_native_quantity
    assert spot.quantity_step_size and future.quantity_step_size and native is not None
    assert spot.price_tick_size and future.price_tick_size
    spot_price = result.computation.analysis.spot_estimate.vwap_price
    future_price = result.computation.analysis.futures_estimate.vwap_price
    assert spot_price is not None and future_price is not None
    return (
        ("Символ Spot", result.route.spot_symbol),
        ("Символ Futures", result.route.futures_symbol),
        (
            "Купить Spot, до комиссии",
            exact_quantity(sizing.gross_spot_base_quantity, spot.quantity_step_size),
        ),
        ("SHORT Futures, native qty", exact_quantity(native, future.quantity_step_size)),
        (
            "Ориентир Spot по тику, не лимит",
            exact_quantity(ceil_to_step(spot_price, spot.price_tick_size), spot.price_tick_size),
        ),
        (
            "Ориентир Futures по тику, не лимит",
            exact_quantity(
                floor_to_step(future_price, future.price_tick_size), future.price_tick_size
            ),
        ),
        ("Расчётная маржа, USDT", format(sizing.futures_margin_required, "f")),
        ("Плечо Futures", str(sizing.leverage)),
    )
