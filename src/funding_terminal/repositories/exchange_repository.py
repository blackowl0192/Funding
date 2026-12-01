from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import asyncpg

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    CandidateStatus,
    Exchange,
    ExecutionBroker,
    MarketType,
    RouteStatus,
)
from funding_terminal.domain.funding import FundingSymbol
from funding_terminal.domain.routes import (
    ExchangeAvailability,
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    ExchangeRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.exchange.base.models import ExchangeInstrument


@dataclass(frozen=True, slots=True)
class MultiExchangeDashboardStats:
    enabled_exchanges: int
    assets: int
    active_exchange_instruments: int
    eligible_routes: int
    binance_funding_instruments: int
    bybit_funding_instruments: int


@dataclass(frozen=True, slots=True)
class CanonicalAssetRecord:
    id: int
    base_asset: str
    quote_asset: str


class ExchangeRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_enabled(self) -> tuple[ExchangeRecord, ...]:
        rows = await self._db.fetch(
            """
            SELECT id, code, display_name, enabled
            FROM exchanges
            WHERE enabled = TRUE
            ORDER BY code
            """
        )
        return tuple(_exchange_from_row(row) for row in rows)

    async def list_all(self) -> tuple[ExchangeRecord, ...]:
        rows = await self._db.fetch(
            """
            SELECT id, code, display_name, enabled
            FROM exchanges
            ORDER BY code
            """
        )
        return tuple(_exchange_from_row(row) for row in rows)

    async def get_id(self, exchange: Exchange) -> int:
        value = await self._db.fetchval(
            """
            SELECT id
            FROM exchanges
            WHERE code = $1
            """,
            exchange.value,
        )
        if value is None:
            raise ValueError(f"Exchange {exchange.value} is not configured.")
        return int(value)


class ExchangeInstrumentRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_snapshot(
        self, exchange: Exchange, instruments: Sequence[ExchangeInstrument]
    ) -> int:
        if not instruments or any(item.exchange != exchange for item in instruments):
            raise ValueError("Metadata snapshot is empty or contains a different exchange.")
        async with self._db.transaction() as connection:
            await connection.execute("SELECT pg_advisory_xact_lock($1)", 741201)
            await connection.execute(
                """
                UPDATE exchange_instruments ei
                SET status='INACTIVE', trading_allowed=FALSE, updated_at=NOW()
                FROM exchanges e
                WHERE e.id=ei.exchange_id AND e.code=$1
                  AND ei.market_type IN ('SPOT', 'PERPETUAL')
                """, exchange.value,
            )
            return await self.upsert_many(instruments, connection=connection)

    async def deactivate_exchange_market(self, exchange: Exchange, market_type: MarketType) -> None:
        await self._db.execute(
            """
            UPDATE exchange_instruments ei
            SET status = 'INACTIVE',
                trading_allowed = FALSE,
                updated_at = NOW()
            FROM exchanges e
            WHERE e.id = ei.exchange_id
              AND e.code = $1
              AND ei.market_type = $2
            """,
            exchange.value,
            market_type.value,
        )

    async def upsert_many(
        self, instruments: Sequence[ExchangeInstrument],
        *, connection: asyncpg.Connection | None = None,
    ) -> int:
        if not instruments:
            return 0
        executor = connection if connection is not None else self._db
        exchange_rows = await executor.fetch("SELECT id, code FROM exchanges")
        exchange_ids = {str(row["code"]): _int(row["id"]) for row in exchange_rows}
        await executor.executemany(
            """
            INSERT INTO exchange_instruments (
                exchange_id,
                market_type,
                exchange_symbol,
                base_asset,
                quote_asset,
                status,
                trading_allowed,
                contract_type,
                margin_asset,
                price_tick_size,
                quantity_step_size,
                minimum_quantity,
                minimum_notional,
                metadata_updated_at,
                updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                $11, $12, $13, NOW(), NOW()
            )
            ON CONFLICT (exchange_id, market_type, exchange_symbol) DO UPDATE SET
                base_asset = EXCLUDED.base_asset,
                quote_asset = EXCLUDED.quote_asset,
                status = EXCLUDED.status,
                trading_allowed = EXCLUDED.trading_allowed,
                contract_type = EXCLUDED.contract_type,
                margin_asset = EXCLUDED.margin_asset,
                price_tick_size = EXCLUDED.price_tick_size,
                quantity_step_size = EXCLUDED.quantity_step_size,
                minimum_quantity = EXCLUDED.minimum_quantity,
                minimum_notional = EXCLUDED.minimum_notional,
                metadata_updated_at = EXCLUDED.metadata_updated_at,
                updated_at = NOW()
            """,
            tuple(
                (
                    exchange_ids[item.exchange.value],
                    item.market_type.value,
                    item.exchange_symbol,
                    item.base_asset,
                    item.quote_asset,
                    item.status,
                    item.trading_allowed,
                    item.contract_type,
                    item.margin_asset,
                    item.price_tick_size,
                    item.quantity_step_size,
                    item.minimum_quantity,
                    item.minimum_notional,
                )
                for item in instruments
                if item.exchange.value in exchange_ids
            ),
        )
        return len(instruments)

    async def list_active_usdt(
        self,
        market_type: MarketType,
        *,
        exchanges: Sequence[Exchange] | None = None,
    ) -> tuple[ExchangeInstrumentRecord, ...]:
        exchange_filter = _exchange_values(exchanges)
        rows = await self._db.fetch(
            """
            SELECT ei.*, e.code AS exchange_code
            FROM exchange_instruments ei
            JOIN exchanges e ON e.id = ei.exchange_id
            WHERE ei.market_type = $1
              AND ei.quote_asset = 'USDT'
              AND ei.status = 'TRADING'
              AND ei.trading_allowed = TRUE
              AND ($1 <> 'PERPETUAL' OR ei.contract_type = 'PERPETUAL')
              AND ($1 <> 'PERPETUAL' OR ei.margin_asset = 'USDT')
              AND ($2::text[] IS NULL OR e.code = ANY($2::text[]))
            ORDER BY ei.base_asset, e.code, ei.market_type
            """,
            market_type.value,
            exchange_filter,
        )
        return tuple(_instrument_from_row(row) for row in rows)

    async def list_discovered_base_assets(
        self,
        *,
        exchanges: Sequence[Exchange] | None = None,
    ) -> tuple[str, ...]:
        exchange_filter = _exchange_values(exchanges)
        rows = await self._db.fetch(
            """
            SELECT DISTINCT ei.base_asset
            FROM exchange_instruments ei
            JOIN exchanges e ON e.id = ei.exchange_id
            WHERE ei.quote_asset = 'USDT'
              AND ei.status = 'TRADING'
              AND ei.trading_allowed = TRUE
              AND (
                  ei.market_type = 'SPOT'
                  OR (
                      ei.market_type = 'PERPETUAL'
                      AND ei.contract_type = 'PERPETUAL'
                      AND ei.margin_asset = 'USDT'
                  )
              )
              AND ($1::text[] IS NULL OR e.code = ANY($1::text[]))
            ORDER BY ei.base_asset
            """,
            exchange_filter,
        )
        return tuple(str(row["base_asset"]) for row in rows)

    async def get_by_ids(
        self,
        instrument_ids: Sequence[int],
    ) -> tuple[ExchangeInstrumentRecord, ...]:
        if not instrument_ids:
            return ()
        rows = await self._db.fetch(
            """
            SELECT ei.*, e.code AS exchange_code
            FROM exchange_instruments ei
            JOIN exchanges e ON e.id = ei.exchange_id
            WHERE ei.id = ANY($1::bigint[])
            ORDER BY ei.id
            """,
            list(instrument_ids),
        )
        return tuple(_instrument_from_row(row) for row in rows)

    async def list_funding_symbols(
        self,
        *,
        exchanges: Sequence[Exchange] | None = None,
        symbols: Sequence[str] | None = None,
    ) -> tuple[FundingSymbol, ...]:
        exchange_filter = _exchange_values(exchanges)
        normalized_symbols = [item.strip().upper() for item in symbols or () if item.strip()]
        rows = await self._db.fetch(
            """
            SELECT s.id AS symbol_id,
                   s.base_asset,
                   COALESCE(s.quote_asset, 'USDT') AS quote_asset,
                   ei.id AS futures_instrument_id,
                   ei.exchange_id,
                   ei.exchange_symbol AS futures_symbol,
                   e.code AS exchange_code
            FROM symbols s
            JOIN exchange_instruments ei
                ON ei.base_asset = s.base_asset
               AND ei.market_type = 'PERPETUAL'
               AND ei.contract_type = 'PERPETUAL'
               AND ei.quote_asset = 'USDT'
               AND ei.margin_asset = 'USDT'
               AND ei.status = 'TRADING'
               AND ei.trading_allowed = TRUE
            JOIN exchanges e ON e.id = ei.exchange_id
            WHERE s.enabled = TRUE
              AND s.strategy_eligible = TRUE
              AND e.enabled = TRUE
              AND ($1::text[] IS NULL OR e.code = ANY($1::text[]))
              AND (
                  $2::text[] IS NULL
                  OR s.base_asset = ANY($2::text[])
                  OR ei.exchange_symbol = ANY($2::text[])
              )
            ORDER BY s.base_asset, e.code
            """,
            exchange_filter,
            normalized_symbols or None,
        )
        return tuple(
            FundingSymbol(
                symbol_id=_int(row["symbol_id"]),
                base_asset=str(row["base_asset"]),
                futures_symbol=str(row["futures_symbol"]),
                exchange=Exchange(str(row["exchange_code"])),
                exchange_id=_int(row["exchange_id"]),
                futures_instrument_id=_int(row["futures_instrument_id"]),
                quote_asset=str(row["quote_asset"]),
            )
            for row in rows
        )

    async def availability_matrix(self) -> tuple[ExchangeAvailability, ...]:
        rows = await self._db.fetch(
            """
            SELECT s.base_asset,
                   BOOL_OR(e.code = 'BINANCE'
                           AND ei.market_type = 'SPOT'
                           AND ei.status = 'TRADING'
                           AND ei.trading_allowed) AS binance_spot,
                   BOOL_OR(e.code = 'BINANCE'
                           AND ei.market_type = 'PERPETUAL'
                           AND ei.contract_type = 'PERPETUAL'
                           AND ei.status = 'TRADING'
                           AND ei.trading_allowed
                           AND ei.margin_asset = 'USDT') AS binance_perpetual,
                   BOOL_OR(e.code = 'BYBIT'
                           AND ei.market_type = 'SPOT'
                           AND ei.status = 'TRADING'
                           AND ei.trading_allowed) AS bybit_spot,
                   BOOL_OR(e.code = 'BYBIT'
                           AND ei.market_type = 'PERPETUAL'
                           AND ei.contract_type = 'PERPETUAL'
                           AND ei.status = 'TRADING'
                           AND ei.trading_allowed
                           AND ei.margin_asset = 'USDT') AS bybit_perpetual
            FROM symbols s
            LEFT JOIN exchange_instruments ei
                ON ei.base_asset = s.base_asset
               AND ei.quote_asset = COALESCE(s.quote_asset, 'USDT')
            LEFT JOIN exchanges e ON e.id = ei.exchange_id
            WHERE s.enabled = TRUE
              AND s.strategy_eligible = TRUE
            GROUP BY s.base_asset
            ORDER BY s.base_asset
            """
        )
        return tuple(
            ExchangeAvailability(
                base_asset=str(row["base_asset"]),
                binance_spot=_bool_or_false(row, "binance_spot"),
                binance_perpetual=_bool_or_false(row, "binance_perpetual"),
                bybit_spot=_bool_or_false(row, "bybit_spot"),
                bybit_perpetual=_bool_or_false(row, "bybit_perpetual"),
            )
            for row in rows
        )

    async def dashboard_stats(self) -> MultiExchangeDashboardStats:
        row = await self._db.fetchrow(
            """
            SELECT
                (SELECT COUNT(*)::int FROM exchanges WHERE enabled = TRUE) AS enabled_exchanges,
                (SELECT COUNT(*)::int FROM symbols WHERE enabled = TRUE) AS assets,
                (
                    SELECT COUNT(*)::int
                    FROM exchange_instruments
                    WHERE status = 'TRADING' AND trading_allowed = TRUE
                ) AS active_exchange_instruments,
                (
                    SELECT COUNT(*)::int
                    FROM strategy_routes
                    WHERE route_eligible = TRUE AND route_status = 'ACTIVE'
                ) AS eligible_routes,
                (
                    SELECT COUNT(*)::int
                    FROM exchange_instruments ei
                    JOIN exchanges e ON e.id = ei.exchange_id
                    WHERE e.code = 'BINANCE'
                      AND ei.market_type = 'PERPETUAL'
                      AND ei.contract_type = 'PERPETUAL'
                      AND ei.status = 'TRADING'
                      AND ei.trading_allowed = TRUE
                ) AS binance_funding_instruments,
                (
                    SELECT COUNT(*)::int
                    FROM exchange_instruments ei
                    JOIN exchanges e ON e.id = ei.exchange_id
                    WHERE e.code = 'BYBIT'
                      AND ei.market_type = 'PERPETUAL'
                      AND ei.contract_type = 'PERPETUAL'
                      AND ei.status = 'TRADING'
                      AND ei.trading_allowed = TRUE
                ) AS bybit_funding_instruments
            """
        )
        if row is None:
            return MultiExchangeDashboardStats(0, 0, 0, 0, 0, 0)
        return MultiExchangeDashboardStats(
            enabled_exchanges=_int(row["enabled_exchanges"] or 0),
            assets=_int(row["assets"] or 0),
            active_exchange_instruments=_int(row["active_exchange_instruments"] or 0),
            eligible_routes=_int(row["eligible_routes"] or 0),
            binance_funding_instruments=_int(row["binance_funding_instruments"] or 0),
            bybit_funding_instruments=_int(row["bybit_funding_instruments"] or 0),
        )

    async def list_enabled_assets(self) -> tuple[CanonicalAssetRecord, ...]:
        rows = await self._db.fetch(
            """
            SELECT id, base_asset, COALESCE(quote_asset, 'USDT') AS quote_asset
            FROM symbols
            WHERE enabled = TRUE
              AND strategy_eligible = TRUE
            ORDER BY base_asset
            """
        )
        return tuple(
            CanonicalAssetRecord(
                id=_int(row["id"]),
                base_asset=str(row["base_asset"]),
                quote_asset=str(row["quote_asset"]),
            )
            for row in rows
        )


class StrategyRouteRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_routes(self, routes: Sequence[StrategyRoute]) -> int:
        async with self._db.transaction() as connection:
            await connection.execute("SELECT pg_advisory_xact_lock($1)", 741202)
            return await self._replace_routes(routes, connection)

    async def _replace_routes(
        self, routes: Sequence[StrategyRoute], connection: asyncpg.Connection
    ) -> int:
        await connection.execute(
            """
            UPDATE strategy_routes
            SET route_status = 'INACTIVE',
                route_eligible = FALSE,
                updated_at = NOW()
            """
        )
        if not routes:
            return 0
        await connection.executemany(
            """
            INSERT INTO strategy_routes (
                symbol_id,
                spot_instrument_id,
                futures_instrument_id,
                execution_broker,
                route_status,
                route_eligible,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, NOW())
            ON CONFLICT (spot_instrument_id, futures_instrument_id, execution_broker)
            DO UPDATE SET
                symbol_id = EXCLUDED.symbol_id,
                route_status = EXCLUDED.route_status,
                route_eligible = EXCLUDED.route_eligible,
                updated_at = NOW()
            """,
            tuple(
                (
                    route.symbol_id,
                    route.spot_instrument_id,
                    route.futures_instrument_id,
                    route.execution_broker.value,
                    route.route_status.value,
                    route.route_eligible,
                )
                for route in routes
            ),
        )
        return len(routes)

    async def list_routes(
        self,
        *,
        base_asset: str | None = None,
        spot_exchange: Exchange | None = None,
        futures_exchange: Exchange | None = None,
        eligible_only: bool = False,
    ) -> tuple[StrategyRoute, ...]:
        clauses: list[str] = []
        params: list[object] = []
        if base_asset:
            params.append(base_asset.upper())
            clauses.append(f"s.base_asset = ${len(params)}")
        if spot_exchange is not None:
            params.append(spot_exchange.value)
            clauses.append(f"se.code = ${len(params)}")
        if futures_exchange is not None:
            params.append(futures_exchange.value)
            clauses.append(f"fe.code = ${len(params)}")
        if eligible_only:
            clauses.append("sr.route_eligible = TRUE")
            clauses.append("sr.route_status = 'ACTIVE'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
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
                   sr.route_eligible
            FROM strategy_routes sr
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            {where}
            ORDER BY s.base_asset, se.code, fe.code
            """,
            *params,
        )
        return tuple(_route_from_row(row) for row in rows)

    async def list_candidate_routes(
        self,
        *,
        base_asset: str | None = None,
        spot_exchange: Exchange | None = None,
        futures_exchange: Exchange | None = None,
        candidate_statuses: Sequence[CandidateStatus] | None = None,
        sort: str = "priority",
        direction: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[StrategyRoute, ...]:
        where, params = _candidate_route_where(
            base_asset=base_asset,
            spot_exchange=spot_exchange,
            futures_exchange=futures_exchange,
            candidate_statuses=candidate_statuses,
        )
        params.append(limit)
        limit_param = len(params)
        params.append(offset)
        offset_param = len(params)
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
                   sr.route_eligible
            FROM strategy_routes sr
            JOIN funding_candidates fc ON fc.symbol_id = sr.symbol_id
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            LEFT JOIN route_market_snapshots rms ON rms.route_id = sr.id
            {where}
            ORDER BY {_candidate_route_order(sort, direction)}
            LIMIT ${limit_param}
            OFFSET ${offset_param}
            """,
            *params,
        )
        return tuple(_route_from_row(row) for row in rows)

    async def count_candidate_routes(
        self,
        *,
        base_asset: str | None = None,
        spot_exchange: Exchange | None = None,
        futures_exchange: Exchange | None = None,
        candidate_statuses: Sequence[CandidateStatus] | None = None,
    ) -> int:
        where, params = _candidate_route_where(
            base_asset=base_asset,
            spot_exchange=spot_exchange,
            futures_exchange=futures_exchange,
            candidate_statuses=candidate_statuses,
        )
        value = await self._db.fetchval(
            f"""
            SELECT COUNT(*)::int
            FROM strategy_routes sr
            JOIN funding_candidates fc ON fc.symbol_id = sr.symbol_id
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            {where}
            """,
            *params,
        )
        return _int(value or 0)

    async def list_routes_for_opportunity_inputs(
        self,
        *,
        symbol_ids: Sequence[int],
        futures_instrument_ids: Sequence[int],
    ) -> tuple[StrategyRoute, ...]:
        normalized_symbols = sorted({int(item) for item in symbol_ids})
        normalized_futures = sorted({int(item) for item in futures_instrument_ids})
        if not normalized_symbols or not normalized_futures:
            return ()
        rows = await self._db.fetch(
            """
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
                   sr.route_eligible
            FROM strategy_routes sr
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            WHERE sr.symbol_id = ANY($1::bigint[])
              AND sr.futures_instrument_id = ANY($2::bigint[])
              AND sr.route_eligible = TRUE
              AND sr.route_status = 'ACTIVE'
            ORDER BY s.base_asset, fe.code, se.code
            """,
            normalized_symbols,
            normalized_futures,
        )
        return tuple(_route_from_row(row) for row in rows)

    async def get_route(self, route_id: int) -> StrategyRoute | None:
        rows = await self._db.fetch(
            """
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
                   sr.route_eligible
            FROM strategy_routes sr
            JOIN symbols s ON s.id = sr.symbol_id
            JOIN exchange_instruments spot ON spot.id = sr.spot_instrument_id
            JOIN exchanges se ON se.id = spot.exchange_id
            JOIN exchange_instruments fut ON fut.id = sr.futures_instrument_id
            JOIN exchanges fe ON fe.id = fut.exchange_id
            WHERE sr.id = $1
            """,
            route_id,
        )
        if not rows:
            return None
        return _route_from_row(rows[0])


class FeeScheduleRepository:
    def __init__(self, db: Database | asyncpg.Connection) -> None:
        self._db = db

    async def list_schedules(self) -> tuple[FeeSchedule, ...]:
        rows = await self._db.fetch(
            """
            SELECT e.code AS exchange_code,
                   fs.execution_broker,
                   fs.market_type,
                   fs.maker_base_fee,
                   fs.taker_base_fee,
                   fs.discount_rate,
                   fs.rebate_rate,
                   fs.fee_review_required
            FROM exchange_fee_schedules fs
            JOIN exchanges e ON e.id = fs.exchange_id
            ORDER BY e.code, fs.market_type
            """
        )
        schedules: list[FeeSchedule] = []
        for row in rows:
            discount_rate = _decimal(row["discount_rate"])
            schedules.append(
                FeeSchedule(
                    execution_broker=ExecutionBroker(str(row["execution_broker"])),
                    exchange=Exchange(str(row["exchange_code"])),
                    market_type=MarketType(str(row["market_type"])),
                    maker_base_fee=_decimal(row["maker_base_fee"]),
                    taker_base_fee=_decimal(row["taker_base_fee"]),
                    discount_rate=discount_rate,
                    rebate_rate=_decimal_or_none(row["rebate_rate"]),
                    fee_review_required=bool(row["fee_review_required"])
                    or discount_rate != Decimal("0"),
                )
            )
        return tuple(schedules)

    async def update_schedule(self, schedule: FeeSchedule) -> None:
        await self._db.execute(
            """
            INSERT INTO exchange_fee_schedules (
                execution_broker,
                exchange_id,
                market_type,
                maker_base_fee,
                taker_base_fee,
                discount_rate,
                rebate_rate,
                fee_review_required,
                updated_at
            )
            SELECT $1, e.id, $3, $4, $5, $6, $7, $8, NOW()
            FROM exchanges e
            WHERE e.code = $2
            ON CONFLICT (execution_broker, exchange_id, market_type)
            DO UPDATE SET
                maker_base_fee = EXCLUDED.maker_base_fee,
                taker_base_fee = EXCLUDED.taker_base_fee,
                discount_rate = EXCLUDED.discount_rate,
                rebate_rate = EXCLUDED.rebate_rate,
                fee_review_required = EXCLUDED.fee_review_required,
                updated_at = NOW()
            """,
            schedule.execution_broker.value,
            schedule.exchange.value,
            schedule.market_type.value,
            schedule.maker_base_fee,
            schedule.taker_base_fee,
            schedule.discount_rate,
            schedule.rebate_rate,
            schedule.fee_review_required,
        )


class CapitalAllocationRepository:
    def __init__(self, db: Database | asyncpg.Connection) -> None:
        self._db = db

    async def list_allocations(self) -> tuple[ExchangeCapitalAllocation, ...]:
        rows = await self._db.fetch(
            """
            SELECT e.code AS exchange_code,
                   ca.available_capital_usdt,
                   ca.spot_budget_limit,
                   ca.futures_margin_budget_limit,
                   ca.reserve_usdt,
                   ca.futures_leverage,
                   ca.enabled
            FROM exchange_capital_allocations ca
            JOIN exchanges e ON e.id = ca.exchange_id
            ORDER BY e.code
            """
        )
        return tuple(
            ExchangeCapitalAllocation(
                exchange=Exchange(str(row["exchange_code"])),
                available_capital_usdt=_decimal(row["available_capital_usdt"]),
                spot_budget_limit=_decimal(row["spot_budget_limit"]),
                futures_margin_budget_limit=_decimal(row["futures_margin_budget_limit"]),
                reserve_usdt=_decimal(row["reserve_usdt"]),
                futures_leverage=_int(row["futures_leverage"]),
                enabled=bool(row["enabled"]),
            )
            for row in rows
        )

    async def update_allocation(self, allocation: ExchangeCapitalAllocation) -> None:
        await self._db.execute(
            """
            INSERT INTO exchange_capital_allocations (
                exchange_id,
                available_capital_usdt,
                spot_budget_limit,
                futures_margin_budget_limit,
                reserve_usdt,
                futures_leverage,
                enabled,
                updated_at
            )
            SELECT e.id, $2, $3, $4, $5, $6, $7, NOW()
            FROM exchanges e
            WHERE e.code = $1
            ON CONFLICT (exchange_id)
            DO UPDATE SET
                available_capital_usdt = EXCLUDED.available_capital_usdt,
                spot_budget_limit = EXCLUDED.spot_budget_limit,
                futures_margin_budget_limit = EXCLUDED.futures_margin_budget_limit,
                reserve_usdt = EXCLUDED.reserve_usdt,
                futures_leverage = EXCLUDED.futures_leverage,
                enabled = EXCLUDED.enabled,
                updated_at = NOW()
            """,
            allocation.exchange.value,
            allocation.available_capital_usdt,
            allocation.spot_budget_limit,
            allocation.futures_margin_budget_limit,
            allocation.reserve_usdt,
            allocation.futures_leverage,
            allocation.enabled,
        )


def _exchange_values(exchanges: Sequence[Exchange] | None) -> list[str] | None:
    if not exchanges:
        return None
    return [exchange.value for exchange in exchanges]


def _exchange_from_row(row: Mapping[str, object]) -> ExchangeRecord:
    return ExchangeRecord(
        id=_int(row["id"]),
        code=Exchange(str(row["code"])),
        display_name=str(row["display_name"]),
        enabled=bool(row["enabled"]),
    )


def _instrument_from_row(row: Mapping[str, object]) -> ExchangeInstrumentRecord:
    metadata_time = row.get("metadata_updated_at")
    return ExchangeInstrumentRecord(
        id=_int(row["id"]),
        exchange=Exchange(str(row["exchange_code"])),
        exchange_id=_int(row["exchange_id"]),
        market_type=MarketType(str(row["market_type"])),
        exchange_symbol=str(row["exchange_symbol"]),
        base_asset=str(row["base_asset"]),
        quote_asset=str(row["quote_asset"]),
        status=str(row["status"] or ""),
        trading_allowed=bool(row["trading_allowed"]),
        contract_type=_str_or_none(row["contract_type"]),
        margin_asset=_str_or_none(row["margin_asset"]),
        price_tick_size=_decimal_or_none(row["price_tick_size"]),
        quantity_step_size=_decimal_or_none(row["quantity_step_size"]),
        minimum_quantity=_decimal_or_none(row["minimum_quantity"]),
        minimum_notional=_decimal_or_none(row["minimum_notional"]),
        metadata_updated_at=metadata_time if isinstance(metadata_time, datetime) else None,
    )


def _candidate_route_where(
    *,
    base_asset: str | None,
    spot_exchange: Exchange | None,
    futures_exchange: Exchange | None,
    candidate_statuses: Sequence[CandidateStatus] | None,
) -> tuple[str, list[object]]:
    statuses = candidate_statuses or (
        CandidateStatus.FUNDING_ELIGIBLE,
        CandidateStatus.READY_FOR_ANALYSIS,
    )
    clauses = [
        "sr.route_eligible = TRUE",
        "sr.route_status = 'ACTIVE'",
    ]
    params: list[object] = []
    params.append([status.value for status in statuses])
    clauses.append(f"fc.status = ANY(${len(params)}::text[])")
    if base_asset:
        params.append(base_asset.upper())
        clauses.append(f"s.base_asset = ${len(params)}")
    if spot_exchange is not None:
        params.append(spot_exchange.value)
        clauses.append(f"se.code = ${len(params)}")
    if futures_exchange is not None:
        params.append(futures_exchange.value)
        clauses.append(f"fe.code = ${len(params)}")
    return f"WHERE {' AND '.join(clauses)}", params


def _candidate_route_order(sort: str, direction: str) -> str:
    order_direction = "ASC" if direction.lower() == "asc" else "DESC"
    market_quality_order = (
        "CASE rms.data_quality "
        "WHEN 'GOOD' THEN 0 "
        "WHEN 'PARTIAL' THEN 1 "
        "WHEN 'STALE' THEN 2 "
        "ELSE 3 END"
    )
    if sort == "symbol":
        return f"s.base_asset {order_direction}, se.code ASC, fe.code ASC"
    if sort == "funding":
        return (
            f"fc.current_funding_rate {order_direction} NULLS LAST, "
            "fc.funding_score DESC NULLS LAST, s.base_asset ASC"
        )
    if sort == "score":
        return (
            f"fc.funding_score {order_direction} NULLS LAST, "
            f"{market_quality_order} ASC, s.base_asset ASC"
        )
    if sort == "basis":
        return (
            f"rms.entry_basis_rate {order_direction} NULLS LAST, "
            "fc.funding_score DESC NULLS LAST, s.base_asset ASC"
        )
    if sort == "market":
        return f"{market_quality_order} ASC, fc.funding_score DESC NULLS LAST, s.base_asset ASC"
    return (
        "fc.funding_score DESC NULLS LAST, "
        f"{market_quality_order} ASC, "
        "ABS(rms.entry_basis_rate) ASC NULLS LAST, "
        "s.base_asset ASC, se.code ASC, fe.code ASC"
    )


def _route_from_row(row: Mapping[str, object]) -> StrategyRoute:
    return StrategyRoute(
        id=_optional_int(row, "id"),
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


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


def _int(value: object) -> int:
    return int(str(value))


def _optional_int(row: Mapping[str, object], key: str) -> int | None:
    try:
        value = row[key]
    except KeyError:
        return None
    if value is None:
        return None
    return _int(value)


def _bool_or_false(row: Mapping[str, object], key: str) -> bool:
    try:
        return bool(row[key])
    except KeyError:
        return False


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _str_or_none(value: object) -> str | None:
    if value is None:
        return None
    return str(value)
