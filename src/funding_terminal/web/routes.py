from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    BasisScenario,
    CandidateStatus,
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    FeeDeductionAsset,
    FundingScenario,
    MarketType,
    OpportunityStatus,
)
from funding_terminal.domain.errors import (
    FundingTerminalError,
    JobAlreadyRunningError,
    SettingsValidationError,
)
from funding_terminal.domain.funding import current_funding_quality
from funding_terminal.domain.funding_persistence import PositionContext
from funding_terminal.domain.models import TradingSettings
from funding_terminal.domain.routes import ExchangeCapitalAllocation, FeeSchedule
from funding_terminal.domain.stable_funding import ScannerFilters, rolling_funding, today_funding
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.candidate_repository import FundingCandidateRepository
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingSettlementObservationRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    RouteMarketSnapshotRepository,
)
from funding_terminal.repositories.opportunity_repository import OpportunityRepository
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.stable_funding_repository import StableFundingRepository
from funding_terminal.repositories.symbol_repository import SymbolRepository
from funding_terminal.services.exchange_service import RouteGenerationService
from funding_terminal.services.financial_settings_service import save_financial_settings
from funding_terminal.services.funding_candidate_service import FundingCandidateDiscoveryService
from funding_terminal.services.funding_persistence_service import FundingPersistenceService
from funding_terminal.services.funding_service import (
    FundingAnalyticsService,
    FundingCurrentService,
    FundingHistoryService,
    FundingReportService,
    FundingSyncService,
    MultiExchangeFundingSyncService,
)
from funding_terminal.services.hedge_sizing_service import (
    HedgeSizingComputation,
    HedgeSizingService,
)
from funding_terminal.services.market_service import (
    MarketDataService,
    MarketWorkflowService,
    OrderBookService,
    RouteMarketService,
    default_spot_budget,
)
from funding_terminal.services.opportunity_service import OpportunityRankingService
from funding_terminal.services.readiness_service import readiness_snapshot
from funding_terminal.services.route_feasibility_service import planning_feasibility_map
from funding_terminal.services.settings_service import SettingsService
from funding_terminal.services.settings_service import format_decimal as settings_format_decimal
from funding_terminal.services.stable_funding_service import StableFundingService
from funding_terminal.services.strategy_economics_service import StrategyEconomicsService
from funding_terminal.services.trade_calculator_service import SimpleTradeCalculator
from funding_terminal.services.universe_service import UniverseService
from funding_terminal.web.formatting import (
    format_days_display,
    format_decimal_display,
    format_percent_display,
    format_quantity_display,
    format_ratio_display,
    format_score,
    format_usdt_display,
    format_utc_display,
)
from funding_terminal.web.pagination import DEFAULT_PAGE_SIZE, build_pagination
from funding_terminal.web.stable_scanner import (
    REASONS_RU,
    SORTS,
    ScannerQuery,
    display_rows,
    parse_scanner_query,
)
from funding_terminal.web.trade_calculator import (
    FORM_FIELDS,
    STATUS_LABELS,
    calculator_options,
    copy_parameters,
    economics_form_defaults,
    input_signature,
    parse_economics_form,
    parse_trade_form,
)
from funding_terminal.web.trade_registration import router as registration_router

router = APIRouter()
router.include_router(registration_router)
APP_PROJECT_ROOT = str(Path(__file__).resolve().parents[3])
templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")


@dataclass(frozen=True, slots=True)
class WebServices:
    settings: Settings
    db: Database
    binance_client: BinancePublicClient
    exchange_registry: ExchangeAdapterRegistry | None
    symbols: SymbolRepository
    settings_repo: SettingsRepository


def _services(request: Request) -> WebServices:
    db = request.app.state.db
    return WebServices(
        settings=request.app.state.settings,
        db=db,
        binance_client=request.app.state.binance_client,
        exchange_registry=getattr(request.app.state, "exchange_registry", None),
        symbols=SymbolRepository(db),
        settings_repo=SettingsRepository(db),
    )


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _percent(value: Decimal) -> str:
    return format_decimal_display(value * Decimal("100"))


def _rate(value: Decimal | None) -> str:
    return format_percent_display(value)


def _ratio(value: Decimal | None) -> str:
    return format_ratio_display(value)


def _money(value: Decimal | None, quote_asset: str = "USDT") -> str:
    return format_usdt_display(value, quote_asset)


