from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    Exchange,
    ExecutionBroker,
    MarketDataStatus,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.market import RouteMarketSnapshot, quote_is_valid
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.exchange.base.models import BestBidAsk

logger = logging.getLogger(__name__)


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
        invalid_ids = tuple(
            quote.instrument_id
            for quote in quotes
            if quote.instrument_id is not None and not quote_is_valid(quote)
        )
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
            if quote.instrument_id is not None and quote_is_valid(quote)
        )
        if not rows and not invalid_ids:
            return 0
        async with self._db.transaction() as connection:
            if invalid_ids:
                await connection.execute(
                    "UPDATE market_quotes SET is_valid=FALSE, updated_at=NOW() "
                    "WHERE instrument_id=ANY($1::bigint[])",
                    list(invalid_ids),
                )
                logger.warning(
                    "Invalid quotes quarantined: count=%s instruments=%s",
                    len(invalid_ids),
                    invalid_ids[:10],
                )
            await connection.executemany(
                """
            INSERT INTO market_quotes (
                instrument_id,
                bid_price,
                bid_quantity,
                ask_price,
                ask_quantity,
                exchange_timestamp,
                received_at,
                is_valid,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, TRUE, NOW())
            ON CONFLICT (instrument_id) DO UPDATE SET
                bid_price = EXCLUDED.bid_price,
                bid_quantity = EXCLUDED.bid_quantity,
                ask_price = EXCLUDED.ask_price,
                ask_quantity = EXCLUDED.ask_quantity,
                exchange_timestamp = EXCLUDED.exchange_timestamp,
                received_at = EXCLUDED.received_at,
                is_valid = TRUE,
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
              AND mq.is_valid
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
        *,
        stale_seconds: int = 10,
        now: datetime | None = None,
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
        return {
            _int(row["route_id"]): _snapshot_from_row(
                row,
                stale_seconds=stale_seconds,
                now=now,
            )
            for row in rows
        }

    async def get_snapshot(
        self,
        route_id: int,
        *,
        stale_seconds: int = 10,
        now: datetime | None = None,
    ) -> RouteMarketSnapshotRecord | None:
        rows = await self.list_snapshots((route_id,), stale_seconds=stale_seconds, now=now)
        return rows.get(route_id)

    async def list_route_market_rows(
        self,
        *,
        base_asset: str | None = None,
        limit: int = 20,
        sort: str = "basis",
        stale_seconds: int = 10,
        now: datetime | None = None,
    ) -> tuple[RouteMarketRow, ...]:
        order_by = "rms.entry_basis_rate DESC NULLS LAST"
        if sort == "age":
            order_by = (
                "GREATEST(rms.spot_quote_age_seconds, rms.futures_quote_age_seconds) ASC NULLS LAST"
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
        return tuple(
            _route_market_row_from_row(row, stale_seconds=stale_seconds, now=now) for row in rows
        )

    async def status_summary(
        self,
        *,
        stale_seconds: int = 10,
        now: datetime | None = None,
    ) -> tuple[int, int, int, int, datetime | None]:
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
            """
        )
        if not rows:
            return 0, 0, 0, 0, None
        snapshots = tuple(
            _snapshot_from_row(row, stale_seconds=stale_seconds, now=now) for row in rows
        )
        return (
            len(snapshots),
            sum(1 for item in snapshots if item.data_quality == MarketDataStatus.FRESH),
            sum(1 for item in snapshots if item.data_quality == MarketDataStatus.STALE),
            sum(1 for item in snapshots if item.data_quality == MarketDataStatus.INVALID),
            max((item.captured_at for item in snapshots), default=None),
        )


async def market_status_summary(
    quotes: MarketQuoteRepository,
    snapshots: RouteMarketSnapshotRepository,
    *,
    stale_seconds: int = 10,
    now: datetime | None = None,
) -> MarketStatusSummary:
    quote_count, newest_quote_at = await quotes.status_summary()
    (
        route_snapshots,
        fresh_routes,
        stale_routes,
        invalid_routes,
        newest_snapshot_at,
    ) = await snapshots.status_summary(stale_seconds=stale_seconds, now=now)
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


def _snapshot_from_row(
    row: Mapping[str, object],
    *,
    stale_seconds: int = 10,
    now: datetime | None = None,
) -> RouteMarketSnapshotRecord:
    captured_at = _datetime(row["captured_at"])
    stored_status = MarketDataStatus(str(row["data_quality"]))
    spot_age = _decimal_or_none(row["spot_quote_age_seconds"])
    futures_age = _decimal_or_none(row["futures_quote_age_seconds"])
    current_status, current_spot_age, current_futures_age = _current_freshness(
        stored_status,
        captured_at=captured_at,
        spot_age_seconds=spot_age,
        futures_age_seconds=futures_age,
        stale_seconds=stale_seconds,
        now=now,
    )
    return RouteMarketSnapshotRecord(
        route_id=_int(row["route_id"]),
        spot_bid=_decimal_or_none(row["spot_bid"]),
        spot_ask=_decimal_or_none(row["spot_ask"]),
        futures_bid=_decimal_or_none(row["futures_bid"]),
        futures_ask=_decimal_or_none(row["futures_ask"]),
        spot_spread_rate=_decimal_or_none(row["spot_spread_rate"]),
        futures_spread_rate=_decimal_or_none(row["futures_spread_rate"]),
        entry_basis_rate=_decimal_or_none(row["entry_basis_rate"]),
        captured_at=captured_at,
        data_quality=current_status,
        spot_quote_age_seconds=current_spot_age,
        futures_quote_age_seconds=current_futures_age,
    )


def _route_market_row_from_row(
    row: Mapping[str, object],
    *,
    stale_seconds: int = 10,
    now: datetime | None = None,
) -> RouteMarketRow:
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
    market = (
        _snapshot_from_row(row, stale_seconds=stale_seconds, now=now)
        if row["route_id"] is not None
        else None
    )
    return RouteMarketRow(route=route, market=market)


def _current_freshness(
    stored_status: MarketDataStatus,
    *,
    captured_at: datetime,
    spot_age_seconds: Decimal | None,
    futures_age_seconds: Decimal | None,
    stale_seconds: int,
    now: datetime | None,
) -> tuple[MarketDataStatus, Decimal | None, Decimal | None]:
    if stored_status == MarketDataStatus.INVALID:
        return MarketDataStatus.INVALID, spot_age_seconds, futures_age_seconds
    evaluated_at = now or datetime.now(UTC)
    wall_age = Decimal(str(max((evaluated_at - captured_at).total_seconds(), 0.0)))
    current_spot_age = _current_age(captured_at, spot_age_seconds, evaluated_at)
    current_futures_age = _current_age(captured_at, futures_age_seconds, evaluated_at)
    ages = tuple(
        age for age in (current_spot_age, current_futures_age, wall_age) if age is not None
    )
    if any(age > Decimal(stale_seconds) for age in ages):
        return MarketDataStatus.STALE, current_spot_age, current_futures_age
    return MarketDataStatus.FRESH, current_spot_age, current_futures_age


def _current_age(
    captured_at: datetime,
    stored_age_seconds: Decimal | None,
    now: datetime,
) -> Decimal | None:
    if stored_age_seconds is None:
        return None
    wall_age = Decimal(str(max((now - captured_at).total_seconds(), 0.0)))
    return stored_age_seconds + wall_age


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
