CREATE TABLE IF NOT EXISTS exchanges (
    id SMALLSERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO exchanges(code, display_name, enabled)
VALUES
    ('BINANCE', 'Binance', TRUE),
    ('BYBIT', 'Bybit', TRUE)
ON CONFLICT (code) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    enabled = EXCLUDED.enabled,
    updated_at = NOW();

ALTER TABLE symbols
    ADD COLUMN IF NOT EXISTS quote_asset TEXT NOT NULL DEFAULT 'USDT';

CREATE TABLE IF NOT EXISTS exchange_instruments (
    id BIGSERIAL PRIMARY KEY,
    exchange_id SMALLINT NOT NULL REFERENCES exchanges(id) ON DELETE CASCADE,
    market_type TEXT NOT NULL CHECK (market_type IN ('SPOT', 'PERPETUAL')),
    exchange_symbol TEXT NOT NULL,
    base_asset TEXT NOT NULL,
    quote_asset TEXT NOT NULL,
    status TEXT,
    trading_allowed BOOLEAN NOT NULL,
    contract_type TEXT,
    margin_asset TEXT,
    price_tick_size NUMERIC(38,18),
    quantity_step_size NUMERIC(38,18),
    minimum_quantity NUMERIC(38,18),
    minimum_notional NUMERIC(38,18),
    metadata_updated_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(exchange_id, market_type, exchange_symbol)
);

CREATE INDEX IF NOT EXISTS idx_exchange_instruments_exchange_base
    ON exchange_instruments(exchange_id, base_asset);
CREATE INDEX IF NOT EXISTS idx_exchange_instruments_exchange_market_base
    ON exchange_instruments(exchange_id, market_type, base_asset);
CREATE INDEX IF NOT EXISTS idx_exchange_instruments_base_asset
    ON exchange_instruments(base_asset);
CREATE INDEX IF NOT EXISTS idx_exchange_instruments_quote_asset
    ON exchange_instruments(quote_asset);

INSERT INTO exchange_instruments (
    exchange_id,
    market_type,
    exchange_symbol,
    base_asset,
    quote_asset,
    status,
    trading_allowed,
    metadata_updated_at
)
SELECT e.id,
       'SPOT',
       s.spot_symbol,
       s.base_asset,
       COALESCE(s.quote_asset, 'USDT'),
       s.spot_status,
       s.spot_status = 'TRADING',
       COALESCE(s.last_checked_at, NOW())
FROM symbols s
JOIN exchanges e ON e.code = 'BINANCE'
WHERE s.spot_symbol IS NOT NULL
ON CONFLICT (exchange_id, market_type, exchange_symbol) DO UPDATE SET
    base_asset = EXCLUDED.base_asset,
    quote_asset = EXCLUDED.quote_asset,
    status = EXCLUDED.status,
    trading_allowed = EXCLUDED.trading_allowed,
    metadata_updated_at = EXCLUDED.metadata_updated_at,
    updated_at = NOW();

INSERT INTO exchange_instruments (
    exchange_id,
    market_type,
    exchange_symbol,
    base_asset,
    quote_asset,
    status,
    trading_allowed,
    contract_type,
    margin_asset,
    metadata_updated_at
)
SELECT e.id,
       'PERPETUAL',
       s.futures_symbol,
       s.base_asset,
       COALESCE(s.quote_asset, 'USDT'),
       s.futures_status,
       s.futures_status = 'TRADING',
       'PERPETUAL',
       'USDT',
       COALESCE(s.last_checked_at, NOW())
FROM symbols s
JOIN exchanges e ON e.code = 'BINANCE'
WHERE s.futures_symbol IS NOT NULL
ON CONFLICT (exchange_id, market_type, exchange_symbol) DO UPDATE SET
    base_asset = EXCLUDED.base_asset,
    quote_asset = EXCLUDED.quote_asset,
    status = EXCLUDED.status,
    trading_allowed = EXCLUDED.trading_allowed,
    contract_type = EXCLUDED.contract_type,
    margin_asset = EXCLUDED.margin_asset,
    metadata_updated_at = EXCLUDED.metadata_updated_at,
    updated_at = NOW();

ALTER TABLE funding_events
    ADD COLUMN IF NOT EXISTS exchange_id SMALLINT REFERENCES exchanges(id),
    ADD COLUMN IF NOT EXISTS futures_instrument_id BIGINT REFERENCES exchange_instruments(id);

UPDATE funding_events fe
SET exchange_id = e.id,
    futures_instrument_id = ei.id,
    source = CASE WHEN fe.source = 'BINANCE' THEN 'BINANCE_API' ELSE fe.source END
FROM exchanges e
JOIN exchange_instruments ei
    ON ei.exchange_id = e.id
   AND ei.market_type = 'PERPETUAL'
WHERE e.code = 'BINANCE'
  AND fe.futures_symbol = ei.exchange_symbol
  AND fe.exchange_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_events_exchange_symbol_time_unique
    ON funding_events(exchange_id, futures_symbol, funding_time)
    WHERE exchange_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_events_instrument_time_unique
    ON funding_events(futures_instrument_id, funding_time)
    WHERE futures_instrument_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_funding_events_exchange_time
    ON funding_events(exchange_id, funding_time DESC);
CREATE INDEX IF NOT EXISTS idx_funding_events_instrument_time
    ON funding_events(futures_instrument_id, funding_time DESC);

ALTER TABLE funding_current
    ADD COLUMN IF NOT EXISTS id BIGINT,
    ADD COLUMN IF NOT EXISTS exchange_id SMALLINT REFERENCES exchanges(id),
    ADD COLUMN IF NOT EXISTS futures_instrument_id BIGINT REFERENCES exchange_instruments(id);

CREATE SEQUENCE IF NOT EXISTS funding_current_id_seq OWNED BY funding_current.id;
UPDATE funding_current SET id = nextval('funding_current_id_seq') WHERE id IS NULL;
ALTER TABLE funding_current ALTER COLUMN id SET DEFAULT nextval('funding_current_id_seq');
ALTER TABLE funding_current ALTER COLUMN id SET NOT NULL;

UPDATE funding_current fc
SET exchange_id = e.id,
    futures_instrument_id = ei.id
FROM exchanges e
JOIN exchange_instruments ei
    ON ei.exchange_id = e.id
   AND ei.market_type = 'PERPETUAL'
WHERE e.code = 'BINANCE'
  AND fc.futures_symbol = ei.exchange_symbol
  AND fc.exchange_id IS NULL;

DO $$
DECLARE
    pk_name TEXT;
BEGIN
    SELECT conname
    INTO pk_name
    FROM pg_constraint
    WHERE conrelid = 'funding_current'::regclass
      AND contype = 'p';

    IF pk_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE funding_current DROP CONSTRAINT %I', pk_name);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'funding_current'::regclass
          AND conname = 'funding_current_pkey'
    ) THEN
        ALTER TABLE funding_current ADD CONSTRAINT funding_current_pkey PRIMARY KEY (id);
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_current_instrument_unique
    ON funding_current(futures_instrument_id)
    WHERE futures_instrument_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_current_legacy_symbol_unique
    ON funding_current(symbol_id)
    WHERE futures_instrument_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_funding_current_exchange
    ON funding_current(exchange_id, updated_at DESC);

