from __future__ import annotations

import httpx
import pytest

from funding_terminal.config import Settings
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.bybit.client import BybitPublicClient
from funding_terminal.exchange.request_metrics import capture_public_requests


@pytest.mark.parametrize("exchange", ["BINANCE", "BYBIT"])
async def test_physical_retry_attempts_are_counted_not_logical_method_calls(monkeypatch, exchange):
    calls = []

    async def no_sleep(delay):
        return None

    async def response(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        payload = (
            {"retCode": 0, "result": {"list": []}}
            if exchange == "BYBIT"
            else {"bids": [], "asks": []}
        )
        return httpx.Response(200, json=payload)

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        with capture_public_requests() as metrics:
            if exchange == "BINANCE":
                await BinancePublicClient(Settings(), client).get_spot_depth("ADAUSDT")
                endpoint = "BINANCE /api/v3/depth"
            else:
                await BybitPublicClient(Settings(), client).get_orderbook("linear", "ADAUSDT")
                endpoint = "BYBIT /v5/market/orderbook"
        assert metrics.total == 2 and metrics.attempts[endpoint] == 2
        with capture_public_requests() as next_request:
            assert next_request.total == 0
