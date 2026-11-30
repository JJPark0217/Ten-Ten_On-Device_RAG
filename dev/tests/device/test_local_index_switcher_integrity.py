"""LocalIndexSwitcher.check_integrity(D-28) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore로 확인한다."""
from __future__ import annotations

import logging
import sqlite3

import numpy as np
import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.index_lock import IndexLock, IndexLockError
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.domain.objects import ChunkRecord

from .conftest import open_connection
from .fake_vector_store import FakeVectorStore

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"
SWITCHER_LOGGER = "ondevice_rag.device.sync.local_index_switcher"


@pytest.fixture
def store() -> FakeVectorStore:
    return FakeVectorStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect, vector_store=store)


@pytest.fixture
def ready(connect):
    put_setting(connect, active_collection=OLD, db_version=7)


def put_doc(connect, doc_id, chunk_count, collection=OLD, status="ACTIVE") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status) VALUES (?, ?, ?, '1', 1, '공통', ?, ?)",
            (doc_id, collection, f"매뉴얼{doc_id}", chunk_count, status),
        )


def put_chunks(store: FakeVectorStore, doc_id: int, n: int, collection: str = OLD, start: int = 0) -> None:
    chunks = [
        ChunkRecord(
            chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=f"매뉴얼{doc_id}", version="1", page=1,
            section="s", access_level=1, equipment="공통", text="t", chunk_seq=i,
        )
        for i in range(start, start + n)
    ]
    store.add_chunks(chunks, np.zeros((n, 4), dtype=np.float32), collection=collection)


def put_doc_with_chunks(connect, store, doc_id, n, collection=OLD) -> None:
    put_doc(connect, doc_id, n, collection=collection)
    put_chunks(store, doc_id, n, collection=collection)


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def warnings_of(caplog, level=logging.WARNING) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == level]


# ------------------------------------------------------------ 판정


def test_모든_ACTIVE_문서의_chunk_수가_맞으면_정상이다(switcher, connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 3)
    put_doc_with_chunks(connect, store, 2, 5)
    assert switcher.check_integrity() is False
    assert switcher.catalog_damaged is False


def test_chunk가_부족하면_손상이고_로그에_doc_id_기대_실제가_남는다(switcher, connect, store, ready, caplog):
    put_doc_with_chunks(connect, store, 1, 3)
    put_doc(connect, 2, 5)
    put_chunks(store, 2, 2)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    detail = [m for m in warnings_of(caplog) if "doc_id=2" in m]
    assert len(detail) == 1
    assert "부족" in detail[0] and "기대 5개" in detail[0] and "실제 2개" in detail[0] and OLD in detail[0]
    assert not any("doc_id=1" in m for m in warnings_of(caplog))   # 맞는 문서는 로그에 없다


def test_chunk가_남으면_손상이고_남음으로_구분해_남긴다(switcher, connect, store, ready, caplog):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 4)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    detail = [m for m in warnings_of(caplog) if "doc_id=1" in m]
    assert len(detail) == 1 and "남음" in detail[0] and "기대 3개" in detail[0] and "실제 4개" in detail[0]


def test_어긋난_문서가_여럿이면_모두_로그에_남긴다(switcher, connect, store, ready, caplog):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 1)
    put_doc_with_chunks(connect, store, 2, 2)
    put_doc(connect, 3, 1)
    put_chunks(store, 3, 2)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    msgs = warnings_of(caplog)
    assert any("doc_id=1" in m and "부족" in m for m in msgs)
    assert any("doc_id=3" in m and "남음" in m for m in msgs)


def test_STAGED_REMOVING_행은_대조하지_않는다(switcher, connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 5, status="STAGED")       # chunk 일부만 받은 채 끊김
    put_chunks(store, 2, 1)
    put_doc(connect, 3, 4, status="REMOVING")     # chunk는 이미 지워짐
    assert switcher.check_integrity() is False


def test_활성_컬렉션이_아닌_ACTIVE_행은_대조하지_않고_경고만_남긴다(switcher, connect, store, ready, caplog):
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 7, collection=NEW)        # 전환 잔여. chunk가 없지만 검색되지 않는다
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is False
    msgs = warnings_of(caplog)
    assert any(NEW in m and "ACTIVE" in m for m in msgs)


