"""Server-specific wrapper around the shared schema initializer."""
from __future__ import annotations

from pathlib import Path

from ondevice_rag.ragcore.database_initializer import initialize_database as _initialize


def initialize_database(database_path: str | Path) -> None:
    schema_path = Path(__file__).with_name("schema.sql")
    _initialize(database_path, schema_path)
