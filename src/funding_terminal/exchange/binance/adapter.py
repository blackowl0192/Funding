from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.domain.errors import BinanceUnavailableError
from funding_terminal.domain.funding import decimal_or_none, utc_from_millis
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
from funding_terminal.exchange.binance.client import BinancePublicClient

BINANCE_FUNDING_LIMIT = 1000
MAX_HISTORY_PAGES = 20


class BinanceExchangeAdapter:
    def __init__(self, client: BinancePublicClient) -> None:
        self._client = client

    @property
    def exchange(self) -> Exchange:
        return Exchange.BINANCE

    async def get_spot_instruments(self) -> Sequence[ExchangeInstrument]:
        payload = await self._client.get_spot_exchange_info()
        return tuple(_parse_binance_spot(item) for item in _symbols(payload))

    async def get_perpetual_instruments(self) -> Sequence[ExchangeInstrument]:
        payload = await self._client.get_futures_exchange_info()
        instruments: list[ExchangeInstrument] = []
        for item in _symbols(payload):
            instrument = _parse_binance_perpetual(item)
            if (
                instrument.quote_asset == "USDT"
                and instrument.margin_asset == "USDT"
                and instrument.contract_type == "PERPETUAL"
            ):
                instruments.append(instrument)
        return tuple(instruments)

    async def get_funding_history(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
    ) -> Sequence[NormalizedFundingEvent]:
        all_events: list[NormalizedFundingEvent] = []
        cursor_ms = _millis(start)
        end_ms = _millis(end)
        previous_last_ms: int | None = None
        pages_requested = 0
        while cursor_ms <= end_ms and pages_requested < MAX_HISTORY_PAGES:
            payload = await self._client.get_funding_rate_history(
                symbol,
                start_time_ms=cursor_ms,
                end_time_ms=end_ms,
                limit=BINANCE_FUNDING_LIMIT,
            )
            pages_requested += 1
            if not payload:
                break
            page_events = tuple(_parse_binance_funding_event(symbol, item) for item in payload)
            all_events.extend(page_events)
            latest_ms = max(_millis(event.funding_time) for event in page_events)
            if previous_last_ms is not None and latest_ms <= previous_last_ms:
                break
            previous_last_ms = latest_ms
            cursor_ms = latest_ms + 1
            if len(payload) < BINANCE_FUNDING_LIMIT:
                break
        return tuple(all_events)

    async def get_current_funding(self) -> Mapping[str, CurrentFundingSnapshot]:
        premium_payload = await self._client.get_premium_index()
        interval_by_symbol = {
            symbol: info.funding_interval_hours
            for symbol, info in (await self.get_funding_interval_info()).items()
        }
        snapshots: dict[str, CurrentFundingSnapshot] = {}
        for item in premium_payload:
            symbol = str(item.get("symbol", "")).upper()
            if not symbol:
                continue
            snapshots[symbol] = _parse_binance_current(
                item,
                funding_interval_hours=interval_by_symbol.get(symbol),
            )
        return snapshots

    async def get_funding_interval_info(self) -> Mapping[str, FundingIntervalInfo]:
        try:
            payload = await self._client.get_funding_info()
        except BinanceUnavailableError:
            return {}
        intervals: dict[str, FundingIntervalInfo] = {}
        for item in payload:
            symbol = str(item.get("symbol", "")).upper()
            interval = decimal_or_none(item.get("fundingIntervalHours"))
            if symbol and interval is not None and interval > 0:
                intervals[symbol] = FundingIntervalInfo(
                    exchange=Exchange.BINANCE,
                    futures_symbol=symbol,
                    funding_interval_hours=interval,
                )
        return intervals

    async def get_best_bid_ask(self, market_type: MarketType) -> Mapping[str, BestBidAsk]:
        received_at = datetime.now(UTC)
        payload = (
            await self._client.get_spot_book_ticker()
            if market_type == MarketType.SPOT
            else await self._client.get_futures_book_ticker()
        )
        quotes: dict[str, BestBidAsk] = {}
        for item in payload:
            quote = _parse_binance_best_bid_ask(item, market_type, received_at)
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
        payload = (
            await self._client.get_spot_depth(normalized_symbol, limit=limit)
            if market_type == MarketType.SPOT
            else await self._client.get_futures_depth(normalized_symbol, limit=limit)
        )
        return OrderBookSnapshot(
            exchange=Exchange.BINANCE,
            market_type=market_type,
            instrument_id=None,
            symbol=normalized_symbol,
            bids=_parse_levels(payload.get("bids"), normalized_symbol, "bids"),
            asks=_parse_levels(payload.get("asks"), normalized_symbol, "asks"),
            exchange_timestamp=_optional_millis(payload.get("E") or payload.get("time")),
            received_at=received_at,
        )

    async def health_check(self) -> bool:
        spot_ok, futures_ok = await self._client.check_spot(), await self._client.check_futures()
        return spot_ok and futures_ok

    async def aclose(self) -> None:
        await self._client.aclose()