def test_활성_컬렉션에_ACTIVE_행이_없고_다른_컬렉션에만_있으면_손상이다(switcher, connect, store, caplog):
    """활성 컬렉션 이름이 어긋나 검색 범위가 비는데 문서는 있는 상태. 컬렉션이 '없을' 때와 같은 성격이다."""
    put_setting(connect, active_collection="chunks_bogus", db_version=7)
    put_doc_with_chunks(connect, store, 1, 2)       # 정상 행과 chunk는 OLD에 있다
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("chunks_bogus" in m and OLD in m for m in warnings_of(caplog))
    assert switcher.current_scope(1).doc_ids == frozenset()   # 실제로 검색 범위가 빈다


def test_활성_컬렉션에_ACTIVE_행이_있으면_다른_컬렉션_잔여_행만으로는_손상이_아니다(switcher, connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 3, collection=NEW)
    put_doc(connect, 3, 3, collection="chunks_2_20261001T000000")
    assert switcher.check_integrity() is False


def test_다른_컬렉션의_chunk는_세지_않는다(switcher, connect, store, ready):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 3, collection=NEW)       # 같은 doc_id의 chunk가 다른 컬렉션에만 있다
    put_chunks(store, 1, 3, collection="manual_chunks")   # 서버 기본 컬렉션 이름에도
    assert switcher.check_integrity() is True


def test_ACTIVE_문서가_없으면_정상이다(switcher, ready):
    assert switcher.check_integrity() is False


def test_처음_실행이면_정상이다(switcher):
    """활성 컬렉션도 문서도 없다."""
    assert switcher.check_integrity() is False
    assert switcher.catalog_damaged is False


def test_chunk_count가_0이고_chunk도_0개면_정상이다(switcher, connect, ready):
    put_doc(connect, 1, 0)
    assert switcher.check_integrity() is False


def test_chunk_count가_0인데_chunk가_있으면_손상이다(switcher, connect, store, ready):
    put_doc(connect, 1, 0)
    put_chunks(store, 1, 1)
    assert switcher.check_integrity() is True


def test_Vector_DB에_활성_컬렉션이_없으면_부족으로_손상이다(switcher, connect, store, ready):
    put_doc(connect, 1, 2)
    assert OLD not in store.list_collections()
    assert switcher.check_integrity() is True


def test_활성_컬렉션이_없는데_ACTIVE_행이_있으면_설정_손상으로_본다(switcher, connect, store, caplog):
    put_doc_with_chunks(connect, store, 1, 2)     # chunk 수는 맞지만 활성 컬렉션 설정이 없다
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("활성 컬렉션이 없는데" in m for m in warnings_of(caplog))


def test_chunk_count가_정수가_아닌_행은_손상이다(switcher, connect, store, ready, caplog):
    put_doc_with_chunks(connect, store, 1, 2)
    with connect() as conn:   # CHECK(chunk_count >= 0)는 TEXT 'abc'를 막지 못한다(직접 손상)
        conn.execute("UPDATE local_documents SET chunk_count = 'abc' WHERE doc_id = 1")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("doc_id=1" in m and "'abc'" in m for m in warnings_of(caplog))


@pytest.mark.parametrize("version", ["v2", "1.", " 2", "", b"2"])
def test_버전_형식이_깨진_ACTIVE_행은_chunk_수가_맞아도_손상이다(switcher, connect, store, ready, caplog, version):
    """D-24가 깨진 버전을 거절하므로 이런 행은 단말기 쪽 손상이고, 전체 재동기화가 고친다."""
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc_with_chunks(connect, store, 2, 2)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = ? WHERE doc_id = 1", (version,))
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    msgs = warnings_of(caplog)
    assert any("doc_id=1" in m and "버전" in m for m in msgs)
    assert not any("doc_id=2" in m for m in msgs)


@pytest.mark.parametrize("level", ["x", 1.5])
def test_등급이_정수가_아닌_ACTIVE_행은_chunk_수가_맞아도_손상이다(switcher, connect, store, ready, caplog, level):
    """current_scope는 이 행을 범위에서 빼기만 하므로 여기서 보고해야 고쳐진다."""
    put_doc_with_chunks(connect, store, 1, 2)
    with connect() as conn:   # INTEGER 열이지만 'x'(TEXT)·1.5(REAL)는 그대로 저장된다(직접 손상)
        conn.execute("UPDATE local_documents SET access_level = ? WHERE doc_id = 1", (level,))
    assert switcher.current_scope(9).doc_ids == frozenset()   # 실제로 검색 범위에서 빠진다
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("doc_id=1" in m and "등급" in m for m in warnings_of(caplog))


