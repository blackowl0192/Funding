from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, PromisedFundingStatus, RealizedFundingStatus
from funding_terminal.domain.funding import FundingCurrent, FundingSymbol, FundingSyncResult
from funding_terminal.domain.funding_observer import (
    FundingObserverSummary,
    FundingSettlementObservation,
)
from funding_terminal.exchange.base.models import NormalizedFundingEvent
from funding_terminal.services.funding_observer_service import (
    FundingSettlementObservationService,
)

NOW = datetime(2026, 8, 11, 12, tzinfo=UTC)


@pytest.mark.asyncio
async def test_new_future_settlement_creates_one_pending_observation() -> None:
    observation_repo = FakeObservationRepo()
    service = _service(
        observations=observation_repo,
        currents=(
            _current(
                funding_time=NOW + timedelta(minutes=10),
                funding_rate=Decimal("0.00052"),
            ),
        ),
    )

    first = await service.run_once(symbols=("ADA",), exchanges=(Exchange.BYBIT,), now=NOW)
    second = await service.run_once(
        symbols=("ADA",),
        exchanges=(Exchange.BYBIT,),
        now=NOW + timedelta(minutes=1),
    )

    assert first.pending_created == 1
    assert second.pending_created == 0
    assert len(observation_repo.rows) == 1
    observation = next(iter(observation_repo.rows.values()))
    assert observation.promised_status == PromisedFundingStatus.PENDING
    assert observation.promised_funding_rate is None


@pytest.mark.asyncio
async def test_promised_capture_window_captures_once_and_does_not_overwrite() -> None:
    observation_repo = FakeObservationRepo()
    current_repo = FakeCurrentRepo(
        (
            _current(
                funding_time=NOW + timedelta(minutes=4),
                funding_rate=Decimal("0.00052"),
            ),
        )
    )
    service = _service(observations=observation_repo, current_repo=current_repo)

    first = await service.run_once(symbols=("ADA",), exchanges=(Exchange.BYBIT,), now=NOW)
    current_repo.currents = (
        _current(
            funding_time=NOW + timedelta(minutes=4),
            funding_rate=Decimal("0.00099"),
        ),
    )
    second = await service.run_once(
        symbols=("ADA",),
        exchanges=(Exchange.BYBIT,),
        now=NOW + timedelta(minutes=1),
    )

    observation = next(iter(observation_repo.rows.values()))
    assert first.promised_captured == 1
    assert second.promised_captured == 0
    assert observation.promised_status == PromisedFundingStatus.CAPTURED
    assert observation.promised_funding_rate == Decimal("0.00052")


@pytest.mark.asyncio
async def test_missed_capture_is_marked_without_backfilled_promised_rate() -> None:
    funding_time = NOW - timedelta(minutes=1)
    observation_repo = FakeObservationRepo()
    observation_repo.rows[(20, funding_time)] = _observation(funding_time=funding_time)
    service = _service(observations=observation_repo, currents=())

    result = await service.run_once(symbols=("ADA",), exchanges=(Exchange.BYBIT,), now=NOW)

    observation = observation_repo.rows[(20, funding_time)]
    assert result.promised_missed == 1
    assert observation.promised_status == PromisedFundingStatus.MISSED
    assert observation.promised_funding_rate is None


@pytest.mark.asyncio
async def test_realized_confirmation_uses_futures_exchange_adapter() -> None:
    funding_time = NOW - timedelta(minutes=1)
    observation_repo = FakeObservationRepo()
    observation_repo.rows[(20, funding_time)] = _observation(
        funding_time=funding_time,
        promised_status=PromisedFundingStatus.CAPTURED,
        promised_funding_rate=Decimal("0.00052"),
    )
    registry = FakeRegistry(
        {
            Exchange.BYBIT: (
                NormalizedFundingEvent(
                    exchange=Exchange.BYBIT,
                    futures_symbol="ADAUSDT",
                    funding_time=funding_time,
                    funding_rate=Decimal("0.00047"),
                    source="BYBIT_API",
                ),
            )
        }
    )
    service = _service(observations=observation_repo, registry=registry, currents=())

    confirmed, not_found, failed = await service.confirm_due_realized_funding(now=NOW)

    observation = observation_repo.rows[(20, funding_time)]
    assert (confirmed, not_found, failed) == (1, 0, 0)
    assert registry.requested_exchanges == [Exchange.BYBIT]
    assert observation.realized_status == RealizedFundingStatus.CONFIRMED
    assert observation.realized_funding_rate == Decimal("0.00047")
    assert observation.funding_difference == Decimal("-0.00005")


