from __future__ import annotations

from funding_terminal.domain.funding import (
    DEFAULT_CURRENT_FUNDING_STALE_SECONDS,
    FUNDING_CLOCK_TOLERANCE_SECONDS,
)


def funding_inputs_current_sql(
    instrument_sql: str,
    *,
    window_sql: str = "14",
    evaluated_sql: str | None = None,
    rate_sql: str | None = None,
    current_stale_seconds: int = DEFAULT_CURRENT_FUNDING_STALE_SECONDS,
) -> str:
    """Build a correlated predicate using trusted repository expressions only."""
    if current_stale_seconds <= 0:
        raise ValueError("current funding TTL must be positive")
    evaluated = f"AND fs.calculated_at <= {evaluated_sql}" if evaluated_sql else ""
    same_rate = f"AND fc.last_funding_rate IS NOT DISTINCT FROM {rate_sql}" if rate_sql else ""
    return f"""
        EXISTS (
            SELECT 1 FROM funding_current fc
            JOIN funding_statistics fs ON fs.futures_instrument_id=fc.futures_instrument_id
                AND fs.window_days=({window_sql})
            WHERE fc.futures_instrument_id=({instrument_sql})
              AND fc.updated_at >= NOW() - {int(current_stale_seconds)} * interval '1 second'
              AND fc.updated_at <= NOW() + {FUNDING_CLOCK_TOLERANCE_SECONDS} * interval '1 second'
              AND fc.next_funding_time >=
                  NOW() - {FUNDING_CLOCK_TOLERANCE_SECONDS} * interval '1 second'
              AND fc.last_funding_rate > '-Infinity'::numeric
              AND fc.last_funding_rate < 'Infinity'::numeric
              AND fc.funding_interval_hours > 0
              AND fc.funding_interval_hours < 'Infinity'::numeric
              AND EXTRACT(epoch FROM fc.next_funding_time-fc.updated_at)
                  <= fc.funding_interval_hours * 3600 + {FUNDING_CLOCK_TOLERANCE_SECONDS}
              AND fs.data_quality IN ('GOOD', 'PARTIAL')
              AND fs.event_count >= 2
              AND fs.mean_rate > '-Infinity'::numeric AND fs.mean_rate < 'Infinity'::numeric
              AND fs.median_rate > '-Infinity'::numeric AND fs.median_rate < 'Infinity'::numeric
              AND fs.estimated_events_per_day > 0
              AND fs.estimated_events_per_day < 'Infinity'::numeric
              AND (fs.funding_interval_hours IS NULL
                   OR (fs.funding_interval_hours > '-Infinity'::numeric
                       AND fs.funding_interval_hours < 'Infinity'::numeric))
              AND fc.funding_interval_hours = CASE WHEN fs.funding_interval_hours > 0
                    THEN fs.funding_interval_hours
                    ELSE 24 / NULLIF(fs.estimated_events_per_day, 0) END
              AND fs.last_event_at <=
                  NOW() + {FUNDING_CLOCK_TOLERANCE_SECONDS} * interval '1 second'
              AND fs.calculated_at <=
                  NOW() + {FUNDING_CLOCK_TOLERANCE_SECONDS} * interval '1 second'
              AND EXTRACT(epoch FROM NOW()-LEAST(fs.last_event_at, fs.calculated_at))
                  <= fc.funding_interval_hours * 3600 + 300
              AND fs.last_event_at IS NOT NULL
              {evaluated}
              {same_rate}
        )
    """
