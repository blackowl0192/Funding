# Funding Arbitrage Terminal

Local FastAPI web application for research of a future delta-neutral multi-exchange strategy:
LONG Spot plus SHORT USDT-M Perpetual.

Stage 1 imports a manual CSV/XLSX universe, checks Binance public metadata, stores mapped symbols
in local PostgreSQL, and manages capital/fee settings. Stage 2 adds realized Binance USD-M funding
history, current/last funding state, 7/14/30 day analytics, stability scoring, and funding-only
planning estimates. Stage 2.5 adds Binance/Bybit normalized instruments, route generation, and
per-exchange funding sync foundation. TIGER is tracked as the execution broker identity only.

The current code also includes executable order-book analysis, hedge sizing, scenario economics,
funding settlement observations, candidate discovery and route opportunity ranking (Stage 5.2).
The canonical Windows working copy is `D:\FUNDING\app`; do not run the older Desktop copy
against its database. Financial settings are saved atomically and versioned. Cached opportunities
from older settings or failed attempts are diagnostic only, not current opportunities.

## Current Operations

Completed work and current limitations: [project status](Status_Stage/PROJECT_WORK_STATUS_2026-11-28.txt).
Reliability plan items 0-6 are complete. User-authorized item 7 adds comparable daily funding
strength and strict input freshness; see [financial ranking](Status_Stage/FINANCIAL_RANKING_REPORT_2026-11-29.txt).
Item 8 adds bounded lot-aligned sizing and final-quantity VWAP; see
[executable hedge sizing](Status_Stage/EXECUTABLE_HEDGE_REPORT_2026-11-30.txt).

Use Python 3.14 and PostgreSQL. `constraints-windows-py314.txt` records the tested Windows
environment (runtime and development packages); it is not a hash-verified lock file.
Install with `pip install -e ".[dev]" -c constraints-windows-py314.txt` on a new environment.
No order submission or private API credentials are implemented. Balances and final Tiger fees
are entered manually in `/settings`; do not remove fee review flags without verifying actual fees.

Before migration, run `python scripts/verify_database_backup.py`. It exports a consistent
snapshot, restores into a newly named `funding_terminal_verify_*` database, compares public table
counts and migration versions, and writes a JSON report beside the backup in `exports/backups`.
It never restores over the source database. Retained verification databases consume disk space.

Apply new migrations with `python -m funding_terminal migrate`; startup rejects incompatible
schemas. Existing applied migrations must not be edited. Migration 015 adds scoring versions and
marks old opportunity caches obsolete without deleting their numerical results. Then use:

```powershell
.\.venv\Scripts\python.exe scripts/runtime_manager.py start
.\.venv\Scripts\python.exe scripts/runtime_manager.py status
.\.venv\Scripts\python.exe -m funding_terminal collector-status
.\.venv\Scripts\python.exe scripts/runtime_manager.py stop
```

`start` runs Web and collector as separate hidden Windows processes; `stop` stops both.
`start-collector` / `stop-collector` manage only the worker. Direct foreground worker:
`python -m funding_terminal collector` (`--once` runs one due-job cycle, not a dry run).
Collector jobs persist checkpoints, errors and next-run times in `collector_jobs`:
observer every 60s, metadata every 6h, history/backfill batches of 10 every 30s,
saved-data candidate evaluation every 5m and top-30-asset ranking every 2m.
Full 30-day backfill is a separate rolling scan, repeated 24h after cycle completion.
Interrupted work is idempotent; promised observations missed while offline remain MISSED.
Public API reservations/cooldowns are shared by Web/CLI/collector through PostgreSQL.
Other applications sharing the same external IP are outside this request budget.

`/live` is local process identity and never queries exchanges or the database.
`/ready` reports database/worker/job/input state without external API calls (503 when degraded,
including unresolved job errors). Invalid Bid/Ask packets quarantine only the affected quote;
last valid prices remain in storage but are excluded from analysis until a valid packet arrives.
`/health` remains an explicit external dependency probe. Worker logs: `logs/funding_collector.log`;
Web logs: `logs/funding_terminal.log`. A current cache entry is still an estimate, not a reserved
order or guaranteed funding payment. Manual execution requires rechecking both venues.

PostgreSQL integration tests run only with `FUNDING_TEST_DATABASE_URL` pointing to a
`funding_terminal_verify_*` database; each test rolls back. Normal tests use fixtures/mocks.
No Windows login task is installed automatically; runtime must be started explicitly.

