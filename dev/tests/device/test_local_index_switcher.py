"""LocalIndexSwitcher.current_scope(D-30) 테스트. 실제 schema.sql을 적용한 파일 DB로 확인한다."""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.domain.objects import SearchScope

from .conftest import open_connection

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"


@pytest.fixture
def switcher(connect) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect)


def put_doc(connect, doc_id, collection=OLD, name=None, version="1", level=1, status="ACTIVE") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status) VALUES (?, ?, ?, ?, ?, '공통', 1, ?)",
            (doc_id, collection, name or f"매뉴얼{doc_id}", version, level, status),
        )


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


@pytest.fixture
def ready(connect):
    put_setting(connect, active_collection=OLD, db_version=7)


def test_ACTIVE만_포함하고_STAGED_REMOVING은_뺀다(switcher, connect, ready):
    put_doc(connect, 1)
    put_doc(connect, 2, status="STAGED")
    put_doc(connect, 3, status="REMOVING")
    assert switcher.current_scope(3).doc_ids == frozenset({1})


def test_다른_컬렉션의_ACTIVE는_뺀다(switcher, connect, ready):
    put_doc(connect, 1)
    put_doc(connect, 2, collection=NEW, status="STAGED")
    put_doc(connect, 3, collection=NEW)   # 전환 도중 새 컬렉션에 남은 ACTIVE
    assert switcher.current_scope(3).doc_ids == frozenset({1})


def test_활성_컬렉션이_바뀌면_범위도_바뀐다(switcher, connect, ready):
    put_doc(connect, 1)
    put_doc(connect, 2, collection=NEW)
    before = switcher.current_scope(3)
    put_setting(connect, active_collection=NEW, db_version=8)
    after = switcher.current_scope(3)
    assert (before.doc_ids, before.collection) == (frozenset({1}), OLD)
    assert (after.doc_ids, after.collection, after.db_version) == (frozenset({2}), NEW, 8)


def test_db_version과_access_level이_범위에_담긴다(switcher, connect, ready):
    scope = switcher.current_scope(2)
    assert (scope.db_version, scope.access_level, scope.collection) == (7, 2, OLD)


def test_문서_등급이_단말기_등급보다_높으면_뺀다(switcher, connect, ready):
    put_doc(connect, 1, level=1)
    put_doc(connect, 2, level=2)
    put_doc(connect, 3, level=3)
    assert switcher.current_scope(2).doc_ids == frozenset({1, 2})
    assert switcher.current_scope(1).doc_ids == frozenset({1})
    assert switcher.current_scope(3).doc_ids == frozenset({1, 2, 3})


def test_최신_판정은_등급에_걸러진_문서끼리_한다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1", level=1)
    put_doc(connect, 2, name="A", version="2", level=3)
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1})
    assert switcher.current_scope(3).latest_doc_ids == frozenset({2})


def test_같은_문서명의_여러_버전_중_숫자로_가장_큰_것이_최신이다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="9")
    put_doc(connect, 2, name="A", version="10")     # 문자열로는 '10' < '9'
    put_doc(connect, 3, name="A", version="2.1")
    put_doc(connect, 4, name="B", version="1.2")
    put_doc(connect, 5, name="B", version="1.10")   # 1.10 > 1.2
    scope = switcher.current_scope(3)
    assert scope.doc_ids == frozenset({1, 2, 3, 4, 5})
    assert scope.latest_doc_ids == frozenset({2, 5})


def test_문서명이_다르면_각자_최신이다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1")
    put_doc(connect, 2, name="B", version="3")
    put_doc(connect, 3, name="C", version="2")
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1, 2, 3})


def test_최신_판정은_ACTIVE_문서끼리만_한다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1")
    put_doc(connect, 2, name="A", version="2", status="REMOVING")
    put_doc(connect, 3, name="A", version="3", collection=NEW, status="STAGED")
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1})


SWITCHER_LOGGER = "ondevice_rag.device.sync.local_index_switcher"


def test_버전이_깨진_행은_검색에는_두고_정상_버전이_있으면_최신_판정에서_뺀다(switcher, connect, ready, caplog):
    put_doc(connect, 1, name="A", version="abc")
    put_doc(connect, 2, name="A", version="1")
    put_doc(connect, 3, name="B", version="v2")    # 같은 문서명에 정상 버전이 없다
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        scope = switcher.current_scope(1)
    assert scope.doc_ids == frozenset({1, 2, 3})
    assert scope.latest_doc_ids == frozenset({2, 3})   # A는 정상 버전 2만, B는 정상 버전이 없어 깨진 3이 최신
    warned = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.WARNING]
    assert len(warned) == 2 and any("'abc'" in m for m in warned) and any("'v2'" in m for m in warned)


