# Project Status After Stage 4.5

Project: `D:\FUNDING\app`
Audit date: 2026-08-11
Branch/commit: `main`, `3ef6b9e (HEAD -> main, origin/main) Implement funding terminal stages 2.5 through 4.5`
Scope: current source code, migrations, docs, DB state, existing CLI smoke, runtime status. No implementation, no refactor, no commit/push, no web research.

## 1. Executive Summary

Funding Arbitrage Terminal is a local FastAPI/PostgreSQL research terminal for `LONG Spot + SHORT USDT-M Perpetual` funding arbitrage. Current implemented stages:

- Stage 1 Foundation: local web app, PostgreSQL schema, CSV/XLSX universe import, Binance metadata, settings.
- Stage 2 Funding Analytics: realized/current futures funding sync, 7/14/30 day statistics, data quality, trend/stability scoring.
- Stage 2.5 Multi-Exchange Foundation: Binance + Bybit normalized instruments, route generation, TIGER execution-broker identity, fee/capital tables.
- Stage 3 Market Microstructure: public top-of-book, market snapshots, order book VWAP/slippage/depth analysis.
- Stage 3.5 Hedge Capital Engine: executable hedge sizing, exchange capital limits, 1x/2x leverage, instrument filters, hedge mismatch control.
- Stage 4 Strategy Economics: funding income, basis PnL, fees, net result, used capital, returns, break-even and scenarios.
- Stage 4 Fix: economics is blocked on critical/infeasible sizing statuses; fee lookup is strict by `execution_broker + exchange + market_type`.
- Stage 4.5 Funding Persistence & Exit: KEEP/WATCH/EXIT_CANDIDATE assessment, funding regime/trend/persistence, incremental hold value and exit preview.

Current readiness: good for public-data research and manual pre-trade/hold/exit analysis. Not ready for real execution, account reconciliation, private API trading or automated portfolio allocation.

Risk summary: Critical = 0. High = 5. Highest-priority items: stale market snapshot freshness can be displayed as FRESH; part of Russian UI is mojibake; Bybit fees are zero/review-required; no private account/position/fill/funding ledger source of truth; route eligibility does not equal capital/execution feasibility.

## 2. Current Live Status

CLI `status` on 2026-08-11:

```text
database: OK
binance_spot: OK
binance_futures: OK
bybit_public: OK
total_symbols: 4
eligible_symbols: 4
enabled_symbols: 4
rejected_symbols: 0
capital: total 5000 USDT, spot_budget 2000 USDT, futures_margin_budget 2000 USDT, free_reserve 1000 USDT, leverage 1x
fees: discount 45%, spot taker effective 0.055%, futures taker effective 0.0275%
last_import: 2026-08-07 08:13:39.202394+00:00
multi_exchange: enabled_exchanges=2, assets=4, active_exchange_instruments=3005, eligible_routes=16, binance_funding_instruments=526, bybit_funding_instruments=692, execution_broker=TIGER, fee_schedules=4, capital_allocations=2
```

Runtime manager status:

```text
Funding Terminal
Process: STOPPED
PID: -
HTTP: ERROR
URL: http://127.0.0.1:8000
Database: OK
Binance Spot: OK
Binance Futures: OK
```

Interpretation: DB and public exchange checks are OK, but the local web server is currently stopped. A stale PID file was removed by `runtime_manager.py status`.

Funding status:

```text
tracked: 8
history_synced: 8
failed: 0
current_positive: 8
current_negative: 0
stale: 0
last_sync: 2026-08-10 09:28:53.205763+00:00
```

Market status:

```text
market_quotes: 2117
route_market_snapshots: 16
fresh_routes: 16
stale_routes: 0
invalid_routes: 0
newest_quote_at: 2026-08-10 06:58:58.115270+00:00
newest_snapshot_at: 2026-08-10 06:58:58.798233+00:00
```

Important: `fresh_routes=16` conflicts with the old `newest_snapshot_at` relative to audit time. Stored snapshot freshness likely reflects capture-time freshness and should be recalculated or clearly labelled before relying on route-market output.

## 3. Architecture And Data Flow

Layers:

- `domain`: dataclasses, enums and pure formulas; no FastAPI/PostgreSQL dependency.
- `exchange`: Binance/Bybit public clients and normalized adapters.
- `repositories`: PostgreSQL persistence.
- `services`: workflows and business orchestration.
- `web`: FastAPI routes, Jinja templates, HTMX partials.
- `__main__.py`: CLI entrypoint.
- `scripts/runtime_manager.py` and BAT files: Windows runtime management.

Flow:

