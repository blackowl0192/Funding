from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    Exchange,
    ExecutionBroker,
    MarketDataStatus,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.market import route_market_snapshot
from funding_terminal.domain.routes import ExchangeInstrumentRecord, StrategyRoute
from funding_terminal.exchange.base.models import BestBidAsk, OrderBookLevel, OrderBookSnapshot
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    RouteMarketSnapshotRepository,
)
from funding_terminal.services.market_service import (
    MarketDataService,
    OrderBookService,
    RouteMarketService,
)

NOW = datetime(2026, 8, 7, 12, tzinfo=UTC)


class FakeInstrumentRepo:
    async def list_active_usdt(self, market_type: MarketType, *, exchanges=None):  # noqa: ANN001
        exchange = exchanges[0] if exchanges else Exchange.BINANCE
        if market_type == MarketType.SPOT:
            return (_instrument(10, exchange, MarketType.SPOT),)
        return (_instrument(20, exchange, MarketType.PERPETUAL),)


class FakeQuoteRepo:
    def __init__(self, quotes_by_instrument=None):  # noqa: ANN001
        self.upserted = ()
        self.quotes_by_instrument = quotes_by_instrument or {}

    async def upsert_many(self, quotes):
        self.upserted = tuple(quotes)
        return len(quotes)

    async def list_latest_for_instruments(self, instrument_ids):  # noqa: ANN001
        return {
            instrument_id: quote
            for instrument_id, quote in self.quotes_by_instrument.items()
            if instrument_id in instrument_ids
        }


class FakeSnapshotRepo:
    def __init__(self) -> None:
        self.snapshots = ()

    async def upsert_many(self, snapshots):
        self.snapshots = tuple(snapshots)
        return len(snapshots)


class FakeRouteRepo:
    def __init__(self, routes=()):  # noqa: ANN001
        self.routes = routes

    async def list_routes(self, *, base_asset=None, eligible_only=False):  # noqa: ANN001
        return self.routes

    async def get_route(self, route_id: int):
        return next((route for route in self.routes if route.id == route_id), None)


class FakeAdapter:
    def __init__(self, exchange: Exchange) -> None:
        self.exchange = exchange

    async def get_best_bid_ask(self, market_type: MarketType):
        return {
            "ADAUSDT": _quote(
                exchange=self.exchange,
                market_type=market_type,
                bid=Decimal("0.7000") if market_type == MarketType.SPOT else Decimal("0.7015"),
                ask=Decimal("0.7001") if market_type == MarketType.SPOT else Decimal("0.7016"),
            )
        }

    async def get_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        limit: int = 100,
    ):
        if market_type == MarketType.SPOT:
            return _book(
                exchange=self.exchange,
                market_type=market_type,
                asks=(("0.7000", "1000"), ("0.7010", "3000")),
                bids=(("0.6999", "1000"),),
            )
        return _book(
            exchange=self.exchange,
            market_type=market_type,
            bids=(("0.7015", "3000"), ("0.7010", "3000")),
            asks=(("0.7016", "1000"),),
        )


class FakeRegistry:
    def __init__(self) -> None:
        self.adapters = {
            Exchange.BINANCE: FakeAdapter(Exchange.BINANCE),
            Exchange.BYBIT: FakeAdapter(Exchange.BYBIT),
        }

    def select(self, exchanges=None):  # noqa: ANN001
        if not exchanges:
            return tuple(self.adapters.values())
        return tuple(self.adapters[exchange] for exchange in exchanges)

    def get(self, exchange: Exchange):
        return self.adapters[exchange]


class FakeDb:
    @asynccontextmanager
    async def transaction(self):
        yield self

    def __init__(self, rows=()) -> None:  # noqa: ANN001
        self.executed = ()
        self.rows = tuple(rows)

    async def executemany(self, query: str, args):  # noqa: ANN001
        self.executed = tuple(args)

    async def fetch(self, query: str, *args):  # noqa: ANN001
        if "WHERE route_id = ANY" in query and args:
            route_ids = set(args[0])
            return [row for row in self.rows if row["route_id"] in route_ids]
        return list(self.rows)


