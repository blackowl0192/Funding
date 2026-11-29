from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from time import perf_counter

from funding_terminal.config import Settings
from funding_terminal.db.database import Database, optional_job_lock
from funding_terminal.domain.enums import (
    CandidateRefreshStatus,
    CandidateRejectionReason,
    CandidateReliability,
    CandidateStatus,
    Exchange,
    PlanningFeasibilityStatus,
)
from funding_terminal.domain.funding import (
    DEFAULT_CURRENT_FUNDING_STALE_SECONDS,
    DataQuality,
    FundingStatistics,
    FundingTableRow,
    FundingTrend,
    format_rate_percent,
    format_ratio_percent,
    funding_inputs_quality,
)
from funding_terminal.domain.funding_candidates import (
    CandidateRefreshResult,
    FundingCandidate,
    FundingCandidateVenueEvaluation,
)
from funding_terminal.domain.models import TradingSettings
from funding_terminal.domain.routes import StrategyRoute
from funding_terminal.exchange.registry import ExchangeAdapterRegistry
from funding_terminal.repositories.candidate_repository import FundingCandidateRepository
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.market_repository import RouteMarketSnapshotRepository
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.symbol_repository import SymbolRepository
from funding_terminal.services.exchange_service import (
    InstrumentSyncService,
    RouteGenerationService,
)
from funding_terminal.services.funding_service import (
    FundingReportService,
    MultiExchangeFundingSyncService,
)
from funding_terminal.services.route_feasibility_service import planning_feasibility_map
from funding_terminal.services.settings_service import format_decimal

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
HUNDRED = Decimal("100")
FUNDING_STRENGTH_TARGET_DAILY = Decimal("0.0009")


