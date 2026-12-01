from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from funding_terminal.config import Settings
from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import (
    DataQuality,
    FundingCurrent,
    FundingStatistics,
    current_funding_quality,
    funding_inputs_quality,
    funding_statistics_quality,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingStatisticsRepository,
)


@dataclass(frozen=True, slots=True)
class SimpleCoinView:
    base_asset: str
    futures_exchange: Exchange
    futures_instrument_id: int
    current: FundingCurrent | None
    statistics: FundingStatistics | None
    current_quality: DataQuality
    history_quality: DataQuality
    quality: DataQuality

    @property
    def current_available(self) -> bool:
        return self.current_quality == DataQuality.GOOD

    @property
    def history_available(self) -> bool:
        return self.history_quality in {DataQuality.GOOD, DataQuality.PARTIAL}


async def saved_coin_views(
    db: Database,
    settings: Settings,
    inputs: Sequence[tuple[str, Exchange, int]],
) -> tuple[SimpleCoinView, ...]:
    ids = tuple(item[2] for item in inputs)
    current = {
        item.futures_instrument_id: item
        for item in await FundingCurrentRepository(db).list_for_instrument_ids(ids)
    }
    statistics = {
        item.futures_instrument_id: item
        for item in await FundingStatisticsRepository(db).list_by_instrument_ids(
            ids, window_days=14
        )
    }
    now = datetime.now(UTC)
    return tuple(
        SimpleCoinView(
            base_asset=asset,
            futures_exchange=exchange,
            futures_instrument_id=instrument_id,
            current=current.get(instrument_id),
            statistics=statistics.get(instrument_id),
            current_quality=current_funding_quality(
                current.get(instrument_id),
                now=now,
                stale_seconds=settings.current_funding_stale_seconds,
            ),
            history_quality=(
                funding_statistics_quality(statistics[instrument_id], now=now)
                if instrument_id in statistics
                else DataQuality.INSUFFICIENT
            ),
            quality=funding_inputs_quality(
                statistics.get(instrument_id),
                current.get(instrument_id),
                now=now,
                current_stale_seconds=settings.current_funding_stale_seconds,
            ),
        )
        for asset, exchange, instrument_id in inputs
    )
