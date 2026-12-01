from __future__ import annotations

import json
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from funding_terminal.domain.funding import ensure_utc
from funding_terminal.domain.strategy_economics import ScenarioEconomicsResult
from funding_terminal.domain.trade_economics import (
    FundingEconomics,
    TradeEconomicsParameters,
    TradeEconomicsResult,
    TradeForecast,
)

Money = Annotated[
    Decimal,
    Field(ge=0, le=Decimal("1000000000000"), max_digits=38, decimal_places=18, allow_inf_nan=False),
]
Positive = Annotated[
    Decimal,
    Field(gt=0, le=Decimal("1000000000000"), max_digits=38, decimal_places=18, allow_inf_nan=False),
]
TradeStatus = Literal["INCOMPLETE", "ACTIVE", "CLOSED"]
ChangeKind = Literal["CORRECTION", "COMPLETE_INITIAL_EXECUTION"]


class FactsModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ActualFee(FactsModel):
    amount: Money | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z0-9][A-Z0-9._-]{0,31}$")
    conversion_rate: Positive | None = None
    conversion_source: str | None = Field(default=None, max_length=200)
    conversion_at: datetime | None = None

    @model_validator(mode="after")
    def consistent(self) -> ActualFee:
        if self.amount is not None and not self.currency:
            raise ValueError("Укажите валюту фактически списанной комиссии.")
        if self.conversion_rate is not None and (
            self.amount is None or not self.conversion_source or self.conversion_at is None
        ):
            raise ValueError("Курс требует исходной комиссии, источника и времени.")
        if self.conversion_at is not None and self.conversion_at.tzinfo is None:
            raise ValueError("Время курса должно содержать часовой пояс.")
        if self.currency == "USDT" and self.conversion_rate not in (None, Decimal(1)):
            raise ValueError("Для USDT курс равен 1.")
        if self.usdt_value is not None and self.usdt_value > Decimal("1000000000000"):
            raise ValueError("Оценка комиссии превышает допустимый числовой диапазон.")
        return self

    @property
    def usdt_value(self) -> Decimal | None:
        if self.amount is None:
            return None
        if self.currency == "USDT":
            return self.amount
        return self.amount * self.conversion_rate if self.conversion_rate is not None else None


class ActualLeg(FactsModel):
    quantity: Positive
    net_quantity: Positive
    price: Positive
    notional: Positive
    fee: ActualFee = Field(default_factory=ActualFee)
    opened_at: datetime
    execution_complete: bool = True
    order_id: str | None = Field(default=None, max_length=200)
    contracts: Positive | None = None
    margin: Positive | None = None
    leverage: Decimal | None = Field(
        default=None, ge=1, le=125, allow_inf_nan=False, decimal_places=8
    )
    margin_mode: Literal["CROSS", "ISOLATED"] | None = None
    liquidation_price: Positive | None = None

    @model_validator(mode="after")
    def consistent(self) -> ActualLeg:
        if self.opened_at.tzinfo is None:
            raise ValueError("Время исполнения должно содержать часовой пояс.")
        if self.net_quantity > self.quantity:
            raise ValueError("Остаток не может превышать купленное количество.")
        expected = self.quantity * self.price
        # Terminal quote totals can be rounded to USDT cents. Do not silently
        # reconcile a materially inconsistent quantity/average/total triple.
        tolerance = max(Decimal("0.01"), expected * Decimal("0.000001"))
        if abs(self.notional - expected) > tolerance:
            raise ValueError("Количество, средняя цена и номинал не согласованы.")
        return self


class ExecutionFacts(FactsModel):
    total_budget: Positive
    reserve: Money
    reserve_allocations: dict[str, Money] = Field(default_factory=dict)
    spot: ActualLeg | None = None
    futures: ActualLeg | None = None
    reason: str = Field(default="", max_length=1000)
    comment: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def consistent(self) -> ExecutionFacts:
        if self.spot is None and self.futures is None:
            raise ValueError("Нужна хотя бы одна фактически открытая позиция.")
        allowed = {"BINANCE_SPOT", "BINANCE_FUTURES", "BYBIT_SPOT", "BYBIT_FUTURES"}
        if set(self.reserve_allocations) - allowed:
            raise ValueError("Неизвестный счёт резерва.")
        if sum(self.reserve_allocations.values(), Decimal(0)) != self.reserve:
            raise ValueError("Распределение резерва должно совпадать с суммой резерва.")
        if self.futures and self.futures.quantity != self.futures.net_quantity:
            raise ValueError("Futures fee не уменьшает количество SHORT.")
        return self


