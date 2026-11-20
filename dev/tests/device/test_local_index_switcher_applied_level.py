"""LocalIndexSwitcher.current_scope_at_applied_level(ISS-122) 테스트. 실제 schema.sql을 적용한 파일 DB로 확인한다.

단말기 질문 처리(D-17)는 등급(applied_level)과 검색 범위를 한 번에 읽는다. 따로 읽으면 두 읽기 사이에
commit_switch(D-25)가 끼어 (이전 등급 + 새 컬렉션 문서) 같은 조합이 나온다.
"""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher

from .conftest import open_connection

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"


@pytest.fixture
def switcher(connect) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect)


def put_doc(connect, doc_id, collection=OLD, level=1, status="ACTIVE") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status) VALUES (?, ?, ?, '1', ?, '공통', 1, ?)",
            (doc_id, collection, f"매뉴얼{doc_id}", level, status),
        )


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def delete_setting(connect, key) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM device_settings WHERE key = ?", (key,))


@pytest.fixture
def ready(connect):
    put_setting(connect, active_collection=OLD, db_version=7, applied_level=2)


def test_저장된_applied_level로_범위를_만들고_등급이_범위에_담긴다(switcher, connect, ready):
    put_doc(connect, 1, level=1)
    put_doc(connect, 2, level=2)
    put_doc(connect, 3, level=3)
    scope = switcher.current_scope_at_applied_level()
    assert scope is not None
    assert (scope.access_level, scope.collection, scope.db_version) == (2, OLD, 7)
    assert scope.doc_ids == frozenset({1, 2})                # 등급 3 문서는 뺀다


def test_같은_상태에서_current_scope와_같은_범위다(switcher, connect, ready):
    put_doc(connect, 1, level=1)
    put_doc(connect, 2, level=3)
    assert switcher.current_scope_at_applied_level() == switcher.current_scope(2)


def test_applied_level이_없으면_None이다(switcher, connect):
    put_setting(connect, active_collection=OLD, db_version=7)   # 첫 동기화 전·wipe_all 뒤
    put_doc(connect, 1)
    assert switcher.current_scope_at_applied_level() is None


def test_처음_실행이면_None이다(switcher):
    assert switcher.current_scope_at_applied_level() is None


def test_applied_level이_깨졌으면_경고를_한_번만_남기고_None이다(switcher, connect, ready, caplog):
    put_setting(connect, applied_level="abc")
    put_doc(connect, 1)
    with caplog.at_level(logging.WARNING):
        assert switcher.current_scope_at_applied_level() is None
        assert switcher.current_scope_at_applied_level() is None
    warnings = [r for r in caplog.records if "applied_level" in r.getMessage()]
    assert len(warnings) == 1 and "'abc'" in warnings[0].getMessage()
    put_setting(connect, applied_level="xyz")                   # 다른 깨진 값은 따로 남긴다
    with caplog.at_level(logging.WARNING):
        assert switcher.current_scope_at_applied_level() is None
    assert len([r for r in caplog.records if "applied_level" in r.getMessage()]) == 2


@pytest.mark.parametrize("applied_level", [None, "abc"])
def test_applied_level이_없거나_깨졌으면_db_version이_깨져도_None이다(switcher, connect, applied_level):
    """등급부터 해석한다. 지금까지는 등급이 없으면 범위를 계산하지 않고 '문서 없음'이 됐다(ISS-107)."""
    put_setting(connect, active_collection=OLD, db_version="깨짐")
    if applied_level is not None:
        put_setting(connect, applied_level=applied_level)
    assert switcher.current_scope_at_applied_level() is None


def test_applied_level이_정상이고_db_version이_깨졌으면_0으로_범위를_만든다(switcher, connect):
    """ISS-112: 질문은 버티고 무결성 검사(check_integrity)가 손상으로 보고한다."""
    put_setting(connect, active_collection=OLD, db_version="abc", applied_level=1)
    put_doc(connect, 1, level=1)
    scope = switcher.current_scope_at_applied_level()
    assert (scope.access_level, scope.db_version, scope.doc_ids) == (1, 0, frozenset({1}))


def test_활성_컬렉션이_없으면_등급은_담고_범위는_빈다(switcher, connect):
    put_doc(connect, 1)
    put_setting(connect, db_version=5, applied_level=1)
    scope = switcher.current_scope_at_applied_level()
    assert (scope.access_level, scope.doc_ids, scope.collection, scope.db_version) == (1, frozenset(), "", 5)