1. Import universe into `symbols`.
2. Sync Binance/Bybit instruments into `exchange_instruments`.
3. Generate `strategy_routes` from enabled assets and spot/perp availability.
4. Sync futures funding into `funding_events`, `funding_current`, `funding_statistics`, `funding_sync_state`.
5. Sync market quotes into `market_quotes` and route snapshots into `route_market_snapshots`.
6. Route detail fetches live order books for VWAP/depth/sizing/economics.
7. Economics runs only when Stage 3.5 sizing formed an executable hedge.
8. Stage 4.5 evaluates funding persistence and previews exit using public order books.

Source-of-truth decisions:

- Public exchange metadata is source of truth for instruments and filters.
- Funding is always sourced from the route futures venue and `futures_instrument_id`.
- TIGER is only `execution_broker`; there is no TIGER API client yet.
- Fee schedules are keyed by `execution_broker + exchange + market_type`.
- Used capital is spot quote used plus futures margin required, not futures notional.

Git state captured before creating this report file:

```text
git status --short
<empty>

git diff --stat
<empty>
```

## 4. Files And Implementation Areas

Major project areas currently present:

- `src/funding_terminal/config.py`, `main.py`, `__main__.py`.
- `src/funding_terminal/domain/*.py`: models/formulas for settings, funding, routes, market, hedge sizing, economics, funding persistence.
- `src/funding_terminal/exchange/binance/*`, `exchange/bybit/*`: public API clients/adapters/parsers.
- `src/funding_terminal/repositories/*.py`: PostgreSQL repositories.
- `src/funding_terminal/services/*.py`: import, universe, exchange, funding, market, sizing, economics, persistence services.
- `src/funding_terminal/web/routes.py`, `web/templates/*`, `web/static/*`.
- `migrations/001_initial_schema.sql` through `006_funding_exit_settings.sql`.
- `scripts/runtime_manager.py`, `scripts/setup_local.ps1`, `*_funding_terminal.bat`.
- `tests/*`: 189 tests collected.
- `docs/STAGE_*.md`, `docs/ARCHITECTURE_ROADMAP.md`.

Stage 4.5 implementation is concentrated in `domain/funding_persistence.py`, `services/funding_persistence_service.py`, route detail web handlers/templates, funding hold settings in `TradingSettings` and `SettingsRepository`, and migration `006_funding_exit_settings.sql`.

## 5. Migrations

Applied migrations:

```text
1|001_initial_schema.sql|2026-08-07 06:38:54.381190+00:00
2|002_capital_and_fee_model.sql|2026-08-07 06:38:54.411457+00:00
3|003_funding_analytics.sql|2026-08-07 08:12:54.642038+00:00
4|004_multi_exchange_foundation.sql|2026-08-07 12:18:51.375491+00:00
5|005_market_microstructure.sql|2026-08-07 15:59:51.030429+00:00
6|006_funding_exit_settings.sql|2026-08-10 09:28:11.142010+00:00
```

Purpose:

- `001`: `symbols`, `import_runs`, initial `trading_settings`, foundation indexes.
- `002`: capital budgets, futures leverage, base fee fields, discount, default execution mode; effective fees became derived, not stored source of truth.
- `003`: `funding_events`, `funding_current`, `funding_statistics`, `funding_sync_state`.
- `004`: `exchanges`, `exchange_instruments`, `strategy_routes`, `exchange_fee_schedules`, `exchange_capital_allocations`; adds exchange/instrument keys to funding tables; seeds Binance/Bybit/TIGER records.
- `005`: `market_quotes`, `route_market_snapshots`.
- `006`: Stage 4.5 hold/exit settings on `trading_settings`.

## 6. Database State

PostgreSQL:

```text
server_version=18.4
port=5432
data_directory=D:/FUNDING/postgres/data
D:\FUNDING\postgres\data exists: True
D:\FUNDING\postgres\backups exists: True
```

No automatic backup scheduler/script was found in the audited repo files.

Table counts:

```text
schema_migrations=6
symbols_total=4
symbols_enabled=4
symbols_eligible=4
import_runs=1
exchanges=2
exchange_instruments=5591
strategy_routes=16
strategy_routes_eligible=16
exchange_fee_schedules=4
exchange_capital_allocations=2
funding_events=792
funding_current=8
funding_statistics=24
funding_sync_state=8
market_quotes=2117
route_market_snapshots=16
```

Instrument counts:

```text
BINANCE|PERPETUAL|total=809|trading=526
BINANCE|SPOT|total=3680|trading=1377
BYBIT|PERPETUAL|total=692|trading=692
BYBIT|SPOT|total=410|trading=410
```

Routes by venue pair:

```text
BINANCE->BINANCE=4
BINANCE->BYBIT=4
BYBIT->BINANCE=4
BYBIT->BYBIT=4
```

