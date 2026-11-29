"""단말기 저장소 테스트 공통 fixture. 실제 storage/schema.sql로 SQLite DB를 만든다.

ragcore.database의 공통 연결 설정을 사용해 foreign_keys와 WAL을 포함한 실제 런타임 연결 동작을 시험한다.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database

SCHEMA_PATH = Path(__file__).resolve().parents[3] / "ondevice_rag" / "device" / "storage" / "schema.sql"


def open_connection(path: str | Path) -> sqlite3.Connection:
    return connect_database(path)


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
    initialize_database(path, SCHEMA_PATH)
    connection = open_connection(path)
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
