# Stage 4.6 - Reliability and Funding Observer

Stage 4.6 is a reliability-only stage. It does not add ranking, portfolio selection, execution,
private APIs, or new strategy formulas.

## Reliability Fixes

Market freshness is recalculated at read time. A stored route snapshot can still contain the
historical enum `FRESH`, but the repository now compares `captured_at` and stored quote ages against
the current UTC time. If the current age exceeds `MARKET_DATA_STALE_SECONDS`, CLI and Web views show
`STALE`.

Russian Web UI text is kept as UTF-8. Regression tests assert key Russian labels render as normal
Unicode text.

Bybit fee schedules seeded with zero fees remain `fee_review_required = TRUE`. Strategy Economics
treats any required fee review as `UNAVAILABLE` with `FEE_SCHEDULE_REVIEW_REQUIRED`; zero fee is not
used as a real execution cost until the user confirms the schedule in Settings.

Routes now separate discovery availability from planning feasibility:

- `route_eligible` means the spot/perpetual instrument pair exists and is active.
- `planning_feasibility_status` checks fee configuration, exchange capital allocation, and current
  market freshness before showing `READY_FOR_ANALYSIS`.

Execution mode is sourced from trading settings when not explicitly provided. The conservative
default is `TAKER`; manual `MAKER` remains available.

## Funding Promised vs Realized Observer

The new table is `funding_settlement_observations`.

Key:

```text
futures_instrument_id + funding_time
```

Storage model:

- one row per futures instrument per settlement;
- no raw API payloads;
- no minute/hour snapshots;
- no mark/index price history in this table.

Fields:

- `promised_funding_rate`
- `promised_observed_at`
- `realized_funding_rate`
- `realized_observed_at`
- `promised_status`: `PENDING`, `CAPTURED`, `MISSED`
- `realized_status`: `PENDING`, `CONFIRMED`, `NOT_FOUND`, `FAILED`

Promised funding is a UI name. Technically it is the current/predicted funding rate returned by the
public exchange API before settlement:

- Binance: existing current funding adapter data, including `nextFundingTime`.
- Bybit: V5 tickers, `GET /v5/market/tickers?category=linear`, using `fundingRate` and
  `nextFundingTime`.

The capture window is controlled by `PROMISED_FUNDING_CAPTURE_MINUTES_BEFORE`, default `5`. For a
16:00 UTC settlement, capture is attempted only during:

```text
15:55 <= observed_at < 16:00
```

After a successful capture, promised funding is immutable. If the app was not running in the window,
the row becomes `MISSED` and `promised_funding_rate` remains `NULL`.

Realized funding is confirmed after `funding_time` using the official funding history endpoint of
the futures venue:

- Binance funding history through the existing Binance adapter.
- Bybit `GET /v5/market/funding/history` through the existing Bybit adapter.

Funding venue is always the futures exchange. For a Binance Spot -> Bybit Perp route, the observer
uses Bybit funding data.

Metrics are calculated on demand:

```text
funding_difference = realized_funding_rate - promised_funding_rate
absolute_difference = abs(realized_funding_rate - promised_funding_rate)
```

DB values are decimal rates:

```text
0.00052 = 0.0520%
0.00047 = 0.0470%
difference -0.00005 = -0.0050%
```

## CLI

Status:

```text
python -m funding_terminal funding-observer-status
```

One-shot poll:

```text
python -m funding_terminal funding-observer-once --symbols BTC,ADA --exchange BINANCE --exchange BYBIT
```

Continuous lightweight loop:

```text
python -m funding_terminal funding-observer
```

The loop interval is controlled by `FUNDING_OBSERVER_POLL_SECONDS`, default `60`.

Current funding is collected through existing bulk current-funding sources and then filtered to the
enabled canonical universe. Realized history is requested only for due pending observations.

## Web UI

The Funding page shows a compact section:

```text
История обещанного и фактического фандинга
```

Columns:

- Монета
- Биржа фьючерсов
- Время расчёта
- Обещанный фандинг
- Фактический фандинг
- Разница
- Статус

Funding detail pages show recent settlement observations for the selected futures instrument.

## Backup

Manual DB backup script:

```text
backup_database.bat
```

It writes:

```text
D:\FUNDING\postgres\backups\funding_terminal_YYYY-MM-DD_HH-mm.backup
```

The script uses `pg_dump -Fc -d funding_terminal` and does not store a password. If `PGPASSWORD`,
`.pgpass`, or another auth method is not configured, `pg_dump` asks for a password.

## Explicit Non-Goals

Stage 4.6 does not implement:

- Opportunity Score;
- route ranking;
- portfolio allocation;
- best route selection;
- private exchange APIs;
- Tiger API;
- orders, fills, balances, or positions;
- historical promised funding reconstruction.

