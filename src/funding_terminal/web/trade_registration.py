from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException, localcontext
from typing import Any, Literal, overload
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import TypeAdapter

from funding_terminal.domain.strategy_economics import ScenarioEconomicsResult
from funding_terminal.domain.trade_economics import FundingEconomics
from funding_terminal.domain.trade_registration import (
    ActualFee,
    ActualLeg,
    ChangeKind,
    ExecutionFacts,
    ForecastSnapshot,
    RegistrationAnalysis,
    TradeRecord,
    validate_execution_change,
)
from funding_terminal.repositories.trade_repository import (
    RegistrationUnavailable,
    TradeConflict,
    TradeRepository,
)
from funding_terminal.services.trade_registration_service import TradeRegistrationService

router = APIRouter()
logger = logging.getLogger(__name__)
ACCOUNTS = ("BINANCE_SPOT", "BINANCE_FUTURES", "BYBIT_SPOT", "BYBIT_FUTURES")
UNAVAILABLE = (
    "Регистрация недоступна: миграция 016 ожидает отдельного разрешения "
    "на применение к этой базе. Калькулятор и аналитика доступны."
)


@dataclass(frozen=True)
class RegistrationPreview:
    id: UUID
    snapshot: ForecastSnapshot
    facts: ExecutionFacts
    analysis: RegistrationAnalysis
    trade_id: int | None
    revision: int | None
    correction_reason: str
    change_kind: ChangeKind = "CORRECTION"


def _repo(request: Request) -> TradeRepository:
    return getattr(request.app.state, "trade_repository", TradeRepository(request.app.state.db))


def _service(request: Request) -> TradeRegistrationService:
    return getattr(
        request.app.state,
        "trade_registration_service",
        TradeRegistrationService(
            request.app.state.db,
            request.app.state.settings,
        ),
    )


def _previews(request: Request) -> OrderedDict[UUID, RegistrationPreview]:
    if not hasattr(request.app.state, "trade_registration_previews"):
        request.app.state.trade_registration_previews = OrderedDict()
    return request.app.state.trade_registration_previews


def _render(request: Request, template: str, context: dict[str, Any], status: int = 200):
    from funding_terminal.web.routes import templates

    return templates.TemplateResponse(
        request, template, context, status_code=status, headers={"Cache-Control": "no-store"}
    )


def _same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and urlsplit(origin).netloc != request.url.netloc
    ):
        raise HTTPException(403, "Cross-site registration is not allowed.")


async def _form(request: Request) -> dict[str, str]:
    _same_origin(request)
    if int(request.headers.get("content-length", "0")) > 50000:
        raise HTTPException(413, "Form is too large.")
    values = {str(k): str(v) for k, v in (await request.form()).items()}
    if len(values) > 100 or any(len(v) > 4096 for v in values.values()):
        raise ValueError("Слишком большое поле формы.")
    return values


@overload
def _number(values: dict[str, str], name: str, *, optional: Literal[False] = False) -> Decimal: ...


@overload
def _number(values: dict[str, str], name: str, *, optional: Literal[True]) -> Decimal | None: ...


def _number(values: dict[str, str], name: str, *, optional: bool = False) -> Decimal | None:
    raw = values.get(name, "").strip()
    if not raw and optional:
        return None
    try:
        value = Decimal(raw) if len(raw) <= 60 else Decimal("NaN")
    except DecimalException as exc:
        raise ValueError(f"Некорректное число: {name}.") from exc
    if (
        not value.is_finite()
        or value.copy_abs() > Decimal("1e12")
        or (value and value.copy_abs() < Decimal("1e-18"))
    ):
        raise ValueError(f"Число вне допустимого диапазона: {name}.")
    return value


def _time(values: dict[str, str], name: str) -> datetime:
    raw = values.get(name, "")
    offset = values.get(f"{name}_offset", "+00:00")
    if len(raw) > 40 or offset not in {
        f"{sign}{hour:02d}:{minute:02d}"
        for sign in ("+", "-")
        for hour in range(15)
        for minute in (0, 15, 30, 45)
    }:
        raise ValueError("Некорректное время или UTC offset.")
    try:
        at = datetime.fromisoformat(raw)
        if at.tzinfo is None:
            at = datetime.fromisoformat(raw + offset)
    except ValueError as exc:
        raise ValueError("Укажите время исполнения и правильный UTC offset.") from exc
    return at.astimezone(UTC)


