from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.domain.enums import (
    Exchange,
    OpportunityReasonCode,
    OpportunityStatus,
)


@dataclass(frozen=True, slots=True)
class OpportunityScoreComponents:
    net_economics: Decimal
    funding_quality: Decimal
    execution_quality: Decimal
    liquidity_quality: Decimal
    hedge_quality: Decimal


@dataclass(frozen=True, slots=True)
class RouteOpportunityResult:
    route_id: int
    asset: str
    spot_exchange: Exchange
    futures_exchange: Exchange
    funding_score: Decimal
    funding_reliability: str
    current_funding: Decimal | None
    mean_14d: Decimal | None
    spot_vwap: Decimal | None
    futures_vwap: Decimal | None
    executable_basis: Decimal | None
    spot_slippage: Decimal | None
    futures_slippage: Decimal | None
    hedge_status: str
    hedge_mismatch: Decimal | None
    spot_capital_used: Decimal | None
    futures_margin_used: Decimal | None
    futures_notional: Decimal | None
    expected_funding: Decimal | None
    total_fees: Decimal | None
    expected_net_result: Decimal | None
    return_on_used_capital: Decimal | None
    break_even_days: Decimal | None
    opportunity_score: Decimal
    opportunity_status: OpportunityStatus
    reason_codes: tuple[OpportunityReasonCode, ...]
    score_components: OpportunityScoreComponents
    evaluated_at: datetime
    configuration_revision: int = 0
    holding_days: Decimal = Decimal("7")
    is_current: bool = False
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class OpportunityRefreshRun:
    id: int | None
    status: str
    started_at: datetime
    completed_at: datetime | None
    candidate_limit: int
    holding_days: Decimal
    candidates_scanned: int
    routes_considered: int
    routes_prefiltered: int
    routes_analyzed: int
    opportunities_positive: int
    opportunities_negative: int
    unavailable: int
    error_count: int
    duration_seconds: Decimal | None


@dataclass(frozen=True, slots=True)
class OpportunityRefreshResult:
    run: OpportunityRefreshRun
    opportunities: tuple[RouteOpportunityResult, ...]
    candidates_scanned: int
    routes_considered: int
    routes_prefiltered: int
    routes_analyzed: int
    opportunities_positive: int
    opportunities_negative: int
    unavailable: int
    error_count: int
    top_of_book_requests: int
    orderbook_requests_binance: int
    orderbook_requests_bybit: int
    duration_seconds: Decimal
