CREATE TABLE configuration_revision (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO configuration_revision (id) VALUES (1);

CREATE FUNCTION invalidate_financial_configuration() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE configuration_revision
    SET revision = revision + 1, updated_at = clock_timestamp() WHERE id = 1;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trading_settings_revision AFTER INSERT OR UPDATE OR DELETE
    ON trading_settings FOR EACH STATEMENT EXECUTE FUNCTION invalidate_financial_configuration();
CREATE TRIGGER fee_schedules_revision AFTER INSERT OR UPDATE OR DELETE
    ON exchange_fee_schedules FOR EACH STATEMENT
    EXECUTE FUNCTION invalidate_financial_configuration();
CREATE TRIGGER capital_allocations_revision AFTER INSERT OR UPDATE OR DELETE
    ON exchange_capital_allocations FOR EACH STATEMENT
    EXECUTE FUNCTION invalidate_financial_configuration();

ALTER TABLE route_opportunities
    ADD COLUMN configuration_revision BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN holding_days NUMERIC(10,4) NOT NULL DEFAULT 7 CHECK (holding_days > 0),
    ADD COLUMN attempt_status TEXT NOT NULL DEFAULT 'OBSOLETE',
    ADD COLUMN last_attempt_at TIMESTAMPTZ,
    ADD COLUMN last_error TEXT;

CREATE TABLE collector_jobs (
    name TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'PENDING',
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    last_success_at TIMESTAMPTZ,
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_seconds NUMERIC(18,6),
    error TEXT,
    checkpoint JSONB NOT NULL DEFAULT '{}'
);