ALTER TABLE funding_statistics
    ADD COLUMN IF NOT EXISTS exchange_id SMALLINT REFERENCES exchanges(id),
    ADD COLUMN IF NOT EXISTS futures_instrument_id BIGINT REFERENCES exchange_instruments(id);

UPDATE funding_statistics fs
SET exchange_id = fc.exchange_id,
    futures_instrument_id = fc.futures_instrument_id
FROM funding_current fc
WHERE fs.symbol_id = fc.symbol_id
  AND fs.exchange_id IS NULL;

DO $$
DECLARE
    constraint_name TEXT;
BEGIN
    SELECT conname
    INTO constraint_name
    FROM pg_constraint
    WHERE conrelid = 'funding_statistics'::regclass
      AND contype = 'u'
      AND conname = 'funding_statistics_symbol_id_window_days_key';

    IF constraint_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE funding_statistics DROP CONSTRAINT %I', constraint_name);
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_statistics_instrument_window_unique
    ON funding_statistics(futures_instrument_id, window_days)
    WHERE futures_instrument_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_statistics_legacy_symbol_window_unique
    ON funding_statistics(symbol_id, window_days)
    WHERE futures_instrument_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_funding_statistics_exchange_window_score
    ON funding_statistics(exchange_id, window_days, stability_score DESC);

