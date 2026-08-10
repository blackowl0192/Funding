ALTER TABLE trading_settings
    ADD COLUMN IF NOT EXISTS exit_negative_events_threshold INTEGER NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS exit_min_positive_persistence NUMERIC(10,8) NOT NULL DEFAULT 0.50,
    ADD COLUMN IF NOT EXISTS exit_short_window_events INTEGER NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS watch_short_mean_threshold NUMERIC(18,12) NOT NULL DEFAULT 0.00005,
    ADD COLUMN IF NOT EXISTS funding_trend_tolerance_rate NUMERIC(18,12) NOT NULL DEFAULT 0.00005;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_exit_negative_events_positive'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_exit_negative_events_positive
            CHECK (exit_negative_events_threshold > 0);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_exit_short_window_positive'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_exit_short_window_positive
            CHECK (exit_short_window_events > 0);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_exit_persistence_valid'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_exit_persistence_valid
            CHECK (
                exit_min_positive_persistence >= 0
                AND exit_min_positive_persistence <= 1
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'trading_settings_exit_rates_non_negative'
    ) THEN
        ALTER TABLE trading_settings
            ADD CONSTRAINT trading_settings_exit_rates_non_negative
            CHECK (
                watch_short_mean_threshold >= 0
                AND funding_trend_tolerance_rate >= 0
            );
    END IF;
END $$;