def test_정상_버전의_여러_형태는_손상이_아니다(switcher, connect, store, ready):
    for doc_id, version in [(1, "01"), (2, "1.2.0"), (3, "0")]:
        put_doc_with_chunks(connect, store, doc_id, 1)
        with connect() as conn:
            conn.execute("UPDATE local_documents SET version = ? WHERE doc_id = ?", (version, doc_id))
    assert switcher.check_integrity() is False


def test_비활성_컬렉션_잔여_행의_깨진_버전은_보지_않는다(switcher, connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 3, collection=NEW)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = 'v9' WHERE doc_id = 2")
    assert switcher.check_integrity() is False


def test_SQLite가_정상값으로_바꿔_저장하는_버전_등급은_손상이_아니다(switcher, connect, store, ready):
    """TEXT 열의 2·1.25(숫자)는 '2'·'1.25'로, INTEGER 열의 '2'·2.0은 정수 2로 저장된다(열 친화성)."""
    for doc_id, version, level in [(1, 2, "2"), (2, 1.25, 2.0)]:
        put_doc_with_chunks(connect, store, doc_id, 1)
        with connect() as conn:
            conn.execute(
                "UPDATE local_documents SET version = ?, access_level = ? WHERE doc_id = ?", (version, level, doc_id)
            )
    assert switcher.check_integrity() is False


def test_한_행의_버전_등급_chunk_수가_모두_깨지면_각각_경고를_남긴다(switcher, connect, store, ready, caplog):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 1)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = 'v1', access_level = 'x' WHERE doc_id = 1")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    msgs = [m for m in warnings_of(caplog) if "doc_id=1" in m]
    assert any("버전" in m for m in msgs)
    assert any("등급" in m for m in msgs)
    assert any("부족" in m for m in msgs)


def test_등급이_깨진_행_뒤의_문서도_끝까지_대조한다(switcher, connect, store, ready, caplog):
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 3)
    put_chunks(store, 2, 1)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET access_level = 'x' WHERE doc_id = 1")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("doc_id=2" in m and "부족" in m for m in warnings_of(caplog))


def test_버전이_깨진_행에서_Vector_DB가_실패해도_버전_경고는_먼저_남는다(connect, ready, caplog):
    store = FailingStore(fail_on=1)
    put_doc_with_chunks(connect, store, 1, 2)
    with connect() as conn:
        conn.execute("UPDATE local_documents SET version = 'v1' WHERE doc_id = 1")
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert any("doc_id=1" in m and "버전" in m for m in warnings_of(caplog))


# ------------------------------------------------------------ Vector DB 예외


class FailingStore(FakeVectorStore):
    def __init__(self, fail_on: int) -> None:
        super().__init__()
        self.fail_on = fail_on
        self.calls: list[int] = []

    def count_chunks_of_document(self, doc_id, collection=None):
        self.calls.append(doc_id)
        if doc_id == self.fail_on:
            raise RuntimeError("chroma: collection is corrupted")
        return super().count_chunks_of_document(doc_id, collection)


def test_Vector_DB_조회가_실패하면_ERROR를_남기고_손상으로_본다(connect, ready, caplog):
    store = FailingStore(fail_on=2)
    for doc_id in (1, 2, 3):
        put_doc_with_chunks(connect, store, doc_id, 2)
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    errors = [r for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.ERROR]
    assert len(errors) == 1 and "doc_id=2" in errors[0].getMessage() and errors[0].exc_info is not None
    assert store.calls == [1, 2]                  # 판정이 정해졌으므로 남은 문서는 세지 않는다
    assert switcher.catalog_damaged is True


@pytest.mark.parametrize("error", [ConnectionError("down"), ValueError("bad"), KeyError("collection"), OSError("disk")])
def test_Vector_DB가_어떤_예외를_내도_손상으로_본다(connect, ready, error):
    """Chroma 어댑터가 던지는 예외 종류는 모르므로 RuntimeError만 잡아서는 안 된다."""

    class Raising(FakeVectorStore):
        def count_chunks_of_document(self, doc_id, collection=None):
            raise error

    store = Raising()
    put_doc(connect, 1, 2)
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    assert switcher.check_integrity() is True
    assert switcher.catalog_damaged is True


