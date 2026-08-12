# Stage 5.1 - Automatic Universe Discovery

Stage 5.1 removes the need to maintain the main candidate coin list manually. The user opens
`Monety` in the web UI and clicks `Obnovit kandidatov`; the refresh orchestrator syncs exchange
metadata, builds the canonical USDT asset universe, generates available Spot -> Perpetual routes,
syncs realized funding, evaluates candidate eligibility, and persists the current candidate state.

## Pipeline

`FundingCandidateDiscoveryService` is orchestration-only:

1. Sync Binance and Bybit spot/perpetual metadata through existing exchange adapters.
2. Build canonical assets from active USDT spot or active USDT-margined perpetual instruments.
3. Upsert canonical assets into `symbols`.
4. Reuse `RouteGenerationService` to build all active USDT Spot -> USDT Perpetual routes.
5. Mark canonical assets route-eligible only when at least one route exists.
6. Reuse `MultiExchangeFundingSyncService` to sync current funding and realized funding history.
7. Reuse `FundingReportService` statistics for the selected candidate window.
8. Evaluate per-futures-venue eligibility.
9. Persist per-venue current evaluations and one current candidate row per asset.

The refresh never clears `funding_candidates` before evaluation. If the pipeline fails before
candidate UPSERT, the previous candidate state remains available and the refresh run is marked
`FAILED`.

## Route Availability

An asset does not need to exist on both exchanges. It is technically available if at least one route
exists:

- Binance Spot -> Binance Perpetual
- Binance Spot -> Bybit Perpetual
- Bybit Spot -> Binance Perpetual
- Bybit Spot -> Bybit Perpetual

The strategy remains USDT-only. Non-USDT quote assets, USDC/FDUSD pairs, inverse contracts, and
coin-margined futures are not included.

## Funding Source

Funding is always attached to the futures venue and futures instrument. For example,
`BINANCE Spot -> BYBIT Perpetual` uses Bybit funding history/current funding.

Candidate ranking uses realized funding history plus current funding as context. It does not use
promised/current snapshots to calculate 14d mean, median, positive ratio, or stability.

## Settings

New `trading_settings` fields:

- `candidate_history_days` default `14`
- `candidate_min_mean_funding_rate` default `0`
- `candidate_min_median_funding_rate` default `0`
- `candidate_min_positive_ratio` default `0.70`
- `candidate_min_stability_score` default `60`
- `candidate_min_funding_events` default `30`
- `candidate_allow_current_negative` default `TRUE`
- `candidate_max_current_negative_rate` default `-0.0001`
- `candidate_require_good_data_quality` default `TRUE`
- `candidate_bootstrap_history_days` default `30`

Web percent inputs are explicit percent units: `0.03` means `0.03%`, stored internally as
`Decimal("0.0003")`.

## Eligibility

Eligibility is evaluated separately per futures venue. A venue is rejected with an explainable
reason when:

- realized event count is below the configured minimum;
- required data quality is not `GOOD`;
- mean funding is not above the configured minimum;
- median funding is not above the configured minimum;
- positive ratio is below the configured minimum;
- stability score is below the configured minimum;
- current funding is below the configured negative threshold.

If at least one futures venue is eligible, the asset candidate passes. The best futures venue is the
eligible venue with the highest funding score.

## Candidate Statuses

- `DISCOVERED`: internal discovery state.
- `REJECTED`: no route or no eligible futures venue.
- `FUNDING_ELIGIBLE`: funding history is interesting enough for later analysis.
- `READY_FOR_ANALYSIS`: funding is eligible and at least one route has planning prerequisites
  configured for Stage 5.2 analysis.
- `DATA_UNAVAILABLE`: per-venue data was unavailable.

Rejected assets remain in metadata tables and are hidden from the main UI by default.

## Score

Funding Candidate Score is not a trade score. It only ranks funding quality and does not include
basis, spread, slippage, liquidity, sizing, fees, or strategy economics.

Score range: `0..100`.

Formula:

```text
stability_component = clamp(stability_score, 0, 100)
positive_ratio_component = clamp(positive_ratio * 100, 0, 100)
historical_rate = max(0, mean_rate * 0.4 + median_rate * 0.6)
funding_strength_component = clamp(historical_rate / 0.0003 * 100, 0, 100)
trend_component = IMPROVING 100, STABLE 70, DETERIORATING 20, UNKNOWN 40
total = 0.40 * stability
      + 0.30 * positive_ratio
      + 0.20 * funding_strength
      + 0.10 * trend
```

Current funding is not part of the score, so a single current funding spike cannot dominate rank.
Current funding is only a safety filter.

## Reliability

Reliability is separate from score:

- `HIGH`: data quality is `GOOD` and event count is at least twice the configured minimum.
- `MEDIUM`: event count meets the minimum and data quality is `GOOD` or `PARTIAL`.
- `LOW`: all other cases.

Stage 5.1 does not penalize candidates for short promised-vs-realized observer history.

## UI And CLI

Web `Monety` now defaults to eligible/ready candidates and provides sorting by score, current
funding, 14d mean, positive ratio, stability, and asset symbol. Manual import remains available as a
secondary workflow.

CLI commands:

```text
python -m funding_terminal refresh-candidates
python -m funding_terminal candidates
python -m funding_terminal candidates --show-rejected
python -m funding_terminal candidate-status
```

## Stage 5.1 Boundary

Stage 5.1 does not fetch order books for the whole universe, does not rank individual routes by
VWAP/basis/slippage, does not run strategy economics ranking, and does not place orders. Those are
Stage 5.2 and later execution-stage responsibilities.
