ALTER TABLE trading_settings
    ADD COLUMN IF NOT EXISTS candidate_history_days INTEGER NOT NULL DEFAULT 14,
    ADD COLUMN IF NOT EXISTS candidate_min_mean_funding_rate NUMERIC(18,12) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS candidate_min_median_funding_rate NUMERIC(18,12) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS candidate_min_positive_ratio NUMERIC(10,8) NOT NULL DEFAULT 0.70,
    ADD COLUMN IF NOT EXISTS candidate_min_stability_score NUMERIC(10,4) NOT NULL DEFAULT 60,
    ADD COLUMN IF NOT EXISTS candidate_min_funding_events INTEGER NOT NULL DEFAULT 30,
    ADD COLUMN IF NOT EXISTS candidate_allow_current_negative BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS candidate_max_current_negative_rate NUMERIC(18,12)
        NOT NULL DEFAULT -0.0001,
    ADD COLUMN IF NOT EXISTS candidate_require_good_data_quality BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS candidate_bootstrap_history_days INTEGER NOT NULL DEFAULT 30;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_candidate_history_days_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_candidate_history_days_valid
            CHECK (candidate_history_days IN (7, 14, 30));
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_candidate_bootstrap_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_candidate_bootstrap_valid
            CHECK (
                candidate_bootstrap_history_days >= candidate_history_days
                AND candidate_bootstrap_history_days > 0
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_candidate_rates_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_candidate_rates_valid
            CHECK (
                candidate_min_mean_funding_rate >= 0
                AND candidate_min_median_funding_rate >= 0
                AND candidate_max_current_negative_rate <= 0
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_candidate_positive_ratio_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_candidate_positive_ratio_valid
            CHECK (
                candidate_min_positive_ratio >= 0
                AND candidate_min_positive_ratio <= 1
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_candidate_score_inputs_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_candidate_score_inputs_valid
            CHECK (
                candidate_min_stability_score >= 0
                AND candidate_min_stability_score <= 100
                AND candidate_min_funding_events > 0
            );
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS funding_candidate_refresh_runs (
    id BIGSERIAL PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    assets_discovered INTEGER NOT NULL DEFAULT 0,
    assets_with_routes INTEGER NOT NULL DEFAULT 0,
    venues_evaluated INTEGER NOT NULL DEFAULT 0,
    eligible_assets INTEGER NOT NULL DEFAULT 0,
    ready_for_analysis INTEGER NOT NULL DEFAULT 0,
    rejected_assets INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    errors TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS funding_candidate_venue_evaluations (
    id BIGSERIAL PRIMARY KEY,
    symbol_id BIGINT NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    futures_instrument_id BIGINT NOT NULL REFERENCES exchange_instruments(id) ON DELETE CASCADE,
    futures_exchange TEXT NOT NULL,
    futures_symbol TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'DISCOVERED',
            'REJECTED',
            'FUNDING_ELIGIBLE',
            'READY_FOR_ANALYSIS',
            'DATA_UNAVAILABLE'
        )
    ),
    rejection_reason TEXT CHECK (
        rejection_reason IS NULL
        OR rejection_reason IN (
            'NO_AVAILABLE_ROUTE',
            'INSUFFICIENT_FUNDING_HISTORY',
            'MEAN_FUNDING_TOO_LOW',
            'MEDIAN_FUNDING_TOO_LOW',
            'POSITIVE_RATIO_TOO_LOW',
            'STABILITY_TOO_LOW',
            'CURRENT_FUNDING_TOO_NEGATIVE',
            'POOR_DATA_QUALITY',
            'NO_ELIGIBLE_FUTURES_VENUE',
            'DATA_UNAVAILABLE'
        )
    ),
    reliability TEXT NOT NULL CHECK (reliability IN ('HIGH', 'MEDIUM', 'LOW')),
    funding_score NUMERIC(10,4) NOT NULL,
    stability_component NUMERIC(10,4) NOT NULL,
    positive_ratio_component NUMERIC(10,4) NOT NULL,
    funding_strength_component NUMERIC(10,4) NOT NULL,
    trend_component NUMERIC(10,4) NOT NULL,
    current_funding_rate NUMERIC(38,18),
    mean_funding_rate NUMERIC(38,18),
    median_funding_rate NUMERIC(38,18),
    positive_ratio NUMERIC(10,8),
    stability_score NUMERIC(10,4),
    trend TEXT,
    data_quality TEXT,
    funding_event_count INTEGER NOT NULL DEFAULT 0,
    evaluated_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(symbol_id, futures_instrument_id)
);

CREATE INDEX IF NOT EXISTS idx_candidate_venue_status_score
    ON funding_candidate_venue_evaluations(status, funding_score DESC);

CREATE TABLE IF NOT EXISTS funding_candidates (
    id BIGSERIAL PRIMARY KEY,
    symbol_id BIGINT NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    base_asset TEXT NOT NULL,
    best_futures_instrument_id BIGINT REFERENCES exchange_instruments(id) ON DELETE SET NULL,
    best_futures_exchange TEXT,
    best_futures_symbol TEXT,
    status TEXT NOT NULL CHECK (
        status IN (
            'DISCOVERED',
            'REJECTED',
            'FUNDING_ELIGIBLE',
            'READY_FOR_ANALYSIS',
            'DATA_UNAVAILABLE'
        )
    ),
    rejection_reason TEXT CHECK (
        rejection_reason IS NULL
        OR rejection_reason IN (
            'NO_AVAILABLE_ROUTE',
            'INSUFFICIENT_FUNDING_HISTORY',
            'MEAN_FUNDING_TOO_LOW',
            'MEDIAN_FUNDING_TOO_LOW',
            'POSITIVE_RATIO_TOO_LOW',
            'STABILITY_TOO_LOW',
            'CURRENT_FUNDING_TOO_NEGATIVE',
            'POOR_DATA_QUALITY',
            'NO_ELIGIBLE_FUTURES_VENUE',
            'DATA_UNAVAILABLE'
        )
    ),
    reliability TEXT NOT NULL CHECK (reliability IN ('HIGH', 'MEDIUM', 'LOW')),
    funding_score NUMERIC(10,4) NOT NULL,
    stability_component NUMERIC(10,4) NOT NULL,
    positive_ratio_component NUMERIC(10,4) NOT NULL,
    funding_strength_component NUMERIC(10,4) NOT NULL,
    trend_component NUMERIC(10,4) NOT NULL,
    current_funding_rate NUMERIC(38,18),
    mean_funding_rate NUMERIC(38,18),
    median_funding_rate NUMERIC(38,18),
    positive_ratio NUMERIC(10,8),
    stability_score NUMERIC(10,4),
    trend TEXT,
    funding_event_count INTEGER NOT NULL DEFAULT 0,
    available_routes_count INTEGER NOT NULL DEFAULT 0,
    analysis_ready_routes_count INTEGER NOT NULL DEFAULT 0,
    evaluated_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(symbol_id),
    UNIQUE(base_asset)
);

CREATE INDEX IF NOT EXISTS idx_funding_candidates_status_score
    ON funding_candidates(status, funding_score DESC);

CREATE INDEX IF NOT EXISTS idx_funding_candidates_base_asset
    ON funding_candidates(base_asset);
