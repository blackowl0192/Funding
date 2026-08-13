CREATE TABLE IF NOT EXISTS opportunity_refresh_runs (
    id BIGSERIAL PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    candidate_limit INTEGER NOT NULL DEFAULT 30,
    holding_days NUMERIC(10,4) NOT NULL DEFAULT 7,
    candidates_scanned INTEGER NOT NULL DEFAULT 0,
    routes_considered INTEGER NOT NULL DEFAULT 0,
    routes_prefiltered INTEGER NOT NULL DEFAULT 0,
    routes_analyzed INTEGER NOT NULL DEFAULT 0,
    opportunities_positive INTEGER NOT NULL DEFAULT 0,
    opportunities_negative INTEGER NOT NULL DEFAULT 0,
    unavailable INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    duration_seconds NUMERIC(18,6),
    errors TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS route_opportunities (
    route_id BIGINT PRIMARY KEY REFERENCES strategy_routes(id) ON DELETE CASCADE,
    asset TEXT NOT NULL,
    spot_exchange TEXT NOT NULL,
    futures_exchange TEXT NOT NULL,
    funding_score NUMERIC(10,4) NOT NULL DEFAULT 0,
    funding_reliability TEXT NOT NULL DEFAULT 'LOW',
    current_funding NUMERIC(38,18),
    mean_14d NUMERIC(38,18),
    spot_vwap NUMERIC(38,18),
    futures_vwap NUMERIC(38,18),
    executable_basis NUMERIC(38,18),
    spot_slippage NUMERIC(38,18),
    futures_slippage NUMERIC(38,18),
    hedge_status TEXT NOT NULL,
    hedge_mismatch NUMERIC(38,18),
    spot_capital_used NUMERIC(38,18),
    futures_margin_used NUMERIC(38,18),
    futures_notional NUMERIC(38,18),
    expected_funding NUMERIC(38,18),
    total_fees NUMERIC(38,18),
    expected_net_result NUMERIC(38,18),
    return_on_used_capital NUMERIC(38,18),
    break_even_days NUMERIC(38,18),
    opportunity_score NUMERIC(10,4) NOT NULL DEFAULT 0,
    opportunity_status TEXT NOT NULL CHECK (
        opportunity_status IN ('STRONG', 'GOOD', 'MARGINAL', 'NEGATIVE', 'UNAVAILABLE')
    ),
    reason_codes TEXT[] NOT NULL DEFAULT '{}',
    net_component NUMERIC(10,4) NOT NULL DEFAULT 0,
    funding_component NUMERIC(10,4) NOT NULL DEFAULT 0,
    execution_component NUMERIC(10,4) NOT NULL DEFAULT 0,
    liquidity_component NUMERIC(10,4) NOT NULL DEFAULT 0,
    hedge_component NUMERIC(10,4) NOT NULL DEFAULT 0,
    evaluated_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_route_opportunities_score
    ON route_opportunities(opportunity_status, opportunity_score DESC, evaluated_at DESC);

CREATE INDEX IF NOT EXISTS idx_route_opportunities_asset
    ON route_opportunities(asset);

CREATE INDEX IF NOT EXISTS idx_route_opportunities_venues
    ON route_opportunities(spot_exchange, futures_exchange);
