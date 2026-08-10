# Stage 4 - Strategy Economics Engine

Stage 4 adds an expected economics engine for an already-generated `StrategyRoute`.
It does not execute trades and does not persist preview history.

## Scope

- Pure domain calculation module: `funding_terminal.domain.strategy_economics`.
- Service orchestration: `StrategyEconomicsService`.
- CLI preview: `python -m funding_terminal economics <route_id>`.
- Web route detail section: `Экономика сделки`.
- Russian localization for the web UI.

## Inputs

The economics engine consumes:

- Stage 3 executable VWAP entry prices from order books.
- Stage 3.5 hedge sizing result, including spot quantity, futures quantity, notional, fees, and used capital.
- Stage 2/2.5 funding statistics for the futures venue and futures instrument.
- Stage 2.5 exchange fee schedules for estimated exit fees.
- Runtime settings:
  - `adverse_basis_change_rate`, default `0.005` = 0.5%.
  - `marginal_net_return_rate`, default `0.001` = 0.1%.

Funding source is always the route futures exchange/instrument.

## Scenarios

Holding periods:

```text
1, 3, 7, 14, 30 days plus custom
```

Funding scenarios:

- `BASE`: 14 day mean funding rate.
- `CONSERVATIVE`: `min(14d mean, 14d median)`, preserving negative values.

Basis scenarios:

- `CONVERGENCE`: exit basis is `0`.
- `UNCHANGED`: exit basis equals entry basis.
- `ADVERSE`: exit basis equals `entry_basis + adverse_basis_change_rate`.

## Formulas

Expected events:

```text
expected_events = holding_days * estimated_events_per_day
```

Funding income:

```text
funding_income = actual_futures_notional * funding_rate_per_event * expected_events
```

Basis PnL uses a two-leg price model:

```text
S1 = S0 * (1 + exit_spot_move_rate)
F1 = S1 * (1 + exit_basis)
spot_pnl = spot_quantity * (S1 - S0)
futures_short_pnl = futures_quantity * (F0 - F1)
basis_pnl = spot_pnl + futures_short_pnl
```

Entry basis is not treated as automatic profit. It becomes PnL only through an exit basis scenario.

Fees:

```text
entry_fees = stage_3_5_spot_entry_fee + estimated_futures_entry_fee
exit_fees = spot_entry_notional * spot_exit_fee_rate
          + futures_entry_notional * futures_exit_fee_rate
total_fees = entry_fees + exit_fees
```

Expected net result:

```text
expected_net_result = funding_income + basis_pnl - total_fees
```

Break-even days:

```text
break_even_days = total_round_trip_fees / expected_daily_funding_income
```

If expected daily funding income is zero or negative, break-even days is unavailable.

Returns:

```text
return_on_used_capital = expected_net_result / used_capital
return_on_total_capital = expected_net_result / total_available_capital
funding_yield_rate = funding_income / used_capital
fee_drag_rate = total_fees / used_capital
basis_contribution_rate = basis_pnl / used_capital
```

Used capital is:

```text
spot_quote_used + futures_margin_required
```

It is not futures notional.

## Status

- `POSITIVE`: return on used capital is at least `marginal_net_return_rate`.
- `MARGINAL`: return is between negative and positive marginal thresholds.
- `NEGATIVE`: return on used capital is below `-marginal_net_return_rate`.
- `UNAVAILABLE`: missing capital denominator or insufficient funding history.

## Example

Input:

```text
spot_entry_price = 100 USDT
futures_entry_price = 101 USDT
spot_quantity = 20 base
futures_quantity = 20 base
futures_notional = 2020 USDT
funding_rate_per_event = 0.01%
events_per_day = 3
holding_days = 7
entry_basis = 1.0%
exit_basis scenario = CONVERGENCE
entry_fees = 3.01 USDT
exit_fees = 3.01 USDT
```

Intermediate values:

```text
expected_events = 7 * 3 = 21 events
funding_income = 2020 * 0.0001 * 21 = 4.242 USDT
S1 = 100
F1 = 100 * (1 + 0) = 100
spot_pnl = 20 * (100 - 100) = 0 USDT
futures_short_pnl = 20 * (101 - 100) = 20 USDT
basis_pnl = 20 USDT
total_fees = 6.02 USDT
```

Final:

```text
expected_net_result = 4.242 + 20 - 6.02 = 18.222 USDT
```

## No Double Counting

Stage 3 VWAP already includes spread and slippage in entry prices. Stage 4 does not subtract
spread or slippage again. Tests cover this explicitly.

## Non-Goals

- No execution.
- No order placement.
- No private exchange or broker API.
- No persistent preview history.
- No portfolio-level optimizer.
- No Stage 5 route ranking.
