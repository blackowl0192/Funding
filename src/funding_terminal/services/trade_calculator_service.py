from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from time import perf_counter
from uuid import uuid4

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange, ExecutionMode, MarketType, RouteStatus
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    current_funding_quality,
    ensure_utc,
)
from funding_terminal.domain.market import calculate_spread_rate, order_book_is_fresh
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.domain.stable_funding import ScannerFilters, StableVenue
from funding_terminal.domain.trade_calculator import (
    CalculationStatus,
    ContractUnits,
    TradeCalculation,
    TradeParameters,
)
from funding_terminal.domain.trade_economics import TradeEconomicsResult
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.exchange.request_metrics import capture_public_requests
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import FundingCurrentRepository
from funding_terminal.repositories.stable_funding_repository import StableFundingRepository
from funding_terminal.services.hedge_sizing_service import HedgeSizingContext, HedgeSizingService
from funding_terminal.services.market_service import OrderBookService
from funding_terminal.services.stable_funding_service import StableFundingService
from funding_terminal.services.trade_budget_service import TradeBudgetService


@dataclass(frozen=True, slots=True)
class CalculatorInputs:
    routes: tuple[StrategyRoute, ...]
    instruments: dict[int, ExchangeInstrumentRecord]
    allocations: dict[Exchange, ExchangeCapitalAllocation]
    fees: tuple[FeeSchedule, ...]
    funding: dict[int, StableVenue]
    revision: int


@dataclass(frozen=True, slots=True)
class CachedCalculation:
    result: TradeCalculation
    input_signature: str
    economics: TradeEconomicsResult | None = None


def selected_fee(
    fees: tuple[FeeSchedule, ...],
    route: StrategyRoute,
    market: MarketType,
) -> FeeSchedule | None:
    exchange = route.spot_exchange if market == MarketType.SPOT else route.futures_exchange
    return next(
        (
            fee
            for fee in fees
            if fee.execution_broker == route.execution_broker
            and fee.exchange == exchange
            and fee.market_type == market
        ),
        None,
    )


def fee_is_confirmed(fee: FeeSchedule | None) -> bool:
    return bool(
        fee is not None
        and not fee.fee_review_required
        and fee.discount_rate == 0
        and all(
            value.is_finite() and 0 <= value < 1
            for value in (fee.effective_maker_fee, fee.effective_taker_fee)
        )
    )


def fee_rate(fee: FeeSchedule, mode: ExecutionMode) -> Decimal:
    return fee.effective_maker_fee if mode == ExecutionMode.MAKER else fee.effective_taker_fee


def route_issues(
    route: StrategyRoute,
    instruments: dict[int, ExchangeInstrumentRecord],
    *,
    now: datetime,
    metadata_stale_seconds: int,
) -> tuple[str, ...]:
    spot, future = (
        instruments.get(route.spot_instrument_id),
        instruments.get(route.futures_instrument_id),
    )
    if spot is None or future is None:
        return ("Спецификация выбранных инструментов недоступна.",)
    if (
        route.id is None
        or route.route_status != RouteStatus.ACTIVE
        or not route.route_eligible
        or not spot.is_active
        or not future.is_active
    ):
        return ("Выбранный торговый маршрут неактивен.",)
    if (
        spot.exchange != route.spot_exchange
        or future.exchange != route.futures_exchange
        or spot.exchange_symbol != route.spot_symbol
        or future.exchange_symbol != route.futures_symbol
        or spot.market_type != MarketType.SPOT
        or future.market_type != MarketType.PERPETUAL
        or future.contract_type != "PERPETUAL"
        or future.margin_asset != "USDT"
        or spot.quote_asset != "USDT"
        or future.quote_asset != "USDT"
        or route.quote_asset != "USDT"
        or spot.base_asset != route.base_asset
        or future.base_asset != route.base_asset
    ):
        return ("Идентификаторы, активы или единицы инструментов не согласованы с маршрутом.",)
    # This is a rejection of unknown specifications, NOT a multiplier inferred
    # from the symbol. Ordinary native USDT-linear quantities use the API base unit.
    standard_symbol = f"{route.base_asset}USDT"
    if (
        spot.exchange_symbol != standard_symbol
        or future.exchange_symbol != standard_symbol
        or re.match(r"^(?:1000|10000|100000|1000000)[A-Z]", route.base_asset)
    ):
        return ("Контрактный множитель не подтверждён; расчёт такого инструмента заблокирован.",)
    for instrument in (spot, future):
        if (
            instrument.metadata_updated_at is None
            or not -5
            <= (now - ensure_utc(instrument.metadata_updated_at)).total_seconds()
            <= metadata_stale_seconds
        ):
            return ("Метаданные инструмента устарели или время их получения неизвестно.",)
        for value in (instrument.quantity_step_size, instrument.price_tick_size):
            if value is None or not value.is_finite() or value <= 0:
                return ("Шаг количества или цены инструмента неизвестен либо невалиден.",)
        for value in (instrument.minimum_quantity, instrument.minimum_notional):
            if value is None or not value.is_finite() or value < 0:
                return ("Минимальные ограничения инструмента не подтверждены.",)
    return ()


