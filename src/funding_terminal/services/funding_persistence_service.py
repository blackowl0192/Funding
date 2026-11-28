from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.domain.enums import (
    EconomicsStatus,
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    MarketType,
)
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.funding import FundingCurrent, FundingEvent, FundingStatistics
from funding_terminal.domain.funding_persistence import (
    FundingPersistenceSettings,
    PositionContext,
    PositionHoldAssessment,
    calculate_position_hold_assessment,
)
from funding_terminal.domain.market import (
    ExecutionEstimate,
    estimate_buy_by_base_quantity,
    estimate_sell_by_base_quantity,
    order_book_is_fresh,
)
from funding_terminal.domain.models import TradingSettings
from funding_terminal.domain.routes import FeeSchedule, StrategyRoute
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingStatisticsRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.services.settings_service import format_decimal

ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class FundingPersistenceComputation:
    route: StrategyRoute
    events: tuple[FundingEvent, ...]
    current: FundingCurrent | None
    statistics_7d: FundingStatistics | None
    statistics_14d: FundingStatistics | None
    assessment: PositionHoldAssessment


@dataclass(frozen=True, slots=True)
class ExitPreviewComputation:
    route: StrategyRoute
    position: PositionContext
    spot_exit: ExecutionEstimate
    futures_exit: ExecutionEstimate
    current_exit_basis_rate: Decimal | None
    spot_pnl: Decimal | None
    futures_pnl: Decimal | None
    estimated_funding_since_entry: Decimal
    spot_exit_fee: Decimal
    futures_exit_fee: Decimal
    exit_fees: Decimal
    estimated_close_result: Decimal | None
    market_data_age_seconds: Decimal
    evaluated_at: datetime
    warnings: tuple[str, ...]
    status: EconomicsStatus


