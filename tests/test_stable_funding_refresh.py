from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.errors import JobAlreadyRunningError
from funding_terminal.domain.funding import FundingSymbol
from funding_terminal.repositories.stable_funding_repository import ScannerUniverse
from funding_terminal.services.collector_service import CollectorService
from funding_terminal.services.funding_service import FundingCurrentService, FundingHistoryService
from funding_terminal.services.stable_funding_refresh_service import StableFundingRefreshService


class LockDb:
    def __init__(self):
        self.held = set()

    @asynccontextmanager
    async def job_lock(self, name):
        if name in self.held:
            raise JobAlreadyRunningError(name)
        self.held.add(name)
        try:
            yield SimpleNamespace(is_closed=lambda: False)
        finally:
            self.held.remove(name)

    async def execute(self, *args):
        return "UPDATE 1"


class RefreshRepo:
    def __init__(self):
        self.db = LockDb()
        self.saved = {"status": "PENDING", "checkpoint": {"phase": "current"}}
        self.symbols = (
            FundingSymbol(1, "BTC", "BTCUSDT", Exchange.BINANCE, 1, 11),
            FundingSymbol(1, "BTC", "BTCUSDT", Exchange.BYBIT, 2, 21),
            FundingSymbol(2, "NO_SPOT", "NO_SPOTUSDT", Exchange.BINANCE, 1, 31),
        )

    async def universe(self):
        return ScannerUniverse(
            ("BTC", "NO_SPOT"),
            self.symbols,
            ((11, (Exchange.BINANCE,)), (21, (Exchange.BINANCE,)), (31, ())),
        )

    async def refresh_state(self):
        return deepcopy(self.saved)

    async def save_refresh(self, checkpoint, *, status="RUNNING"):
        self.saved = {"status": status, "checkpoint": deepcopy(checkpoint)}

    async def due_history_ids(self, ids):
        assert set(ids) <= {11, 21}
        return ids


def service(repo, *, batch=1):
    registry = SimpleNamespace(get=lambda exchange: exchange)
    return StableFundingRefreshService(repo, registry, Settings(collector_history_batch_size=batch))


async def test_refresh_resumes_checkpoint_and_uses_incremental_sync_only(monkeypatch):
    repo = RefreshRepo()
    calls = []

    async def current(self, symbols):
        calls.append(("current", symbols[0].exchange))
        return len(symbols)

    async def history(self, symbol, **kwargs):
        assert kwargs == {"days": 30, "backfill": False}
        calls.append(("history", symbol.exchange))
        return SimpleNamespace(events_inserted=2, pages_requested=1)

    monkeypatch.setattr(FundingCurrentService, "sync_current", current)
    monkeypatch.setattr(FundingHistoryService, "sync_symbol", history)
    await service(repo).run_pending()
    assert repo.saved["checkpoint"]["exchange_index"] == 1
    # A new service instance simulates process restart; state is durable, not in a Task.
    for _ in range(4):
        await service(repo).run_pending()
    assert repo.saved["status"] == "COMPLETED"
    assert repo.saved["checkpoint"]["inserted"] == 4
    assert repo.saved["checkpoint"]["cursor"] == 2
    assert calls == [
        ("current", Exchange.BINANCE),
        ("current", Exchange.BYBIT),
        ("history", Exchange.BINANCE),
        ("history", Exchange.BYBIT),
    ]


async def test_one_provider_failure_does_not_stop_other_provider(monkeypatch):
    repo = RefreshRepo()
    history_exchanges = []

    async def current(self, symbols):
        if symbols[0].exchange == Exchange.BINANCE:
            raise TimeoutError("unavailable")
        return len(symbols)

    async def history(self, symbol, **kwargs):
        history_exchanges.append(symbol.exchange)
        return SimpleNamespace(events_inserted=1, pages_requested=1)

    monkeypatch.setattr(FundingCurrentService, "sync_current", current)
    monkeypatch.setattr(FundingHistoryService, "sync_symbol", history)
    for _ in range(5):
        await service(repo).run_pending()
    assert repo.saved["status"] == "PARTIAL"
    assert "BINANCE" in repo.saved["checkpoint"]["provider_failures"]
    assert history_exchanges == [Exchange.BYBIT]


async def test_cancelled_history_repeats_only_unfinished_instrument(monkeypatch):
    repo = RefreshRepo()
    repo.saved = {
        "status": "RUNNING",
        "checkpoint": {"phase": "history", "history_ids": [11, 21], "cursor": 0},
    }
    calls = []

    async def history(self, symbol, **kwargs):
        calls.append(symbol.futures_instrument_id)
        if symbol.futures_instrument_id == 21 and calls.count(21) == 1:
            raise asyncio.CancelledError()
        return SimpleNamespace(events_inserted=0, pages_requested=1)

    monkeypatch.setattr(FundingHistoryService, "sync_symbol", history)
    with pytest.raises(asyncio.CancelledError):
        await service(repo, batch=2).run_pending()
    assert repo.saved["checkpoint"]["cursor"] == 1
    await service(repo, batch=2).run_pending()
    assert repo.saved["status"] == "COMPLETED"
    assert calls == [11, 21, 21]


async def test_history_lock_contention_defers_without_losing_checkpoint():
    repo = RefreshRepo()
    repo.saved = {
        "status": "RUNNING",
        "checkpoint": {"phase": "history", "history_ids": [11, 21], "cursor": 0},
    }
    before = deepcopy(repo.saved)
    async with repo.db.job_lock("funding-history"):
        await service(repo).run_pending()
    assert repo.saved == before


async def test_background_sync_can_make_queued_history_request_unnecessary(monkeypatch):
    repo = RefreshRepo()
    repo.saved = {
        "status": "RUNNING",
        "checkpoint": {"phase": "history", "history_ids": [11, 21], "cursor": 0},
    }

    async def no_longer_due(ids):
        return ()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Already-synced history must not be fetched again")

    repo.due_history_ids = no_longer_due
    monkeypatch.setattr(FundingHistoryService, "sync_symbol", forbidden)
    await service(repo, batch=2).run_pending()
    assert repo.saved["status"] == "COMPLETED"
    assert repo.saved["checkpoint"]["cursor"] == 2


@pytest.mark.parametrize("simple", [True, False])
async def test_simple_mode_only_disables_automatic_ranking(simple):
    calls = []

    class Collector(CollectorService):
        async def _run_job(self, name, interval, job):
            calls.append(name)

        async def _scanner_refresh(self):
            calls.append("scanner")

    collector = Collector(LockDb(), None, Settings(simple_trading_mode=simple), None, None, None)
    await collector._run_locked(once=True)
    assert {"observer", "metadata", "history", "backfill", "candidates", "scanner"} <= set(calls)
    assert ("ranking" in calls) == (not simple)
