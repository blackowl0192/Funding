# Stage 4.5 - Funding Persistence & Exit Logic

Stage 4.5 adds a deterministic hold-assessment engine for the existing strategy:

```text
LONG Spot + SHORT Perpetual
```

It does not execute trades, create orders, store position lifecycle data, or manage real account
PnL. The result is a state for human review:

```text
KEEP / WATCH / EXIT_CANDIDATE
```

## Persistence

Funding persistence is measured as raw positive-event ratios, not one opaque score:

- last 3 funding events
- last 6 funding events
- last 12 funding events
- 7 day statistics
- 14 day statistics

Positive funding is favorable for the SHORT perpetual leg. Negative rates are rates strictly below
zero; exact zero is neutral and does not extend the negative streak.

## Trend

Trend is deterministic and uses:

- short mean from the configured short event window
- medium mean from the 6 event window
- long mean from 14 day statistics
- `funding_trend_tolerance_rate`

Small differences inside the tolerance are reported as `STABLE`. Otherwise the trend is
`IMPROVING` or `DETERIORATING`.

## Regime

The funding regime is derived from short-term mean, persistence, and consecutive negative events:

- `STRONG_POSITIVE`
- `POSITIVE`
- `WEAK`
- `NEGATIVE`
- `PERSISTENT_NEGATIVE`

The latest funding rate alone is never enough to determine the regime.

## Negative Streak And Duration

`consecutive_negative_events` counts only the trailing sequence of rates below zero. The negative
duration is calculated from the first timestamp in that trailing sequence to the evaluation time.
It does not assume an 8 hour funding interval.

## Hold Assessment

`KEEP` is used when funding remains positive, persistence is healthy, there is no confirmed
negative streak, and incremental hold economics are not negative.

`WATCH` is used for deteriorating but still positive funding, latest negative funding without
confirmation, weak short mean, low persistence, stale history, or insufficient history.

`EXIT_CANDIDATE` requires confirmation:

- enough consecutive negative events with negative short mean, or
- negative short mean plus deteriorating trend plus low persistence, or
- negative incremental hold value together with negative funding context.

`EXIT_CANDIDATE` is not an order instruction.

## Incremental Hold Economics

Hold value is calculated for 1, 3, and 7 days:

```text
expected_future_funding
+ expected_future_basis_effect
- expected_future_exit_costs
= incremental_hold_value
```

Entry fees are sunk cost and are not included in this decision.

The first Stage 4.5 version uses zero future basis effect because no basis forecast exists yet.

## Exit Preview

Exit preview is on-demand and uses fresh order books:

- close Spot LONG with `SELL` on bids
- close Futures SHORT with `BUY` on asks

Executable exit basis:

```text
futures_buy_vwap / spot_sell_vwap - 1
```

If position entry data is provided, the preview estimates:

- Spot PnL
- Futures short PnL
- estimated funding since entry from `funding_events`
- exit fees
- estimated close result

Funding since entry is an estimate from public funding history, not account-level realized funding.

## Cross-Exchange Source Rules

Funding source is always the futures leg:

```text
route.futures_instrument_id
```

For `BINANCE Spot -> BYBIT Perpetual`, funding persistence reads BYBIT perpetual history. Exit
preview uses Binance Spot bids and Bybit Perpetual asks. Fees are selected by:

```text
execution_broker + exchange + market_type
```

## Settings

The following settings are stored in `trading_settings`:

- `exit_negative_events_threshold`
- `exit_min_positive_persistence`
- `exit_short_window_events`
- `watch_short_mean_threshold`
- `funding_trend_tolerance_rate`

Defaults are conservative and intended for deterministic framework behavior, not optimized
parameters.

## Limitations

Stage 4.5 does not include private exchange data, Tiger account funding payments, real positions,
orders, fills, realized PnL ledger, basis forecasting, ranking, or backtesting. These remain future
stages.