class FundingCandidateDiscoveryService:
    def __init__(
        self,
        *,
        settings: Settings,
        registry: ExchangeAdapterRegistry,
        symbols: SymbolRepository,
        instruments: ExchangeInstrumentRepository,
        routes: StrategyRouteRepository,
        settings_repo: SettingsRepository,
        candidates: FundingCandidateRepository,
        funding_sync: MultiExchangeFundingSyncService,
        funding_statistics: FundingStatisticsRepository,
        funding_sync_repo: FundingSyncRepository,
        fee_schedules: FeeScheduleRepository,
        capital_allocations: CapitalAllocationRepository,
        route_markets: RouteMarketSnapshotRepository,
        db: Database | None = None,
    ) -> None:
        self._settings = settings
        self._registry = registry
        self._symbols = symbols
        self._instruments = instruments
        self._routes = routes
        self._settings_repo = settings_repo
        self._candidates = candidates
        self._funding_sync = funding_sync
        self._funding_statistics = funding_statistics
        self._funding_sync_repo = funding_sync_repo
        self._fee_schedules = fee_schedules
        self._capital_allocations = capital_allocations
        self._route_markets = route_markets
        self._db = db

    async def refresh(
        self,
        *,
        exchanges: Sequence[Exchange] | None = None,
    ) -> CandidateRefreshResult:
        async with (
            optional_job_lock(self._db, "metadata"),
            optional_job_lock(self._db, "candidates"),
        ):
            return await self._refresh(exchanges=exchanges)

    async def _refresh(self, *, exchanges: Sequence[Exchange] | None) -> CandidateRefreshResult:
        started = perf_counter()
        evaluated_at = datetime.now(UTC)
        run = await self._candidates.start_run()
        metadata_errors: list[str] = []
        funding_errors: list[str] = []
        try:
            trading_settings = await self._settings_repo.get()
            instrument_result = await InstrumentSyncService(
                self._registry,
                self._instruments,
            ).sync_instruments(exchanges)
            metadata_errors.extend(
                f"{item.exchange.value}: {item.error}"
                for item in instrument_result.results
                if item.error
            )

            base_assets = await self._instruments.list_discovered_base_assets(exchanges=exchanges)
            await self._symbols.upsert_discovered_assets(base_assets)

            await RouteGenerationService(
                self._instruments,
                self._routes,
            ).generate_routes()
            persisted_routes = await self._routes.list_routes(eligible_only=True)
            routed_assets = tuple(sorted({route.base_asset for route in persisted_routes}))
            await self._symbols.update_route_eligibility(routed_assets)
            existing_assets = tuple(
                base_asset for _, base_asset in await self._symbols.list_canonical_assets()
            )
            evaluation_assets = tuple(sorted({*base_assets, *existing_assets}))

            funding_result = await self._funding_sync.sync_funding_universe(
                days=trading_settings.candidate_bootstrap_history_days,
                symbols=base_assets,
                exchanges=exchanges,
            )
            funding_errors.extend(
                f"{error.symbol}: {error.error}" for error in funding_result.errors
            )

            candidates, evaluations = await self.evaluate_candidates(
                trading_settings,
                base_assets=evaluation_assets,
                routes=persisted_routes,
                evaluated_at=evaluated_at,
            )
            await self._publish(candidates, evaluations)

            eligible_assets = sum(
                item.status
                in {CandidateStatus.FUNDING_ELIGIBLE, CandidateStatus.READY_FOR_ANALYSIS}
                for item in candidates
            )
            ready_for_analysis = sum(
                item.status == CandidateStatus.READY_FOR_ANALYSIS for item in candidates
            )
            errors = (*metadata_errors, *funding_errors)
            status = (
                CandidateRefreshStatus.PARTIAL
                if errors or instrument_result.failed or funding_result.failed
                else CandidateRefreshStatus.COMPLETED
            )
            finished_run = await self._candidates.finish_run(
                run.id,
                status=status,
                assets_discovered=len(base_assets),
                assets_with_routes=len(routed_assets),
                venues_evaluated=len(evaluations),
                eligible_assets=eligible_assets,
                ready_for_analysis=ready_for_analysis,
                rejected_assets=sum(item.status == CandidateStatus.REJECTED for item in candidates),
                errors=errors,
            )
            top_candidates = tuple(
                sorted(
                    (
                        item
                        for item in candidates
                        if item.status
                        in {CandidateStatus.FUNDING_ELIGIBLE, CandidateStatus.READY_FOR_ANALYSIS}
                    ),
                    key=lambda item: (item.funding_score, item.base_asset),
                    reverse=True,
                )[:10]
            )
            return CandidateRefreshResult(
                run=finished_run,
                total_canonical_assets=len(evaluation_assets),
                assets_with_routes=len(routed_assets),
                venues_evaluated=len(evaluations),
                eligible_assets=eligible_assets,
                ready_for_analysis=ready_for_analysis,
                rejected_assets=sum(item.status == CandidateStatus.REJECTED for item in candidates),
                metadata_errors=tuple(metadata_errors),
                funding_errors=tuple(funding_errors),
                top_candidates=top_candidates,
                duration_seconds=_quantized(Decimal(str(perf_counter() - started))),
            )
        except Exception as exc:
            logger.exception("candidate refresh failed")
            await self._candidates.finish_run(
                run.id,
                status=CandidateRefreshStatus.FAILED,
                assets_discovered=0,
                assets_with_routes=0,
                venues_evaluated=0,
                eligible_assets=0,
                ready_for_analysis=0,
                rejected_assets=0,
                errors=(str(exc),),
            )
            raise RuntimeError(f"Candidate refresh failed: {exc}") from exc

    async def refresh_saved(
        self,
    ) -> tuple[tuple[FundingCandidate, ...], tuple[FundingCandidateVenueEvaluation, ...]]:
        async with optional_job_lock(self._db, "candidates"):
            assets = tuple(asset for _, asset in await self._symbols.list_canonical_assets())
            routes = await self._routes.list_routes(eligible_only=True)
            candidates, evaluations = await self.evaluate_candidates(
                await self._settings_repo.get(),
                base_assets=assets,
                routes=routes,
                evaluated_at=datetime.now(UTC),
            )
            await self._publish(candidates, evaluations)
            return candidates, evaluations

    async def _publish(
        self,
        candidates: Sequence[FundingCandidate],
        evaluations: Sequence[FundingCandidateVenueEvaluation],
    ) -> None:
        if self._db is None:
            await self._candidates.upsert_venue_evaluations(evaluations)
            await self._candidates.upsert_candidates(candidates)
            return
        async with self._db.transaction() as connection:
            repo = FundingCandidateRepository(
                connection, current_stale_seconds=self._settings.current_funding_stale_seconds
            )
            await repo.upsert_venue_evaluations(evaluations)
            await repo.upsert_candidates(candidates)

    async def evaluate_candidates(
        self,
        trading_settings: TradingSettings,
        *,
        base_assets: Sequence[str],
        routes: Sequence[StrategyRoute],
        evaluated_at: datetime,
    ) -> tuple[tuple[FundingCandidate, ...], tuple[FundingCandidateVenueEvaluation, ...]]:
        canonical_assets = await self._symbols.list_canonical_assets(tuple(base_assets))
        symbol_id_by_asset = {base_asset: symbol_id for symbol_id, base_asset in canonical_assets}
        routes_by_asset = _routes_by_asset(routes)
        routes_by_futures = _routes_by_futures(routes)
        route_ids = tuple(route.id for route in routes if route.id is not None)
        market_by_route = await self._route_markets.list_snapshots(
            route_ids,
            stale_seconds=self._settings.market_data_stale_seconds,
        )
        feasibility_by_route = planning_feasibility_map(
            routes,
            fee_schedules=await self._fee_schedules.list_schedules(),
            allocations=await self._capital_allocations.list_allocations(),
            markets=market_by_route,
        )
        funding_rows = await FundingReportService(
            self._settings_repo,
            self._funding_statistics,
            self._funding_sync_repo,
        ).table_rows(
            window_days=trading_settings.candidate_history_days,
            sort="base_asset",
            direction="asc",
            limit=10_000,
        )
        funding_by_instrument = {
            row.futures_instrument_id: row
            for row in funding_rows
            if row.futures_instrument_id is not None
        }
        evaluations: list[FundingCandidateVenueEvaluation] = []
        candidates: list[FundingCandidate] = []
        for base_asset in base_assets:
            symbol_id = symbol_id_by_asset.get(base_asset)
            if symbol_id is None:
                continue
            asset_routes = routes_by_asset.get(base_asset, ())
            if not asset_routes:
                candidates.append(
                    _rejected_candidate(
                        symbol_id=symbol_id,
                        base_asset=base_asset,
                        reason=CandidateRejectionReason.NO_AVAILABLE_ROUTE,
                        evaluated_at=evaluated_at,
                    )
                )
                continue

            asset_evaluations: list[FundingCandidateVenueEvaluation] = []
            for futures_id, futures_routes in _asset_futures_routes(asset_routes).items():
                funding_row = funding_by_instrument.get(futures_id)
                route = futures_routes[0]
                evaluation = evaluate_futures_venue(
                    symbol_id=symbol_id,
                    base_asset=base_asset,
                    futures_instrument_id=futures_id,
                    futures_symbol=route.futures_symbol,
                    futures_exchange=route.futures_exchange,
                    row=funding_row,
                    settings=trading_settings,
                    evaluated_at=evaluated_at,
                    current_stale_seconds=self._settings.current_funding_stale_seconds,
                )
                asset_evaluations.append(evaluation)
                evaluations.append(evaluation)

            eligible = tuple(
                item
                for item in asset_evaluations
                if item.status == CandidateStatus.FUNDING_ELIGIBLE
            )
            if not eligible:
                best_rejected = max(
                    asset_evaluations,
                    key=lambda item: item.funding_score,
                    default=None,
                )
                candidates.append(
                    _rejected_candidate(
                        symbol_id=symbol_id,
                        base_asset=base_asset,
                        reason=(
                            best_rejected.rejection_reason
                            if best_rejected and best_rejected.rejection_reason
                            else CandidateRejectionReason.NO_ELIGIBLE_FUTURES_VENUE
                        ),
                        evaluated_at=evaluated_at,
                        available_routes_count=len(asset_routes),
                        best=best_rejected,
                    )
                )
                continue

            best = max(eligible, key=lambda item: item.funding_score)
            eligible_futures_ids = {item.futures_instrument_id for item in eligible}
            analysis_ready_routes = tuple(
                route
                for futures_id in eligible_futures_ids
                for route in routes_by_futures.get(futures_id, ())
                if route.id is not None
                and feasibility_by_route.get(route.id)
                == PlanningFeasibilityStatus.READY_FOR_ANALYSIS
            )
            analysis_ready_count = len(analysis_ready_routes)
            status = (
                CandidateStatus.READY_FOR_ANALYSIS
                if analysis_ready_count > 0
                else CandidateStatus.FUNDING_ELIGIBLE
            )
            candidates.append(
                _candidate_from_best(
                    best,
                    status=status,
                    available_routes_count=len(asset_routes),
                    analysis_ready_routes_count=analysis_ready_count,
                )
            )
        return tuple(candidates), tuple(evaluations)