def _parse_binance_spot(item: Mapping[str, object]) -> ExchangeInstrument:
    symbol = _upper(item.get("symbol"))
    filters = _filters(item)
    spot_allowed = bool(item.get("isSpotTradingAllowed", item.get("spotTradingAllowed", True)))
    return ExchangeInstrument(
        exchange=Exchange.BINANCE,
        market_type=MarketType.SPOT,
        exchange_symbol=symbol,
        base_asset=_upper(item.get("baseAsset")),
        quote_asset=_upper(item.get("quoteAsset")),
        status=_upper(item.get("status")),
        trading_allowed=spot_allowed,
        price_tick_size=_filter_decimal(filters, "PRICE_FILTER", "tickSize"),
        quantity_step_size=_filter_decimal(filters, "LOT_SIZE", "stepSize"),
        minimum_quantity=_filter_decimal(filters, "LOT_SIZE", "minQty"),
        minimum_notional=(
            _filter_decimal(filters, "MIN_NOTIONAL", "minNotional")
            or _filter_decimal(filters, "NOTIONAL", "minNotional")
        ),
    )


def _parse_binance_perpetual(item: Mapping[str, object]) -> ExchangeInstrument:
    filters = _filters(item)
    return ExchangeInstrument(
        exchange=Exchange.BINANCE,
        market_type=MarketType.PERPETUAL,
        exchange_symbol=_upper(item.get("symbol")),
        base_asset=_upper(item.get("baseAsset")),
        quote_asset=_upper(item.get("quoteAsset")),
        status=_upper(item.get("status")),
        trading_allowed=_upper(item.get("status")) == "TRADING",
        contract_type=_upper(item.get("contractType")),
        margin_asset=_upper(item.get("marginAsset")),
        price_tick_size=_filter_decimal(filters, "PRICE_FILTER", "tickSize"),
        quantity_step_size=_filter_decimal(filters, "LOT_SIZE", "stepSize"),
        minimum_quantity=_filter_decimal(filters, "LOT_SIZE", "minQty"),
        minimum_notional=(
            _filter_decimal(filters, "MIN_NOTIONAL", "notional")
            or _filter_decimal(filters, "MIN_NOTIONAL", "minNotional")
        ),
    )


def _parse_binance_funding_event(
    symbol: str,
    item: Mapping[str, object],
) -> NormalizedFundingEvent:
    payload_symbol = _upper(item.get("symbol"))
    if payload_symbol != symbol.upper():
        raise ExchangeAPIError(
            f"Binance funding history returned {payload_symbol or 'unknown'} for {symbol}."
        )
    funding_rate = decimal_or_none(item.get("fundingRate"))
    funding_time = item.get("fundingTime")
    if funding_rate is None or funding_time is None:
        raise ExchangeAPIError(f"Binance funding history payload malformed for {symbol}.")
    return NormalizedFundingEvent(
        exchange=Exchange.BINANCE,
        futures_symbol=payload_symbol,
        funding_time=utc_from_millis(_timestamp_value(funding_time, symbol)),
        funding_rate=funding_rate,
        mark_price=decimal_or_none(item.get("markPrice")),
        source="BINANCE_API",
    )