def parse_facts(values: dict[str, str]) -> ExecutionFacts:
    legs: dict[str, ActualLeg | None] = {}
    for name in ("spot", "futures"):
        if values.get(f"{name}_opened") != "1":
            legs[name] = None
            continue
        opened = _time(values, f"{name}_opened_at")
        amount = _number(values, f"{name}_fee_amount", optional=True)
        # A forecast fee is never accepted as a paid fee without confirmation.
        if amount is not None and values.get(f"{name}_fee_confirmed") != "1":
            raise ValueError("Подтвердите фактическую комиссию или оставьте её неизвестной.")
        currency = values.get(f"{name}_fee_currency", "").strip().upper() or None
        rate = (
            _number(values, f"{name}_fee_conversion_rate", optional=True)
            if amount is not None
            else None
        )
        source = (
            values.get(f"{name}_fee_conversion_source", "").strip() or None
            if amount is not None
            else None
        )
        fx_at = None
        if currency == "USDT" and amount is not None:
            rate, source, fx_at = Decimal(1), "USDT denomination", opened
        elif rate is not None:
            fx_at = _time(values, f"{name}_fee_conversion_at")
        fee = ActualFee(
            amount=amount,
            currency=currency,
            conversion_rate=rate,
            conversion_source=source,
            conversion_at=fx_at,
        )
        quantity = _number(values, f"{name}_quantity")
        assert quantity is not None
        legs[name] = ActualLeg(
            quantity=quantity,
            net_quantity=(_number(values, f"{name}_net_quantity") if name == "spot" else quantity),
            price=_number(values, f"{name}_price"),
            notional=_number(values, f"{name}_notional"),
            opened_at=opened,
            fee=fee,
            execution_complete=values.get(f"{name}_complete") == "1",
            order_id=values.get(f"{name}_order_id", "").strip() or None,
            contracts=_number(values, f"{name}_contracts", optional=True)
            if name == "futures"
            else None,
            margin=_number(values, f"{name}_margin", optional=True) if name == "futures" else None,
            leverage=_number(values, f"{name}_leverage", optional=True)
            if name == "futures"
            else None,
            margin_mode=TypeAdapter(Literal["CROSS", "ISOLATED"] | None).validate_python(
                (values.get("futures_margin_mode") or None) if name == "futures" else None
            ),
            liquidation_price=_number(values, "futures_liquidation_price", optional=True)
            if name == "futures"
            else None,
        )
    return ExecutionFacts(
        total_budget=_number(values, "total_budget"),
        reserve=_number(values, "reserve"),
        reserve_allocations={key: _number(values, f"reserve_{key}") for key in ACCOUNTS},
        spot=legs["spot"],
        futures=legs["futures"],
        reason=values.get("reason", ""),
        comment=values.get("comment", ""),
    )


def _plain(value: Any) -> str:
    if value is None:
        return ""
    number = Decimal(str(value))
    with localcontext() as context:
        context.prec = 64
        return (
            format(number.quantize(Decimal("1e-18")), "f").rstrip("0").rstrip(".")
            if number
            else "0"
        )


