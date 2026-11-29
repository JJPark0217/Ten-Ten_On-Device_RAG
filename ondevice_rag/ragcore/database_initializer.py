'''Schema-driven SQLite initialization shared by the server and device.'''
from __future__ import annotations

import re
from pathlib import Path

from .database import database_connection, get_user_version

_SCHEMA_VERSION_DIRECTIVE = re.compile(
    r"^\s*PRAGMA\s+user_version\s*=\s*(\d+)\s*;?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _schema_version(schema_sql: str) -> int | None:
    """Return the version declared by a schema, or None for an unversioned schema."""
    matches = _SCHEMA_VERSION_DIRECTIVE.findall(schema_sql)
    if len(matches) > 1:
        raise ValueError("DB schema must declare PRAGMA user_version at most once")
    return int(matches[0]) if matches else None


def initialize_database(
    database_path: str | Path,
    schema_path: str | Path,
    *,
    timeout: float = 10.0,
) -> None:
    """Initialize a database from its caller-supplied schema.

    Versioned schemas are applied transactionally. An older application refuses
    to open a database whose user_version is newer than the schema it supports.
    Unversioned schemas (including the device schema until it declares a version)
    retain the previous initialization behavior.
    """
    schema_file = Path(schema_path)
    if not schema_file.is_file():
        raise FileNotFoundError(f'DB schema 파일이 없습니다: {schema_file}')

    schema_sql = schema_file.read_text(encoding='utf-8')
    if not schema_sql.strip():
        raise ValueError(f'DB schema 파일이 비어 있습니다: {schema_file}')

    target_version = _schema_version(schema_sql)
    with database_connection(database_path, timeout=timeout) as connection:
        if target_version is not None:
            current_version = get_user_version(connection)
            if current_version > target_version:
                raise RuntimeError(
                    f"DB schema version {current_version} is newer than this application supports "
                    f"({target_version})"
                )

        connection.executescript('BEGIN;\n' + schema_sql + '\nCOMMIT;')

        if target_version is not None and get_user_version(connection) != target_version:
            raise RuntimeError("DB schema initialization did not apply the declared user_version")