ALTER TABLE funding_sync_state
    ADD COLUMN IF NOT EXISTS id BIGINT,
    ADD COLUMN IF NOT EXISTS exchange_id SMALLINT REFERENCES exchanges(id),
    ADD COLUMN IF NOT EXISTS futures_instrument_id BIGINT REFERENCES exchange_instruments(id);

CREATE SEQUENCE IF NOT EXISTS funding_sync_state_id_seq OWNED BY funding_sync_state.id;
UPDATE funding_sync_state SET id = nextval('funding_sync_state_id_seq') WHERE id IS NULL;
ALTER TABLE funding_sync_state ALTER COLUMN id SET DEFAULT nextval('funding_sync_state_id_seq');
ALTER TABLE funding_sync_state ALTER COLUMN id SET NOT NULL;

UPDATE funding_sync_state fss
SET exchange_id = fc.exchange_id,
    futures_instrument_id = fc.futures_instrument_id
FROM funding_current fc
WHERE fss.symbol_id = fc.symbol_id
  AND fss.exchange_id IS NULL;

DO $$
DECLARE
    pk_name TEXT;
BEGIN
    SELECT conname
    INTO pk_name
    FROM pg_constraint
    WHERE conrelid = 'funding_sync_state'::regclass
      AND contype = 'p';

    IF pk_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE funding_sync_state DROP CONSTRAINT %I', pk_name);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'funding_sync_state'::regclass
          AND conname = 'funding_sync_state_pkey'
    ) THEN
        ALTER TABLE funding_sync_state ADD CONSTRAINT funding_sync_state_pkey PRIMARY KEY (id);
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_sync_state_instrument_unique
    ON funding_sync_state(futures_instrument_id)
    WHERE futures_instrument_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_funding_sync_state_legacy_symbol_unique
    ON funding_sync_state(symbol_id)
    WHERE futures_instrument_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_funding_sync_state_exchange_success
    ON funding_sync_state(exchange_id, last_success_at DESC);

CREATE TABLE IF NOT EXISTS strategy_routes (
    id BIGSERIAL PRIMARY KEY,
    symbol_id BIGINT NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    spot_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE CASCADE,
    futures_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE CASCADE,
    execution_broker TEXT NOT NULL DEFAULT 'TIGER',
    route_status TEXT NOT NULL CHECK (route_status IN ('ACTIVE', 'INACTIVE', 'UNSUPPORTED')),
    route_eligible BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(spot_instrument_id, futures_instrument_id, execution_broker)
);

CREATE INDEX IF NOT EXISTS idx_strategy_routes_symbol
    ON strategy_routes(symbol_id);
CREATE INDEX IF NOT EXISTS idx_strategy_routes_futures
    ON strategy_routes(futures_instrument_id);
CREATE INDEX IF NOT EXISTS idx_strategy_routes_eligible
    ON strategy_routes(route_eligible);

CREATE TABLE IF NOT EXISTS exchange_fee_schedules (
    id BIGSERIAL PRIMARY KEY,
    execution_broker TEXT NOT NULL DEFAULT 'TIGER',
    exchange_id SMALLINT NOT NULL REFERENCES exchanges(id) ON DELETE CASCADE,
    market_type TEXT NOT NULL CHECK (market_type IN ('SPOT', 'PERPETUAL')),
    maker_base_fee NUMERIC(38,18) NOT NULL DEFAULT 0,
    taker_base_fee NUMERIC(38,18) NOT NULL DEFAULT 0,
    discount_rate NUMERIC(38,18) NOT NULL DEFAULT 0,
    rebate_rate NUMERIC(38,18),
    fee_review_required BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(execution_broker, exchange_id, market_type)
);