def registration_defaults(snapshot: ForecastSnapshot, trade: TradeRecord | None = None):
    o = snapshot.payload["opening"]
    s, a, b = o["computation"]["result"], o["computation"]["analysis"], o["budget"]
    values = {
        "total_budget": _plain(b["total_budget"]),
        "reserve": _plain(b["reserve"]),
        "reason": "",
        "comment": "",
    }
    for account in ACCOUNTS:
        values[f"reserve_{account}"] = (
            _plain(b["reserve"])
            if (account == o["route"]["futures_exchange"] + "_FUTURES")
            else "0"
        )
    for name in ("spot", "futures"):
        spot = name == "spot"
        values.update(
            {
                f"{name}_opened": "1",
                f"{name}_complete": "1",
                f"{name}_quantity": _plain(
                    s["gross_spot_base_quantity"] if spot else s["futures_quantity"]
                ),
                f"{name}_net_quantity": _plain(
                    s["net_spot_base_quantity"] if spot else s["futures_quantity"]
                ),
                f"{name}_price": _plain(
                    a["spot_estimate" if spot else "futures_estimate"]["vwap_price"]
                ),
                f"{name}_notional": _plain(s["spot_notional" if spot else "futures_notional"]),
                f"{name}_opened_at": "",
                f"{name}_opened_at_offset": "+00:00",
                f"{name}_fee_amount": "",
                f"{name}_fee_currency": "USDT",
                f"{name}_fee_confirmed": "0",
                f"{name}_fee_conversion_rate": "",
                f"{name}_fee_conversion_source": "",
                f"{name}_fee_conversion_at": "",
                f"{name}_fee_conversion_at_offset": "+00:00",
                f"{name}_order_id": "",
            }
        )
    values.update(
        {
            "futures_margin": _plain(b["futures_margin"]),
            "futures_leverage": str(o["parameters"]["leverage"]),
            "futures_margin_mode": "",
            "futures_contracts": "",
            "futures_liquidation_price": "",
        }
    )
    if trade:
        f = trade.facts
        values.update(
            total_budget=_plain(f.total_budget),
            reserve=_plain(f.reserve),
            reason=f.reason,
            comment=f.comment,
        )
        values.update(
            {f"reserve_{key}": _plain(f.reserve_allocations.get(key, 0)) for key in ACCOUNTS}
        )
        for name, leg in (("spot", f.spot), ("futures", f.futures)):
            values[f"{name}_opened"] = "1" if leg else "0"
            if not leg:
                continue
            for field in (
                "quantity",
                "net_quantity",
                "price",
                "notional",
                "contracts",
                "margin",
                "leverage",
                "liquidation_price",
            ):
                values[f"{name}_{field}"] = _plain(getattr(leg, field))
            values.update(
                {
                    f"{name}_complete": "1" if leg.execution_complete else "0",
                    f"{name}_order_id": leg.order_id or "",
                    f"{name}_margin_mode": leg.margin_mode or "",
                    f"{name}_opened_at": leg.opened_at.astimezone(UTC).isoformat(),
                    f"{name}_fee_amount": _plain(leg.fee.amount),
                    f"{name}_fee_currency": leg.fee.currency or "",
                    f"{name}_fee_confirmed": "1" if leg.fee.amount is not None else "0",
                    f"{name}_fee_conversion_rate": _plain(leg.fee.conversion_rate),
                    f"{name}_fee_conversion_source": leg.fee.conversion_source or "",
                    f"{name}_fee_conversion_at": leg.fee.conversion_at.isoformat()
                    if leg.fee.conversion_at
                    else "",
                }
            )
    return values


def forecast_view(snapshot: ForecastSnapshot) -> dict[str, Any]:
    p = snapshot.payload
    return {
        "costs": TypeAdapter(ScenarioEconomicsResult).validate_python(p["costs"])
        if p.get("costs")
        else None,
        "funding": TypeAdapter(tuple[FundingEconomics, ...]).validate_python(p.get("funding", ())),
        "opening": p["opening"],
    }


def comparison_rows(snapshot: ForecastSnapshot, preview: RegistrationPreview):
    o, f = snapshot.payload["opening"], preview.facts
    s, a, b = o["computation"]["result"], o["computation"]["analysis"], o["budget"]
    rows = []
    for label, estimated, actual, price in (
        (
            "Количество Spot после комиссии",
            s["net_spot_base_quantity"],
            f.spot.net_quantity if f.spot else None,
            False,
        ),
        (
            "Цена Spot, USDT",
            a["spot_estimate"]["vwap_price"],
            f.spot.price if f.spot else None,
            True,
        ),
        (
            "Количество Futures",
            s["futures_quantity"],
            f.futures.quantity if f.futures else None,
            False,
        ),
        (
            "Цена Futures, USDT",
            a["futures_estimate"]["vwap_price"],
            f.futures.price if f.futures else None,
            True,
        ),
        (
            "Номинал Futures, USDT",
            s["futures_notional"],
            f.futures.notional if f.futures else None,
            False,
        ),
        (
            "Комиссии открытия, USDT",
            Decimal(b["spot_fee_value"]) + Decimal(b["futures_entry_fee"]),
            preview.analysis.economics.known_entry_fees,
            False,
        ),
        (
            "Капитал Spot + margin, USDT",
            Decimal(b["spot_notional"]) + Decimal(b["futures_margin"]),
            preview.analysis.economics.used_capital,
            False,
        ),
        (
            "Входной базис",
            a["executable_vwap_basis_rate"],
            preview.analysis.economics.entry_basis,
            False,
        ),
    ):
        expected = Decimal(estimated) if estimated is not None else None
        delta = actual - expected if actual is not None and expected is not None else None
        rows.append(
            {
                "label": label,
                "expected": expected,
                "actual": actual,
                "delta": delta,
                "percent": delta / expected if price and expected and delta is not None else None,
                "basis": label == "Входной базис",
            }
        )
    return rows


