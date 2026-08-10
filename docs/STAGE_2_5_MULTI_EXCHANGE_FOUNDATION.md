# Stage 2.5 Multi-Exchange Foundation

Stage 2.5 moves the terminal from Binance-only market data toward a multi-exchange foundation for
the same strategy shape:

```text
LONG Spot + SHORT USDT-margined Perpetual
```

The supported underlying exchanges are `BINANCE` and `BYBIT`. `TIGER` is modeled only as the
execution broker/terminal. There is no Tiger API integration, no private exchange API, and no
orders in this stage.

## Domain

New enums:

- `Exchange`: `BINANCE`, `BYBIT`
- `MarketType`: `SPOT`, `PERPETUAL`
- `ExecutionBroker`: `TIGER`
- `QuoteAsset`: `USDT`
- `InstrumentStatus`: `TRADING`, `INACTIVE`, `UNKNOWN`
- `RouteStatus`: `ACTIVE`, `INACTIVE`, `UNSUPPORTED`

`symbols` remains the canonical asset universe. Stage 2.5 adds `symbols.quote_asset` and keeps old
`spot_symbol` and `futures_symbol` fields as deprecated Binance-era metadata. The normalized source
for tradable venue instruments is now `exchange_instruments`.

`StrategyRoute` is the central route entity:

```text
base_asset
quote_asset
spot_exchange
spot_symbol
futures_exchange
futures_symbol
execution_broker
route_status
route_eligible
```

Funding source is always the futures exchange in the route.

## Database

Migration `004_multi_exchange_foundation.sql` adds:

- `exchanges`: enabled exchange registry, seeded with Binance and Bybit.
- `exchange_instruments`: normalized spot/perpetual instruments per exchange.
- `strategy_routes`: generated spot/perpetual route combinations via `TIGER`.
- `exchange_fee_schedules`: broker + exchange + market-type base fees and discounts.
- `exchange_capital_allocations`: per-exchange USDT capital allocation source of truth.

It also makes funding tables exchange/instrument aware:

- `funding_events.exchange_id`
- `funding_events.futures_instrument_id`
- `funding_current.id`
- `funding_current.exchange_id`
- `funding_current.futures_instrument_id`
- `funding_statistics.exchange_id`
- `funding_statistics.futures_instrument_id`
- `funding_sync_state.id`
- `funding_sync_state.exchange_id`
- `funding_sync_state.futures_instrument_id`

Existing Binance funding rows are backfilled to Binance perpetual instruments and `BINANCE_API`
source. Event history is preserved and idempotency moves to per-instrument keys:

```text
funding_events: futures_instrument_id + funding_time
funding_current: futures_instrument_id
funding_statistics: futures_instrument_id + window_days
funding_sync_state: futures_instrument_id
```

Legacy partial indexes remain only for rows without `futures_instrument_id`.

## Exchange Abstraction

The adapter interface lives under `src/funding_terminal/exchange/base/`:

- `get_spot_instruments()`
- `get_perpetual_instruments()`
- `get_funding_history(symbol, start, end)`
- `get_current_funding()`
- `get_funding_interval_info()`
- `health_check()`

`ExchangeAdapterRegistry` maps `Exchange` to adapter instances. Services depend on this mapping
instead of branching on exchange names.

## Bybit Public API

The Bybit adapter uses public V5 REST endpoints only:

- `GET /v5/market/instruments-info`
- `GET /v5/market/tickers`
- `GET /v5/market/funding/history`
- `GET /v5/market/time`

Official docs:

- https://bybit-exchange.github.io/docs/v5/market/instrument
- https://bybit-exchange.github.io/docs/v5/market/tickers
- https://bybit-exchange.github.io/docs/v5/market/history-fund-rate

Only Spot USDT and Linear USDT perpetual instruments are normalized. Inverse, option, USDC,
delivery, and non-USDT instruments are filtered out.

`retCode != 0` is treated as an API error even when HTTP status is 200. Linear instrument metadata
uses cursor pagination. Funding history uses the V5 history endpoint with a 200-row limit and
backward paging through `endTime`, guarded against non-advancing timestamps.

## Route Generation

`RouteGenerationService` is pure domain/service logic:

```text
active USDT spot instruments x active USDT perpetual instruments
```

For an asset available on both Binance and Bybit spot and both Binance and Bybit perpetuals, it
generates four routes:

```text
BINANCE spot -> BINANCE perpetual
BINANCE spot -> BYBIT perpetual
BYBIT spot -> BINANCE perpetual
BYBIT spot -> BYBIT perpetual
```

All generated Stage 2.5 routes use `ExecutionBroker.TIGER`.

## Fees And Capital

Fee identity is:

```text
execution_broker + exchange + market_type
```

Stored values are base maker/taker fees, discount rate, nullable rebate rate, and
`fee_review_required`. Effective fees are derived:

```text
effective_fee = base_fee * (1 - discount_rate)
```

Bybit/Tiger fee rows are initialized with zero values and `fee_review_required = TRUE`; the system
does not invent Tiger fee truth.

Capital allocation is per exchange. Binance is seeded from the existing Stage 2 trading settings.
Bybit is seeded with zero available capital and is editable in later stages.

## CLI

New commands and options:

```powershell
python -m funding_terminal sync-instruments --all
python -m funding_terminal sync-instruments --exchange BINANCE --exchange BYBIT
python -m funding_terminal routes --symbol ADA --spot-exchange BINANCE --futures-exchange BYBIT
python -m funding_terminal sync-funding --all-exchanges --symbols BTC,ETH,ADA,SOL --days 30
python -m funding_terminal sync-funding --exchange BYBIT --symbols ADA --days 30
python -m funding_terminal funding-report --exchange BYBIT --window 14
python -m funding_terminal funding-status --exchange BINANCE
python -m funding_terminal check-bybit
```

`sync-funding` without exchange flags keeps the old default and syncs Binance only.

## Web

Updated routes:

- `/`: dashboard includes enabled exchanges, active instruments, eligible routes, Binance/Bybit
  funding instrument counts, and broker `TIGER`.
- `/health`: includes `database`, `binance_spot`, `binance_futures`, `bybit`, and `tiger`.
- `/funding`: per-exchange funding instrument rows with optional exchange filter.
- `/funding/{base_asset}?exchange=BYBIT`: exchange-specific funding detail, availability, and
  possible routes.
- `/routes`: availability matrix and eligible strategy routes.

Funding pages show funding-rate estimates. Route-level monetary estimates remain unavailable until
later sizing/economics stages.

## Non-Goals

Still intentionally not implemented:

- Stage 3 microstructure, spread, order book, liquidity, slippage.
- Stage 3.5 sizing and hedge quantities.
- Stage 4 net economics.
- Tiger API integration.
- Private exchange APIs, API keys, orders, paper trading, liquidation checks.
- Scheduler/background collector.
