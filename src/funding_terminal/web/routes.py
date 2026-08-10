from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    BasisScenario,
    Exchange,
    ExecutionMode,
    FeeDeductionAsset,
    FundingScenario,
)
from funding_terminal.domain.errors import FundingTerminalError, SettingsValidationError
from funding_terminal.domain.funding import (
    ensure_utc,
    format_money,
    format_rate_percent,
    format_ratio_percent,
)
from funding_terminal.domain.funding_persistence import PositionContext
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.import_repository import ImportRepository
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    RouteMarketSnapshotRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.symbol_repository import PAGE_SIZE, SymbolRepository
from funding_terminal.services.exchange_service import RouteGenerationService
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
from funding_terminal.services.import_service import ImportService
from funding_terminal.services.market_service import (
    MarketDataService,
    MarketWorkflowService,
    OrderBookService,
    RouteMarketService,
    default_spot_budget,
)
from funding_terminal.services.settings_service import SettingsService, format_decimal
from funding_terminal.services.strategy_economics_service import StrategyEconomicsService
from funding_terminal.services.universe_service import UniverseService

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")


@dataclass(frozen=True, slots=True)
class WebServices:
    settings: Settings
    db: Database
    binance_client: BinancePublicClient
    exchange_registry: ExchangeAdapterRegistry | None
    symbols: SymbolRepository
    imports: ImportRepository
    settings_repo: SettingsRepository


def _services(request: Request) -> WebServices:
    db = request.app.state.db
    return WebServices(
        settings=request.app.state.settings,
        db=db,
        binance_client=request.app.state.binance_client,
        exchange_registry=getattr(request.app.state, "exchange_registry", None),
        symbols=SymbolRepository(db),
        imports=ImportRepository(db),
        settings_repo=SettingsRepository(db),
    )


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _percent(value: Decimal) -> str:
    return format_decimal(value * Decimal("100"))


def _rate(value: Decimal | None) -> str:
    return format_rate_percent(value)


def _ratio(value: Decimal | None) -> str:
    return format_ratio_percent(value)


def _money(value: Decimal | None, quote_asset: str = "USDT") -> str:
    return format_money(value, quote_asset)


