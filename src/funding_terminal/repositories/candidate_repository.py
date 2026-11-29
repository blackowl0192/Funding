from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    CandidateRefreshStatus,
    CandidateRejectionReason,
    CandidateReliability,
    CandidateStatus,
    Exchange,
)
from funding_terminal.domain.funding import DEFAULT_CURRENT_FUNDING_STALE_SECONDS, FundingTrend
from funding_terminal.domain.funding_candidates import (
    FUNDING_SCORE_VERSION,
    CandidateRefreshRun,
    CandidateStatusSummary,
    FundingCandidate,
    FundingCandidateVenueEvaluation,
)
from funding_terminal.repositories.funding_freshness import funding_inputs_current_sql

CANDIDATE_SORT_COLUMNS = {
    "score": "funding_score",
    "current": "current_funding_rate",
    "mean": "mean_funding_rate",
    "positive_ratio": "positive_ratio",
    "stability": "stability_score",
    "base_asset": "base_asset",
}


class FundingCandidateRepository:
    def __init__(
        self,
        db: Database | asyncpg.Connection,
        *,
        current_stale_seconds: int = DEFAULT_CURRENT_FUNDING_STALE_SECONDS,
    ) -> None:
        self._db = db
        self._current_stale_seconds = current_stale_seconds

    def _source(self) -> str:
        current = funding_inputs_current_sql(
            "funding_candidates.best_futures_instrument_id",
            window_sql=(
                "COALESCE((SELECT candidate_history_days FROM trading_settings WHERE id=1),14)"
            ),
            evaluated_sql="funding_candidates.evaluated_at",
            rate_sql="funding_candidates.current_funding_rate",
            current_stale_seconds=self._current_stale_seconds,
        )
        return f"""
            WITH candidate_inputs AS (
                SELECT funding_candidates.*,
                    (score_version={FUNDING_SCORE_VERSION} AND {current}
                     AND evaluated_at >= (SELECT updated_at FROM configuration_revision WHERE id=1)
                     AND EXISTS (
                         SELECT 1 FROM funding_candidate_venue_evaluations fve
                         WHERE fve.symbol_id=funding_candidates.symbol_id
                           AND fve.futures_instrument_id=
                               funding_candidates.best_futures_instrument_id
                           AND fve.score_version={FUNDING_SCORE_VERSION}
                           AND fve.evaluated_at <= funding_candidates.evaluated_at
                     ))
                    AS inputs_current
                FROM funding_candidates
            ), effective_candidates AS (
                SELECT candidate_inputs.*,
                    CASE WHEN status IN ('FUNDING_ELIGIBLE','READY_FOR_ANALYSIS')
                         AND NOT inputs_current THEN 'REJECTED' ELSE status END AS effective_status,
                    CASE WHEN status IN ('FUNDING_ELIGIBLE','READY_FOR_ANALYSIS')
                         AND NOT inputs_current THEN 'DATA_UNAVAILABLE'
                         ELSE rejection_reason END AS effective_reason
                FROM candidate_inputs
            )
        """

    async def start_run(self) -> CandidateRefreshRun:
        row = await self._db.fetchrow(
            """
            INSERT INTO funding_candidate_refresh_runs (status, started_at)
            VALUES ('RUNNING', NOW())
            RETURNING id,
                      status,
                      started_at,
                      completed_at,
                      assets_discovered,
                      assets_with_routes,
                      venues_evaluated,
                      eligible_assets,
                      ready_for_analysis,
                      rejected_assets,
                      error_count,
                      errors
            """
        )
        if row is None:
            raise RuntimeError("candidate refresh run was not created")
        return _run_from_row(row)

    async def finish_run(
        self,
        run_id: int | None,
        *,
        status: CandidateRefreshStatus,
        assets_discovered: int,
        assets_with_routes: int,
        venues_evaluated: int,
        eligible_assets: int,
        ready_for_analysis: int,
        rejected_assets: int,
        errors: Sequence[str],
    ) -> CandidateRefreshRun:
        if run_id is None:
            return CandidateRefreshRun(
                id=None,
                status=status,
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                assets_discovered=assets_discovered,
                assets_with_routes=assets_with_routes,
                venues_evaluated=venues_evaluated,
                eligible_assets=eligible_assets,
                ready_for_analysis=ready_for_analysis,
                rejected_assets=rejected_assets,
                error_count=len(errors),
                errors=tuple(errors),
            )
        row = await self._db.fetchrow(
            """
            UPDATE funding_candidate_refresh_runs
            SET status = $2,
                completed_at = NOW(),
                assets_discovered = $3,
                assets_with_routes = $4,
                venues_evaluated = $5,
                eligible_assets = $6,
                ready_for_analysis = $7,
                rejected_assets = $8,
                error_count = $9,
                errors = $10
            WHERE id = $1
            RETURNING id,
                      status,
                      started_at,
                      completed_at,
                      assets_discovered,
                      assets_with_routes,
                      venues_evaluated,
                      eligible_assets,
                      ready_for_analysis,
                      rejected_assets,
                      error_count,
                      errors
            """,
            run_id,
            status.value,
            assets_discovered,
            assets_with_routes,
            venues_evaluated,
            eligible_assets,
            ready_for_analysis,
            rejected_assets,
            len(errors),
            list(errors),
        )
        if row is None:
            raise RuntimeError(f"candidate refresh run {run_id} was not found")
        return _run_from_row(row)

    async def upsert_venue_evaluations(
        self,
        evaluations: Sequence[FundingCandidateVenueEvaluation],
    ) -> int:
        if not evaluations:
            return 0
        await self._db.executemany(
            """
            INSERT INTO funding_candidate_venue_evaluations (
                symbol_id,
                futures_instrument_id,
                futures_exchange,
                futures_symbol,
                status,
                rejection_reason,
                reliability,
                funding_score,
                stability_component,
                positive_ratio_component,
                funding_strength_component,
                trend_component,
                current_funding_rate,
                mean_funding_rate,
                median_funding_rate,
                positive_ratio,
                stability_score,
                trend,
                data_quality,
                funding_event_count,
                evaluated_at,
                score_version,
                updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                $11, $12, $13, $14, $15, $16, $17, $18, $19,
                $20, $21, $22, NOW()
            )
            ON CONFLICT (symbol_id, futures_instrument_id)
            DO UPDATE SET
                futures_exchange = EXCLUDED.futures_exchange,
                futures_symbol = EXCLUDED.futures_symbol,
                status = EXCLUDED.status,
                rejection_reason = EXCLUDED.rejection_reason,
                reliability = EXCLUDED.reliability,
                funding_score = EXCLUDED.funding_score,
                stability_component = EXCLUDED.stability_component,
                positive_ratio_component = EXCLUDED.positive_ratio_component,
                funding_strength_component = EXCLUDED.funding_strength_component,
                trend_component = EXCLUDED.trend_component,
                current_funding_rate = EXCLUDED.current_funding_rate,
                mean_funding_rate = EXCLUDED.mean_funding_rate,
                median_funding_rate = EXCLUDED.median_funding_rate,
                positive_ratio = EXCLUDED.positive_ratio,
                stability_score = EXCLUDED.stability_score,
                trend = EXCLUDED.trend,
                data_quality = EXCLUDED.data_quality,
                funding_event_count = EXCLUDED.funding_event_count,
                evaluated_at = EXCLUDED.evaluated_at,
                score_version = EXCLUDED.score_version,
                updated_at = NOW()
            """,
            tuple(_venue_args(item) for item in evaluations),
        )
        return len(evaluations)

    async def upsert_candidates(self, candidates: Sequence[FundingCandidate]) -> int:
        if not candidates:
            return 0
        await self._db.executemany(
            """
            INSERT INTO funding_candidates (
                symbol_id,
                base_asset,
                best_futures_instrument_id,
                best_futures_exchange,
                best_futures_symbol,
                status,
                rejection_reason,
                reliability,
                funding_score,
                stability_component,
                positive_ratio_component,
                funding_strength_component,
                trend_component,
                current_funding_rate,
                mean_funding_rate,
                median_funding_rate,
                positive_ratio,
                stability_score,
                trend,
                funding_event_count,
                available_routes_count,
                analysis_ready_routes_count,
                evaluated_at,
                score_version,
                updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                $11, $12, $13, $14, $15, $16, $17, $18, $19,
                $20, $21, $22, $23, $24, NOW()
            )
            ON CONFLICT (symbol_id)
            DO UPDATE SET
                base_asset = EXCLUDED.base_asset,
                best_futures_instrument_id = EXCLUDED.best_futures_instrument_id,
                best_futures_exchange = EXCLUDED.best_futures_exchange,
                best_futures_symbol = EXCLUDED.best_futures_symbol,
                status = EXCLUDED.status,
                rejection_reason = EXCLUDED.rejection_reason,
                reliability = EXCLUDED.reliability,
                funding_score = EXCLUDED.funding_score,
                stability_component = EXCLUDED.stability_component,
                positive_ratio_component = EXCLUDED.positive_ratio_component,
                funding_strength_component = EXCLUDED.funding_strength_component,
                trend_component = EXCLUDED.trend_component,
                current_funding_rate = EXCLUDED.current_funding_rate,
                mean_funding_rate = EXCLUDED.mean_funding_rate,
                median_funding_rate = EXCLUDED.median_funding_rate,
                positive_ratio = EXCLUDED.positive_ratio,
                stability_score = EXCLUDED.stability_score,
                trend = EXCLUDED.trend,
                funding_event_count = EXCLUDED.funding_event_count,
                available_routes_count = EXCLUDED.available_routes_count,
                analysis_ready_routes_count = EXCLUDED.analysis_ready_routes_count,
                evaluated_at = EXCLUDED.evaluated_at,
                score_version = EXCLUDED.score_version,
                updated_at = NOW()
            """,
            tuple(_candidate_args(item) for item in candidates),
        )
        return len(candidates)

    async def list_candidates(
        self,
        *,
        show_rejected: bool = False,
        statuses: Sequence[CandidateStatus] | None = None,
        search: str = "",
        sort: str = "score",
        direction: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[FundingCandidate, ...]:
        order_column = CANDIDATE_SORT_COLUMNS.get(sort, "funding_score")
        order_direction = "ASC" if direction.lower() == "asc" else "DESC"
        where, params = _candidate_where(
            show_rejected=show_rejected,
            statuses=statuses,
            search=search,
        )
        params.append(limit)
        limit_param = len(params)
        params.append(offset)
        offset_param = len(params)
        rows = await self._db.fetch(
            f"""
            {self._source()}
            SELECT *
            FROM effective_candidates
            {where}
            ORDER BY {order_column} {order_direction} NULLS LAST, base_asset ASC
            LIMIT ${limit_param}
            OFFSET ${offset_param}
            """,
            *params,
        )
        return tuple(_candidate_from_row(row) for row in rows)

    async def count_candidates(
        self,
        *,
        show_rejected: bool = False,
        statuses: Sequence[CandidateStatus] | None = None,
        search: str = "",
    ) -> int:
        where, params = _candidate_where(
            show_rejected=show_rejected,
            statuses=statuses,
            search=search,
        )
        value = await self._db.fetchval(
            f"""
            {self._source()}
            SELECT COUNT(*)::int
            FROM effective_candidates
            {where}
            """,
            *params,
        )
        return _int(value or 0)

    async def list_by_base_assets(
        self,
        base_assets: Sequence[str],
    ) -> tuple[FundingCandidate, ...]:
        normalized = sorted({item.strip().upper() for item in base_assets if item.strip()})
        if not normalized:
            return ()
        rows = await self._db.fetch(
            f"""
            {self._source()}
            SELECT *
            FROM effective_candidates
            WHERE base_asset = ANY($1::text[])
            ORDER BY base_asset
            """,
            normalized,
        )
        return tuple(_candidate_from_row(row) for row in rows)

    async def list_eligible_venue_evaluations(
        self,
        symbol_ids: Sequence[int],
    ) -> tuple[FundingCandidateVenueEvaluation, ...]:
        normalized = sorted({int(item) for item in symbol_ids})
        if not normalized:
            return ()
        current = funding_inputs_current_sql(
            "fve.futures_instrument_id",
            window_sql=(
                "COALESCE((SELECT candidate_history_days FROM trading_settings WHERE id=1),14)"
            ),
            evaluated_sql="fve.evaluated_at",
            rate_sql="fve.current_funding_rate",
            current_stale_seconds=self._current_stale_seconds,
        )
        rows = await self._db.fetch(
            f"""
            SELECT fve.*,
                   s.base_asset,
                   TRUE AS inputs_current
            FROM funding_candidate_venue_evaluations fve
            JOIN symbols s ON s.id = fve.symbol_id
            WHERE fve.symbol_id = ANY($1::bigint[])
              AND fve.status IN ('FUNDING_ELIGIBLE', 'READY_FOR_ANALYSIS')
              AND fve.score_version={FUNDING_SCORE_VERSION}
              AND fve.evaluated_at >= (SELECT updated_at FROM configuration_revision WHERE id=1)
              AND {current}
            ORDER BY fve.funding_score DESC NULLS LAST, s.base_asset ASC
            """,
            normalized,
        )
        return tuple(_venue_from_row(row) for row in rows)

    async def status_summary(self) -> CandidateStatusSummary:
        row = await self._db.fetchrow(
            f"""
            {self._source()}
            SELECT COUNT(*)::int AS discovered_assets,
                   COUNT(*) FILTER (
                       WHERE available_routes_count > 0
                   )::int AS assets_with_routes,
                   COUNT(*) FILTER (
                       WHERE effective_status IN ('FUNDING_ELIGIBLE', 'READY_FOR_ANALYSIS')
                   )::int AS funding_eligible,
                   COUNT(*) FILTER (
                       WHERE effective_status = 'READY_FOR_ANALYSIS'
                   )::int AS ready_for_analysis,
                   COUNT(*) FILTER (
                       WHERE effective_status = 'REJECTED'
                   )::int AS rejected,
                   MAX(evaluated_at) AS last_refresh,
                   (
                       SELECT MAX(last_success_at)
                       FROM funding_sync_state
                   ) AS last_successful_funding_sync
            FROM effective_candidates
            """
        )
        if row is None:
            return CandidateStatusSummary(0, 0, 0, 0, 0, None, None)
        return CandidateStatusSummary(
            discovered_assets=_int(row["discovered_assets"] or 0),
            assets_with_routes=_int(row["assets_with_routes"] or 0),
            funding_eligible=_int(row["funding_eligible"] or 0),
            ready_for_analysis=_int(row["ready_for_analysis"] or 0),
            rejected=_int(row["rejected"] or 0),
            last_refresh=_datetime_or_none(row["last_refresh"]),
            last_successful_funding_sync=_datetime_or_none(row["last_successful_funding_sync"]),
        )


def _venue_args(item: FundingCandidateVenueEvaluation) -> tuple[object, ...]:
    return (
        item.symbol_id,
        item.futures_instrument_id,
        item.futures_exchange.value,
        item.futures_symbol,
        item.status.value,
        item.rejection_reason.value if item.rejection_reason else None,
        item.reliability.value,
        item.funding_score,
        item.stability_component,
        item.positive_ratio_component,
        item.funding_strength_component,
        item.trend_component,
        item.current_funding_rate,
        item.mean_funding_rate,
        item.median_funding_rate,
        item.positive_ratio,
        item.stability_score,
        item.trend.value if item.trend else None,
        item.data_quality,
        item.funding_event_count,
        item.evaluated_at,
        item.score_version,
    )


def _candidate_args(item: FundingCandidate) -> tuple[object, ...]:
    return (
        item.symbol_id,
        item.base_asset,
        item.best_futures_instrument_id,
        item.best_futures_exchange.value if item.best_futures_exchange else None,
        item.best_futures_symbol,
        item.status.value,
        item.rejection_reason.value if item.rejection_reason else None,
        item.reliability.value,
        item.funding_score,
        item.stability_component,
        item.positive_ratio_component,
        item.funding_strength_component,
        item.trend_component,
        item.current_funding_rate,
        item.mean_funding_rate,
        item.median_funding_rate,
        item.positive_ratio,
        item.stability_score,
        item.trend.value if item.trend else None,
        item.funding_event_count,
        item.available_routes_count,
        item.analysis_ready_routes_count,
        item.evaluated_at,
        item.score_version,
    )


def _candidate_where(
    *,
    show_rejected: bool,
    statuses: Sequence[CandidateStatus] | None,
    search: str,
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if statuses is not None:
        params.append([status.value for status in statuses])
        clauses.append(f"effective_status = ANY(${len(params)}::text[])")
    elif not show_rejected:
        clauses.append("effective_status IN ('FUNDING_ELIGIBLE', 'READY_FOR_ANALYSIS')")
    normalized_search = search.strip().upper()
    if normalized_search:
        params.append(f"%{normalized_search}%")
        clauses.append(f"base_asset LIKE ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def _candidate_from_row(row: Mapping[str, object]) -> FundingCandidate:
    current = bool(row.get("inputs_current", False))
    status = CandidateStatus(str(row.get("effective_status", row["status"])))
    reason = _reason_or_none(row.get("effective_reason", row["rejection_reason"]))
    if not current and status in {
        CandidateStatus.FUNDING_ELIGIBLE,
        CandidateStatus.READY_FOR_ANALYSIS,
    }:
        status, reason = CandidateStatus.REJECTED, CandidateRejectionReason.DATA_UNAVAILABLE
    return FundingCandidate(
        symbol_id=_int(row["symbol_id"]),
        base_asset=str(row["base_asset"]),
        status=status,
        reliability=(
            CandidateReliability(str(row["reliability"]))
            if row.get("inputs_current", False)
            else CandidateReliability.LOW
        ),
        funding_score=_decimal(row["funding_score"]),
        stability_component=_decimal(row["stability_component"]),
        positive_ratio_component=_decimal(row["positive_ratio_component"]),
        funding_strength_component=_decimal(row["funding_strength_component"]),
        trend_component=_decimal(row["trend_component"]),
        best_futures_instrument_id=_int_or_none(row["best_futures_instrument_id"]),
        best_futures_exchange=_exchange_or_none(row["best_futures_exchange"]),
        best_futures_symbol=_str_or_none(row["best_futures_symbol"]),
        current_funding_rate=_decimal_or_none(row["current_funding_rate"]),
        mean_funding_rate=_decimal_or_none(row["mean_funding_rate"]),
        median_funding_rate=_decimal_or_none(row["median_funding_rate"]),
        positive_ratio=_decimal_or_none(row["positive_ratio"]),
        stability_score=_decimal_or_none(row["stability_score"]),
        trend=_trend_or_none(row["trend"]),
        funding_event_count=_int(row["funding_event_count"] or 0),
        available_routes_count=_int(row["available_routes_count"] or 0),
        analysis_ready_routes_count=(
            _int(row["analysis_ready_routes_count"] or 0) if row.get("inputs_current", False) else 0
        ),
        rejection_reason=reason,
        evaluated_at=_datetime(row["evaluated_at"]),
        score_version=_int(row.get("score_version", 1)),
        is_current=bool(row.get("inputs_current", False)),
    )


def _venue_from_row(row: Mapping[str, object]) -> FundingCandidateVenueEvaluation:
    return FundingCandidateVenueEvaluation(
        symbol_id=_int(row["symbol_id"]),
        base_asset=str(row["base_asset"]),
        futures_instrument_id=_int(row["futures_instrument_id"]),
        futures_symbol=str(row["futures_symbol"]),
        futures_exchange=Exchange(str(row["futures_exchange"])),
        status=CandidateStatus(str(row["status"])),
        reliability=CandidateReliability(str(row["reliability"])),
        funding_score=_decimal(row["funding_score"]),
        stability_component=_decimal(row["stability_component"]),
        positive_ratio_component=_decimal(row["positive_ratio_component"]),
        funding_strength_component=_decimal(row["funding_strength_component"]),
        trend_component=_decimal(row["trend_component"]),
        current_funding_rate=_decimal_or_none(row["current_funding_rate"]),
        mean_funding_rate=_decimal_or_none(row["mean_funding_rate"]),
        median_funding_rate=_decimal_or_none(row["median_funding_rate"]),
        positive_ratio=_decimal_or_none(row["positive_ratio"]),
        stability_score=_decimal_or_none(row["stability_score"]),
        trend=_trend_or_none(row["trend"]),
        data_quality=_str_or_none(row["data_quality"]),
        funding_event_count=_int(row["funding_event_count"] or 0),
        rejection_reason=_reason_or_none(row["rejection_reason"]),
        evaluated_at=_datetime(row["evaluated_at"]),
        score_version=_int(row.get("score_version", 1)),
        is_current=bool(row.get("inputs_current", False)),
    )


def _run_from_row(row: Mapping[str, object]) -> CandidateRefreshRun:
    raw_errors = row["errors"]
    errors = raw_errors if isinstance(raw_errors, (list, tuple)) else ()
    return CandidateRefreshRun(
        id=_int_or_none(row["id"]),
        status=CandidateRefreshStatus(str(row["status"])),
        started_at=_datetime(row["started_at"]),
        completed_at=_datetime_or_none(row["completed_at"]),
        assets_discovered=_int(row["assets_discovered"] or 0),
        assets_with_routes=_int(row["assets_with_routes"] or 0),
        venues_evaluated=_int(row["venues_evaluated"] or 0),
        eligible_assets=_int(row["eligible_assets"] or 0),
        ready_for_analysis=_int(row["ready_for_analysis"] or 0),
        rejected_assets=_int(row["rejected_assets"] or 0),
        error_count=_int(row["error_count"] or 0),
        errors=tuple(str(item) for item in errors),
    )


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


def _str_or_none(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _exchange_or_none(value: object) -> Exchange | None:
    return Exchange(str(value)) if value is not None else None


def _trend_or_none(value: object) -> FundingTrend | None:
    return FundingTrend(str(value)) if value is not None else None


def _reason_or_none(value: object) -> CandidateRejectionReason | None:
    return CandidateRejectionReason(str(value)) if value is not None else None


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise TypeError("expected datetime")


def _datetime_or_none(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None