def evaluate_futures_venue(
    *,
    symbol_id: int,
    base_asset: str,
    futures_instrument_id: int,
    futures_symbol: str,
    futures_exchange: Exchange,
    row: FundingTableRow | None,
    settings: TradingSettings,
    evaluated_at: datetime,
    current_stale_seconds: int = DEFAULT_CURRENT_FUNDING_STALE_SECONDS,
) -> FundingCandidateVenueEvaluation:
    if row is None:
        return _venue_unavailable(
            symbol_id=symbol_id,
            base_asset=base_asset,
            futures_instrument_id=futures_instrument_id,
            futures_symbol=futures_symbol,
            futures_exchange=futures_exchange,
            evaluated_at=evaluated_at,
        )
    stats = _window_stats(row, settings.candidate_history_days)
    current = row.current
    current_rate = current.last_funding_rate if current else None
    if stats is None or current_rate is None:
        return _venue_unavailable(
            symbol_id=symbol_id,
            base_asset=base_asset,
            futures_instrument_id=futures_instrument_id,
            futures_symbol=futures_symbol,
            futures_exchange=futures_exchange,
            evaluated_at=evaluated_at,
        )
    quality = funding_inputs_quality(
        stats, current, now=evaluated_at, current_stale_seconds=current_stale_seconds
    )
    if quality == DataQuality.INSUFFICIENT:
        return replace(
            _venue_unavailable(
                symbol_id=symbol_id,
                base_asset=base_asset,
                futures_instrument_id=futures_instrument_id,
                futures_symbol=futures_symbol,
                futures_exchange=futures_exchange,
                evaluated_at=evaluated_at,
            ),
            data_quality=quality.value,
            rejection_reason=CandidateRejectionReason.POOR_DATA_QUALITY,
            is_current=False,
        )
    stats = replace(stats, data_quality=quality)
    components = score_components(stats)
    reliability = reliability_for(stats, settings)
    reason = rejection_reason(stats, current_rate, settings)
    status = CandidateStatus.REJECTED if reason else CandidateStatus.FUNDING_ELIGIBLE
    return FundingCandidateVenueEvaluation(
        symbol_id=symbol_id,
        base_asset=base_asset,
        futures_instrument_id=futures_instrument_id,
        futures_symbol=futures_symbol,
        futures_exchange=futures_exchange,
        status=status,
        reliability=reliability,
        funding_score=components["total"],
        stability_component=components["stability"],
        positive_ratio_component=components["positive_ratio"],
        funding_strength_component=components["funding_strength"],
        trend_component=components["trend"],
        current_funding_rate=current_rate,
        mean_funding_rate=stats.mean_rate,
        median_funding_rate=stats.median_rate,
        positive_ratio=stats.positive_ratio,
        stability_score=stats.stability_score,
        trend=stats.trend,
        data_quality=stats.data_quality.value,
        funding_event_count=stats.event_count,
        rejection_reason=reason,
        evaluated_at=evaluated_at,
        is_current=quality not in {DataQuality.STALE, DataQuality.INSUFFICIENT},
    )


