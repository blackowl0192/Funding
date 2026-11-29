from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from time import perf_counter

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import (
    BasisScenario,
    CandidateStatus,
    EconomicsStatus,
    Exchange,
    ExecutionMode,
    FundingScenario,
    HedgeSizingStatus,
    MarketDataStatus,
    MarketType,
    OpportunityReasonCode,
    OpportunityStatus,
)
from funding_terminal.domain.errors import FundingTerminalError, JobAlreadyRunningError
from funding_terminal.domain.funding import DataQuality, FundingTableRow, funding_inputs_quality
from funding_terminal.domain.funding_candidates import (
    FUNDING_SCORE_VERSION,
    FundingCandidate,
    FundingCandidateVenueEvaluation,
)
from funding_terminal.domain.opportunities import (
    OpportunityRefreshResult,
    OpportunityScoreComponents,
    RouteOpportunityResult,
)
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.domain.strategy_economics import ScenarioEconomicsResult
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
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    RouteMarketSnapshotRepository,
)
from funding_terminal.repositories.opportunity_repository import OpportunityRepository
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.services.funding_service import FundingReportService
from funding_terminal.services.hedge_sizing_service import (
    HedgeSizingComputation,
    HedgeSizingService,
)
from funding_terminal.services.market_service import (
    MarketDataService,
    MarketWorkflowService,
    OrderBookService,
    RouteMarketService,
)
from funding_terminal.services.settings_service import format_decimal
from funding_terminal.services.strategy_economics_service import (
    CRITICAL_SIZING_STATUSES,
    StrategyEconomicsService,
)

ZERO = Decimal("0")
HUNDRED = Decimal("100")
WEIGHTS = {
    "net": Decimal("0.35"),
    "funding": Decimal("0.25"),
    "execution": Decimal("0.15"),
    "liquidity": Decimal("0.15"),
    "hedge": Decimal("0.10"),
}


@dataclass(frozen=True, slots=True)
class OpportunityApiVolume:
    top_of_book_requests: int = 0
    orderbook_requests_binance: int = 0
    orderbook_requests_bybit: int = 0


@dataclass(frozen=True, slots=True)
class _RouteContext:
    route: StrategyRoute
    candidate: FundingCandidate
    venue: FundingCandidateVenueEvaluation
    funding: FundingTableRow | None = None