def _parse_binance_current(
    item: Mapping[str, object],
    *,
    funding_interval_hours: Decimal | None,
) -> CurrentFundingSnapshot:
    symbol = _upper(item.get("symbol"))
    next_funding_time = item.get("nextFundingTime")
    return CurrentFundingSnapshot(
        exchange=Exchange.BINANCE,
        futures_symbol=symbol,
        mark_price=decimal_or_none(item.get("markPrice")),
        index_price=decimal_or_none(item.get("indexPrice")),
        last_funding_rate=decimal_or_none(item.get("lastFundingRate")),
        next_funding_time=(
            utc_from_millis(_timestamp_value(next_funding_time, symbol))
            if next_funding_time
            else None
        ),
        interest_rate=decimal_or_none(item.get("interestRate")),
        funding_interval_hours=funding_interval_hours,
    )


def _parse_binance_best_bid_ask(
    item: Mapping[str, object],
    market_type: MarketType,
    received_at: datetime,
) -> BestBidAsk | None:
    symbol = _upper(item.get("symbol"))
    bid_price = decimal_or_none(item.get("bidPrice"))
    bid_quantity = decimal_or_none(item.get("bidQty"))
    ask_price = decimal_or_none(item.get("askPrice"))
    ask_quantity = decimal_or_none(item.get("askQty"))
    if (
        not symbol
        or bid_price is None
        or bid_quantity is None
        or ask_price is None
        or ask_quantity is None
    ):
        return None
    return BestBidAsk(
        exchange=Exchange.BINANCE,
        market_type=market_type,
        instrument_id=None,
        symbol=symbol,
        bid_price=bid_price,
        bid_quantity=bid_quantity,
        ask_price=ask_price,
        ask_quantity=ask_quantity,
        timestamp=_optional_millis(item.get("time")),
        received_at=received_at,
    )


def _parse_levels(
    raw_levels: object,
    symbol: str,
    side: str,
) -> tuple[OrderBookLevel, ...]:
    if not isinstance(raw_levels, list):
        raise ExchangeAPIError(f"Binance {symbol} depth payload has no {side} list.")
    levels: list[OrderBookLevel] = []
    for raw in raw_levels:
        if not isinstance(raw, list | tuple) or len(raw) < 2:
            raise ExchangeAPIError(f"Binance {symbol} depth {side} level malformed.")
        price = decimal_or_none(raw[0])
        quantity = decimal_or_none(raw[1])
        if price is None or quantity is None:
            raise ExchangeAPIError(f"Binance {symbol} depth {side} level malformed.")
        levels.append(OrderBookLevel(price=price, quantity=quantity))
    return tuple(levels)


def _optional_millis(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, int | str):
        return utc_from_millis(value)
    return None


def _symbols(payload: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    raw_symbols = payload.get("symbols")
    if not isinstance(raw_symbols, list):
        raise ExchangeAPIError("Binance exchangeInfo payload has no symbols list.")
    return tuple(item for item in raw_symbols if isinstance(item, Mapping))


def _filters(item: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    raw_filters = item.get("filters")
    if not isinstance(raw_filters, list):
        return ()
    return tuple(raw for raw in raw_filters if isinstance(raw, Mapping))


def _filter_decimal(
    filters: Sequence[Mapping[str, object]],
    filter_type: str,
    field: str,
) -> Decimal | None:
    for item in filters:
        if _upper(item.get("filterType")) == filter_type:
            return decimal_or_none(item.get(field))
    return None


def _timestamp_value(value: object, symbol: str) -> int | str:
    if isinstance(value, int | str):
        return value
    raise ExchangeAPIError(f"Funding timestamp malformed for {symbol}.")


def _millis(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _upper(value: object) -> str:
    return value.upper().strip() if isinstance(value, str) else ""
