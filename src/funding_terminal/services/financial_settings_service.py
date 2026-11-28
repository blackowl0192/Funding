from __future__ import annotations

from collections.abc import Sequence

from funding_terminal.db.database import Database
from funding_terminal.domain.models import TradingSettings
from funding_terminal.domain.routes import ExchangeCapitalAllocation, FeeSchedule
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    FeeScheduleRepository,
)
from funding_terminal.repositories.settings_repository import SettingsRepository


async def save_financial_settings(
    db: Database,
    settings: TradingSettings,
    schedules: Sequence[FeeSchedule],
    allocations: Sequence[ExchangeCapitalAllocation],
) -> None:
    async with db.transaction() as connection:
        await connection.execute("SELECT pg_advisory_xact_lock(741203)")
        await SettingsRepository(connection).update(settings)
        fee_repo = FeeScheduleRepository(connection)
        for schedule in schedules:
            await fee_repo.update_schedule(schedule)
        allocation_repo = CapitalAllocationRepository(connection)
        for allocation in allocations:
            await allocation_repo.update_allocation(allocation)
