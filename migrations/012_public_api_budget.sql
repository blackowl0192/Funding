CREATE TABLE public_api_budget (
    exchange TEXT PRIMARY KEY,
    next_allowed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
