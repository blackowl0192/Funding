# Stage 3.5 - Hedge & Capital Allocation Engine

Stage 3.5 calculates the maximum practical delta-neutral planning size for one existing
`StrategyRoute`. It does not trade and does not calculate net PnL, ROI, liquidation, or opportunity
scores.

## Spot Budget

Spot sizing uses venue-specific capital only:

```text
spot_budget_available = min(manual_budget, spot_budget_limit, spot_exchange_available_capital)
```

For same-exchange routes, reserve is kept on the shared venue and the later futures margin check
prevents double-spending.

## Futures Margin And Notional

Futures margin is separate from futures notional:

```text
futures_margin_available = min(futures_margin_budget_limit, available_capital - reserve)
max_futures_notional = futures_margin_available * leverage
required_margin = actual_futures_notional / leverage
```

The engine does not automatically open `max_futures_notional`; it sizes futures quantity to hedge
the net spot base quantity.

## Fee Deduction

Spot fee supports two semantics:

```text
BASE:
gross_base = quote_spent / spot_vwap
spot_fee_base = gross_base * effective_fee_rate
net_base = gross_base - spot_fee_base

QUOTE:
trade_quote + trade_quote * effective_fee_rate <= spot_budget_available
trade_quote = spot_budget_available / (1 + effective_fee_rate)
net_base = gross_base
```

The hedge target is always the net spot base quantity.

## Quantity Rounding

Spot quantity is floored to `quantity_step_size` so the budget is not exceeded. Futures candidates
use floor and ceil around the net spot target, then choose the quantity with the smallest absolute
base mismatch when margin and instrument filters allow it.

## Hedge Mismatch

```text
hedge_ratio = futures_base_quantity / net_spot_base_quantity
delta_base = net_spot_base_quantity - futures_base_quantity
delta_notional = delta_base * reference_spot_price
delta_mismatch_rate = abs(delta_base) / net_spot_base_quantity
```

Default threshold is `MAX_HEDGE_MISMATCH_RATE=0.001`.

## Same/Cross Exchange Capital

Cross-exchange routes isolate venue capital. Unused spot venue capital is not used to increase
futures margin capacity on another exchange.

Same-exchange routes use one venue balance but keep spot allocation, futures margin allocation, and
reserve separate:

```text
spot_used + futures_margin_required + reserve <= available_capital
```

## Limitations

- No maintenance margin or liquidation calculations.
- No lot-size price impact beyond visible public order book.
- No fee-adjusted net PnL or round-trip economics.
- No recommendation or ranking.
