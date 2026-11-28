ALTER TABLE public_api_budget
    ADD COLUMN blocked_until TIMESTAMPTZ NOT NULL DEFAULT 'epoch';