def _time_views(values):
    local, utc = {}, {}
    for name, raw in values.items():
        if not (name.endswith("_opened_at") or name.endswith("_fee_conversion_at")):
            continue
        local[name] = raw
        try:
            at = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if at.tzinfo:
            at = at.astimezone(UTC)
            utc[name] = at.isoformat()
            local[name] = at.replace(tzinfo=None).isoformat(timespec="seconds")
    return local, utc


def _context(snapshot, values, trade=None, preview=None, error=None):
    time_inputs, utc_times = _time_views(values)
    return {
        "active": "active_trade",
        "snapshot": snapshot,
        "values": values,
        "trade": trade,
        "can_complete": bool(
            trade
            and any(
                leg is None or not leg.execution_complete
                for leg in (trade.facts.spot, trade.facts.futures)
            )
        ),
        "preview": preview,
        "error": error,
        "accounts": ACCOUNTS,
        "original": forecast_view(snapshot),
        "comparison": comparison_rows(snapshot, preview) if preview else (),
        "time_inputs": time_inputs,
        "utc_times": utc_times,
        "snapshot_stale": snapshot.expires_at is None or snapshot.expires_at <= datetime.now(UTC),
    }


async def active_trade(request: Request):
    repo = _repo(request)
    available = await repo.available()
    trade = await repo.get_unfinished() if available else None
    return _render(
        request,
        "active_trade.html",
        {
            "active": "active_trade",
            "registration_available": available,
            "registration_pending": UNAVAILABLE,
            "trade": trade,
            "saved_forecasts": await repo.recent_forecasts() if available and not trade else (),
            "events": await repo.events(trade.id) if trade else (),
            "original": forecast_view(trade.forecast) if trade else None,
            "held_hours": Decimal(str((datetime.now(UTC) - trade.opened_at).total_seconds())) / 3600
            if trade
            else None,
        },
    )


@router.post("/trade-calculations/{token}/save-forecast")
async def save_forecast(request: Request, token: UUID):
    from funding_terminal.web.routes import _calculator

    try:
        values = await _form(request)
        repo = _repo(request)
        await repo.require_available()
        calculator = _calculator(request)
        cached = calculator.results.get(token.hex)
        if (
            not cached
            or not cached.economics
            or values.get("input_signature") != cached.input_signature
        ):
            raise ValueError(
                "Исходный расчёт отсутствует или параметры изменились. Рассчитайте заново."
            )
        valid, reason = await calculator.validity(token.hex, cached.input_signature, for_copy=False)
        snapshot = ForecastSnapshot.from_calculation(
            cached.economics, warnings=() if valid else (reason,)
        )
        saved = await repo.save_forecast(snapshot)
        return RedirectResponse(f"/trade-forecasts/{saved.id}", status_code=303)
    except RegistrationUnavailable as exc:
        return _render(request, "registration_error.html", {"error": str(exc)}, 503)
    except (ValueError, DecimalException) as exc:
        return _render(request, "registration_error.html", {"error": str(exc)}, 400)
    except asyncpg.PostgresError:
        logger.exception("Forecast save failed")
        return _render(
            request, "registration_error.html", {"error": "Прогноз не сохранён: ошибка БД."}, 503
        )


@router.get("/trade-forecasts/{forecast_id}", response_class=HTMLResponse)
async def registration_form(request: Request, forecast_id: UUID):
    repo = _repo(request)
    if not await repo.available():
        return _render(request, "registration_error.html", {"error": UNAVAILABLE}, 503)
    snapshot = await repo.get_forecast(forecast_id)
    if not snapshot:
        raise HTTPException(404, "Сохранённый прогноз не найден.")
    existing = await repo.get_unfinished()
    if existing:
        return _render(
            request,
            "registration_error.html",
            {
                "error": (
                    "Уже есть незавершённая сделка. Параллельный учёт другой позиции недоступен."
                ),
            },
            409,
        )
    return _render(
        request, "trade_registration.html", _context(snapshot, registration_defaults(snapshot))
    )