def test_같은_깨진_버전은_경고를_한_번만_남긴다(switcher, connect, ready, caplog):
    put_doc(connect, 1, name="A", version="abc")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        switcher.current_scope(1)
        switcher.current_scope(1)
    assert len([r for r in caplog.records if r.name == SWITCHER_LOGGER]) == 1


@pytest.mark.parametrize("bad", ["", " 2", "1_0", "+3", "-1", "1.", ".1", "1..2", "1.2 ", "v2", "1\n", "\n1", "²"])
def test_서버_파일명_규칙에_없는_버전은_깨진_값으로_본다(switcher, connect, ready, bad):
    """int()는 ' 2', '1_0', '+3'을 받아 주지만 서버 규칙(5.3절, 숫자(.숫자)*)은 거절한다."""
    put_doc(connect, 1, name="A", version=bad)
    put_doc(connect, 2, name="A", version="1")
    assert switcher.current_scope(1).latest_doc_ids == frozenset({2})


def test_최신_버전이_동점이면_모두_최신이다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="2")
    put_doc(connect, 2, name="A", version="2")     # 같은 버전의 doc_id 2개
    put_doc(connect, 3, name="B", version="01")
    put_doc(connect, 4, name="B", version="1")     # 숫자로는 같은 버전
    put_doc(connect, 5, name="A", version="1")
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1, 2, 3, 4})


def test_뒤에_0이_붙은_버전은_같은_버전이라_모두_최신이다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1.2")
    put_doc(connect, 2, name="A", version="1.2.0")
    put_doc(connect, 3, name="A", version="1.1.9")
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1, 2})


def test_검색_범위에_문서별_버전이_들어간다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1.2")
    put_doc(connect, 2, name="A", version="2")
    scope = switcher.current_scope(1)
    assert dict(scope.doc_versions) == {1: "1.2", 2: "2"}
    assert scope.doc_ids_with_version("1.2.0") == frozenset({1})


def test_문서별_버전은_등급으로_거른_문서만_깨진_버전도_그대로_담는다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1")
    put_doc(connect, 2, name="A", version="abc")      # 깨진 버전도 doc_ids에 있으므로 그대로 담는다
    put_doc(connect, 3, name="B", version="1", level=3)   # 단말기 등급 밖
    scope = switcher.current_scope(1)
    assert dict(scope.doc_versions) == {1: "1", 2: "abc"}
    assert scope.doc_ids_with_version("1") == frozenset({1})


@pytest.mark.parametrize("bad", [None, True, False, "1", 1.0])
def test_access_level이_int가_아니면_TypeError(switcher, connect, ready, bad):
    put_doc(connect, 1)
    with pytest.raises(TypeError, match="access_level"):
        switcher.current_scope(bad)


def test_access_level이_int가_아니면_문서가_없어도_TypeError(switcher):
    with pytest.raises(TypeError, match="access_level"):
        switcher.current_scope(None)


def test_index_lock을_공개하고_넘긴_인스턴스를_그대로_쓴다(connect):
    assert isinstance(LocalIndexSwitcher(connect).index_lock, IndexLock)
    shared = IndexLock()
    assert LocalIndexSwitcher(connect, index_lock=shared).index_lock is shared


def test_읽다_실패하면_rollback하고_연결을_닫는다(connect, db_path, ready):
    closed: list[bool] = []

    @contextmanager
    def tracking():
        with connect() as conn:
            try:
                yield conn
            finally:
                closed.append(conn.in_transaction)   # 컨텍스트가 rollback하기 전, 트랜잭션은 아직 열려 있다

    class Broken(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError):
        LocalIndexSwitcher(tracking, settings=Broken()).current_scope(1)
    assert closed == [True]
    other = open_connection(db_path)   # 읽기 트랜잭션이 남지 않아 다른 연결이 바로 쓸 수 있다
    other.execute("PRAGMA busy_timeout = 0")
    other.execute("UPDATE device_settings SET value = '9' WHERE key = 'db_version'")
    other.commit()
    other.close()


def test_처음_실행이면_빈_범위를_돌려준다(switcher):
    scope = switcher.current_scope(1)
    assert scope == SearchScope(
        access_level=1, doc_ids=frozenset(), latest_doc_ids=frozenset(), collection="", db_version=0, doc_versions={}
    )


