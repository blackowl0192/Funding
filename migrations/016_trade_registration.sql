-- Additive manual registration only. Apply to verification DB first.
CREATE TABLE trade_forecasts (
    id UUID PRIMARY KEY,
    schema_version INTEGER NOT NULL CHECK (schema_version = 1),
    symbol_id BIGINT NOT NULL REFERENCES symbols(id) ON DELETE RESTRICT,
    route_id BIGINT NOT NULL REFERENCES strategy_routes(id) ON DELETE RESTRICT,
    spot_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE RESTRICT,
    futures_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE RESTRICT,
    asset TEXT NOT NULL,
    calculated_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    configuration_revision BIGINT NOT NULL,
    saved_at TIMESTAMPTZ NOT NULL,
    snapshot JSONB NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
    payload_hash TEXT NOT NULL
);

CREATE TABLE trades (
    id BIGSERIAL PRIMARY KEY,
    forecast_id UUID NOT NULL UNIQUE REFERENCES trade_forecasts(id) ON DELETE RESTRICT,
    request_id UUID NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    symbol_id BIGINT NOT NULL REFERENCES symbols(id) ON DELETE RESTRICT,
    route_id BIGINT NOT NULL REFERENCES strategy_routes(id) ON DELETE RESTRICT,
    base_asset TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('INCOMPLETE', 'ACTIVE', 'CLOSED')),
    total_budget NUMERIC(38,18) NOT NULL CHECK (total_budget > 0),
    reserve NUMERIC(38,18) NOT NULL CHECK (reserve >= 0),
    reserve_allocations JSONB NOT NULL,
    used_capital NUMERIC(38,18),
    entry_basis NUMERIC(38,18),
    delta_quantity NUMERIC(38,18) NOT NULL,
    mismatch_rate NUMERIC(38,18),
    hedge_quality TEXT NOT NULL CHECK (hedge_quality IN ('MATCHED', 'MISMATCH', 'INCOMPLETE')),
    hedge_tolerance NUMERIC(38,18) NOT NULL CHECK (hedge_tolerance >= 0),
    opened_at TIMESTAMPTZ NOT NULL,
    hedge_completed_at TIMESTAMPTZ,
    registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reason TEXT NOT NULL,
    comment TEXT NOT NULL,
    actual_snapshot JSONB NOT NULL,
    analysis_snapshot JSONB NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Enforces a singleton even across processes and concurrent transactions.
CREATE UNIQUE INDEX uq_trades_single_unfinished ON trades ((TRUE))
    WHERE status IN ('ACTIVE', 'INCOMPLETE');

CREATE TABLE trade_legs (
    id BIGSERIAL PRIMARY KEY,
    trade_id BIGINT NOT NULL REFERENCES trades(id) ON DELETE RESTRICT,
    exchange_id SMALLINT NOT NULL REFERENCES exchanges(id) ON DELETE RESTRICT,
    instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE RESTRICT,
    market_type TEXT NOT NULL CHECK (market_type IN ('SPOT', 'PERPETUAL')),
    direction TEXT NOT NULL CHECK (
        (market_type = 'SPOT' AND direction = 'LONG') OR
        (market_type = 'PERPETUAL' AND direction = 'SHORT')),
    quantity NUMERIC(38,18) NOT NULL CHECK (quantity > 0),
    net_quantity NUMERIC(38,18) NOT NULL CHECK (net_quantity > 0 AND net_quantity <= quantity),
    contracts NUMERIC(38,18),
    entry_price NUMERIC(38,18) NOT NULL CHECK (entry_price > 0),
    notional NUMERIC(38,18) NOT NULL CHECK (notional > 0),
    margin NUMERIC(38,18) CHECK (margin > 0),
    leverage NUMERIC(20,8) CHECK (leverage BETWEEN 1 AND 125),
    margin_mode TEXT CHECK (margin_mode IN ('CROSS', 'ISOLATED')),
    fee_amount NUMERIC(38,18) CHECK (fee_amount >= 0),
    fee_currency TEXT,
    fee_usdt NUMERIC(38,18) CHECK (fee_usdt >= 0),
    fee_conversion_rate NUMERIC(38,18) CHECK (fee_conversion_rate > 0),
    fee_conversion_source TEXT,
    fee_conversion_at TIMESTAMPTZ,
    opened_at TIMESTAMPTZ NOT NULL,
    liquidation_price NUMERIC(38,18) CHECK (liquidation_price > 0),
    order_id TEXT,
    execution_complete BOOLEAN NOT NULL,
    UNIQUE(trade_id, market_type),
    CHECK (fee_amount IS NULL OR fee_currency IS NOT NULL),
    CHECK (market_type <> 'PERPETUAL' OR net_quantity = quantity)
);

CREATE TABLE trade_events (
    id BIGSERIAL PRIMARY KEY,
    trade_id BIGINT NOT NULL REFERENCES trades(id) ON DELETE RESTRICT,
    request_id UUID NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('REGISTERED', 'CORRECTED')),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    previous_values JSONB,
    new_values JSONB NOT NULL,
    comment TEXT NOT NULL
);
CREATE INDEX idx_trade_events_trade_time ON trade_events(trade_id, occurred_at, id);
CREATE INDEX idx_trade_forecasts_saved ON trade_forecasts(saved_at DESC);

CREATE FUNCTION protect_trade_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Trade forecast and audit history are immutable'
        USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER trade_forecasts_immutable BEFORE UPDATE OR DELETE ON trade_forecasts
    FOR EACH ROW EXECUTE FUNCTION protect_trade_history();
CREATE TRIGGER trade_events_immutable BEFORE UPDATE OR DELETE ON trade_events
    FOR EACH ROW EXECUTE FUNCTION protect_trade_history();

CREATE FUNCTION protect_registered_route() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.forecast_id IS DISTINCT FROM OLD.forecast_id OR
       NEW.symbol_id IS DISTINCT FROM OLD.symbol_id OR
       NEW.route_id IS DISTINCT FROM OLD.route_id OR
       NEW.base_asset IS DISTINCT FROM OLD.base_asset OR
       NEW.request_id IS DISTINCT FROM OLD.request_id OR
       NEW.request_hash IS DISTINCT FROM OLD.request_hash OR
       NEW.registered_at IS DISTINCT FROM OLD.registered_at THEN
        RAISE EXCEPTION 'Registered route and original forecast cannot be replaced'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trades_route_immutable BEFORE UPDATE ON trades
    FOR EACH ROW EXECUTE FUNCTION protect_registered_route();
