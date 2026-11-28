from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import Exchange


class PublicApiBudget:
    def __init__(self, db: Database, exchange: Exchange, interval_seconds: float) -> None:
        self._db = db
        self._exchange = exchange
        self._interval = interval_seconds

    async def wait(self) -> None:
        while True:
            delay = await self._reserve()
            await asyncio.sleep(max(0.0, delay))
            blocked = await self._db.fetchval(
                "SELECT EXTRACT(epoch FROM blocked_until-clock_timestamp()) "
                "FROM public_api_budget WHERE exchange=$1",
                self._exchange.value,
            )
            if blocked is None or float(blocked) <= 0:
                return
            await asyncio.sleep(float(blocked))

    async def _reserve(self) -> float:
        delay = await self._db.fetchval(
            """
            INSERT INTO public_api_budget (exchange, next_allowed_at)
            VALUES ($1, clock_timestamp() + $2 * interval '1 second')
            ON CONFLICT (exchange) DO UPDATE SET next_allowed_at =
                GREATEST(public_api_budget.next_allowed_at, clock_timestamp())
                + $2 * interval '1 second'
            RETURNING EXTRACT(epoch FROM next_allowed_at - clock_timestamp()) - $2
            """,
            self._exchange.value,
            self._interval,
        )
        return float(delay)

    async def defer(self, seconds: float) -> None:
        await self._db.execute(
            """
            INSERT INTO public_api_budget (exchange, next_allowed_at, blocked_until)
            VALUES ($1, clock_timestamp() + $2 * interval '1 second',
                    clock_timestamp() + $2 * interval '1 second')
            ON CONFLICT (exchange) DO UPDATE SET next_allowed_at =
                GREATEST(public_api_budget.next_allowed_at, EXCLUDED.next_allowed_at),
                blocked_until=GREATEST(public_api_budget.blocked_until, EXCLUDED.blocked_until)
            """,
            self._exchange.value,
            max(0.0, seconds),
        )


def retry_delay(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get("Retry-After")
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
            except ValueError, TypeError:
                pass
    reset = response.headers.get("X-Bapi-Limit-Reset-Timestamp")
    if reset:
        try:
            return max(0.25, float(reset) / 1000 - datetime.now(UTC).timestamp())
        except ValueError:
            pass
    return 0.25 * (2 ** (attempt - 1))
