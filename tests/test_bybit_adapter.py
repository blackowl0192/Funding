from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.exchange.base.errors import ExchangeAPIError
from funding_terminal.exchange.bybit.adapter import BybitExchangeAdapter
from funding_terminal.exchange.bybit.client import BybitPublicClient

NOW = datetime(2026, 8, 7, 12, tzinfo=UTC)


class FakeHttpClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, object]] = []

    async def get(self, url: str, params=None):  # noqa: ANN001
        self.calls.append((url, params))
        return self.responses.pop(0)

    async def aclose(self) -> None:
        return None


class FakeBybitClient:
    def __init__(self) -> None:
        self.instrument_calls: list[tuple[str, str | None]] = []
        self.history_calls: list[dict[str, object]] = []

    async def get_instruments_info(self, category: str, *, cursor=None, limit: int = 1000):
        self.instrument_calls.append((category, cursor))
        if category == "spot":
            return _bybit_payload(
                [
                    {
                        "symbol": "ADAUSDT",
                        "baseCoin": "ADA",
                        "quoteCoin": "USDT",
                        "status": "Trading",
                        "priceFilter": {"tickSize": "0.0001"},
                        "lotSizeFilter": {
                            "basePrecision": "0.01",
                            "minOrderQty": "1",
                            "minOrderAmt": "5",
                        },
                    },
                    {"symbol": "ADABTC", "baseCoin": "ADA", "quoteCoin": "BTC"},
                ]
            )
        return _bybit_payload(
            [
                {
                    "symbol": "ADAUSDT",
                    "baseCoin": "ADA",
                    "quoteCoin": "USDT",
                    "settleCoin": "USDT",
                    "status": "Trading",
                    "contractType": "LinearPerpetual",
                    "fundingInterval": "480",
                    "priceFilter": {"tickSize": "0.0001"},
                    "lotSizeFilter": {
                        "qtyStep": "1",
                        "minOrderQty": "1",
                        "minNotionalValue": "5",
                    },
                },
                {
                    "symbol": "ADAUSDC",
                    "baseCoin": "ADA",
                    "quoteCoin": "USDC",
                    "settleCoin": "USDC",
                    "contractType": "LinearPerpetual",
                },
            ]
        )

    async def get_tickers(self, category: str):
        if category == "spot":
            return _bybit_payload(
                [
                    {
                        "symbol": "ADAUSDT",
                        "bid1Price": "0.7000",
                        "bid1Size": "100",
                        "ask1Price": "0.7001",
                        "ask1Size": "120",
                    }
                ],
                time=int(NOW.timestamp() * 1000),
            )
        assert category == "linear"
        return _bybit_payload(
            [
                {
                    "symbol": "ADAUSDT",
                    "bid1Price": "0.7015",
                    "bid1Size": "1000",
                    "ask1Price": "0.7016",
                    "ask1Size": "1100",
                    "markPrice": "0.8",
                    "indexPrice": "0.799",
                    "fundingRate": "0.0001",
                    "nextFundingTime": str(int((NOW + timedelta(hours=8)).timestamp() * 1000)),
                }
            ],
            time=int(NOW.timestamp() * 1000),
        )

    async def get_orderbook(self, category: str, symbol: str, *, limit: int = 100):
        assert symbol == "ADAUSDT"
        return {
            "retCode": 0,
            "retMsg": "OK",
            "time": int(NOW.timestamp() * 1000),
            "result": {
                "s": "ADAUSDT",
                "b": [["0.7015", "1000"], ["0.7014", "2000"]],
                "a": [["0.7016", "1100"]],
                "ts": int(NOW.timestamp() * 1000),
            },
        }

    async def get_funding_history(
        self,
        symbol: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
        limit: int = 200,
    ):
        self.history_calls.append(
            {
                "symbol": symbol,
                "start": start_time_ms,
                "end": end_time_ms,
                "limit": limit,
            }
        )
        return _bybit_payload(
            [
                {
                    "symbol": "ADAUSDT",
                    "fundingRate": "0.0001",
                    "fundingRateTimestamp": str(int((NOW - timedelta(hours=8)).timestamp() * 1000)),
                },
                {
                    "symbol": "ADAUSDT",
                    "fundingRate": "-0.00005",
                    "fundingRateTimestamp": str(int(NOW.timestamp() * 1000)),
                },
            ]
        )

    async def check_market(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def response(status_code: int, payload: object) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request("GET", "https://api.bybit.com/test"),
    )


@pytest.mark.asyncio
async def test_bybit_client_raises_on_nonzero_ret_code() -> None:
    fake = FakeHttpClient([response(200, {"retCode": 10001, "retMsg": "bad request"})])
    client = BybitPublicClient(Settings(database_url="postgresql://example"), fake)  # type: ignore[arg-type]

    with pytest.raises(ExchangeAPIError, match="retCode=10001"):
        await client.get_tickers("linear")


@pytest.mark.asyncio
async def test_bybit_adapter_normalizes_usdt_spot_and_linear_perpetual() -> None:
    adapter = BybitExchangeAdapter(FakeBybitClient())  # type: ignore[arg-type]

    spot = await adapter.get_spot_instruments()
    perpetual = await adapter.get_perpetual_instruments()

    assert len(spot) == 1
    assert spot[0].exchange == Exchange.BYBIT
    assert spot[0].market_type == MarketType.SPOT
    assert spot[0].quantity_step_size == Decimal("0.01")
    assert len(perpetual) == 1
    assert perpetual[0].contract_type == "PERPETUAL"
    assert perpetual[0].margin_asset == "USDT"


@pytest.mark.asyncio
async def test_bybit_adapter_current_and_history_use_fraction_units() -> None:
    adapter = BybitExchangeAdapter(FakeBybitClient())  # type: ignore[arg-type]

    current = await adapter.get_current_funding()
    history = await adapter.get_funding_history(
        "ADAUSDT",
        start=NOW - timedelta(days=1),
        end=NOW,
    )

    assert current["ADAUSDT"].last_funding_rate == Decimal("0.0001")
    assert current["ADAUSDT"].funding_interval_hours == Decimal("8")
    assert [event.funding_rate for event in history] == [Decimal("0.0001"), Decimal("-0.00005")]
    assert history[0].source == "BYBIT_API"


@pytest.mark.asyncio
async def test_bybit_adapter_normalizes_tickers_and_orderbook() -> None:
    adapter = BybitExchangeAdapter(FakeBybitClient())  # type: ignore[arg-type]

    spot_quotes = await adapter.get_best_bid_ask(MarketType.SPOT)
    futures_quotes = await adapter.get_best_bid_ask(MarketType.PERPETUAL)
    book = await adapter.get_order_book("ADAUSDT", MarketType.PERPETUAL)

    assert spot_quotes["ADAUSDT"].ask_price == Decimal("0.7001")
    assert futures_quotes["ADAUSDT"].bid_price == Decimal("0.7015")
    assert futures_quotes["ADAUSDT"].timestamp == NOW
    assert book.bids[0].price == Decimal("0.7015")
    assert book.asks[0].quantity == Decimal("1100")


def _bybit_payload(
    items: list[dict[str, object]],
    *,
    time: int | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "retCode": 0,
        "retMsg": "OK",
        "result": {"list": items, "nextPageCursor": ""},
    }
    if time is not None:
        payload["time"] = time
    return payload
