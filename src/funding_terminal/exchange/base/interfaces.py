from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol

from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.exchange.base.models import (
    BestBidAsk,
    CurrentFundingSnapshot,
    ExchangeInstrument,
    FundingIntervalInfo,
    NormalizedFundingEvent,
    OrderBookSnapshot,
)


class ExchangeAdapter(Protocol):
    @property
    def exchange(self) -> Exchange:
        raise NotImplementedError

    async def get_spot_instruments(self) -> Sequence[ExchangeInstrument]:
        raise NotImplementedError

    async def get_perpetual_instruments(self) -> Sequence[ExchangeInstrument]:
        raise NotImplementedError

    async def get_funding_history(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
    ) -> Sequence[NormalizedFundingEvent]:
        raise NotImplementedError

    async def get_current_funding(self) -> Mapping[str, CurrentFundingSnapshot]:
        raise NotImplementedError

    async def get_funding_interval_info(self) -> Mapping[str, FundingIntervalInfo]:
        raise NotImplementedError

    async def get_best_bid_ask(self, market_type: MarketType) -> Mapping[str, BestBidAsk]:
        raise NotImplementedError

    async def get_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        limit: int = 100,
    ) -> OrderBookSnapshot:
        raise NotImplementedError

    async def health_check(self) -> bool:
        raise NotImplementedError

    async def aclose(self) -> None:
        raise NotImplementedError
