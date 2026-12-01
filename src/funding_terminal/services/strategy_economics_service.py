from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from time import perf_counter

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    BasisScenario,
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    FeeDeductionAsset,
    FundingScenario,
    HedgeSizingStatus,
    MarketType,
)
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.funding import DataQuality, FundingTableRow, funding_inputs_quality
from funding_terminal.domain.hedge_sizing import HedgeSizingResult, spot_entry_fee_value
from funding_terminal.domain.market import order_book_is_fresh
from funding_terminal.domain.routes import FeeSchedule, StrategyRoute
from funding_terminal.domain.strategy_economics import (
    StrategyEconomicsInput,
    StrategyEconomicsResult,
    calculate_strategy_economics,
)
from funding_terminal.domain.trade_calculator import TradeCalculation
from funding_terminal.domain.trade_economics import (
    TradeEconomicsParameters,
    TradeEconomicsResult,
    calculate_trade_economics,
)
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.services.funding_service import FundingReportService
from funding_terminal.services.hedge_sizing_service import (
    HedgeSizingComputation,
    HedgeSizingService,
)
from funding_terminal.services.settings_service import format_decimal

CRITICAL_SIZING_STATUSES = frozenset(
    {
        HedgeSizingStatus.LIMITED_BY_SPOT_CAPITAL,
        HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN,
        HedgeSizingStatus.LIMITED_BY_SPOT_LIQUIDITY,
        HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
        HedgeSizingStatus.BELOW_MIN_NOTIONAL,
        HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH,
        HedgeSizingStatus.INVALID_MARKET_DATA,
        HedgeSizingStatus.INSTRUMENT_FILTER_ERROR,
    }
)


@dataclass(frozen=True, slots=True)
class StrategyEconomicsComputation:
    route: StrategyRoute
    sizing: HedgeSizingComputation
    funding: FundingTableRow | None
    economics: StrategyEconomicsResult


