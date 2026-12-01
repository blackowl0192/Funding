from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, cast

import httpx

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange
from funding_terminal.exchange.base.errors import ExchangeAPIError
from funding_terminal.exchange.request_budget import PublicApiBudget, retry_delay
from funding_terminal.exchange.request_metrics import record_public_request

logger = logging.getLogger(__name__)
type QueryParams = Mapping[str, str | int | float | bool | None]


class BybitPublicClient:
    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None,
                 *, budget: PublicApiBudget | None = None) -> None:
        self._settings = settings
        self._client = http_client
        self._budget = budget

    async def get_instruments_info(
        self,
        category: str,
        *,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> Mapping[str, object]:
        params: dict[str, str | int] = {"category": category, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        return await self._get_json(
            "/v5/market/instruments-info",
            f"{category} instruments-info",
            params=params,
        )

    async def get_tickers(self, category: str) -> Mapping[str, object]:
        return await self._get_json(
            "/v5/market/tickers",
            f"{category} tickers",
            params={"category": category},
        )

    async def get_orderbook(
        self,
        category: str,
        symbol: str,
        *,
        limit: int = 100,
    ) -> Mapping[str, object]:
        return await self._get_json(
            "/v5/market/orderbook",
            f"{category} {symbol} orderbook",
            params={"category": category, "symbol": symbol, "limit": limit},
        )

    async def get_funding_history(
        self,
        symbol: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
        limit: int = 200,
    ) -> Mapping[str, object]:
        return await self._get_json(
            "/v5/market/funding/history",
            f"{symbol} funding/history",
            params={
                "category": "linear",
                "symbol": symbol,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
                "limit": limit,
            },
        )

    async def check_market(self) -> bool:
        try:
            await self._get_json(
                "/v5/market/time",
                "market time",
                attempts=2,
            )
        except ExchangeAPIError:
            return False
        return True

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _get_json(
        self,
        path: str,
        label: str,
        *,
        params: QueryParams | None = None,
        attempts: int = 3,
    ) -> Mapping[str, object]:
        payload = await self._get_json_any(path, label, params=params, attempts=attempts)
        if not isinstance(payload, Mapping):
            raise ExchangeAPIError(f"Bybit {label} returned non-object JSON.")
        result = cast(Mapping[str, object], payload)
        ret_code = result.get("retCode")
        if ret_code not in (0, "0"):
            ret_msg = str(result.get("retMsg") or "unknown error")
            raise ExchangeAPIError(f"Bybit {label} error retCode={ret_code}: {ret_msg}")
        return result

    async def _get_json_any(
        self,
        path: str,
        label: str,
        *,
        params: QueryParams | None = None,
        attempts: int = 3,
    ) -> Any:
        url = f"{self._settings.bybit_base_url.rstrip('/')}{path}"
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = await self._request(url, params=params)
                if response.status_code == 429 and self._budget is not None:
                    await self._budget.defer(_retry_delay_seconds(response, attempt))
                if response.status_code == 429 and attempt < attempts:
                    logger.warning("Bybit %s rate limited on attempt %s", label, attempt)
                    await asyncio.sleep(_retry_delay_seconds(response, attempt))
                    continue
                if response.status_code >= 500 and attempt < attempts:
                    logger.warning(
                        "Bybit %s server error %s on attempt %s",
                        label,
                        response.status_code,
                        attempt,
                    )
                    await asyncio.sleep(_retry_delay_seconds(response, attempt))
                    continue
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict) and payload.get("retCode") in (10006, "10006"):
                    delay = _retry_delay_seconds(response, attempt)
                    if self._budget is not None:
                        await self._budget.defer(delay)
                    if attempt < attempts:
                        await asyncio.sleep(delay)
                        continue
                return payload
            except (ValueError, httpx.HTTPError, ExchangeAPIError) as exc:
                last_error = exc
                logger.warning("Bybit %s request failed on attempt %s: %s", label, attempt, exc)
                if attempt < attempts:
                    await asyncio.sleep(0.25 * (2 ** (attempt - 1)))
        raise ExchangeAPIError(f"Bybit {label} is unavailable.") from last_error

    async def _request(
        self,
        url: str,
        *,
        params: QueryParams | None = None,
    ) -> httpx.Response:
        if self._budget is not None:
            await self._budget.wait()
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._settings.bybit_http_timeout_seconds)
            )
        record_public_request(Exchange.BYBIT, url)
        return await self._client.get(url, params=params)


def _retry_delay_seconds(response: httpx.Response, attempt: int) -> float:
    return retry_delay(response, attempt)
