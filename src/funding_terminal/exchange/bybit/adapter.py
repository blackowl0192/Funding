from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast

from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.domain.funding import decimal_or_none, ensure_utc, utc_from_millis
from funding_terminal.exchange.base.errors import ExchangeAPIError
from funding_terminal.exchange.base.models import (
    BestBidAsk,
    CurrentFundingSnapshot,
    ExchangeInstrument,
    FundingIntervalInfo,
    NormalizedFundingEvent,
    OrderBookLevel,
    OrderBookSnapshot,
)
from funding_terminal.exchange.bybit.client import BybitPublicClient

BYBIT_FUNDING_LIMIT = 200
MAX_HISTORY_PAGES = 20


class BybitExchangeAdapter:
    def __init__(self, client: BybitPublicClient) -> None:
        self._client = client

    @property
    def exchange(self) -> Exchange:
        return Exchange.BYBIT

    async def get_spot_instruments(self) -> Sequence[ExchangeInstrument]:
        raw = await self._load_paginated_instruments("spot")
        instruments = tuple(_parse_bybit_spot(item) for item in raw)
        return tuple(item for item in instruments if item.quote_asset == "USDT")

    async def get_perpetual_instruments(self) -> Sequence[ExchangeInstrument]:
        raw = await self._load_paginated_instruments("linear")
        instruments = tuple(_parse_bybit_linear(item) for item in raw)
        return tuple(
            item
            for item in instruments
            if item.quote_asset == "USDT"
            and item.margin_asset == "USDT"
            and item.contract_type == "PERPETUAL"
        )

    async def get_funding_history(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
    ) -> Sequence[NormalizedFundingEvent]:
        start_ms = _millis(start)
        end_ms = _millis(end)
        previous_oldest_ms: int | None = None
        pages_requested = 0
        events_by_time: dict[datetime, NormalizedFundingEvent] = {}

        while end_ms >= start_ms and pages_requested < MAX_HISTORY_PAGES:
            payload = await self._client.get_funding_history(
                symbol,
                start_time_ms=start_ms,
                end_time_ms=end_ms,
                limit=BYBIT_FUNDING_LIMIT,
            )
            rows = _result_list(payload)
            pages_requested += 1
            if not rows:
                break
            page_events = tuple(_parse_bybit_funding_event(symbol, item) for item in rows)
            for event in page_events:
                if start_ms <= _millis(event.funding_time) <= _millis(end):
                    events_by_time[ensure_utc(event.funding_time)] = event
            oldest_ms = min(_millis(event.funding_time) for event in page_events)
            if previous_oldest_ms is not None and oldest_ms >= previous_oldest_ms:
                break
            previous_oldest_ms = oldest_ms
            end_ms = oldest_ms - 1
            if len(rows) < BYBIT_FUNDING_LIMIT:
                break
        return tuple(sorted(events_by_time.values(), key=lambda item: item.funding_time))

    async def get_current_funding(self) -> Mapping[str, CurrentFundingSnapshot]:
        payload = await self._client.get_tickers("linear")
        interval_by_symbol = {
            symbol: info.funding_interval_hours
            for symbol, info in (await self.get_funding_interval_info()).items()
        }
        snapshots: dict[str, CurrentFundingSnapshot] = {}
        for item in _result_list(payload):
            symbol = _upper(item.get("symbol"))
            if not symbol:
                continue
            snapshot = _parse_bybit_current(
                item,
                funding_interval_hours=interval_by_symbol.get(symbol),
            )
            snapshots[symbol] = snapshot
        return snapshots

    async def get_funding_interval_info(self) -> Mapping[str, FundingIntervalInfo]:
        raw = await self._load_paginated_instruments("linear")
        intervals: dict[str, FundingIntervalInfo] = {}
        for item in raw:
            symbol = _upper(item.get("symbol"))
            if not _is_usdt_linear_perpetual(item) or not symbol:
                continue
            interval_minutes = decimal_or_none(item.get("fundingInterval"))
            if interval_minutes is None or interval_minutes <= 0:
                continue
            intervals[symbol] = FundingIntervalInfo(
                exchange=Exchange.BYBIT,
                futures_symbol=symbol,
                funding_interval_hours=interval_minutes / Decimal("60"),
                )
        return intervals

    async def get_best_bid_ask(self, market_type: MarketType) -> Mapping[str, BestBidAsk]:
        received_at = datetime.now(UTC)
        payload = await self._client.get_tickers(_category(market_type))
        exchange_timestamp = _payload_time(payload)
        quotes: dict[str, BestBidAsk] = {}
        for item in _result_list(payload):
            quote = _parse_bybit_best_bid_ask(
                item,
                market_type,
                exchange_timestamp,
                received_at,
            )
            if quote is not None:
                quotes[quote.symbol] = quote
        return quotes

    async def get_order_book(
        self,
        symbol: str,
        market_type: MarketType,
        *,
        limit: int = 100,
    ) -> OrderBookSnapshot:
        received_at = datetime.now(UTC)
        normalized_symbol = symbol.upper().strip()
        payload = await self._client.get_orderbook(
            _category(market_type),
            normalized_symbol,
            limit=limit,
        )
        result = _result_object(payload)
        return OrderBookSnapshot(
            exchange=Exchange.BYBIT,
            market_type=market_type,
            instrument_id=None,
            symbol=_upper(result.get("s")) or normalized_symbol,
            bids=_parse_levels(result.get("b"), normalized_symbol, "bids"),
            asks=_parse_levels(result.get("a"), normalized_symbol, "asks"),
            exchange_timestamp=_optional_millis(result.get("ts") or payload.get("time")),
            received_at=received_at,
        )

    async def health_check(self) -> bool:
        return await self._client.check_market()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _load_paginated_instruments(self, category: str) -> tuple[Mapping[str, object], ...]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        rows: list[Mapping[str, object]] = []
        while True:
            payload = await self._client.get_instruments_info(category, cursor=cursor)
            rows.extend(_result_list(payload))
            next_cursor = _next_cursor(payload)
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tuple(rows)