class StrategyEconomicsService:
    @staticmethod
    def calculate_prepared_trade(
        opening: TradeCalculation,
        parameters: TradeEconomicsParameters,
        *,
        current_stale_seconds: int,
        marginal_net_return_rate: Decimal = Decimal("0.001"),
    ) -> TradeEconomicsResult:
        started = perf_counter()
        result = calculate_trade_economics(
            opening,
            parameters,
            current_stale_seconds=current_stale_seconds,
            marginal_net_return_rate=marginal_net_return_rate,
        )
        return replace(result, duration_seconds=Decimal(str(perf_counter() - started)))

    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        routes: StrategyRouteRepository,
        instruments: ExchangeInstrumentRepository,
        capital_allocations: CapitalAllocationRepository,
        fee_schedules: FeeScheduleRepository,
        settings_repo: SettingsRepository,
        statistics_repo: FundingStatisticsRepository,
        sync_repo: FundingSyncRepository,
        settings: Settings,
    ) -> None:
        self._registry = registry
        self._routes = routes
        self._instruments = instruments
        self._capital_allocations = capital_allocations
        self._fee_schedules = fee_schedules
        self._settings_repo = settings_repo
        self._statistics_repo = statistics_repo
        self._sync_repo = sync_repo
        self._settings = settings

    async def calculate(
        self,
        route_id: int,
        *,
        spot_budget: Decimal,
        leverage: int,
        holding_days: Decimal,
        funding_scenario: FundingScenario = FundingScenario.BASE,
        basis_scenario: BasisScenario = BasisScenario.UNCHANGED,
        execution_mode: ExecutionMode = ExecutionMode.TAKER,
        fee_deduction_asset: FeeDeductionAsset | None = None,
        adverse_basis_change_rate: Decimal | None = None,
    ) -> StrategyEconomicsComputation:
        sizing = await HedgeSizingService(
            self._registry,
            self._routes,
            self._instruments,
            self._capital_allocations,
            self._fee_schedules,
            self._settings,
        ).size_route(
            route_id,
            spot_budget=spot_budget,
            leverage=leverage,
            execution_mode=execution_mode,
            fee_deduction_asset=fee_deduction_asset,
        )
        route = sizing.route
        funding = await self._funding_row(route)
        economics_input = await self._input(
            route,
            sizing,
            funding,
            execution_mode,
            adverse_basis_change_rate
            if adverse_basis_change_rate is not None
            else self._settings.adverse_basis_change_rate,
        )
        economics = calculate_strategy_economics(
            economics_input,
            holding_days=holding_days,
            funding_scenario=funding_scenario,
            basis_scenario=basis_scenario,
        )
        return StrategyEconomicsComputation(
            route=route,
            sizing=sizing,
            funding=funding,
            economics=economics,
        )

    async def calculate_from_sizing(
        self,
        sizing: HedgeSizingComputation,
        *,
        holding_days: Decimal,
        funding_scenario: FundingScenario = FundingScenario.BASE,
        basis_scenario: BasisScenario = BasisScenario.UNCHANGED,
        execution_mode: ExecutionMode = ExecutionMode.TAKER,
        adverse_basis_change_rate: Decimal | None = None,
        funding_row: FundingTableRow | None = None,
    ) -> StrategyEconomicsComputation:
        route = sizing.route
        funding = funding_row if funding_row is not None else await self._funding_row(route)
        economics_input = await self._input(
            route,
            sizing,
            funding,
            execution_mode,
            adverse_basis_change_rate
            if adverse_basis_change_rate is not None
            else self._settings.adverse_basis_change_rate,
        )
        economics = calculate_strategy_economics(
            economics_input,
            holding_days=holding_days,
            funding_scenario=funding_scenario,
            basis_scenario=basis_scenario,
        )
        return StrategyEconomicsComputation(
            route=route,
            sizing=sizing,
            funding=funding,
            economics=economics,
        )

    async def _funding_row(self, route: StrategyRoute) -> FundingTableRow | None:
        rows = await FundingReportService(
            self._settings_repo,
            self._statistics_repo,
            self._sync_repo,
        ).table_rows(
            window_days=14,
            sort="base_asset",
            direction="asc",
            limit=1000,
            exchange=route.futures_exchange,
        )
        return next(
            (row for row in rows if row.futures_instrument_id == route.futures_instrument_id),
            None,
        )

    async def _input(
        self,
        route: StrategyRoute,
        sizing: HedgeSizingComputation,
        funding: FundingTableRow | None,
        execution_mode: ExecutionMode,
        adverse_basis_change_rate: Decimal,
    ) -> StrategyEconomicsInput:
        analysis = sizing.analysis
        sizing_result = sizing.result
        spot_entry_price = analysis.spot_estimate.vwap_price
        futures_entry_price = analysis.futures_estimate.vwap_price
        entry_basis = analysis.executable_vwap_basis_rate
        if spot_entry_price is None or futures_entry_price is None or entry_basis is None:
            raise FundingTerminalError("Executable entry prices are unavailable.")
        if sizing_result.status in CRITICAL_SIZING_STATUSES:
            return _unavailable_input(
                route,
                spot_entry_price,
                futures_entry_price,
                entry_basis,
                adverse_basis_change_rate,
                self._settings.marginal_net_return_rate,
                _sizing_unavailable_reason(sizing_result.status),
            )
        if not all(
            order_book_is_fresh(book, stale_seconds=self._settings.market_data_stale_seconds)
            for book in (analysis.spot, analysis.futures)
        ):
            return _unavailable_input(
                route,
                spot_entry_price,
                futures_entry_price,
                entry_basis,
                adverse_basis_change_rate,
                self._settings.marginal_net_return_rate,
                "Order book is stale or its timestamp is invalid.",
            )
        statistics = funding.statistics_14d if funding else None
        if statistics is None:
            data_quality = DataQuality.INSUFFICIENT
            mean_rate = Decimal("0")
            median_rate = Decimal("0")
            events_per_day = Decimal("0")
        else:
            data_quality = funding_inputs_quality(
                statistics,
                funding.current if funding else None,
                current_stale_seconds=self._settings.current_funding_stale_seconds,
            )
            mean_rate = statistics.mean_rate
            median_rate = statistics.median_rate
            events_per_day = statistics.estimated_events_per_day
        fee_rows = await self._fee_schedules.list_schedules()
        spot_fee = _fee_schedule(
            fee_rows,
            route.execution_broker,
            route.spot_exchange,
            MarketType.SPOT,
        )
        futures_fee = _fee_schedule(
            fee_rows,
            route.execution_broker,
            route.futures_exchange,
            MarketType.PERPETUAL,
        )
        if spot_fee is None or futures_fee is None:
            missing = []
            if spot_fee is None:
                missing.append(
                    _fee_schedule_key(
                        route.execution_broker,
                        route.spot_exchange,
                        MarketType.SPOT,
                    )
                )
            if futures_fee is None:
                missing.append(
                    _fee_schedule_key(
                        route.execution_broker,
                        route.futures_exchange,
                        MarketType.PERPETUAL,
                    )
                )
            return _unavailable_input(
                route,
                spot_entry_price,
                futures_entry_price,
                entry_basis,
                adverse_basis_change_rate,
                self._settings.marginal_net_return_rate,
                f"Fee schedule unavailable for {', '.join(missing)}.",
            )
        review_required = [
            _fee_schedule_key(item.execution_broker, item.exchange, item.market_type)
            for item in (spot_fee, futures_fee)
            if item.fee_review_required
        ]
        if review_required:
            return _unavailable_input(
                route,
                spot_entry_price,
                futures_entry_price,
                entry_basis,
                adverse_basis_change_rate,
                self._settings.marginal_net_return_rate,
                f"FEE_SCHEDULE_REVIEW_REQUIRED for {', '.join(review_required)}.",
            )
        spot_entry_fee = _spot_entry_fee_usdt(
            sizing_result.spot_fee,
            spot_entry_price,
            sizing_result,
        )
        futures_entry_fee_rate = _effective_fee(futures_fee, execution_mode)
        futures_entry_fee = sizing_result.futures_notional * futures_entry_fee_rate
        total_available_capital = await self._total_available_capital()
        return StrategyEconomicsInput(
            route_id=route.id or 0,
            spot_entry_price=spot_entry_price,
            futures_entry_price=futures_entry_price,
            spot_quantity=sizing_result.net_spot_base_quantity,
            futures_quantity=sizing_result.futures_quantity,
            spot_notional=sizing_result.spot_notional,
            futures_notional=sizing_result.futures_notional,
            futures_margin=sizing_result.futures_margin_required,
            entry_basis_rate=entry_basis,
            funding_mean_rate=mean_rate,
            funding_median_rate=median_rate,
            events_per_day=events_per_day,
            funding_data_quality=data_quality,
            spot_entry_fee=spot_entry_fee,
            spot_exit_fee_rate=_effective_fee(spot_fee, execution_mode),
            futures_entry_fee=futures_entry_fee,
            futures_exit_fee_rate=futures_entry_fee_rate,
            used_capital=sizing_result.total_capital_used,
            total_available_capital=total_available_capital,
            adverse_basis_change_rate=adverse_basis_change_rate,
            marginal_net_return_rate=self._settings.marginal_net_return_rate,
        )

    async def _total_available_capital(self) -> Decimal:
        allocations = await self._capital_allocations.list_allocations()
        return sum(
            (item.total_capital_usdt for item in allocations if item.enabled),
            Decimal("0"),
        )