Funding event coverage:

```text
BINANCE|count=396|first=2026-07-08 16:00:00+00:00|last=2026-08-10 08:00:00.005000+00:00
BYBIT|count=396|first=2026-07-08 16:00:00+00:00|last=2026-08-10 08:00:00+00:00
```

Fee schedules:

```text
TIGER|BINANCE|PERPETUAL|maker=0.0002|taker=0.0005|discount=0.45|review=False
TIGER|BINANCE|SPOT|maker=0.0010|taker=0.0010|discount=0.45|review=False
TIGER|BYBIT|PERPETUAL|maker=0|taker=0|discount=0|review=True
TIGER|BYBIT|SPOT|maker=0|taker=0|discount=0|review=True
```

Capital allocations:

```text
BINANCE|available=5000|spot_limit=2000|futures_margin_limit=2000|reserve=1000|leverage=1|enabled=True
BYBIT|available=0|spot_limit=0|futures_margin_limit=0|reserve=0|leverage=1|enabled=True
```

Trading settings:

```text
total_capital=5000, spot_budget=2000, futures_margin_budget=2000, futures_leverage=1, quote_asset=USDT
spot_maker_base_fee=0.001, spot_taker_base_fee=0.001, futures_maker_base_fee=0.0002, futures_taker_base_fee=0.0005, fee_discount_rate=0.45
default_execution_mode=MAKER
exit_negative_events_threshold=3, exit_min_positive_persistence=0.50, exit_short_window_events=3, watch_short_mean_threshold=0.00005, funding_trend_tolerance_rate=0.00005
```

## 7. Domain Models, Repositories, Services

Domain models:

- Foundation/import/settings: `AssetInput`, `SpotInstrument`, `FuturesInstrument`, `InstrumentPair`, `UniverseEntry`, `ImportResult`, `TradingSettings`, `DashboardStats`.
- Funding: `FundingEvent`, `FundingCurrent`, `FundingSyncState`, `FundingStatistics`, `FundingTableRow`, `DataQuality`, `FundingTrend`.
- Routes: `ExchangeRecord`, `ExchangeInstrumentRecord`, `StrategyRoute`, `FeeSchedule`, `ExchangeCapitalAllocation`.
- Market: `Freshness`, `DepthMetrics`, `ExecutionEstimate`, `RouteMarketSnapshot`, `OrderBookAnalysis`.
- Hedge sizing: `CapitalInput`, `InstrumentFilterInput`, `HedgeSizingInput`, `HedgeSizingResult`.
- Strategy economics: `StrategyEconomicsInput`, `ScenarioEconomicsResult`, `StrategyEconomicsResult`.
- Stage 4.5: `FundingPersistenceSettings`, `PositionContext`, `FundingWindowMetrics`, `IncrementalHoldValue`, `PositionHoldAssessment`.

Repositories: `SymbolRepository`, `ImportRepository`, `SettingsRepository`, `ExchangeInstrumentRepository`, `StrategyRouteRepository`, `FeeScheduleRepository`, `CapitalAllocationRepository`, `FundingEventRepository`, `FundingCurrentRepository`, `FundingStatisticsRepository`, `FundingSyncRepository`, `MarketQuoteRepository`, `RouteMarketSnapshotRepository`.

Services: `ImportService`, `UniverseService`, `SettingsService`, `InstrumentSyncService`, `RouteGenerationService`, `FundingReportService`, `MultiExchangeFundingSyncService`, `MarketDataService`, `RouteMarketService`, `MarketWorkflowService`, `OrderBookService`, `HedgeSizingService`, `StrategyEconomicsService`, `FundingPersistenceService`.

## 8. CLI Commands

Entrypoint: `python -m funding_terminal`.

Implemented commands:

```text
run
migrate
check-db
check-binance
check-bybit
import-universe <path>
refresh-universe
status
sync-instruments [--exchange ... | --all]
routes [--symbol ...] [--spot-exchange ...] [--futures-exchange ...] [--no-generate]
sync-funding [--days N] [--symbols CSV] [--current-only] [--history-only] [--exchange ... | --all-exchanges]
funding-status [--exchange ...]
funding-report [--window 7|14|30] [--limit N] [--exchange ...] [--sort stability|mean|cumulative]
funding-health <route_id> [--futures-notional N] [--exit-fees N]
sync-market [--exchange ... | --all]
market-status
route-market [--symbol ...] [--limit N] [--sort basis|age|base]
analyze-route <route_id> [--spot-budget N] [--limit N]
size-route <route_id> [--spot-budget N] [--leverage 1|2] [--execution-mode MAKER|TAKER] [--fee-deduction-asset BASE|QUOTE] [--limit N]
economics <route_id> [--spot-budget N] [--leverage 1|2] [--days N] [--funding-scenario base|conservative] [--basis-scenario convergence|unchanged|adverse] [--execution-mode MAKER|TAKER] [--fee-deduction-asset BASE|QUOTE] [--adverse-basis-change N]
```