def test_vector_store_없이_만들면_검사는_RuntimeError(connect, ready):
    switcher = LocalIndexSwitcher(connect)
    with pytest.raises(RuntimeError, match="vector_store"):
        switcher.check_integrity()
    assert switcher.catalog_damaged is None


def test_DB를_읽지_못하면_예외를_올리고_이전_결과를_그대로_둔다(connect, store, ready):
    class Broken(DeviceSettingsRepository):
        fail = False

        def get_many(self, conn, keys):
            if self.fail:
                raise sqlite3.OperationalError("disk I/O error")
            return super().get_many(conn, keys)

    settings = Broken()
    switcher = LocalIndexSwitcher(connect, settings=settings, vector_store=store)
    assert switcher.check_integrity() is False
    settings.fail = True
    with pytest.raises(sqlite3.OperationalError):
        switcher.check_integrity()
    assert switcher.catalog_damaged is False
    assert switcher.index_lock.readers == 0       # 예외에도 읽기 잠금을 놓는다


def test_DB를_읽지_못해도_이전에_손상이었다면_손상으로_남는다(connect, store, ready):
    """검사를 시작할 때 값을 미리 False로 바꿔 두면, 오류가 났을 때 있던 손상이 가려진다."""

    class Broken(DeviceSettingsRepository):
        fail = False

        def get_many(self, conn, keys):
            if self.fail:
                raise sqlite3.OperationalError("disk I/O error")
            return super().get_many(conn, keys)

    put_doc(connect, 1, 5)                         # chunk가 없어 손상
    settings = Broken()
    switcher = LocalIndexSwitcher(connect, settings=settings, vector_store=store)
    assert switcher.check_integrity() is True
    settings.fail = True
    with pytest.raises(sqlite3.OperationalError):
        switcher.check_integrity()
    assert switcher.catalog_damaged is True


# ------------------------------------------------------------ 결과 보관


def test_검사_전에는_catalog_damaged가_None이다(switcher):
    assert switcher.catalog_damaged is None


def test_결과는_속성에만_두고_설정에는_쓰지_않는다(switcher, connect, store, ready):
    put_doc(connect, 1, 3)
    with connect() as conn:
        before = conn.execute("SELECT key, value FROM device_settings ORDER BY key").fetchall()
        docs_before = conn.execute("SELECT * FROM local_documents").fetchall()
    assert switcher.check_integrity() is True
    assert switcher.catalog_damaged is True
    with connect() as conn:
        assert conn.execute("SELECT key, value FROM device_settings ORDER BY key").fetchall() == before
        assert conn.execute("SELECT * FROM local_documents").fetchall() == docs_before


def test_다시_검사하면_결과가_갱신된다(switcher, connect, store, ready):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 1)
    assert switcher.check_integrity() is True
    put_chunks(store, 1, 2, start=1)              # 고쳐짐(예: 전체 재동기화 뒤)
    assert switcher.check_integrity() is False
    assert switcher.catalog_damaged is False


def test_재시작하면_새_인스턴스가_같은_손상을_다시_찾는다(connect, store, ready):
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 1)
    first = LocalIndexSwitcher(connect, vector_store=store)
    assert first.check_integrity() is True
    restarted = LocalIndexSwitcher(connect, vector_store=store)   # 프로세스 재시작: 메모리 값은 사라진다
    assert restarted.catalog_damaged is None
    assert restarted.check_integrity() is True                    # 손상은 데이터에 남아 있어 다시 찾는다


# ------------------------------------------------------------ 연결·스냅샷·잠금


def test_chunk를_세는_동안_DB_연결은_닫혀_있다(connect, db_path, ready):
    put_doc(connect, 1, 2)
    put_doc(connect, 2, 2)
    opened: list[sqlite3.Connection] = []
    observed: list[tuple[bool, bool]] = []

    def tracking():
        cm = connect()

        class Wrapper:
            def __enter__(self):
                conn = cm.__enter__()
                opened.append(conn)
                return conn

            def __exit__(self, *exc):
                return cm.__exit__(*exc)

        return Wrapper()

    class Probe(FakeVectorStore):
        def count_chunks_of_document(self, doc_id, collection=None):
            try:
                opened[-1].execute("SELECT 1")
                closed = False
            except sqlite3.ProgrammingError:   # 닫힌 연결
                closed = True
            other = open_connection(db_path)   # 롤백 저널 모드: 읽기 트랜잭션이 남아 있으면 쓰기가 막힌다
            other.execute("PRAGMA busy_timeout = 0")
            try:
                other.execute("UPDATE device_settings SET value = '9' WHERE key = 'db_version'")
                other.commit()
                writable = True
            except sqlite3.OperationalError:
                writable = False
            finally:
                other.close()
            observed.append((closed, writable))
            return 2

    assert LocalIndexSwitcher(tracking, vector_store=Probe()).check_integrity() is False
    assert len(opened) == 1
    assert observed == [(True, True), (True, True)]