INSERT INTO exchange_fee_schedules (
    execution_broker,
    exchange_id,
    market_type,
    maker_base_fee,
    taker_base_fee,
    discount_rate,
    rebate_rate,
    fee_review_required
)
SELECT 'TIGER', e.id, 'SPOT',
       ts.spot_maker_base_fee,
       ts.spot_taker_base_fee,
       ts.fee_discount_rate,
       NULL,
       FALSE
FROM exchanges e
CROSS JOIN trading_settings ts
WHERE e.code = 'BINANCE' AND ts.id = 1
ON CONFLICT (execution_broker, exchange_id, market_type) DO NOTHING;

INSERT INTO exchange_fee_schedules (
    execution_broker,
    exchange_id,
    market_type,
    maker_base_fee,
    taker_base_fee,
    discount_rate,
    rebate_rate,
    fee_review_required
)
SELECT 'TIGER', e.id, 'PERPETUAL',
       ts.futures_maker_base_fee,
       ts.futures_taker_base_fee,
       ts.fee_discount_rate,
       NULL,
       FALSE
FROM exchanges e
CROSS JOIN trading_settings ts
WHERE e.code = 'BINANCE' AND ts.id = 1
ON CONFLICT (execution_broker, exchange_id, market_type) DO NOTHING;

INSERT INTO exchange_fee_schedules (
    execution_broker,
    exchange_id,
    market_type,
    maker_base_fee,
    taker_base_fee,
    discount_rate,
    rebate_rate,
    fee_review_required
)
SELECT 'TIGER', e.id, market_type, 0, 0, 0, NULL, TRUE
FROM exchanges e
CROSS JOIN (VALUES ('SPOT'), ('PERPETUAL')) AS markets(market_type)
WHERE e.code = 'BYBIT'
ON CONFLICT (execution_broker, exchange_id, market_type) DO NOTHING;

CREATE TABLE IF NOT EXISTS exchange_capital_allocations (
    id BIGSERIAL PRIMARY KEY,
    exchange_id SMALLINT NOT NULL REFERENCES exchanges(id) ON DELETE CASCADE,
    available_capital_usdt NUMERIC(38,18) NOT NULL DEFAULT 0,
    spot_budget_limit NUMERIC(38,18) NOT NULL DEFAULT 0,
    futures_margin_budget_limit NUMERIC(38,18) NOT NULL DEFAULT 0,
    reserve_usdt NUMERIC(38,18) NOT NULL DEFAULT 0,
    futures_leverage INTEGER NOT NULL DEFAULT 1,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(exchange_id)
);

INSERT INTO exchange_capital_allocations (
    exchange_id,
    available_capital_usdt,
    spot_budget_limit,
    futures_margin_budget_limit,
    reserve_usdt,
    futures_leverage,
    enabled
)
SELECT e.id,
       ts.total_capital,
       ts.spot_budget,
       ts.futures_margin_budget,
       ts.total_capital - ts.spot_budget - ts.futures_margin_budget,
       ts.futures_leverage,
       TRUE
FROM exchanges e
CROSS JOIN trading_settings ts
WHERE e.code = 'BINANCE' AND ts.id = 1
ON CONFLICT (exchange_id) DO NOTHING;

INSERT INTO exchange_capital_allocations (
    exchange_id,
    available_capital_usdt,
    spot_budget_limit,
    futures_margin_budget_limit,
    reserve_usdt,
    futures_leverage,
    enabled
)
SELECT e.id, 0, 0, 0, 0, 1, TRUE
FROM exchanges e
WHERE e.code = 'BYBIT'
ON CONFLICT (exchange_id) DO NOTHING;