@pytest.mark.asyncio
async def test_market_data_service_batches_and_upserts_matching_quotes() -> None:
    quote_repo = FakeQuoteRepo()

    result = await MarketDataService(
        FakeRegistry(),  # type: ignore[arg-type]
        FakeInstrumentRepo(),  # type: ignore[arg-type]
        quote_repo,  # type: ignore[arg-type]
    ).sync_market_quotes((Exchange.BINANCE,))

    assert result.success == 1
    assert result.quotes_upserted == 2
    assert {quote.instrument_id for quote in quote_repo.upserted} == {10, 20}


@pytest.mark.asyncio
async def test_route_market_service_builds_fresh_missing_and_stale_snapshots() -> None:
    routes = (
        _route(1, spot_instrument_id=10, futures_instrument_id=20),
        _route(2, spot_instrument_id=11, futures_instrument_id=21),
    )
    current_time = datetime.now(UTC)
    quotes = {
        10: _quote(instrument_id=10, market_type=MarketType.SPOT, received_at=current_time),
        20: _quote(
            instrument_id=20,
            market_type=MarketType.PERPETUAL,
            bid=Decimal("0.7015"),
            ask=Decimal("0.7016"),
            received_at=current_time,
        ),
        11: _quote(
            instrument_id=11,
            market_type=MarketType.SPOT,
            received_at=current_time - timedelta(seconds=30),
        ),
    }
    snapshot_repo = FakeSnapshotRepo()

    count = await RouteMarketService(
        FakeRouteRepo(routes),  # type: ignore[arg-type]
        FakeQuoteRepo(quotes),  # type: ignore[arg-type]
        snapshot_repo,  # type: ignore[arg-type]
        Settings(database_url="postgresql://example", market_data_stale_seconds=10),
    ).rebuild_snapshots()

    assert count == 2
    assert snapshot_repo.snapshots[0].freshness == MarketDataStatus.FRESH
    assert snapshot_repo.snapshots[0].entry_basis_rate == Decimal("0.7015") / Decimal("0.7001") - 1
    assert snapshot_repo.snapshots[1].freshness == MarketDataStatus.INVALID


@pytest.mark.asyncio
async def test_order_book_service_analyzes_spot_buy_and_futures_short() -> None:
    route_repo = FakeRouteRepo(
        (_route(1, spot_exchange=Exchange.BINANCE, futures_exchange=Exchange.BYBIT),)
    )

    analysis = await OrderBookService(
        FakeRegistry(),  # type: ignore[arg-type]
        route_repo,  # type: ignore[arg-type]
    ).analyze_route(1, spot_budget=Decimal("2000"))

    assert analysis.spot_estimate.fully_fillable is True
    assert analysis.futures_estimate.fully_fillable is True
    assert analysis.spot_estimate.filled_base_quantity > Decimal("0")
    assert analysis.executable_vwap_basis_rate is not None
    assert analysis.futures.exchange == Exchange.BYBIT


@pytest.mark.asyncio
async def test_market_quote_repository_upserts_latest_quotes() -> None:
    db = FakeDb()
    repo = MarketQuoteRepository(db)  # type: ignore[arg-type]

    inserted = await repo.upsert_many((_quote(instrument_id=10),))

    assert inserted == 1
    assert db.executed[0][0] == 10
    assert db.executed[0][1] == Decimal("0.7000")


@pytest.mark.asyncio
async def test_route_market_snapshot_repository_upserts_latest_snapshots() -> None:
    db = FakeDb()
    repo = RouteMarketSnapshotRepository(db)  # type: ignore[arg-type]
    snapshot = route_market_snapshot(
        route_id=1,
        spot_quote=_quote(instrument_id=10, market_type=MarketType.SPOT),
        futures_quote=_quote(
            instrument_id=20,
            market_type=MarketType.PERPETUAL,
            bid=Decimal("0.7015"),
            ask=Decimal("0.7016"),
        ),
        now=NOW,
        stale_seconds=10,
    )

    inserted = await repo.upsert_many((snapshot,))

    assert inserted == 1
    assert db.executed[0][0] == 1
    assert db.executed[0][7] == Decimal("0.7015") / Decimal("0.7001") - 1
    assert db.executed[0][9] == "FRESH"