def test_설정과_목록은_한_연결_한_트랜잭션에서_읽는다(connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 2)
    seen: list[bool] = []

    class Spy(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            seen.append(conn.in_transaction)
            return super().get_many(conn, keys)

    LocalIndexSwitcher(connect, settings=Spy(), vector_store=store).check_integrity()
    assert seen == [True]


def test_읽는_사이_다른_연결이_전환을_commit해도_같은_시점의_목록으로_검사한다(connect, db_path, store, ready):
    """설정을 읽은 직후 commit_switch처럼 활성 컬렉션과 문서 상태가 바뀌어도, 검사는 이전 시점(OLD, 문서 1)을 본다."""
    put_doc_with_chunks(connect, store, 1, 2)
    put_doc(connect, 2, 3, collection=NEW, status="STAGED")   # NEW에는 chunk가 없다: 섞여 보이면 손상으로 오판
    with connect() as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    assert mode.lower() == "wal", f"이 테스트는 WAL이 필요합니다(현재 {mode})"

    class SwitchingSettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            result = super().get_many(conn, keys)
            other = open_connection(db_path)
            other.execute("UPDATE device_settings SET value = ? WHERE key = 'active_collection'", (NEW,))
            other.execute("UPDATE local_documents SET status = 'REMOVING' WHERE doc_id = 1")
            other.execute("UPDATE local_documents SET status = 'ACTIVE' WHERE doc_id = 2")
            other.commit()
            other.close()
            return result

    counted: list[tuple[int, str]] = []

    class Recording(FakeVectorStore):
        def count_chunks_of_document(self, doc_id, collection=None):
            counted.append((doc_id, collection))
            return store.count_chunks_of_document(doc_id, collection)

    switcher = LocalIndexSwitcher(connect, settings=SwitchingSettings(), vector_store=Recording())
    assert switcher.check_integrity() is False
    assert counted == [(1, OLD)]   # 섞여 읽으면 (OLD, 문서 없음)이 되어 아무것도 세지 않는다
    assert LocalIndexSwitcher(connect, vector_store=store).check_integrity() is True   # 다음 검사는 새 상태를 본다


def test_chunk를_세는_동안_읽기_잠금을_쥐고_있다(connect, ready):
    put_doc(connect, 1, 2)
    lock = IndexLock()
    seen: list[tuple[int, bool]] = []

    class Probe(FakeVectorStore):
        def count_chunks_of_document(self, doc_id, collection=None):
            seen.append((lock.readers, lock.writer_active))
            return 2

    LocalIndexSwitcher(connect, index_lock=lock, vector_store=Probe()).check_integrity()
    assert seen == [(1, False)]
    assert lock.readers == 0


def test_읽기_잠금을_쥔_채_부르면_IndexLockError(switcher):
    with switcher.index_lock.reading():
        with pytest.raises(IndexLockError):
            switcher.check_integrity()


def test_기존_위치_인자_호출과_함께_vector_store를_키워드로_받는다(connect, store, ready):
    lock = IndexLock()
    switcher = LocalIndexSwitcher(connect, None, None, lock, vector_store=store)
    assert switcher.index_lock is lock
    assert switcher.check_integrity() is False
    with pytest.raises(TypeError):
        LocalIndexSwitcher(connect, None, None, lock, store)   # 키워드 전용


# ------------------------------------------------------------ 설정 손상(ISS-112)


@pytest.mark.parametrize("key", ["db_version", "applied_level"])
def test_db_version_applied_level이_깨졌으면_손상이다(switcher, connect, store, ready, caplog, key):
    put_doc_with_chunks(connect, store, 1, 2)
    put_setting(connect, applied_level=1)
    put_setting(connect, **{key: "abc"})
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    assert switcher.catalog_damaged is True
    assert any(key in m and "'abc'" in m for m in warnings_of(caplog))


def test_db_version_applied_level이_없으면_손상이_아니다(switcher, connect, store):
    put_setting(connect, active_collection=OLD)           # 첫 동기화 전: 두 값 모두 없음
    put_doc_with_chunks(connect, store, 1, 2)
    assert switcher.check_integrity() is False


def test_설정이_깨져도_모든_ACTIVE_문서를_끝까지_대조한다(connect, ready):
    """or의 단락 평가로 문서 대조를 건너뛰면 안 된다."""
    store = FailingStore(fail_on=-1)                      # 호출을 기록만 한다
    for doc_id in (1, 2, 3):
        put_doc_with_chunks(connect, store, doc_id, 2)
    put_setting(connect, db_version="abc")
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    assert switcher.check_integrity() is True
    assert store.calls == [1, 2, 3]


def test_설정은_한_번의_읽기로_함께_읽는다(connect, store, ready):
    put_doc_with_chunks(connect, store, 1, 2)
    asked: list[list[str]] = []

    class Spy(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            asked.append(list(keys))
            return super().get_many(conn, keys)

    switcher = LocalIndexSwitcher(connect, vector_store=store, settings=Spy())
    switcher.check_integrity()
    assert len(asked) == 1 and {"active_collection", "db_version", "applied_level"} <= set(asked[0])


@pytest.mark.parametrize("key", ["db_version", "applied_level"])
def test_전체_재동기화가_깨진_설정을_다시_쓰면_정상으로_돌아온다(connect, store, ready, key):
    """손상 → 전체 재동기화(commit_switch) → 정상. 다시 써지지 않으면 전체 재동기화가 끝없이 반복된다."""
    from .test_local_index_switcher_commit import NOW, ent, make_plan

    put_setting(connect, applied_level=1)
    put_doc_with_chunks(connect, store, 1, 2)
    put_setting(connect, **{key: "abc"})
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    assert switcher.check_integrity() is True

    with connect() as conn:                               # 새 컬렉션에 스테이징한 문서와 chunk
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, chunk_count, "
            "status, staged_at) VALUES (1, ?, '매뉴얼1', '1', 1, '공통', 2, 'STAGED', '2026-11-01T00:00:00+09:00')", (NEW,))
    put_chunks(store, 1, 2, collection=NEW)
    switcher.commit_switch(make_plan([ent(1)], full=True, level=1, db_version=8), new_collection=NEW, now=NOW)
    assert switcher.check_integrity() is False


def test_문서_손상이_이미_있어도_설정_손상_경고를_남긴다(switcher, connect, store, ready, caplog):
    """판정(True)은 같아도 원인 로그가 빠지면 설정이 깨졌다는 것을 알 수 없다."""
    put_doc(connect, 1, 3)
    put_chunks(store, 1, 2)                               # chunk 부족 = 문서 손상
    put_setting(connect, db_version="abc")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        assert switcher.check_integrity() is True
    messages = warnings_of(caplog)
    assert any("doc_id=1" in m for m in messages)
    assert any("db_version" in m and "'abc'" in m and "정수가 아닙니다" in m for m in messages)


# ------------------------------------------------------------ ISS-117 ③: 전환 잔여 ACTIVE 행은 전체 재동기화가 정리해 반복되지 않는다


def test_다른_컬렉션에만_ACTIVE가_남고_서버_목표가_비어도_전체_재동기화_뒤_검사는_정상이다(connect, store, ready):
    """활성 컬렉션(OLD)에는 ACTIVE가 없고 다른 컬렉션에만 있으면 손상이다. 서버 목표가 비어 있는 전체 재동기화(commit_switch)는
    그 잔여 ACTIVE를 모두 REMOVING으로 내리므로 다음 검사는 정상이다(손상 → 전체 재동기화 → 정상, 반복 없음)."""
    from .test_local_index_switcher_commit import NOW, make_plan

    other = "chunks_2_20261001T000000"
    put_doc_with_chunks(connect, store, 9, 2, collection=other)
    switcher = LocalIndexSwitcher(connect, vector_store=store)
    assert switcher.check_integrity() is True                  # 전환 전: 손상

    switcher.commit_switch(make_plan([], full=True, level=1, db_version=8), new_collection=NEW, now=NOW)
    assert switcher.check_integrity() is False                 # 전환 뒤: 잔여 ACTIVE가 없다
    switcher.purge_removed()
    assert switcher.check_integrity() is False                 # 정리 뒤에도 정상