Windows runtime wrappers:

```text
start_funding_terminal.bat
stop_funding_terminal.bat
restart_funding_terminal.bat
status_funding_terminal.bat
check_funding_terminal.bat
funding_terminal.bat
```

Runtime files:

```text
runtime\funding_terminal.pid
logs\funding_terminal.log
logs\runtime_manager.log
```

## 9. Web Routes And UI

Routes/pages:

- `GET /`: dashboard.
- `GET /health`: JSON health check.
- `GET /import`, `POST /import`: universe upload.
- `GET /symbols`: symbol table; `POST /symbols/{base_asset}/enable|disable|refresh`, `POST /symbols/refresh-all`.
- `GET /funding`, `POST /funding/refresh`, `GET /funding/{base_asset}`, `POST /funding/{base_asset}/refresh`.
- `GET /routes`, `POST /routes/refresh`, `POST /routes/refresh-market`.
- `GET /routes/{route_id}`.
- `POST /routes/{route_id}/analyze`.
- `POST /routes/{route_id}/size`.
- `POST /routes/{route_id}/economics`.
- `POST /routes/{route_id}/exit-preview`.
- `GET /settings`, `POST /settings`.

Recommended UI workflow:

1. Start server, open `http://127.0.0.1:8000`.
2. Import universe.
3. Check/refresh symbols.
4. Refresh funding.
5. Generate routes and refresh market data.
6. Open route detail.
7. Run order book analysis, sizing, economics and exit preview.
8. Review funding hold assessment and settings.

Russian UI status:

- Stage 4/4.5 route detail sections include Russian headings such as `Состояние фандинга`, `Оценка удержания`, `Предварительный расчет выхода`, `Текущий рынок`, `Hedge и капитал`, `Экономика сделки`, `Расчет экономики`.
- `base.html`, `dashboard.html` and some route flash messages contain mojibake, e.g. `РћР±Р·РѕСЂ`, `РРјРїРѕСЂС‚`, `РњР°СЂС€СЂСѓС‚С‹`. This is a user-facing issue to verify/fix before the next UI stage.

## 10. External APIs And Source Of Truth

Binance:

- `/api/v3/exchangeInfo`: spot symbols, base/quote, status, trading flags, filters.
- `/fapi/v1/exchangeInfo`: futures symbols, contract type, margin asset, status, filters.
- `/api/v3/time`, `/fapi/v1/time`: health checks.
- `/fapi/v1/fundingRate`: realized funding history; maps `symbol`, `fundingTime`, `fundingRate`, `markPrice` to `funding_events`, `source=BINANCE_API`.
- `/fapi/v1/premiumIndex`: current funding; maps `markPrice`, `indexPrice`, `lastFundingRate`, `nextFundingTime`, `interestRate` to `funding_current`.
- `/fapi/v1/fundingInfo`: funding interval hours.
- `/api/v3/ticker/bookTicker`, `/fapi/v1/ticker/bookTicker`: top-of-book bid/ask for market quotes.
- `/api/v3/depth`, `/fapi/v1/depth`: order book levels for VWAP/slippage/depth.

Bybit:

- `/v5/market/instruments-info`: spot/linear instruments, filters and funding interval for perps.
- `/v5/market/tickers`: top-of-book and current linear funding data.
- `/v5/market/orderbook`: order book levels.
- `/v5/market/funding/history`: realized funding history; maps `symbol`, `fundingRateTimestamp`, `fundingRate` to `funding_events`, `source=BYBIT_API`.
- `/v5/market/time`: health check.

Cross-exchange rule: funding source is the futures venue. `BINANCE Spot -> BYBIT Perp` uses BYBIT funding for the Bybit perpetual, not Binance spot data. Code path uses `route.futures_exchange` and `route.futures_instrument_id`.

## 11. Business Logic And Formulas

Units:

- Rates are decimal fractions: `0.0001` = `0.0100%`.
- Money is USDT unless noted.
- Funding income is calculated in USDT.
- Base quantities are asset units, e.g. BTC.

Funding statistics:

```text
cumulative_rate = sum(funding_rate)
mean_rate = cumulative_rate / event_count
median_rate = median(rates)
positive_ratio = positive_count / event_count
negative_ratio = negative_count / event_count
estimated_events_per_day = 24 / funding_interval_hours, or event_count / observed_days if interval changed
estimated_daily_rate = mean_rate * estimated_events_per_day
estimated_30d_rate = estimated_daily_rate * 30
planning_gross_30d = max_hedged_notional * estimated_30d_rate
```

Data quality:

- `INSUFFICIENT`: too few events or too little coverage.
- `STALE`: latest event older than max(`36h`, `3 * funding_interval_hours`).
- `PARTIAL`: incomplete or irregular coverage.
- `GOOD`: enough coverage/count and no large gaps.

Stability score components: positive ratio 40 pts, volatility 20 pts, negative streak 5 pts, current positive streak 15 pts, median/mean positivity up to 10 pts, data quality up to 10 pts; final score is clamped to 0..100.

Market formulas:

```text
mid = (bid + ask) / 2
spread_rate = (ask - bid) / mid
spot entry = buy VWAP from asks
futures short entry = sell VWAP from bids
entry_basis_rate = futures_entry_price / spot_entry_price - 1
spot_buy_slippage = spot_buy_vwap / best_ask - 1
futures_sell_slippage = best_bid / futures_sell_vwap - 1
```

Sizing formulas:

```text
spot_budget_available = min(manual_budget, spot_budget_limit, venue_capacity)
venue_capacity same exchange = available_capital - reserve
venue_capacity cross exchange = spot exchange available_capital
QUOTE-fee trade budget = spot_budget_available / (1 + spot_fee_rate)
BASE-fee trade budget = spot_budget_available
futures_margin_available same exchange = min(futures_margin_budget_limit, available_capital - reserve - capital_used_spot)
futures_margin_available cross exchange = min(futures_margin_budget_limit, futures_available_capital - reserve)
futures_notional = futures_quantity * futures_vwap_price
futures_margin_required = futures_notional / leverage
hedge_ratio = futures_quantity / net_spot_base
delta_base = net_spot_base - futures_quantity
delta_notional = delta_base * reference_spot_price
delta_mismatch_rate = abs(delta_base) / net_spot_base
```

Thresholds/settings:

```text
max_hedge_mismatch_rate = 0.001 = 0.1%
adverse_basis_change_rate = 0.005 = 0.5%
marginal_net_return_rate = 0.001 = 0.1%
market_data_stale_seconds = 10
exit_negative_events_threshold = 3
exit_min_positive_persistence = 0.50
exit_short_window_events = 3
watch_short_mean_threshold = 0.00005
funding_trend_tolerance_rate = 0.00005
```

Fee model:

```text
effective_fee = base_fee * (1 - discount_rate)
fee_schedule_key = execution_broker + exchange + market_type
```

Missing fee schedule in economics returns `UNAVAILABLE` with warning instead of falling back to another broker/exchange/market schedule.

## 12. Strategy Economics And Stage 4 Fix

Economics formulas:

```text
expected_events = holding_days * events_per_day
funding_rate_per_event = mean_rate, or min(mean_rate, median_rate) for conservative scenario
expected_funding_rate_total = funding_rate_per_event * expected_events
funding_income = futures_notional * expected_funding_rate_total

exit_spot_price = spot_entry_price * (1 + exit_spot_move_rate)
exit_futures_price = exit_spot_price * (1 + exit_basis_rate)
spot_pnl = spot_quantity * (exit_spot_price - spot_entry_price)
futures_short_pnl = futures_quantity * (futures_entry_price - exit_futures_price)
basis_pnl = spot_pnl + futures_short_pnl

entry_fees = spot_entry_fee + futures_entry_fee
exit_fees = spot_exit_fee + futures_exit_fee
total_fees = entry_fees + exit_fees
net_result = funding_income + basis_pnl - total_fees
used_capital = spot_quote_used + futures_margin_required
return_on_used_capital = net_result / used_capital
return_on_total_capital = net_result / total_available_capital
break_even_days = total_round_trip_fees / daily_funding_income, if daily_funding_income > 0
```

Basis scenarios:

- `UNCHANGED`: `exit_basis_rate = entry_basis_rate`.
- `CONVERGENCE`: `exit_basis_rate = 0`.
- `ADVERSE`: `exit_basis_rate = entry_basis_rate + adverse_basis_change_rate`.

Double counting prevention:

- Stage 3/3.5 entry VWAP already includes spread and slippage.
- Stage 4 uses VWAP prices and does not subtract spread/slippage again.
- Fees are calculated separately and explicitly.

Economics blocker from Stage 4 Fix:

