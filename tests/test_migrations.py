from pathlib import Path

from funding_terminal.db.migrations import discover_migrations


def test_discover_migrations_sorted_by_numeric_prefix(tmp_path: Path) -> None:
    (tmp_path / "010_ten.sql").write_text("SELECT 10;", encoding="utf-8")
    (tmp_path / "001_one.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "notes.sql").write_text("ignored", encoding="utf-8")

    migrations = discover_migrations(tmp_path)

    assert [migration.version for migration in migrations] == [1, 10]


def test_project_migrations_include_capital_and_fee_model() -> None:
    migrations = discover_migrations(Path("migrations"))

    assert [migration.version for migration in migrations] == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
    ]
    assert migrations[1].name == "002_capital_and_fee_model.sql"
    assert migrations[2].name == "003_funding_analytics.sql"
    assert migrations[3].name == "004_multi_exchange_foundation.sql"
    assert migrations[4].name == "005_market_microstructure.sql"
    assert migrations[5].name == "006_funding_exit_settings.sql"
    assert migrations[6].name == "007_funding_settlement_observations.sql"
    assert migrations[7].name == "008_funding_candidates.sql"
    assert migrations[8].name == "009_exchange_fee_capital_simplification.sql"
    assert migrations[9].name == "010_route_opportunities.sql"
    assert migrations[14].name == "015_funding_score_freshness.sql"
    assert migrations[15].name == "016_trade_registration.sql"


def test_capital_fee_migration_is_idempotent_sql() -> None:
    sql = Path("migrations/002_capital_and_fee_model.sql").read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS spot_budget" in sql
    assert "DROP COLUMN IF EXISTS spot_maker_fee" in sql
    assert "has_legacy_fee_columns" in sql
    assert "trading_settings_budget_within_total" in sql


def test_funding_analytics_migration_creates_required_tables() -> None:
    sql = Path("migrations/003_funding_analytics.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS funding_events" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_current" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_statistics" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_sync_state" in sql
    assert "UNIQUE(source, futures_symbol, funding_time)" in sql


def test_multi_exchange_migration_creates_foundation_tables() -> None:
    sql = Path("migrations/004_multi_exchange_foundation.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS exchanges" in sql
    assert "CREATE TABLE IF NOT EXISTS exchange_instruments" in sql
    assert "CREATE TABLE IF NOT EXISTS strategy_routes" in sql
    assert "CREATE TABLE IF NOT EXISTS exchange_fee_schedules" in sql
    assert "CREATE TABLE IF NOT EXISTS exchange_capital_allocations" in sql
    assert "ADD COLUMN IF NOT EXISTS futures_instrument_id" in sql
    assert "WHERE e.code = 'BINANCE'" in sql
    assert "source = CASE WHEN fe.source = 'BINANCE' THEN 'BINANCE_API'" in sql


def test_market_microstructure_migration_creates_latest_snapshot_tables() -> None:
    sql = Path("migrations/005_market_microstructure.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS market_quotes" in sql
    assert "CREATE TABLE IF NOT EXISTS route_market_snapshots" in sql
    assert "instrument_id BIGINT PRIMARY KEY" in sql
    assert "route_id BIGINT PRIMARY KEY" in sql
    assert "data_quality TEXT NOT NULL CHECK" in sql
    assert "idx_route_market_snapshots_basis" in sql


def test_funding_exit_settings_migration_adds_config_fields() -> None:
    sql = Path("migrations/006_funding_exit_settings.sql").read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS exit_negative_events_threshold" in sql
    assert "ADD COLUMN IF NOT EXISTS exit_min_positive_persistence" in sql
    assert "ADD COLUMN IF NOT EXISTS exit_short_window_events" in sql
    assert "ADD COLUMN IF NOT EXISTS funding_trend_tolerance_rate" in sql
    assert "trading_settings_exit_persistence_valid" in sql


def test_funding_observer_migration_creates_compact_settlement_table() -> None:
    sql = Path("migrations/007_funding_settlement_observations.sql").read_text(
        encoding="utf-8"
    )

    assert "CREATE TABLE IF NOT EXISTS funding_settlement_observations" in sql
    assert "futures_instrument_id BIGINT NOT NULL" in sql
    assert "promised_funding_rate NUMERIC(38,18)" in sql
    assert "realized_funding_rate NUMERIC(38,18)" in sql
    assert "UNIQUE(futures_instrument_id, funding_time)" in sql
    assert "idx_funding_settlement_observations_time" in sql
    assert "idx_funding_settlement_observations_realized_due" in sql


def test_funding_candidates_migration_creates_current_state_tables() -> None:
    sql = Path("migrations/008_funding_candidates.sql").read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS candidate_history_days" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_candidate_refresh_runs" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_candidate_venue_evaluations" in sql
    assert "CREATE TABLE IF NOT EXISTS funding_candidates" in sql
    assert "UNIQUE(symbol_id, futures_instrument_id)" in sql
    assert "UNIQUE(base_asset)" in sql
    assert "idx_funding_candidates_status_score" in sql


def test_exchange_fee_capital_simplification_migration_is_non_destructive() -> None:
    sql = Path("migrations/009_exchange_fee_capital_simplification.sql").read_text(
        encoding="utf-8"
    )

    assert "intentionally non-destructive" in sql
    assert "discount_rate" in sql
    assert "UPDATE exchange_fee_schedules" not in sql
    assert "DROP COLUMN" not in sql


def test_route_opportunities_migration_creates_current_state_and_run_tables() -> None:
    sql = Path("migrations/010_route_opportunities.sql").read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS opportunity_refresh_runs" in sql
    assert "CREATE TABLE IF NOT EXISTS route_opportunities" in sql
    assert "route_id BIGINT PRIMARY KEY REFERENCES strategy_routes(id)" in sql
    assert "opportunity_score NUMERIC" in sql
    assert "opportunity_status TEXT NOT NULL CHECK" in sql
    assert "idx_route_opportunities_score" in sql
