from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from funding_terminal.domain.enums import (
    BasisScenario,
    ExecutionMode,
    FundingScenario,
    HedgeSizingStatus,
    MarketType,
)
from funding_terminal.domain.funding import DataQuality, current_funding_quality, ensure_utc
from funding_terminal.domain.hedge_sizing import floor_to_step
from funding_terminal.domain.market import (
    estimate_buy_by_base_quantity,
    estimate_sell_by_base_quantity,
)
from funding_terminal.domain.stable_funding import StableVenue, seconds
from funding_terminal.domain.strategy_economics import (
    STANDARD_HOLDING_DAYS,
    ExitPrices,
    ScenarioEconomicsResult,
    StrategyEconomicsInput,
    calculate_scenario,
    funding_break_even_days,
)
from funding_terminal.domain.trade_calculator import TradeCalculation

ZERO = Decimal(0)
DAY = Decimal(86400)
ProjectionKind = Literal["CURRENT", "HISTORICAL", "CONSERVATIVE"]
PROJECTION_KINDS: tuple[ProjectionKind, ...] = ("CURRENT", "HISTORICAL", "CONSERVATIVE")


class TradeEconomicsParameters(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    spot_exit_execution: ExecutionMode = ExecutionMode.TAKER
    futures_exit_execution: ExecutionMode = ExecutionMode.TAKER
    conservative_factor: Decimal = Field(default=Decimal("0.5"), ge=0, le=1, decimal_places=8)
    holding_days: Decimal = Field(default=Decimal(7), gt=0, le=3650, decimal_places=6)
    desired_break_even_days: Decimal = Field(default=Decimal(5), gt=0, le=3650, decimal_places=6)
    adverse_basis_change_rate: Decimal = Field(
        default=Decimal("0.005"), ge=0, le=1, decimal_places=8
    )
    exit_spot_move_rate: Decimal = Field(default=ZERO, gt=-1, le=10, decimal_places=8)

    @property
    def conditional_maker(self) -> bool:
        return ExecutionMode.MAKER in (self.spot_exit_execution, self.futures_exit_execution)


@dataclass(frozen=True, slots=True)
class FundingProjection:
    kind: ProjectionKind
    daily_rate: Decimal | None
    rate_per_payment: Decimal | None
    interval_hours: Decimal | None
    next_funding_at: datetime | None
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.daily_rate is not None


@dataclass(frozen=True, slots=True)
class Payback:
    cost: Decimal
    continuous_days: Decimal | None
    payments: int | None
    at: datetime | None
    equivalent_schedule: bool


@dataclass(frozen=True, slots=True)
class FundingEconomics:
    projection: FundingProjection
    income_per_payment: Decimal | None
    daily_income: Decimal | None
    fee_payback: Payback | None
    execution_payback: Payback | None


@dataclass(frozen=True, slots=True)
class TradeForecast:
    kind: ProjectionKind
    holding_days: Decimal
    basis: BasisScenario
    result: ScenarioEconomicsResult
    discrete_payments: bool


@dataclass(frozen=True, slots=True)
class ExitPreview:
    spot_sell_quantity: Decimal
    spot_dust_quantity: Decimal
    spot_sell_vwap: Decimal | None
    futures_buy_vwap: Decimal | None
    dust_mark_price: Decimal | None
    result: ScenarioEconomicsResult | None
    execution_drag: Decimal | None
    fully_fillable: bool


@dataclass(frozen=True, slots=True)
class RequiredFunding:
    days: Decimal
    daily_fee_rate: Decimal
    equivalent_payment_fee_rate: Decimal | None
    scheduled_payments: int | None
    scheduled_payment_fee_rate: Decimal | None
    daily_execution_rate: Decimal | None
    scheduled_execution_rate: Decimal | None


@dataclass(frozen=True, slots=True)
class TradeEconomicsResult:
    opening: TradeCalculation
    parameters: TradeEconomicsParameters
    evaluated_at: datetime
    costs: ScenarioEconomicsResult | None
    immediate_exit: ExitPreview | None
    funding: tuple[FundingEconomics, ...]
    forecasts: tuple[TradeForecast, ...]
    required: RequiredFunding | None
    conditional: bool
    warnings: tuple[str, ...]
    assessments: tuple[str, ...]
    duration_seconds: Decimal = ZERO
    current_funding_stale_seconds: int = 300
    marginal_net_return_rate: Decimal = Decimal("0.001")
    assumptions: tuple[str, ...] = (
        "Funding projects the entry Futures notional, not margin or future mark value.",
        "Historical funding uses completed UTC daily sums; payment counts are equivalents.",
        "Positive historical funding is scaled; negative historical funding is not reduced.",
        "Future Spot prices and percentage basis follow the explicit scenario parameters.",
        "Used capital is Spot notional plus margin; total-budget ROI includes the reserve.",
        "Spot dust is marked inventory, not received cash; BASE entry fee is counted once.",
        "Today's execution hurdle is separate and is not subtracted twice from forecast PnL.",
    )
    limitations: tuple[str, ...] = (
        "Public data and manual fee/capital assumptions do not verify the Tiger account.",
        "Funding, mark prices, future exit liquidity and basis are not guaranteed.",
        "Maker prices/fills, liquidation path and other account positions are not modeled.",
        "Forecast net includes residual inventory value, not only realized cash.",
        "No orders, positions, account funding ledger or portfolio reservation are created.",
    )

    @property
    def instruction_ready(self) -> bool:
        current = self.scenario("CURRENT")
        return bool(
            self.opening.instruction_ready
            and not self.conditional
            and self.costs is not None
            and self.immediate_exit
            and self.immediate_exit.fully_fillable
            and current
            and current.projection.available
        )

    def scenario(self, kind: ProjectionKind) -> FundingEconomics | None:
        return next((row for row in self.funding if row.projection.kind == kind), None)

    def forecast(
        self, kind: ProjectionKind, days: Decimal, basis: BasisScenario = BasisScenario.UNCHANGED
    ) -> TradeForecast | None:
        return next(
            (
                row
                for row in self.forecasts
                if row.kind == kind and row.holding_days == days and row.basis == basis
            ),
            None,
        )


def scheduled_payments(
    now: datetime,
    next_at: datetime | None,
    interval_hours: Decimal | None,
    days: Decimal,
) -> int | None:
    if (
        next_at is None
        or interval_hours is None
        or not interval_hours.is_finite()
        or interval_hours <= 0
    ):
        return None
    until = seconds(ensure_utc(next_at) - ensure_utc(now))
    if until <= 0:
        return None
    remaining = days * DAY - until
    return (
        0
        if remaining < 0
        else int((remaining / (interval_hours * 3600)).to_integral_value(rounding=ROUND_FLOOR)) + 1
    )


def calculate_payback(
    cost: Decimal,
    daily_income: Decimal,
    per_payment: Decimal | None,
    projection: FundingProjection,
    *,
    now: datetime,
) -> Payback:
    days = funding_break_even_days(cost, daily_income)
    payments = ceil_payments(cost, per_payment)
    at = None
    if (
        payments is not None
        and projection.next_funding_at is not None
        and projection.interval_hours
    ):
        if payments == 0:
            at = now
        else:
            try:
                micros = int((payments - 1) * projection.interval_hours * 3600000000)
                at = ensure_utc(projection.next_funding_at) + timedelta(microseconds=micros)
            except OverflowError, ValueError:
                at = None
    return Payback(cost, days, payments, at, projection.kind != "CURRENT")


def ceil_payments(cost: Decimal, income: Decimal | None) -> int | None:
    if income is None or income <= 0:
        return None
    # Counts use the exact coefficients of finite Decimals: rounding a division
    # to context precision before CEILING can lose a payment at an integer boundary.
    cost_n, cost_d = cost.as_integer_ratio()
    income_n, income_d = income.as_integer_ratio()
    numerator, denominator = cost_n * income_d, cost_d * income_n
    return (numerator + denominator - 1) // denominator


def funding_projections(
    venue: StableVenue | None, params: TradeEconomicsParameters, now: datetime, stale_seconds: int
) -> tuple[FundingProjection, ...]:
    current = venue.current if venue else None
    current_good = (
        current_funding_quality(current, now=now, stale_seconds=stale_seconds) == DataQuality.GOOD
    )
    interval = current.funding_interval_hours if current_good and current else None
    next_at = current.next_funding_time if current_good and current else None
    if next_at is not None and ensure_utc(next_at) <= now:
        current_good, interval, next_at = False, None, None
    rate = current.last_funding_rate if current_good and current else None
    daily = rate * 24 / interval if rate is not None and interval else None
    window = venue.history.window(14) if venue else None
    history = (
        window.mean_daily
        if window
        and window.quality == DataQuality.GOOD
        and window.mean_daily is not None
        and window.mean_daily.is_finite()
        else None
    )
    conservative = (
        history * params.conservative_factor if history is not None and history > 0 else history
    )
    historic_rates: tuple[tuple[ProjectionKind, Decimal | None], ...] = (
        ("HISTORICAL", history),
        ("CONSERVATIVE", conservative),
    )
    return (
        FundingProjection(
            "CURRENT",
            daily,
            rate,
            interval,
            next_at,
            None if daily is not None else "Текущий funding или расписание недостоверны.",
        ),
        *(
            FundingProjection(
                kind,
                value,
                value * interval / 24 if value is not None and interval else None,
                interval,
                next_at,
                None if value is not None else "Недостаточно полной истории 14д.",
            )
            for kind, value in historic_rates
        ),
    )


def project_forecasts(
    inputs: StrategyEconomicsInput,
    projections: tuple[FundingProjection, ...],
    params: TradeEconomicsParameters,
    now: datetime,
) -> tuple[TradeForecast, ...]:
    forecasts: list[TradeForecast] = []
    for projection in projections:
        if projection.daily_rate is None:
            continue
        daily = inputs.futures_notional * projection.daily_rate
        for days in sorted({*STANDARD_HOLDING_DAYS, params.holding_days}):
            count = scheduled_payments(
                now, projection.next_funding_at, projection.interval_hours, days
            )
            discrete = projection.kind == "CURRENT"
            if discrete:
                if count is None or projection.rate_per_payment is None:
                    continue
                total, events = projection.rate_per_payment * count, Decimal(count)
            else:
                total = projection.daily_rate * days
                events = (
                    days * 24 / projection.interval_hours if projection.interval_hours else ZERO
                )
            for basis in BasisScenario:
                result = calculate_scenario(
                    replace(inputs, funding_mean_rate=projection.rate_per_payment or ZERO),
                    holding_days=days,
                    funding_scenario=FundingScenario.BASE,
                    basis_scenario=basis,
                    exit_spot_move_rate=params.exit_spot_move_rate,
                    funding_rate_total=total,
                    expected_events_override=events,
                    daily_income_override=daily,
                )
                forecasts.append(TradeForecast(projection.kind, days, basis, result, discrete))
    return tuple(forecasts)


def project_payback(
    inputs: StrategyEconomicsInput,
    cost: Decimal,
    projection: FundingProjection,
    now: datetime,
    *,
    execution_hurdle: Decimal | None = None,
) -> FundingEconomics:
    if projection.daily_rate is None:
        return FundingEconomics(projection, None, None, None, None)
    per = (
        inputs.futures_notional * projection.rate_per_payment
        if projection.rate_per_payment is not None
        else None
    )
    daily = inputs.futures_notional * projection.daily_rate
    fee = calculate_payback(cost, daily, per, projection, now=now)
    execution = (
        calculate_payback(execution_hurdle, daily, per, projection, now=now)
        if execution_hurdle is not None
        else None
    )
    return FundingEconomics(projection, per, daily, fee, execution)


def _input(
    opening: TradeCalculation,
    params: TradeEconomicsParameters,
    sell_quantity: Decimal,
    marginal_net_return_rate: Decimal,
) -> StrategyEconomicsInput:
    assert opening.computation and opening.budget and opening.route and opening.route.id
    assert opening.spot_fee and opening.futures_fee
    s, a, b = opening.computation.result, opening.computation.analysis, opening.budget
    assert a.spot_estimate.vwap_price and a.futures_estimate.vwap_price
    assert a.executable_vwap_basis_rate is not None
    return StrategyEconomicsInput(
        opening.route.id,
        a.spot_estimate.vwap_price,
        a.futures_estimate.vwap_price,
        s.net_spot_base_quantity,
        s.futures_quantity,
        s.spot_notional,
        s.futures_notional,
        s.futures_margin_required,
        a.executable_vwap_basis_rate,
        ZERO,
        ZERO,
        ZERO,
        DataQuality.GOOD,
        b.spot_fee_value,
        (
            opening.spot_fee.effective_maker_fee
            if params.spot_exit_execution == ExecutionMode.MAKER
            else opening.spot_fee.effective_taker_fee
        ),
        b.futures_entry_fee,
        (
            opening.futures_fee.effective_maker_fee
            if params.futures_exit_execution == ExecutionMode.MAKER
            else opening.futures_fee.effective_taker_fee
        ),
        b.position_capital,
        b.total_budget,
        params.adverse_basis_change_rate,
        marginal_net_return_rate,
        spot_exit_quantity=sell_quantity,
    )


def _immediate_exit(
    opening: TradeCalculation, economics_input: StrategyEconomicsInput
) -> ExitPreview:
    assert opening.computation and opening.spot_instrument
    a, s = opening.computation.analysis, opening.computation.result
    quantity = economics_input.spot_exit_quantity
    assert quantity is not None
    dust = s.net_spot_base_quantity - quantity
    spot = estimate_sell_by_base_quantity(a.spot, quantity)
    future = estimate_buy_by_base_quantity(a.futures, s.futures_quantity)
    dust_mark = max((row.price for row in a.spot.bids), default=None)
    minimum = opening.spot_instrument.minimum_notional
    min_quantity = opening.spot_instrument.minimum_quantity
    fully = (
        spot.fully_fillable
        and future.fully_fillable
        and spot.vwap_price is not None
        and future.vwap_price is not None
        and dust_mark is not None
        and minimum is not None
        and spot.quote_used >= minimum
        and min_quantity is not None
        and quantity >= min_quantity
    )
    result = None
    if fully:
        assert spot.vwap_price and future.vwap_price and dust_mark
        effective_spot = (spot.quote_used + dust * dust_mark) / s.net_spot_base_quantity
        result = calculate_scenario(
            economics_input,
            holding_days=ZERO,
            funding_scenario=FundingScenario.BASE,
            basis_scenario=BasisScenario.UNCHANGED,
            exit_prices=ExitPrices(effective_spot, future.vwap_price),
            spot_exit_fee_notional=spot.quote_used,
        )
    drag = max(-result.basis_pnl, ZERO) if result else None
    return ExitPreview(
        quantity, dust, spot.vwap_price, future.vwap_price, dust_mark, result, drag, fully
    )


def calculate_trade_economics(
    opening: TradeCalculation,
    params: TradeEconomicsParameters,
    *,
    current_stale_seconds: int,
    marginal_net_return_rate: Decimal = Decimal("0.001"),
    now: datetime | None = None,
) -> TradeEconomicsResult:
    now = ensure_utc(now or datetime.now(UTC))
    conditional = opening.parameters.conditional_maker or params.conditional_maker
    warnings = list(opening.warnings)

    def unavailable(reason: str) -> TradeEconomicsResult:
        return TradeEconomicsResult(
            opening,
            params,
            now,
            None,
            None,
            (),
            (),
            None,
            conditional,
            tuple(warnings + [reason]),
            ("Технические ограничения сделки",),
            current_funding_stale_seconds=current_stale_seconds,
            marginal_net_return_rate=marginal_net_return_rate,
        )

    if (
        opening.budget is None
        or opening.computation is None
        or opening.spot_instrument is None
        or opening.status == "STALE"
        or opening.expires_at is None
        or opening.expires_at <= now
    ):
        return unavailable("Экономика недоступна: sizing не исполним или снимки устарели.")
    sizing = opening.computation.result
    if sizing.status != HedgeSizingStatus.FEASIBLE or not sizing.fully_fillable:
        return unavailable("Экономика заблокирована критическим sizing status.")
    if not all(
        value.is_finite() and value > 0
        for value in (
            sizing.net_spot_base_quantity,
            sizing.futures_quantity,
            sizing.futures_notional,
            opening.budget.position_capital,
            opening.budget.total_budget,
        )
    ):
        return unavailable("Некорректный капитал, номинал или количество позиции.")
    if opening.route is None or opening.route.id is None or opening.route.id <= 0:
        return unavailable("Нет реального торгового маршрута.")
    if opening.funding is not None:
        source = opening.funding
        if (
            source.exchange != opening.route.futures_exchange
            or source.instrument_id != opening.route.futures_instrument_id
            or (
                source.current is not None
                and (
                    source.current.exchange != opening.route.futures_exchange
                    or source.current.futures_instrument_id != opening.route.futures_instrument_id
                )
            )
        ):
            return unavailable("Источник funding не соответствует Futures-инструменту.")
    for fee, market, exchange in (
        (opening.spot_fee, MarketType.SPOT, opening.route.spot_exchange),
        (opening.futures_fee, MarketType.PERPETUAL, opening.route.futures_exchange),
    ):
        if (
            fee is None
            or fee.execution_broker != opening.route.execution_broker
            or fee.exchange != exchange
            or fee.market_type != market
            or fee.fee_review_required
            or fee.discount_rate != 0
            or any(
                not rate.is_finite() or rate < 0 or rate >= 1
                for rate in (fee.effective_maker_fee, fee.effective_taker_fee)
            )
        ):
            return unavailable("Не подтверждены комиссии выбранных рынков и брокера.")
    if opening.spot_fee is None or opening.futures_fee is None:
        return unavailable("Не подтверждены комиссии выбранных рынков.")
    sell_qty = floor_to_step(
        opening.computation.result.net_spot_base_quantity,
        opening.spot_instrument.quantity_step_size,
    )
    if sell_qty <= 0:
        return unavailable("После комиссии нет продаваемого Spot-объёма.")
    inputs = _input(opening, params, sell_qty, marginal_net_return_rate)
    costs = calculate_scenario(
        inputs,
        holding_days=ZERO,
        funding_scenario=FundingScenario.BASE,
        basis_scenario=BasisScenario.UNCHANGED,
        exit_spot_move_rate=params.exit_spot_move_rate,
    )
    immediate = _immediate_exit(opening, inputs)
    execution_hurdle = (
        immediate.result.total_fees + immediate.execution_drag
        if immediate.result is not None and immediate.execution_drag is not None
        else None
    )
    if not immediate.fully_fillable:
        warnings.append("Недостаточно исполнимой ликвидности или фильтров для немедленного выхода.")
    if immediate.spot_dust_quantity > 0:
        warnings.append("Spot dust остаётся активом: оценён по цене выхода, не получен в USDT.")
    if conditional:
        warnings.append(
            "Maker — условная комиссия по Taker-книгам; лимитное исполнение не гарантировано."
        )
    projections = funding_projections(opening.funding, params, now, current_stale_seconds)
    funding: list[FundingEconomics] = []
    forecasts = project_forecasts(inputs, projections, params, now)
    for projection in projections:
        if not projection.available:
            funding.append(FundingEconomics(projection, None, None, None, None))
            continue
        assert projection.daily_rate is not None
        projected = project_payback(
            inputs, costs.total_fees, projection, now, execution_hurdle=execution_hurdle
        )
        payback = projected.fee_payback
        assert payback is not None
        if payback.payments is not None and payback.at is None and projection.next_funding_at:
            warnings.append(
                "Окупаемость выходит за диапазон дат; непрерывный срок показан отдельно."
            )
        funding.append(projected)
    current = projections[0]
    count = scheduled_payments(
        now, current.next_funding_at, current.interval_hours, params.holding_days
    )
    required = RequiredFunding(
        params.holding_days,
        costs.total_fees / inputs.futures_notional / params.holding_days,
        costs.total_fees
        / inputs.futures_notional
        / params.holding_days
        * current.interval_hours
        / 24
        if current.interval_hours
        else None,
        count,
        costs.total_fees / inputs.futures_notional / count if count else None,
        execution_hurdle / inputs.futures_notional / params.holding_days
        if execution_hurdle is not None
        else None,
        execution_hurdle / inputs.futures_notional / count
        if execution_hurdle is not None and count
        else None,
    )
    assessments: list[str] = []
    historical = funding[1]
    if not historical.projection.available:
        assessments.append("Недостаточно данных")
    elif historical.fee_payback and historical.fee_payback.continuous_days is not None:
        assessments.append(
            "Комиссии окупаются при заданных предположениях"
            if historical.fee_payback.continuous_days <= params.holding_days
            else "Фандинг недостаточен для покрытия расходов за выбранный срок"
        )
        if historical.fee_payback.continuous_days > params.desired_break_even_days:
            assessments.append("Длительный срок окупаемости")
    else:
        assessments.append("Фандинг недостаточен для покрытия расходов")
    conservative_forecast = next(
        (
            r
            for r in forecasts
            if r.kind == "CONSERVATIVE"
            and r.holding_days == params.holding_days
            and r.basis == BasisScenario.UNCHANGED
        ),
        None,
    )
    if conservative_forecast and conservative_forecast.result.net_result < 0:
        assessments.append("Консервативный сценарий убыточный")
    if current.daily_rate is not None and current.daily_rate < 0:
        assessments.append("Отрицательный текущий фандинг")
    if current.next_funding_at and seconds(ensure_utc(current.next_funding_at) - now) <= 300:
        warnings.append("До ближайшего начисления менее 5 минут: можно не успеть открыть обе ноги.")
    warnings.append(
        "Прогноз использует входной Futures notional; будущая mark price и выплаты изменятся."
    )
    return TradeEconomicsResult(
        opening,
        params,
        now,
        costs,
        immediate,
        tuple(funding),
        tuple(forecasts),
        required,
        conditional,
        tuple(dict.fromkeys(warnings)),
        tuple(assessments),
        current_funding_stale_seconds=current_stale_seconds,
        marginal_net_return_rate=marginal_net_return_rate,
    )