class SimpleTradeCalculator:
    def __init__(
        self,
        db: Database,
        registry: ExchangeAdapterRegistry,
        settings: Settings,
        scanner: StableFundingService,
    ) -> None:
        self.db, self.settings, self.scanner = db, settings, scanner
        self.routes = StrategyRouteRepository(db)
        self.instruments = ExchangeInstrumentRepository(db)
        self.allocations = CapitalAllocationRepository(db)
        self.fees = FeeScheduleRepository(db)
        self.current = FundingCurrentRepository(db)
        self.history = StableFundingRepository(db)
        self._prepared_routes: dict[int, StrategyRoute] = {}
        self.books = OrderBookService(
            registry,
            self.routes,
            stale_seconds=settings.market_data_stale_seconds,
            prepared_routes=self._prepared_routes,
        )
        self.sizing = HedgeSizingService(
            registry,
            self.routes,
            self.instruments,
            self.allocations,
            self.fees,
            settings,
            order_books=self.books,
        )
        self.budgets = TradeBudgetService(self.sizing)
        self.results: OrderedDict[str, CachedCalculation] = OrderedDict()

    async def revision(self) -> int:
        revision = await self.db.fetchval("SELECT revision FROM configuration_revision WHERE id=1")
        if revision is None:
            raise FundingTerminalError("Версия финансовых настроек недоступна.")
        return int(revision)

    async def load_inputs(self, asset: str) -> CalculatorInputs:
        before = await self.revision()
        routes = await self.routes.list_routes(base_asset=asset, eligible_only=True)
        ids = tuple(
            {
                value
                for route in routes
                for value in (route.spot_instrument_id, route.futures_instrument_id)
            }
        )
        instruments = {
            item.id: item for item in await self.instruments.get_by_ids(ids) if item.id is not None
        }
        fees = await self.fees.list_schedules()
        allocations = {
            item.exchange: item
            for item in await self.allocations.list_allocations()
            if item.enabled
        }
        saved = await self.scanner.scan(ScannerFilters())
        if before != await self.revision():
            raise FundingTerminalError("Финансовые настройки изменились. Повторите расчёт.")
        self._prepared_routes.update({route.id: route for route in routes if route.id is not None})
        return CalculatorInputs(
            routes,
            instruments,
            allocations,
            fees,
            {item.instrument_id: item for item in saved.venues if item.base_asset == asset},
            before,
        )

    def remember(
        self,
        result: TradeCalculation,
        signature: str,
        *,
        economics: TradeEconomicsResult | None = None,
    ) -> None:
        self.results[result.token] = CachedCalculation(result, signature, economics)
        while len(self.results) > 64:
            self.results.popitem(last=False)

    async def validity(
        self, token: str, signature: str, *, for_copy: bool = True
    ) -> tuple[bool, str]:
        cached = self.results.get(token)
        if cached is None or signature != cached.input_signature:
            return False, "Параметры изменились или расчёт отсутствует. Рассчитайте заново."
        result = cached.result
        if result.expires_at is None or datetime.now(UTC) >= result.expires_at:
            return False, "Расчёт устарел. Обновите рыночные данные."
        if result.configuration_revision != await self.revision():
            return False, "Финансовые настройки изменились. Рассчитайте заново."
        if result.route is None or result.route.id is None:
            return False, "Маршрут расчёта отсутствует."
        if await self.routes.get_route(result.route.id) != result.route:
            return False, "Торговый маршрут изменился. Рассчитайте заново."
        current = {
            item.id: item
            for item in await self.instruments.get_by_ids(
                (result.route.spot_instrument_id, result.route.futures_instrument_id),
            )
        }
        if (
            current.get(result.route.spot_instrument_id) != result.spot_instrument
            or current.get(result.route.futures_instrument_id) != result.futures_instrument
        ):
            return False, "Спецификация инструмента изменилась. Рассчитайте заново."
        if for_copy and not result.instruction_ready:
            return False, "Расчёт не является готовой инструкцией."
        if cached.economics is not None:
            if for_copy and not cached.economics.instruction_ready:
                return False, "Экономический сценарий условный или данные не подтверждены."
            fees = await self.fees.list_schedules()
            if (
                selected_fee(fees, result.route, MarketType.SPOT) != result.spot_fee
                or selected_fee(fees, result.route, MarketType.PERPETUAL) != result.futures_fee
            ):
                return False, "Комиссии изменились. Обновите расчёт."
            accounts = {
                row.exchange: row
                for row in await self.allocations.list_allocations()
                if row.enabled
            }
            spot_account = accounts.get(result.route.spot_exchange)
            future_account = accounts.get(result.route.futures_exchange)
            if (
                result.budget is None
                or spot_account is None
                or future_account is None
                or spot_account.spot_capital_usdt != result.budget.spot_account_available
                or future_account.futures_capital_usdt != result.budget.futures_account_available
            ):
                return False, "Лимиты счетов изменились. Обновите расчёт."
            native = await self.current.get(
                result.route.symbol_id, futures_instrument_id=result.route.futures_instrument_id
            )
            failed = await self.history.provider_failures()
            failure_at = failed.get(result.route.futures_exchange)
            if (
                native is not None
                and failure_at is not None
                and (native.updated_at is None or native.updated_at <= failure_at)
            ):
                native = replace(native, updated_at=None)
            saved = result.funding.current if result.funding else None
            expected_quality = current_funding_quality(
                saved,
                now=cached.economics.evaluated_at,
                stale_seconds=self.settings.current_funding_stale_seconds,
            )
            if (
                _funding_signature(native) != _funding_signature(saved)
                or current_funding_quality(
                    native, stale_seconds=self.settings.current_funding_stale_seconds
                )
                != expected_quality
            ):
                return False, "Funding или расписание изменились либо устарели. Обновите расчёт."
            if result.history_version is not None:
                versions = await self.history.event_versions((result.route.futures_instrument_id,))
                version = versions.get(result.route.futures_instrument_id, (0, 0))
                if result.history_version != (str(datetime.now(UTC).date()), *version):
                    return False, "История funding обновилась. Обновите расчёт."
            if result.configuration_revision != await self.revision():
                return False, "Финансовые настройки изменились во время проверки."
        return True, ""

    async def calculate(
        self,
        asset: str,
        parameters: TradeParameters,
        *,
        compare: bool = False,
    ) -> tuple[TradeCalculation, ...]:
        async with self.db.job_lock(f"simple-trade:{asset}"):
            inputs = await self.load_inputs(asset)
            target = next(
                (
                    route
                    for route in inputs.routes
                    if route.spot_exchange == parameters.spot_exchange
                    and route.futures_instrument_id == parameters.futures_instrument_id
                ),
                None,
            )
            if target is None:
                return (
                    self._failure(
                        asset,
                        parameters,
                        inputs.revision,
                        "Выбранный Spot/Futures маршрут недоступен.",
                    ),
                )
            selected = [target]
            if compare:
                keys = {(target.spot_exchange, target.futures_exchange)}
                for route in sorted(
                    inputs.routes,
                    key=lambda item: (
                        item.futures_instrument_id != parameters.futures_instrument_id,
                        item.spot_exchange.value,
                        item.futures_exchange.value,
                        item.futures_instrument_id,
                    ),
                ):
                    key = route.spot_exchange, route.futures_exchange
                    if key not in keys and len(selected) < 4:
                        keys.add(key)
                        selected.append(route)
            results: list[TradeCalculation] = []
            for route in selected:
                scoped = parameters.model_copy(
                    update={
                        "spot_exchange": route.spot_exchange,
                        "futures_instrument_id": route.futures_instrument_id,
                    }
                )
                results.append(await self._calculate(asset, scoped, route, inputs))
            if inputs.revision != await self.revision():
                results = [
                    replace(
                        result,
                        status="STALE",
                        assumptions_confirmed=False,
                        warnings=result.warnings + ("Финансовые настройки изменились.",),
                    )
                    for result in results
                ]
            now = datetime.now(UTC)
            results = [
                replace(
                    result,
                    status="STALE",
                    assumptions_confirmed=False,
                    warnings=result.warnings + ("Стаканы устарели до завершения расчёта.",),
                )
                if result.expires_at is not None and result.expires_at <= now
                else result
                for result in results
            ]
            return tuple(results)

    async def _calculate(
        self,
        asset: str,
        parameters: TradeParameters,
        route: StrategyRoute,
        inputs: CalculatorInputs,
    ) -> TradeCalculation:
        started = perf_counter()
        with capture_public_requests() as requests:
            try:
                result = await self._calculate_checked(asset, parameters, route, inputs)
            except (FundingTerminalError, ValueError, DecimalException) as exc:
                message = str(exc)
                result = self._failure(
                    asset,
                    parameters,
                    inputs.revision,
                    message,
                    route=route,
                    status="STALE" if "stale" in message.lower() else "UNAVAILABLE",
                )
        return replace(
            result,
            http_attempts=tuple(sorted(requests.attempts.items())),
            duration_seconds=Decimal(str(perf_counter() - started)),
        )

    async def _calculate_checked(
        self,
        asset: str,
        parameters: TradeParameters,
        route: StrategyRoute,
        inputs: CalculatorInputs,
    ) -> TradeCalculation:
        now = datetime.now(UTC)
        issues = route_issues(
            route,
            inputs.instruments,
            now=now,
            metadata_stale_seconds=self.settings.collector_metadata_seconds,
        )
        native_funding = inputs.funding.get(route.futures_instrument_id)
        if native_funding is None or route.spot_exchange not in native_funding.spot_exchanges:
            issues += ("Активная доступность выбранных рынков не подтверждена.",)
        elif (
            native_funding.exchange != route.futures_exchange
            or native_funding.futures_symbol != route.futures_symbol
            or (
                native_funding.current is not None
                and (
                    native_funding.current.exchange != route.futures_exchange
                    or native_funding.current.futures_instrument_id != route.futures_instrument_id
                )
            )
        ):
            issues += ("Источник funding не соответствует выбранному Futures-инструменту.",)
        if issues:
            return self._failure(asset, parameters, inputs.revision, *issues, route=route)
        assert native_funding is not None
        if route.spot_exchange != route.futures_exchange and not parameters.cross_asset_confirmed:
            return self._failure(
                asset,
                parameters,
                inputs.revision,
                "Подтвердите в Tiger идентичность актива и единиц двух бирж.",
                route=route,
            )
        spot_fee, future_fee = (
            selected_fee(inputs.fees, route, market)
            for market in (MarketType.SPOT, MarketType.PERPETUAL)
        )
        if not fee_is_confirmed(spot_fee) or not fee_is_confirmed(future_fee):
            return self._failure(
                asset,
                parameters,
                inputs.revision,
                "Комиссии выбранных рынков не подтверждены. Проверьте настройки.",
                route=route,
                status="FEES_NOT_CONFIGURED",
            )
        assert spot_fee is not None and future_fee is not None
        if (
            route.futures_exchange == Exchange.BYBIT
            and parameters.bybit_order_cost_fee_rate is None
        ):
            return self._failure(
                asset,
                parameters,
                inputs.revision,
                "Укажите Non-VIP Taker ставку для резервирования Order Cost Bybit.",
                route=route,
                status="FEES_NOT_CONFIGURED",
            )
        spot_account = inputs.allocations.get(route.spot_exchange)
        future_account = inputs.allocations.get(route.futures_exchange)
        if (
            spot_account is None
            or future_account is None
            or spot_account.spot_capital_usdt <= 0
            or future_account.futures_capital_usdt <= parameters.reserve
        ):
            return self._failure(
                asset,
                parameters,
                inputs.revision,
                "Недостаточно средств на выбранном Spot или Futures счёте с резервом.",
                route=route,
                status="INSUFFICIENT_CAPITAL",
            )
        if route.id is None:
            raise FundingTerminalError("Идентификатор маршрута отсутствует.")
        for cached in reversed(self.results.values()):
            previous = cached.result
            if (
                previous.status in {"CALCULATED", "WARNING"}
                and previous.parameters == parameters
                and previous.route == route
                and previous.configuration_revision == inputs.revision
                and previous.computation is not None
                and previous.budget is not None
                and previous.expires_at is not None
                and previous.expires_at > now
                and previous.spot_instrument == inputs.instruments[route.spot_instrument_id]
                and previous.futures_instrument == inputs.instruments[route.futures_instrument_id]
                and previous.spot_fee == spot_fee
                and previous.futures_fee == future_fee
                and previous.budget.spot_account_available == spot_account.spot_capital_usdt
                and previous.budget.futures_account_available == future_account.futures_capital_usdt
            ):
                reuse_warnings = tuple(w for w in previous.warnings if not w.startswith("Funding "))
                if (
                    current_funding_quality(
                        native_funding.current,
                        stale_seconds=self.settings.current_funding_stale_seconds,
                    )
                    != DataQuality.GOOD
                ):
                    reuse_warnings += (
                        "Funding выбранной Futures биржи устарел или недоступен; "
                        "доход не оценивался.",
                    )
                return replace(
                    previous,
                    token=uuid4().hex,
                    funding=native_funding,
                    history_version=self.scanner.history_version(route.futures_instrument_id),
                    status="WARNING" if reuse_warnings else "CALCULATED",
                    warnings=reuse_warnings,
                    sizing_reused=True,
                )
        preview = await self.books.analyze_route(
            route.id,
            spot_budget=min(
                parameters.working_capital,
                spot_account.spot_capital_usdt,
            ),
        )
        for book, exchange, market, symbol in (
            (preview.spot, route.spot_exchange, MarketType.SPOT, route.spot_symbol),
            (preview.futures, route.futures_exchange, MarketType.PERPETUAL, route.futures_symbol),
        ):
            if (
                book.exchange != exchange
                or book.market_type != market
                or book.symbol != symbol
                or not book.bids
                or not book.asks
                or any(
                    not level.price.is_finite()
                    or not level.quantity.is_finite()
                    or level.price <= 0
                    or level.quantity <= 0
                    for level in (*book.bids, *book.asks)
                )
                or calculate_spread_rate(
                    max(row.price for row in book.bids), min(row.price for row in book.asks)
                )
                is None
            ):
                raise FundingTerminalError("Котировки или единицы выбранного стакана невалидны.")
        context = HedgeSizingContext(
            inputs.instruments[route.spot_instrument_id],
            inputs.instruments[route.futures_instrument_id],
            spot_account,
            future_account,
            spot_fee,
        )
        outcome = await self.budgets.size(
            route,
            context,
            parameters,
            futures_fee_rate=fee_rate(future_fee, parameters.futures_execution),
            futures_taker_rate=future_fee.effective_taker_fee,
        )
        if outcome.computation is None or outcome.budget is None:
            failure = self._failure(
                asset,
                parameters,
                inputs.revision,
                "Допустимый исполнимый хедж для бюджета не сформирован.",
                route=route,
                status=outcome.status,
            )
            return replace(
                failure,
                computation=outcome.computation,
                funding=native_funding,
                spot_fee=spot_fee,
                futures_fee=future_fee,
            )
        computation = outcome.computation
        books = (computation.analysis.spot, computation.analysis.futures)
        timestamps = [
            ensure_utc(value)
            for book in books
            for value in (book.received_at, book.exchange_timestamp)
            if value is not None
        ]
        expires_at = min(timestamps) + timedelta(seconds=self.settings.market_data_stale_seconds)
        if not all(
            order_book_is_fresh(book, stale_seconds=self.settings.market_data_stale_seconds)
            for book in books
        ):
            return self._failure(
                asset,
                parameters,
                inputs.revision,
                "Стаканы устарели во время расчёта.",
                route=route,
                status="STALE",
            )
        warnings = list(outcome.warnings)
        bybit_confirmed = (
            route.futures_exchange != Exchange.BYBIT or parameters.bybit_order_cost_confirmed
        )
        if not bybit_confirmed:
            warnings.append(
                "Order Cost Bybit предварительный: ставка резервирования не подтверждена."
            )
        if (
            native_funding
            and current_funding_quality(
                native_funding.current, stale_seconds=self.settings.current_funding_stale_seconds
            )
            != DataQuality.GOOD
        ):
            warnings.append(
                "Funding выбранной Futures биржи устарел или недоступен; доход не оценивался."
            )
        result = TradeCalculation(
            asset,
            parameters,
            "WARNING" if warnings else outcome.status,
            datetime.now(UTC),
            inputs.revision,
            route,
            computation,
            outcome.budget,
            spot_fee,
            future_fee,
            ContractUnits(asset, Decimal(1), "USDT-linear API base-quantity metadata", True),
            native_funding,
            expires_at,
            bybit_confirmed,
            tuple(warnings),
        )
        return replace(
            result,
            spot_instrument=context.spot_instrument,
            futures_instrument=context.futures_instrument,
            history_version=self.scanner.history_version(route.futures_instrument_id),
        )

    @staticmethod
    def _failure(
        asset: str,
        parameters: TradeParameters,
        revision: int,
        *warnings: str,
        route: StrategyRoute | None = None,
        status: CalculationStatus = "UNAVAILABLE",
    ) -> TradeCalculation:
        return TradeCalculation(
            asset,
            parameters,
            status,
            datetime.now(UTC),
            revision,
            route=route,
            warnings=tuple(warnings),
        )


def _funding_signature(current: FundingCurrent | None) -> tuple[object, ...] | None:
    if current is None:
        return None
    return (
        current.exchange,
        current.futures_instrument_id,
        current.futures_symbol,
        current.last_funding_rate,
        current.funding_interval_hours,
        current.next_funding_time,
    )
