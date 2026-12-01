from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import TypeAdapter

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    BasisScenario,
    Exchange,
    ExecutionMode,
    FundingScenario,
    MarketType,
)
from funding_terminal.domain.funding import DataQuality, ensure_utc
from funding_terminal.domain.hedge_sizing import floor_to_step, hedge_mismatch
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.domain.stable_funding import StableVenue, calculate_stable_history
from funding_terminal.domain.strategy_economics import StrategyEconomicsInput, calculate_scenario
from funding_terminal.domain.trade_economics import (
    FundingEconomics,
    TradeEconomicsParameters,
    TradeForecast,
    funding_projections,
    project_forecasts,
    project_payback,
)
from funding_terminal.domain.trade_registration import (
    ActualEconomics,
    ExecutionFacts,
    ForecastSnapshot,
    HedgeAssessment,
    RegistrationAnalysis,
    TradeStatus,
)
from funding_terminal.repositories.exchange_repository import FeeScheduleRepository
from funding_terminal.repositories.funding_repository import FundingCurrentRepository
from funding_terminal.repositories.stable_funding_repository import StableFundingRepository
from funding_terminal.services.trade_calculator_service import fee_is_confirmed, selected_fee

ZERO = Decimal(0)


def analyse_execution(
    snapshot: ForecastSnapshot,
    facts: ExecutionFacts,
    *,
    tolerance: Decimal,
    parameters: TradeEconomicsParameters,
    venue: StableVenue | None,
    spot_exit_rate: Decimal | None,
    futures_exit_rate: Decimal | None,
    configuration_revision: int,
    stale_seconds: int,
    marginal_net_return_rate: Decimal,
    now: datetime | None = None,
) -> RegistrationAnalysis:
    now = ensure_utc(now or datetime.now(UTC))
    spot, future = facts.spot, facts.futures
    opening = snapshot.payload["opening"]
    warnings: list[str] = []
    route = opening["route"]
    if venue and (
        venue.instrument_id != snapshot.futures_instrument_id
        or venue.exchange.value != route["futures_exchange"]
    ):
        venue = None
        warnings.append("Источник funding не соответствует зарегистрированной Futures venue.")
    for leg in (spot, future):
        if leg is None:
            continue
        if ensure_utc(leg.opened_at) > now:
            raise ValueError("Время фактического исполнения не может быть в будущем.")
        if leg.fee.conversion_at and ensure_utc(leg.fee.conversion_at) > now:
            raise ValueError("Время курса комиссии не может быть в будущем.")
    if spot:
        if spot.fee.currency == snapshot.asset and spot.fee.amount is not None:
            expected = spot.quantity - spot.fee.amount
            if expected != spot.net_quantity:
                raise ValueError("Net Spot должен равняться gross минус комиссия в монетах.")
        elif spot.fee.amount is not None and spot.net_quantity != spot.quantity:
            raise ValueError("Комиссия не в базовом активе не должна уменьшать Spot quantity.")
    if future and future.contracts is not None:
        units = opening["units"]
        if future.contracts * Decimal(units["base_per_native_unit"]) != future.quantity:
            raise ValueError("Контракты не соответствуют подтверждённым единицам базового актива.")
    sq, fq = (spot.net_quantity if spot else ZERO), (future.quantity if future else ZERO)
    delta, mismatch = hedge_mismatch(sq, fq)
    if mismatch is not None and mismatch >= Decimal("1e18"):
        raise ValueError("Расхождение превышает числовой диапазон хранения. Проверьте единицы.")
    both = bool(spot and future and spot.execution_complete and future.execution_complete)
    quality: Literal["MATCHED", "MISMATCH", "INCOMPLETE"] = (
        "MATCHED"
        if both and mismatch is not None and mismatch <= tolerance
        else ("MISMATCH" if both else "INCOMPLETE")
    )
    mark = spot.price if spot else (future.price if future else None)
    hedge = HedgeAssessment(
        quality=quality,
        delta_quantity=delta,
        mismatch_rate=mismatch,
        direction="LONG" if delta > 0 else "SHORT" if delta < 0 else "FLAT",
        exposure_usdt=abs(delta) * mark if mark is not None else None,
        tolerance=tolerance,
    )
    if quality != "MATCHED":
        warnings.append("Сделка не полностью хеджирована. Проверьте фактически открытые позиции.")
    if quality == "MISMATCH":
        warnings.append("Критическое расхождение хеджа выше допуска или исполнение не завершено.")
    if snapshot.expires_at is None or snapshot.expires_at <= now:
        warnings.append(
            'Первоначальный расчёт устарел. Это не блокирует регистрацию фактической экспозиции.'
        )
    if configuration_revision != snapshot.configuration_revision:
        warnings.append("Финансовые настройки изменились после первоначального прогноза.")
    used = (spot.notional if spot else ZERO) + (future.margin or ZERO if future else ZERO)
    if future and future.margin is None:
        used_capital = None
        warnings.append("Фактическое обеспечение Futures не указано; капитал и ROI недоступны.")
    else:
        used_capital = used
    fee_values = [leg.fee.usdt_value for leg in (spot, future) if leg]
    entry_fees = (
        sum((x for x in fee_values if x is not None), ZERO)
        if (all(x is not None for x in fee_values))
        else None
    )
    if entry_fees is None:
        warnings.append("Фактическая комиссия или её стоимость в USDT не подтверждена.")
    basis = future.price / spot.price - 1 if spot and future else None
    if basis is not None and abs(basis) >= Decimal("1e18"):
        raise ValueError("Базис превышает числовой диапазон хранения. Проверьте цены.")
    # BASE fee already reduced inventory: do not count it as another USDT cash debit.
    cash_fees = ZERO
    cash_known = True
    for leg, base_deduction in (
        (spot, bool(spot and spot.fee.currency == snapshot.asset)),
        (future, False),
    ):
        if leg and not base_deduction:
            value = leg.fee.usdt_value
            if value is None:
                cash_known = False
            else:
                cash_fees += value
    if (
        used_capital is not None
        and cash_known
        and used + cash_fees + facts.reserve > facts.total_budget
    ):
        warnings.append("Фактические затраты и резерв превышают введённый бюджет.")
    if future and (future.leverage is None or future.margin_mode is None):
        warnings.append("Плечо или режим маржи не заполнены; это не оценка ликвидационного риска.")
    economics_warnings = [
        "Это пересчитанный прогноз, не подтверждённый результат или начисленный funding.",
        "Будущие выплаты считаются после расчёта и фактического открытия Futures, не регистрации.",
        "Выплаты до расчёта не проверены и не подставляются как нулевой фактический доход.",
        "Обеспечение введено вручную. ACTIVE не означает отсутствие риска ликвидации.",
    ]
    costs = None
    funding: tuple[FundingEconomics, ...] = ()
    forecasts: tuple[TradeForecast, ...] = ()
    complete_data = bool(
        both
        and used_capital
        and entry_fees is not None
        and future
        and future.leverage
        and future.margin_mode
    )
    if not complete_data:
        economics_warnings.append("Недостаточно фактических данных для полной экономики.")
    elif spot_exit_rate is None or futures_exit_rate is None:
        economics_warnings.append("Fee schedule unavailable: комиссия закрытия не подтверждена.")
    else:
        assert spot and future and basis is not None and spot.fee.usdt_value is not None
        assert future.fee.usdt_value is not None and used_capital is not None
        step = Decimal(opening["spot_instrument"]["quantity_step_size"])
        sell = floor_to_step(spot.net_quantity, step)
        # Effective Spot anchor reconciles exact gross cash cost + BASE fee
        # valuation with the net inventory, even when the terminal rounds totals.
        base_fee_value = spot.fee.usdt_value if spot.fee.currency == snapshot.asset else ZERO
        effective_spot = (spot.notional - base_fee_value) / spot.net_quantity
        effective_futures = future.notional / future.quantity
        # Scenario basis stays the actual quoted F/S percentage; cash anchors use
        # exact totals. Scenario exit prices are provided explicitly below.
        inputs = StrategyEconomicsInput(
            route_id=snapshot.route_id,
            spot_entry_price=effective_spot,
            futures_entry_price=effective_futures,
            spot_quantity=spot.net_quantity,
            futures_quantity=future.quantity,
            spot_notional=spot.notional,
            futures_notional=future.notional,
            futures_margin=future.margin or ZERO,
            entry_basis_rate=basis,
            funding_mean_rate=ZERO,
            funding_median_rate=ZERO,
            events_per_day=ZERO,
            funding_data_quality=DataQuality.GOOD,
            spot_entry_fee=spot.fee.usdt_value,
            spot_exit_fee_rate=spot_exit_rate,
            futures_entry_fee=future.fee.usdt_value,
            futures_exit_fee_rate=futures_exit_rate,
            used_capital=used_capital,
            total_available_capital=facts.total_budget,
            adverse_basis_change_rate=parameters.adverse_basis_change_rate,
            marginal_net_return_rate=marginal_net_return_rate,
            spot_exit_quantity=sell,
            spot_scenario_price=spot.price,
        )
        # Do not forge a FEASIBLE sizing status for a real mismatched position.
        # This is an explicit projection of recorded exposure through shared math.
        forecast_from = max(now, ensure_utc(future.opened_at))
        projections = funding_projections(venue, parameters, forecast_from, stale_seconds)
        costs = calculate_scenario(
            inputs,
            holding_days=ZERO,
            funding_scenario=FundingScenario.BASE,
            basis_scenario=BasisScenario.UNCHANGED,
            exit_spot_move_rate=parameters.exit_spot_move_rate,
        )
        funding = tuple(
            project_payback(inputs, costs.total_fees, p, forecast_from) for p in projections
        )
        forecasts = project_forecasts(inputs, projections, parameters, forecast_from)
        if sell < spot.net_quantity:
            economics_warnings.append("Spot dust остаётся активом, не полученными USDT.")
        if parameters.conditional_maker:
            economics_warnings.append("Maker закрытие - условная комиссия, не гарантия исполнения.")
        economics_warnings.append(
            "Цена выхода - сценарий; свежий стакан и немедленный выход не запрашивались."
        )
    econ = ActualEconomics(
        evaluated_at=now,
        forecast_from=max(now, ensure_utc(future.opened_at)) if future else now,
        futures_opened_at=future.opened_at if future else None,
        configuration_revision=configuration_revision,
        parameters=parameters,
        used_capital=used_capital,
        entry_basis=basis,
        known_entry_fees=entry_fees,
        costs=costs,
        funding=funding,
        forecasts=forecasts,
        warnings=tuple(economics_warnings),
    )
    status: TradeStatus = "ACTIVE" if complete_data and quality == "MATCHED" else "INCOMPLETE"
    opened = min(ensure_utc(leg.opened_at) for leg in (spot, future) if leg)
    completed = (
        max(ensure_utc(leg.opened_at) for leg in (spot, future) if leg)
        if (both and quality == "MATCHED")
        else None
    )
    return RegistrationAnalysis(
        status=status,
        hedge=hedge,
        opened_at=opened,
        hedge_completed_at=completed,
        economics=econ,
        warnings=tuple(warnings),
    )


