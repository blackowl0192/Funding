from pathlib import Path

import pytest

from funding_terminal.db.migrations import (
    check_schema_compatibility,
    validate_schema_versions,
)
from funding_terminal.domain.errors import DatabaseUnavailableError


def test_matching_schema_is_accepted() -> None:
    validate_schema_versions(range(1, 11), range(1, 11))


def test_newer_schema_is_rejected_even_for_migrations() -> None:
    with pytest.raises(DatabaseUnavailableError, match="unsupported migrations: 7, 8, 9, 10"):
        validate_schema_versions(range(1, 7), range(1, 11), require_current=False)


def test_pending_migrations_block_runtime_but_allow_upgrade() -> None:
    with pytest.raises(DatabaseUnavailableError, match="migrations missing"):
        validate_schema_versions(range(1, 11), range(1, 7))
    validate_schema_versions(range(1, 11), range(1, 7), require_current=False)


def test_gaps_in_applied_history_are_rejected() -> None:
    with pytest.raises(DatabaseUnavailableError, match="history has gaps"):
        validate_schema_versions(range(1, 4), (1, 3), require_current=False)


@pytest.mark.asyncio
async def test_missing_schema_has_an_actionable_error() -> None:
    class EmptyDb:
        async def fetchval(self, query: str) -> bool:
            return False

    with pytest.raises(DatabaseUnavailableError, match="schema is missing"):
        await check_schema_compatibility(EmptyDb(), Path("migrations"))  # type: ignore[arg-type]


@pytest.mark.parametrize("last,accepted", [(14, False), (15, True), (16, True), (17, False)])
async def test_registration_migration_is_optional_but_old_and_unknown_are_strict(last, accepted):
    class Db:
        async def fetchval(self, query):
            return True

        async def fetch(self, query):
            return [{"version": v} for v in range(1, last + 1)]

    if accepted:
        await check_schema_compatibility(Db(), Path("migrations"))
    else:
        with pytest.raises(DatabaseUnavailableError):
            await check_schema_compatibility(Db(), Path("migrations"))