Funding strength uses the historical blended rate times estimated settlements/day, calibrated
against 0.0009/day. Mean/median and negative-current policy thresholds remain per settlement.
Current funding expires after `CURRENT_FUNDING_STALE_SECONDS` (default 180); history expires one
observed interval plus 300 seconds after the latest event/calculation. Invalid schedules, future
timestamps (more than 5 seconds), interval mismatches and legacy score versions are unavailable.
The optional GOOD-only policy cannot bypass STALE/INSUFFICIENT protection. Candidate filters run
before SQL pagination/TOP selection. Ranking reevaluates candidates from saved data first.
Run `python -m funding_terminal refresh-candidates --saved-only` to do this without exchange calls
or metadata discovery. All rates from public APIs remain unscaled source data, not promised profit.

## Windows Setup

Run these commands in PowerShell from the project root.

```powershell
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]" -c constraints-windows-py314.txt
```

Create a local PostgreSQL database:

```powershell
createdb -U postgres funding_terminal
```

Create `.env` from `.env.example` and set `DATABASE_URL`:

```powershell
Copy-Item .env.example .env
notepad .env
```

Example:

```text
DATABASE_URL=postgresql://postgres:password@127.0.0.1:5432/funding_terminal
```

Apply migrations and run checks:

```powershell
python -m funding_terminal migrate
python -m funding_terminal check-db
python -m funding_terminal check-binance
python -m funding_terminal check-bybit
```

Funding analytics:

```powershell
python -m funding_terminal sync-instruments --all
python -m funding_terminal routes --symbol ADA --spot-exchange BINANCE --futures-exchange BYBIT
python -m funding_terminal sync-funding --symbols BTC,ETH,ADA,SOL --days 30
python -m funding_terminal sync-funding --all-exchanges --symbols BTC,ETH,ADA,SOL --days 30
python -m funding_terminal funding-status
python -m funding_terminal funding-report --window 14 --limit 20 --sort stability
python -m funding_terminal funding-report --exchange BYBIT --window 14
```

Run the local app:

```powershell
python -m funding_terminal run
```

Open:

```text
http://127.0.0.1:8000
```

## Local Windows Setup

### First Run

From PowerShell:

```powershell
cd C:\Users\Lenovo\Desktop\Funding
.\scripts\setup_local.ps1
```

If `.env` contains `CHANGE_ME`, edit it and set your local PostgreSQL password:

```powershell
notepad .env
```

Then run setup again:

```powershell
.\scripts\setup_local.ps1
```

The setup script is idempotent. It checks Python, creates `.venv`, installs dependencies, checks
PostgreSQL, verifies `.env`, creates the `funding_terminal` database when credentials allow it,
applies migrations, checks Binance, runs tests, and prints application status.

### Normal Daily Start

Double-click:

```text
start_funding_terminal.bat
```

or run:

```powershell
.\start_funding_terminal.bat
```

The app binds to localhost only:

```text
http://127.0.0.1:8000
```

## Running The Application

Daily control is done with BAT files in the project root. They use `.venv\Scripts\python.exe`
directly and do not require PowerShell activation.

START:

```text
start_funding_terminal.bat
```

Starts the server in the background, prints its PID and URL, then exits after a short delay. Closing
the BAT window does not stop the server.

STOP:

```text
stop_funding_terminal.bat
```

Stops only the Funding Terminal process identified by its PID file, executable path, command line
when Windows exposes it, port, and health endpoint. It does not kill all `python.exe` processes.

RESTART:

```text
restart_funding_terminal.bat
```

Runs stop, waits for shutdown, then starts the terminal again as a detached background process.

STATUS:

```text
status_funding_terminal.bat
```

Shows process state, PID, HTTP health, URL, database status, and Binance status.

Funding CLI:

```text
python -m funding_terminal sync-funding [--days 30] [--symbols BTC,ETH] [--current-only] [--history-only]
python -m funding_terminal funding-status
python -m funding_terminal funding-report [--window 14] [--limit 20] [--sort stability] [--exchange BYBIT]
```

Funding analytics uses realized futures funding payments. Binance source endpoints are
`GET /fapi/v1/fundingRate`, `GET /fapi/v1/premiumIndex`, and `GET /fapi/v1/fundingInfo`.
Bybit source endpoints are public V5 `GET /v5/market/funding/history`,
`GET /v5/market/tickers`, and `GET /v5/market/instruments-info`. Rates are stored as decimal
fractions, so `0.0001` is displayed as `0.0100%`.

Web routes:

```text
/funding
/funding/{base_asset}
/routes
```