def test_활성_컬렉션이_없으면_행이_있어도_빈_범위다(switcher, connect):
    put_doc(connect, 1)
    put_setting(connect, db_version=5)
    scope = switcher.current_scope(1)
    assert (scope.doc_ids, scope.collection, scope.db_version) == (frozenset(), "", 5)


def test_db_version이_없으면_0이다(switcher, connect):
    put_setting(connect, active_collection=OLD)
    put_doc(connect, 1)
    scope = switcher.current_scope(1)
    assert (scope.db_version, scope.doc_ids) == (0, frozenset({1}))


def test_db_version이_깨졌으면_WARNING_한_번_뒤_0으로_범위를_만든다(switcher, connect, caplog):
    """ISS-112: db_version은 검색 범위에 쓰이지 않으므로 깨진 값 하나로 모든 오프라인 질문이 실패하지 않게 한다."""
    put_setting(connect, active_collection=OLD, db_version="abc")
    put_doc(connect, 1)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.sync.local_index_switcher"):
        first = switcher.current_scope(1)
        second = switcher.current_scope(1)
    assert (first.db_version, first.doc_ids) == (0, frozenset({1})) and second == first
    assert len([r for r in caplog.records if "db_version" in r.getMessage() and "'abc'" in r.getMessage()]) == 1


def test_깨진_값이_바뀌면_WARNING을_다시_남긴다(switcher, connect, caplog):
    put_setting(connect, active_collection=OLD, db_version="abc")
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.sync.local_index_switcher"):
        switcher.current_scope(1)
        put_setting(connect, db_version="xyz")
        switcher.current_scope(1)
    assert len([r for r in caplog.records if "db_version" in r.getMessage()]) == 2


def test_반환_집합은_frozenset이다(switcher, connect, ready):
    put_doc(connect, 1)
    scope = switcher.current_scope(1)
    assert isinstance(scope.doc_ids, frozenset)
    assert isinstance(scope.latest_doc_ids, frozenset)


def test_읽기만_하므로_DB를_바꾸지_않는다(switcher, connect, ready):
    put_doc(connect, 1)
    switcher.current_scope(1)
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM local_documents").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM device_settings").fetchone()[0] == 2


def test_설정과_문서를_한_연결_한_트랜잭션으로_읽는다(connect, ready):
    put_doc(connect, 1)
    opened: list[sqlite3.Connection] = []
    seen: list[tuple[int, bool]] = []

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
            seen.append((id(conn), conn.in_transaction))
            return super().get_many(conn, keys)

    LocalIndexSwitcher(spying_connect, settings=SpySettings()).current_scope(1)
    assert len(opened) == 1
    assert seen == [(id(opened[0]), True)]   # 설정을 읽는 시점에 이미 읽기 트랜잭션이 열려 있다


def test_읽는_사이_다른_연결이_전환을_commit해도_같은_시점의_값을_본다(connect, db_path, ready):
    put_doc(connect, 1)
    put_doc(connect, 2, collection=NEW, status="STAGED")
    with connect() as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]   # 읽기 트랜잭션이 열린 채로도 commit 가능
    assert mode.lower() == "wal", f"이 테스트는 WAL이 필요합니다(현재 {mode}). WAL을 못 쓰는 파일시스템인지 확인"

    class SwitchingSettings(DeviceSettingsRepository):
        """설정을 읽은 직후, 다른 연결이 commit_switch처럼 컬렉션·버전·문서 상태를 함께 바꿔 commit한다."""

        def get_many(self, conn, keys):
            result = super().get_many(conn, keys)
            other = open_connection(db_path)
            other.execute("UPDATE device_settings SET value = ? WHERE key = 'active_collection'", (NEW,))
            other.execute("UPDATE device_settings SET value = '8' WHERE key = 'db_version'")
            other.execute("UPDATE local_documents SET status='REMOVING' WHERE doc_id = 1")
            other.execute("UPDATE local_documents SET status='ACTIVE' WHERE doc_id = 2")
            other.commit()
            other.close()
            return result

    scope = LocalIndexSwitcher(connect, settings=SwitchingSettings()).current_scope(1)
    assert (scope.collection, scope.db_version, scope.doc_ids) == (OLD, 7, frozenset({1}))
    after = LocalIndexSwitcher(connect).current_scope(1)   # 다음 질문은 새 상태를 본다
    assert (after.collection, after.db_version, after.doc_ids) == (NEW, 8, frozenset({2}))


