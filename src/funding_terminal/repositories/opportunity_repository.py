from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange, OpportunityReasonCode, OpportunityStatus
from funding_terminal.domain.funding import DEFAULT_CURRENT_FUNDING_STALE_SECONDS
from funding_terminal.domain.funding_candidates import FUNDING_SCORE_VERSION
from funding_terminal.domain.opportunities import (
    OpportunityRefreshRun,
    OpportunityScoreComponents,
    RouteOpportunityResult,
)
from funding_terminal.repositories.funding_freshness import funding_inputs_current_sql

OPPORTUNITY_SORT_COLUMNS = {
    "score": "opportunity_score",
    "net": "COALESCE(expected_net_result, 0)",
    "return": "COALESCE(return_on_used_capital, 0)",
    "funding": "COALESCE(current_funding, 0)",
    "asset": "asset",
    "updated": "evaluated_at",
}


# Freshness in time is checked separately by callers with their configured TTL.
def _current_inputs(current_stale_seconds: int) -> str:
    funding = funding_inputs_current_sql(
        "fi.id",
        evaluated_sql="route_opportunities.evaluated_at",
        rate_sql="route_opportunities.current_funding",
        current_stale_seconds=current_stale_seconds,
    )
    return f"""
    configuration_revision = (SELECT revision FROM configuration_revision WHERE id = 1)
    AND attempt_status = 'COMPLETED'
    AND EXISTS (
        SELECT 1 FROM strategy_routes sr
        JOIN exchange_instruments si ON si.id = sr.spot_instrument_id
        JOIN exchange_instruments fi ON fi.id = sr.futures_instrument_id
        JOIN symbols s ON s.id = sr.symbol_id
        WHERE sr.id = route_opportunities.route_id
          AND sr.route_status = 'ACTIVE' AND sr.route_eligible
          AND si.status = 'TRADING' AND si.trading_allowed
          AND fi.status = 'TRADING' AND fi.trading_allowed
          AND s.enabled AND s.strategy_eligible
          AND {funding}
          AND EXISTS (
              SELECT 1 FROM funding_candidate_venue_evaluations fve
              WHERE fve.futures_instrument_id=fi.id AND fve.symbol_id=sr.symbol_id
                AND fve.score_version={FUNDING_SCORE_VERSION}
                AND fve.status IN ('FUNDING_ELIGIBLE','READY_FOR_ANALYSIS')
          )
          AND NOT EXISTS (
              SELECT 1 FROM market_quotes mq
              WHERE mq.instrument_id IN (si.id, fi.id) AND NOT mq.is_valid
          )
    )
    """


CURRENT_INPUTS = _current_inputs(DEFAULT_CURRENT_FUNDING_STALE_SECONDS)


