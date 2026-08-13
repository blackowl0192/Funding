# Architecture Roadmap

## Current Baseline

Stage 1 created the local FastAPI/PostgreSQL terminal, import workflow, Binance metadata mapping,
capital model, fee model, runtime scripts, and local status checks.

Stage 2 added realized funding analytics for Binance USD-M perpetuals:

- funding history
- current/last funding
- 7/14/30 day statistics
- stability score
- funding report and funding detail pages

Stage 2.5 added the multi-exchange foundation without changing the strategy or adding execution.

Stage 3 adds market microstructure for active routes: latest top-of-book quotes, route-level
spread/basis snapshots, and on-demand order book VWAP/slippage previews.

Stage 3.5 adds route-level hedge sizing: venue-isolated capital checks, spot fee deduction
semantics, quantity rounding, futures margin capacity, and hedge mismatch reporting.

Stage 4 adds expected strategy economics for a sized route: funding income scenarios, basis exit
scenarios, entry/exit fee drag, break-even days, returns on used and total capital, and Russian
web UI localization.

Stage 4.5 adds funding persistence and position exit review logic: multi-window funding health,
negative streak duration, deterministic hold status, incremental hold economics, on-demand exit
preview, and Russian route/settings UI.

Stage 4.6 adds pre-ranking reliability fixes and promised-vs-realized funding observations:
read-time market freshness, review-required fee safety, availability vs planning feasibility,
settings-sourced execution mode, and one compact observation row per futures settlement.

Stage 5.1 adds automatic universe discovery and funding candidate ranking: Binance/Bybit metadata
sync, canonical USDT asset discovery, route availability reuse, incremental realized funding sync,
per-futures-venue eligibility, explainable Funding Candidate Score, reliability labels, and a
Russian `Monety` workflow where rejected assets are hidden by default.

Stage 5.1.1 simplifies user financial settings: final effective maker/taker fees are entered per
Binance/Bybit Spot/Futures account, discount is removed from active calculations, capital is split
into four independent spot/futures balances, total capital is derived, and route readiness checks
only the legs actually used by the route.

Stage 5.1.2 cleans up daily operational UX before route ranking: manual import is removed from the
web workflow, long tables use 50-row server-side pagination, display-only Decimal formatting is
centralized, availability matrix remains backend-only, and route lists use a clearly labeled
preliminary priority instead of fake profitability.

Stage 5.2 adds route-level opportunity ranking: TOP-N funding candidates feed all eligible
Spot -> Perpetual routes, cheap local route filters run before order books, fresh market data is
required, Stage 3.5 sizing and Stage 4 base/unchanged economics are reused, current opportunity
results are stored with UPSERT, and the routes/dashboard/detail UI shows an analytical Opportunity
Score instead of a trade command.

## Stage 2.5 Architecture

Primary boundaries:

- `domain`: shared enums and immutable data models.
- `exchange/base`: normalized adapter protocol and exchange-neutral market data models.
- `exchange/binance`: Binance public adapter.
- `exchange/bybit`: Bybit public V5 adapter.
- `exchange/registry.py`: exchange adapter lookup.
- `repositories/exchange_repository.py`: normalized instruments, routes, fees, capital allocation.
- `services/exchange_service.py`: instrument sync and route generation.
- `services/funding_service.py`: funding sync remains reusable; adapter-backed sync is routed by
  exchange through `MultiExchangeFundingSyncService`.

`symbols` remains the user-controlled canonical asset universe. `exchange_instruments` is the
venue-level source for actual spot/perpetual instrument availability.

## Source-Of-Truth Decisions

Exchange instruments:

```text
exchange_instruments
```

Funding history and current funding:

```text
funding_events / funding_current keyed by futures_instrument_id
```

Route eligibility:

```text
strategy_routes generated from active USDT spot x active USDT perpetual
```

Fees:

```text
exchange_fee_schedules maker/taker final user-entered fees per execution broker,
exchange, and market type; legacy discount is deprecated and inactive
```

Capital:

```text
exchange_capital_allocations spot_budget_limit and futures_margin_budget_limit per exchange
```

`TIGER` is a broker identity only. It is not a health dependency and has no API client.
The user configures Binance and Bybit exchange-account fees/capital manually; Tiger remains the
execution terminal identity, not a market venue or balance source.

## Stage 3 Architecture

Primary additions:

- `domain.market`: spread, basis, freshness, depth, VWAP, and slippage calculations.
- `market_quotes`: latest top-of-book per exchange instrument.
- `route_market_snapshots`: latest spot/futures spread and entry basis per strategy route.
- `services.market_service`: batch quote sync, route snapshot rebuild, and on-demand order book
  analysis.
- `/routes/{route_id}`: route-level execution preview without sizing or recommendation.

## Next Stages

Stage 4, Stage 4.5, and Stage 4.6 are complete as planning, hold-review, and reliability
foundation engines. They intentionally remain preview engines, not execution engines or optimizers.

Portfolio-level selection should use Stage 5.2 route opportunity results and remain separate from
route-level ranking.

Execution stages should remain separate:

- private exchange keys
- broker/Tiger integration
- paper trading
- live orders
- risk controls
