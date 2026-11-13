'Schema-driven SQLite initialization shared by server and device.'
from __future__ import annotations

from pathlib import Path

from .database import database_connection


def initialize_database(
    database_path: str | Path,
    schema_path: str | Path,
    *,
    timeout: float = 10.0,
) -> None:
    '''Initialize the database using the schema supplied by the caller.

    schema_path is required so this shared module never assumes that the
    server schema is also suitable for the device.
    '''
    schema_file = Path(schema_path)
    if not schema_file.is_file():
        raise FileNotFoundError(f'DB schema 파일이 없습니다: {schema_file}')

    schema_sql = schema_file.read_text(encoding='utf-8')
    if not schema_sql.strip():
        raise ValueError(f'DB schema 파일이 비어 있습니다: {schema_file}')

    with database_connection(database_path, timeout=timeout) as connection:
        connection.executescript('BEGIN;\n' + schema_sql + '\nCOMMIT;')
