# Stage 3 - Market Microstructure

Stage 3 adds executable market-data context for existing `StrategyRoute` rows without adding
net PnL, sizing, recommendations, or order execution.

## Scope

- Batch top-of-book sync for Binance and Bybit spot/perpetual USDT instruments.
- Latest quote persistence in `market_quotes`.
- Latest route-level market snapshot persistence in `route_market_snapshots`.
- On-demand order book analysis for one route.
- `/routes` market columns and `/routes/{route_id}` execution preview.
- CLI commands: `sync-market`, `market-status`, `route-market`, `analyze-route`.

## Public Endpoints

- Binance Spot top-of-book: `GET /api/v3/ticker/bookTicker`.
- Binance Spot order book: `GET /api/v3/depth`.
- Binance USD-M Futures top-of-book: `GET /fapi/v1/ticker/bookTicker`.
- Binance USD-M Futures order book: `GET /fapi/v1/depth`.
- Bybit V5 top-of-book: `GET /v5/market/tickers` with `category=spot|linear`.
- Bybit V5 order book: `GET /v5/market/orderbook` with `category=spot|linear`.

Adapters only fetch, validate, and normalize exchange payloads. Domain services calculate all
spread, basis, VWAP, slippage, depth, and freshness metrics.

## Formulas

Spread:

```text
mid = (bid + ask) / 2
spread_rate = (ask - bid) / mid
```

Entry basis for LONG Spot plus SHORT Perpetual:

```text
spot_entry_price = spot ask
futures_entry_price = futures bid
entry_basis_rate = futures_entry_price / spot_entry_price - 1
```

Spot BUY VWAP consumes asks from lowest price upward until the quote budget is used. Futures SHORT
VWAP consumes bids from highest price downward until the requested base quantity is filled.

Slippage:

```text
spot_buy_slippage = spot_buy_vwap / best_ask - 1
futures_sell_slippage = best_bid / futures_sell_vwap - 1
```

Depth buckets store quote notional within 0.10%, 0.25%, and 0.50% from best executable price.

Freshness:

```text
age_seconds = captured_at - quote.received_at
FRESH if age_seconds <= MARKET_DATA_STALE_SECONDS
STALE if older
INVALID if quote is missing or bid/ask is invalid
```

## Non-Goals

- Fees deducted from execution preview.
- Final hedge sizing, hedge ratio, lot rounding, or margin checks.
- Capital allocation optimization.
- Liquidation or risk engine.
- Net PnL, ROI, break-even, Opportunity Score, or trade recommendation.
