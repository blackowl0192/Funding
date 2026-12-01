from __future__ import annotations

from datetime import UTC, datetime

from funding_terminal.config import Settings
from funding_terminal.db.database import Database


async def readiness_snapshot(db: Database, settings: Settings) -> dict[str, object]:
    database_ok = await db.health_check()
    if not database_ok:
        return {"status": "degraded", "database": "error", "collector": "unknown"}
    heartbeat = await db.fetchrow("SELECT * FROM collector_jobs WHERE name='heartbeat'")
    observed = heartbeat["last_success_at"] if heartbeat else None
    age = (datetime.now(UTC) - observed).total_seconds() if observed else None
    worker_ok = bool(
        heartbeat
        and heartbeat["status"] == "RUNNING"
        and age is not None
        and 0 <= age <= max(settings.collector_poll_seconds * 3, 30)
    )
    jobs = await db.fetch(
        "SELECT name, status, last_success_at, next_run_at, duration_seconds, error "
        "FROM collector_jobs WHERE name <> 'heartbeat' ORDER BY name"
    )
    coverage = await db.fetchrow(
        """
        SELECT (SELECT COUNT(*) FROM funding_current) AS funding_venues,
               (SELECT MAX(updated_at) FROM funding_current) AS newest_funding_at,
               (SELECT COUNT(*) FROM exchange_fee_schedules
                    WHERE fee_review_required OR discount_rate <> 0) AS fees_to_review,
               (SELECT COUNT(*) FROM exchange_capital_allocations
                    WHERE enabled AND futures_leverage IN (1, 2)) AS configured_exchanges,
               (SELECT COUNT(*) FROM market_quotes WHERE NOT is_valid) AS invalid_quotes
        """
    )
    visible_jobs = [dict(job) for job in jobs]
    for job in visible_jobs:
        job["enabled"] = not (job["name"] == "ranking" and settings.simple_trading_mode)
        if not job["enabled"]:
            job["previous_status"], job["previous_error"] = job["status"], job["error"]
            job["status"], job["error"] = "DISABLED", None
    return {
        "status": ("ok" if worker_ok and not any(job["error"] for job in visible_jobs)
                   else "degraded"),
        "database": "ok",
        "collector": "running" if worker_ok else "stopped_or_stale",
        "heartbeat_age_seconds": age,
        "coverage": dict(coverage) if coverage else {},
        "jobs": visible_jobs,
        "simple_trading_mode": settings.simple_trading_mode,
    }
