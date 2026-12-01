from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    FeeDeductionAsset,
    HedgeSizingStatus,
    MarketType,
)
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.hedge_sizing import (
    CapitalInput,
    HedgeSizingInput,
    HedgeSizingResult,
    InstrumentFilterInput,
    calculate_max_feasible_hedge,
    floor_to_step,
    spot_trade_quote_budget_for_cap,
)
from funding_terminal.domain.market import (
    OrderBookAnalysis,
    calculate_entry_basis_rate,
    estimate_buy_by_base_quantity,
    estimate_sell_by_base_quantity,
)
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.services.market_service import OrderBookService
from funding_terminal.services.settings_service import format_decimal

MAX_SOLVER_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class HedgeSizingComputation:
    route: StrategyRoute
    analysis: OrderBookAnalysis
    result: HedgeSizingResult


class HedgeSizingService:
    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        routes: StrategyRouteRepository,
        instruments: ExchangeInstrumentRepository,
        capital_allocations: CapitalAllocationRepository,
        fee_schedules: FeeScheduleRepository,
        settings: Settings,
        *,
        order_books: OrderBookService | None = None,
    ) -> None:
        self._registry = registry
        self._routes = routes
        self._instruments = instruments
        self._capital_allocations = capital_allocations
        self._fee_schedules = fee_schedules
        self._settings = settings
        self._order_books = order_books

    async def size_route(
        self,
        route_id: int,
        *,
        spot_budget: Decimal | None = None,
        leverage: int | None = None,
        execution_mode: ExecutionMode = ExecutionMode.TAKER,
        fee_deduction_asset: FeeDeductionAsset | None = None,
        limit: int = 100,
    ) -> HedgeSizingComputation:
        route = await self._route(route_id)
        context = await self._context(route)
        return await self.size_prepared_route(
            route, context, spot_budget=spot_budget, leverage=leverage,
            execution_mode=execution_mode, fee_deduction_asset=fee_deduction_asset, limit=limit,
        )

    async def size_prepared_route(
        self,
        route: StrategyRoute,
        context: HedgeSizingContext,
        *,
        spot_budget: Decimal | None = None,
        leverage: int | None = None,
        execution_mode: ExecutionMode = ExecutionMode.TAKER,
        fee_deduction_asset: FeeDeductionAsset | None = None,
        limit: int = 100,
    ) -> HedgeSizingComputation:
        """Reuse sizing with an immutable, transaction-local capital snapshot."""
        route_id = route.id
        if route_id is None:
            raise FundingTerminalError("A persisted route ID is required for sizing.")
        spot_capital = context.spot_capital
        futures_capital = context.futures_capital
        selected_leverage = leverage or futures_capital.futures_leverage
        if selected_leverage not in {1, 2}:
            raise FundingTerminalError("Futures leverage must be 1x or 2x in Stage 3.5.")
        spot_fee_rate = _effective_fee(context.spot_fee, execution_mode)
        deduction_asset = fee_deduction_asset or self._settings.spot_fee_deduction_asset
        spot_budget_available = _spot_budget_available(
            spot_capital,
            spot_budget,
        )
        if spot_budget_available <= 0:
            raise FundingTerminalError("No spot budget is available for this route.")
        candidate_trade_budget = spot_trade_quote_budget_for_cap(
            spot_budget_available,
            spot_fee_rate,
            deduction_asset,
        )
        last_computation: HedgeSizingComputation | None = None
        candidate_spot_quantity: Decimal | None = None
        solver_warnings: list[str] = []
        order_books = self._order_books or OrderBookService(
            self._registry, self._routes, stale_seconds=self._settings.market_data_stale_seconds
        )
        for _ in range(MAX_SOLVER_ATTEMPTS):
            analysis = await order_books.analyze_route(
                route_id,
                spot_budget=candidate_trade_budget,
                limit=limit,
            )
            gross_quantity = (
                candidate_spot_quantity
                if candidate_spot_quantity is not None
                else floor_to_step(
                    analysis.spot_estimate.filled_base_quantity,
                    context.spot_instrument.quantity_step_size,
                )
            )
            if gross_quantity > 0:
                net_quantity = (
                    gross_quantity * (Decimal("1") - spot_fee_rate)
                    if deduction_asset == FeeDeductionAsset.BASE
                    else gross_quantity
                )
                analysis = _price_quantities(analysis, gross_quantity, net_quantity)
            analysis, result = _executable_sizing(
                HedgeSizingInput(
                    route_id=route_id,
                    spot_exchange=route.spot_exchange,
                    futures_exchange=route.futures_exchange,
                    spot_budget_requested=spot_budget or spot_budget_available,
                    spot_budget_available=spot_budget_available,
                    spot_execution=analysis.spot_estimate,
                    futures_execution=analysis.futures_estimate,
                    spot_capital=_capital_input(spot_capital),
                    futures_capital=_capital_input(futures_capital),
                    spot_filter=_instrument_filter(context.spot_instrument),
                    futures_filter=_instrument_filter(context.futures_instrument),
                    spot_fee_rate=spot_fee_rate,
                    fee_deduction_asset=deduction_asset,
                    leverage=selected_leverage,
                    max_hedge_mismatch_rate=self._settings.max_hedge_mismatch_rate,
                    execution_mode=execution_mode,
                ),
                analysis,
            )
            if solver_warnings:
                result = replace(result, warnings=result.warnings + tuple(solver_warnings))
            last_computation = HedgeSizingComputation(route, analysis, result)
            suggested_quantity = result.suggested_spot_base_quantity
            if (
                suggested_quantity is not None
                and result.status
                in {
                    HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH,
                    HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
                }
                and 0 < suggested_quantity < gross_quantity
            ):
                reduced = estimate_buy_by_base_quantity(analysis.spot, suggested_quantity)
                if reduced.fully_fillable and 0 < reduced.quote_used < candidate_trade_budget:
                    candidate_trade_budget = reduced.quote_used
                    candidate_spot_quantity = suggested_quantity
                    if not solver_warnings:
                        solver_warnings.append("Spot size reduced to match Futures lot size.")
                    continue
            suggested = result.suggested_spot_trade_quote_budget
            if (
                suggested is None
                or result.status
                not in {
                    HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN,
                    HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
                    HedgeSizingStatus.LIMITED_BY_SPOT_CAPITAL,
                }
                or suggested >= candidate_trade_budget
            ):
                return last_computation
            candidate_trade_budget = suggested
            candidate_spot_quantity = None
        if last_computation is None:
            raise FundingTerminalError("Sizing solver did not produce a result.")
        return last_computation

    async def _route(self, route_id: int) -> StrategyRoute:
        route = await self._routes.get_route(route_id)
        if route is None:
            raise FundingTerminalError(f"Route {route_id} not found.")
        return route

    async def _context(self, route: StrategyRoute) -> HedgeSizingContext:
        instrument_rows = await self._instruments.get_by_ids(
            (route.spot_instrument_id, route.futures_instrument_id)
        )
        instruments = {item.id: item for item in instrument_rows if item.id is not None}
        spot_instrument = instruments.get(route.spot_instrument_id)
        futures_instrument = instruments.get(route.futures_instrument_id)
        if spot_instrument is None or futures_instrument is None:
            raise FundingTerminalError("Route instrument filters are unavailable.")
        for instrument in (spot_instrument, futures_instrument):
            step = instrument.quantity_step_size
            if step is None or not step.is_finite() or step <= 0:
                raise FundingTerminalError("Instrument quantity step is unavailable or invalid.")
            for minimum in (instrument.minimum_quantity, instrument.minimum_notional):
                if minimum is not None and (not minimum.is_finite() or minimum < 0):
                    raise FundingTerminalError("Instrument minimum filter is invalid.")
        capital_rows = await self._capital_allocations.list_allocations()
        capital_by_exchange = {item.exchange: item for item in capital_rows if item.enabled}
        spot_capital = capital_by_exchange.get(route.spot_exchange)
        futures_capital = capital_by_exchange.get(route.futures_exchange)
        if spot_capital is None or futures_capital is None:
            raise FundingTerminalError("Route exchange capital allocation is unavailable.")
        fee_rows = await self._fee_schedules.list_schedules()
        spot_fee = _fee_schedule(
            fee_rows,
            route.execution_broker,
            route.spot_exchange,
            MarketType.SPOT,
        )
        if spot_fee is None:
            raise FundingTerminalError("Spot fee schedule is unavailable.")
        if spot_fee.fee_review_required:
            raise FundingTerminalError("Spot fee schedule is not configured.")
        return HedgeSizingContext(
            spot_instrument=spot_instrument,
            futures_instrument=futures_instrument,
            spot_capital=spot_capital,
            futures_capital=futures_capital,
            spot_fee=spot_fee,
        )


