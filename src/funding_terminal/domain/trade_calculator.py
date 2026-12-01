from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from funding_terminal.domain.enums import (
    Exchange,
    ExecutionMode,
    FeeDeductionAsset,
    HedgeSizingStatus,
)
from funding_terminal.domain.hedge_sizing import spot_entry_fee_value
from funding_terminal.domain.routes import ExchangeInstrumentRecord, FeeSchedule, StrategyRoute
from funding_terminal.domain.stable_funding import StableVenue

if TYPE_CHECKING:
    from funding_terminal.services.hedge_sizing_service import HedgeSizingComputation

ZERO = Decimal(0)

# Presentation statuses project existing sizing/freshness/fee outcomes; they do not
# replace the underlying engines' statuses or imply profitability.
CalculationStatus = Literal[
    "CALCULATED",
    "WARNING",
    "INSUFFICIENT_CAPITAL",
    "INSUFFICIENT_LIQUIDITY",
    "HEDGE_MISMATCH",
    "BELOW_MINIMUM",
    "STALE",
    "FEES_NOT_CONFIGURED",
    "UNAVAILABLE",
]


class TradeParameters(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    total_budget: Decimal = Field(gt=0, le=Decimal("1000000000"), max_digits=20, decimal_places=8)
    spot_exchange: Exchange
    futures_instrument_id: int = Field(gt=0)
    leverage: Literal[1, 2] = 1
    reserve_rate: Decimal = Field(default=Decimal("0.10"), ge=0, lt=1, decimal_places=8)
    spot_execution: ExecutionMode = ExecutionMode.TAKER
    futures_execution: ExecutionMode = ExecutionMode.TAKER
    cross_asset_confirmed: bool = False
    bybit_order_cost_fee_rate: Decimal | None = Field(default=None, ge=0, lt=1, decimal_places=8)
    bybit_order_cost_confirmed: bool = False

    @property
    def reserve(self) -> Decimal:
        return self.total_budget * self.reserve_rate

    @property
    def working_capital(self) -> Decimal:
        return self.total_budget - self.reserve

    @property
    def conditional_maker(self) -> bool:
        return ExecutionMode.MAKER in (self.spot_execution, self.futures_execution)

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class ContractUnits:
    base_asset: str
    base_per_native_unit: Decimal
    source: str
    confirmed: bool

    def to_base(self, native_quantity: Decimal) -> Decimal:
        self._validate()
        return native_quantity * self.base_per_native_unit

    def to_native(self, base_quantity: Decimal) -> Decimal:
        self._validate()
        return base_quantity / self.base_per_native_unit

    def _validate(self) -> None:
        if (
            not self.confirmed
            or not self.source
            or not self.base_per_native_unit.is_finite()
            or self.base_per_native_unit <= 0
        ):
            raise ValueError("Contract quantity units are not confirmed.")


def bybit_short_closing_hold(notional: Decimal, leverage: int, non_vip_taker: Decimal) -> Decimal:
    # Bybit Order Cost: short closing-fee reservation, NOT a paid exit fee or
    # liquidation-price estimate. Source: /help-center/article/Order-Cost-USDT-Contract.
    return notional * (1 + Decimal(1) / leverage) * non_vip_taker


@dataclass(frozen=True, slots=True)
class OpeningBudget:
    total_budget: Decimal
    spot_notional: Decimal
    spot_fee_value: Decimal
    spot_fee_cash: Decimal
    futures_margin: Decimal
    futures_entry_fee: Decimal
    futures_closing_hold: Decimal
    futures_opening_hold: Decimal
    reserve: Decimal
    spot_account_available: Decimal
    futures_account_available: Decimal

    @property
    def additional_hold(self) -> Decimal:
        return self.futures_closing_hold + self.futures_opening_hold

    @property
    def position_capital(self) -> Decimal:
        return self.spot_notional + self.futures_margin

    @property
    def cash_opening_fees(self) -> Decimal:
        return self.spot_fee_cash + self.futures_entry_fee

    @property
    def opening_cash_outflow(self) -> Decimal:
        return self.position_capital + self.cash_opening_fees

    @property
    def initial_funds_required(self) -> Decimal:
        return self.opening_cash_outflow + self.additional_hold

    @property
    def total_allocated(self) -> Decimal:
        return self.initial_funds_required + self.reserve

    @property
    def unused_trade_budget(self) -> Decimal:
        return self.total_budget - self.total_allocated

    @property
    def spot_account_remaining(self) -> Decimal:
        return self.spot_account_available - self.spot_notional - self.spot_fee_cash

    @property
    def futures_account_remaining(self) -> Decimal:
        return (
            self.futures_account_available
            - self.futures_margin
            - self.futures_entry_fee
            - self.additional_hold
            - self.reserve
        )

    @property
    def within_limits(self) -> bool:
        return (
            self.unused_trade_budget >= 0
            and self.spot_account_remaining >= 0
            and self.futures_account_remaining >= 0
        )


def opening_budget(
    computation: HedgeSizingComputation,
    parameters: TradeParameters,
    *,
    futures_fee_rate: Decimal,
    futures_taker_rate: Decimal,
    spot_account: Decimal,
    futures_account: Decimal,
) -> OpeningBudget:
    sizing = computation.result
    spot_price = computation.analysis.spot_estimate.vwap_price
    if spot_price is None:
        raise ValueError("Executable Spot price is unavailable.")
    base_fee = sizing.spot_fee_asset == FeeDeductionAsset.BASE
    spot_fee_value = spot_entry_fee_value(sizing.spot_fee, spot_price, sizing.spot_fee_asset)
    futures_fee = sizing.futures_notional * futures_fee_rate
    bybit = computation.route.futures_exchange == Exchange.BYBIT
    if bybit and parameters.bybit_order_cost_fee_rate is None:
        raise ValueError("Bybit closing-fee reservation rate is unavailable.")
    closing_hold = (
        bybit_short_closing_hold(
            sizing.futures_notional,
            sizing.leverage,
            parameters.bybit_order_cost_fee_rate or ZERO,
        )
        if bybit
        else ZERO
    )
    opening_hold = (
        sizing.futures_notional * max(futures_taker_rate - futures_fee_rate, ZERO)
        if bybit
        else ZERO
    )
    return OpeningBudget(
        parameters.total_budget,
        sizing.spot_notional,
        spot_fee_value,
        ZERO if base_fee else sizing.spot_fee,
        sizing.futures_margin_required,
        futures_fee,
        closing_hold,
        opening_hold,
        parameters.reserve,
        spot_account,
        futures_account,
    )


@dataclass(frozen=True, slots=True)
class TradeCalculation:
    asset: str
    parameters: TradeParameters
    status: CalculationStatus
    calculated_at: datetime
    configuration_revision: int
    route: StrategyRoute | None = None
    computation: HedgeSizingComputation | None = None
    budget: OpeningBudget | None = None
    spot_fee: FeeSchedule | None = None
    futures_fee: FeeSchedule | None = None
    units: ContractUnits | None = None
    funding: StableVenue | None = None
    expires_at: datetime | None = None
    assumptions_confirmed: bool = False
    warnings: tuple[str, ...] = ()
    http_attempts: tuple[tuple[str, int], ...] = ()
    duration_seconds: Decimal = ZERO
    token: str = field(default_factory=lambda: uuid4().hex)
    spot_instrument: ExchangeInstrumentRecord | None = None
    futures_instrument: ExchangeInstrumentRecord | None = None
    history_version: tuple[str, int, int] | None = None
    sizing_reused: bool = False

    @property
    def instruction_ready(self) -> bool:
        return (
            self.status in {"CALCULATED", "WARNING"}
            and self.assumptions_confirmed
            and not self.parameters.conditional_maker
            and self.computation is not None
            and self.computation.result.status == HedgeSizingStatus.FEASIBLE
            and self.computation.result.fully_fillable
            and self.spot_instrument is not None
            and self.futures_instrument is not None
            and self.expires_at is not None
            and datetime.now(UTC) < self.expires_at
            and self.budget is not None
            and self.budget.within_limits
        )

    @property
    def futures_native_quantity(self) -> Decimal | None:
        if self.units is None or self.computation is None:
            return None
        return self.units.to_native(self.computation.result.futures_quantity)
