from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, MarketType


@dataclass(frozen=True, slots=True)
class ExchangeInstrument:
    exchange: Exchange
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

    @property
    def is_usdt_spot(self) -> bool:
        return self.market_type == MarketType.SPOT and self.quote_asset == "USDT"

    @property
    def is_usdt_perpetual(self) -> bool:
        return (
            self.market_type == MarketType.PERPETUAL
            and self.quote_asset == "USDT"
            and self.margin_asset == "USDT"
        )

    @property
    def is_active(self) -> bool:
        return self.trading_allowed and self.status.upper() == "TRADING"


@dataclass(frozen=True, slots=True)
class NormalizedFundingEvent:
    exchange: Exchange
    futures_symbol: str
    funding_time: datetime
    funding_rate: Decimal
    mark_price: Decimal | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class CurrentFundingSnapshot:
    exchange: Exchange
    futures_symbol: str
    mark_price: Decimal | None
    index_price: Decimal | None
    last_funding_rate: Decimal | None
    next_funding_time: datetime | None
    interest_rate: Decimal | None
    funding_interval_hours: Decimal | None = None


@dataclass(frozen=True, slots=True)
class FundingIntervalInfo:
    exchange: Exchange
    futures_symbol: str
    funding_interval_hours: Decimal


@dataclass(frozen=True, slots=True)
class BestBidAsk:
    exchange: Exchange
    market_type: MarketType
    instrument_id: int | None
    symbol: str
    bid_price: Decimal
    bid_quantity: Decimal
    ask_price: Decimal
    ask_quantity: Decimal
    timestamp: datetime | None
    received_at: datetime


@dataclass(frozen=True, slots=True)
class OrderBookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class OrderBookSnapshot:
    exchange: Exchange
    market_type: MarketType
    instrument_id: int | None
    symbol: str
    bids: tuple[OrderBookLevel, ...]
    asks: tuple[OrderBookLevel, ...]
    exchange_timestamp: datetime | None
    received_at: datetime
