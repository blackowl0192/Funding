CREATE TABLE IF NOT EXISTS market_quotes (
    instrument_id BIGINT PRIMARY KEY REFERENCES exchange_instruments(id) ON DELETE CASCADE,
    bid_price NUMERIC(38,18) NOT NULL,
    bid_quantity NUMERIC(38,18) NOT NULL,
    ask_price NUMERIC(38,18) NOT NULL,
    ask_quantity NUMERIC(38,18) NOT NULL,
    exchange_timestamp TIMESTAMPTZ,
    received_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (bid_price > 0),
    CHECK (ask_price > 0),
    CHECK (bid_quantity >= 0),
    CHECK (ask_quantity >= 0)
);

CREATE INDEX IF NOT EXISTS idx_market_quotes_received_at
    ON market_quotes(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_market_quotes_updated_at
    ON market_quotes(updated_at DESC);

CREATE TABLE IF NOT EXISTS route_market_snapshots (
    route_id BIGINT PRIMARY KEY REFERENCES strategy_routes(id) ON DELETE CASCADE,
    spot_bid NUMERIC(38,18),
    spot_ask NUMERIC(38,18),
    futures_bid NUMERIC(38,18),
    futures_ask NUMERIC(38,18),
    spot_spread_rate NUMERIC(38,18),
    futures_spread_rate NUMERIC(38,18),
    entry_basis_rate NUMERIC(38,18),
    captured_at TIMESTAMPTZ NOT NULL,
    data_quality TEXT NOT NULL CHECK (data_quality IN ('FRESH', 'STALE', 'INVALID')),
    spot_quote_age_seconds NUMERIC(20,6),
    futures_quote_age_seconds NUMERIC(20,6),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_route_market_snapshots_basis
    ON route_market_snapshots(entry_basis_rate DESC);
CREATE INDEX IF NOT EXISTS idx_route_market_snapshots_quality
    ON route_market_snapshots(data_quality, captured_at DESC);
