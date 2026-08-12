from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, PromisedFundingStatus, RealizedFundingStatus
from funding_terminal.domain.funding import FundingCurrent


@dataclass(frozen=True, slots=True)
class FundingSettlementObservation:
    futures_instrument_id: int
    funding_time: datetime
    promised_status: PromisedFundingStatus
    realized_status: RealizedFundingStatus
    promised_funding_rate: Decimal | None = None
    promised_observed_at: datetime | None = None
    realized_funding_rate: Decimal | None = None
    realized_observed_at: datetime | None = None
    id: int | None = None
    exchange: Exchange | None = None
    exchange_id: int | None = None
    base_asset: str | None = None
    futures_symbol: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def funding_difference(self) -> Decimal | None:
        if self.promised_funding_rate is None or self.realized_funding_rate is None:
            return None
        return self.realized_funding_rate - self.promised_funding_rate

    @property
    def absolute_difference(self) -> Decimal | None:
        difference = self.funding_difference
        return abs(difference) if difference is not None else None


@dataclass(frozen=True, slots=True)
class FundingObserverSummary:
    tracked_instruments: int
    pending_promised: int
    captured_promised: int
    missed_promised: int
    pending_realized: int
    confirmed_realized: int
    last_observation: datetime | None
    next_due_settlement: datetime | None


@dataclass(frozen=True, slots=True)
class FundingObserverRunResult:
    tracked_instruments: int
    current_updated: int
    pending_created: int
    promised_captured: int
    promised_missed: int
    realized_confirmed: int
    realized_not_found: int
    realized_failed: int
    current_candidates: tuple[FundingCurrent, ...]
    latest_observations: tuple[FundingSettlementObservation, ...]