def test_등급_설정이_0이면_0으로_범위를_만든다(switcher, connect, ready):
    put_setting(connect, applied_level=0)
    put_doc(connect, 1, level=0)
    put_doc(connect, 2, level=1)
    scope = switcher.current_scope_at_applied_level()
    assert scope is not None and (scope.access_level, scope.doc_ids) == (0, frozenset({1}))


def test_기존_current_scope는_그대로다(switcher, connect, ready):
    put_doc(connect, 1)
    with pytest.raises(TypeError):
        switcher.current_scope(None)
    assert switcher.current_scope(1).access_level == 1


def test_등급과_설정과_문서를_한_연결_한_트랜잭션_한_번의_SELECT로_읽는다(connect, ready):
    put_doc(connect, 1)
    opened: list[sqlite3.Connection] = []
    seen: list[tuple[int, bool, list[str]]] = []

    def spying_connect():
        cm = connect()

        class Wrapper:
            def __enter__(self):
                conn = cm.__enter__()
                opened.append(conn)
                return conn

            def __exit__(self, *exc):
                return cm.__exit__(*exc)

        return Wrapper()

    class SpySettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            seen.append((id(conn), conn.in_transaction, list(keys)))
            return super().get_many(conn, keys)

    scope = LocalIndexSwitcher(spying_connect, settings=SpySettings()).current_scope_at_applied_level()
    assert scope is not None and scope.access_level == 2
    assert len(opened) == 1                                     # 연결 하나
    assert len(seen) == 1 and seen[0][0] == id(opened[0]) and seen[0][1] is True   # 읽기 트랜잭션 안에서 한 번
    assert "applied_level" in seen[0][2] and "db_version" in seen[0][2] and "active_collection" in seen[0][2]


def test_읽는_사이_다른_연결이_등급_전환을_commit해도_같은_시점의_값을_본다(connect, db_path, ready):
    put_setting(connect, applied_level=1)
    put_doc(connect, 1, level=1)
    put_doc(connect, 2, collection=NEW, level=3, status="STAGED")
    with connect() as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]   # 읽기 트랜잭션이 열린 채로도 commit 가능
    assert mode.lower() == "wal", f"이 테스트는 WAL이 필요합니다(현재 {mode}). WAL을 못 쓰는 파일시스템인지 확인"

    class SwitchingSettings(DeviceSettingsRepository):
        """설정을 읽은 직후, 다른 연결이 commit_switch처럼 등급·컬렉션·버전·문서 상태를 함께 바꿔 commit한다."""

        def get_many(self, conn, keys):
            result = super().get_many(conn, keys)
            other = open_connection(db_path)
            other.execute("UPDATE device_settings SET value = '3' WHERE key = 'applied_level'")
            other.execute("UPDATE device_settings SET value = ? WHERE key = 'active_collection'", (NEW,))
            other.execute("UPDATE device_settings SET value = '8' WHERE key = 'db_version'")
            other.execute("UPDATE local_documents SET status='REMOVING' WHERE doc_id = 1")
            other.execute("UPDATE local_documents SET status='ACTIVE' WHERE doc_id = 2")
            other.commit()
            other.close()
            return result

    scope = LocalIndexSwitcher(connect, settings=SwitchingSettings()).current_scope_at_applied_level()
    assert (scope.access_level, scope.collection, scope.db_version, scope.doc_ids) == (1, OLD, 7, frozenset({1}))
    after = LocalIndexSwitcher(connect).current_scope_at_applied_level()   # 다음 질문은 새 상태를 본다
    assert (after.access_level, after.collection, after.db_version, after.doc_ids) == (3, NEW, 8, frozenset({2}))


def test_읽다_실패하면_rollback하고_연결을_닫는다(connect, ready):
    class FailingSettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError):
        LocalIndexSwitcher(connect, settings=FailingSettings()).current_scope_at_applied_level()
    put_setting(connect, applied_level=1)                       # 잠금이 남아 있지 않아 바로 쓸 수 있다


def test_읽기만_하므로_DB를_바꾸지_않는다(switcher, connect, ready):
    put_doc(connect, 1)

    def snapshot():
        with connect() as conn:
            return (conn.execute("SELECT key, value FROM device_settings ORDER BY key").fetchall(),
                    conn.execute("SELECT doc_id, status FROM local_documents ORDER BY doc_id").fetchall())

    before = snapshot()
    switcher.current_scope_at_applied_level()
    assert snapshot() == before