- Economics is available only when Stage 3.5 forms an executable hedge.
- Critical statuses currently blocked: `LIMITED_BY_SPOT_CAPITAL`, `LIMITED_BY_FUTURES_MARGIN`, `LIMITED_BY_SPOT_LIQUIDITY`, `LIMITED_BY_FUTURES_LIQUIDITY`, `BELOW_MIN_NOTIONAL`, `HEDGE_MISMATCH_TOO_HIGH`, `INVALID_MARKET_DATA`, `INSTRUMENT_FILTER_ERROR`.
- Blocked result has `economics_status=UNAVAILABLE` and warning such as `Economics unavailable because hedge sizing status is HEDGE_MISMATCH_TOO_HIGH.`

Explicit audit answers:

- Slippage double subtraction: current design should not double-subtract; VWAP includes it, economics does not subtract again.
- Entry basis guaranteed profit: no; basis PnL is scenario-dependent and only realized through exit basis.
- Funding base: futures notional, not margin/total capital.
- Cross-exchange funding: futures venue.
- Used capital: spot quote used + futures margin, not futures notional.

## 13. Stage 4.5 Funding Persistence And Exit

Funding persistence windows:

- Last 3, 6 and 12 events.
- 7d and 14d statistics.
- Short window default: `exit_short_window_events=3`.

Decision logic:

- Positive funding is favorable for the short perpetual side.
- A single latest rate is not enough for exit; persistence/trend/streaks are used.
- `KEEP`: healthy positive funding and no warning reason.
- `WATCH`: insufficient/stale data, weak or deteriorating funding, latest negative, low persistence or negative incremental value without stronger confirmation.
- `EXIT_CANDIDATE`: persistent negative streak, confirmed deterioration or confirmed negative hold economics.

Incremental hold value:

```text
expected_future_funding = futures_notional * short_mean_rate * events_per_day * horizon_days
expected_future_basis_effect = 0 in current implementation
incremental_hold_value = expected_future_funding + expected_future_basis_effect - estimated_future_exit_costs
```

Exit preview:

```text
spot exit side = SELL, consumes bids
futures exit side = BUY, consumes asks
current_exit_basis = futures_buy_vwap / spot_sell_vwap - 1
spot_pnl = spot_quantity * (spot_exit_vwap - spot_entry_price)
futures_pnl = futures_quantity * (futures_entry_price - futures_buy_vwap)
estimated_funding_since_entry = sum(futures_quantity * mark_or_entry_price * funding_rate)
estimated_close_result = spot_pnl + futures_pnl + estimated_funding_since_entry - exit_fees
```

Exit preview uses public exchange order books and public funding history. It is not reconciled to private fills, private balances or realized funding payments.

## 14. Concrete Financial Example

This example uses real BTC route smoke values, but the current service correctly blocks economics because sizing is `HEDGE_MISMATCH_TOO_HIGH`. Therefore this is a formula check, not an approved trade result.

Inputs:

```text
route_id = 5
route = BTC BINANCE Spot -> BINANCE Perpetual
spot_vwap = 64100.35 USDT/BTC
futures_vwap = 64068.60 USDT/BTC
net_spot_quantity = 0.03118284 BTC
futures_quantity = 0.031 BTC
futures_notional = 1986.1266 USDT
margin_required = 993.0633 USDT at 2x
used_capital = 2992.99422 USDT
funding_rate_per_event = 0.000057134047619048 = 0.0057134047619048%
events_per_day = 3
holding_days = 7
expected_events = 21
spot effective taker fee = 0.00055
futures effective taker fee = 0.000275
```

Calculations:

```text
entry_basis = 64068.60 / 64100.35 - 1 = -0.000495317108252919 = -0.0495317108252919%
funding_7d = 1986.1266 * 0.000057134047619048 * 21 = 2.382984486579 USDT
spot_entry_fee = 0.00001716 BTC * 64100.35 = 1.099962006 USDT
futures_entry_fee = 1986.1266 * 0.000275 = 0.546184815 USDT
entry_fees = 1.646146821 USDT
spot_exit_fee = 1999.93092 * 0.00055 = 1.099962006 USDT
futures_exit_fee = 1986.1266 * 0.000275 = 0.546184815 USDT
exit_fees = 1.646146821 USDT
total_fees = 3.292293642 USDT
basis_pnl with unchanged basis and unchanged spot = 0 USDT
net_result_if_sizing_were_valid = 2.382984486579 + 0 - 3.292293642 = -0.909309155421 USDT
return_on_used_capital = -0.909309155421 / 2992.99422 = -0.0303812533%
break_even_days = 3.292293642 / (1986.1266 * 0.000057134047619048 * 3) = 9.671089184 days
```

Actual service result remains `UNAVAILABLE`, not `NEGATIVE`, because the hedge is not executable within mismatch tolerance.

