"""서버 저장소 테스트 공통 fixture. 실제 server/storage/schema.sql을 ragcore.database.connect_database 연결에 적용한다."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from ondevice_rag.ragcore.database import connect_database

SCHEMA_PATH = Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"


@pytest.fixture
def schema_path() -> Path:
    return SCHEMA_PATH


@pytest.fixture
def schema_sql() -> str:
    return SCHEMA_PATH.read_text(encoding="utf-8")


@pytest.fixture
def conn(schema_sql: str) -> Iterator[sqlite3.Connection]:
    """스키마가 적용된 메모리 DB 연결."""
    connection = connect_database(":memory:")
    connection.executescript(schema_sql)
    yield connection
    connection.close()
