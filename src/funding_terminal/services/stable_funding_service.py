from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.funding import FundingCurrent
from funding_terminal.domain.stable_funding import (
    ScannerFilters,
    ScannerResult,
    StableHistory,
    StableVenue,
    calculate_stable_history,
    select_stable_assets,
)
from funding_terminal.repositories.funding_repository import FundingCurrentRepository
from funding_terminal.repositories.stable_funding_repository import (
    ScannerUniverse,
    StableFundingRepository,
)


class StableFundingService:
    def __init__(self, repo: StableFundingRepository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self._lock = asyncio.Lock()
        self._day: object = None
        self._versions: dict[int, tuple[int, int]] = {}
        self._history: dict[int, StableHistory] = {}
        self.history_loads = 0

    def history_version(self, instrument_id: int) -> tuple[str, int, int] | None:
        if self._day is None or instrument_id not in self._history:
            return None
        last_id, count = self._versions.get(instrument_id, (0, 0))
        return str(self._day), last_id, count

    async def scan(
        self,
        filters: ScannerFilters,
        *,
        now: datetime | None = None,
    ) -> ScannerResult:
        now = now or datetime.now(UTC)
        async with self._lock:
            universe = await self.repo.universe()
            ids = tuple(
                symbol.futures_instrument_id
                for symbol in universe.symbols
                if symbol.futures_instrument_id is not None
            )
            versions = await self.repo.event_versions(ids)
            changed = tuple(
                instrument_id
                for instrument_id in ids
                if self._day != now.date()
                or instrument_id not in self._history
                or self._versions.get(instrument_id) != versions.get(instrument_id)
            )
            if changed:
                watermark = max((value[0] for value in versions.values()), default=0)
                events = await self.repo.histories(changed, watermark)
                updated = await asyncio.to_thread(
                    lambda: {
                        instrument_id: calculate_stable_history(
                            events.get(instrument_id, ()),
                            now=now,
                        )
                        for instrument_id in changed
                    }
                )
                self._history = {
                    instrument_id: (
                        updated[instrument_id]
                        if instrument_id in updated
                        else self._history[instrument_id]
                    )
                    for instrument_id in ids
                }
                self._versions, self._day = versions, now.date()
                self.history_loads += 1
            histories = self._history
        current = {
            item.futures_instrument_id: item
            for item in await FundingCurrentRepository(self.repo.db).list_for_instrument_ids(ids)
        }
        failed = await self.repo.provider_failures()
        venues = self._venues(universe, histories, current, failed)
        return select_stable_assets(
            venues,
            filters,
            now=now,
            canonical_assets=universe.assets,
            stale_seconds=self.settings.current_funding_stale_seconds,
        )

    @staticmethod
    def _venues(
        universe: ScannerUniverse,
        histories: dict[int, StableHistory],
        current: dict[int | None, FundingCurrent],
        failed: dict[Exchange, datetime],
    ) -> tuple[StableVenue, ...]:
        spots = dict(universe.spots)
        result: list[StableVenue] = []
        for symbol in universe.symbols:
            instrument_id = symbol.futures_instrument_id
            if instrument_id is None:
                continue
            snapshot = current.get(instrument_id)
            failure_at = failed.get(symbol.exchange)
            if (
                failure_at is not None
                and snapshot is not None
                and (snapshot.updated_at is None or snapshot.updated_at <= failure_at)
            ):
                snapshot = replace(snapshot, updated_at=None)
            result.append(
                StableVenue(
                    symbol.base_asset,
                    instrument_id,
                    symbol.exchange,
                    symbol.futures_symbol,
                    spots.get(instrument_id, ()),
                    histories[instrument_id],
                    snapshot,
                )
            )
        return tuple(result)
