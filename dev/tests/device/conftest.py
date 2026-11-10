"""단말기 저장소 테스트 공통 fixture. 실제 storage/schema.sql로 SQLite DB를 만든다.

PR #8의 ragcore.database(connect_database, database_connection)가 머지되기 전이라,
같은 동작(PRAGMA, commit/rollback/close)을 여기서 흉내 낸다. 머지되면 이 파일의 연결 생성만 바꾸면 된다.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest

SCHEMA_PATH = Path(__file__).resolve().parents[3] / "ondevice_rag" / "device" / "storage" / "schema.sql"


def open_connection(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    """스키마가 적용된 메모리 DB 연결. 테스트가 직접 commit/rollback을 시험할 수 있다."""
    connection = open_connection(":memory:")
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    yield connection
    connection.close()


@pytest.fixture
def db_path(tmp_path) -> Path:
    """스키마가 적용된 파일 DB 경로. 연결을 여러 번 열어도 같은 DB를 본다."""
    path = tmp_path / "device.sqlite3"
    connection = open_connection(path)
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    connection.commit()
    connection.close()
    return path


@pytest.fixture
def connect(db_path) -> Callable[[], AbstractContextManager[sqlite3.Connection]]:
    """database_connection(path)와 같은 동작: 정상 종료면 commit, 예외면 rollback, 끝나면 close."""

    @contextmanager
    def _connect() -> Iterator[sqlite3.Connection]:
        connection = open_connection(db_path)
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    return _connect