def _price_quantities(
    analysis: OrderBookAnalysis,
    spot_quantity: Decimal,
    futures_quantity: Decimal,
) -> OrderBookAnalysis:
    spot = estimate_buy_by_base_quantity(analysis.spot, spot_quantity)
    futures = estimate_sell_by_base_quantity(analysis.futures, futures_quantity)
    return replace(
        analysis,
        spot_estimate=spot,
        futures_estimate=futures,
        executable_vwap_basis_rate=calculate_entry_basis_rate(
            spot_entry_price=spot.vwap_price,
            futures_entry_price=futures.vwap_price,
        ),
    )


def _executable_sizing(
    sizing_input: HedgeSizingInput,
    analysis: OrderBookAnalysis,
) -> tuple[OrderBookAnalysis, HedgeSizingResult]:
    # A rounded-up short can consume another book level or exceed available depth.
    for _ in range(MAX_SOLVER_ATTEMPTS):
        result = calculate_max_feasible_hedge(sizing_input)
        if result.status != HedgeSizingStatus.FEASIBLE:
            return analysis, result
        if analysis.futures_estimate.requested_base_quantity == result.futures_quantity:
            return analysis, result
        analysis = _price_quantities(
            analysis,
            result.gross_spot_base_quantity,
            result.futures_quantity,
        )
        sizing_input = replace(
            sizing_input,
            spot_execution=analysis.spot_estimate,
            futures_execution=analysis.futures_estimate,
        )
    return analysis, replace(
        result,
        status=HedgeSizingStatus.INVALID_MARKET_DATA,
        fully_fillable=False,
        warnings=result.warnings + ("Exact quantity pricing did not converge safely.",),
    )


