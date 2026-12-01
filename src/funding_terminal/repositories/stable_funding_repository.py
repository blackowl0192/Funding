from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import FundingSymbol
from funding_terminal.domain.stable_funding import RealizedPayment

REFRESH_JOB = "stable-funding-refresh"


@dataclass(frozen=True, slots=True)
class ScannerUniverse:
    assets: tuple[str, ...]
    symbols: tuple[FundingSymbol, ...]
    spots: tuple[tuple[int, tuple[Exchange, ...]], ...]


class StableFundingRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def universe(self) -> ScannerUniverse:
        rows = await self.db.fetch(
            """
            /* stable_scanner_universe: physical availability, not candidate scores */
            WITH spots AS (
                SELECT ei.base_asset, array_agg(DISTINCT e.code ORDER BY e.code) AS venues
                FROM exchange_instruments ei JOIN exchanges e ON e.id=ei.exchange_id
                WHERE e.enabled AND e.code IN ('BINANCE', 'BYBIT')
                  AND ei.market_type='SPOT' AND ei.quote_asset='USDT'
                  AND ei.status='TRADING' AND ei.trading_allowed
                GROUP BY ei.base_asset
            ), futures AS (
                SELECT ei.id, ei.base_asset, ei.exchange_id, ei.exchange_symbol, e.code
                FROM exchange_instruments ei JOIN exchanges e ON e.id=ei.exchange_id
                WHERE e.enabled AND e.code IN ('BINANCE', 'BYBIT')
                  AND ei.market_type='PERPETUAL' AND ei.contract_type='PERPETUAL'
                  AND ei.quote_asset='USDT' AND ei.margin_asset='USDT'
                  AND ei.status='TRADING' AND ei.trading_allowed
            )
            SELECT s.id AS symbol_id, s.base_asset, f.id AS instrument_id,
                   f.exchange_id, f.exchange_symbol, f.code, spots.venues AS spot_venues
            FROM symbols s LEFT JOIN futures f ON f.base_asset=s.base_asset
            LEFT JOIN spots ON spots.base_asset=s.base_asset
            WHERE s.exchange='BINANCE' AND s.enabled AND COALESCE(s.quote_asset, 'USDT')='USDT'
            ORDER BY s.base_asset, f.code, f.exchange_symbol, f.id
            """
        )
        assets: set[str] = set()
        symbols: list[FundingSymbol] = []
        spots: list[tuple[int, tuple[Exchange, ...]]] = []
        for row in rows:
            asset = str(row["base_asset"])
            assets.add(asset)
            if row["instrument_id"] is None:
                continue
            instrument_id = int(row["instrument_id"])
            symbols.append(
                FundingSymbol(
                    int(row["symbol_id"]),
                    asset,
                    str(row["exchange_symbol"]),
                    Exchange(row["code"]),
                    int(row["exchange_id"]),
                    instrument_id,
                )
            )
            spot_venues = tuple(Exchange(item) for item in row["spot_venues"] or ())
            spots.append((instrument_id, spot_venues))
        return ScannerUniverse(tuple(sorted(assets)), tuple(symbols), tuple(spots))

    async def event_versions(self, ids: tuple[int, ...]) -> dict[int, tuple[int, int]]:
        if not ids:
            return {}
        rows = await self.db.fetch(
            """
            /* stable_scanner_versions: count also detects late commits of smaller IDs */
            SELECT futures_instrument_id, MAX(id) AS last_id, COUNT(*) AS event_count
            FROM funding_events WHERE futures_instrument_id=ANY($1::bigint[])
            GROUP BY futures_instrument_id
            """,
            list(ids),
        )
        return {
            int(row["futures_instrument_id"]): (int(row["last_id"]), int(row["event_count"]))
            for row in rows
        }

    async def histories(
        self,
        ids: tuple[int, ...],
        watermark: int,
    ) -> dict[int, tuple[RealizedPayment, ...]]:
        if not ids:
            return {}
        rows = await self.db.fetch(
            """
            /* stable_scanner_history: uses existing instrument/time indexes */
            SELECT futures_instrument_id, funding_time, funding_rate
            FROM funding_events WHERE futures_instrument_id=ANY($1::bigint[]) AND id <= $2
            ORDER BY futures_instrument_id, funding_time
            """,
            list(ids),
            watermark,
        )
        grouped: dict[int, list[RealizedPayment]] = {}
        for row in rows:
            grouped.setdefault(int(row["futures_instrument_id"]), []).append(
                RealizedPayment(
                    row["funding_time"],
                    Decimal(row["funding_rate"]),
                )
            )
        return {key: tuple(value) for key, value in grouped.items()}

    async def due_history_ids(self, ids: tuple[int, ...]) -> tuple[int, ...]:
        if not ids:
            return ()
        rows = await self.db.fetch(
            """
            SELECT ei.id FROM exchange_instruments ei
            LEFT JOIN funding_current fc ON fc.futures_instrument_id=ei.id
            LEFT JOIN funding_sync_state ss ON ss.futures_instrument_id=ei.id
            LEFT JOIN LATERAL (
                SELECT funding_time FROM funding_events fe WHERE fe.futures_instrument_id=ei.id
                ORDER BY funding_time DESC LIMIT 1
            ) latest ON TRUE
            WHERE ei.id=ANY($1::bigint[]) AND (
                latest.funding_time IS NULL OR ss.history_synced_at IS NULL OR
                (COALESCE(fc.funding_interval_hours, 1) * interval '1 hour'
                    + latest.funding_time + interval '30 seconds' <= NOW()
                 AND ss.history_synced_at < NOW() - interval '1 minute'))
            ORDER BY ei.id
            """,
            list(ids),
        )
        return tuple(int(row["id"]) for row in rows)

    async def refresh_state(self) -> dict[str, object]:
        row = await self.db.fetchrow("SELECT * FROM collector_jobs WHERE name=$1", REFRESH_JOB)
        if row is None:
            return {"status": "IDLE", "checkpoint": {}}
        result = dict(row)
        checkpoint = result.get("checkpoint")
        if isinstance(checkpoint, str):
            result["checkpoint"] = json.loads(checkpoint)
        return result

    async def request_refresh(self) -> dict[str, object]:
        # One atomic UPSERT also deduplicates requests across Web processes.
        await self.db.execute(
            """
            INSERT INTO collector_jobs (name, status, started_at, completed_at, error, checkpoint)
            VALUES ($1, 'PENDING', NOW(), NULL, NULL, '{"phase":"current","exchange_index":0}')
            ON CONFLICT (name) DO UPDATE SET status='PENDING', started_at=NOW(),
                completed_at=NULL, duration_seconds=NULL, error=NULL,
                checkpoint=EXCLUDED.checkpoint || jsonb_build_object(
                    'provider_failures',
                    COALESCE(collector_jobs.checkpoint->'provider_failures', '{}')
                )
            WHERE collector_jobs.status NOT IN ('PENDING', 'RUNNING')
            """,
            REFRESH_JOB,
        )
        return await self.refresh_state()

    async def save_refresh(
        self,
        checkpoint: Mapping[str, object],
        *,
        status: str = "RUNNING",
    ) -> None:
        done = status in {"COMPLETED", "PARTIAL"}
        errors = checkpoint.get("errors", [])
        message = "; ".join(str(error) for error in errors) if isinstance(errors, list) else ""
        await self.db.execute(
            """
            UPDATE collector_jobs SET status=$2, checkpoint=$3::jsonb,
                completed_at=CASE WHEN $4 THEN NOW() ELSE NULL END,
                last_success_at=CASE WHEN $2='COMPLETED' THEN NOW() ELSE last_success_at END,
                duration_seconds=EXTRACT(EPOCH FROM (clock_timestamp()-started_at)),
                error=$5 WHERE name=$1
            """,
            REFRESH_JOB,
            status,
            json.dumps(dict(checkpoint)),
            done,
            message or None,
        )

    async def provider_failures(self) -> dict[Exchange, datetime]:
        state = await self.refresh_state()
        checkpoint = state.get("checkpoint")
        if not isinstance(checkpoint, dict):
            return {}
        failed = checkpoint.get("provider_failures", {})
        return (
            {
                Exchange(key): datetime.fromisoformat(value)
                for key, value in failed.items()
                if key in {"BINANCE", "BYBIT"}
            }
            if isinstance(failed, dict)
            else {}
        )
