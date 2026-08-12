CREATE TABLE IF NOT EXISTS funding_settlement_observations (
    id BIGSERIAL PRIMARY KEY,
    futures_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE CASCADE,
    funding_time TIMESTAMPTZ NOT NULL,
    promised_funding_rate NUMERIC(38,18),
    promised_observed_at TIMESTAMPTZ,
    realized_funding_rate NUMERIC(38,18),
    realized_observed_at TIMESTAMPTZ,
    promised_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (promised_status IN ('PENDING', 'CAPTURED', 'MISSED')),
    realized_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (realized_status IN ('PENDING', 'CONFIRMED', 'NOT_FOUND', 'FAILED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(futures_instrument_id, funding_time)
);

CREATE INDEX IF NOT EXISTS idx_funding_settlement_observations_time
    ON funding_settlement_observations(funding_time DESC);

CREATE INDEX IF NOT EXISTS idx_funding_settlement_observations_realized_due
    ON funding_settlement_observations(realized_status, funding_time);

ALTER TABLE trading_settings
    ALTER COLUMN default_execution_mode SET DEFAULT 'TAKER';