class FundingPersistenceService:
    def __init__(
        self,
        routes: StrategyRouteRepository,
        settings_repo: SettingsRepository,
        events: FundingEventRepository,
        current: FundingCurrentRepository,
        statistics: FundingStatisticsRepository,
        fee_schedules: FeeScheduleRepository,
        registry: ExchangeAdapterRegistry | None = None,
        *, market_data_stale_seconds: int = 10,
    ) -> None:
        self._routes = routes
        self._settings_repo = settings_repo
        self._events = events
        self._current = current
        self._statistics = statistics
        self._fee_schedules = fee_schedules
        self._registry = registry
        self._market_data_stale_seconds = market_data_stale_seconds

    async def assess_route(
        self,
        route_id: int,
        *,
        futures_notional: Decimal = ZERO,
        estimated_future_exit_costs: Decimal = ZERO,
        position_context: PositionContext | None = None,
        evaluated_at: datetime | None = None,
    ) -> FundingPersistenceComputation:
        route = await self._route(route_id)
        now = _ensure_utc(evaluated_at or datetime.now(UTC))
        history = await self._events.list_events(
            route.symbol_id,
            futures_instrument_id=route.futures_instrument_id,
            start_at=now - timedelta(days=14),
            end_at=now,
            limit=300,
        )
        statistics = await self._statistics.list_by_symbol(
            route.symbol_id,
            futures_instrument_id=route.futures_instrument_id,
        )
        stats_by_window = {item.window_days: item for item in statistics}
        current = await self._current.get(
            route.symbol_id,
            futures_instrument_id=route.futures_instrument_id,
        )
        trading_settings = await self._settings_repo.get()
        assessment = calculate_position_hold_assessment(
            route_id=route.id or route_id,
            events=history,
            statistics_7d=stats_by_window.get(7),
            statistics_14d=stats_by_window.get(14),
            settings=_persistence_settings(trading_settings),
            futures_notional=futures_notional,
            estimated_future_exit_costs=estimated_future_exit_costs,
            position_context=position_context,
            evaluated_at=now,
        )
        return FundingPersistenceComputation(
            route=route,
            events=history,
            current=current,
            statistics_7d=stats_by_window.get(7),
            statistics_14d=stats_by_window.get(14),
            assessment=assessment,
        )

    async def exit_preview(
        self,
        route_id: int,
        *,
        position: PositionContext,
        execution_mode: ExecutionMode = ExecutionMode.TAKER,
        evaluated_at: datetime | None = None,
        limit: int = 100,
    ) -> ExitPreviewComputation:
        if self._registry is None:
            raise FundingTerminalError("Exchange registry is unavailable for exit preview.")
        route = await self._route(route_id)
        now = _ensure_utc(evaluated_at or datetime.now(UTC))
        spot_book = await self._registry.get(route.spot_exchange).get_order_book(
            route.spot_symbol,
            MarketType.SPOT,
            limit=limit,
        )
        futures_book = await self._registry.get(route.futures_exchange).get_order_book(
            route.futures_symbol,
            MarketType.PERPETUAL,
            limit=limit,
        )
        if evaluated_at is None:
            now = datetime.now(UTC)
        spot_exit = estimate_sell_by_base_quantity(spot_book, position.spot_quantity)
        futures_exit = estimate_buy_by_base_quantity(futures_book, position.futures_quantity)
        if spot_exit.vwap_price is None or futures_exit.vwap_price is None:
            raise FundingTerminalError("Exit VWAP is unavailable for the requested position.")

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
                    _fee_schedule_key(route.execution_broker, route.spot_exchange, MarketType.SPOT)
                )
            if futures_fee is None:
                missing.append(
                    _fee_schedule_key(
                        route.execution_broker,
                        route.futures_exchange,
                        MarketType.PERPETUAL,
                    )
                )
            raise FundingTerminalError(f"Fee schedule unavailable for {', '.join(missing)}.")
        if spot_fee.fee_review_required or futures_fee.fee_review_required:
            raise FundingTerminalError("FEE_SCHEDULE_REVIEW_REQUIRED: verify exit fee schedules.")

        spot_exit_fee = spot_exit.quote_used * _effective_fee(spot_fee, execution_mode)
        futures_exit_fee = futures_exit.quote_used * _effective_fee(futures_fee, execution_mode)
        funding_since_entry, funding_warnings = await self._estimated_funding_since_entry(
            route,
            position,
            now,
        )
        spot_pnl = position.spot_quantity * (spot_exit.vwap_price - position.spot_entry_price)
        futures_pnl = position.futures_quantity * (
            position.futures_entry_price - futures_exit.vwap_price
        )
        exit_fees = spot_exit_fee + futures_exit_fee
        fresh = all(order_book_is_fresh(book, stale_seconds=self._market_data_stale_seconds,
                                       now=now) for book in (spot_book, futures_book))
        fully_fillable = spot_exit.fully_fillable and futures_exit.fully_fillable and fresh
        close_result = (
            spot_pnl + futures_pnl + funding_since_entry - exit_fees if fully_fillable else None
        )
        warnings = [
            *funding_warnings,
            *(("Exit order book is stale or its timestamp is invalid.",) if not fresh else ()),
            *(
                ("Spot exit depth is lower than position quantity.",)
                if not spot_exit.fully_fillable
                else ()
            ),
            *(
                ("Futures exit depth is lower than position quantity.",)
                if not futures_exit.fully_fillable
                else ()
            ),
        ]
        return ExitPreviewComputation(
            route=route,
            position=position,
            spot_exit=spot_exit,
            futures_exit=futures_exit,
            current_exit_basis_rate=futures_exit.vwap_price / spot_exit.vwap_price - ONE,
            spot_pnl=spot_pnl if fully_fillable else None,
            futures_pnl=futures_pnl if fully_fillable else None,
            estimated_funding_since_entry=funding_since_entry,
            spot_exit_fee=spot_exit_fee,
            futures_exit_fee=futures_exit_fee,
            exit_fees=exit_fees,
            estimated_close_result=close_result,
            market_data_age_seconds=max(
                _age_seconds(spot_book.received_at, now),
                _age_seconds(futures_book.received_at, now),
            ),
            evaluated_at=now,
            warnings=tuple(dict.fromkeys(warnings)),
            status=_exit_status(close_result),
        )

    async def _route(self, route_id: int) -> StrategyRoute:
        route = await self._routes.get_route(route_id)
        if route is None:
            raise FundingTerminalError(f"Route {route_id} not found.")
        return route

    async def _estimated_funding_since_entry(
        self,
        route: StrategyRoute,
        position: PositionContext,
        evaluated_at: datetime,
    ) -> tuple[Decimal, tuple[str, ...]]:
        if position.opened_at is None:
            return (
                ZERO,
                ("Position opened_at is unavailable; funding since entry is estimated as 0.",),
            )
        opened_at = _ensure_utc(position.opened_at)
        if opened_at >= evaluated_at:
            return ZERO, ("Position opened_at is not before evaluation time.",)
        events = await self._events.list_events(
            route.symbol_id,
            futures_instrument_id=route.futures_instrument_id,
            start_at=opened_at,
            end_at=evaluated_at,
            limit=1000,
        )
        funding = sum(
            (
                position.futures_quantity
                * (
                    event.mark_price
                    if event.mark_price is not None
                    else position.futures_entry_price
                )
                * event.funding_rate
                for event in events
            ),
            ZERO,
        )
        return funding, ()