@router.get("/active-trade/edit", response_class=HTMLResponse)
async def edit_trade(request: Request):
    trade = await _repo(request).get_unfinished()
    if not trade:
        return RedirectResponse("/active-trade", status_code=303)
    return _render(
        request,
        "trade_registration.html",
        _context(trade.forecast, registration_defaults(trade.forecast, trade), trade),
    )


@router.post("/trade-forecasts/{forecast_id}/preview", response_class=HTMLResponse)
async def preview_trade(request: Request, forecast_id: UUID):
    repo = _repo(request)
    if not await repo.available():
        return _render(request, "registration_error.html", {"error": UNAVAILABLE}, 503)
    snapshot = await repo.get_forecast(forecast_id)
    if not snapshot:
        raise HTTPException(
            404, "Прогноз отсутствует. Откройте сохранённый прогноз или калькулятор."
        )
    values, trade = {}, None
    try:
        values = await _form(request)
        if values.get("trade_id"):
            trade = await repo.get(int(values["trade_id"]))
            if not trade or trade.forecast.id != forecast_id or trade.status == "CLOSED":
                raise TradeConflict("Сделка недоступна для исправления.")
            if (
                values.get("correction_confirmed") != "1"
                or not values.get("correction_reason", "").strip()
            ):
                raise ValueError(
                    "Подтвердите исправление данных и укажите причину. "
                    "Изменение позиции не поддерживается."
                )
            if int(values.get("revision", "0")) != trade.revision:
                raise TradeConflict("Данные изменились в другом окне. Обновите форму.")
        elif await repo.get_unfinished():
            raise TradeConflict("Уже существует незавершённая сделка.")
        facts = parse_facts(values)
        change_kind: ChangeKind = TypeAdapter(ChangeKind).validate_python(
            values.get("change_kind", "CORRECTION")
        )
        if trade:
            validate_execution_change(trade.facts, facts, change_kind)
        analysis = await _service(request).analyse(snapshot, facts)
        preview = RegistrationPreview(
            uuid4(),
            snapshot,
            facts,
            analysis,
            trade.id if trade else None,
            trade.revision if trade else None,
            values.get("correction_reason", ""),
            change_kind,
        )
        cache = _previews(request)
        cache[preview.id] = preview
        while len(cache) > 64:
            cache.popitem(last=False)
        return _render(
            request, "trade_registration.html", _context(snapshot, values, trade, preview)
        )
    except (ValueError, DecimalException) as exc:
        return _render(
            request,
            "trade_registration.html",
            _context(snapshot, values, trade, error=str(exc)),
            409 if isinstance(exc, TradeConflict) else 400,
        )
    except asyncpg.PostgresError:
        logger.exception("Execution preview failed")
        return _render(
            request,
            "trade_registration.html",
            _context(
                snapshot,
                values,
                trade,
                error="Проверка не выполнена: ошибка БД. Сделка не сохранена.",
            ),
            503,
        )


@router.post("/trade-registration/{preview_id}/confirm")
async def confirm_trade(request: Request, preview_id: UUID):
    try:
        values = await _form(request)
        if values.get("facts_confirmed") != "1":
            raise ValueError("Подтвердите фактически исполненные параметры.")
        preview = _previews(request).get(preview_id)
        if not preview:
            raise ValueError(
                "Предпросмотр отсутствует после перезапуска или вытеснен. "
                "Повторите проверку факта из сохранённого прогноза."
            )
        await _repo(request).save(
            preview.snapshot,
            preview.facts,
            preview.analysis,
            request_id=preview.id,
            trade_id=preview.trade_id,
            expected_revision=preview.revision,
            correction_reason=preview.correction_reason,
            change_kind=preview.change_kind,
        )
        return RedirectResponse("/active-trade", status_code=303)
    except (ValueError, DecimalException) as exc:
        return _render(
            request,
            "registration_error.html",
            {"error": str(exc)},
            503
            if isinstance(exc, RegistrationUnavailable)
            else 409
            if isinstance(exc, TradeConflict)
            else 400,
        )
    except asyncpg.PostgresError:
        logger.exception("Execution transaction failed")
        return _render(
            request,
            "registration_error.html",
            {
                "error": (
                    "Сделка не сохранена: ошибка БД. "
                    "Повторите подтверждение; дубликат не создастся."
                ),
            },
            503,
        )