def _price(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format_quantity_display(value)


def _seconds(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{format_decimal_display(value)}s"


def _utc(value: datetime | None) -> str:
    return format_utc_display(value)


def _utc_seconds(value: datetime | None) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S") if value else "-"


def _exact(value: Decimal | None) -> str:
    if value is None:
        return "-"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _economics_money(value: Decimal | None) -> str:
    if value is None:
        return "-"
    if value != 0 and (value.copy_abs() < Decimal("0.00000001") or value.adjusted() > 18):
        return f"{value:.6E} USDT"
    return f"{_exact(value.quantize(Decimal('0.00000001')))} USDT"


def _economics_days(value: Decimal | None) -> str:
    if value is None:
        return "-"
    if value != 0 and (value.copy_abs() < Decimal("0.001") or value.adjusted() > 18):
        return f"{value:.3E}"
    return format_decimal_display(value)


def _streak_duration(count: int, interval_hours: Decimal | None) -> str:
    if count <= 0:
        return "0 событий"
    if interval_hours is None or interval_hours <= 0:
        return f"{count} событий"
    days = Decimal(count) * interval_hours / Decimal("24")
    return f"{count} событий (~{format_days_display(days)})"


def _enum_label(value: object) -> str:
    return str(getattr(value, "value", value))


def _status_ru(value: object) -> str:
    labels = {
        "ACTIVE": "Активен",
        "DISABLED": "Отключен",
        "MISSING_SPOT": "Нет spot",
        "MISSING_FUTURES": "Нет perpetual",
        "MATCHED": "Совпало",
        "REJECTED": "Отклонено",
        "AMBIGUOUS": "Неоднозначно",
        "STALE": "Устарело",
        "GOOD": "Хорошая",
        "PARTIAL": "Частичное",
        "INSUFFICIENT": "Недостаточно",
        "STABLE": "Стабильно",
        "IMPROVING": "Улучшается",
        "DETERIORATING": "Ухудшается",
        "UNKNOWN": "Неизвестно",
        "VALID": "Валидно",
        "INVALID": "Невалидно",
        "AVAILABLE": "Маршрут доступен",
        "CAPITAL_NOT_CONFIGURED": "Нет настроенного капитала",
        "FEE_NOT_CONFIGURED": "Комиссии не настроены",
        "MARKET_DATA_STALE": "Market data устарела",
        "READY_FOR_ANALYSIS": "Готово к анализу",
        "DISCOVERED": "Обнаружен",
        "FUNDING_ELIGIBLE": "Фандинг подходит",
        "DATA_UNAVAILABLE": "Данные недоступны или устарели",
        "HIGH": "Высокая",
        "MEDIUM": "Средняя",
        "LOW": "Низкая",
        "NO_AVAILABLE_ROUTE": "Нет доступного маршрута",
        "INSUFFICIENT_FUNDING_HISTORY": "Недостаточно истории фандинга",
        "MEAN_FUNDING_TOO_LOW": "Средний фандинг ниже порога",
        "MEDIAN_FUNDING_TOO_LOW": "Медианный фандинг ниже порога",
        "POSITIVE_RATIO_TOO_LOW": "Доля положительных выплат ниже порога",
        "STABILITY_TOO_LOW": "Стабильность ниже порога",
        "CURRENT_FUNDING_TOO_NEGATIVE": "Текущий фандинг слишком отрицательный",
        "POOR_DATA_QUALITY": "Низкое качество данных",
        "NO_ELIGIBLE_FUTURES_VENUE": "Нет подходящей фьючерсной площадки",
        "FEASIBLE": "Доступно",
        "LIMITED_BY_SPOT_CAPITAL": "Лимит spot капитала",
        "LIMITED_BY_FUTURES_MARGIN": "Лимит futures маржи",
        "LIMITED_BY_SPOT_LIQUIDITY": "Лимит spot ликвидности",
        "LIMITED_BY_FUTURES_LIQUIDITY": "Лимит futures ликвидности",
        "BELOW_MIN_NOTIONAL": "Ниже минимального нотионала",
        "HEDGE_MISMATCH_TOO_HIGH": "Высокое расхождение hedge",
        "INVALID_MARKET_DATA": "Невалидные market data",
        "NONE": "Нет",
        "SPOT_CAPITAL": "Спот капитал",
        "FUTURES_MARGIN": "Фьючерсная маржа",
        "MARKET/INSTRUMENT": "Рынок или инструмент",
        "POSITIVE": "Положительный",
        "MARGINAL": "Пограничный",
        "NEGATIVE": "Отрицательный",
        "UNAVAILABLE": "Недоступно",
        "STRONG": "Сильная возможность",
        "KEEP": "Держать",
        "WATCH": "Наблюдать",
        "EXIT_CANDIDATE": "Рассмотреть выход",
        "STRONG_POSITIVE": "Сильно положительный",
        "WEAK": "Слабый",
        "PERSISTENT_NEGATIVE": "Устойчиво отрицательный",
        "PENDING": "Ожидает",
        "CAPTURED": "Зафиксирован",
        "MISSED": "Не зафиксирован",
        "CONFIRMED": "Подтвержден",
        "NOT_FOUND": "Не найден",
        "FAILED": "Ошибка",
        "SPOT_CAPITAL_NOT_CONFIGURED": "Нет spot капитала",
        "FUTURES_CAPITAL_NOT_CONFIGURED": "Нет futures маржи",
        "FUNDING_NOT_ELIGIBLE": "Funding не прошёл фильтр",
        "INSTRUMENT_UNAVAILABLE": "Инструмент недоступен",
        "ORDER_BOOK_UNAVAILABLE": "Стакан недоступен",
        "SIZING_UNAVAILABLE": "Sizing недоступен",
        "ECONOMICS_UNAVAILABLE": "Экономика недоступна",
        "NEGATIVE_ECONOMICS": "Экономика отрицательная",
        "BREAK_EVEN_ABOVE_LIMIT": "Break-even выше лимита",
    }
    raw = _enum_label(value)
    return labels.get(raw, raw)


def _yes_no_ru(value: object) -> str:
    return "Да" if bool(value) else "Нет"


def _funding_scenario_ru(value: object) -> str:
    labels = {
        FundingScenario.BASE.value: "Базовый",
        FundingScenario.CONSERVATIVE.value: "Консервативный",
    }
    raw = _enum_label(value)
    return labels.get(raw, raw)


def _basis_scenario_ru(value: object) -> str:
    labels = {
        BasisScenario.CONVERGENCE.value: "Схождение",
        BasisScenario.UNCHANGED.value: "Без изменения",
        BasisScenario.ADVERSE.value: "Неблагоприятный",
    }
    raw = _enum_label(value)
    return labels.get(raw, raw)


def _reason_ru(value: object) -> str:
    labels = {
        "HEALTHY_POSITIVE_FUNDING": "Средний funding остается положительным",
        "HIGH_POSITIVE_PERSISTENCE": "Доля положительных выплат высокая",
        "FUNDING_DETERIORATING": "Funding ухудшается относительно среднесрочного окна",
        "LATEST_FUNDING_NEGATIVE": "Последняя выплата funding отрицательная",
        "MULTIPLE_NEGATIVE_EVENTS": "Несколько отрицательных выплат подряд",
        "PERSISTENT_NEGATIVE_FUNDING": "Funding устойчиво отрицательный",
        "LOW_POSITIVE_PERSISTENCE": "Доля положительных выплат ниже порога",
        "NEGATIVE_INCREMENTAL_HOLD_VALUE": "Ожидаемая экономика удержания слабая",
        "POSITIVE_INCREMENTAL_HOLD_VALUE": "Ожидаемая экономика удержания положительная",
        "INSUFFICIENT_HISTORY": "Недостаточно истории funding",
        "STALE_FUNDING_DATA": "История funding устарела",
        "SHORT_MEAN_POSITIVE": "Средний funding короткого окна положительный",
        "SHORT_MEAN_WEAK": "Средний funding короткого окна около нуля или ниже",
        "FALLING_BUT_POSITIVE": "Funding снижается, но остается положительным",
    }
    raw = _enum_label(value)
    return labels.get(raw, raw)


def _hours(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{format_decimal_display(value)} ч."


def _text_ru(value: object) -> str:
    labels = {
        "Funding uses entry futures notional as planning approximation.": (
            "Funding считается от входного futures notional как плановая оценка."
        ),
        "Exit fees use entry notional because exact exit prices are unknown.": (
            "Exit fees оцениваются от входного notional, потому что точные цены выхода неизвестны."
        ),
        "Entry VWAP already includes spread and slippage; slippage is not subtracted again.": (
            "Entry VWAP уже включает spread и slippage; slippage не вычитается повторно."
        ),
        "Insufficient funding history.": "Недостаточная история funding.",
        "Funding data is stale.": "Funding data устарела.",
        "Funding data is partial.": "Funding data частичная.",
        "Spot order book depth is lower than requested trade quote.": (
            "Глубина spot стакана ниже запрошенного quote-размера."
        ),
        "No futures margin remains after venue reserve and spot allocation.": (
            "После резерва площадки и spot allocation не остается futures margin."
        ),
        "Futures margin capacity is below the matching hedge requirement.": (
            "Доступная futures margin ниже требования для matching hedge."
        ),
        "Hedge mismatch is above configured tolerance.": (
            "Hedge mismatch выше настроенного допуска."
        ),
        "Spot size reduced to match Futures lot size.": (
            "Размер Spot уменьшен для согласования с шагом лота Futures."
        ),
        "Rounded Futures quantity exceeds executable order book depth.": (
            "Округлённый размер Futures превышает доступную глубину стакана."
        ),
        "Actual executable Futures notional exceeds margin capacity.": (
            "Для исполнимого размера Futures недостаточно доступной маржи."
        ),
        "Exact quantity pricing did not converge safely.": (
            "Не удалось согласовать цены и точные размеры обеих ног."
        ),
        "Instrument quantity step is unavailable or invalid.": (
            "Шаг количества инструмента отсутствует или некорректен."
        ),
        "Instrument minimum filter is invalid.": "Минимальный фильтр инструмента некорректен.",
        "Funding history is insufficient for a confident hold decision.": (
            "Истории funding недостаточно для уверенной оценки удержания."
        ),
        "Funding history is stale; decision is downgraded to WATCH.": (
            "История funding устарела; статус понижен до наблюдения."
        ),
        "Position opened_at is unavailable; funding since entry is estimated as 0.": (
            "Время входа позиции не задано; расчетный funding с момента входа принят за 0."
        ),
        "Position opened_at is not before evaluation time.": (
            "Время входа позиции не раньше времени оценки."
        ),
        "Spot exit depth is lower than position quantity.": (
            "Глубина spot стакана ниже размера позиции для выхода."
        ),
        "Futures exit depth is lower than position quantity.": (
            "Глубина futures стакана ниже размера позиции для выхода."
        ),
    }
    raw = str(value)
    return labels.get(raw, raw)


def _rejection_fact(candidate: object, settings: TradingSettings) -> str:
    reason = _enum_label(getattr(candidate, "rejection_reason", ""))
    if reason == "NO_AVAILABLE_ROUTE":
        return f"{getattr(candidate, 'available_routes_count', 0)} маршрутов"
    if reason == "INSUFFICIENT_FUNDING_HISTORY":
        return f"{getattr(candidate, 'funding_event_count', 0)} выплат"
    if reason == "MEAN_FUNDING_TOO_LOW":
        return _rate(getattr(candidate, "mean_funding_rate", None))
    if reason == "MEDIAN_FUNDING_TOO_LOW":
        return _rate(getattr(candidate, "median_funding_rate", None))
    if reason == "POSITIVE_RATIO_TOO_LOW":
        return _ratio(getattr(candidate, "positive_ratio", None))
    if reason == "STABILITY_TOO_LOW":
        return format_score(getattr(candidate, "stability_score", None))
    if reason == "CURRENT_FUNDING_TOO_NEGATIVE":
        return _rate(getattr(candidate, "current_funding_rate", None))
    if reason == "POOR_DATA_QUALITY":
        return _status_ru(getattr(candidate, "reliability", "UNKNOWN"))
    if reason == "NO_ELIGIBLE_FUTURES_VENUE":
        return _status_ru(getattr(candidate, "status", "REJECTED"))
    return "-"


def _rejection_requirement(candidate: object, settings: TradingSettings) -> str:
    reason = _enum_label(getattr(candidate, "rejection_reason", ""))
    if reason == "NO_AVAILABLE_ROUTE":
        return "минимум 1 Spot->Perp маршрут"
    if reason == "INSUFFICIENT_FUNDING_HISTORY":
        return f"минимум {settings.candidate_min_funding_events} выплат"
    if reason == "MEAN_FUNDING_TOO_LOW":
        return f"средний funding >= {_rate(settings.candidate_min_mean_funding_rate)}"
    if reason == "MEDIAN_FUNDING_TOO_LOW":
        return f"медиана funding >= {_rate(settings.candidate_min_median_funding_rate)}"
    if reason == "POSITIVE_RATIO_TOO_LOW":
        return f"положительных >= {_ratio(settings.candidate_min_positive_ratio)}"
    if reason == "STABILITY_TOO_LOW":
        return f"стабильность >= {format_score(settings.candidate_min_stability_score)}"
    if reason == "CURRENT_FUNDING_TOO_NEGATIVE":
        return f"текущий funding >= {_rate(settings.candidate_max_current_negative_rate)}"
    if reason == "POOR_DATA_QUALITY":
        return "хорошее качество данных"
    if reason == "NO_ELIGIBLE_FUTURES_VENUE":
        return "подходящая futures venue"
    return "см. настройки отбора"


templates.env.filters["percent"] = _percent
templates.env.filters["decimal"] = format_decimal_display
templates.env.filters["rate"] = _rate
templates.env.filters["ratio"] = _ratio
templates.env.filters["money"] = _money
templates.env.filters["price"] = _price
templates.env.filters["score"] = format_score
templates.env.filters["quantity"] = format_quantity_display
templates.env.filters["days"] = format_days_display
templates.env.filters["seconds"] = _seconds
templates.env.filters["utc"] = _utc
templates.env.filters["utc_seconds"] = _utc_seconds
templates.env.filters["exact"] = _exact
templates.env.filters["econ_money"] = _economics_money
templates.env.filters["econ_days"] = _economics_days
templates.env.filters["streak"] = _streak_duration
templates.env.filters["status_ru"] = _status_ru
templates.env.filters["yes_no_ru"] = _yes_no_ru
templates.env.filters["funding_scenario_ru"] = _funding_scenario_ru
templates.env.filters["basis_scenario_ru"] = _basis_scenario_ru
templates.env.filters["reason_ru"] = _reason_ru
templates.env.filters["hours"] = _hours
templates.env.filters["text_ru"] = _text_ru
templates.env.filters["rejection_fact"] = _rejection_fact
templates.env.filters["rejection_requirement"] = _rejection_requirement


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    services = _services(request)
    trading_settings = await services.settings_repo.get()
    stats = await services.symbols.dashboard_stats(trading_settings)
    multi_stats = await ExchangeInstrumentRepository(services.db).dashboard_stats()
    candidate_summary = await _candidate_repo(services).status_summary()
    observer_summary = await FundingSettlementObservationRepository(services.db).summary(
        tracked_instruments=(
            multi_stats.binance_funding_instruments + multi_stats.bybit_funding_instruments
        )
    )
    opportunity_repo = _opportunity_repo(services)
    top_opportunities = await opportunity_repo.top_current(
        limit=5,
        stale_seconds=services.settings.opportunity_stale_seconds,
    )
    last_opportunity_run = await opportunity_repo.last_run()
    database_ok, spot_ok, futures_ok = await asyncio.gather(
        services.db.health_check(),
        services.binance_client.check_spot(),
        services.binance_client.check_futures(),
    )
    bybit_ok = await _bybit_health(services)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "active": "dashboard",
            "stats": stats,
            "multi_stats": multi_stats,
            "candidate_summary": candidate_summary,
            "observer_summary": observer_summary,
            "top_opportunities": top_opportunities,
            "last_opportunity_run": last_opportunity_run,
            "database_status": _status(database_ok),
            "spot_status": _status(spot_ok),
            "futures_status": _status(futures_ok),
            "bybit_status": _status(bybit_ok) if bybit_ok is not None else "unknown",
        },
    )


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    services = _services(request)
    database_ok, spot_ok, futures_ok = await asyncio.gather(
        services.db.health_check(),
        services.binance_client.check_spot(),
        services.binance_client.check_futures(),
    )
    bybit_ok = await _bybit_health(services)
    overall = (
        "ok"
        if database_ok and spot_ok and futures_ok and (bybit_ok is None or bybit_ok)
        else "degraded"
    )
    return JSONResponse(
        {
            "status": overall,
            "database": _status(database_ok),
            "binance_spot": _status(spot_ok),
            "binance_futures": _status(futures_ok),
            "bybit": _status(bybit_ok) if bybit_ok is not None else "unknown",
            "tiger": "broker_not_health_dependency",
        }
    )


@router.get("/live")
async def liveness() -> JSONResponse:
    return JSONResponse({
        "status": "ok", "application": "funding-arbitrage-terminal",
        "pid": os.getpid(), "project_root": APP_PROJECT_ROOT,
    })


@router.get("/ready")
async def readiness(request: Request) -> JSONResponse:
    services = _services(request)
    snapshot = await readiness_snapshot(services.db, services.settings)
    return JSONResponse(
        jsonable_encoder(snapshot), status_code=200 if snapshot["status"] == "ok" else 503
    )


@router.get("/symbols", response_class=HTMLResponse)
async def symbols_page(
    request: Request,
    search: str = "",
    filter_name: str = Query("eligible", alias="filter"),
    show_rejected: str = "",
    sort: str = "score",
    direction: str = "desc",
    page: int = 1,
) -> HTMLResponse:
    services = _services(request)
    settings = await services.settings_repo.get()
    if _checkbox(show_rejected):
        filter_name = "rejected"
    candidate_repo = _candidate_repo(services)
    statuses, show_all = _candidate_filter(filter_name)
    total = await candidate_repo.count_candidates(
        show_rejected=show_all,
        statuses=statuses,
        search=search,
    )
    pagination = build_pagination(
        page=page,
        total_items=total,
        query={
            "search": search,
            "filter": filter_name,
            "sort": sort,
            "direction": direction,
            "show_rejected": "1" if filter_name == "rejected" else "",
        },
    )
    candidates = await _candidate_rows(
        services,
        search=search,
        filter_name=filter_name,
        sort=sort,
        direction=direction,
        offset=pagination.offset,
        limit=pagination.page_size,
    )
    context = {
        "active": "symbols",
        "candidates": candidates,
        "candidate_summary": await _candidate_repo(services).status_summary(),
        "settings": settings,
        "quote_asset": settings.quote_asset,
        "search": search,
        "filter_name": filter_name,
        "sort": sort,
        "direction": direction,
        "pagination": pagination,
        "page_size": DEFAULT_PAGE_SIZE,
        "message": None,
        "error": None,
    }
    template = "partials/symbol_table.html" if _is_htmx(request) else "symbols.html"
    return templates.TemplateResponse(request, template, context)


def _scanner(request: Request) -> StableFundingService:
    if not hasattr(request.app.state, "stable_funding_scanner"):
        services = _services(request)
        request.app.state.stable_funding_scanner = StableFundingService(
            StableFundingRepository(services.db), services.settings,
        )
    return request.app.state.stable_funding_scanner


def _scanner_query(request: Request) -> ScannerQuery:
    try:
        return parse_scanner_query(request.query_params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _coins_context(request: Request) -> dict[str, object]:
    services = _services(request)
    query = _scanner_query(request)
    result = await _scanner(request).scan(query.filters)
    rows = display_rows(result.rows, query, now=result.as_of)
    snapshot = await readiness_snapshot(services.db, services.settings)
    refresh = await StableFundingRepository(services.db).refresh_state()
    return {
        "active": "coins", "rows": rows, "result": result, "query": query,
        "sorts": SORTS, "reasons_ru": REASONS_RU,
        "collector": snapshot.get("collector", "unknown"),
        "last_update": refresh.get("last_success_at"), "refresh": refresh,
        "collector_degraded": snapshot.get("status") != "ok",
        "search": query.search, "sort": query.sort, "direction": query.direction,
        "rank": {item.instrument_id: index + 1 for index, item in enumerate(result.rows)},
        "rolling": {item.instrument_id: rolling_funding(item.history, now=result.as_of)
                    for item in rows},
    }


@router.get("/", response_class=HTMLResponse)
@router.get("/coins", response_class=HTMLResponse)
async def coins_page(request: Request) -> HTMLResponse:
    context = await _coins_context(request)
    template = "partials/coins_content.html" if _is_htmx(request) else "coins.html"
    return templates.TemplateResponse(request, template, context)


@router.post("/coins/refresh", response_class=HTMLResponse)
async def refresh_coins(request: Request) -> Response:
    query = _scanner_query(request)
    state = await StableFundingRepository(_services(request).db).request_refresh()
    if not _is_htmx(request):
        return RedirectResponse(f"/?{query.encoded}", status_code=303)
    return templates.TemplateResponse(request, "partials/funding_refresh_status.html", {
        "refresh": state, "query": query,
    })


@router.get("/coins/refresh-status", response_class=HTMLResponse)
async def coins_refresh_status(request: Request) -> HTMLResponse:
    query = _scanner_query(request)
    state = await StableFundingRepository(_services(request).db).refresh_state()
    headers = ({"HX-Trigger": "funding-refreshed"}
               if state["status"] in {"COMPLETED", "PARTIAL"} else {})
    return templates.TemplateResponse(request, "partials/funding_refresh_status.html", {
        "refresh": state, "query": query,
    }, headers=headers)


async def _coin_context(
    request: Request, base_asset: str, spot_exchange: str = "", futures_exchange: str = "",
    futures_instrument_id: int | None = None,
    form_values: dict[str, str] | None = None,
) -> dict[str, object]:
    services = _services(request)
    asset = base_asset.strip().upper()
    canonical = await services.symbols.list_canonical_assets((asset,))
    if not canonical:
        raise HTTPException(status_code=404, detail="Монета не найдена.")
    routes = await StrategyRouteRepository(services.db).list_routes(
        base_asset=asset, eligible_only=True,
    )
    requested_spot = _parse_exchange(exchange_value=spot_exchange)
    requested_futures = _parse_exchange(exchange_value=futures_exchange)
    if ((spot_exchange and requested_spot is None)
        or (futures_exchange and requested_futures is None)):
        raise HTTPException(status_code=400, detail="Биржа не поддерживается.")
    scanner_data = await _scanner(request).scan(ScannerFilters())
    stable_venues = tuple(item for item in scanner_data.venues if item.base_asset == asset)
    if futures_instrument_id is not None:
        preferred = next(
            (item for item in stable_venues if item.instrument_id == futures_instrument_id
             and (requested_futures is None or item.exchange == requested_futures)),
            None,
        )
        if preferred is None:
            raise HTTPException(status_code=404, detail="Futures инструмент недоступен для монеты.")
        requested_futures = preferred.exchange
    matching = tuple(
        route for route in routes
        if (requested_spot is None or route.spot_exchange == requested_spot)
        and (requested_futures is None or route.futures_exchange == requested_futures)
        and (futures_instrument_id is None
             or route.futures_instrument_id == futures_instrument_id)
    )
    selected = (next((route for route in matching if route.spot_exchange == route.futures_exchange),
                     matching[0]) if matching and requested_spot is None
                else matching[0] if matching else None)
    selected_spot = requested_spot or (selected.spot_exchange if selected else None)
    default_futures = (
        selected.futures_exchange if selected else
        stable_venues[0].exchange if stable_venues else None
    )
    selected_futures = requested_futures or default_futures
    selected_id = (futures_instrument_id or (selected.futures_instrument_id if selected else None))
    funding = next(
        (item for item in stable_venues if item.exchange == selected_futures
         and (selected_id is None or item.instrument_id == selected_id)), None,
    )
    funding_quality = current_funding_quality(
        funding.current if funding else None, now=scanner_data.as_of,
        stale_seconds=services.settings.current_funding_stale_seconds,
    )
    events = (
        await FundingEventRepository(services.db).list_events(
            canonical[0][0], futures_instrument_id=funding.instrument_id,
            limit=8, descending=True,
        ) if funding is not None else ()
    )
    schedules = await FeeScheduleRepository(services.db).list_schedules()
    settings = await services.settings_repo.get()
    context: dict[str, object] = {
        "active": "coins", "asset": asset, "routes": routes, "selected": selected,
        "spot_exchanges": tuple(dict.fromkeys(route.spot_exchange for route in routes)),
        "futures_exchanges": tuple(dict.fromkeys(item.exchange for item in stable_venues)),
        "selected_spot": selected_spot, "selected_futures": selected_futures,
        "funding": funding, "events": events, "settings": settings,
        "funding_current_quality": funding_quality,
        "funding_current_good": funding_quality.value == "GOOD",
        "stable_venues": stable_venues,
        "venue_current_good": {
            item.instrument_id: current_funding_quality(
                item.current, now=scanner_data.as_of,
                stale_seconds=services.settings.current_funding_stale_seconds,
            ).value == "GOOD" for item in stable_venues
        },
        "today": {item.instrument_id: today_funding(item.history, now=scanner_data.as_of)
                  for item in stable_venues},
        "spot_fee": _fee_schedule(
            schedules, selected.spot_exchange, MarketType.SPOT,
            execution_broker=selected.execution_broker,
        ) if selected else None,
        "futures_fee": _fee_schedule(
            schedules, selected.futures_exchange, MarketType.PERPETUAL,
            execution_broker=selected.execution_broker,
        ) if selected else None,
    }
    context.update(await calculator_options(
        services.db, services.settings, routes,
        funding.instrument_id if funding else selected_id, selected_spot, schedules,
    ))
    if form_values is not None:
        values = context["calculator_values"]
        if isinstance(values, dict):
            values.update({key: form_values[key] for key in FORM_FIELDS if key in form_values})
    return context


@router.get("/coins/{base_asset}", response_class=HTMLResponse)
async def coin_page(
    request: Request, base_asset: str, spot_exchange: str = "", futures_exchange: str = "",
    futures_instrument_id: int | None = Query(default=None, gt=0),
) -> HTMLResponse:
    context = await _coin_context(request, base_asset, spot_exchange, futures_exchange,
                                  futures_instrument_id)
    return templates.TemplateResponse(request, "coin.html", context)


def _calculator(request: Request) -> SimpleTradeCalculator:
    if not hasattr(request.app.state, "simple_trade_calculator"):
        services = _services(request)
        if services.exchange_registry is None:
            raise FundingTerminalError("Клиенты рыночных данных недоступны.")
        request.app.state.simple_trade_calculator = SimpleTradeCalculator(
            services.db, services.exchange_registry, services.settings, _scanner(request),
        )
    return request.app.state.simple_trade_calculator


@router.get("/coins/{base_asset}/calculator-selection", response_class=HTMLResponse)
async def calculator_selection(
    request: Request, base_asset: str, futures_instrument_id: int = Query(gt=0),
    spot_exchange: str = "",
) -> HTMLResponse:
    context = await _coin_context(request, base_asset, spot_exchange=spot_exchange,
                                  futures_instrument_id=futures_instrument_id)
    return templates.TemplateResponse(request, "partials/calculator_selection.html", context,
                                       headers={"Cache-Control": "no-store"})


@router.post("/coins/{base_asset}/calculate", response_class=HTMLResponse)
async def calculate_simple_trade(request: Request, base_asset: str) -> HTMLResponse:
    asset = base_asset.strip().upper()
    form = await request.form()
    values = {**economics_form_defaults(_services(request).settings),
              **{str(key): str(value) for key, value in form.items()}}
    signature = input_signature(values)
    comparisons = values.get("action") == "compare"
    context: dict[str, object] = {
        "active": "coins", "asset": asset, "calculations": (), "calculation_error": None,
        "calculation_signature": signature, "calculation_comparison": comparisons,
        "calculator_status_labels": STATUS_LABELS, "copy_values": {},
        "economic_calculations": {},
        "calculation_server_time": datetime.now(UTC).isoformat(),
    }
    status = 200
    parameters = None
    try:
        if len(asset) > 64 or not await _services(request).symbols.list_canonical_assets((asset,)):
            raise HTTPException(status_code=404, detail="Монета не найдена.")
        parameters = parse_trade_form(values)
        economics_parameters = parse_economics_form(values)
        service = _calculator(request)
        results = await service.calculate(asset, parameters, compare=comparisons)
        economics = {result.token: StrategyEconomicsService.calculate_prepared_trade(
            result, economics_parameters,
            current_stale_seconds=_services(request).settings.current_funding_stale_seconds,
            marginal_net_return_rate=_services(request).settings.marginal_net_return_rate,
        ) for result in results}
        for result in results:
            service.remember(result, signature, economics=economics[result.token])
        context["calculations"] = results
        context["economic_calculations"] = economics
        expiries = [result.expires_at for result in results
                    if result.expires_at is not None and economics[result.token].costs is not None]
        context["calculation_expires_at"] = min(expiries).isoformat() if expiries else ""
        context["copy_values"] = {result.token: copy_parameters(result)
            for result in results if economics[result.token].instruction_ready}
        context["calculation_server_time"] = datetime.now(UTC).isoformat()
    except JobAlreadyRunningError:
        status, context["calculation_error"] = 409, "Расчёт этой монеты уже выполняется."
    except (ValueError, DecimalException):
        status = 400
        context["calculation_error"] = (
            "Параметры сделки невалидны. Проверьте бюджет, резерв, плечо и комиссии."
        )
    except FundingTerminalError as exc:
        status, context["calculation_error"] = 503, str(exc)
    if _is_htmx(request):
        return templates.TemplateResponse(
            request, "partials/trade_result.html", context,
            status_code=status, headers={"Cache-Control": "no-store"},
        )
    if parameters is not None:
        page = await _coin_context(request, asset, spot_exchange=parameters.spot_exchange.value,
                                    futures_instrument_id=parameters.futures_instrument_id,
                                    form_values=values)
        page.update(context)
        return templates.TemplateResponse(request, "coin.html", page, status_code=status,
                                           headers={"Cache-Control": "no-store"})
    return templates.TemplateResponse(request, "calculation_error.html", context,
                                       status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/trade-calculations/{token}/validate")
async def validate_simple_calculation(request: Request, token: str) -> JSONResponse:
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"valid": False, "reason": "Некорректный запрос проверки."},
                            status_code=400, headers={"Cache-Control": "no-store"})
    signature = payload.get("input_signature") if isinstance(payload, dict) else None
    if not isinstance(signature, str) or len(signature) > 8192:
        return JSONResponse(
            {"valid": False, "reason": "Параметры расчёта невалидны."}, status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    try:
        for_copy = payload.get("for_copy", True)
        if not isinstance(for_copy, bool):
            raise ValueError("Invalid validation purpose")
        valid, reason = await _calculator(request).validity(token, signature, for_copy=for_copy)
    except ValueError:
        return JSONResponse(
            {"valid": False, "reason": "Неверные параметры проверки."}, status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    except FundingTerminalError:
        valid, reason = False, "Актуальность расчёта не подтверждена. Рассчитайте заново."
    return JSONResponse({"valid": valid, "reason": reason}, headers={"Cache-Control": "no-store"})


@router.get("/active-trade", response_class=HTMLResponse)
async def active_trade_page(request: Request) -> HTMLResponse:
    from funding_terminal.web.trade_registration import active_trade
    return await active_trade(request)


@router.get("/trade-history", response_class=HTMLResponse)
async def trade_history_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "trade_history.html", {"active": "trade_history"})


@router.get("/funding", response_class=HTMLResponse)
async def funding_page(
    request: Request,
    sort: str = "stability",
    direction: str = "desc",
    exchange: str = "",
    page: int = 1,
    observations_page: int = 1,
) -> HTMLResponse:
    context = await _funding_context(
        request,
        sort=sort,
        direction=direction,
        exchange=exchange,
        page=page,
        observations_page=observations_page,
    )
    return templates.TemplateResponse(request, "funding.html", context)


@router.post("/funding/refresh", response_class=HTMLResponse)
async def refresh_funding(request: Request) -> Response:
    result = None
    error = None
    try:
        result = await _funding_sync_service(request).sync_funding_universe(days=30)
    except FundingTerminalError as exc:
        error = str(exc)
    if not _is_htmx(request):
        return RedirectResponse("/funding", status_code=303)
    context = await _funding_context(request, result=result, error=error)
    return templates.TemplateResponse(request, "partials/funding_content.html", context)


@router.get("/funding/{base_asset}", response_class=HTMLResponse)
async def funding_detail(
    request: Request,
    base_asset: str,
    events_page: int = 1,
    observations_page: int = 1,
) -> HTMLResponse:
    services = _services(request)
    sync_repo = FundingSyncRepository(services.db)
    exchange = _parse_exchange(exchange_value=request.query_params.get("exchange", ""))
    symbol = await sync_repo.get_symbol(base_asset, exchange=exchange)
    if symbol is None:
        raise HTTPException(status_code=404, detail=f"{base_asset.upper()} не найден.")
    settings = await services.settings_repo.get()
    statistics_repo = FundingStatisticsRepository(services.db)
    event_repo = FundingEventRepository(services.db)
    current_repo = FundingCurrentRepository(services.db)
    observation_repo = FundingSettlementObservationRepository(services.db)
    current = await current_repo.get(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )
    statistics = await statistics_repo.list_by_symbol(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )
    history_start = datetime.now(UTC) - timedelta(days=30)
    total_events = await event_repo.count_events(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
        start_at=history_start,
    )
    events_pagination = build_pagination(
        page=events_page,
        total_items=total_events,
        query={
            "exchange": symbol.exchange.value,
            "observations_page": str(observations_page),
        },
        page_param="events_page",
    )
    events = await event_repo.list_events(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
        start_at=history_start,
        limit=events_pagination.page_size,
        offset=events_pagination.offset,
        descending=True,
    )
    routes = await StrategyRouteRepository(services.db).list_routes(base_asset=base_asset)
    total_observations = await observation_repo.count_recent(
        futures_instrument_id=symbol.futures_instrument_id,
    )
    observations_pagination = build_pagination(
        page=observations_page,
        total_items=total_observations,
        query={
            "exchange": symbol.exchange.value,
            "events_page": str(events_page),
        },
        page_param="observations_page",
    )
    observations = await observation_repo.list_recent(
        limit=observations_pagination.page_size,
        offset=observations_pagination.offset,
        futures_instrument_id=symbol.futures_instrument_id,
    )
    chart_events = await event_repo.list_events(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
        start_at=history_start,
        limit=90,
        descending=False,
    )
    stats_by_window = {item.window_days: item for item in statistics}
    return templates.TemplateResponse(
        request,
        "funding_detail.html",
        {
            "active": "funding",
            "symbol": symbol,
            "settings": settings,
            "current": current,
            "stats_by_window": stats_by_window,
            "events": events,
            "events_pagination": events_pagination,
            "observations": observations,
            "observations_pagination": observations_pagination,
            "history_chart": _history_chart_points(chart_events),
            "routes": routes,
            "quote_asset": settings.quote_asset,
            "page_size": DEFAULT_PAGE_SIZE,
            "message": None,
            "error": None,
        },
    )


@router.post("/funding/{base_asset}/refresh", response_class=HTMLResponse)
async def refresh_symbol_funding(request: Request, base_asset: str) -> Response:
    exchange = _parse_exchange(exchange_value=request.query_params.get("exchange", ""))
    try:
        await _funding_sync_service(request).sync_funding_universe(
            days=30,
            symbols=(base_asset,),
            exchanges=(exchange,) if exchange else None,
        )
    except FundingTerminalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    suffix = f"?exchange={exchange.value}" if exchange else ""
    return RedirectResponse(f"/funding/{base_asset.upper()}{suffix}", status_code=303)


@router.post("/symbols/{base_asset}/enable", response_class=HTMLResponse)
async def enable_symbol(request: Request, base_asset: str) -> Response:
    return await _toggle_symbol(request, base_asset, enabled=True)


@router.post("/symbols/{base_asset}/disable", response_class=HTMLResponse)
async def disable_symbol(request: Request, base_asset: str) -> Response:
    return await _toggle_symbol(request, base_asset, enabled=False)


@router.post("/symbols/{base_asset}/refresh", response_class=HTMLResponse)
async def refresh_symbol(request: Request, base_asset: str) -> Response:
    services = _services(request)
    message = None
    error = None
    try:
        await UniverseService(services.symbols, services.binance_client).refresh_symbol(base_asset)
        message = f"{base_asset.upper()} обновлен."
    except FundingTerminalError as exc:
        error = str(exc)
    if not _is_htmx(request):
        return RedirectResponse("/symbols", status_code=303)
    return await _symbols_partial(request, message=message, error=error)


@router.post("/symbols/refresh-all", response_class=HTMLResponse)
async def refresh_all_symbols(request: Request) -> Response:
    services = _services(request)
    message = None
    error = None
    try:
        entries = await UniverseService(
            services.symbols,
            services.binance_client,
        ).refresh_universe()
        message = f"Обновлено символов: {len(entries)}."
    except FundingTerminalError as exc:
        error = str(exc)
    if not _is_htmx(request):
        return RedirectResponse("/symbols", status_code=303)
    return await _symbols_partial(request, message=message, error=error)


@router.post("/symbols/refresh-candidates", response_class=HTMLResponse)
async def refresh_candidates(request: Request) -> Response:
    services = _services(request)
    message = None
    error = None
    try:
        if services.exchange_registry is None:
            raise FundingTerminalError("Exchange registry недоступен.")
        result = await _candidate_discovery_service(services).refresh()
        message = (
            "Кандидаты обновлены. "
            f"Активов: {result.total_canonical_assets}, "
            f"с маршрутами: {result.assets_with_routes}, "
            f"подходящих: {result.eligible_assets}, "
            f"готовых к анализу: {result.ready_for_analysis}, "
            f"ошибок API: {len(result.metadata_errors) + len(result.funding_errors)}."
        )
    except FundingTerminalError as exc:
        error = str(exc)
    except RuntimeError as exc:
        error = str(exc)
    if not _is_htmx(request):
        return RedirectResponse("/symbols", status_code=303)
    return await _symbols_partial(request, message=message, error=error)


@router.get("/routes", response_class=HTMLResponse)
async def routes_page(
    request: Request,
    symbol: str = "",
    spot_exchange: str = "",
    futures_exchange: str = "",
    status: str = "",
    min_score: str = "",
    min_return: str = "",
    sort: str = "score",
    direction: str = "desc",
    page: int = 1,
    opportunity_message: str = "",
) -> HTMLResponse:
    context = await _routes_context(
        request,
        symbol=symbol,
        spot_exchange=spot_exchange,
        futures_exchange=futures_exchange,
        status=status,
        min_score=min_score,
        min_return=min_return,
        sort=sort,
        direction=direction,
        page=page,
        message=opportunity_message or None,
    )
    return templates.TemplateResponse(
        request,
        "routes.html",
        context,
    )


async def _routes_context(
    request: Request,
    *,
    symbol: str,
    spot_exchange: str,
    futures_exchange: str,
    status: str,
    min_score: str,
    min_return: str,
    sort: str,
    direction: str,
    page: int,
    message: str | None = None,
    error: str | None = None,
) -> dict[str, object]:
    services = _services(request)
    parsed_spot = _parse_exchange(exchange_value=spot_exchange)
    parsed_futures = _parse_exchange(exchange_value=futures_exchange)
    parsed_status = _parse_opportunity_status(status)
    parsed_min_score = _parse_optional_decimal(min_score)
    parsed_min_return = _parse_optional_percent(min_return)
    opportunity_repo = _opportunity_repo(services)
    total_routes = await opportunity_repo.count_results(
        asset=symbol or None,
        status=parsed_status,
        spot_exchange=parsed_spot,
        futures_exchange=parsed_futures,
        min_score=parsed_min_score,
        min_return=parsed_min_return,
    )
    pagination = build_pagination(
        page=page,
        total_items=total_routes,
        query={
            "symbol": symbol,
            "spot_exchange": spot_exchange,
            "futures_exchange": futures_exchange,
            "status": status,
            "min_score": min_score,
            "min_return": min_return,
            "sort": sort,
            "direction": direction,
        },
    )
    opportunities = await opportunity_repo.list_results(
        asset=symbol or None,
        status=parsed_status,
        spot_exchange=parsed_spot,
        futures_exchange=parsed_futures,
        min_score=parsed_min_score,
        min_return=parsed_min_return,
        sort=sort,
        direction=direction,
        limit=pagination.page_size,
        offset=pagination.offset,
    )
    last_run = await opportunity_repo.last_run()
    return {
        "active": "routes",
        "opportunities": opportunities,
        "last_opportunity_run": last_run,
        "opportunity_stale_seconds": services.settings.opportunity_stale_seconds,
        "opportunity_stale_after": datetime.now(UTC)
        - timedelta(seconds=services.settings.opportunity_stale_seconds),
        "pagination": pagination,
        "page_size": DEFAULT_PAGE_SIZE,
        "sort": sort,
        "direction": direction,
        "symbol": symbol,
        "spot_exchange": spot_exchange,
        "futures_exchange": futures_exchange,
        "status": status,
        "min_score": min_score,
        "min_return": min_return,
        "message": message,
        "error": error,
    }


@router.post("/routes/refresh", response_class=HTMLResponse)
async def refresh_routes(request: Request) -> Response:
    services = _services(request)
    message = None
    error = None
    try:
        result = await RouteGenerationService(
            ExchangeInstrumentRepository(services.db),
            StrategyRouteRepository(services.db),
        ).generate_routes()
        message = f"Сгенерировано подходящих маршрутов: {result.eligible_routes}."
    except FundingTerminalError as exc:
        error = str(exc)
    if not _is_htmx(request):
        return RedirectResponse("/routes", status_code=303)
    return templates.TemplateResponse(
        request,
        "routes.html",
        await _routes_context(
            request,
            symbol="",
            spot_exchange="",
            futures_exchange="",
            status="",
            min_score="",
            min_return="",
            sort="score",
            direction="desc",
            page=1,
            message=message,
            error=error,
        ),
    )


@router.post("/routes/refresh-opportunities", response_class=HTMLResponse)
async def refresh_opportunities(request: Request) -> Response:
    services = _services(request)
    if services.exchange_registry is None:
        raise HTTPException(status_code=503, detail="Exchange registry недоступен.")
    try:
        result = await _opportunity_service(services).refresh()
    except FundingTerminalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    message = (
        "Возможности обновлены. "
        f"Кандидатов: {result.candidates_scanned}, "
        f"маршрутов: {result.routes_considered}, "
        f"проанализировано: {result.routes_analyzed}, "
        f"положительных: {result.opportunities_positive}, "
        f"недоступных: {result.unavailable}, "
        f"ошибок: {result.error_count}, "
        f"время: {format_decimal_display(result.duration_seconds, 2)} сек."
    )
    if not _is_htmx(request):
        return RedirectResponse(
            "/routes?" + urlencode({"opportunity_message": message}),
            status_code=303,
        )
    return templates.TemplateResponse(
        request,
        "routes.html",
        await _routes_context(
            request,
            symbol="",
            spot_exchange="",
            futures_exchange="",
            status="",
            min_score="",
            min_return="",
            sort="score",
            direction="desc",
            page=1,
            message=message,
        ),
    )


@router.post("/routes/refresh-market", response_class=HTMLResponse)
async def refresh_route_market(request: Request) -> Response:
    services = _services(request)
    if services.exchange_registry is None:
        raise HTTPException(status_code=503, detail="Exchange registry недоступен.")
    try:
        await MarketWorkflowService(
            MarketDataService(
                services.exchange_registry,
                ExchangeInstrumentRepository(services.db),
                MarketQuoteRepository(services.db),
            ),
            RouteMarketService(
                StrategyRouteRepository(services.db),
                MarketQuoteRepository(services.db),
                RouteMarketSnapshotRepository(services.db),
                services.settings,
            ),
        ).sync_and_rebuild()
    except FundingTerminalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse("/routes", status_code=303)


async def _route_detail_response(
    request: Request,
    route_id: int,
    *,
    analysis: object | None = None,
    sizing: object | None = None,
    economics: object | None = None,
    spot_budget: str | None = None,
    leverage: str | None = None,
    execution_mode: str | None = None,
    fee_deduction_asset: str | None = None,
    holding_days: str = "7",
    custom_holding_days: str = "",
    funding_scenario: str = FundingScenario.BASE.value,
    basis_scenario: str = BasisScenario.UNCHANGED.value,
    adverse_basis_change_percent: str | None = None,
    funding_assessment: object | None = None,
    exit_preview: object | None = None,
    error: str | None = None,
) -> HTMLResponse:
    services = _services(request)
    route = await StrategyRouteRepository(services.db).get_route(route_id)
    if route is None:
        raise HTTPException(status_code=404, detail=f"Маршрут {route_id} не найден.")
    settings = await services.settings_repo.get()
    if execution_mode is None:
        execution_mode = settings.default_execution_mode.value
    market = await RouteMarketSnapshotRepository(services.db).get_snapshot(
        route_id,
        stale_seconds=services.settings.market_data_stale_seconds,
    )
    current_funding = await FundingCurrentRepository(services.db).get(
        route.symbol_id,
        futures_instrument_id=route.futures_instrument_id,
    )
    funding = {"current": current_funding} if current_funding is not None else None
    funding_assessment_error = None
    if funding_assessment is None:
        try:
            funding_assessment = (
                await FundingPersistenceService(
                    StrategyRouteRepository(services.db),
                    services.settings_repo,
                    FundingEventRepository(services.db),
                    FundingCurrentRepository(services.db),
                    FundingStatisticsRepository(services.db),
                    FeeScheduleRepository(services.db),
                    services.exchange_registry,
                ).assess_route(route_id)
            ).assessment
        except FundingTerminalError as exc:
            funding_assessment_error = str(exc)
    allocation_repo = CapitalAllocationRepository(services.db)
    if spot_budget is None or leverage is None:
        allocations = await allocation_repo.list_allocations()
        allocations_by_exchange = {item.exchange: item for item in allocations}
    if spot_budget is None:
        default_budget = await default_spot_budget(allocation_repo, route.spot_exchange)
        spot_budget = settings_format_decimal(default_budget)
    if leverage is None:
        futures_allocation = allocations_by_exchange.get(route.futures_exchange)
        leverage = str(futures_allocation.futures_leverage if futures_allocation else 2)
    if fee_deduction_asset is None:
        fee_deduction_asset = services.settings.spot_fee_deduction_asset.value
    if adverse_basis_change_percent is None:
        adverse_basis_change_percent = settings_format_decimal(
            services.settings.adverse_basis_change_rate * Decimal("100")
        )
    fee_schedules = await FeeScheduleRepository(services.db).list_schedules()
    allocations = await allocation_repo.list_allocations()
    planning_status = planning_feasibility_map(
        (route,),
        fee_schedules=fee_schedules,
        allocations=allocations,
        markets={route_id: market} if market is not None else {},
    ).get(route_id)
    opportunity = await _opportunity_repo(services).get_by_route_id(route_id)
    opportunity_stale_after = datetime.now(UTC) - timedelta(
        seconds=services.settings.opportunity_stale_seconds
    )
    opportunity_is_stale = (
        opportunity is not None and (
            opportunity.evaluated_at < opportunity_stale_after or not opportunity.is_current
        )
    )
    return templates.TemplateResponse(
        request,
        "route_detail.html",
        {
            "active": "routes",
            "route": route,
            "market": market,
            "planning_status": planning_status,
            "funding": funding,
            "settings": settings,
            "quote_asset": settings.quote_asset,
            "spot_budget": spot_budget,
            "leverage": leverage,
            "execution_mode": execution_mode,
            "fee_deduction_asset": fee_deduction_asset,
            "holding_days": holding_days,
            "custom_holding_days": custom_holding_days,
            "funding_scenario": funding_scenario,
            "basis_scenario": basis_scenario,
            "adverse_basis_change_percent": adverse_basis_change_percent,
            "standard_holding_days": ("1", "3", "7", "14", "30"),
            "analysis": analysis,
            "sizing": sizing,
            "economics": economics,
            "funding_assessment": funding_assessment,
            "funding_assessment_error": funding_assessment_error,
            "exit_preview": exit_preview,
            "opportunity": opportunity,
            "opportunity_is_stale": opportunity_is_stale,
            "opportunity_stale_seconds": services.settings.opportunity_stale_seconds,
            "message": None,
            "error": error,
        },
    )


@router.get("/routes/{route_id}", response_class=HTMLResponse)
async def route_detail(request: Request, route_id: int) -> HTMLResponse:
    return await _route_detail_response(request, route_id)


@router.post("/routes/{route_id}/analyze", response_class=HTMLResponse)
async def analyze_route_detail(
    request: Request,
    route_id: int,
    spot_budget: str = Form(...),
) -> HTMLResponse:
    services = _services(request)
    analysis = None
    error = None
    try:
        budget = _parse_positive_decimal(spot_budget, "Spot budget")
        if services.exchange_registry is None:
            raise FundingTerminalError("Exchange registry недоступен.")
        analysis = await OrderBookService(
            services.exchange_registry,
            StrategyRouteRepository(services.db),
        ).analyze_route(route_id, spot_budget=budget)
    except FundingTerminalError as exc:
        error = str(exc)
    except ValueError as exc:
        error = str(exc)
    return await _route_detail_response(
        request,
        route_id,
        analysis=analysis,
        spot_budget=spot_budget,
        error=error,
    )


@router.post("/routes/{route_id}/size", response_class=HTMLResponse)
async def size_route_detail(
    request: Request,
    route_id: int,
    spot_budget: str = Form(...),
    leverage: str = Form(...),
    execution_mode: str = Form(""),
    fee_deduction_asset: str = Form(FeeDeductionAsset.BASE.value),
) -> HTMLResponse:
    services = _services(request)
    analysis = None
    sizing = None
    error = None
    try:
        budget = _parse_positive_decimal(spot_budget, "Spot budget")
        parsed_leverage = _parse_leverage(leverage)
        if services.exchange_registry is None:
            raise FundingTerminalError("Exchange registry недоступен.")
        resolved_execution_mode = await _resolve_execution_mode(services, execution_mode)
        computation = await HedgeSizingService(
            services.exchange_registry,
            StrategyRouteRepository(services.db),
            ExchangeInstrumentRepository(services.db),
            CapitalAllocationRepository(services.db),
            FeeScheduleRepository(services.db),
            services.settings,
        ).size_route(
            route_id,
            spot_budget=budget,
            leverage=parsed_leverage,
            execution_mode=resolved_execution_mode,
            fee_deduction_asset=FeeDeductionAsset(fee_deduction_asset),
        )
        analysis = computation.analysis
        sizing = computation
    except FundingTerminalError as exc:
        error = str(exc)
    except ValueError as exc:
        error = str(exc)
    return await _route_detail_response(
        request,
        route_id,
        analysis=analysis,
        sizing=sizing,
        spot_budget=spot_budget,
        leverage=leverage,
        execution_mode=execution_mode or None,
        fee_deduction_asset=fee_deduction_asset,
        error=error,
    )


@router.post("/routes/{route_id}/economics", response_class=HTMLResponse)
async def economics_route_detail(
    request: Request,
    route_id: int,
    spot_budget: str = Form(...),
    leverage: str = Form(...),
    execution_mode: str = Form(""),
    fee_deduction_asset: str = Form(FeeDeductionAsset.BASE.value),
    holding_days: str = Form("7"),
    custom_holding_days: str = Form(""),
    funding_scenario: str = Form(FundingScenario.BASE.value),
    basis_scenario: str = Form(BasisScenario.UNCHANGED.value),
    adverse_basis_change_percent: str = Form("0.5"),
) -> HTMLResponse:
    services = _services(request)
    analysis = None
    sizing = None
    economics = None
    funding_assessment = None
    error = None
    try:
        budget = _parse_positive_decimal(spot_budget, "Spot budget")
        parsed_leverage = _parse_leverage(leverage)
        parsed_days = _parse_holding_days(holding_days, custom_holding_days)
        parsed_funding_scenario = _parse_funding_scenario(funding_scenario)
        parsed_basis_scenario = _parse_basis_scenario(basis_scenario)
        adverse_basis_change_rate = (
            _parse_non_negative_decimal(
                adverse_basis_change_percent,
                "Adverse basis change",
            )
            / Decimal("100")
        )
        if services.exchange_registry is None:
            raise FundingTerminalError("Exchange registry недоступен.")
        resolved_execution_mode = await _resolve_execution_mode(services, execution_mode)
        computation = await StrategyEconomicsService(
            services.exchange_registry,
            StrategyRouteRepository(services.db),
            ExchangeInstrumentRepository(services.db),
            CapitalAllocationRepository(services.db),
            FeeScheduleRepository(services.db),
            services.settings_repo,
            FundingStatisticsRepository(services.db),
            FundingSyncRepository(services.db),
            services.settings,
        ).calculate(
            route_id,
            spot_budget=budget,
            leverage=parsed_leverage,
            holding_days=parsed_days,
            funding_scenario=parsed_funding_scenario,
            basis_scenario=parsed_basis_scenario,
            execution_mode=resolved_execution_mode,
            fee_deduction_asset=FeeDeductionAsset(fee_deduction_asset),
            adverse_basis_change_rate=adverse_basis_change_rate,
        )
        analysis = computation.sizing.analysis
        sizing = computation.sizing
        economics = computation
        funding_assessment = (
            await FundingPersistenceService(
                StrategyRouteRepository(services.db),
                services.settings_repo,
                FundingEventRepository(services.db),
                FundingCurrentRepository(services.db),
                FundingStatisticsRepository(services.db),
                FeeScheduleRepository(services.db),
                services.exchange_registry,
            ).assess_route(
                route_id,
                futures_notional=computation.sizing.result.futures_notional,
                estimated_future_exit_costs=computation.economics.selected.exit_fees,
            )
        ).assessment
    except FundingTerminalError as exc:
        error = str(exc)
    except ValueError as exc:
        error = str(exc)
    return await _route_detail_response(
        request,
        route_id,
        analysis=analysis,
        sizing=sizing,
        economics=economics,
        funding_assessment=funding_assessment,
        spot_budget=spot_budget,
        leverage=leverage,
        execution_mode=execution_mode or None,
        fee_deduction_asset=fee_deduction_asset,
        holding_days=holding_days,
        custom_holding_days=custom_holding_days,
        funding_scenario=funding_scenario,
        basis_scenario=basis_scenario,
        adverse_basis_change_percent=adverse_basis_change_percent,
        error=error,
    )


@router.post("/routes/{route_id}/exit-preview", response_class=HTMLResponse)
async def exit_preview_route_detail(
    request: Request,
    route_id: int,
    spot_budget: str = Form(...),
    leverage: str = Form(...),
    execution_mode: str = Form(""),
    fee_deduction_asset: str = Form(FeeDeductionAsset.BASE.value),
) -> HTMLResponse:
    services = _services(request)
    analysis = None
    sizing = None
    funding_assessment = None
    exit_preview = None
    error = None
    try:
        budget = _parse_positive_decimal(spot_budget, "Spot budget")
        parsed_leverage = _parse_leverage(leverage)
        if services.exchange_registry is None:
            raise FundingTerminalError("Exchange registry недоступен.")
        resolved_execution_mode = await _resolve_execution_mode(services, execution_mode)
        sizing = await HedgeSizingService(
            services.exchange_registry,
            StrategyRouteRepository(services.db),
            ExchangeInstrumentRepository(services.db),
            CapitalAllocationRepository(services.db),
            FeeScheduleRepository(services.db),
            services.settings,
        ).size_route(
            route_id,
            spot_budget=budget,
            leverage=parsed_leverage,
            execution_mode=resolved_execution_mode,
            fee_deduction_asset=FeeDeductionAsset(fee_deduction_asset),
        )
        analysis = sizing.analysis
        persistence_service = FundingPersistenceService(
            StrategyRouteRepository(services.db),
            services.settings_repo,
            FundingEventRepository(services.db),
            FundingCurrentRepository(services.db),
            FundingStatisticsRepository(services.db),
            FeeScheduleRepository(services.db),
            services.exchange_registry,
            market_data_stale_seconds=services.settings.market_data_stale_seconds,
        )
        position = _position_context_from_sizing(sizing)
        exit_preview = await persistence_service.exit_preview(
            route_id,
            position=position,
            execution_mode=resolved_execution_mode,
        )
        funding_assessment = (
            await persistence_service.assess_route(
                route_id,
                futures_notional=sizing.result.futures_notional,
                estimated_future_exit_costs=exit_preview.exit_fees,
                position_context=position,
            )
        ).assessment
    except FundingTerminalError as exc:
        error = str(exc)
    except ValueError as exc:
        error = str(exc)
    return await _route_detail_response(
        request,
        route_id,
        analysis=analysis,
        sizing=sizing,
        funding_assessment=funding_assessment,
        exit_preview=exit_preview,
        spot_budget=spot_budget,
        leverage=leverage,
        execution_mode=execution_mode or None,
        fee_deduction_asset=fee_deduction_asset,
        error=error,
    )


def _position_context_from_sizing(sizing: HedgeSizingComputation) -> PositionContext:
    spot_price = sizing.analysis.spot_estimate.vwap_price
    futures_price = sizing.analysis.futures_estimate.vwap_price
    entry_basis = sizing.analysis.executable_vwap_basis_rate
    if spot_price is None or futures_price is None or entry_basis is None:
        raise FundingTerminalError("Entry VWAP is unavailable for exit preview.")
    return PositionContext(
        opened_at=None,
        spot_quantity=sizing.result.net_spot_base_quantity,
        futures_quantity=sizing.result.futures_quantity,
        spot_entry_price=spot_price,
        futures_entry_price=futures_price,
        entry_basis=entry_basis,
    )


def _parse_positive_decimal(value: str, label: str) -> Decimal:
    try:
        parsed = Decimal(value.strip())
    except (AttributeError, InvalidOperation) as exc:
        raise ValueError(f"{label}: нужно десятичное число.") from exc
    if parsed <= 0:
        raise ValueError(f"{label}: значение должно быть положительным.")
    return parsed


def _parse_leverage(value: str) -> int:
    if value.strip() not in {"1", "2"}:
        raise ValueError("Futures leverage должен быть 1x или 2x.")
    return int(value)


async def _resolve_execution_mode(
    services: WebServices,
    value: str | None,
) -> ExecutionMode:
    if value:
        return ExecutionMode(value)
    return (await services.settings_repo.get()).default_execution_mode


def _fee_schedule(
    schedules: tuple[FeeSchedule, ...],
    exchange: Exchange,
    market_type: MarketType,
    execution_broker: ExecutionBroker = ExecutionBroker.TIGER,
) -> FeeSchedule | None:
    return next(
        (
            item
            for item in schedules
            if item.execution_broker == execution_broker
            and item.exchange == exchange
            and item.market_type == market_type
        ),
        None,
    )


def _settings_context(
    settings: TradingSettings,
    *,
    fee_schedules: tuple[FeeSchedule, ...],
    allocations: tuple[ExchangeCapitalAllocation, ...],
    message: str | None,
    error: str | None,
) -> dict[str, object]:
    binance_allocation = _allocation(allocations, Exchange.BINANCE)
    bybit_allocation = _allocation(allocations, Exchange.BYBIT)
    return {
        "active": "settings",
        "settings": settings,
        "binance_allocation": binance_allocation,
        "bybit_allocation": bybit_allocation,
        "binance_total_capital": binance_allocation.total_capital_usdt,
        "bybit_total_capital": bybit_allocation.total_capital_usdt,
        "exchange_total_capital": (
            binance_allocation.total_capital_usdt + bybit_allocation.total_capital_usdt
        ),
        "exchange_total_futures_capacity": (
            binance_allocation.futures_capital_usdt + bybit_allocation.futures_capital_usdt
        )
        * Decimal(settings.futures_leverage),
        "binance_spot_fee": _fee_schedule(
            fee_schedules,
            Exchange.BINANCE,
            MarketType.SPOT,
        ),
        "binance_futures_fee": _fee_schedule(
            fee_schedules,
            Exchange.BINANCE,
            MarketType.PERPETUAL,
        ),
        "bybit_spot_fee": _fee_schedule(
            fee_schedules,
            Exchange.BYBIT,
            MarketType.SPOT,
        ),
        "bybit_futures_fee": _fee_schedule(
            fee_schedules,
            Exchange.BYBIT,
            MarketType.PERPETUAL,
        ),
        "message": message,
        "error": error,
    }


def _allocation(
    allocations: tuple[ExchangeCapitalAllocation, ...],
    exchange: Exchange,
) -> ExchangeCapitalAllocation:
    return next(
        (item for item in allocations if item.exchange == exchange),
        _manual_allocation(
            exchange,
            spot_capital=Decimal("0"),
            futures_capital=Decimal("0"),
            leverage=1,
        ),
    )


def _manual_fee_schedule(
    service: SettingsService,
    existing_schedules: tuple[FeeSchedule, ...],
    *,
    exchange: Exchange,
    market_type: MarketType,
    maker_fee_percent: str,
    taker_fee_percent: str,
) -> FeeSchedule:
    existing = _fee_schedule(existing_schedules, exchange, market_type)
    label_prefix = f"{exchange.value} {market_type.value}"
    return FeeSchedule(
        execution_broker=ExecutionBroker.TIGER,
        exchange=exchange,
        market_type=market_type,
        maker_base_fee=service.fee_percent_to_fraction(
            maker_fee_percent,
            f"{label_prefix} maker fee",
        ),
        taker_base_fee=service.fee_percent_to_fraction(
            taker_fee_percent,
            f"{label_prefix} taker fee",
        ),
        discount_rate=Decimal("0"),
        rebate_rate=existing.rebate_rate if existing else None,
        fee_review_required=False,
    )


def _manual_allocation(
    exchange: Exchange,
    *,
    spot_capital: Decimal,
    futures_capital: Decimal,
    leverage: int,
) -> ExchangeCapitalAllocation:
    total = spot_capital + futures_capital
    return ExchangeCapitalAllocation(
        exchange=exchange,
        available_capital_usdt=total,
        spot_budget_limit=spot_capital,
        futures_margin_budget_limit=futures_capital,
        reserve_usdt=Decimal("0"),
        futures_leverage=leverage,
        enabled=True,
    )


def _checkbox(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def _parse_non_negative_decimal(value: str, label: str) -> Decimal:
    try:
        parsed = Decimal(value.strip())
    except (AttributeError, InvalidOperation) as exc:
        raise ValueError(f"{label}: нужно десятичное число.") from exc
    if not parsed.is_finite():
        raise ValueError(f"{label}: значение должно быть конечным.")
    if parsed < 0:
        raise ValueError(f"{label}: значение не может быть отрицательным.")
    return parsed


def _parse_holding_days(holding_days: str, custom_holding_days: str) -> Decimal:
    raw = custom_holding_days if holding_days == "custom" else holding_days
    return _parse_positive_decimal(raw, "Период удержания")


def _parse_funding_scenario(value: str) -> FundingScenario:
    try:
        return FundingScenario(value.upper())
    except ValueError as exc:
        raise ValueError("Некорректный сценарий funding.") from exc


def _parse_basis_scenario(value: str) -> BasisScenario:
    try:
        return BasisScenario(value.upper())
    except ValueError as exc:
        raise ValueError("Некорректный сценарий basis.") from exc


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    services = _services(request)
    trading_settings = await services.settings_repo.get()
    fee_schedules = await FeeScheduleRepository(services.db).list_schedules()
    allocations = await CapitalAllocationRepository(services.db).list_allocations()
    return templates.TemplateResponse(
        request,
        "settings.html",
        _settings_context(
            trading_settings,
            fee_schedules=fee_schedules,
            allocations=allocations,
            message=None,
            error=None,
        ),
    )


@router.post("/settings", response_class=HTMLResponse)
async def update_settings(
    request: Request,
    binance_spot_capital: str = Form(...),
    binance_futures_capital: str = Form(...),
    bybit_spot_capital: str = Form(...),
    bybit_futures_capital: str = Form(...),
    futures_leverage: str = Form(...),
    default_execution_mode: str = Form(ExecutionMode.TAKER.value),
    binance_spot_maker_fee: str = Form(...),
    binance_spot_taker_fee: str = Form(...),
    binance_futures_maker_fee: str = Form(...),
    binance_futures_taker_fee: str = Form(...),
    bybit_spot_maker_fee: str = Form(...),
    bybit_spot_taker_fee: str = Form(...),
    bybit_futures_maker_fee: str = Form(...),
    bybit_futures_taker_fee: str = Form(...),
    exit_negative_events_threshold: str = Form("3"),
    exit_min_positive_persistence: str = Form("50"),
    exit_short_window_events: str = Form("3"),
    watch_short_mean_threshold: str = Form("0.005"),
    funding_trend_tolerance: str = Form("0.005"),
    candidate_history_days: str = Form("14"),
    candidate_min_mean_funding_rate: str = Form("0"),
    candidate_min_median_funding_rate: str = Form("0"),
    candidate_min_positive_ratio: str = Form("70"),
    candidate_min_stability_score: str = Form("60"),
    candidate_min_funding_events: str = Form("30"),
    candidate_allow_current_negative: str = Form("1"),
    candidate_max_current_negative_rate: str = Form("-0.01"),
    candidate_require_good_data_quality: str = Form("1"),
    candidate_bootstrap_history_days: str = Form("30"),
) -> Response:
    services = _services(request)
    current_settings = await services.settings_repo.get()
    fee_repo = FeeScheduleRepository(services.db)
    allocation_repo = CapitalAllocationRepository(services.db)
    current_fee_schedules = await fee_repo.list_schedules()
    current_allocations = await allocation_repo.list_allocations()
    response_fee_schedules = current_fee_schedules
    response_allocations = current_allocations
    message = None
    error = None
    status_code = 200
    try:
        settings_service = SettingsService()
        binance_spot = _parse_non_negative_decimal(
            binance_spot_capital,
            "Binance Spot capital",
        )
        binance_futures = _parse_non_negative_decimal(
            binance_futures_capital,
            "Binance Futures capital",
        )
        bybit_spot = _parse_non_negative_decimal(
            bybit_spot_capital,
            "Bybit Spot capital",
        )
        bybit_futures = _parse_non_negative_decimal(
            bybit_futures_capital,
            "Bybit Futures capital",
        )
        spot_capital_total = binance_spot + bybit_spot
        futures_capital_total = binance_futures + bybit_futures
        total_capital = spot_capital_total + futures_capital_total
        if total_capital <= 0:
            raise SettingsValidationError("Total capital must be positive.")
        next_settings = settings_service.build_settings(
            total_capital=settings_format_decimal(total_capital),
            spot_budget=settings_format_decimal(spot_capital_total),
            futures_margin_budget=settings_format_decimal(futures_capital_total),
            futures_leverage=futures_leverage,
            quote_asset="USDT",
            spot_maker_base_fee_percent=binance_spot_maker_fee,
            spot_taker_base_fee_percent=binance_spot_taker_fee,
            futures_maker_base_fee_percent=binance_futures_maker_fee,
            futures_taker_base_fee_percent=binance_futures_taker_fee,
            fee_discount_percent="0",
            default_execution_mode=default_execution_mode,
            exit_negative_events_threshold=exit_negative_events_threshold,
            exit_min_positive_persistence_percent=exit_min_positive_persistence,
            exit_short_window_events=exit_short_window_events,
            watch_short_mean_threshold_percent=watch_short_mean_threshold,
            funding_trend_tolerance_percent=funding_trend_tolerance,
            candidate_history_days=candidate_history_days,
            candidate_min_mean_funding_rate_percent=candidate_min_mean_funding_rate,
            candidate_min_median_funding_rate_percent=candidate_min_median_funding_rate,
            candidate_min_positive_ratio_percent=candidate_min_positive_ratio,
            candidate_min_stability_score=candidate_min_stability_score,
            candidate_min_funding_events=candidate_min_funding_events,
            candidate_allow_current_negative=_checkbox(candidate_allow_current_negative),
            candidate_max_current_negative_rate_percent=candidate_max_current_negative_rate,
            candidate_require_good_data_quality=_checkbox(candidate_require_good_data_quality),
            candidate_bootstrap_history_days=candidate_bootstrap_history_days,
        )
        response_fee_schedules = (
            _manual_fee_schedule(
                settings_service,
                current_fee_schedules,
                exchange=Exchange.BINANCE,
                market_type=MarketType.SPOT,
                maker_fee_percent=binance_spot_maker_fee,
                taker_fee_percent=binance_spot_taker_fee,
            ),
            _manual_fee_schedule(
                settings_service,
                current_fee_schedules,
                exchange=Exchange.BINANCE,
                market_type=MarketType.PERPETUAL,
                maker_fee_percent=binance_futures_maker_fee,
                taker_fee_percent=binance_futures_taker_fee,
            ),
            _manual_fee_schedule(
                settings_service,
                current_fee_schedules,
                exchange=Exchange.BYBIT,
                market_type=MarketType.SPOT,
                maker_fee_percent=bybit_spot_maker_fee,
                taker_fee_percent=bybit_spot_taker_fee,
            ),
            _manual_fee_schedule(
                settings_service,
                current_fee_schedules,
                exchange=Exchange.BYBIT,
                market_type=MarketType.PERPETUAL,
                maker_fee_percent=bybit_futures_maker_fee,
                taker_fee_percent=bybit_futures_taker_fee,
            ),
        )
        selected_leverage = next_settings.futures_leverage
        response_allocations = (
            _manual_allocation(
                Exchange.BINANCE,
                spot_capital=binance_spot,
                futures_capital=binance_futures,
                leverage=selected_leverage,
            ),
            _manual_allocation(
                Exchange.BYBIT,
                spot_capital=bybit_spot,
                futures_capital=bybit_futures,
                leverage=selected_leverage,
            ),
        )
        await save_financial_settings(
            services.db, next_settings, response_fee_schedules, response_allocations
        )
        current_settings = next_settings
        message = "Настройки сохранены."
    except (SettingsValidationError, ValueError) as exc:
        error = str(exc)
        status_code = 400

    if not _is_htmx(request) and error is None:
        return RedirectResponse("/settings", status_code=303)
    template = "partials/settings_form.html" if _is_htmx(request) else "settings.html"
    return templates.TemplateResponse(
        request,
        template,
        _settings_context(
            current_settings,
            fee_schedules=response_fee_schedules,
            allocations=response_allocations,
            message=message,
            error=error,
        ),
        status_code=status_code,
    )


async def _toggle_symbol(
    request: Request,
    base_asset: str,
    *,
    enabled: bool,
) -> Response:
    services = _services(request)
    await services.symbols.set_enabled(base_asset, enabled)
    if not _is_htmx(request):
        return RedirectResponse("/symbols", status_code=303)
    action = "включен" if enabled else "отключен"
    return await _symbols_partial(request, message=f"{base_asset.upper()} {action}.", error=None)


async def _symbols_partial(
    request: Request,
    *,
    message: str | None,
    error: str | None,
) -> HTMLResponse:
    services = _services(request)
    settings = await services.settings_repo.get()
    candidates = await _candidate_rows(
        services,
        search="",
        filter_name="eligible",
        sort="score",
        direction="desc",
        offset=0,
        limit=DEFAULT_PAGE_SIZE,
    )
    total = await _candidate_repo(services).count_candidates(
        statuses=(CandidateStatus.FUNDING_ELIGIBLE, CandidateStatus.READY_FOR_ANALYSIS)
    )
    pagination = build_pagination(
        page=1,
        total_items=total,
        query={"search": "", "filter": "eligible", "sort": "score", "direction": "desc"},
    )
    return templates.TemplateResponse(
        request,
        "partials/symbol_table.html",
        {
            "active": "symbols",
            "candidates": candidates,
            "candidate_summary": await _candidate_repo(services).status_summary(),
            "settings": settings,
            "quote_asset": settings.quote_asset,
            "search": "",
            "filter_name": "eligible",
            "sort": "score",
            "direction": "desc",
            "pagination": pagination,
            "page_size": DEFAULT_PAGE_SIZE,
            "message": message,
            "error": error,
        },
    )


async def _candidate_rows(
    services: WebServices,
    *,
    search: str,
    filter_name: str,
    sort: str,
    direction: str,
    offset: int,
    limit: int,
) -> tuple[object, ...]:
    statuses, show_all = _candidate_filter(filter_name)
    return await _candidate_repo(services).list_candidates(
        show_rejected=show_all,
        statuses=statuses,
        search=search,
        sort=sort,
        direction=direction,
        limit=limit,
        offset=offset,
    )


def _candidate_filter(
    filter_name: str,
) -> tuple[tuple[CandidateStatus, ...] | None, bool]:
    if filter_name == "rejected":
        return (CandidateStatus.REJECTED,), False
    if filter_name == "ready":
        return (CandidateStatus.READY_FOR_ANALYSIS,), False
    if filter_name == "all":
        return None, True
    return (
        (CandidateStatus.FUNDING_ELIGIBLE, CandidateStatus.READY_FOR_ANALYSIS),
        False,
    )


def _candidate_repo(services: WebServices) -> FundingCandidateRepository:
    return FundingCandidateRepository(
        services.db, current_stale_seconds=services.settings.current_funding_stale_seconds
    )


def _opportunity_repo(services: WebServices) -> OpportunityRepository:
    return OpportunityRepository(
        services.db, current_stale_seconds=services.settings.current_funding_stale_seconds
    )


def _candidate_discovery_service(services: WebServices) -> FundingCandidateDiscoveryService:
    sync_repo = FundingSyncRepository(services.db)
    current_repo = FundingCurrentRepository(services.db)
    statistics_repo = FundingStatisticsRepository(services.db)
    if services.exchange_registry is None:
        raise FundingTerminalError("Exchange registry недоступен.")
    return FundingCandidateDiscoveryService(
        settings=services.settings,
        registry=services.exchange_registry,
        symbols=services.symbols,
        instruments=ExchangeInstrumentRepository(services.db),
        routes=StrategyRouteRepository(services.db),
        settings_repo=services.settings_repo,
        candidates=_candidate_repo(services),
        funding_sync=MultiExchangeFundingSyncService(
            sync_repo,
            FundingEventRepository(services.db),
            current_repo,
            statistics_repo,
            services.exchange_registry,
            db=services.db,
        ),
        funding_statistics=statistics_repo,
        funding_sync_repo=sync_repo,
        fee_schedules=FeeScheduleRepository(services.db),
        capital_allocations=CapitalAllocationRepository(services.db),
        route_markets=RouteMarketSnapshotRepository(services.db),
        db=services.db,
    )


def _opportunity_service(services: WebServices) -> OpportunityRankingService:
    if services.exchange_registry is None:
        raise FundingTerminalError("Exchange registry недоступен.")
    return OpportunityRankingService(
        settings=services.settings,
        registry=services.exchange_registry,
        settings_repo=services.settings_repo,
        candidates=_candidate_repo(services),
        instruments=ExchangeInstrumentRepository(services.db),
        routes=StrategyRouteRepository(services.db),
        fee_schedules=FeeScheduleRepository(services.db),
        capital_allocations=CapitalAllocationRepository(services.db),
        market_quotes=MarketQuoteRepository(services.db),
        route_markets=RouteMarketSnapshotRepository(services.db),
        funding_statistics=FundingStatisticsRepository(services.db),
        funding_sync=FundingSyncRepository(services.db),
        opportunities=_opportunity_repo(services),
        db=services.db,
        candidate_refresh=_candidate_discovery_service(services).refresh_saved,
    )


def _status(ok: bool) -> str:
    return "ok" if ok else "error"


async def _bybit_health(services: WebServices) -> bool | None:
    if services.exchange_registry is None:
        return None
    return await services.exchange_registry.get(Exchange.BYBIT).health_check()


def _parse_exchange(*, exchange_value: str | None) -> Exchange | None:
    if not exchange_value:
        return None
    try:
        return Exchange(exchange_value.upper())
    except ValueError:
        return None


def _parse_opportunity_status(value: str | None) -> OpportunityStatus | None:
    if not value:
        return None
    try:
        return OpportunityStatus(value.upper())
    except ValueError:
        return None


def _parse_optional_decimal(value: str | None) -> Decimal | None:
    if not value or not value.strip():
        return None
    try:
        parsed = Decimal(value.strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _parse_optional_percent(value: str | None) -> Decimal | None:
    parsed = _parse_optional_decimal(value)
    return parsed / Decimal("100") if parsed is not None else None


async def _funding_context(
    request: Request,
    *,
    sort: str = "stability",
    direction: str = "desc",
    exchange: str = "",
    page: int = 1,
    observations_page: int = 1,
    result: object | None = None,
    error: str | None = None,
) -> dict[str, object]:
    services = _services(request)
    settings = await services.settings_repo.get()
    report = FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    )
    parsed_exchange = _parse_exchange(exchange_value=exchange)
    exchange_filter = (parsed_exchange,) if parsed_exchange else None
    summary = await report.status_summary(exchanges=exchange_filter)
    total_rows = await report.table_count(exchange=parsed_exchange)
    pagination = build_pagination(
        page=page,
        total_items=total_rows,
        query={
            "sort": sort,
            "direction": direction,
            "exchange": exchange,
            "observations_page": str(observations_page),
        },
    )
    rows = await report.table_rows(
        window_days=14,
        sort=sort,
        direction=direction,
        limit=pagination.page_size,
        offset=pagination.offset,
        exchange=parsed_exchange,
    )
    observation_repo = FundingSettlementObservationRepository(services.db)
    total_observations = await observation_repo.count_recent()
    observations_pagination = build_pagination(
        page=observations_page,
        total_items=total_observations,
        query={
            "sort": sort,
            "direction": direction,
            "exchange": exchange,
            "page": str(page),
        },
        page_param="observations_page",
    )
    observations = await observation_repo.list_recent(
        limit=observations_pagination.page_size,
        offset=observations_pagination.offset,
    )
    return {
        "active": "funding",
        "summary": summary,
        "rows": rows,
        "observations": observations,
        "pagination": pagination,
        "observations_pagination": observations_pagination,
        "page_size": DEFAULT_PAGE_SIZE,
        "settings": settings,
        "quote_asset": settings.quote_asset,
        "sort": sort,
        "direction": direction,
        "exchange": exchange,
        "result": result,
        "message": _funding_result_message(result) if result else None,
        "error": error,
    }


def _funding_sync_service(request: Request) -> FundingSyncService | MultiExchangeFundingSyncService:
    services = _services(request)
    event_repo = FundingEventRepository(services.db)
    current_repo = FundingCurrentRepository(services.db)
    statistics_repo = FundingStatisticsRepository(services.db)
    sync_repo = FundingSyncRepository(services.db)
    if services.exchange_registry is not None:
        return MultiExchangeFundingSyncService(
            sync_repo,
            event_repo,
            current_repo,
            statistics_repo,
            services.exchange_registry,
            db=services.db,
        )
    analytics = FundingAnalyticsService(event_repo, current_repo, statistics_repo)
    history = FundingHistoryService(services.binance_client, event_repo, sync_repo, analytics)
    current = FundingCurrentService(services.binance_client, current_repo)
    return FundingSyncService(sync_repo, history, current)


def _funding_result_message(result: object | None) -> str | None:
    if result is None:
        return None
    success = getattr(result, "success", 0)
    failed = getattr(result, "failed", 0)
    inserted = getattr(result, "events_inserted", 0)
    existing = getattr(result, "events_existing", 0)
    current = getattr(result, "current_updated", 0)
    return (
        f"Funding обновлен. Успешно: {success}, ошибок: {failed}, "
        f"новых событий: {inserted}, уже было: {existing}, текущих обновлено: {current}."
    )


def _history_chart_points(events: tuple[object, ...]) -> tuple[dict[str, object], ...]:
    points: list[dict[str, object]] = []
    for event in events[-90:]:
        if not hasattr(event, "funding_rate") or not hasattr(event, "funding_time"):
            continue
        rate = event.funding_rate
        if not isinstance(rate, Decimal):
            continue
        percent = rate * Decimal("100")
        height = min(abs(percent) * Decimal("400"), Decimal("100"))
        points.append(
            {
                "time": _utc(event.funding_time),
                "rate": rate,
                "height": height,
                "positive": rate >= 0,
            }
        )
    return tuple(points)
