from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from funding_terminal.domain.enums import Exchange, ExecutionBroker, MarketType, RouteStatus
from funding_terminal.domain.funding import format_ratio_percent
from funding_terminal.domain.routes import (
    ExchangeAvailability,
    ExchangeInstrumentRecord,
    StrategyRoute,
)
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.exchange_repository import (
    ExchangeInstrumentRepository,
    StrategyRouteRepository,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InstrumentSyncExchangeResult:
    exchange: Exchange
    spot_count: int
    perpetual_count: int
    upserted_count: int
    error: str | None = None


@dataclass(frozen=True, slots=True)
class InstrumentSyncResult:
    total_exchanges: int
    success: int
    failed: int
    instruments_upserted: int
    results: tuple[InstrumentSyncExchangeResult, ...]


@dataclass(frozen=True, slots=True)
class RouteGenerationResult:
    total_routes: int
    eligible_routes: int
    routes: tuple[StrategyRoute, ...]


class InstrumentSyncService:
    def __init__(
        self,
        registry: ExchangeAdapterRegistry,
        instruments: ExchangeInstrumentRepository,
    ) -> None:
        self._registry = registry
        self._instruments = instruments

    async def sync_instruments(
        self,
        exchanges: Sequence[Exchange] | None = None,
    ) -> InstrumentSyncResult:
        results: list[InstrumentSyncExchangeResult] = []
        success = 0
        failed = 0
        upserted_total = 0
        for adapter in self._registry.select(exchanges):
            try:
                spot = tuple(await adapter.get_spot_instruments())
                perpetual = tuple(await adapter.get_perpetual_instruments())
                await self._instruments.deactivate_exchange_market(
                    adapter.exchange,
                    MarketType.SPOT,
                )
                await self._instruments.deactivate_exchange_market(
                    adapter.exchange,
                    MarketType.PERPETUAL,
                )
                upserted = await self._instruments.upsert_many((*spot, *perpetual))
            except Exception as exc:  # noqa: BLE001
                logger.warning("instrument sync failed exchange=%s error=%s", adapter.exchange, exc)
                failed += 1
                results.append(
                    InstrumentSyncExchangeResult(adapter.exchange, 0, 0, 0, error=str(exc))
                )
                continue
            success += 1
            upserted_total += upserted
            results.append(
                InstrumentSyncExchangeResult(
                    exchange=adapter.exchange,
                    spot_count=len(spot),
                    perpetual_count=len(perpetual),
                    upserted_count=upserted,
                )
            )
        return InstrumentSyncResult(
            total_exchanges=len(results),
            success=success,
            failed=failed,
            instruments_upserted=upserted_total,
            results=tuple(results),
        )


class RouteGenerationService:
    def __init__(
        self,
        instruments: ExchangeInstrumentRepository,
        routes: StrategyRouteRepository,
        execution_broker: ExecutionBroker = ExecutionBroker.TIGER,
    ) -> None:
        self._instruments = instruments
        self._routes = routes
        self._execution_broker = execution_broker

    async def generate_routes(self) -> RouteGenerationResult:
        assets = await self._instruments.list_enabled_assets()
        spot_instruments = await self._instruments.list_active_usdt(MarketType.SPOT)
        perpetual_instruments = await self._instruments.list_active_usdt(MarketType.PERPETUAL)
        spot_by_base = _group_by_base(spot_instruments)
        perpetual_by_base = _group_by_base(perpetual_instruments)
        routes: list[StrategyRoute] = []
        for asset in assets:
            if asset.quote_asset != "USDT":
                continue
            for spot in spot_by_base.get(asset.base_asset, ()):
                for perpetual in perpetual_by_base.get(asset.base_asset, ()):
                    if spot.id is None or perpetual.id is None:
                        continue
                    routes.append(
                        StrategyRoute(
                            symbol_id=asset.id,
                            base_asset=asset.base_asset,
                            quote_asset=asset.quote_asset,
                            spot_exchange=spot.exchange,
                            spot_symbol=spot.exchange_symbol,
                            spot_instrument_id=spot.id,
                            futures_exchange=perpetual.exchange,
                            futures_symbol=perpetual.exchange_symbol,
                            futures_instrument_id=perpetual.id,
                            execution_broker=self._execution_broker,
                            route_status=RouteStatus.ACTIVE,
                            route_eligible=True,
                        )
                    )
        stored = await self._routes.replace_routes(tuple(routes))
        return RouteGenerationResult(
            total_routes=stored,
            eligible_routes=sum(1 for route in routes if route.route_eligible),
            routes=tuple(routes),
        )


def format_route_lines(routes: Sequence[StrategyRoute]) -> list[str]:
    lines = [
        "BASE  SPOT       FUTURES    BROKER  STATUS    ELIGIBLE  FUNDING_SOURCE"
    ]
    for route in routes:
        eligible = "YES" if route.route_eligible else "NO"
        lines.append(
            f"{route.base_asset:<5} "
            f"{route.spot_exchange.value}:{route.spot_symbol:<10} "
            f"{route.futures_exchange.value}:{route.futures_symbol:<10} "
            f"{route.execution_broker.value:<7} "
            f"{route.route_status.value:<9} "
            f"{eligible:<8} "
            f"{route.funding_exchange.value}"
        )
    return lines


def format_availability_lines(rows: Sequence[ExchangeAvailability]) -> list[str]:
    lines = ["BASE  BINANCE_SPOT  BINANCE_PERP  BYBIT_SPOT  BYBIT_PERP"]
    for row in rows:
        lines.append(
            f"{row.base_asset:<5} "
            f"{_yes_no(row.binance_spot):<13} "
            f"{_yes_no(row.binance_perpetual):<13} "
            f"{_yes_no(row.bybit_spot):<11} "
            f"{_yes_no(row.bybit_perpetual)}"
        )
    return lines


def route_estimated_30d_rate_text(route: StrategyRoute, estimated_rate) -> str:
    return f"{route.funding_exchange.value} {format_ratio_percent(estimated_rate)}"


def _group_by_base(
    instruments: Sequence[ExchangeInstrumentRecord],
) -> dict[str, tuple[ExchangeInstrumentRecord, ...]]:
    grouped: dict[str, list[ExchangeInstrumentRecord]] = {}
    for instrument in instruments:
        grouped.setdefault(instrument.base_asset, []).append(instrument)
    return {base: tuple(items) for base, items in grouped.items()}


def _yes_no(value: bool) -> str:
    return "YES" if value else "NO"