def _service(
    *,
    observations: FakeObservationRepo,
    registry: FakeRegistry | None = None,
    current_repo: FakeCurrentRepo | None = None,
    currents: tuple[FundingCurrent, ...] | None = None,
) -> FundingSettlementObservationService:
    resolved_current_repo = current_repo or FakeCurrentRepo(currents or ())
    return FundingSettlementObservationService(
        registry or FakeRegistry({}),
        FakeSyncRepo(),  # type: ignore[arg-type]
        resolved_current_repo,  # type: ignore[arg-type]
        observations,  # type: ignore[arg-type]
        FakeCurrentSync(resolved_current_repo),  # type: ignore[arg-type]
        Settings(database_url="postgresql://example"),
    )


class FakeSyncRepo:
    async def list_enabled_eligible_symbols(self, symbols=None, exchanges=None):  # noqa: ANN001
        exchange = exchanges[0] if exchanges else Exchange.BYBIT
        return (
            FundingSymbol(
                symbol_id=1,
                base_asset="ADA",
                futures_symbol="ADAUSDT",
                exchange=exchange,
                exchange_id=2,
                futures_instrument_id=20,
            ),
        )


class FakeCurrentRepo:
    def __init__(self, currents: tuple[FundingCurrent, ...]) -> None:
        self.currents = currents

    async def list_for_symbols(self, symbols):  # noqa: ANN001
        instrument_ids = {item.futures_instrument_id for item in symbols}
        return tuple(
            item for item in self.currents if item.futures_instrument_id in instrument_ids
        )


class FakeCurrentSync:
    def __init__(self, current_repo: FakeCurrentRepo) -> None:
        self._current_repo = current_repo

    async def sync_funding_universe(self, **kwargs):  # noqa: ANN003
        current_count = len(self._current_repo.currents)
        return FundingSyncResult(
            total=current_count,
            success=current_count,
            failed=0,
            events_inserted=0,
            events_existing=0,
            statistics_updated=0,
            current_updated=current_count,
        )