def _price(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format_decimal(value)


def _seconds(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{format_decimal(value)}s"


def _utc(value: datetime | None) -> str:
    if value is None:
        return "-"
    return ensure_utc(value).strftime("%Y-%m-%d %H:%M UTC")


def _streak_duration(count: int, interval_hours: Decimal | None) -> str:
    if count <= 0:
        return "0 событий"
    if interval_hours is None or interval_hours <= 0:
        return f"{count} событий"
    days = Decimal(count) * interval_hours / Decimal("24")
    return f"{count} событий (~{format_decimal(days)} дн.)"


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
        "GOOD": "Хорошее",
        "PARTIAL": "Частичное",
        "INSUFFICIENT": "Недостаточно",
        "STABLE": "Стабильно",
        "IMPROVING": "Улучшается",
        "DETERIORATING": "Ухудшается",
        "UNKNOWN": "Неизвестно",
        "VALID": "Валидно",
        "INVALID": "Невалидно",
        "FEASIBLE": "Доступно",
        "LIMITED_BY_SPOT_CAPITAL": "Лимит spot капитала",
        "LIMITED_BY_FUTURES_MARGIN": "Лимит futures маржи",
        "LIMITED_BY_SPOT_LIQUIDITY": "Лимит spot ликвидности",
        "LIMITED_BY_FUTURES_LIQUIDITY": "Лимит futures ликвидности",
        "BELOW_MIN_NOTIONAL": "Ниже минимального нотионала",
        "HEDGE_MISMATCH_TOO_HIGH": "Высокое расхождение hedge",
        "INVALID_MARKET_DATA": "Невалидные market data",
        "POSITIVE": "Положительный",
        "MARGINAL": "Пограничный",
        "NEGATIVE": "Отрицательный",
        "UNAVAILABLE": "Недоступно",
        "KEEP": "Держать",
        "WATCH": "Наблюдать",
        "EXIT_CANDIDATE": "Рассмотреть выход",
        "STRONG_POSITIVE": "Сильно положительный",
        "WEAK": "Слабый",
        "PERSISTENT_NEGATIVE": "Устойчиво отрицательный",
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
    return f"{format_decimal(value)} ч."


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


templates.env.filters["percent"] = _percent
templates.env.filters["decimal"] = format_decimal
templates.env.filters["rate"] = _rate
templates.env.filters["ratio"] = _ratio
templates.env.filters["money"] = _money
templates.env.filters["price"] = _price
templates.env.filters["seconds"] = _seconds
templates.env.filters["utc"] = _utc
templates.env.filters["streak"] = _streak_duration
templates.env.filters["status_ru"] = _status_ru
templates.env.filters["yes_no_ru"] = _yes_no_ru
templates.env.filters["funding_scenario_ru"] = _funding_scenario_ru
templates.env.filters["basis_scenario_ru"] = _basis_scenario_ru
templates.env.filters["reason_ru"] = _reason_ru
templates.env.filters["hours"] = _hours
templates.env.filters["text_ru"] = _text_ru


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    services = _services(request)
    trading_settings = await services.settings_repo.get()
    stats = await services.symbols.dashboard_stats(trading_settings)
    multi_stats = await ExchangeInstrumentRepository(services.db).dashboard_stats()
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


@router.get("/import", response_class=HTMLResponse)
async def import_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "import.html",
        {"active": "import", "result": None, "error": None},
    )


@router.post("/import", response_class=HTMLResponse)
async def import_upload(request: Request, file: UploadFile = File(...)) -> HTMLResponse:
    services = _services(request)
    result = None
    error = None
    status_code = 200
    try:
        content = await file.read()
        result = await ImportService(
            services.settings,
            services.symbols,
            services.imports,
            services.binance_client,
        ).import_universe(file.filename or "upload", content)
    except FundingTerminalError as exc:
        error = str(exc)
        status_code = 400

    template = "partials/import_result.html" if _is_htmx(request) else "import.html"
    return templates.TemplateResponse(
        request,
        template,
        {"active": "import", "result": result, "error": error},
        status_code=status_code,
    )


@router.get("/symbols", response_class=HTMLResponse)
async def symbols_page(
    request: Request,
    search: str = "",
    filter_name: str = Query("all", alias="filter"),
    sort: str = "funding_14d_stability",
    direction: str = "desc",
    page: int = 1,
) -> HTMLResponse:
    services = _services(request)
    settings = await services.settings_repo.get()
    symbols = await services.symbols.list_symbols(
        search=search,
        filter_name=filter_name,
        sort=sort,
        direction=direction,
        page=page,
        page_size=PAGE_SIZE,
    )
    funding_rows = await FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    ).table_rows(window_days=14, sort="base_asset", direction="asc", limit=1000)
    context = {
        "active": "symbols",
        "symbols": symbols,
        "funding_by_asset": {row.base_asset: row for row in funding_rows},
        "quote_asset": settings.quote_asset,
        "search": search,
        "filter_name": filter_name,
        "sort": sort,
        "direction": direction,
        "message": None,
        "error": None,
    }
    template = "partials/symbol_table.html" if _is_htmx(request) else "symbols.html"
    return templates.TemplateResponse(request, template, context)


@router.get("/funding", response_class=HTMLResponse)
async def funding_page(
    request: Request,
    sort: str = "stability",
    direction: str = "desc",
    exchange: str = "",
) -> HTMLResponse:
    context = await _funding_context(request, sort=sort, direction=direction, exchange=exchange)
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
async def funding_detail(request: Request, base_asset: str) -> HTMLResponse:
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
    current = await current_repo.get(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )
    statistics = await statistics_repo.list_by_symbol(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
    )
    events = await event_repo.list_events(
        symbol.symbol_id,
        futures_instrument_id=symbol.futures_instrument_id,
        start_at=datetime.now(UTC) - timedelta(days=30),
        limit=120,
    )
    availability = await ExchangeInstrumentRepository(services.db).availability_matrix()
    routes = await StrategyRouteRepository(services.db).list_routes(base_asset=base_asset)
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
            "events": tuple(reversed(events)),
            "history_chart": _history_chart_points(events),
            "availability": tuple(
                row for row in availability if row.base_asset == symbol.base_asset
            ),
            "routes": routes,
            "quote_asset": settings.quote_asset,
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