def _parse_bybit_spot(item: Mapping[str, object]) -> ExchangeInstrument:
    status = _normalized_status(item.get("status"))
    lot_size = _mapping(item.get("lotSizeFilter"))
    price_filter = _mapping(item.get("priceFilter"))
    return ExchangeInstrument(
        exchange=Exchange.BYBIT,
        market_type=MarketType.SPOT,
        exchange_symbol=_upper(item.get("symbol")),
        base_asset=_upper(item.get("baseCoin")),
        quote_asset=_upper(item.get("quoteCoin")),
        status=status,
        trading_allowed=status == "TRADING",
        price_tick_size=decimal_or_none(price_filter.get("tickSize")),
        quantity_step_size=(
            decimal_or_none(lot_size.get("qtyStep"))
            or decimal_or_none(lot_size.get("basePrecision"))
        ),
        minimum_quantity=decimal_or_none(lot_size.get("minOrderQty")),
        minimum_notional=decimal_or_none(lot_size.get("minOrderAmt")),
    )


def _parse_bybit_linear(item: Mapping[str, object]) -> ExchangeInstrument:
    status = _normalized_status(item.get("status"))
    lot_size = _mapping(item.get("lotSizeFilter"))
    price_filter = _mapping(item.get("priceFilter"))
    return ExchangeInstrument(
        exchange=Exchange.BYBIT,
        market_type=MarketType.PERPETUAL,
        exchange_symbol=_upper(item.get("symbol")),
        base_asset=_upper(item.get("baseCoin")),
        quote_asset=_upper(item.get("quoteCoin")),
        status=status,
        trading_allowed=status == "TRADING",
        contract_type=_normalized_contract_type(item.get("contractType")),
        margin_asset=_upper(item.get("settleCoin")),
        price_tick_size=decimal_or_none(price_filter.get("tickSize")),
        quantity_step_size=decimal_or_none(lot_size.get("qtyStep")),
        minimum_quantity=decimal_or_none(lot_size.get("minOrderQty")),
        minimum_notional=decimal_or_none(lot_size.get("minNotionalValue")),
    )


def _parse_bybit_current(
    item: Mapping[str, object],
    *,
    funding_interval_hours: Decimal | None,
) -> CurrentFundingSnapshot:
    symbol = _upper(item.get("symbol"))
    next_funding_time = item.get("nextFundingTime")
    return CurrentFundingSnapshot(
        exchange=Exchange.BYBIT,
        futures_symbol=symbol,
        mark_price=decimal_or_none(item.get("markPrice")),
        index_price=decimal_or_none(item.get("indexPrice")),
        last_funding_rate=decimal_or_none(item.get("fundingRate")),
        next_funding_time=(
            utc_from_millis(_timestamp_value(next_funding_time, symbol))
            if next_funding_time
            else None
        ),
        interest_rate=None,
        funding_interval_hours=funding_interval_hours,
    )