## 15. Real Route Walkthrough

Command: `python -m funding_terminal route-market --symbol BTC --limit 5`

```text
ID    BASE  SPOT       FUTURES    SPOT_ASK      FUT_BID       BASIS       SPOT_SPRD  FUT_SPRD   AGE     STATUS
5     BTC   BINANCE:BTCUSDT    BINANCE:BTCUSDT    65296.17      65267.5       -0.0439%    0.0000%    0.0002%    1.889392s FRESH
9     BTC   BYBIT:BTCUSDT    BINANCE:BTCUSDT    65297.5       65267.5       -0.0459%    0.0002%    0.0002%    1.650601s FRESH
8     BTC   BINANCE:BTCUSDT    BYBIT:BTCUSDT    65296.17      65260.5       -0.0546%    0.0000%    0.0002%    1.88941s FRESH
12    BTC   BYBIT:BTCUSDT    BYBIT:BTCUSDT    65297.5       65260.5       -0.0567%    0.0002%    0.0002%    0.917806s FRESH
```

Command: `python -m funding_terminal analyze-route 5 --spot-budget 2000 --limit 100`

```text
route_id: 5
spot: BINANCE:BTCUSDT
futures: BINANCE:BTCUSDT
top_of_book_basis: -0.0495%
executable_vwap_basis: -0.0495%
spot_buy: budget 2000.00 USDT, best_ask 64100.35, vwap 64100.35, base_qty 0.03120107768522324761097248299, slippage 0.0000%, levels 1, fully_fillable True
futures_short: best_bid 64068.6, vwap 64068.60000000000000000000001, quote_notional 1999.01 USDT, slippage -0.0000%, levels 1, fully_fillable True
```

Command: `python -m funding_terminal size-route 5 --spot-budget 2000 --leverage 2 --limit 100`

```text
status: HEDGE_MISMATCH_TOO_HIGH
spot_quote_used: 1999.93092 USDT
spot_fee: 0.00001716 BASE
gross_spot_qty: 0.0312
net_spot_qty: 0.03118284
futures_short_qty: 0.031
futures_notional: 1986.1266 USDT
margin_required: 993.0633 USDT
leverage: 2x
hedge_ratio: 0.9941365186750148479099402107
delta_base: 0.00018284
delta_notional: 11.720107994 USDT
delta_mismatch: 0.5863481324985152090059789294%
total_capital_used: 2992.99422 USDT
warning: Hedge mismatch is above configured tolerance.
```

Command: `python -m funding_terminal economics 5 --spot-budget 2000 --leverage 2 --days 7 --basis-scenario unchanged --funding-scenario base`

```text
sizing_status: HEDGE_MISMATCH_TOO_HIGH
economics_status: UNAVAILABLE
holding_days: 7
funding_scenario: BASE
basis_scenario: UNCHANGED
futures_notional: 1986.1266 USDT
used_capital: 2992.99422 USDT
expected_events: 0
expected_funding: 0 USDT
basis_pnl: 0 USDT
entry_fees: 0 USDT
estimated_exit_fees: 0 USDT
expected_net_result: 0 USDT
break_even_days: unavailable
warning: Economics unavailable because hedge sizing status is HEDGE_MISMATCH_TOO_HIGH.
```

Command: `python -m funding_terminal funding-health 5`

```text
funding_source: BINANCE BTCUSDT
status: KEEP
funding_regime: STRONG_POSITIVE
trend: STABLE
latest: 0.007908%
mean_3: 0.007486333333333333333333333333%
mean_6: 0.006558333333333333333333333333%
mean_12: 0.005662%
mean_7d: 0.0048582380952381%
mean_14d: 0.0057134047619048%
persistence_3/6/12/7d/14d: 100%
negative_streak: 0
data_quality: GOOD
reason: SHORT_MEAN_POSITIVE
reason: HEALTHY_POSITIVE_FUNDING
reason: HIGH_POSITIVE_PERSISTENCE
```

Interpretation: funding persistence is healthy, but executable hedge sizing is invalid due mismatch, so economics is correctly blocked.

## 16. Validation Results

Initial sandbox pass:

```text
pytest: 189 passed, 2 warnings in 2.58s
```

Warnings:

- Starlette/httpx deprecation warning from FastAPI testclient.
- Pytest cache warning because sandbox could not write `.pytest_cache` under `D:\FUNDING\app`.

`ruff` initially failed only because sandbox could not initialize `.ruff_cache`. `mypy` initially returned an internal error immediately after the same cache/permission context. Both were rerun outside the sandbox to obtain real validation results.

Final validation:

```text
pytest
189 passed, 2 warnings

ruff check .
All checks passed!

mypy src
Success: no issues found in 50 source files
```