class OpportunityRepository:
    def __init__(
        self, db: Database, *, current_stale_seconds: int = DEFAULT_CURRENT_FUNDING_STALE_SECONDS
    ) -> None:
        self._db = db
        self._inputs_sql = _current_inputs(current_stale_seconds)

    async def configuration_revision(self) -> int:
        value = await self._db.fetchval("SELECT revision FROM configuration_revision WHERE id = 1")
        if value is None:
            raise RuntimeError("financial configuration revision is missing")
        return _int(value)

    async def mark_attempts(self, route_ids: Sequence[int], *, error: str | None = None) -> None:
        await self._db.execute(
            """
            UPDATE route_opportunities
            SET attempt_status = $2, last_attempt_at = NOW(), last_error = $3
            WHERE route_id = ANY($1::bigint[])
            """,
            list(route_ids),
            "FAILED" if error else "RUNNING",
            error,
        )

    async def start_run(
        self,
        *,
        candidate_limit: int,
        holding_days: Decimal,
    ) -> OpportunityRefreshRun:
        row = await self._db.fetchrow(
            """
            INSERT INTO opportunity_refresh_runs (
                status,
                candidate_limit,
                holding_days,
                started_at
            )
            VALUES ('RUNNING', $1, $2, NOW())
            RETURNING *
            """,
            candidate_limit,
            holding_days,
        )
        if row is None:
            raise RuntimeError("opportunity refresh run was not created")
        return _run_from_row(row)

    async def finish_run(
        self,
        run_id: int | None,
        *,
        status: str,
        candidates_scanned: int,
        routes_considered: int,
        routes_prefiltered: int,
        routes_analyzed: int,
        opportunities_positive: int,
        opportunities_negative: int,
        unavailable: int,
        errors: Sequence[str],
        duration_seconds: Decimal,
    ) -> OpportunityRefreshRun:
        if run_id is None:
            now = datetime.now(UTC)
            return OpportunityRefreshRun(
                id=None,
                status=status,
                started_at=now,
                completed_at=now,
                candidate_limit=0,
                holding_days=Decimal("0"),
                candidates_scanned=candidates_scanned,
                routes_considered=routes_considered,
                routes_prefiltered=routes_prefiltered,
                routes_analyzed=routes_analyzed,
                opportunities_positive=opportunities_positive,
                opportunities_negative=opportunities_negative,
                unavailable=unavailable,
                error_count=len(errors),
                duration_seconds=duration_seconds,
            )
        row = await self._db.fetchrow(
            """
            UPDATE opportunity_refresh_runs
            SET status = $2,
                completed_at = NOW(),
                candidates_scanned = $3,
                routes_considered = $4,
                routes_prefiltered = $5,
                routes_analyzed = $6,
                opportunities_positive = $7,
                opportunities_negative = $8,
                unavailable = $9,
                error_count = $10,
                duration_seconds = $11,
                errors = $12
            WHERE id = $1
            RETURNING *
            """,
            run_id,
            status,
            candidates_scanned,
            routes_considered,
            routes_prefiltered,
            routes_analyzed,
            opportunities_positive,
            opportunities_negative,
            unavailable,
            len(errors),
            duration_seconds,
            list(errors),
        )
        if row is None:
            raise RuntimeError(f"opportunity refresh run {run_id} was not found")
        return _run_from_row(row)

    async def upsert_results(self, results: Sequence[RouteOpportunityResult]) -> int:
        if not results:
            return 0
        await self._db.executemany(
            """
            INSERT INTO route_opportunities (
                route_id,
                asset,
                spot_exchange,
                futures_exchange,
                funding_score,
                funding_reliability,
                current_funding,
                mean_14d,
                spot_vwap,
                futures_vwap,
                executable_basis,
                spot_slippage,
                futures_slippage,
                hedge_status,
                hedge_mismatch,
                spot_capital_used,
                futures_margin_used,
                futures_notional,
                expected_funding,
                total_fees,
                expected_net_result,
                return_on_used_capital,
                break_even_days,
                opportunity_score,
                opportunity_status,
                reason_codes,
                net_component,
                funding_component,
                execution_component,
                liquidity_component,
                hedge_component,
                evaluated_at,
                configuration_revision,
                holding_days,
                attempt_status,
                last_attempt_at,
                last_error,
                updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                $11, $12, $13, $14, $15, $16, $17, $18, $19,
                $20, $21, $22, $23, $24, $25, $26, $27, $28,
                $29, $30, $31, $32, $33, $34, 'COMPLETED', NOW(), NULL, NOW()
            )
            ON CONFLICT (route_id)
            DO UPDATE SET
                asset = EXCLUDED.asset,
                spot_exchange = EXCLUDED.spot_exchange,
                futures_exchange = EXCLUDED.futures_exchange,
                funding_score = EXCLUDED.funding_score,
                funding_reliability = EXCLUDED.funding_reliability,
                current_funding = EXCLUDED.current_funding,
                mean_14d = EXCLUDED.mean_14d,
                spot_vwap = EXCLUDED.spot_vwap,
                futures_vwap = EXCLUDED.futures_vwap,
                executable_basis = EXCLUDED.executable_basis,
                spot_slippage = EXCLUDED.spot_slippage,
                futures_slippage = EXCLUDED.futures_slippage,
                hedge_status = EXCLUDED.hedge_status,
                hedge_mismatch = EXCLUDED.hedge_mismatch,
                spot_capital_used = EXCLUDED.spot_capital_used,
                futures_margin_used = EXCLUDED.futures_margin_used,
                futures_notional = EXCLUDED.futures_notional,
                expected_funding = EXCLUDED.expected_funding,
                total_fees = EXCLUDED.total_fees,
                expected_net_result = EXCLUDED.expected_net_result,
                return_on_used_capital = EXCLUDED.return_on_used_capital,
                break_even_days = EXCLUDED.break_even_days,
                opportunity_score = EXCLUDED.opportunity_score,
                opportunity_status = EXCLUDED.opportunity_status,
                reason_codes = EXCLUDED.reason_codes,
                net_component = EXCLUDED.net_component,
                funding_component = EXCLUDED.funding_component,
                execution_component = EXCLUDED.execution_component,
                liquidity_component = EXCLUDED.liquidity_component,
                hedge_component = EXCLUDED.hedge_component,
                evaluated_at = EXCLUDED.evaluated_at,
                configuration_revision = EXCLUDED.configuration_revision,
                holding_days = EXCLUDED.holding_days,
                attempt_status = 'COMPLETED',
                last_attempt_at = NOW(),
                last_error = NULL,
                updated_at = NOW()
            """,
            tuple(_result_args(result) for result in results),
        )
        return len(results)

    async def get_by_route_id(self, route_id: int) -> RouteOpportunityResult | None:
        row = await self._db.fetchrow(
            f"""
            SELECT *, ({self._inputs_sql}) AS is_current
            FROM route_opportunities
            WHERE route_id = $1
            """,
            route_id,
        )
        return _result_from_row(row) if row is not None else None

    async def count_results(
        self,
        *,
        asset: str | None = None,
        status: OpportunityStatus | None = None,
        spot_exchange: Exchange | None = None,
        futures_exchange: Exchange | None = None,
        min_score: Decimal | None = None,
        min_return: Decimal | None = None,
        fresh_after: datetime | None = None,
    ) -> int:
        where, params = _filters(
            asset=asset,
            status=status,
            spot_exchange=spot_exchange,
            futures_exchange=futures_exchange,
            min_score=min_score,
            min_return=min_return,
            fresh_after=fresh_after,
            inputs_sql=self._inputs_sql,
        )
        value = await self._db.fetchval(
            f"""
            SELECT COUNT(*)::int
            FROM route_opportunities
            {where}
            """,
            *params,
        )
        return _int(value or 0)

    async def list_results(
        self,
        *,
        asset: str | None = None,
        status: OpportunityStatus | None = None,
        spot_exchange: Exchange | None = None,
        futures_exchange: Exchange | None = None,
        min_score: Decimal | None = None,
        min_return: Decimal | None = None,
        fresh_after: datetime | None = None,
        sort: str = "score",
        direction: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[RouteOpportunityResult, ...]:
        where, params = _filters(
            asset=asset,
            status=status,
            spot_exchange=spot_exchange,
            futures_exchange=futures_exchange,
            min_score=min_score,
            min_return=min_return,
            fresh_after=fresh_after,
            inputs_sql=self._inputs_sql,
        )
        params.append(limit)
        limit_param = len(params)
        params.append(offset)
        offset_param = len(params)
        order = _order_by(sort, direction)
        rows = await self._db.fetch(
            f"""
            SELECT *, ({self._inputs_sql}) AS is_current
            FROM route_opportunities
            {where}
            ORDER BY {order}
            LIMIT ${limit_param}
            OFFSET ${offset_param}
            """,
            *params,
        )
        return tuple(_result_from_row(row) for row in rows)

    async def top_current(
        self,
        *,
        limit: int,
        stale_seconds: int,
    ) -> tuple[RouteOpportunityResult, ...]:
        return await self.list_results(
            fresh_after=datetime.now(UTC) - timedelta(seconds=stale_seconds),
            sort="score",
            direction="desc",
            limit=limit,
        )

    async def last_run(self) -> OpportunityRefreshRun | None:
        row = await self._db.fetchrow(
            """
            SELECT *
            FROM opportunity_refresh_runs
            ORDER BY started_at DESC
            LIMIT 1
            """
        )
        return _run_from_row(row) if row is not None else None


def _filters(
    *,
    asset: str | None,
    status: OpportunityStatus | None,
    spot_exchange: Exchange | None,
    futures_exchange: Exchange | None,
    min_score: Decimal | None,
    min_return: Decimal | None,
    fresh_after: datetime | None,
    inputs_sql: str = CURRENT_INPUTS,
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if asset:
        params.append(f"%{asset.strip().upper()}%")
        clauses.append(f"asset ILIKE ${len(params)}")
    if status is not None:
        params.append(status.value)
        clauses.append(f"opportunity_status = ${len(params)}")
    if spot_exchange is not None:
        params.append(spot_exchange.value)
        clauses.append(f"spot_exchange = ${len(params)}")
    if futures_exchange is not None:
        params.append(futures_exchange.value)
        clauses.append(f"futures_exchange = ${len(params)}")
    if min_score is not None:
        params.append(min_score)
        clauses.append(f"opportunity_score >= ${len(params)}")
    if min_return is not None:
        params.append(min_return)
        clauses.append(f"COALESCE(return_on_used_capital, 0) >= ${len(params)}")
    if fresh_after is not None:
        params.append(fresh_after)
        clauses.append(f"evaluated_at >= ${len(params)}")
        clauses.append(f"({inputs_sql})")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def _order_by(sort: str, direction: str) -> str:
    order_column = OPPORTUNITY_SORT_COLUMNS.get(sort, "opportunity_score")
    order_direction = "ASC" if direction.lower() == "asc" else "DESC"
    if sort == "asset":
        return f"{order_column} {order_direction}, opportunity_score DESC"
    return (
        "CASE opportunity_status "
        "WHEN 'STRONG' THEN 0 "
        "WHEN 'GOOD' THEN 1 "
        "WHEN 'MARGINAL' THEN 2 "
        "WHEN 'NEGATIVE' THEN 3 "
        "ELSE 4 END ASC, "
        f"{order_column} {order_direction} NULLS LAST, asset ASC"
    )


def _result_args(result: RouteOpportunityResult) -> tuple[object, ...]:
    components = result.score_components
    return (
        result.route_id,
        result.asset,
        result.spot_exchange.value,
        result.futures_exchange.value,
        result.funding_score,
        result.funding_reliability,
        result.current_funding,
        result.mean_14d,
        result.spot_vwap,
        result.futures_vwap,
        result.executable_basis,
        result.spot_slippage,
        result.futures_slippage,
        result.hedge_status,
        result.hedge_mismatch,
        result.spot_capital_used,
        result.futures_margin_used,
        result.futures_notional,
        result.expected_funding,
        result.total_fees,
        result.expected_net_result,
        result.return_on_used_capital,
        result.break_even_days,
        result.opportunity_score,
        result.opportunity_status.value,
        [reason.value for reason in result.reason_codes],
        components.net_economics,
        components.funding_quality,
        components.execution_quality,
        components.liquidity_quality,
        components.hedge_quality,
        result.evaluated_at,
        result.configuration_revision,
        result.holding_days,
    )


def _result_from_row(row: Mapping[str, object]) -> RouteOpportunityResult:
    return RouteOpportunityResult(
        route_id=_int(row["route_id"]),
        asset=str(row["asset"]),
        spot_exchange=Exchange(str(row["spot_exchange"])),
        futures_exchange=Exchange(str(row["futures_exchange"])),
        funding_score=_decimal(row["funding_score"]),
        funding_reliability=str(row["funding_reliability"]),
        current_funding=_decimal_or_none(row["current_funding"]),
        mean_14d=_decimal_or_none(row["mean_14d"]),
        spot_vwap=_decimal_or_none(row["spot_vwap"]),
        futures_vwap=_decimal_or_none(row["futures_vwap"]),
        executable_basis=_decimal_or_none(row["executable_basis"]),
        spot_slippage=_decimal_or_none(row["spot_slippage"]),
        futures_slippage=_decimal_or_none(row["futures_slippage"]),
        hedge_status=str(row["hedge_status"]),
        hedge_mismatch=_decimal_or_none(row["hedge_mismatch"]),
        spot_capital_used=_decimal_or_none(row["spot_capital_used"]),
        futures_margin_used=_decimal_or_none(row["futures_margin_used"]),
        futures_notional=_decimal_or_none(row["futures_notional"]),
        expected_funding=_decimal_or_none(row["expected_funding"]),
        total_fees=_decimal_or_none(row["total_fees"]),
        expected_net_result=_decimal_or_none(row["expected_net_result"]),
        return_on_used_capital=_decimal_or_none(row["return_on_used_capital"]),
        break_even_days=_decimal_or_none(row["break_even_days"]),
        opportunity_score=_decimal(row["opportunity_score"]),
        opportunity_status=OpportunityStatus(str(row["opportunity_status"])),
        reason_codes=tuple(
            OpportunityReasonCode(str(item)) for item in _array(row["reason_codes"])
        ),
        score_components=OpportunityScoreComponents(
            net_economics=_decimal(row["net_component"]),
            funding_quality=_decimal(row["funding_component"]),
            execution_quality=_decimal(row["execution_component"]),
            liquidity_quality=_decimal(row["liquidity_component"]),
            hedge_quality=_decimal(row["hedge_component"]),
        ),
        evaluated_at=_datetime(row["evaluated_at"]),
        configuration_revision=_int(row.get("configuration_revision", 0)),
        holding_days=_decimal(row.get("holding_days", 7)),
        is_current=bool(row.get("is_current", False)),
        last_error=str(row["last_error"]) if row.get("last_error") else None,
    )


def _run_from_row(row: Mapping[str, object]) -> OpportunityRefreshRun:
    return OpportunityRefreshRun(
        id=_int_or_none(row["id"]),
        status=str(row["status"]),
        started_at=_datetime(row["started_at"]),
        completed_at=_datetime_or_none(row["completed_at"]),
        candidate_limit=_int(row["candidate_limit"] or 0),
        holding_days=_decimal(row["holding_days"] or 0),
        candidates_scanned=_int(row["candidates_scanned"] or 0),
        routes_considered=_int(row["routes_considered"] or 0),
        routes_prefiltered=_int(row["routes_prefiltered"] or 0),
        routes_analyzed=_int(row["routes_analyzed"] or 0),
        opportunities_positive=_int(row["opportunities_positive"] or 0),
        opportunities_negative=_int(row["opportunities_negative"] or 0),
        unavailable=_int(row["unavailable"] or 0),
        error_count=_int(row["error_count"] or 0),
        duration_seconds=_decimal_or_none(row["duration_seconds"]),
    )


def _array(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _int(value: object) -> int:
    return int(str(value))


def _int_or_none(value: object) -> int | None:
    if value is None:
        return None
    return _int(value)


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise TypeError("expected datetime")


def _datetime_or_none(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None
