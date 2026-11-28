from __future__ import annotations

import asyncio

import httpx
import pytest
from test_binance_funding_client import FakeHttpClient, response

from funding_terminal.config import Settings
from funding_terminal.exchange.bybit.client import BybitPublicClient
from funding_terminal.exchange.request_budget import retry_delay
from funding_terminal.services.collector_service import CollectorLeaseLost, CollectorService


def test_retry_after_is_not_truncated_to_five_seconds() -> None:
    assert retry_delay(response(429, {}, retry_after="90"), 1) == 90


async def test_bybit_retries_json_throttling(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("funding_terminal.exchange.bybit.client.asyncio.sleep", sleep)
    fake = FakeHttpClient(
        [
            response(200, {"retCode": 10006}, retry_after="2"),
            response(200, {"retCode": 0, "result": {}}),
        ]
    )
    client = BybitPublicClient(Settings(database_url=""), fake)  # type: ignore[arg-type]
    assert await client.get_tickers("linear") == {"retCode": 0, "result": {}}
    assert len(fake.calls) == 2
    assert sleeps == [2.0]


def test_http_date_retry_after_is_accepted() -> None:
    value = httpx.Response(429, headers={"Retry-After": "Wed, 01 Jan 2020 00:00:00 GMT"})
    assert retry_delay(value, 1) == 0


async def test_collector_reacquires_lease_after_connection_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = CollectorService(None, None, Settings(), None, None, None)  # type: ignore[arg-type]
    attempts = 0
    delays: list[float] = []

    async def run_locked(*, once: bool) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise CollectorLeaseLost("simulated disconnect")

    async def sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(collector, "_run_locked", run_locked)
    monkeypatch.setattr("funding_terminal.services.collector_service.asyncio.sleep", sleep)
    await collector.run()
    assert attempts == 2
    assert delays == [5]


async def test_slow_job_does_not_block_other_job_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = CollectorService(None, None, Settings(), None, None, None)  # type: ignore[arg-type]
    blocked = asyncio.Event()
    progressed = asyncio.Event()
    attempts = 0
    original_sleep = asyncio.sleep

    async def yield_only(_delay: float) -> None:
        await original_sleep(0)

    async def slow_job() -> None:
        await blocked.wait()

    async def fast_job() -> None:
        nonlocal attempts
        attempts += 1
        if attempts >= 3:
            progressed.set()

    monkeypatch.setattr("funding_terminal.services.collector_service.asyncio.sleep", yield_only)
    tasks = [asyncio.create_task(collector._poll(job)) for job in (slow_job, fast_job)]
    try:
        await asyncio.wait_for(progressed.wait(), timeout=1)
        assert not tasks[0].done()
        assert attempts >= 3
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