def _exit_status(result: Decimal | None) -> EconomicsStatus:
    if result is None:
        return EconomicsStatus.UNAVAILABLE
    if result > ZERO:
        return EconomicsStatus.POSITIVE
    if result < ZERO:
        return EconomicsStatus.NEGATIVE
    return EconomicsStatus.MARGINAL


def format_funding_persistence_lines(computation: FundingPersistenceComputation) -> list[str]:
    assessment = computation.assessment
    route = computation.route
    lines = [
        f"route_id: {route.id}",
        f"route: {route.base_asset} {route.spot_exchange.value} spot -> "
        f"{route.futures_exchange.value} perpetual",
        f"funding_source: {route.futures_exchange.value} {route.futures_symbol}",
        f"status: {assessment.status.value}",
        f"funding_regime: {assessment.funding_regime.value}",
        f"trend: {assessment.funding_trend.value}",
        f"latest: {_rate(assessment.latest_funding_rate)}",
        f"mean_3: {_rate(assessment.metrics_3.mean_funding_rate)}",
        f"mean_6: {_rate(assessment.metrics_6.mean_funding_rate)}",
        f"mean_12: {_rate(assessment.metrics_12.mean_funding_rate)}",
        f"mean_7d: {_rate(assessment.metrics_7d.mean_funding_rate)}",
        f"mean_14d: {_rate(assessment.metrics_14d.mean_funding_rate)}",
        f"persistence_3: {_ratio(assessment.persistence_3)}",
        f"persistence_6: {_ratio(assessment.persistence_6)}",
        f"persistence_12: {_ratio(assessment.persistence_12)}",
        f"persistence_7d: {_ratio(assessment.persistence_7d)}",
        f"persistence_14d: {_ratio(assessment.persistence_14d)}",
        f"negative_streak: {assessment.consecutive_negative_events}",
        f"negative_duration_hours: {format_decimal(assessment.negative_duration_hours)}",
        f"data_quality: {assessment.data_quality.value}",
        f"hold_value_1d: {_money(assessment.hold_value_1d.incremental_hold_value)}",
        f"hold_value_3d: {_money(assessment.hold_value_3d.incremental_hold_value)}",
        f"hold_value_7d: {_money(assessment.hold_value_7d.incremental_hold_value)}",
    ]
    for reason in assessment.reason_codes:
        lines.append(f"reason: {reason.value}")
    for warning in assessment.warnings:
        lines.append(f"warning: {warning}")
    return lines


def format_exit_preview_lines(computation: ExitPreviewComputation) -> list[str]:
    return [
        f"route_id: {computation.route.id}",
        f"route: {computation.route.base_asset} {computation.route.spot_exchange.value} spot -> "
        f"{computation.route.futures_exchange.value} perpetual",
        f"spot_exit_side: {computation.spot_exit.side.value}",
        f"spot_sell_vwap: {_decimal_or_dash(computation.spot_exit.vwap_price)}",
        f"futures_exit_side: {computation.futures_exit.side.value}",
        f"futures_buy_vwap: {_decimal_or_dash(computation.futures_exit.vwap_price)}",
        f"current_exit_basis: {_rate(computation.current_exit_basis_rate)}",
        f"spot_pnl: {_money(computation.spot_pnl)}",
        f"futures_pnl: {_money(computation.futures_pnl)}",
        f"estimated_funding_since_entry: {_money(computation.estimated_funding_since_entry)}",
        f"exit_fees: {_money(computation.exit_fees)}",
        f"estimated_close_result: {_money(computation.estimated_close_result)}",
        f"market_data_age_seconds: {format_decimal(computation.market_data_age_seconds)}",
        *(f"warning: {warning}" for warning in computation.warnings),
    ]


def _persistence_settings(settings: TradingSettings) -> FundingPersistenceSettings:
    return FundingPersistenceSettings(
        exit_negative_events_threshold=settings.exit_negative_events_threshold,
        exit_min_positive_persistence=settings.exit_min_positive_persistence,
        exit_short_window_events=settings.exit_short_window_events,
        watch_short_mean_threshold=settings.watch_short_mean_threshold,
        funding_trend_tolerance_rate=settings.funding_trend_tolerance_rate,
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


def _age_seconds(value: datetime, now: datetime) -> Decimal:
    return max(
        Decimal(str((_ensure_utc(now) - _ensure_utc(value)).total_seconds())),
        ZERO,
    )


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _money(value: Decimal | None) -> str:
    return f"{format_decimal(value)} USDT" if value is not None else "-"


def _rate(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{format_decimal(value * Decimal('100'))}%"


def _ratio(value: Decimal) -> str:
    return f"{format_decimal(value * Decimal('100'))}%"


def _decimal_or_dash(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format_decimal(value)