def format_hedge_sizing_lines(computation: HedgeSizingComputation) -> list[str]:
    result = computation.result
    route = computation.route
    lines = [
        f"route_id: {route.id}",
        f"route: {route.base_asset} {route.spot_exchange.value} spot -> "
        f"{route.futures_exchange.value} perpetual",
        f"status: {result.status.value}",
        f"spot_venue: {result.spot_exchange.value}",
        f"futures_venue: {result.futures_exchange.value}",
        f"spot_budget_requested: {_money(result.spot_budget_requested)}",
        f"spot_budget_available: {_money(result.spot_budget_available)}",
        f"spot_quote_used: {_money(result.spot_quote_used)}",
        f"spot_fee: {format_decimal(result.spot_fee)} {result.spot_fee_asset.value}",
        f"gross_spot_qty: {format_decimal(result.gross_spot_base_quantity)}",
        f"net_spot_qty: {format_decimal(result.net_spot_base_quantity)}",
        f"futures_short_qty: {format_decimal(result.futures_quantity)}",
        f"futures_notional: {_money(result.futures_notional)}",
        f"margin_required: {_money(result.futures_margin_required)}",
        f"margin_available: {_money(result.futures_margin_available)}",
        f"margin_remaining: {_money(result.futures_margin_remaining)}",
        f"leverage: {result.leverage}x",
        f"hedge_ratio: {_decimal_or_dash(result.hedge_ratio)}",
        f"delta_base: {format_decimal(result.delta_base)}",
        f"delta_notional: {_money(result.delta_notional)}",
        f"delta_mismatch: {_rate(result.delta_mismatch_rate)}",
        f"capital_used_spot: {_money(result.capital_used_spot)}",
        f"capital_used_futures: {_money(result.capital_used_futures)}",
        f"total_capital_used: {_money(result.total_capital_used)}",
        f"spot_free_capital: {_money(result.spot_free_capital)}",
        f"futures_free_capital: {_money(result.futures_free_capital)}",
        f"capital_bottleneck: {result.capital_bottleneck.value}",
        f"fully_fillable: {result.fully_fillable}",
    ]
    for warning in result.warnings:
        lines.append(f"warning: {warning}")
    return lines


@dataclass(frozen=True, slots=True)
class HedgeSizingContext:
    spot_instrument: ExchangeInstrumentRecord
    futures_instrument: ExchangeInstrumentRecord
    spot_capital: ExchangeCapitalAllocation
    futures_capital: ExchangeCapitalAllocation
    spot_fee: FeeSchedule


def _spot_budget_available(
    spot_capital: ExchangeCapitalAllocation,
    manual_budget: Decimal | None,
) -> Decimal:
    requested = manual_budget if manual_budget is not None else spot_capital.spot_budget_limit
    return min(requested, spot_capital.spot_capital_usdt)


def _capital_input(allocation: ExchangeCapitalAllocation) -> CapitalInput:
    return CapitalInput(
        exchange=allocation.exchange,
        available_capital_usdt=allocation.available_capital_usdt,
        spot_budget_limit=allocation.spot_budget_limit,
        futures_margin_budget_limit=allocation.futures_margin_budget_limit,
        reserve_usdt=allocation.reserve_usdt,
    )


def _instrument_filter(instrument: ExchangeInstrumentRecord) -> InstrumentFilterInput:
    return InstrumentFilterInput(
        quantity_step_size=instrument.quantity_step_size,
        minimum_quantity=instrument.minimum_quantity,
        minimum_notional=instrument.minimum_notional,
    )


def _fee_schedule(
    schedules: tuple[FeeSchedule, ...],
    execution_broker: ExecutionBroker,
    exchange: Exchange,
    market_type: MarketType,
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


def _effective_fee(schedule: FeeSchedule, mode: ExecutionMode) -> Decimal:
    if mode == ExecutionMode.MAKER:
        return schedule.effective_maker_fee
    return schedule.effective_taker_fee


def _money(value: Decimal) -> str:
    return f"{format_decimal(value)} USDT"


def _rate(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{format_decimal(value * Decimal('100'))}%"


def _decimal_or_dash(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format_decimal(value)
