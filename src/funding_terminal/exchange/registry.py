from __future__ import annotations

from collections.abc import Mapping, Sequence

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange
from funding_terminal.exchange.base import ExchangeAdapter
from funding_terminal.exchange.binance.adapter import BinanceExchangeAdapter
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.bybit.adapter import BybitExchangeAdapter
from funding_terminal.exchange.bybit.client import BybitPublicClient
from funding_terminal.exchange.request_budget import PublicApiBudget


class ExchangeAdapterRegistry:
    def __init__(self, adapters: Mapping[Exchange, ExchangeAdapter]) -> None:
        self._adapters = dict(adapters)

    def get(self, exchange: Exchange) -> ExchangeAdapter:
        return self._adapters[exchange]

    def select(self, exchanges: Sequence[Exchange] | None = None) -> tuple[ExchangeAdapter, ...]:
        if not exchanges:
            return tuple(self._adapters.values())
        return tuple(
            self._adapters[exchange] for exchange in exchanges if exchange in self._adapters
        )

    async def aclose(self) -> None:
        seen: set[int] = set()
        for adapter in self._adapters.values():
            marker = id(adapter)
            if marker in seen:
                continue
            seen.add(marker)
            await adapter.aclose()


def build_exchange_registry(
    settings: Settings,
    *,
    binance_client: BinancePublicClient | None = None,
    bybit_client: BybitPublicClient | None = None,
    db: Database | None = None,
) -> ExchangeAdapterRegistry:
    binance_budget = (
        PublicApiBudget(db, Exchange.BINANCE, settings.binance_request_interval_seconds)
        if db is not None else None
    )
    bybit_budget = (
        PublicApiBudget(db, Exchange.BYBIT, settings.bybit_request_interval_seconds)
        if db is not None else None
    )
    binance = binance_client or BinancePublicClient(settings, budget=binance_budget)
    bybit = bybit_client or BybitPublicClient(settings, budget=bybit_budget)
    return ExchangeAdapterRegistry(
        {
            Exchange.BINANCE: BinanceExchangeAdapter(binance),
            Exchange.BYBIT: BybitExchangeAdapter(bybit),
        }
    )
