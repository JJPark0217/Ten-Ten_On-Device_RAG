"""Initialize the management server SQLite schema."""
from __future__ import annotations

from pathlib import Path

from .database import connect_database


def initialize_database(
    database_path: str | Path,
    schema_path: str | Path | None = None,
) -> None:
    schema = Path(schema_path) if schema_path else Path(__file__).with_name("schema.sql")
    if not schema.is_file():
        raise FileNotFoundError(f"DB schema 파일이 없습니다: {schema}")

    connection = connect_database(database_path)
    try:
        connection.executescript(schema.read_text(encoding="utf-8"))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