Funding rate estimates are not net profit; trading fees, basis, spread, slippage, execution prices,
and route sizing are not included in Stage 2.5.

Master menu:

```text
funding_terminal.bat
```

The runtime manager keeps operational files here:

```text
runtime\funding_terminal.pid
logs\funding_terminal.log
logs\runtime_manager.log
```

If the PID file is stale, the runtime manager removes it. If a PID has been reused by another
process, STOP refuses to terminate it.

### Health Check

Run:

```powershell
.\check_funding_terminal.bat
```

It executes:

```powershell
.venv\Scripts\python.exe -m funding_terminal check-db
.venv\Scripts\python.exe -m funding_terminal check-binance
.venv\Scripts\python.exe -m funding_terminal status
```

## PostgreSQL Troubleshooting

PostgreSQL 18 default Windows tools are usually here:

```powershell
C:\Program Files\PostgreSQL\18\bin
```

Check service status:

```powershell
Get-Service postgresql-x64-18
```

Start service if needed:

```powershell
Start-Service postgresql-x64-18
```

Check readiness:

```powershell
& "C:\Program Files\PostgreSQL\18\bin\pg_isready.exe" -h 127.0.0.1 -p 5432
```

Wrong password:

- edit `.env`;
- replace `CHANGE_ME` in `DATABASE_URL`;
- do not add quotes around the URL unless your password requires URL escaping.

Database missing:

```powershell
& "C:\Program Files\PostgreSQL\18\bin\createdb.exe" -h 127.0.0.1 -p 5432 -U postgres funding_terminal
```

Port 5432 unavailable:

```powershell
netstat -ano | findstr :5432
```

`DATABASE_URL` missing:

```powershell
Copy-Item .env.example .env
notepad .env
```

## CLI

```powershell
python -m funding_terminal migrate
python -m funding_terminal check-db
python -m funding_terminal check-binance
python -m funding_terminal check-bybit
python -m funding_terminal sync-instruments --all
python -m funding_terminal routes
python -m funding_terminal import-universe .\imports\universe.csv
python -m funding_terminal refresh-universe
python -m funding_terminal status
python -m funding_terminal run
```

## Import Format

CSV:

```csv
Symbol
BTC
ETH
ADA
```

or:

```csv
Symbol,Enabled
BTC,1
ETH,1
ADA,0
```

XLSX uses the same columns. `BTCUSDT` is normalized to `BTC`. Non-USDT pairs such as
`ETHBTC` and `BTCUSDC` are rejected instead of guessed.

## Capital Model

Stage 1 stores a capital allocation model, not a hedge sizing model.

- Total Capital: all available USDT capital.
- Spot Budget: USDT allocated to buying Spot.
- Futures Margin Budget: USDT collateral allocated to USD-M Futures margin.
- Free Reserve: `Total Capital - Spot Budget - Futures Margin Budget`.
- Futures Capacity: `Futures Margin Budget * Futures Leverage`.
- Max Hedged Notional: `min(Spot Budget, Futures Capacity)`.

Stage 1 supports only `1x` and `2x` futures leverage. It does not calculate spot quantity,
futures quantity, hedge ratio, actual futures notional, PnL, or funding.

`Futures Margin Budget` is not futures notional. Funding in later stages will be calculated from
actual Futures Notional, not from Futures Margin Budget.

Default values:

- Total Capital: `4000 USDT`
- Spot Budget: `2000 USDT`
- Futures Margin Budget: `2000 USDT`
- Futures Leverage: `1x`

## Fee Model

Database fee values are decimal fractions. The source-of-truth is base fee plus discount rate:

- Spot Maker Base Fee: `0.001` = `0.1%`
- Spot Taker Base Fee: `0.001` = `0.1%`
- Futures Maker Base Fee: `0.0002` = `0.02%`
- Futures Taker Base Fee: `0.0005` = `0.05%`
- Fee Discount Rate: `0.45` = `45%`

Effective fees are derived:

```text
effective_fee = base_fee * (1 - fee_discount_rate)
```

With the defaults, effective fees are `0.055%`, `0.055%`, `0.011%`, and `0.0275%`.
Effective fees are not stored as source-of-truth, so the discount is not applied twice.

## Development Checks

```powershell
pytest
ruff check .
mypy src
```

## Stage 1 Scope

Stage 2.5 intentionally does not implement basis/spread, order book, liquidity, slippage, route
sizing, expected PnL, liquidation, paper trading, real trading, API keys, WebSockets, collectors,
schedulers, notifications, or Tiger API integration.
# Funding
