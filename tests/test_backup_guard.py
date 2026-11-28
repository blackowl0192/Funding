import pytest

from scripts.verify_database_backup import validate_restore_target


@pytest.mark.parametrize("target", ["funding_terminal", "postgres", "funding_terminal_verify_../x"])
def test_restore_cannot_target_existing_application_databases(target: str) -> None:
    with pytest.raises(ValueError):
        validate_restore_target("funding_terminal", target)


def test_restore_cannot_target_source_even_with_verification_prefix() -> None:
    with pytest.raises(ValueError):
        validate_restore_target(
            "funding_terminal_verify_existing", "funding_terminal_verify_existing"
        )


def test_new_verification_database_is_allowed() -> None:
    validate_restore_target("funding_terminal", "funding_terminal_verify_20261128_abcd")
