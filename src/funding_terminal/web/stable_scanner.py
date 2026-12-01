from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from funding_terminal.domain.enums import Exchange
from funding_terminal.domain.stable_funding import (
    ScannerFilters,
    StableVenue,
    rolling_funding,
    venue_sort_key,
)

SORTS = {
    "default": "Стабильный фандинг",
    "base_asset": "Монета",
    "current": "Текущий FR",
    "interval": "Интервал",
    "24h": "FR 24ч",
    "mean7": "Средний FR 7д",
    "mean14": "Средний FR 14д",
    "mean30": "Средний FR 30д",
    "positive_days": "Положительные дни",
    "streak": "Положительная серия",
}
REASONS_RU = {
    "NO_ACTIVE_FUTURES": "Нет активного USDT perpetual",
    "NO_SPOT": "Нет доступного Spot",
    "EXCHANGE_DISABLED": "Futures биржа отключена фильтром",
    "CURRENT_STALE": "Текущая ставка устарела",
    "CURRENT_INSUFFICIENT": "Нет надёжной текущей ставки",
    "HISTORY_INCOMPLETE_OR_AMBIGUOUS": "История неполна или интервал неоднозначен",
    "INTERVAL_UNCERTAIN": "Исторический и текущий интервалы не согласованы",
    "HISTORY_STALE": "Не хватает последних выплат",
    "RECENT_HISTORY_PARTIAL": "Неполные выплаты за последние 24 часа",
    "NON_POSITIVE_MEAN_7D": "Нет положительного среднего за 7д",
    "NON_POSITIVE_MEAN_14D": "Нет положительного среднего за 14д",
    "MEAN_BELOW_THRESHOLD": "Средний суточный FR ниже порога",
    "MEDIAN_BELOW_THRESHOLD": "Медианный суточный FR ниже порога",
    "POSITIVE_DAYS_BELOW_THRESHOLD": "Недостаточно положительных дней",
    "POSITIVE_STREAK_TOO_SHORT": "Короткая положительная серия",
    "CURRENT_NOT_POSITIVE": "Текущая ставка не положительная",
}


@dataclass(frozen=True, slots=True)
class ScannerQuery:
    filters: ScannerFilters
    search: str
    sort: str
    direction: str
    values: dict[str, str]

    @property
    def encoded(self) -> str:
        return urlencode(self.values)


def parse_scanner_query(params: Mapping[str, str]) -> ScannerQuery:
    def number(name: str, default: str) -> Decimal:
        value = params.get(name, default)
        if len(value) > 32:
            raise ValueError("Слишком длинное числовое значение фильтра.")
        try:
            parsed = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("Некорректное число в фильтре.") from exc
        if not parsed.is_finite():
            raise ValueError("Фильтры должны содержать конечные числа.")
        magnitude = parsed.copy_abs()
        if magnitude > Decimal("1000000") or (magnitude and magnitude < Decimal("1e-16")):
            raise ValueError("Число фильтра вне поддерживаемого диапазона.")
        return parsed

    def flag(name: str) -> bool:
        value = params.get(name, "1")
        if value not in {"0", "1"}:
            raise ValueError("Некорректный переключатель фильтра.")
        return value == "1"

    days, limit = number("days", "14"), number("limit", "30")
    if days not in (7, 14, 30) or limit != limit.to_integral_value() or not 1 <= limit <= 30:
        raise ValueError("Период: 7/14/30 дней; лимит: от 1 до 30.")
    filters = ScannerFilters(
        days=int(days),
        limit=int(limit),
        min_positive_ratio=number("min_positive", "80") / 100,
        min_mean_daily=number("min_mean", "0") / 100,
        min_median_daily=number("min_median", "0") / 100,
        min_streak_days=number("min_streak", "3"),
        positive_current=flag("positive_current"),
        exchanges=tuple(
            exchange
            for exchange in (Exchange.BINANCE, Exchange.BYBIT)
            if flag(exchange.value.lower())
        ),
    )
    search = params.get("search", "").strip()
    sort, direction = params.get("sort", "default"), params.get("direction", "desc")
    if len(search) > 64 or sort not in SORTS or direction not in {"asc", "desc"}:
        raise ValueError("Некорректный поиск или сортировка.")
    values = {
        "days": str(filters.days),
        "limit": str(filters.limit),
        "min_positive": str(filters.min_positive_ratio * 100),
        "min_mean": str(filters.min_mean_daily * 100),
        "min_median": str(filters.min_median_daily * 100),
        "min_streak": str(filters.min_streak_days),
        "positive_current": "1" if filters.positive_current else "0",
        "binance": "1" if Exchange.BINANCE in filters.exchanges else "0",
        "bybit": "1" if Exchange.BYBIT in filters.exchanges else "0",
        "search": search,
        "sort": sort,
        "direction": direction,
    }
    return ScannerQuery(filters, search, sort, direction, values)


def display_rows(
    rows: Sequence[StableVenue],
    query: ScannerQuery,
    *,
    now: datetime,
) -> tuple[StableVenue, ...]:
    rows = tuple(item for item in rows if query.search.upper() in item.base_asset.upper())
    if query.sort == "default":
        return rows
    if query.sort == "base_asset":
        return tuple(
            sorted(rows, key=lambda item: item.base_asset, reverse=query.direction == "desc")
        )

    def value(item: StableVenue) -> Decimal | None:
        if query.sort == "current":
            return item.current.last_funding_rate if item.current else None
        if query.sort == "interval":
            return item.current.funding_interval_hours if item.current else None
        if query.sort == "24h":
            return rolling_funding(item.history, now=now)
        if query.sort.startswith("mean"):
            return item.history.window(int(query.sort[4:])).mean_daily
        if query.sort == "positive_days":
            return item.history.window(14).positive_day_ratio
        return item.history.current_streak.duration_hours

    def key(item: StableVenue) -> tuple[bool, Decimal, tuple[object, ...]]:
        number = value(item)
        return (
            number is None,
            (number or Decimal(0)) * (-1 if query.direction == "desc" else 1),
            venue_sort_key(item),
        )

    return tuple(sorted(rows, key=key))