class ForecastSnapshot(FactsModel):
    id: UUID
    schema_version: Literal[1] = 1
    saved_at: datetime
    calculated_at: datetime
    expires_at: datetime | None
    configuration_revision: int
    symbol_id: int = Field(gt=0)
    route_id: int = Field(gt=0)
    asset: str
    spot_instrument_id: int = Field(gt=0)
    futures_instrument_id: int = Field(gt=0)
    payload: dict[str, Any]
    warnings: tuple[str, ...] = ()

    @classmethod
    def from_calculation(
        cls,
        full: TradeEconomicsResult,
        *,
        warnings: tuple[str, ...] = (),
        now: datetime | None = None,
    ) -> ForecastSnapshot:
        opening = full.opening
        route = opening.route
        if not route or not route.id or not opening.computation or not opening.budget:
            raise ValueError("Нет полного исходного расчёта. Выполните калькулятор.")
        if not opening.units or not opening.units.confirmed:
            raise ValueError("Единицы Futures-контракта не подтверждены.")
        return cls(
            id=UUID(opening.token),
            saved_at=now or datetime.now(UTC),
            calculated_at=opening.calculated_at,
            expires_at=opening.expires_at,
            configuration_revision=opening.configuration_revision,
            symbol_id=route.symbol_id,
            route_id=route.id,
            asset=opening.asset,
            spot_instrument_id=route.spot_instrument_id,
            futures_instrument_id=route.futures_instrument_id,
            payload=snapshot_value(full),
            warnings=warnings,
        )


class HedgeAssessment(FactsModel):
    quality: Literal["MATCHED", "MISMATCH", "INCOMPLETE"]
    delta_quantity: Decimal
    mismatch_rate: Decimal | None
    direction: Literal["LONG", "SHORT", "FLAT"]
    exposure_usdt: Decimal | None
    tolerance: Decimal


class ActualEconomics(FactsModel):
    evaluated_at: datetime
    forecast_from: datetime
    futures_opened_at: datetime | None
    configuration_revision: int
    parameters: TradeEconomicsParameters
    used_capital: Decimal | None
    entry_basis: Decimal | None
    known_entry_fees: Decimal | None
    costs: ScenarioEconomicsResult | None = None
    funding: tuple[FundingEconomics, ...] = ()
    forecasts: tuple[TradeForecast, ...] = ()
    warnings: tuple[str, ...] = ()


class RegistrationAnalysis(FactsModel):
    status: TradeStatus
    hedge: HedgeAssessment
    opened_at: datetime
    hedge_completed_at: datetime | None
    economics: ActualEconomics
    warnings: tuple[str, ...]


class TradeRecord(FactsModel):
    id: int
    forecast: ForecastSnapshot
    status: TradeStatus
    revision: int
    registered_at: datetime
    updated_at: datetime
    opened_at: datetime
    hedge_completed_at: datetime | None
    facts: ExecutionFacts
    hedge: HedgeAssessment
    economics: ActualEconomics
    warnings: tuple[str, ...]


def snapshot_value(value: Any) -> Any:
    """Decimal is a JSON string, never a lossy browser/JSON float."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return str(value)
    if isinstance(value, datetime):
        return ensure_utc(value).isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, BaseModel):
        return snapshot_value(value.model_dump())
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: snapshot_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, dict):
        return {str(key): snapshot_value(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [snapshot_value(item) for item in value]
    return value


def snapshot_json(value: Any) -> str:
    return json.dumps(snapshot_value(value), ensure_ascii=True, sort_keys=True, allow_nan=False)


def validate_execution_change(old: ExecutionFacts, new: ExecutionFacts, kind: ChangeKind) -> None:
    if kind == "CORRECTION":
        return
    pending = False
    for name in ("spot", "futures"):
        before, after = getattr(old, name), getattr(new, name)
        if before is not None and before.execution_complete:
            usdt_normalization = bool(
                after
                and before.fee.currency == after.fee.currency == "USDT"
                and before.fee.amount == after.fee.amount
                and before.model_copy(update={"fee": after.fee}) == after
            )
            if before != after and not usdt_normalization:
                raise ValueError(
                    "При завершении первоначального исполнения нельзя менять "
                    "уже завершённую ногу. Масштабирование позиции не поддерживается."
                )
        else:
            pending = True
            if before is not None and (after is None or after.quantity < before.quantity):
                raise ValueError("Завершение исполнения не может уменьшать открытую позицию.")
    if not pending:
        raise ValueError("Первоначальное исполнение обеих ног уже завершено.")