def rejection_reason(
    stats: FundingStatistics,
    current_rate: Decimal,
    settings: TradingSettings,
) -> CandidateRejectionReason | None:
    if stats.data_quality in {DataQuality.STALE, DataQuality.INSUFFICIENT}:
        return CandidateRejectionReason.POOR_DATA_QUALITY
    if stats.event_count < settings.candidate_min_funding_events:
        return CandidateRejectionReason.INSUFFICIENT_FUNDING_HISTORY
    if settings.candidate_require_good_data_quality and stats.data_quality != DataQuality.GOOD:
        return CandidateRejectionReason.POOR_DATA_QUALITY
    if stats.mean_rate <= settings.candidate_min_mean_funding_rate:
        return CandidateRejectionReason.MEAN_FUNDING_TOO_LOW
    if stats.median_rate <= settings.candidate_min_median_funding_rate:
        return CandidateRejectionReason.MEDIAN_FUNDING_TOO_LOW
    if stats.positive_ratio < settings.candidate_min_positive_ratio:
        return CandidateRejectionReason.POSITIVE_RATIO_TOO_LOW
    if stats.stability_score < settings.candidate_min_stability_score:
        return CandidateRejectionReason.STABILITY_TOO_LOW
    if current_rate < ZERO:
        if not settings.candidate_allow_current_negative:
            return CandidateRejectionReason.CURRENT_FUNDING_TOO_NEGATIVE
        if current_rate < settings.candidate_max_current_negative_rate:
            return CandidateRejectionReason.CURRENT_FUNDING_TOO_NEGATIVE
    return None


