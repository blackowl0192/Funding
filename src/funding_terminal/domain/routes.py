from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, ExecutionBroker, MarketType, RouteStatus


@dataclass(frozen=True, slots=True)
class ExchangeRecord:
    id: int
    code: Exchange
    display_name: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class ExchangeInstrumentRecord:
    id: int | None
    exchange: Exchange
    exchange_id: int | None
    market_type: MarketType
    exchange_symbol: str
    base_asset: str
    quote_asset: str
    status: str
    trading_allowed: bool
    contract_type: str | None = None
    margin_asset: str | None = None
    price_tick_size: Decimal | None = None
    quantity_step_size: Decimal | None = None
    minimum_quantity: Decimal | None = None
    minimum_notional: Decimal | None = None
    metadata_updated_at: datetime | None = None

    @property
    def is_active(self) -> bool:
        return self.trading_allowed and self.status.upper() == "TRADING"


@dataclass(frozen=True, slots=True)
class StrategyRoute:
    symbol_id: int
    base_asset: str
    quote_asset: str
    spot_exchange: Exchange
    spot_symbol: str
    spot_instrument_id: int
    futures_exchange: Exchange
    futures_symbol: str
    futures_instrument_id: int
    execution_broker: ExecutionBroker
    route_status: RouteStatus
    route_eligible: bool
    id: int | None = None

    @property
    def funding_exchange(self) -> Exchange:
        return self.futures_exchange


@dataclass(frozen=True, slots=True)
class ExchangeAvailability:
    base_asset: str
    binance_spot: bool
    binance_perpetual: bool
    bybit_spot: bool
    bybit_perpetual: bool


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    execution_broker: ExecutionBroker
    exchange: Exchange
    market_type: MarketType
    maker_base_fee: Decimal
    taker_base_fee: Decimal
    discount_rate: Decimal
    rebate_rate: Decimal | None
    fee_review_required: bool

    @property
    def effective_maker_fee(self) -> Decimal:
        return self.maker_base_fee

    @property
    def effective_taker_fee(self) -> Decimal:
        return self.taker_base_fee

    @property
    def configured(self) -> bool:
        return not self.fee_review_required


@dataclass(frozen=True, slots=True)
class ExchangeCapitalAllocation:
    exchange: Exchange
    available_capital_usdt: Decimal
    spot_budget_limit: Decimal
    futures_margin_budget_limit: Decimal
    reserve_usdt: Decimal
    futures_leverage: int
    enabled: bool

    @property
    def spot_capital_usdt(self) -> Decimal:
        return self.spot_budget_limit

    @property
    def futures_capital_usdt(self) -> Decimal:
        return self.futures_margin_budget_limit

    @property
    def total_capital_usdt(self) -> Decimal:
        return self.spot_capital_usdt + self.futures_capital_usdt

    @property
    def max_futures_notional(self) -> Decimal:
        return self.futures_capital_usdt * Decimal(self.futures_leverage)