def format_strategy_economics_lines(computation: StrategyEconomicsComputation) -> list[str]:
    selected = computation.economics.selected
    sizing = computation.sizing.result
    lines = [
        f"route_id: {computation.route.id}",
        f"route: {computation.route.base_asset} {computation.route.spot_exchange.value} spot -> "
        f"{computation.route.futures_exchange.value} perpetual",
        f"sizing_status: {sizing.status.value}",
        f"economics_status: {selected.status.value}",
        f"holding_days: {format_decimal(selected.holding_days)}",
        f"funding_scenario: {selected.funding_scenario.value}",
        f"basis_scenario: {selected.basis_scenario.value}",
        f"futures_notional: {_money(sizing.futures_notional)}",
        f"used_capital: {_money(sizing.total_capital_used)}",
        f"entry_basis: {_rate(selected.entry_basis_rate)}",
        f"exit_basis: {_rate(selected.exit_basis_rate)}",
        f"expected_events: {format_decimal(selected.expected_events)}",
        f"expected_funding: {_money(selected.funding_income)}",
        f"basis_pnl: {_money(selected.basis_pnl)}",
        f"entry_fees: {_money(selected.entry_fees)}",
        f"estimated_exit_fees: {_money(selected.exit_fees)}",
        f"total_fees: {_money(selected.total_fees)}",
        f"expected_net_result: {_money(selected.net_result)}",
        f"return_on_used_capital: {_rate(selected.return_on_used_capital)}",
        f"return_on_total_capital: {_rate(selected.return_on_total_capital)}",
        f"break_even_days: {_days(selected.break_even_days)}",
    ]
    for warning in computation.economics.warnings:
        lines.append(f"warning: {warning}")
    return lines


def _unavailable_input(
    route: StrategyRoute,
    spot_entry_price: Decimal,
    futures_entry_price: Decimal,
    entry_basis: Decimal,
    adverse_basis_change_rate: Decimal,
    marginal_net_return_rate: Decimal,
    reason: str,
) -> StrategyEconomicsInput:
    return StrategyEconomicsInput(
        route_id=route.id or 0,
        spot_entry_price=spot_entry_price,
        futures_entry_price=futures_entry_price,
        spot_quantity=Decimal("0"),
        futures_quantity=Decimal("0"),
        spot_notional=Decimal("0"),
        futures_notional=Decimal("0"),
        futures_margin=Decimal("0"),
        entry_basis_rate=entry_basis,
        funding_mean_rate=Decimal("0"),
        funding_median_rate=Decimal("0"),
        events_per_day=Decimal("0"),
        funding_data_quality=DataQuality.GOOD,
        spot_entry_fee=Decimal("0"),
        spot_exit_fee_rate=Decimal("0"),
        futures_entry_fee=Decimal("0"),
        futures_exit_fee_rate=Decimal("0"),
        used_capital=Decimal("0"),
        total_available_capital=Decimal("0"),
        adverse_basis_change_rate=adverse_basis_change_rate,
        marginal_net_return_rate=marginal_net_return_rate,
        unavailable_reason=reason,
        warnings=(reason,),
    )


def _spot_entry_fee_usdt(
    spot_fee: Decimal,
    spot_entry_price: Decimal,
    sizing_result: HedgeSizingResult,
) -> Decimal:
    return spot_entry_fee_value(spot_fee, spot_entry_price, sizing_result.spot_fee_asset)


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


def _sizing_unavailable_reason(status: HedgeSizingStatus) -> str:
    return f"Economics unavailable because hedge sizing status is {status.value}."


def _fee_schedule_key(
    execution_broker: ExecutionBroker,
    exchange: Exchange,
    market_type: MarketType,
) -> str:
    return f"{execution_broker.value} {exchange.value} {market_type.value}"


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


def _days(value: Decimal | None) -> str:
    if value is None:
        return "unavailable"
    return format_decimal(value)
