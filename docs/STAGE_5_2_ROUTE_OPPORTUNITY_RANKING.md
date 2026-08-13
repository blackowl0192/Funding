# Stage 5.2 Route Opportunity Ranking

Stage 5.2 answers a route-level question:

```text
Which concrete Spot -> Perpetual route is currently the best analytical candidate
for LONG Spot + SHORT Perpetual?
```

It does not place orders, allocate a portfolio, read private balances, or call private APIs.

## Pipeline

`OpportunityRankingService.refresh()` runs the current-state pipeline:

```text
TOP N Stage 5.1 funding candidates
-> all eligible futures venues for those assets
-> eligible strategy routes for those futures venues
-> cheap local pre-filter
-> bulk top-of-book refresh
-> route freshness check
-> on-demand order books
-> Stage 3.5 hedge sizing
-> Stage 4 economics
-> Opportunity Score
-> UPSERT route_opportunities
```

The default input is `OPPORTUNITY_INPUT_CANDIDATES_LIMIT=30`, so the ranking engine does not scan
the whole funding universe with order books. The controlled first smoke should use
`--candidate-limit 10`.

## Cheap Pre-Filter

Before any order book request, a route must pass:

- active route and active instruments;
- futures venue is eligible in Stage 5.1 venue evaluation;
- funding data quality is not `INSUFFICIENT` or `STALE`;
- required fee schedules exist for `execution_broker + exchange + market_type`;
- required Spot capital is configured for the Spot venue;
- required Futures margin and leverage are configured for the Futures venue.

Only the legs actually used by the route are checked. For `BINANCE Spot -> BYBIT Perpetual`, missing
Binance futures settings or Bybit spot settings do not block the route.

## Fresh Market Requirement

Stage 5.2 refreshes public top-of-book quotes through the existing Stage 3 market workflow before
ranking. A route is analyzed only if its route snapshot is `FRESH` against current UTC time.

Saved opportunity results have their own freshness limit:

```text
OPPORTUNITY_STALE_SECONDS=300
```

Stale rows are kept in `route_opportunities` but are not returned by `top_current()`.

## Order Books And Sizing

Order books are fetched only after cheap filters and freshness pass.

- Spot entry uses asks because the strategy buys Spot.
- Futures entry uses bids because the strategy opens a short Perpetual.
- Raw order books are not stored.
- Stage 3.5 `HedgeSizingService` is reused for VWAP, slippage, venue capital, leverage,
  quantity steps, minimum notional, and hedge mismatch.
- Critical sizing statuses produce `UNAVAILABLE` opportunity results instead of an economic score.

## Economics Scenario

The ranking base case reuses Stage 4 Strategy Economics:

```text
Funding scenario: BASE
Basis scenario: UNCHANGED
Holding period: OPPORTUNITY_HOLDING_DAYS, default 7 days
```

Convergence is not used as the default ranking assumption. It remains a separate scenario for route
detail checks.

Stage 5.2 does not duplicate funding, fee, basis, used capital, break-even, or slippage formulas.
It reads the selected Stage 4 economics result produced from the same Stage 3.5 sizing result.

## Opportunity Score

The score is deterministic, explainable, and bounded to `0..100`:

```text
score =
  35% Net Economics
+ 25% Funding Quality
+ 15% Execution Quality
+ 15% Liquidity / Slippage
+ 10% Hedge Quality
```

Components:

- Net Economics uses `return_on_used_capital`, capped by `OPPORTUNITY_NET_RETURN_SCORE_CAP`.
- Funding Quality reuses the Stage 5.1 venue `funding_score`.
- Execution Quality penalizes absolute executable basis. Positive basis is not treated as guaranteed
  profit.
- Liquidity penalizes Spot slippage plus Futures slippage. Slippage is not subtracted from net result
  again because VWAP already includes it.
- Hedge Quality penalizes `delta_mismatch_rate`.

If base/unchanged net result is non-positive, status becomes `NEGATIVE` and score is capped at 35.
If break-even exceeds `OPPORTUNITY_MAX_BREAK_EVEN_DAYS`, the net component is reduced and the reason
code `BREAK_EVEN_ABOVE_LIMIT` is stored.

Status thresholds are configurable:

- `STRONG >= OPPORTUNITY_STRONG_SCORE_THRESHOLD`, default 80
- `GOOD >= OPPORTUNITY_GOOD_SCORE_THRESHOLD`, default 65
- `MARGINAL >= OPPORTUNITY_MARGINAL_SCORE_THRESHOLD`, default 45
- `NEGATIVE` for non-positive economics
- `UNAVAILABLE` for blocked route/sizing/economics

## Storage

`route_opportunities` stores the latest compact current state by `route_id` using UPSERT. It is not a
high-frequency history table.

`opportunity_refresh_runs` stores one compact run summary:

- started/completed time;
- status;
- candidate limit and holding days;
- candidates scanned;
- routes considered, pre-filtered, analyzed;
- positive, negative, unavailable counts;
- error count, errors, duration.

Partial runs preserve previously saved opportunity rows for routes that were not successfully
recomputed.

## CLI

```text
python -m funding_terminal refresh-opportunities --candidate-limit 30 --holding-days 7
python -m funding_terminal opportunities --limit 50 --status GOOD --spot-exchange BINANCE
python -m funding_terminal status
```

## Web UI

- `/routes` shows saved Stage 5.2 opportunity results sorted by Opportunity Score by default.
- `/routes` has manual `Обновить возможности`.
- `/routes/{route_id}` shows an `Оценка сделки` summary card.
- Dashboard shows top 5 fresh saved opportunities.

The UI states that Opportunity Score is an analytical rating and not a command to open a trade.

## Limitations

- No private exchange or Tiger API is used.
- No real balances, positions, fills, order placement, or portfolio allocation are included.
- Observer promised/realized history remains informational and is not heavily weighted in score.
- Opportunity rows can become stale quickly and must be refreshed before manual entry decisions.