class OpportunityRankingService:
    def __init__(
        self,
        *,
        settings: Settings,
        registry: ExchangeAdapterRegistry,
        settings_repo: SettingsRepository,
        candidates: FundingCandidateRepository,
        instruments: ExchangeInstrumentRepository,
        routes: StrategyRouteRepository,
        fee_schedules: FeeScheduleRepository,
        capital_allocations: CapitalAllocationRepository,
        market_quotes: MarketQuoteRepository,
        route_markets: RouteMarketSnapshotRepository,
        funding_statistics: FundingStatisticsRepository,
        funding_sync: FundingSyncRepository,
        opportunities: OpportunityRepository,
        db: Database | None = None,
        candidate_refresh: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._settings = settings
        self._registry = registry
        self._settings_repo = settings_repo
        self._candidates = candidates
        self._instruments = instruments
        self._routes = routes
        self._fee_schedules = fee_schedules
        self._capital_allocations = capital_allocations
        self._market_quotes = market_quotes
        self._route_markets = route_markets
        self._funding_statistics = funding_statistics
        self._funding_sync = funding_sync
        self._opportunities = opportunities
        self._db = db
        self._candidate_refresh = candidate_refresh

    async def refresh(
        self,
        *,
        candidate_limit: int | None = None,
        holding_days: Decimal | None = None,
    ) -> OpportunityRefreshResult:
        if self._db is not None:
            async with self._db.job_lock("ranking"):
                return await self._refresh(
                    candidate_limit=candidate_limit, holding_days=holding_days
                )
        return await self._refresh(candidate_limit=candidate_limit, holding_days=holding_days)

    async def _refresh(
        self,
        *,
        candidate_limit: int | None,
        holding_days: Decimal | None,
    ) -> OpportunityRefreshResult:
        selected_limit = candidate_limit or self._settings.opportunity_input_candidates_limit
        selected_holding_days = holding_days or self._settings.opportunity_holding_days
        started = perf_counter()
        run = await self._opportunities.start_run(
            candidate_limit=selected_limit,
            holding_days=selected_holding_days,
        )
        errors: list[str] = []
        volume = OpportunityApiVolume()
        results: tuple[RouteOpportunityResult, ...] = ()
        candidates_scanned = 0
        routes_considered = 0
        routes_prefiltered = 0
        routes_analyzed = 0
        attempted_route_ids: list[int] = []
        try:
            if self._candidate_refresh is not None:
                with suppress(JobAlreadyRunningError):
                    await self._candidate_refresh()
            revision = await self._opportunities.configuration_revision()
            candidates = await self._load_candidates(selected_limit)
            candidates_scanned = len(candidates)
            contexts = await self._route_contexts(candidates)
            routes_considered = len(contexts)
            attempted_route_ids = [
                context.route.id for context in contexts if context.route.id is not None
            ]
            await self._opportunities.mark_attempts(attempted_route_ids)
            prefiltered, unavailable = await self._prefilter(contexts)
            routes_prefiltered = len(unavailable)
            exchanges = _route_exchanges(prefiltered)
            if exchanges:
                market_result = await MarketWorkflowService(
                    MarketDataService(self._registry, self._instruments, self._market_quotes),
                    RouteMarketService(
                        self._routes,
                        self._market_quotes,
                        self._route_markets,
                        self._settings,
                    ),
                ).sync_and_rebuild(exchanges)
                volume = OpportunityApiVolume(top_of_book_requests=len(exchanges) * 2)
                errors.extend(
                    f"{item.exchange.value}: {item.error}"
                    for item in market_result.results
                    if item.error
                )
            fresh, stale = await self._fresh_filter(prefiltered)
            unavailable = (*unavailable, *stale)
            analyzed, analysis_errors, analyzed_volume = await self._analyze_routes(
                fresh,
                holding_days=selected_holding_days,
            )
            routes_analyzed = len(analyzed)
            errors.extend(analysis_errors)
            volume = OpportunityApiVolume(
                top_of_book_requests=volume.top_of_book_requests,
                orderbook_requests_binance=analyzed_volume.orderbook_requests_binance,
                orderbook_requests_bybit=analyzed_volume.orderbook_requests_bybit,
            )
            if await self._opportunities.configuration_revision() != revision:
                raise FundingTerminalError("Financial settings changed during refresh; retry.")
            results = tuple(
                replace(
                    item,
                    configuration_revision=revision,
                    holding_days=selected_holding_days,
                    is_current=True,
                )
                for item in sorted((*unavailable, *analyzed), key=_result_sort_key)
            )
            await self._opportunities.upsert_results(results)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            await self._opportunities.mark_attempts(attempted_route_ids, error=str(exc))
        duration = Decimal(str(perf_counter() - started))
        positive_statuses = (
            OpportunityStatus.STRONG,
            OpportunityStatus.GOOD,
            OpportunityStatus.MARGINAL,
        )
        positives = sum(1 for item in results if item.opportunity_status in positive_statuses)
        negatives = sum(
            1 for item in results if item.opportunity_status == OpportunityStatus.NEGATIVE
        )
        unavailable_count = sum(
            1 for item in results if item.opportunity_status == OpportunityStatus.UNAVAILABLE
        )
        status = _run_status(errors=errors, results=results, routes_considered=routes_considered)
        finished = await self._opportunities.finish_run(
            run.id,
            status=status,
            candidates_scanned=candidates_scanned,
            routes_considered=routes_considered,
            routes_prefiltered=routes_prefiltered,
            routes_analyzed=routes_analyzed,
            opportunities_positive=positives,
            opportunities_negative=negatives,
            unavailable=unavailable_count,
            errors=errors,
            duration_seconds=duration,
        )
        return OpportunityRefreshResult(
            run=finished,
            opportunities=results,
            candidates_scanned=candidates_scanned,
            routes_considered=routes_considered,
            routes_prefiltered=routes_prefiltered,
            routes_analyzed=routes_analyzed,
            opportunities_positive=positives,
            opportunities_negative=negatives,
            unavailable=unavailable_count,
            error_count=len(errors),
            top_of_book_requests=volume.top_of_book_requests,
            orderbook_requests_binance=volume.orderbook_requests_binance,
            orderbook_requests_bybit=volume.orderbook_requests_bybit,
            duration_seconds=duration,
        )

    async def _load_candidates(self, limit: int) -> tuple[FundingCandidate, ...]:
        return await self._candidates.list_candidates(
            statuses=(CandidateStatus.FUNDING_ELIGIBLE, CandidateStatus.READY_FOR_ANALYSIS),
            sort="score",
            direction="desc",
            limit=limit,
        )

    async def _route_contexts(
        self,
        candidates: tuple[FundingCandidate, ...],
    ) -> tuple[_RouteContext, ...]:
        venue_rows = await self._candidates.list_eligible_venue_evaluations(
            tuple(candidate.symbol_id for candidate in candidates)
        )
        venues = {item.futures_instrument_id: item for item in venue_rows}
        routes = await self._routes.list_routes_for_opportunity_inputs(
            symbol_ids=tuple(candidate.symbol_id for candidate in candidates),
            futures_instrument_ids=tuple(venues),
        )
        candidate_by_symbol = {candidate.symbol_id: candidate for candidate in candidates}
        return tuple(
            _RouteContext(
                route,
                candidate_by_symbol[route.symbol_id],
                venues[route.futures_instrument_id],
            )
            for route in routes
            if route.symbol_id in candidate_by_symbol and route.futures_instrument_id in venues
        )

    async def _prefilter(
        self,
        contexts: tuple[_RouteContext, ...],
    ) -> tuple[tuple[_RouteContext, ...], tuple[RouteOpportunityResult, ...]]:
        schedules = await self._fee_schedules.list_schedules()
        allocations = await self._capital_allocations.list_allocations()
        instrument_ids = tuple(
            {
                instrument_id
                for context in contexts
                for instrument_id in (
                    context.route.spot_instrument_id,
                    context.route.futures_instrument_id,
                )
            }
        )
        instrument_rows = await self._instruments.get_by_ids(instrument_ids)
        instruments = {item.id: item for item in instrument_rows if item.id is not None}
        funding_rows = await FundingReportService(
            self._settings_repo, self._funding_statistics, self._funding_sync
        ).table_rows(window_days=14, sort="base_asset", direction="asc", limit=10000)
        funding_by_id = {row.futures_instrument_id: row for row in funding_rows}
        ready: list[_RouteContext] = []
        unavailable: list[RouteOpportunityResult] = []
        for context in contexts:
            context = replace(
                context, funding=funding_by_id.get(context.route.futures_instrument_id)
            )
            stats = context.funding.statistics_14d if context.funding else None
            if funding_inputs_quality(
                stats,
                context.funding.current if context.funding else None,
                current_stale_seconds=self._settings.current_funding_stale_seconds,
            ) in {DataQuality.STALE, DataQuality.INSUFFICIENT}:
                unavailable.append(
                    _unavailable_result(context, OpportunityReasonCode.DATA_UNAVAILABLE)
                )
                continue
            reason = _prefilter_reason(context, schedules, allocations, instruments)
            if reason is None:
                ready.append(context)
                continue
            unavailable.append(_unavailable_result(context, reason))
        return tuple(ready), tuple(unavailable)

    async def _fresh_filter(
        self,
        contexts: tuple[_RouteContext, ...],
    ) -> tuple[tuple[_RouteContext, ...], tuple[RouteOpportunityResult, ...]]:
        route_ids = tuple(context.route.id for context in contexts if context.route.id is not None)
        snapshots = await self._route_markets.list_snapshots(
            route_ids,
            stale_seconds=self._settings.market_data_stale_seconds,
            now=datetime.now(UTC),
        )
        fresh: list[_RouteContext] = []
        stale: list[RouteOpportunityResult] = []
        for context in contexts:
            snapshot = snapshots.get(context.route.id or 0)
            if snapshot is None or snapshot.data_quality != MarketDataStatus.FRESH:
                stale.append(_unavailable_result(context, OpportunityReasonCode.MARKET_DATA_STALE))
                continue
            fresh.append(context)
        return tuple(fresh), tuple(stale)

    async def _analyze_routes(
        self,
        contexts: tuple[_RouteContext, ...],
        *,
        holding_days: Decimal,
    ) -> tuple[tuple[RouteOpportunityResult, ...], tuple[str, ...], OpportunityApiVolume]:
        semaphore = asyncio.Semaphore(self._settings.opportunity_max_concurrency)
        trading_settings = await self._settings_repo.get()
        books = OrderBookService(
            self._registry, self._routes, stale_seconds=self._settings.market_data_stale_seconds
        )
        tasks = [
            self._analyze_one(
                context,
                holding_days=holding_days,
                execution_mode=trading_settings.default_execution_mode,
                semaphore=semaphore,
                books=books,
            )
            for context in contexts
        ]
        outputs = await asyncio.gather(*tasks)
        results: list[RouteOpportunityResult] = []
        errors: list[str] = []
        binance_requests = 0
        bybit_requests = 0
        for context, output in zip(contexts, outputs, strict=True):
            if isinstance(output, RouteOpportunityResult):
                results.append(output)
            else:
                errors.append(output)
                if context.route.id is not None:
                    await self._opportunities.mark_attempts((context.route.id,), error=output)
        binance_requests = books.request_counts.get(Exchange.BINANCE, 0)
        bybit_requests = books.request_counts.get(Exchange.BYBIT, 0)
        return (
            tuple(results),
            tuple(errors),
            OpportunityApiVolume(
                orderbook_requests_binance=binance_requests,
                orderbook_requests_bybit=bybit_requests,
            ),
        )

    async def _analyze_one(
        self,
        context: _RouteContext,
        *,
        holding_days: Decimal,
        execution_mode: ExecutionMode,
        semaphore: asyncio.Semaphore,
        books: OrderBookService,
    ) -> RouteOpportunityResult | str:
        async with semaphore:
            try:
                allocation = await _allocation(
                    self._capital_allocations,
                    context.route.spot_exchange,
                )
                sizing = await HedgeSizingService(
                    self._registry,
                    self._routes,
                    self._instruments,
                    self._capital_allocations,
                    self._fee_schedules,
                    self._settings,
                    order_books=books,
                ).size_route(
                    context.route.id or 0,
                    spot_budget=allocation.spot_capital_usdt,
                    execution_mode=execution_mode,
                )
                if sizing.result.status in CRITICAL_SIZING_STATUSES:
                    return _sizing_unavailable_result(context, sizing.result.status, sizing)
                economics = await StrategyEconomicsService(
                    self._registry,
                    self._routes,
                    self._instruments,
                    self._capital_allocations,
                    self._fee_schedules,
                    self._settings_repo,
                    self._funding_statistics,
                    self._funding_sync,
                    self._settings,
                ).calculate_from_sizing(
                    sizing,
                    holding_days=holding_days,
                    funding_scenario=FundingScenario.BASE,
                    basis_scenario=BasisScenario.UNCHANGED,
                    execution_mode=execution_mode,
                    funding_row=context.funding,
                )
                selected = economics.economics.selected
                if selected.status == EconomicsStatus.UNAVAILABLE:
                    return _economics_unavailable_result(context, sizing)
                return _available_result(context, sizing, selected, self._settings, holding_days)
            except FundingTerminalError as exc:
                return f"route {context.route.id}: {exc}"
            except Exception as exc:  # noqa: BLE001
                return f"route {context.route.id}: {exc}"


def _prefilter_reason(
    context: _RouteContext,
    schedules: tuple[FeeSchedule, ...],
    allocations: tuple[ExchangeCapitalAllocation, ...],
    instruments: dict[int, ExchangeInstrumentRecord],
) -> OpportunityReasonCode | None:
    route = context.route
    if not route.route_eligible or route.id is None:
        return OpportunityReasonCode.INSTRUMENT_UNAVAILABLE
    spot_instrument = instruments.get(route.spot_instrument_id)
    futures_instrument = instruments.get(route.futures_instrument_id)
    if (
        spot_instrument is None
        or futures_instrument is None
        or not spot_instrument.is_active
        or not futures_instrument.is_active
    ):
        return OpportunityReasonCode.INSTRUMENT_UNAVAILABLE
    if context.venue.data_quality in {"INSUFFICIENT", "STALE"}:
        return OpportunityReasonCode.DATA_UNAVAILABLE
    if (
        not context.venue.is_current
        or not context.candidate.is_current
        or context.venue.score_version != FUNDING_SCORE_VERSION
        or context.candidate.score_version != FUNDING_SCORE_VERSION
    ):
        return OpportunityReasonCode.DATA_UNAVAILABLE
    spot_fee = _fee_schedule(schedules, route, route.spot_exchange, MarketType.SPOT)
    futures_fee = _fee_schedule(schedules, route, route.futures_exchange, MarketType.PERPETUAL)
    if (
        spot_fee is None
        or futures_fee is None
        or not spot_fee.configured
        or not futures_fee.configured
    ):
        return OpportunityReasonCode.FEE_NOT_CONFIGURED
    spot_allocation = _allocation_from_rows(allocations, route.spot_exchange)
    futures_allocation = _allocation_from_rows(allocations, route.futures_exchange)
    if spot_allocation is None or spot_allocation.spot_capital_usdt <= 0:
        return OpportunityReasonCode.SPOT_CAPITAL_NOT_CONFIGURED
    if futures_allocation is None or futures_allocation.futures_capital_usdt <= 0:
        return OpportunityReasonCode.FUTURES_CAPITAL_NOT_CONFIGURED
    if futures_allocation.futures_leverage <= 0:
        return OpportunityReasonCode.FUTURES_CAPITAL_NOT_CONFIGURED
    return None


def _available_result(
    context: _RouteContext,
    sizing: HedgeSizingComputation,
    selected: ScenarioEconomicsResult,
    settings: Settings,
    holding_days: Decimal,
) -> RouteOpportunityResult:
    result = sizing.result
    analysis = sizing.analysis
    score, components, status, reasons = _score(
        net_return=selected.return_on_used_capital,
        funding_score=context.venue.funding_score,
        executable_basis=analysis.executable_vwap_basis_rate,
        spot_slippage=analysis.spot_estimate.slippage_rate,
        futures_slippage=analysis.futures_estimate.slippage_rate,
        hedge_mismatch=result.delta_mismatch_rate,
        break_even_days=selected.break_even_days,
        net_result=selected.net_result,
        settings=settings,
        holding_days=holding_days,
    )
    return RouteOpportunityResult(
        route_id=context.route.id or 0,
        asset=context.route.base_asset,
        spot_exchange=context.route.spot_exchange,
        futures_exchange=context.route.futures_exchange,
        funding_score=context.venue.funding_score,
        funding_reliability=context.venue.reliability.value,
        current_funding=context.venue.current_funding_rate,
        mean_14d=context.venue.mean_funding_rate,
        spot_vwap=analysis.spot_estimate.vwap_price,
        futures_vwap=analysis.futures_estimate.vwap_price,
        executable_basis=analysis.executable_vwap_basis_rate,
        spot_slippage=analysis.spot_estimate.slippage_rate,
        futures_slippage=analysis.futures_estimate.slippage_rate,
        hedge_status=result.status.value,
        hedge_mismatch=result.delta_mismatch_rate,
        spot_capital_used=result.capital_used_spot,
        futures_margin_used=result.capital_used_futures,
        futures_notional=result.futures_notional,
        expected_funding=selected.funding_income,
        total_fees=selected.total_fees,
        expected_net_result=selected.net_result,
        return_on_used_capital=selected.return_on_used_capital,
        break_even_days=selected.break_even_days,
        opportunity_score=score,
        opportunity_status=status,
        reason_codes=reasons,
        score_components=components,
        evaluated_at=datetime.now(UTC),
    )


def _score(
    *,
    net_return: Decimal | None,
    funding_score: Decimal,
    executable_basis: Decimal | None,
    spot_slippage: Decimal | None,
    futures_slippage: Decimal | None,
    hedge_mismatch: Decimal | None,
    break_even_days: Decimal | None,
    net_result: Decimal,
    settings: Settings,
    holding_days: Decimal | None = None,
) -> tuple[
    Decimal,
    OpportunityScoreComponents,
    OpportunityStatus,
    tuple[OpportunityReasonCode, ...],
]:
    net_component = _component(net_return or ZERO, settings.opportunity_net_return_score_cap)
    if break_even_days is None or break_even_days > settings.opportunity_max_break_even_days:
        net_component *= Decimal("0.50")
    elif break_even_days > (
        holding_days if holding_days is not None else settings.opportunity_holding_days
    ):
        net_component *= Decimal("0.80")
    funding_component = _clamp(funding_score)
    basis = abs(executable_basis or ZERO)
    execution_component = _clamp(
        HUNDRED - (basis / settings.opportunity_basis_score_cap) * Decimal("50")
    )
    slippage = abs(spot_slippage or ZERO) + abs(futures_slippage or ZERO)
    liquidity_component = _clamp(
        HUNDRED - (slippage / settings.opportunity_slippage_score_cap) * HUNDRED
    )
    mismatch = abs(hedge_mismatch or ZERO)
    mismatch_cap = max(settings.max_hedge_mismatch_rate, Decimal("0.00000001"))
    hedge_component = _clamp(HUNDRED - (mismatch / mismatch_cap) * HUNDRED)
    score = _clamp(
        net_component * WEIGHTS["net"]
        + funding_component * WEIGHTS["funding"]
        + execution_component * WEIGHTS["execution"]
        + liquidity_component * WEIGHTS["liquidity"]
        + hedge_component * WEIGHTS["hedge"]
    ).quantize(Decimal("0.0001"))
    reasons: list[OpportunityReasonCode] = []
    if break_even_days is not None and break_even_days > settings.opportunity_max_break_even_days:
        reasons.append(OpportunityReasonCode.BREAK_EVEN_ABOVE_LIMIT)
    if net_result <= ZERO:
        score = min(score, Decimal("35"))
        reasons.append(OpportunityReasonCode.NEGATIVE_ECONOMICS)
        status = OpportunityStatus.NEGATIVE
    elif score >= settings.opportunity_strong_score_threshold:
        status = OpportunityStatus.STRONG
    elif score >= settings.opportunity_good_score_threshold:
        status = OpportunityStatus.GOOD
    elif score >= settings.opportunity_marginal_score_threshold:
        status = OpportunityStatus.MARGINAL
    else:
        status = OpportunityStatus.MARGINAL
    return (
        score,
        OpportunityScoreComponents(
            net_economics=net_component.quantize(Decimal("0.0001")),
            funding_quality=funding_component.quantize(Decimal("0.0001")),
            execution_quality=execution_component.quantize(Decimal("0.0001")),
            liquidity_quality=liquidity_component.quantize(Decimal("0.0001")),
            hedge_quality=hedge_component.quantize(Decimal("0.0001")),
        ),
        status,
        tuple(reasons),
    )


def _component(value: Decimal, cap: Decimal) -> Decimal:
    if value <= ZERO:
        return ZERO
    return _clamp((value / cap) * HUNDRED)


def _clamp(value: Decimal) -> Decimal:
    return max(ZERO, min(HUNDRED, value))


def _sizing_unavailable_result(
    context: _RouteContext,
    status: HedgeSizingStatus,
    sizing: HedgeSizingComputation,
) -> RouteOpportunityResult:
    result = sizing.result
    analysis = sizing.analysis
    return _base_result(
        context,
        OpportunityReasonCode.SIZING_UNAVAILABLE,
        hedge_status=status.value,
        spot_vwap=analysis.spot_estimate.vwap_price,
        futures_vwap=analysis.futures_estimate.vwap_price,
        executable_basis=analysis.executable_vwap_basis_rate,
        spot_slippage=analysis.spot_estimate.slippage_rate,
        futures_slippage=analysis.futures_estimate.slippage_rate,
        hedge_mismatch=result.delta_mismatch_rate,
    )


def _economics_unavailable_result(
    context: _RouteContext,
    sizing: HedgeSizingComputation,
) -> RouteOpportunityResult:
    result = sizing.result
    analysis = sizing.analysis
    return _base_result(
        context,
        OpportunityReasonCode.ECONOMICS_UNAVAILABLE,
        hedge_status=result.status.value,
        spot_vwap=analysis.spot_estimate.vwap_price,
        futures_vwap=analysis.futures_estimate.vwap_price,
        executable_basis=analysis.executable_vwap_basis_rate,
        spot_slippage=analysis.spot_estimate.slippage_rate,
        futures_slippage=analysis.futures_estimate.slippage_rate,
        hedge_mismatch=result.delta_mismatch_rate,
    )


def _unavailable_result(
    context: _RouteContext,
    reason: OpportunityReasonCode,
) -> RouteOpportunityResult:
    return _base_result(context, reason, hedge_status="UNAVAILABLE")


def _base_result(
    context: _RouteContext,
    reason: OpportunityReasonCode,
    *,
    hedge_status: str,
    spot_vwap: Decimal | None = None,
    futures_vwap: Decimal | None = None,
    executable_basis: Decimal | None = None,
    spot_slippage: Decimal | None = None,
    futures_slippage: Decimal | None = None,
    hedge_mismatch: Decimal | None = None,
) -> RouteOpportunityResult:
    return RouteOpportunityResult(
        route_id=context.route.id or 0,
        asset=context.route.base_asset,
        spot_exchange=context.route.spot_exchange,
        futures_exchange=context.route.futures_exchange,
        funding_score=context.venue.funding_score,
        funding_reliability=context.venue.reliability.value,
        current_funding=context.venue.current_funding_rate,
        mean_14d=context.venue.mean_funding_rate,
        spot_vwap=spot_vwap,
        futures_vwap=futures_vwap,
        executable_basis=executable_basis,
        spot_slippage=spot_slippage,
        futures_slippage=futures_slippage,
        hedge_status=hedge_status,
        hedge_mismatch=hedge_mismatch,
        spot_capital_used=None,
        futures_margin_used=None,
        futures_notional=None,
        expected_funding=None,
        total_fees=None,
        expected_net_result=None,
        return_on_used_capital=None,
        break_even_days=None,
        opportunity_score=ZERO,
        opportunity_status=OpportunityStatus.UNAVAILABLE,
        reason_codes=(reason,),
        score_components=OpportunityScoreComponents(ZERO, ZERO, ZERO, ZERO, ZERO),
        evaluated_at=datetime.now(UTC),
    )


def _fee_schedule(
    schedules: tuple[FeeSchedule, ...],
    route: StrategyRoute,
    exchange: Exchange,
    market_type: MarketType,
) -> FeeSchedule | None:
    return next(
        (
            item
            for item in schedules
            if item.execution_broker == route.execution_broker
            and item.exchange == exchange
            and item.market_type == market_type
        ),
        None,
    )


def _allocation_from_rows(
    allocations: tuple[ExchangeCapitalAllocation, ...],
    exchange: Exchange,
) -> ExchangeCapitalAllocation | None:
    return next((item for item in allocations if item.exchange == exchange and item.enabled), None)


async def _allocation(
    repo: CapitalAllocationRepository,
    exchange: Exchange,
) -> ExchangeCapitalAllocation:
    allocation = _allocation_from_rows(await repo.list_allocations(), exchange)
    if allocation is None:
        raise FundingTerminalError(f"{exchange.value} capital allocation is unavailable.")
    return allocation


def _route_exchanges(contexts: tuple[_RouteContext, ...]) -> tuple[Exchange, ...]:
    return tuple(
        sorted(
            {
                exchange
                for context in contexts
                for exchange in (context.route.spot_exchange, context.route.futures_exchange)
            },
            key=lambda item: item.value,
        )
    )


def _result_sort_key(result: RouteOpportunityResult) -> tuple[int, Decimal, str]:
    status_rank = {
        OpportunityStatus.STRONG: 0,
        OpportunityStatus.GOOD: 1,
        OpportunityStatus.MARGINAL: 2,
        OpportunityStatus.NEGATIVE: 3,
        OpportunityStatus.UNAVAILABLE: 4,
    }[result.opportunity_status]
    return (status_rank, -result.opportunity_score, result.asset)


def _run_status(
    *,
    errors: Sequence[str],
    results: tuple[RouteOpportunityResult, ...],
    routes_considered: int,
) -> str:
    if errors and not results:
        return "FAILED"
    if errors or len(results) < routes_considered:
        return "PARTIAL"
    return "COMPLETED"


def format_opportunity_refresh_lines(result: OpportunityRefreshResult) -> list[str]:
    return [
        f"status: {result.run.status}",
        f"candidates_scanned: {result.candidates_scanned}",
        f"routes_considered: {result.routes_considered}",
        f"routes_prefiltered: {result.routes_prefiltered}",
        f"routes_analyzed: {result.routes_analyzed}",
        f"positive: {result.opportunities_positive}",
        f"negative: {result.opportunities_negative}",
        f"unavailable: {result.unavailable}",
        f"errors: {result.error_count}",
        f"top_of_book_requests: {result.top_of_book_requests}",
        f"orderbook_requests_binance: {result.orderbook_requests_binance}",
        f"orderbook_requests_bybit: {result.orderbook_requests_bybit}",
        f"duration_seconds: {format_decimal(result.duration_seconds)}",
    ]


def format_opportunity_lines(rows: Sequence[RouteOpportunityResult]) -> list[str]:
    header = "ASSET    SPOT     FUTURES  SCORE   STATUS       NET_USDT     RETURN     FUNDING"
    lines = [header]
    for item in rows:
        net = item.expected_net_result if item.expected_net_result is not None else ZERO
        ret = item.return_on_used_capital if item.return_on_used_capital is not None else ZERO
        funding = item.current_funding if item.current_funding is not None else ZERO
        lines.append(
            f"{item.asset:<8} {item.spot_exchange.value:<8} {item.futures_exchange.value:<8} "
            f"{format_decimal(item.opportunity_score):<7} {item.opportunity_status.value:<12} "
            f"{format_decimal(net):<12} {format_decimal(ret * HUNDRED)}% "
            f"{format_decimal(funding * HUNDRED)}%"
        )
    return lines
