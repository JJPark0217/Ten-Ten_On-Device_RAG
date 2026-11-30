'''Schema-driven SQLite initialization shared by the server and device.

Versioned schemas (`PRAGMA user_version = N` in the schema file) can be upgraded by migration files (ISS-178).
A migration file `NNNN_<description>.sql` in the schema's `migrations/` folder upgrades a database from version
NNNN-1 to NNNN. On start-up the missing migrations run in order, then the whole schema runs (CREATE ... IF NOT
EXISTS adds new tables and indexes and sets user_version), all in one transaction.

Rules for a migration file:
- It alone turns a version NNNN-1 database into the version NNNN shape (columns, rebuilt tables, new tables
  that it needs). The schema runs after it, so it must not rely on tables only the schema creates.
- No transaction statements (BEGIN, COMMIT, ROLLBACK, END TRANSACTION), no `PRAGMA user_version` and no
  `PRAGMA foreign_keys`: the initializer owns the transaction, the version and the foreign key setting.
- Foreign key enforcement is off while migrations run (a rebuilt table would otherwise fail on DROP), and
  `PRAGMA foreign_key_check` must come back empty before the transaction commits.
'''
from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

from .database import database_connection, get_user_version

logger = logging.getLogger(__name__)

_SCHEMA_VERSION_DIRECTIVE = re.compile(
    r"^\s*PRAGMA\s+user_version\s*=\s*(\d+)\s*;?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_MIGRATION_NAME = re.compile(r"^(\d{4})_[A-Za-z0-9_-]+\.sql$")
_FORBIDDEN_IN_MIGRATION = re.compile(
    r"^\s*(?:(?:BEGIN|COMMIT|ROLLBACK)(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?(?:\s+TRANSACTION)?\s*;"
    r"|END\s+TRANSACTION\b|PRAGMA\s+(?:user_version|foreign_keys)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_LEGACY_BASELINE_VERSION = 1


def _schema_version(schema_sql: str) -> int | None:
    """Return the version declared by a schema, or None for an unversioned schema."""
    matches = _SCHEMA_VERSION_DIRECTIVE.findall(schema_sql)
    if len(matches) > 1:
        raise ValueError("DB schema must declare PRAGMA user_version at most once")
    return int(matches[0]) if matches else None


def _load_migrations(folder: Path | None) -> dict[int, tuple[str, str]]:
    """{target version: (file name, SQL)} from `folder`. Invalid names or contents raise ValueError."""
    if folder is None or not folder.is_dir():
        return {}
    migrations: dict[int, tuple[str, str]] = {}
    for path in sorted(folder.glob("*.sql")):
        match = _MIGRATION_NAME.fullmatch(path.name)
        if not match:
            raise ValueError(f"DB 이관 파일 이름이 규칙(NNNN_설명.sql)에 맞지 않습니다: {path.name}")
        version = int(match.group(1))
        if version < 2:
            raise ValueError(f"DB 이관 파일 번호는 2 이상이어야 합니다(버전 1은 기준 스키마): {path.name}")
        if version in migrations:
            raise ValueError(f"DB 이관 파일 번호가 겹칩니다: {migrations[version][0]}, {path.name}")
        sql = path.read_text(encoding="utf-8")
        forbidden = _FORBIDDEN_IN_MIGRATION.search(sql)
        if forbidden:
            raise ValueError(
                f"DB 이관 파일에 쓸 수 없는 문장이 있습니다({forbidden.group(0).strip()}): {path.name}")
        if not sql.strip():
            raise ValueError(f"DB 이관 파일이 비어 있습니다: {path.name}")
        migrations[version] = (path.name, sql)
    return migrations


def _has_user_tables(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone()
    return row is not None


def _backup(connection: sqlite3.Connection, database_path: str | Path, version: int) -> Path | None:
    """Copy the database to `<db>.bak-v<version>` with the SQLite backup API (safe in WAL mode)."""
    if str(database_path) == ":memory:":
        return None
    target = Path(f"{database_path}.bak-v{version}")
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
    return target


def initialize_database(
    database_path: str | Path,
    schema_path: str | Path,
    *,
    timeout: float = 10.0,
    migrations_dir: str | Path | None = None,
) -> None:
    """Initialize a database from its caller-supplied schema.

    Versioned schemas are applied transactionally after any migrations the database still needs
    (module docstring). `migrations_dir` defaults to the `migrations/` folder next to the schema.
    An older application refuses to open a database whose user_version is newer than the schema it supports.
    A database made before schemas were versioned (user_version 0 with tables) is taken as version 1.
    Unversioned schemas retain the previous initialization behavior and ignore migrations. Both the server and
    the device schema declare a version (the device schema since ISS-178 ②).
    """
    schema_file = Path(schema_path)
    if not schema_file.is_file():
        raise FileNotFoundError(f'DB schema 파일이 없습니다: {schema_file}')

    schema_sql = schema_file.read_text(encoding='utf-8')
    if not schema_sql.strip():
        raise ValueError(f'DB schema 파일이 비어 있습니다: {schema_file}')

    target_version = _schema_version(schema_sql)
    if target_version is None:
        with database_connection(database_path, timeout=timeout) as connection:
            connection.executescript('BEGIN;\n' + schema_sql + '\nCOMMIT;')
        return

    folder = Path(migrations_dir) if migrations_dir is not None else schema_file.parent / "migrations"
    migrations = _load_migrations(folder)
    stale = sorted(v for v in migrations if v > target_version)
    if stale:
        raise ValueError(f"DB 이관 파일 번호가 스키마 버전({target_version})보다 큽니다: {stale}")

    with database_connection(database_path, timeout=timeout) as connection:
        current_version = get_user_version(connection)
        if current_version > target_version:
            raise RuntimeError(
                f"DB schema version {current_version} is newer than this application supports "
                f"({target_version})"
            )
        if current_version == target_version:
            # Already at this version. CREATE ... IF NOT EXISTS only reads the existing tables, so a deferred
            # transaction without the version directive avoids taking the write lock at every start (a stopping
            # process or a script holding the lock would otherwise fail start-up after the busy timeout).
            connection.executescript('BEGIN;\n' + _SCHEMA_VERSION_DIRECTIVE.sub('', schema_sql))
            return
        fresh = current_version == 0 and not _has_user_tables(connection)
        if current_version == 0 and not fresh:
            current_version = _LEGACY_BASELINE_VERSION
            if target_version == _LEGACY_BASELINE_VERSION:
                logger.warning("DB에 버전 표시가 없고 표가 있어 버전 %d로 표시합니다(이관 없음): %s",
                               _LEGACY_BASELINE_VERSION, database_path)
            else:
                logger.warning("DB에 버전 표시가 없고 표가 있어 버전 %d로 보고 이관합니다: %s",
                               _LEGACY_BASELINE_VERSION, database_path)
        needed = [] if fresh else list(range(current_version + 1, target_version + 1))
        missing = [v for v in needed if v not in migrations]
        if missing:
            raise RuntimeError(
                f"DB를 버전 {current_version}에서 {target_version}로 올릴 이관 파일이 없습니다: {missing}")

        script = schema_sql
        if needed:
            backup = _backup(connection, database_path, current_version)
            logger.warning("DB를 버전 %d에서 %d로 이관합니다(%s). 백업: %s", current_version, target_version,
                           ", ".join(migrations[v][0] for v in needed), backup)
            # A rebuilt table fails on DROP while foreign keys are enforced, and the setting cannot change
            # inside a transaction. foreign_key_check below replaces the per-statement checks.
            connection.execute("PRAGMA foreign_keys = OFF")
            script = "\n".join(migrations[v][1] for v in needed) + "\n" + schema_sql

        # No COMMIT here: the version and foreign keys are checked inside the open transaction, and
        # database_connection commits (or rolls everything back on an error).
        connection.executescript('BEGIN IMMEDIATE;\n' + script)
        if get_user_version(connection) != target_version:
            raise RuntimeError("DB schema initialization did not apply the declared user_version")
        if needed:
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"DB 이관 뒤 외래 키 위반이 있습니다: {[tuple(row) for row in violations[:5]]}")
