from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    Exchange,
    ExecutionBroker,
    MarketDataStatus,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.market import RouteMarketSnapshot
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.exchange.base.models import BestBidAsk


@dataclass(frozen=True, slots=True)
class RouteMarketSnapshotRecord:
    route_id: int
    spot_bid: Decimal | None
    spot_ask: Decimal | None
    futures_bid: Decimal | None
    futures_ask: Decimal | None
    spot_spread_rate: Decimal | None
    futures_spread_rate: Decimal | None
    entry_basis_rate: Decimal | None
    captured_at: datetime
    data_quality: MarketDataStatus
    spot_quote_age_seconds: Decimal | None
    futures_quote_age_seconds: Decimal | None


@dataclass(frozen=True, slots=True)
class RouteMarketRow:
    route: StrategyRoute
    market: RouteMarketSnapshotRecord | None


@dataclass(frozen=True, slots=True)
class MarketStatusSummary:
    quotes: int
    route_snapshots: int
    fresh_routes: int
    stale_routes: int
    invalid_routes: int
    newest_quote_at: datetime | None
    newest_snapshot_at: datetime | None


class MarketQuoteRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_many(self, quotes: Sequence[BestBidAsk]) -> int:
        rows = tuple(
            (
                quote.instrument_id,
                quote.bid_price,
                quote.bid_quantity,
                quote.ask_price,
                quote.ask_quantity,
                quote.timestamp,
                quote.received_at,
            )
            for quote in quotes
            if quote.instrument_id is not None
        )
        if not rows:
            return 0
        await self._db.executemany(
            """
            INSERT INTO market_quotes (
                instrument_id,
                bid_price,
                bid_quantity,
                ask_price,
                ask_quantity,
                exchange_timestamp,
                received_at,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
            ON CONFLICT (instrument_id) DO UPDATE SET
                bid_price = EXCLUDED.bid_price,
                bid_quantity = EXCLUDED.bid_quantity,
                ask_price = EXCLUDED.ask_price,
                ask_quantity = EXCLUDED.ask_quantity,
                exchange_timestamp = EXCLUDED.exchange_timestamp,
                received_at = EXCLUDED.received_at,
                updated_at = NOW()
            """,
            rows,
        )
        return len(rows)

    async def list_latest_for_instruments(
        self,
        instrument_ids: Sequence[int],
    ) -> Mapping[int, BestBidAsk]:
        if not instrument_ids:
            return {}
        rows = await self._db.fetch(
            """
            SELECT mq.instrument_id,
                   mq.bid_price,
                   mq.bid_quantity,
                   mq.ask_price,
                   mq.ask_quantity,
                   mq.exchange_timestamp,
                   mq.received_at,
                   ei.exchange_symbol,
                   ei.market_type,
                   e.code AS exchange_code
            FROM market_quotes mq
            JOIN exchange_instruments ei ON ei.id = mq.instrument_id
            JOIN exchanges e ON e.id = ei.exchange_id
            WHERE mq.instrument_id = ANY($1::bigint[])
            """,
            list(instrument_ids),
        )
        return {_int(row["instrument_id"]): _quote_from_row(row) for row in rows}

    async def status_summary(self) -> tuple[int, datetime | None]:
        row = await self._db.fetchrow(
            """
            SELECT COUNT(*)::int AS quotes,
                   MAX(received_at) AS newest_quote_at
            FROM market_quotes
            """
        )
        if row is None:
            return 0, None
        return _int(row["quotes"] or 0), _datetime_or_none(row["newest_quote_at"])


class RouteMarketSnapshotRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_many(self, snapshots: Sequence[RouteMarketSnapshot]) -> int:
        if not snapshots:
            return 0
        await self._db.executemany(
            """
            INSERT INTO route_market_snapshots (
                route_id,
                spot_bid,
                spot_ask,
                futures_bid,
                futures_ask,
                spot_spread_rate,
                futures_spread_rate,
                entry_basis_rate,
                captured_at,
                data_quality,
                spot_quote_age_seconds,
                futures_quote_age_seconds,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, NOW())
            ON CONFLICT (route_id) DO UPDATE SET
                spot_bid = EXCLUDED.spot_bid,
                spot_ask = EXCLUDED.spot_ask,
                futures_bid = EXCLUDED.futures_bid,
                futures_ask = EXCLUDED.futures_ask,
                spot_spread_rate = EXCLUDED.spot_spread_rate,
                futures_spread_rate = EXCLUDED.futures_spread_rate,
                entry_basis_rate = EXCLUDED.entry_basis_rate,
                captured_at = EXCLUDED.captured_at,
                data_quality = EXCLUDED.data_quality,
                spot_quote_age_seconds = EXCLUDED.spot_quote_age_seconds,
                futures_quote_age_seconds = EXCLUDED.futures_quote_age_seconds,
                updated_at = NOW()
            """,
            tuple(_snapshot_args(snapshot) for snapshot in snapshots),
        )
        return len(snapshots)

    async def list_snapshots(
        self,
        route_ids: Sequence[int],
    ) -> Mapping[int, RouteMarketSnapshotRecord]:
        if not route_ids:
            return {}
        rows = await self._db.fetch(
            """
            SELECT route_id,
                   spot_bid,
                   spot_ask,
                   futures_bid,
                   futures_ask,
                   spot_spread_rate,
                   futures_spread_rate,
                   entry_basis_rate,
                   captured_at,
                   data_quality,
                   spot_quote_age_seconds,
                   futures_quote_age_seconds
            FROM route_market_snapshots
            WHERE route_id = ANY($1::bigint[])
            """,
            list(route_ids),
        )
        return {_int(row["route_id"]): _snapshot_from_row(row) for row in rows}

    async def get_snapshot(self, route_id: int) -> RouteMarketSnapshotRecord | None:
        rows = await self.list_snapshots((route_id,))
        return rows.get(route_id)

    async def list_route_market_rows(
        self,
        *,
        base_asset: str | None = None,
        limit: int = 20,
        sort: str = "basis",
    ) -> tuple[RouteMarketRow, ...]:
        order_by = "rms.entry_basis_rate DESC NULLS LAST"
        if sort == "age":
            order_by = (
                "GREATEST(rms.spot_quote_age_seconds, rms.futures_quote_age_seconds) "
                "ASC NULLS LAST"
            )
        elif sort == "base":
            order_by = "s.base_asset, se.code, fe.code"
        params: list[object] = []
        where = "WHERE sr.route_eligible = TRUE AND sr.route_status = 'ACTIVE'"
        if base_asset:
            params.append(base_asset.upper())
            where += f" AND s.base_asset = ${len(params)}"
        params.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT sr.symbol_id,
                   sr.id,
                   s.base_asset,
                   COALESCE(s.quote_asset, 'USDT') AS quote_asset,
                   se.code AS spot_exchange,
                   spot.exchange_symbol AS spot_symbol,
                   spot.id AS spot_instrument_id,
                   fe.code AS futures_exchange,
                   fut.exchange_symbol AS futures_symbol,
                   fut.id AS futures_instrument_id,
                   sr.execution_broker,
                   sr.route_status,
                   sr.route_eligible,
                   rms.route_id,
                   rms.spot_bid,
                   rms.spot_ask,
                   rms.futures_bid,
                   rms.futures_ask,
                   rms.spot_spread_rate,
                   rms.futures_spread_rate,
                   rms.entry_basis_rate,
                   rms.captured_at,
                   rms.data_quality,
                   rms.spot_quote_age_seconds,
                   rms.futures_quote_age_seconds
            FROM strategy_routes sr
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            LEFT JOIN route_market_snapshots rms ON rms.route_id = sr.id
            {where}
            ORDER BY {order_by}
            LIMIT ${len(params)}
            """,
            *params,
        )
        return tuple(_route_market_row_from_row(row) for row in rows)

    async def status_summary(self) -> tuple[int, int, int, int, datetime | None]:
        row = await self._db.fetchrow(
            """
            SELECT COUNT(*)::int AS route_snapshots,
                   COUNT(*) FILTER (WHERE data_quality = 'FRESH')::int AS fresh_routes,
                   COUNT(*) FILTER (WHERE data_quality = 'STALE')::int AS stale_routes,
                   COUNT(*) FILTER (WHERE data_quality = 'INVALID')::int AS invalid_routes,
                   MAX(captured_at) AS newest_snapshot_at
            FROM route_market_snapshots
            """
        )
        if row is None:
            return 0, 0, 0, 0, None
        return (
            _int(row["route_snapshots"] or 0),
            _int(row["fresh_routes"] or 0),
            _int(row["stale_routes"] or 0),
            _int(row["invalid_routes"] or 0),
            _datetime_or_none(row["newest_snapshot_at"]),
        )


async def market_status_summary(
    quotes: MarketQuoteRepository,
    snapshots: RouteMarketSnapshotRepository,
) -> MarketStatusSummary:
    quote_count, newest_quote_at = await quotes.status_summary()
    (
        route_snapshots,
        fresh_routes,
        stale_routes,
        invalid_routes,
        newest_snapshot_at,
    ) = await snapshots.status_summary()
    return MarketStatusSummary(
        quotes=quote_count,
        route_snapshots=route_snapshots,
        fresh_routes=fresh_routes,
        stale_routes=stale_routes,
        invalid_routes=invalid_routes,
        newest_quote_at=newest_quote_at,
        newest_snapshot_at=newest_snapshot_at,
    )


def _snapshot_args(snapshot: RouteMarketSnapshot) -> tuple[object, ...]:
    spot = snapshot.spot_quote
    futures = snapshot.futures_quote
    return (
        snapshot.route_id,
        spot.bid_price if spot is not None else None,
        spot.ask_price if spot is not None else None,
        futures.bid_price if futures is not None else None,
        futures.ask_price if futures is not None else None,
        snapshot.spot_spread_rate,
        snapshot.futures_spread_rate,
        snapshot.entry_basis_rate,
        snapshot.captured_at,
        snapshot.freshness.value,
        snapshot.spot_age_seconds,
        snapshot.futures_age_seconds,
    )


def _quote_from_row(row: Mapping[str, object]) -> BestBidAsk:
    return BestBidAsk(
        exchange=Exchange(str(row["exchange_code"])),
        market_type=MarketType(str(row["market_type"])),
        instrument_id=_int(row["instrument_id"]),
        symbol=str(row["exchange_symbol"]),
        bid_price=_decimal(row["bid_price"]),
        bid_quantity=_decimal(row["bid_quantity"]),
        ask_price=_decimal(row["ask_price"]),
        ask_quantity=_decimal(row["ask_quantity"]),
        timestamp=_datetime_or_none(row["exchange_timestamp"]),
        received_at=_datetime(row["received_at"]),
    )


def _snapshot_from_row(row: Mapping[str, object]) -> RouteMarketSnapshotRecord:
    return RouteMarketSnapshotRecord(
        route_id=_int(row["route_id"]),
        spot_bid=_decimal_or_none(row["spot_bid"]),
        spot_ask=_decimal_or_none(row["spot_ask"]),
        futures_bid=_decimal_or_none(row["futures_bid"]),
        futures_ask=_decimal_or_none(row["futures_ask"]),
        spot_spread_rate=_decimal_or_none(row["spot_spread_rate"]),
        futures_spread_rate=_decimal_or_none(row["futures_spread_rate"]),
        entry_basis_rate=_decimal_or_none(row["entry_basis_rate"]),
        captured_at=_datetime(row["captured_at"]),
        data_quality=MarketDataStatus(str(row["data_quality"])),
        spot_quote_age_seconds=_decimal_or_none(row["spot_quote_age_seconds"]),
        futures_quote_age_seconds=_decimal_or_none(row["futures_quote_age_seconds"]),
    )


def _route_market_row_from_row(row: Mapping[str, object]) -> RouteMarketRow:
    route = StrategyRoute(
        id=_int(row["id"]),
        symbol_id=_int(row["symbol_id"]),
        base_asset=str(row["base_asset"]),
        quote_asset=str(row["quote_asset"]),
        spot_exchange=Exchange(str(row["spot_exchange"])),
        spot_symbol=str(row["spot_symbol"]),
        spot_instrument_id=_int(row["spot_instrument_id"]),
        futures_exchange=Exchange(str(row["futures_exchange"])),
        futures_symbol=str(row["futures_symbol"]),
        futures_instrument_id=_int(row["futures_instrument_id"]),
        execution_broker=ExecutionBroker(str(row["execution_broker"])),
        route_status=RouteStatus(str(row["route_status"])),
        route_eligible=bool(row["route_eligible"]),
    )
    market = _snapshot_from_row(row) if row["route_id"] is not None else None
    return RouteMarketRow(route=route, market=market)


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _int(value: object) -> int:
    return int(str(value))


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise TypeError(f"Expected datetime, got {type(value)!r}.")


def _datetime_or_none(value: object) -> datetime | None:
    if value is None:
        return None
    return _datetime(value)
