from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

import asyncpg

from funding_terminal.db.database import Database
from funding_terminal.domain.trade_registration import (
    ChangeKind,
    ExecutionFacts,
    ForecastSnapshot,
    RegistrationAnalysis,
    TradeRecord,
    snapshot_json,
    validate_execution_change,
)


class TradeConflict(ValueError):
    pass


class RegistrationUnavailable(ValueError):
    pass


TRADE_FIELDS = (
    ("symbol_id", "bigint"),
    ("route_id", "bigint"),
    ("base_asset", "text"),
    ("status", "text"),
    ("total_budget", "numeric"),
    ("reserve", "numeric"),
    ("reserve_allocations", "jsonb"),
    ("used_capital", "numeric"),
    ("entry_basis", "numeric"),
    ("delta_quantity", "numeric"),
    ("mismatch_rate", "numeric"),
    ("hedge_quality", "text"),
    ("hedge_tolerance", "numeric"),
    ("opened_at", "timestamptz"),
    ("hedge_completed_at", "timestamptz"),
    ("reason", "text"),
    ("comment", "text"),
    ("actual_snapshot", "jsonb"),
    ("analysis_snapshot", "jsonb"),
)
LEG_FIELDS = (
    ("trade_id", "bigint"),
    ("exchange_id", "smallint"),
    ("instrument_id", "bigint"),
    ("market_type", "text"),
    ("direction", "text"),
    ("quantity", "numeric"),
    ("net_quantity", "numeric"),
    ("contracts", "numeric"),
    ("entry_price", "numeric"),
    ("notional", "numeric"),
    ("margin", "numeric"),
    ("leverage", "numeric"),
    ("margin_mode", "text"),
    ("fee_amount", "numeric"),
    ("fee_currency", "text"),
    ("fee_usdt", "numeric"),
    ("fee_conversion_rate", "numeric"),
    ("fee_conversion_source", "text"),
    ("fee_conversion_at", "timestamptz"),
    ("opened_at", "timestamptz"),
    ("liquidation_price", "numeric"),
    ("order_id", "text"),
    ("execution_complete", "boolean"),
)


def _columns(fields: tuple[tuple[str, str], ...]) -> str:
    return ", ".join(name for name, _ in fields)


def _record(fields: tuple[tuple[str, str], ...]) -> str:
    return ", ".join(f"{name} {kind}" for name, kind in fields)


def _decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _trade_from_row(row: Any) -> TradeRecord:
    analysis = RegistrationAnalysis.model_validate(_decoded(row["analysis_snapshot"]))
    return TradeRecord(
        id=row["id"],
        forecast=ForecastSnapshot.model_validate(_decoded(row["snapshot"])),
        status=row["status"],
        revision=row["revision"],
        registered_at=row["registered_at"],
        updated_at=row["updated_at"],
        opened_at=row["opened_at"],
        hedge_completed_at=row["hedge_completed_at"],
        facts=ExecutionFacts.model_validate(_decoded(row["actual_snapshot"])),
        hedge=analysis.hedge,
        economics=analysis.economics,
        warnings=analysis.warnings,
    )


class TradeRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def available(self) -> bool:
        return bool(
            await self.db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version=16) "
                "AND to_regclass('public.trades') IS NOT NULL "
                "AND to_regclass('public.trade_forecasts') IS NOT NULL "
                "AND to_regclass('public.trade_legs') IS NOT NULL "
                "AND to_regclass('public.trade_events') IS NOT NULL"
            )
        )

    async def require_available(self) -> None:
        if not await self.available():
            raise RegistrationUnavailable(
                "Регистрация недоступна: миграция 016 ожидает отдельного разрешения "
                "на применение к этой базе. Существующий калькулятор работает без неё."
            )

    async def save_forecast(self, snapshot: ForecastSnapshot) -> ForecastSnapshot:
        await self.require_available()
        digest = hashlib.sha256(snapshot_json(snapshot.payload).encode()).hexdigest()
        async with self.db.transaction() as c:
            await c.execute(
                """INSERT INTO trade_forecasts
                (id,schema_version,symbol_id,route_id,spot_instrument_id,futures_instrument_id,
                 asset,calculated_at,expires_at,configuration_revision,saved_at,snapshot,payload_hash)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13)
                ON CONFLICT(id) DO NOTHING""",
                snapshot.id,
                snapshot.schema_version,
                snapshot.symbol_id,
                snapshot.route_id,
                snapshot.spot_instrument_id,
                snapshot.futures_instrument_id,
                snapshot.asset,
                snapshot.calculated_at,
                snapshot.expires_at,
                snapshot.configuration_revision,
                snapshot.saved_at,
                snapshot_json(snapshot),
                digest,
            )
            row = await c.fetchrow(
                "SELECT snapshot,payload_hash FROM trade_forecasts WHERE id=$1", snapshot.id
            )
            assert row is not None
            if row["payload_hash"] != digest:
                raise TradeConflict("Этот прогноз уже сохранён с другим содержимым.")
            return ForecastSnapshot.model_validate(_decoded(row["snapshot"]))

    async def get_forecast(self, forecast_id: UUID) -> ForecastSnapshot | None:
        row = await self.db.fetchrow(
            "SELECT snapshot FROM trade_forecasts WHERE id=$1", forecast_id
        )
        return ForecastSnapshot.model_validate(_decoded(row["snapshot"])) if row else None

    async def recent_forecasts(self) -> tuple[ForecastSnapshot, ...]:
        rows = await self.db.fetch(
            "SELECT f.snapshot FROM trade_forecasts f LEFT JOIN trades t ON t.forecast_id=f.id "
            "WHERE t.id IS NULL ORDER BY f.saved_at DESC LIMIT 10"
        )
        return tuple(ForecastSnapshot.model_validate(_decoded(r["snapshot"])) for r in rows)

    async def get_unfinished(self) -> TradeRecord | None:
        if not await self.available():
            return None
        row = await self.db.fetchrow(
            "SELECT t.*,f.snapshot FROM trades t JOIN trade_forecasts f ON f.id=t.forecast_id "
            "WHERE t.status IN ('ACTIVE','INCOMPLETE')"
        )
        return _trade_from_row(row) if row else None

    async def get(self, trade_id: int) -> TradeRecord | None:
        row = await self.db.fetchrow(
            "SELECT t.*,f.snapshot FROM trades t JOIN trade_forecasts f ON f.id=t.forecast_id "
            "WHERE t.id=$1",
            trade_id,
        )
        return _trade_from_row(row) if row else None

    async def events(self, trade_id: int) -> tuple[dict[str, Any], ...]:
        rows = await self.db.fetch(
            "SELECT event_type,occurred_at,comment,previous_values,new_values FROM trade_events "
            "WHERE trade_id=$1 ORDER BY id",
            trade_id,
        )
        return tuple(
            {
                **dict(r),
                "previous_values": _decoded(r["previous_values"]),
                "new_values": _decoded(r["new_values"]),
            }
            for r in rows
        )

    async def _save_legs(
        self,
        c: asyncpg.Connection,
        trade_id: int,
        snapshot: ForecastSnapshot,
        facts: ExecutionFacts,
    ) -> None:
        for key, leg, instrument_id, market, direction in (
            ("spot_instrument", facts.spot, snapshot.spot_instrument_id, "SPOT", "LONG"),
            (
                "futures_instrument",
                facts.futures,
                snapshot.futures_instrument_id,
                "PERPETUAL",
                "SHORT",
            ),
        ):
            if leg is None:
                continue
            instrument = snapshot.payload["opening"][key]
            payload = {
                "trade_id": trade_id,
                "exchange_id": instrument["exchange_id"],
                "instrument_id": instrument_id,
                "market_type": market,
                "direction": direction,
                "quantity": leg.quantity,
                "net_quantity": leg.net_quantity,
                "contracts": leg.contracts,
                "entry_price": leg.price,
                "notional": leg.notional,
                "margin": leg.margin,
                "leverage": leg.leverage,
                "margin_mode": leg.margin_mode,
                "fee_amount": leg.fee.amount,
                "fee_currency": leg.fee.currency,
                "fee_usdt": leg.fee.usdt_value,
                "fee_conversion_rate": leg.fee.conversion_rate,
                "fee_conversion_source": leg.fee.conversion_source,
                "fee_conversion_at": leg.fee.conversion_at,
                "opened_at": leg.opened_at,
                "liquidation_price": leg.liquidation_price,
                "order_id": leg.order_id,
                "execution_complete": leg.execution_complete,
            }
            updates = ", ".join(
                f"{name}=EXCLUDED.{name}"
                for name, _ in LEG_FIELDS
                if name
                not in ("trade_id", "market_type", "instrument_id", "exchange_id", "direction")
            )
            await c.execute(
                f"INSERT INTO trade_legs ({_columns(LEG_FIELDS)}) "
                f"SELECT * FROM jsonb_to_record($1::jsonb) AS x({_record(LEG_FIELDS)}) "
                f"ON CONFLICT(trade_id,market_type) DO UPDATE SET {updates}",
                snapshot_json(payload),
            )

    async def save(
        self,
        snapshot: ForecastSnapshot,
        facts: ExecutionFacts,
        analysis: RegistrationAnalysis,
        *,
        request_id: UUID,
        trade_id: int | None = None,
        expected_revision: int | None = None,
        correction_reason: str = "",
        change_kind: ChangeKind = "CORRECTION",
    ) -> TradeRecord:
        await self.require_available()
        digest = hashlib.sha256(
            snapshot_json(
                {
                    "forecast_id": snapshot.id,
                    "facts": facts,
                    "reason": correction_reason,
                    "change_kind": change_kind,
                }
            ).encode()
        ).hexdigest()
        async with self.db.transaction() as c:
            await c.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('funding:manual-trade',0))"
            )
            event = await c.fetchrow(
                "SELECT trade_id,request_hash FROM trade_events WHERE request_id=$1",
                request_id,
            )
            if event:
                if event["request_hash"] != digest or (trade_id and event["trade_id"] != trade_id):
                    raise TradeConflict(
                        "Ключ повторной отправки уже использован для других данных."
                    )
                saved_id = int(event["trade_id"])
            else:
                payload = {
                    "symbol_id": snapshot.symbol_id,
                    "route_id": snapshot.route_id,
                    "base_asset": snapshot.asset,
                    "status": analysis.status,
                    "total_budget": facts.total_budget,
                    "reserve": facts.reserve,
                    "reserve_allocations": facts.reserve_allocations,
                    "used_capital": analysis.economics.used_capital,
                    "entry_basis": analysis.economics.entry_basis,
                    "delta_quantity": analysis.hedge.delta_quantity,
                    "mismatch_rate": analysis.hedge.mismatch_rate,
                    "hedge_quality": analysis.hedge.quality,
                    "hedge_tolerance": analysis.hedge.tolerance,
                    "opened_at": analysis.opened_at,
                    "hedge_completed_at": analysis.hedge_completed_at,
                    "reason": facts.reason,
                    "comment": facts.comment,
                    "actual_snapshot": facts,
                    "analysis_snapshot": analysis,
                }
                previous = None
                if trade_id is None:
                    if await c.fetchval(
                        "SELECT id FROM trades WHERE status IN ('ACTIVE','INCOMPLETE')"
                    ):
                        raise TradeConflict(
                            "Уже существует незавершённая сделка. "
                            "Параллельный учёт другой реальной позиции не поддерживается."
                        )
                    if await c.fetchval("SELECT id FROM trades WHERE forecast_id=$1", snapshot.id):
                        raise TradeConflict("Этот прогноз уже связан с зарегистрированной сделкой.")
                    saved_id = int(
                        await c.fetchval(
                            "INSERT INTO trades(forecast_id,request_id,request_hash,"
                            f"{_columns(TRADE_FIELDS)}) "
                            f"SELECT $1,$2,$3,x.* FROM jsonb_to_record($4::jsonb) "
                            f"AS x({_record(TRADE_FIELDS)}) RETURNING id",
                            snapshot.id,
                            request_id,
                            digest,
                            snapshot_json(payload),
                        )
                    )
                else:
                    old = await c.fetchrow("SELECT * FROM trades WHERE id=$1 FOR UPDATE", trade_id)
                    if old is None or old["status"] == "CLOSED":
                        raise TradeConflict("Сделка недоступна для исправления.")
                    if old["forecast_id"] != snapshot.id or old["revision"] != expected_revision:
                        raise TradeConflict("Сделка изменилась. Откройте свежую форму исправления.")
                    if not correction_reason.strip():
                        raise TradeConflict(
                            "Укажите причину исправления ошибочно введённых данных."
                        )
                    previous = {
                        "facts": _decoded(old["actual_snapshot"]),
                        "analysis": _decoded(old["analysis_snapshot"]),
                        "revision": old["revision"],
                    }
                    old_facts = ExecutionFacts.model_validate(previous["facts"])
                    validate_execution_change(old_facts, facts, change_kind)
                    if (old_facts.spot and not facts.spot) or (
                        old_facts.futures and not facts.futures
                    ):
                        raise TradeConflict(
                            "Нельзя удалить зарегистрированную ногу. "
                            "Закрытие или изменение реальной позиции пока не поддерживается."
                        )
                    await c.execute(
                        f"UPDATE trades SET ({_columns(TRADE_FIELDS)}) = "
                        "(SELECT * FROM jsonb_to_record($2::jsonb) "
                        f"AS x({_record(TRADE_FIELDS)})), "
                        "revision=revision+1, updated_at=NOW() WHERE id=$1",
                        trade_id,
                        snapshot_json(payload),
                    )
                    saved_id = trade_id
                await self._save_legs(c, saved_id, snapshot, facts)
                await c.execute(
                    """INSERT INTO trade_events
                    (trade_id,request_id,request_hash,event_type,previous_values,new_values,comment)
                    VALUES($1,$2,$3,$4,$5::jsonb,$6::jsonb,$7)""",
                    saved_id,
                    request_id,
                    digest,
                    "CORRECTED" if trade_id else "REGISTERED",
                    snapshot_json(previous) if previous else None,
                    snapshot_json(
                        {
                            "facts": facts,
                            "analysis": analysis,
                            "revision": (expected_revision or 0) + 1,
                            "change_kind": change_kind if trade_id else "REGISTRATION",
                        }
                    ),
                    correction_reason,
                )
        result = await self.get(saved_id)
        assert result is not None
        return result
