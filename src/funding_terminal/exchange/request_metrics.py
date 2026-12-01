from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from funding_terminal.domain.enums import Exchange


@dataclass(slots=True)
class PublicRequestMetrics:
    attempts: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        return sum(self.attempts.values())


_active: ContextVar[PublicRequestMetrics | None] = ContextVar(
    "public_request_metrics", default=None
)


@contextmanager
def capture_public_requests() -> Iterator[PublicRequestMetrics]:
    metrics = PublicRequestMetrics()
    token = _active.set(metrics)
    try:
        yield metrics
    finally:
        _active.reset(token)


def record_public_request(exchange: Exchange, url: str) -> None:
    metrics = _active.get()
    if metrics is not None:
        metrics.attempts[f"{exchange.value} {urlsplit(url).path}"] += 1
