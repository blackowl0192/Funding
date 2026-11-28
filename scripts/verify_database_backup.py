from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import asyncpg

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from funding_terminal.config import get_settings  # noqa: E402


def validate_restore_target(source: str, target: str) -> None:
    if source == target or not re.fullmatch(r"funding_terminal_verify_[a-z0-9_]+", target):
        raise ValueError("Restore requires a new funding_terminal_verify_* database.")


def postgres_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidates = sorted(
        (Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "PostgreSQL").glob(
            f"*/bin/{name}.exe"
        ),
        reverse=True,
    )
    if candidates:
        return str(candidates[0])
    raise RuntimeError(f"{name} is not installed.")


async def run_tool(*command: str, env: dict[str, str]) -> None:
    process = await asyncio.create_subprocess_exec(
        *command, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _stdout, stderr = await process.communicate()
    if process.returncode:
        # Tool diagnostics can contain connection details; do not print credentials or DSNs.
        raise RuntimeError(
            f"{Path(command[0]).name} failed (exit {process.returncode}, "
            f"{len(stderr)} diagnostic bytes)."
        )


async def table_counts(connection: asyncpg.Connection) -> dict[str, int]:
    tables = await connection.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    )
    counts = {}
    for row in tables:
        name = str(row["tablename"])
        identifier = '"' + name.replace('"', '""') + '"'
        counts[name] = int(await connection.fetchval(f"SELECT COUNT(*) FROM public.{identifier}"))
    return counts


async def verify_backup(backup_dir: Path) -> dict[str, object]:
    parsed = urlsplit(get_settings().database_url)
    source = unquote(parsed.path.lstrip("/"))
    if not source or not parsed.hostname:
        raise ValueError("DATABASE_URL must identify a PostgreSQL database.")
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    target = f"funding_terminal_verify_{stamp}_{uuid4().hex[:6]}"
    validate_restore_target(source, target)
    connection_args = {
        "host": parsed.hostname,
        "port": parsed.port or 5432,
        "user": unquote(parsed.username or "postgres"),
        "password": unquote(parsed.password or ""),
    }
    env = {
        **os.environ,
        "PGHOST": connection_args["host"],
        "PGPORT": str(connection_args["port"]),
        "PGUSER": connection_args["user"],
        "PGPASSWORD": connection_args["password"],
        "PGDATABASE": source,
    }
    await asyncio.to_thread(backup_dir.mkdir, parents=True, exist_ok=True)
    backup = backup_dir / f"funding_terminal_{stamp}_{target[-6:]}.backup"
    source_connection = await asyncpg.connect(
        **connection_args,
        database=source,
        timeout=10,
        server_settings={"default_transaction_read_only": "on"},
    )
    try:
        async with source_connection.transaction(isolation="repeatable_read", readonly=True):
            snapshot = await source_connection.fetchval("SELECT pg_export_snapshot()")
            counts = await table_counts(source_connection)
            versions = list(
                await source_connection.fetch(
                    "SELECT version, name FROM schema_migrations ORDER BY version"
                )
            )
            print("Creating a consistent read-only backup...", flush=True)
            await run_tool(
                postgres_tool("pg_dump"),
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                f"--snapshot={snapshot}",
                f"--file={backup}",
                env=env,
            )
    finally:
        await source_connection.close()

    admin = await asyncpg.connect(**connection_args, database="postgres", timeout=10)
    try:
        await admin.execute(f'CREATE DATABASE "{target}" TEMPLATE template0')
    finally:
        await admin.close()
    print(f"Restoring into the new verification database {target}...", flush=True)
    await run_tool(
        postgres_tool("pg_restore"),
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        f"--dbname={target}",
        str(backup),
        env={**env, "PGDATABASE": target},
    )
    restored = await asyncpg.connect(**connection_args, database=target, timeout=10)
    try:
        async with restored.transaction(isolation="repeatable_read", readonly=True):
            restored_counts = await table_counts(restored)
            restored_versions = list(
                await restored.fetch("SELECT version, name FROM schema_migrations ORDER BY version")
            )
        if restored_counts != counts or restored_versions != versions:
            raise RuntimeError("Restored row counts or migration history differ from the snapshot.")
    finally:
        await restored.close()
    result = {
        "verified_at": datetime.now(UTC).isoformat(),
        "backup_path": str(backup),
        "verification_database": target,
        "source_counts": counts,
        "restored_counts": restored_counts,
        "migrations": [dict(row) for row in versions],
        "verified": True,
    }
    report = await asyncio.to_thread(write_verification_report, backup, result)
    print(f"Verification succeeded. Report: {report}", flush=True)
    return result


def write_verification_report(backup: Path, result: dict[str, object]) -> Path:
    digest = hashlib.sha256()
    with backup.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    result["sha256"] = digest.hexdigest()
    report = backup.with_suffix(".json")
    report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Backup and verify restoration into a NEW database."
    )
    parser.add_argument("--backup-dir", type=Path, default=PROJECT_ROOT / "exports" / "backups")
    args = parser.parse_args()
    try:
        asyncio.run(verify_backup(args.backup_dir))
    except Exception as exc:
        print(f"Backup verification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