## 17. Known Limitations, Bugs, TODO And Technical Debt

High priority:

1. Market freshness bug/risk: `market-status` and `route-market` can report snapshots as `FRESH` even when persisted timestamps are old relative to current time.
2. Russian UI mojibake: navigation/dashboard/settings messages include corrupted Russian strings in source.
3. No private account source of truth: no balances, positions, fills, orders, realized funding ledger or Tiger account reconciliation.
4. Bybit fee schedules are zero and `fee_review_required=True`; Bybit economics can understate costs until reviewed.
5. Route eligibility is availability-based, not capital/execution feasibility. Bybit allocation is enabled with zero capital, so routes can be listed but sizing/economics may later fail or block.

Other limitations:

- No real orders, no paper trading engine, no Tiger private API, no private Binance/Bybit APIs.
- No liquidation, maintenance margin, margin mode, collateral haircut, borrow/transfer or stress model.
- No portfolio-level route ranking/allocation optimizer.
- No backtesting framework.
- No recurring scheduler found for funding/market sync.
- No automatic backup scheduler found, although `D:\FUNDING\postgres\backups` exists.
- Exit preview uses public order books and public funding events, not real fills or account funding payments.
- Incremental hold value currently assumes `expected_future_basis_effect = 0`.
- CLI `status` reports settings leverage 1x; manual route smoke used `--leverage 2`, which is allowed as an override.
- DB `default_execution_mode=MAKER`, while sizing/economics CLI defaults to `TAKER` unless specified; verify intended UI/CLI default before relying on fee estimates.

## 18. What Is Intentionally Not Implemented Yet

Not implemented in current stages:

- Stage 5 route ranking/portfolio selection.
- Automated execution.
- Private TIGER integration.
- API key handling and permissions.
- Real balances, open positions, orders, fills and funding ledger.
- Paper trading and simulated fills.
- Trade journal/PnL reconciliation.
- Stop-loss/liquidation/margin call controls.
- Cross-exchange transfer workflow.
- Production auth/multi-user deployment.
- Alerting/monitoring service.
- Automated scheduled backups.

## 19. Recommended Next Roadmap

Before Stage 5:

1. Fix or explicitly validate market freshness against current wall-clock time.
2. Fix Russian mojibake in templates and route messages.
3. Review and set real TIGER Bybit spot/perpetual fee schedules.
4. Decide whether zero-capital exchanges should generate eligible routes or only discovery routes.
5. Add backup/restore procedure for `D:\FUNDING\postgres\data` and `D:\FUNDING\postgres\backups`.

Stage 5 should then focus on route ranking and portfolio selection with clear filters for economics status, funding data quality, liquidity, capital feasibility and operational constraints.

Execution stages should remain separate until private account/position/fill/funding source-of-truth exists.

## 20. Assumptions And Financial Logic To Review

Review points:

- Positive funding is assumed favorable for short perpetual; verify sign conventions per venue/product/account.
- Funding economics uses public futures funding history/current data, not account-realized funding payments.
- Funding income is calculated on futures notional, not margin or total capital.
- Used capital is spot quote used plus futures margin required, not futures notional.
- Cross-exchange funding source is futures venue.
- Exit fees use entry notional in Stage 4 because exact exit prices are unknown.
- Stage 4.5 basis effect in hold value is currently zero.
- Bybit fee schedules are placeholders.
- Stored market snapshot freshness can be misleading.
- UI encoding issue may affect operational usability.

Explicit answers:

A. Can slippage be deducted twice? Current code should not double-deduct it: VWAP includes spread/slippage and economics does not subtract slippage again.

B. Can entry basis be treated as guaranteed profit? Current formulas do not treat it as guaranteed profit; basis PnL depends on exit basis scenario.

C. Is funding calculated from Futures Notional, not Margin/Total Capital? Yes: `funding_income = futures_notional * funding_rate * expected_events`.

D. Is cross-exchange funding taken from Futures venue? Yes: route funding lookup uses `route.futures_exchange` and `route.futures_instrument_id`.

E. Does Used Capital avoid Futures Notional? Yes: `used_capital = spot_quote_used + futures_margin_required`.

## 21. Final Assessment

Stage 4.5 is coherent as a public-data, local research terminal. The Stage 4 Fix is present and verified by live BTC smoke: economics is `UNAVAILABLE` when sizing status is `HEDGE_MISMATCH_TOO_HIGH`, and funding health remains a separate hold-assessment signal.

The project should not be used for real-money execution yet. The next developer should address or explicitly accept the market freshness, UI encoding, fee placeholder and missing private-account source-of-truth risks before building ranking or execution workflows.