def _parse_bybit_best_bid_ask(
    item: Mapping[str, object],
    market_type: MarketType,
    exchange_timestamp: datetime | None,
    received_at: datetime,
) -> BestBidAsk | None:
    symbol = _upper(item.get("symbol"))
    bid_price = decimal_or_none(item.get("bid1Price"))
    bid_quantity = decimal_or_none(item.get("bid1Size"))
    ask_price = decimal_or_none(item.get("ask1Price"))
    ask_quantity = decimal_or_none(item.get("ask1Size"))
    if (
        not symbol
        or bid_price is None
        or bid_quantity is None
        or ask_price is None
        or ask_quantity is None
    ):
        return None
    return BestBidAsk(
        exchange=Exchange.BYBIT,
        market_type=market_type,
        instrument_id=None,
        symbol=symbol,
        bid_price=bid_price,
        bid_quantity=bid_quantity,
        ask_price=ask_price,
        ask_quantity=ask_quantity,
        timestamp=exchange_timestamp,
        received_at=received_at,
    )


def _parse_bybit_funding_event(
    symbol: str,
    item: Mapping[str, object],
) -> NormalizedFundingEvent:
    payload_symbol = _upper(item.get("symbol"))
    if payload_symbol != symbol.upper():
        raise ExchangeAPIError(
            f"Bybit funding history returned {payload_symbol or 'unknown'} for {symbol}."
        )
    funding_rate = decimal_or_none(item.get("fundingRate"))
    timestamp = item.get("fundingRateTimestamp")
    if funding_rate is None or timestamp is None:
        raise ExchangeAPIError(f"Bybit funding history payload malformed for {symbol}.")
    return NormalizedFundingEvent(
        exchange=Exchange.BYBIT,
        futures_symbol=payload_symbol,
        funding_time=utc_from_millis(_timestamp_value(timestamp, symbol)),
        funding_rate=funding_rate,
        mark_price=None,
        source="BYBIT_API",
    )


def _result_list(payload: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    result = payload.get("result")
    if not isinstance(result, Mapping):
        raise ExchangeAPIError("Bybit response has no result object.")
    raw = result.get("list")
    if not isinstance(raw, list):
        raise ExchangeAPIError("Bybit response result has no list.")
    return tuple(cast(Mapping[str, object], item) for item in raw if isinstance(item, Mapping))


def _result_object(payload: Mapping[str, object]) -> Mapping[str, object]:
    result = payload.get("result")
    if not isinstance(result, Mapping):
        raise ExchangeAPIError("Bybit response has no result object.")
    return cast(Mapping[str, object], result)


def _next_cursor(payload: Mapping[str, object]) -> str:
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return ""
    value = result.get("nextPageCursor")
    return value.strip() if isinstance(value, str) else ""


def _is_usdt_linear_perpetual(item: Mapping[str, object]) -> bool:
    return (
        _upper(item.get("quoteCoin")) == "USDT"
        and _upper(item.get("settleCoin")) == "USDT"
        and _normalized_contract_type(item.get("contractType")) == "PERPETUAL"
    )


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _timestamp_value(value: object, symbol: str) -> int | str:
    if isinstance(value, int | str):
        return value
    raise ExchangeAPIError(f"Funding timestamp malformed for {symbol}.")


def _millis(value: datetime) -> int:
    return int(ensure_utc(value).timestamp() * 1000)


def _category(market_type: MarketType) -> str:
    return "spot" if market_type == MarketType.SPOT else "linear"


def _payload_time(payload: Mapping[str, object]) -> datetime | None:
    return _optional_millis(payload.get("time"))


def _optional_millis(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, int | str):
        return utc_from_millis(value)
    return None


def _parse_levels(
    raw_levels: object,
    symbol: str,
    side: str,
) -> tuple[OrderBookLevel, ...]:
    if not isinstance(raw_levels, list):
        raise ExchangeAPIError(f"Bybit {symbol} orderbook payload has no {side} list.")
    levels: list[OrderBookLevel] = []
    for raw in raw_levels:
        if not isinstance(raw, list | tuple) or len(raw) < 2:
            raise ExchangeAPIError(f"Bybit {symbol} orderbook {side} level malformed.")
        price = decimal_or_none(raw[0])
        quantity = decimal_or_none(raw[1])
        if price is None or quantity is None:
            raise ExchangeAPIError(f"Bybit {symbol} orderbook {side} level malformed.")
        levels.append(OrderBookLevel(price=price, quantity=quantity))
    return tuple(levels)


def _normalized_status(value: object) -> str:
    status = str(value or "").upper().strip()
    if status == "TRADING":
        return "TRADING"
    return status or "UNKNOWN"


def _normalized_contract_type(value: object) -> str:
    contract_type = str(value or "").upper().strip()
    if "PERPETUAL" in contract_type:
        return "PERPETUAL"
    return contract_type or "UNKNOWN"


def _upper(value: object) -> str:
    return value.upper().strip() if isinstance(value, str) else ""
