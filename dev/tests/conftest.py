from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database


@pytest.fixture
def server_database(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "db" / "server.sqlite3"
    schema = Path(__file__).resolve().parents[2] / "ondevice_rag" / "server" / "storage" / "schema.sql"
    initialize_database(db_path, schema)
    connection = connect_database(db_path)
    yield connection
    connection.close()