class FakeObservationRepo:
    def __init__(self) -> None:
        self.rows: dict[tuple[int, datetime], FundingSettlementObservation] = {}

    async def ensure_pending(self, current_items):  # noqa: ANN001
        created = 0
        for item in current_items:
            if item.futures_instrument_id is None or item.next_funding_time is None:
                continue
            key = (item.futures_instrument_id, item.next_funding_time)
            if key not in self.rows:
                self.rows[key] = _observation(
                    funding_time=item.next_funding_time,
                    exchange=item.exchange,
                    futures_symbol=item.futures_symbol,
                )
                created += 1
        return created

    async def capture_promised(
        self,
        *,
        futures_instrument_id: int,
        funding_time: datetime,
        promised_funding_rate: Decimal,
        observed_at: datetime,
    ) -> bool:
        key = (futures_instrument_id, funding_time)
        observation = self.rows[key]
        if observation.promised_status != PromisedFundingStatus.PENDING:
            return False
        self.rows[key] = replace(
            observation,
            promised_funding_rate=promised_funding_rate,
            promised_observed_at=observed_at,
            promised_status=PromisedFundingStatus.CAPTURED,
        )
        return True

    async def mark_missed_promised(self, now: datetime) -> int:
        missed = 0
        for key, observation in tuple(self.rows.items()):
            if (
                observation.promised_status == PromisedFundingStatus.PENDING
                and observation.funding_time <= now
            ):
                self.rows[key] = replace(
                    observation,
                    promised_status=PromisedFundingStatus.MISSED,
                )
                missed += 1
        return missed

    async def list_due_realized(self, now: datetime, *, limit: int = 50):
        due = [
            item
            for item in self.rows.values()
            if item.funding_time <= now and item.realized_status != RealizedFundingStatus.CONFIRMED
        ]
        return tuple(sorted(due, key=lambda item: item.funding_time)[:limit])

    async def confirm_realized(
        self,
        *,
        futures_instrument_id: int,
        funding_time: datetime,
        realized_funding_rate: Decimal,
        observed_at: datetime,
    ) -> None:
        key = (futures_instrument_id, funding_time)
        self.rows[key] = replace(
            self.rows[key],
            realized_funding_rate=realized_funding_rate,
            realized_observed_at=observed_at,
            realized_status=RealizedFundingStatus.CONFIRMED,
        )

    async def mark_realized_not_found(
        self,
        *,
        futures_instrument_id: int,
        funding_time: datetime,
        observed_at: datetime,
    ) -> None:
        key = (futures_instrument_id, funding_time)
        self.rows[key] = replace(
            self.rows[key],
            realized_observed_at=observed_at,
            realized_status=RealizedFundingStatus.NOT_FOUND,
        )

    async def mark_realized_failed(
        self,
        *,
        futures_instrument_id: int,
        funding_time: datetime,
        observed_at: datetime,
    ) -> None:
        key = (futures_instrument_id, funding_time)
        self.rows[key] = replace(
            self.rows[key],
            realized_observed_at=observed_at,
            realized_status=RealizedFundingStatus.FAILED,
        )

    async def summary(self, *, tracked_instruments: int = 0):
        return FundingObserverSummary(
            tracked_instruments=tracked_instruments,
            pending_promised=sum(
                item.promised_status == PromisedFundingStatus.PENDING
                for item in self.rows.values()
            ),
            captured_promised=sum(
                item.promised_status == PromisedFundingStatus.CAPTURED
                for item in self.rows.values()
            ),
            missed_promised=sum(
                item.promised_status == PromisedFundingStatus.MISSED
                for item in self.rows.values()
            ),
            pending_realized=sum(
                item.realized_status == RealizedFundingStatus.PENDING
                for item in self.rows.values()
            ),
            confirmed_realized=sum(
                item.realized_status == RealizedFundingStatus.CONFIRMED
                for item in self.rows.values()
            ),
            last_observation=max((item.updated_at for item in self.rows.values()), default=None),
            next_due_settlement=min(
                (item.funding_time for item in self.rows.values()),
                default=None,
            ),
        )

    async def list_recent(self, *, limit: int = 50, futures_instrument_id: int | None = None):
        rows = (
            item
            for item in self.rows.values()
            if futures_instrument_id is None
            or item.futures_instrument_id == futures_instrument_id
        )
        return tuple(sorted(rows, key=lambda item: item.funding_time, reverse=True)[:limit])


class FakeAdapter:
    def __init__(self, events: tuple[NormalizedFundingEvent, ...]) -> None:
        self._events = events

    async def get_funding_history(self, symbol: str, *, start: datetime, end: datetime):
        return tuple(
            event
            for event in self._events
            if event.futures_symbol == symbol and start <= event.funding_time <= end
        )


class FakeRegistry:
    def __init__(
        self,
        events_by_exchange: dict[Exchange, tuple[NormalizedFundingEvent, ...]],
    ) -> None:
        self._events_by_exchange = events_by_exchange
        self.requested_exchanges: list[Exchange] = []

    def get(self, exchange: Exchange):
        self.requested_exchanges.append(exchange)
        return FakeAdapter(self._events_by_exchange.get(exchange, ()))


def _current(
    *,
    funding_time: datetime,
    funding_rate: Decimal,
) -> FundingCurrent:
    return FundingCurrent(
        symbol_id=1,
        futures_symbol="ADAUSDT",
        mark_price=Decimal("0.70"),
        index_price=Decimal("0.70"),
        last_funding_rate=funding_rate,
        next_funding_time=funding_time,
        interest_rate=None,
        funding_interval_hours=Decimal("8"),
        exchange=Exchange.BYBIT,
        exchange_id=2,
        futures_instrument_id=20,
    )


def _observation(
    *,
    funding_time: datetime,
    exchange: Exchange = Exchange.BYBIT,
    futures_symbol: str = "ADAUSDT",
    promised_status: PromisedFundingStatus = PromisedFundingStatus.PENDING,
    promised_funding_rate: Decimal | None = None,
) -> FundingSettlementObservation:
    return FundingSettlementObservation(
        id=1,
        futures_instrument_id=20,
        funding_time=funding_time,
        promised_status=promised_status,
        realized_status=RealizedFundingStatus.PENDING,
        promised_funding_rate=promised_funding_rate,
        exchange=exchange,
        exchange_id=2,
        base_asset="ADA",
        futures_symbol=futures_symbol,
        created_at=NOW,
        updated_at=NOW,
    )
