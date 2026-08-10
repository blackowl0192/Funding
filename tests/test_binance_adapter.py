from __future__ import annotations

from decimal import Decimal

import pytest

from funding_terminal.domain.enums import Exchange, MarketType
from funding_terminal.exchange.binance.adapter import BinanceExchangeAdapter


class FakeBinanceClient:
    async def get_spot_exchange_info(self):
        return {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "status": "TRADING",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "isSpotTradingAllowed": True,
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.00001", "minQty": "0.0001"},
                        {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
                    ],
                }
            ]
        }

    async def get_futures_exchange_info(self):
        return {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "status": "TRADING",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "MIN_NOTIONAL", "notional": "100"},
                    ],
                }
            ]
        }

    async def check_spot(self) -> bool:
        return True

    async def check_futures(self) -> bool:
        return True

    async def get_spot_book_ticker(self, symbol=None):  # noqa: ANN001
        return [
            {
                "symbol": "BTCUSDT",
                "bidPrice": "64999.90",
                "bidQty": "0.5",
                "askPrice": "65000.00",
                "askQty": "0.4",
            }
        ]

    async def get_futures_book_ticker(self, symbol=None):  # noqa: ANN001
        return [
            {
                "symbol": "BTCUSDT",
                "bidPrice": "65010.00",
                "bidQty": "1.2",
                "askPrice": "65010.10",
                "askQty": "1.1",
                "time": "1786104000000",
            }
        ]

    async def get_spot_depth(self, symbol: str, *, limit: int = 100):
        assert symbol == "BTCUSDT"
        assert limit == 100
        return {
            "lastUpdateId": 1,
            "bids": [["64999.90", "0.5"]],
            "asks": [["65000.00", "0.4"], ["65000.10", "0.6"]],
        }

    async def get_futures_depth(self, symbol: str, *, limit: int = 100):
        assert symbol == "BTCUSDT"
        return {
            "lastUpdateId": 2,
            "E": 1786104000000,
            "bids": [["65010.00", "1.2"]],
            "asks": [["65010.10", "1.1"]],
        }

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_binance_adapter_normalizes_spot_and_perpetual_filters() -> None:
    adapter = BinanceExchangeAdapter(FakeBinanceClient())  # type: ignore[arg-type]

    spot = await adapter.get_spot_instruments()
    perpetual = await adapter.get_perpetual_instruments()

    assert spot[0].exchange == Exchange.BINANCE
    assert spot[0].market_type == MarketType.SPOT
    assert spot[0].price_tick_size == Decimal("0.01")
    assert spot[0].minimum_notional == Decimal("5")
    assert perpetual[0].market_type == MarketType.PERPETUAL
    assert perpetual[0].margin_asset == "USDT"
    assert perpetual[0].minimum_notional == Decimal("100")


@pytest.mark.asyncio
async def test_binance_adapter_normalizes_book_ticker_and_depth() -> None:
    adapter = BinanceExchangeAdapter(FakeBinanceClient())  # type: ignore[arg-type]

    spot_quotes = await adapter.get_best_bid_ask(MarketType.SPOT)
    futures_quotes = await adapter.get_best_bid_ask(MarketType.PERPETUAL)
    spot_book = await adapter.get_order_book("BTCUSDT", MarketType.SPOT)
    futures_book = await adapter.get_order_book("BTCUSDT", MarketType.PERPETUAL)

    assert spot_quotes["BTCUSDT"].ask_price == Decimal("65000.00")
    assert spot_quotes["BTCUSDT"].ask_quantity == Decimal("0.4")
    assert futures_quotes["BTCUSDT"].bid_price == Decimal("65010.00")
    assert futures_quotes["BTCUSDT"].timestamp is not None
    assert spot_book.asks[1].price == Decimal("65000.10")
    assert futures_book.bids[0].quantity == Decimal("1.2")