def score_components(stats: FundingStatistics) -> dict[str, Decimal]:
    stability = _clamp(stats.stability_score, ZERO, HUNDRED)
    positive_ratio = _clamp(stats.positive_ratio * HUNDRED, ZERO, HUNDRED)
    historical_rate = max(
        ZERO,
        stats.mean_rate * Decimal("0.4") + stats.median_rate * Decimal("0.6"),
    )
    frequency = stats.estimated_events_per_day
    daily_rate = historical_rate * frequency if frequency.is_finite() and frequency > ZERO else ZERO
    funding_strength = _clamp(
        daily_rate / FUNDING_STRENGTH_TARGET_DAILY * HUNDRED,
        ZERO,
        HUNDRED,
    )
    trend = _trend_component(stats.trend)
    total = (
        stability * Decimal("0.40")
        + positive_ratio * Decimal("0.30")
        + funding_strength * Decimal("0.20")
        + trend * Decimal("0.10")
    )
    return {
        "stability": _quantized(stability),
        "positive_ratio": _quantized(positive_ratio),
        "funding_strength": _quantized(funding_strength),
        "trend": _quantized(trend),
        "total": _quantized(_clamp(total, ZERO, HUNDRED)),
    }


def reliability_for(
    stats: FundingStatistics,
    settings: TradingSettings,
) -> CandidateReliability:
    if (
        stats.data_quality == DataQuality.GOOD
        and stats.event_count >= settings.candidate_min_funding_events * 2
    ):
        return CandidateReliability.HIGH
    if stats.event_count >= settings.candidate_min_funding_events and stats.data_quality in {
        DataQuality.GOOD,
        DataQuality.PARTIAL,
    }:
        return CandidateReliability.MEDIUM
    return CandidateReliability.LOW