@router.get("/routes", response_class=HTMLResponse)
async def routes_page(
    request: Request,
    symbol: str = "",
    spot_exchange: str = "",
    futures_exchange: str = "",
) -> HTMLResponse:
    services = _services(request)
    route_repo = StrategyRouteRepository(services.db)
    routes = await route_repo.list_routes(
        base_asset=symbol or None,
        spot_exchange=_parse_exchange(exchange_value=spot_exchange),
        futures_exchange=_parse_exchange(exchange_value=futures_exchange),
        eligible_only=True,
    )
    route_ids = tuple(route.id for route in routes if route.id is not None)
    market_by_route = await RouteMarketSnapshotRepository(services.db).list_snapshots(route_ids)
    funding_rows = await FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    ).table_rows(window_days=14, sort="base_asset", direction="asc", limit=1000)
    availability = await ExchangeInstrumentRepository(services.db).availability_matrix()
    return templates.TemplateResponse(
        request,
        "routes.html",
        {
            "active": "routes",
            "routes": routes,
            "market_by_route": market_by_route,
            "funding_by_futures": {
                row.futures_instrument_id: row for row in funding_rows if row.futures_instrument_id
            },
            "availability": availability,
            "symbol": symbol,
            "spot_exchange": spot_exchange,
            "futures_exchange": futures_exchange,
            "message": None,
            "error": None,
        },
    )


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
    routes = await StrategyRouteRepository(services.db).list_routes(eligible_only=True)
    route_ids = tuple(route.id for route in routes if route.id is not None)
    market_by_route = await RouteMarketSnapshotRepository(services.db).list_snapshots(route_ids)
    funding_rows = await FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    ).table_rows(window_days=14, sort="base_asset", direction="asc", limit=1000)
    availability = await ExchangeInstrumentRepository(services.db).availability_matrix()
    return templates.TemplateResponse(
        request,
        "routes.html",
        {
            "active": "routes",
            "routes": routes,
            "market_by_route": market_by_route,
            "funding_by_futures": {
                row.futures_instrument_id: row for row in funding_rows if row.futures_instrument_id
            },
            "availability": availability,
            "symbol": "",
            "spot_exchange": "",
            "futures_exchange": "",
            "message": message,
            "error": error,
        },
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
    execution_mode: str = ExecutionMode.TAKER.value,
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
    market = await RouteMarketSnapshotRepository(services.db).get_snapshot(route_id)
    funding_rows = await FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    ).table_rows(
        window_days=14,
        sort="base_asset",
        direction="asc",
        limit=1000,
        exchange=route.futures_exchange,
    )
    funding = next(
        (
            row
            for row in funding_rows
            if row.futures_instrument_id == route.futures_instrument_id
        ),
        None,
    )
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
        spot_budget = format_decimal(default_budget)
    if leverage is None:
        futures_allocation = allocations_by_exchange.get(route.futures_exchange)
        leverage = str(futures_allocation.futures_leverage if futures_allocation else 2)
    if fee_deduction_asset is None:
        fee_deduction_asset = services.settings.spot_fee_deduction_asset.value
    if adverse_basis_change_percent is None:
        adverse_basis_change_percent = format_decimal(
            services.settings.adverse_basis_change_rate * Decimal("100")
        )
    return templates.TemplateResponse(
        request,
        "route_detail.html",
        {
            "active": "routes",
            "route": route,
            "market": market,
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
    execution_mode: str = Form(ExecutionMode.TAKER.value),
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
            execution_mode=ExecutionMode(execution_mode),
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
        execution_mode=execution_mode,
        fee_deduction_asset=fee_deduction_asset,
        error=error,
    )


@router.post("/routes/{route_id}/economics", response_class=HTMLResponse)
async def economics_route_detail(
    request: Request,
    route_id: int,
    spot_budget: str = Form(...),
    leverage: str = Form(...),
    execution_mode: str = Form(ExecutionMode.TAKER.value),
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
            execution_mode=ExecutionMode(execution_mode),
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
        execution_mode=execution_mode,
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
    execution_mode: str = Form(ExecutionMode.TAKER.value),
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
            execution_mode=ExecutionMode(execution_mode),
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
        )
        position = _position_context_from_sizing(sizing)
        exit_preview = await persistence_service.exit_preview(
            route_id,
            position=position,
            execution_mode=ExecutionMode(execution_mode),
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
        execution_mode=execution_mode,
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


def _parse_non_negative_decimal(value: str, label: str) -> Decimal:
    try:
        parsed = Decimal(value.strip())
    except (AttributeError, InvalidOperation) as exc:
        raise ValueError(f"{label}: нужно десятичное число.") from exc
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
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "active": "settings",
            "settings": trading_settings,
            "message": None,
            "error": None,
        },
    )


