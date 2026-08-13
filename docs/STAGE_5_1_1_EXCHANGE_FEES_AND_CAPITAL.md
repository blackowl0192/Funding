# Stage 5.1.1 - Exchange Fees And Capital

## Purpose

Stage 5.1.1 simplifies user-entered fees and capital before route ranking.
The user trades through Tiger Terminal, but Tiger is only the execution layer.
The financial source of truth is the connected exchange account: Binance or Bybit.

## Fees

The user enters final effective fees manually. There is no user-facing discount.

Each exchange has four fee values:

- Spot Maker
- Spot Taker
- Futures Maker
- Futures Taker

UI inputs are percentages. For example, `0.055` means `0.055%` and is stored
internally as `0.00055`.

`discount_rate` remains in the legacy database table for compatibility, but it
is not used by active fee calculations. Schedules with non-zero legacy discount
are treated as requiring manual review until the user saves final fees. Saving
the Settings page writes `discount_rate = 0` and marks the schedule configured.

`rebate_rate` is kept in the storage model for compatibility but is not exposed
in the main Settings UI and is not mixed with discount logic.

## Capital

The user configures four independent balances:

- Binance Spot capital, USDT
- Binance Futures capital, USDT
- Bybit Spot capital, USDT
- Bybit Futures capital, USDT

Total Capital is derived:

```text
Binance Spot + Binance Futures + Bybit Spot + Bybit Futures
```

It is not entered manually.

Futures Capital means available futures margin, not futures notional.

```text
maximum futures notional before other limits = futures margin * leverage
```

Example:

```text
Bybit Futures Capital = 500 USDT
Leverage = 2x
Maximum futures notional before market/instrument limits = 1000 USDT
```

## Cross-Exchange Selection

For `BINANCE Spot -> BYBIT Perpetual`:

- capital uses Binance Spot capital and Bybit Futures capital;
- fees use Binance Spot fee and Bybit Futures fee;
- funding remains sourced from the Bybit futures venue.

Unused legs do not participate. Missing Bybit Spot fee or Binance Futures fee
does not block that route. Missing Binance Spot fee or Bybit Futures fee does.

## Used Capital

Strategy Economics keeps using actual capital consumed by the sized position:

```text
Used Capital = actual Spot quote used + actual Futures margin required
```

It does not use the entire configured account capital.

## Route Feasibility

`READY_FOR_ANALYSIS` requires:

- a configured fee schedule for the route spot leg;
- a configured fee schedule for the route futures leg;
- positive spot capital for the spot venue;
- positive futures margin for the futures venue;
- fresh route market data.

Zero capital disables execution feasibility for that leg only. It does not
remove metadata, routes, or funding analysis.