def format_candidate_refresh_lines(result: CandidateRefreshResult) -> list[str]:
    lines = [
        f"status: {result.run.status.value}",
        f"duration_seconds: {result.duration_seconds}",
        f"canonical_assets: {result.total_canonical_assets}",
        f"assets_with_routes: {result.assets_with_routes}",
        f"venues_evaluated: {result.venues_evaluated}",
        f"eligible_assets: {result.eligible_assets}",
        f"ready_for_analysis: {result.ready_for_analysis}",
        f"rejected_assets: {result.rejected_assets}",
        f"api_errors: {len(result.metadata_errors) + len(result.funding_errors)}",
    ]
    lines.extend(format_candidate_table_lines(result.top_candidates))
    return lines


def format_candidate_table_lines(candidates: Sequence[FundingCandidate]) -> list[str]:
    lines = [
        "ASSET  BEST_FUTURES  CURRENT   MEAN      MEDIAN    POSITIVE  "
        "STABILITY  SCORE  RELIABILITY  ROUTES  STATUS"
    ]
    for item in candidates:
        lines.append(
            f"{item.base_asset:<6} "
            f"{(item.best_futures_exchange.value if item.best_futures_exchange else '-'):<12} "
            f"{format_rate_percent(item.current_funding_rate):<9} "
            f"{format_rate_percent(item.mean_funding_rate):<9} "
            f"{format_rate_percent(item.median_funding_rate):<9} "
            f"{format_ratio_percent(item.positive_ratio):<9} "
            f"{format_decimal(item.stability_score or ZERO):<10} "
            f"{format_decimal(item.funding_score):<6} "
            f"{item.reliability.value:<12} "
            f"{item.available_routes_count:<6} "
            f"{item.status.value}"
        )
    return lines


def _venue_unavailable(
    *,
    symbol_id: int,
    base_asset: str,
    futures_instrument_id: int,
    futures_symbol: str,
    futures_exchange: Exchange,
    evaluated_at: datetime,
) -> FundingCandidateVenueEvaluation:
    return FundingCandidateVenueEvaluation(
        symbol_id=symbol_id,
        base_asset=base_asset,
        futures_instrument_id=futures_instrument_id,
        futures_symbol=futures_symbol,
        futures_exchange=futures_exchange,
        status=CandidateStatus.DATA_UNAVAILABLE,
        reliability=CandidateReliability.LOW,
        funding_score=ZERO,
        stability_component=ZERO,
        positive_ratio_component=ZERO,
        funding_strength_component=ZERO,
        trend_component=ZERO,
        current_funding_rate=None,
        mean_funding_rate=None,
        median_funding_rate=None,
        positive_ratio=None,
        stability_score=None,
        trend=None,
        data_quality=None,
        funding_event_count=0,
        rejection_reason=CandidateRejectionReason.DATA_UNAVAILABLE,
        evaluated_at=evaluated_at,
        is_current=False,
    )


def _rejected_candidate(
    *,
    symbol_id: int,
    base_asset: str,
    reason: CandidateRejectionReason,
    evaluated_at: datetime,
    available_routes_count: int = 0,
    best: FundingCandidateVenueEvaluation | None = None,
) -> FundingCandidate:
    if best is None:
        return FundingCandidate(
            symbol_id=symbol_id,
            base_asset=base_asset,
            status=CandidateStatus.REJECTED,
            reliability=CandidateReliability.LOW,
            funding_score=ZERO,
            stability_component=ZERO,
            positive_ratio_component=ZERO,
            funding_strength_component=ZERO,
            trend_component=ZERO,
            best_futures_instrument_id=None,
            best_futures_exchange=None,
            best_futures_symbol=None,
            current_funding_rate=None,
            mean_funding_rate=None,
            median_funding_rate=None,
            positive_ratio=None,
            stability_score=None,
            trend=None,
            funding_event_count=0,
            available_routes_count=available_routes_count,
            analysis_ready_routes_count=0,
            rejection_reason=reason,
            evaluated_at=evaluated_at,
        )
    return FundingCandidate(
        symbol_id=symbol_id,
        base_asset=base_asset,
        status=CandidateStatus.REJECTED,
        reliability=best.reliability,
        funding_score=best.funding_score,
        stability_component=best.stability_component,
        positive_ratio_component=best.positive_ratio_component,
        funding_strength_component=best.funding_strength_component,
        trend_component=best.trend_component,
        best_futures_instrument_id=best.futures_instrument_id,
        best_futures_exchange=best.futures_exchange,
        best_futures_symbol=best.futures_symbol,
        current_funding_rate=best.current_funding_rate,
        mean_funding_rate=best.mean_funding_rate,
        median_funding_rate=best.median_funding_rate,
        positive_ratio=best.positive_ratio,
        stability_score=best.stability_score,
        trend=best.trend,
        funding_event_count=best.funding_event_count,
        available_routes_count=available_routes_count,
        analysis_ready_routes_count=0,
        rejection_reason=reason,
        evaluated_at=evaluated_at,
        is_current=best.is_current,
    )