@router.post("/settings", response_class=HTMLResponse)
async def update_settings(
    request: Request,
    total_capital: str = Form(...),
    spot_budget: str = Form(...),
    futures_margin_budget: str = Form(...),
    futures_leverage: str = Form(...),
    quote_asset: str = Form(...),
    spot_maker_base_fee: str = Form(...),
    spot_taker_base_fee: str = Form(...),
    futures_maker_base_fee: str = Form(...),
    futures_taker_base_fee: str = Form(...),
    fee_discount: str = Form(...),
    exit_negative_events_threshold: str = Form("3"),
    exit_min_positive_persistence: str = Form("50"),
    exit_short_window_events: str = Form("3"),
    watch_short_mean_threshold: str = Form("0.005"),
    funding_trend_tolerance: str = Form("0.005"),
) -> Response:
    services = _services(request)
    current_settings = await services.settings_repo.get()
    message = None
    error = None
    status_code = 200
    try:
        next_settings = SettingsService().build_settings(
            total_capital=total_capital,
            spot_budget=spot_budget,
            futures_margin_budget=futures_margin_budget,
            futures_leverage=futures_leverage,
            quote_asset=quote_asset,
            spot_maker_base_fee_percent=spot_maker_base_fee,
            spot_taker_base_fee_percent=spot_taker_base_fee,
            futures_maker_base_fee_percent=futures_maker_base_fee,
            futures_taker_base_fee_percent=futures_taker_base_fee,
            fee_discount_percent=fee_discount,
            default_execution_mode=current_settings.default_execution_mode.value,
            exit_negative_events_threshold=exit_negative_events_threshold,
            exit_min_positive_persistence_percent=exit_min_positive_persistence,
            exit_short_window_events=exit_short_window_events,
            watch_short_mean_threshold_percent=watch_short_mean_threshold,
            funding_trend_tolerance_percent=funding_trend_tolerance,
        )
        await services.settings_repo.update(next_settings)
        current_settings = next_settings
        message = "Настройки сохранены."
    except SettingsValidationError as exc:
        error = str(exc)
        status_code = 400

    if not _is_htmx(request) and error is None:
        return RedirectResponse("/settings", status_code=303)
    template = "partials/settings_form.html" if _is_htmx(request) else "settings.html"
    return templates.TemplateResponse(
        request,
        template,
        {
            "active": "settings",
            "settings": current_settings,
            "message": message,
            "error": error,
        },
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
    symbols = await services.symbols.list_symbols(page_size=PAGE_SIZE)
    funding_rows = await FundingReportService(
        services.settings_repo,
        FundingStatisticsRepository(services.db),
        FundingSyncRepository(services.db),
    ).table_rows(window_days=14, sort="base_asset", direction="asc", limit=1000)
    return templates.TemplateResponse(
        request,
        "partials/symbol_table.html",
        {
            "active": "symbols",
            "symbols": symbols,
            "funding_by_asset": {row.base_asset: row for row in funding_rows},
            "quote_asset": settings.quote_asset,
            "search": "",
            "filter_name": "all",
            "sort": "funding_14d_stability",
            "direction": "desc",
            "message": message,
            "error": error,
        },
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


async def _funding_context(
    request: Request,
    *,
    sort: str = "stability",
    direction: str = "desc",
    exchange: str = "",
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
    rows = await report.table_rows(
        window_days=14,
        sort=sort,
        direction=direction,
        limit=200,
        exchange=parsed_exchange,
    )
    return {
        "active": "funding",
        "summary": summary,
        "rows": rows,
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