class TradeRegistrationService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    async def analyse(
        self,
        snapshot: ForecastSnapshot,
        facts: ExecutionFacts,
    ) -> RegistrationAnalysis:
        now = datetime.now(UTC)
        revision = int(
            await self.db.fetchval("SELECT revision FROM configuration_revision WHERE id=1")
        )
        history = StableFundingRepository(self.db)
        ids = (snapshot.futures_instrument_id,)
        versions = await history.event_versions(ids)
        events = await history.histories(ids, max((v[0] for v in versions.values()), default=0))
        current = await FundingCurrentRepository(self.db).get(
            snapshot.symbol_id, futures_instrument_id=ids[0]
        )
        route = snapshot.payload["opening"]["route"]
        typed_route = TypeAdapter(StrategyRoute).validate_python(route)
        future_exchange = Exchange(route["futures_exchange"])
        failures = await history.provider_failures()
        if current and (
            current.futures_instrument_id != ids[0]
            or current.exchange != future_exchange
            or (
                future_exchange in failures
                and (current.updated_at is None or current.updated_at <= failures[future_exchange])
            )
        ):
            current = None
        venue = StableVenue(
            snapshot.asset,
            ids[0],
            future_exchange,
            route["futures_symbol"],
            (Exchange(route["spot_exchange"]),),
            calculate_stable_history(events.get(ids[0], ()), now=now),
            current,
        )
        schedules = await FeeScheduleRepository(self.db).list_schedules()
        rates: list[Decimal | None] = []
        parameters = TradeEconomicsParameters.model_validate(snapshot.payload["parameters"])
        for market, mode in (
            (MarketType.SPOT, parameters.spot_exit_execution),
            (MarketType.PERPETUAL, parameters.futures_exit_execution),
        ):
            fee = selected_fee(schedules, typed_route, market)
            rates.append(
                (
                    fee.effective_maker_fee
                    if mode == ExecutionMode.MAKER
                    else fee.effective_taker_fee
                )
                if fee and fee_is_confirmed(fee)
                else None
            )
        if revision != await self.db.fetchval(
            "SELECT revision FROM configuration_revision WHERE id=1"
        ):
            raise ValueError("Настройки изменились во время расчёта; повторите проверку факта.")
        return analyse_execution(
            snapshot,
            facts,
            tolerance=self.settings.max_hedge_mismatch_rate,
            parameters=parameters,
            venue=venue,
            spot_exit_rate=rates[0],
            futures_exit_rate=rates[1],
            configuration_revision=revision,
            stale_seconds=self.settings.current_funding_stale_seconds,
            marginal_net_return_rate=self.settings.marginal_net_return_rate,
            now=now,
        )