def _candidate_from_best(
    best: FundingCandidateVenueEvaluation,
    *,
    status: CandidateStatus,
    available_routes_count: int,
    analysis_ready_routes_count: int,
) -> FundingCandidate:
    return FundingCandidate(
        symbol_id=best.symbol_id,
        base_asset=best.base_asset,
        status=status,
        reliability=best.reliability,
        funding_score=best.funding_score,
        stability_component=best.stability_component,
        positive_ratio_component=best.positive_ratio_component,
        funding_strength_component=best.funding_strength_component,
        trend_component=best.trend_component,
        best_futures_instrument_id=best.futures_instrument_id,
        best_futures_exchange=best.futures_exchange,
        best_futures_symbol=best.futures_symbol,
        current_funding_rate=best.current_funding_rate,
        mean_funding_rate=best.mean_funding_rate,
        median_funding_rate=best.median_funding_rate,
        positive_ratio=best.positive_ratio,
        stability_score=best.stability_score,
        trend=best.trend,
        funding_event_count=best.funding_event_count,
        available_routes_count=available_routes_count,
        analysis_ready_routes_count=analysis_ready_routes_count,
        rejection_reason=None,
        evaluated_at=best.evaluated_at,
        is_current=best.is_current,
    )


def _routes_by_asset(
    routes: Sequence[StrategyRoute],
) -> dict[str, tuple[StrategyRoute, ...]]:
    grouped: dict[str, list[StrategyRoute]] = {}
    for route in routes:
        grouped.setdefault(route.base_asset, []).append(route)
    return {base_asset: tuple(items) for base_asset, items in grouped.items()}


def _routes_by_futures(
    routes: Sequence[StrategyRoute],
) -> dict[int, tuple[StrategyRoute, ...]]:
    grouped: dict[int, list[StrategyRoute]] = {}
    for route in routes:
        grouped.setdefault(route.futures_instrument_id, []).append(route)
    return {instrument_id: tuple(items) for instrument_id, items in grouped.items()}


def _asset_futures_routes(
    routes: Sequence[StrategyRoute],
) -> dict[int, tuple[StrategyRoute, ...]]:
    return _routes_by_futures(routes)


def _window_stats(row: FundingTableRow, window_days: int) -> FundingStatistics | None:
    if window_days == 7:
        return row.statistics_7d
    if window_days == 14:
        return row.statistics_14d
    if window_days == 30:
        return row.statistics_30d
    return row.primary_statistics


def _trend_component(trend: FundingTrend) -> Decimal:
    if trend == FundingTrend.IMPROVING:
        return Decimal("100")
    if trend == FundingTrend.STABLE:
        return Decimal("70")
    if trend == FundingTrend.DETERIORATING:
        return Decimal("20")
    return Decimal("40")


def _clamp(value: Decimal, minimum: Decimal, maximum: Decimal) -> Decimal:
    return min(max(value, minimum), maximum)


def _quantized(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