def test_서버_규칙과_같이_유니코드_숫자_버전도_받는다(switcher, connect, ready):
    """서버 업로드는 11-30부터 ASCII 숫자 판만 받지만(ISS-115), 그전에 등록된 전각·아라비아-인디크 숫자 판이 남아 있을 수
    있으므로 단말기는 계속 받는다(re.ASCII를 쓰지 않는다)."""
    put_doc(connect, 1, name="A", version="９")
    put_doc(connect, 2, name="A", version="١٢")    # 12
    assert switcher.current_scope(1).latest_doc_ids == frozenset({2})


def test_깨진_버전_경고는_행과_컬렉션마다_따로_남긴다(connect, ready, caplog):
    put_doc(connect, 1, name="A", version="abc")
    put_doc(connect, 2, name="B", version="abc")              # 다른 doc_id, 같은 깨진 값
    put_doc(connect, 1, collection=NEW, name="A", version="abc")
    switcher = LocalIndexSwitcher(connect)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        switcher.current_scope(1)
        put_setting(connect, active_collection=NEW)
        switcher.current_scope(1)                              # 같은 doc_id, 새 컬렉션
        put_setting(connect, active_collection=OLD)
        with connect() as conn:
            conn.execute("UPDATE local_documents SET version = 'xyz' WHERE doc_id = 1 AND collection = ?", (OLD,))
        switcher.current_scope(1)                              # 같은 행, 다른 깨진 값
    assert len([r for r in caplog.records if r.name == SWITCHER_LOGGER]) == 4


def test_직접_손상된_값이_있어도_범위_계산은_실패하지_않는다(switcher, connect, ready, caplog):
    """정상 동기화는 pydantic이 타입을 보장하지만, 스키마에 타입 검사가 없어 직접 손상된 행이 있을 수 있다."""
    put_doc(connect, 1, name="A", version="1")
    put_doc(connect, 2, name="A", version="2")
    put_doc(connect, 3, name="B", version="1", level=1)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = ? WHERE doc_id = 2", (b"\x01",))
        conn.execute("UPDATE local_documents SET access_level = 'abc' WHERE doc_id = 3")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        scope = switcher.current_scope(3)
    assert scope.doc_ids == frozenset({1, 2})          # 등급을 알 수 없는 3은 뺀다(권한 밖일 수 있음)
    assert scope.latest_doc_ids == frozenset({1})      # 버전이 BLOB인 2는 최신 판정에서만 뺀다
    assert len([r for r in caplog.records if r.name == SWITCHER_LOGGER]) == 2


def test_정상_버전이_하나도_없는_문서명은_깨진_행이_모두_최신이다(switcher, connect, ready):
    """비교할 상대가 없는데 빼면 그 문서가 버전 없는 질문에서 조용히 사라진다."""
    put_doc(connect, 1, name="A", version="abc")
    put_doc(connect, 2, name="A", version="v2")
    put_doc(connect, 3, name="B", version="1")
    scope = switcher.current_scope(1)
    assert scope.doc_ids == frozenset({1, 2, 3})
    assert scope.latest_doc_ids == frozenset({1, 2, 3})


def test_정상_버전이_있는지는_문서명마다_따로_본다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1")
    put_doc(connect, 2, name="A", version="abc")      # A는 정상 버전 1이 있다 → 깨진 2는 뺀다
    put_doc(connect, 3, name="B", version="abc")      # B는 정상 버전이 없다 → 깨진 3이 최신
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1, 3})


def test_정상_버전_유무는_등급으로_거른_뒤_본다(switcher, connect, ready):
    """정상 버전의 문서가 이 단말기 등급 밖이면 비교할 상대가 아니다(최신 판정은 등급으로 거른 뒤 한다)."""
    put_doc(connect, 1, name="A", version="2", level=3)     # 등급 3, 이 단말기는 1
    put_doc(connect, 2, name="A", version="abc", level=1)
    scope = switcher.current_scope(1)
    assert scope.doc_ids == frozenset({2})
    assert scope.latest_doc_ids == frozenset({2})


def test_BLOB_버전만_있는_문서명도_최신으로_둔다(switcher, connect, ready):
    put_doc(connect, 1, name="A", version="1")
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = ? WHERE doc_id = 1", (b"",))
    assert switcher.current_scope(1).latest_doc_ids == frozenset({1})
