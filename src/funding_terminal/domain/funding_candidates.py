from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.domain.enums import (
    CandidateRefreshStatus,
    CandidateRejectionReason,
    CandidateReliability,
    CandidateStatus,
    Exchange,
)
from funding_terminal.domain.funding import FundingTrend

FUNDING_SCORE_VERSION = 2


@dataclass(frozen=True, slots=True)
class FundingCandidateVenueEvaluation:
    symbol_id: int
    base_asset: str
    futures_instrument_id: int
    futures_symbol: str
    futures_exchange: Exchange
    status: CandidateStatus
    reliability: CandidateReliability
    funding_score: Decimal
    stability_component: Decimal
    positive_ratio_component: Decimal
    funding_strength_component: Decimal
    trend_component: Decimal
    current_funding_rate: Decimal | None
    mean_funding_rate: Decimal | None
    median_funding_rate: Decimal | None
    positive_ratio: Decimal | None
    stability_score: Decimal | None
    trend: FundingTrend | None
    data_quality: str | None
    funding_event_count: int
    rejection_reason: CandidateRejectionReason | None
    evaluated_at: datetime
    score_version: int = FUNDING_SCORE_VERSION
    is_current: bool = True


@dataclass(frozen=True, slots=True)
class FundingCandidate:
    symbol_id: int
    base_asset: str
    status: CandidateStatus
    reliability: CandidateReliability
    funding_score: Decimal
    stability_component: Decimal
    positive_ratio_component: Decimal
    funding_strength_component: Decimal
    trend_component: Decimal
    best_futures_instrument_id: int | None
    best_futures_exchange: Exchange | None
    best_futures_symbol: str | None
    current_funding_rate: Decimal | None
    mean_funding_rate: Decimal | None
    median_funding_rate: Decimal | None
    positive_ratio: Decimal | None
    stability_score: Decimal | None
    trend: FundingTrend | None
    funding_event_count: int
    available_routes_count: int
    analysis_ready_routes_count: int
    rejection_reason: CandidateRejectionReason | None
    evaluated_at: datetime
    score_version: int = FUNDING_SCORE_VERSION
    is_current: bool = True


@dataclass(frozen=True, slots=True)
class CandidateRefreshRun:
    id: int | None
    status: CandidateRefreshStatus
    started_at: datetime
    completed_at: datetime | None
    assets_discovered: int
    assets_with_routes: int
    venues_evaluated: int
    eligible_assets: int
    ready_for_analysis: int
    rejected_assets: int
    error_count: int
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CandidateRefreshResult:
    run: CandidateRefreshRun
    total_canonical_assets: int
    assets_with_routes: int
    venues_evaluated: int
    eligible_assets: int
    ready_for_analysis: int
    rejected_assets: int
    metadata_errors: tuple[str, ...]
    funding_errors: tuple[str, ...]
    top_candidates: tuple[FundingCandidate, ...]
    duration_seconds: Decimal


@dataclass(frozen=True, slots=True)
class CandidateStatusSummary:
    discovered_assets: int
    assets_with_routes: int
    funding_eligible: int
    ready_for_analysis: int
    rejected: int
    last_refresh: datetime | None
    last_successful_funding_sync: datetime | None