@pytest.mark.asyncio
async def test_stored_fresh_route_snapshot_recomputes_stale_by_wall_clock() -> None:
    repo = RouteMarketSnapshotRepository(
        FakeDb(
            (
                {
                    "route_id": 1,
                    "spot_bid": Decimal("0.7000"),
                    "spot_ask": Decimal("0.7001"),
                    "futures_bid": Decimal("0.7015"),
                    "futures_ask": Decimal("0.7016"),
                    "spot_spread_rate": Decimal("0.0001"),
                    "futures_spread_rate": Decimal("0.0001"),
                    "entry_basis_rate": Decimal("0.002"),
                    "captured_at": NOW - timedelta(days=1),
                    "data_quality": "FRESH",
                    "spot_quote_age_seconds": Decimal("1"),
                    "futures_quote_age_seconds": Decimal("1"),
                },
            )
        )  # type: ignore[arg-type]
    )

    snapshots = await repo.list_snapshots((1,), stale_seconds=10, now=NOW)
    summary = await repo.status_summary(stale_seconds=10, now=NOW)

    assert snapshots[1].data_quality == MarketDataStatus.STALE
    assert snapshots[1].spot_quote_age_seconds is not None
    assert snapshots[1].spot_quote_age_seconds > Decimal("10")
    assert summary[1:4] == (0, 1, 0)


def _instrument(
    identifier: int,
    exchange: Exchange,
    market_type: MarketType,
) -> ExchangeInstrumentRecord:
    return ExchangeInstrumentRecord(
        id=identifier,
        exchange=exchange,
        exchange_id=1,
        market_type=market_type,
        exchange_symbol="ADAUSDT",
        base_asset="ADA",
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
        contract_type="PERPETUAL" if market_type == MarketType.PERPETUAL else None,
        margin_asset="USDT" if market_type == MarketType.PERPETUAL else None,
    )


def _route(
    route_id: int,
    *,
    spot_exchange: Exchange = Exchange.BINANCE,
    futures_exchange: Exchange = Exchange.BINANCE,
    spot_instrument_id: int = 10,
    futures_instrument_id: int = 20,
) -> StrategyRoute:
    return StrategyRoute(
        id=route_id,
        symbol_id=1,
        base_asset="ADA",
        quote_asset="USDT",
        spot_exchange=spot_exchange,
        spot_symbol="ADAUSDT",
        spot_instrument_id=spot_instrument_id,
        futures_exchange=futures_exchange,
        futures_symbol="ADAUSDT",
        futures_instrument_id=futures_instrument_id,
        execution_broker=ExecutionBroker.TIGER,
        route_status=RouteStatus.ACTIVE,
        route_eligible=True,
    )


def _quote(
    *,
    exchange: Exchange = Exchange.BINANCE,
    market_type: MarketType = MarketType.SPOT,
    instrument_id: int | None = None,
    bid: Decimal = Decimal("0.7000"),
    ask: Decimal = Decimal("0.7001"),
    received_at: datetime = NOW,
) -> BestBidAsk:
    return BestBidAsk(
        exchange=exchange,
        market_type=market_type,
        instrument_id=instrument_id,
        symbol="ADAUSDT",
        bid_price=bid,
        bid_quantity=Decimal("1000"),
        ask_price=ask,
        ask_quantity=Decimal("1000"),
        timestamp=None,
        received_at=received_at,
    )


def _book(
    *,
    exchange: Exchange,
    market_type: MarketType,
    bids: tuple[tuple[str, str], ...],
    asks: tuple[tuple[str, str], ...],
) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        exchange=exchange,
        market_type=market_type,
        instrument_id=None,
        symbol="ADAUSDT",
        bids=tuple(OrderBookLevel(Decimal(price), Decimal(quantity)) for price, quantity in bids),
        asks=tuple(OrderBookLevel(Decimal(price), Decimal(quantity)) for price, quantity in asks),
        exchange_timestamp=None,
        received_at=datetime.now(UTC),
    )
