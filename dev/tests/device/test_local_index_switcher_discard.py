"""LocalIndexSwitcher.discard_staged_changes(D-27) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
import threading

import numpy as np
import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.local_index_switcher import COLLECTION_PREFIX, LocalIndexSwitcher
from ondevice_rag.ragcore.domain.objects import ChunkRecord

from .fake_vector_store import FakeVectorStore
from .test_local_index_switcher_stage import entry, item, page

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"
OTHER = "chunks_2_20261001T000000"
SWITCHER_LOGGER = "ondevice_rag.device.sync.local_index_switcher"


class SpyStore(FakeVectorStore):
    """호출을 기록하고, 지정한 호출에서 예외를 내는 저장소."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted: list[tuple[int, str | None]] = []
        self.dropped: list[str] = []
        self.fail_delete_at: int | None = None   # n번째(1부터) delete_chunks_of_document 호출에서 실패
        self.fail_drop = False
        self.fail_list = False

    def delete_chunks_of_document(self, doc_id, collection=None):
        self.deleted.append((doc_id, collection))
        if self.fail_delete_at == len(self.deleted):
            raise RuntimeError("delete 실패")
        return super().delete_chunks_of_document(doc_id, collection)

    def drop_collection(self, collection):
        if self.fail_drop:
            raise RuntimeError("drop 실패")
        self.dropped.append(collection)
        super().drop_collection(collection)

    def list_collections(self):
        if self.fail_list:
            raise RuntimeError("list 실패")
        return super().list_collections()

    def reset_calls(self) -> None:
        self.deleted.clear()
        self.dropped.clear()


@pytest.fixture
def store() -> SpyStore:
    return SpyStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect, vector_store=store)


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def put_doc(connect, doc_id, collection, status, chunk_count=2) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status) VALUES (?, ?, ?, '1', 1, '공통', ?, ?)",
            (doc_id, collection, f"매뉴얼{doc_id}", chunk_count, status),
        )


def put_chunks(store, doc_id, n, collection) -> None:
    chunks = [
        ChunkRecord(
            chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=f"매뉴얼{doc_id}", version="1", page=1,
            section="s", access_level=1, equipment="공통", text="t", chunk_seq=i,
        )
        for i in range(n)
    ]
    store.add_chunks(chunks, np.zeros((n, 4), dtype=np.float32), collection=collection)


def doc_with_chunks(connect, store, doc_id, collection, status, n=2) -> None:
    put_doc(connect, doc_id, collection, status, chunk_count=n)
    put_chunks(store, doc_id, n, collection)


def rows(connect):
    with connect() as conn:
        return [(d.doc_id, d.collection, d.status.value) for d in LocalCatalogRepository().list_docs(conn)]


def state(connect, store):
    """행과 Vector DB 전체의 스냅샷: (행 목록, {컬렉션: {doc_id: chunk 수}})."""
    chunks = {
        name: {d: n for d in range(1, 20) if (n := store.count_chunks_of_document(d, name))}
        for name in store.list_collections()
    }
    return rows(connect), chunks


def active_setup(connect, active=OLD):
    put_setting(connect, active_collection=active, db_version=3)


# ------------------------------------------------------------ 일반 동기화가 끊긴 경우

def test_일반_동기화가_끊기면_활성_컬렉션의_STAGED_행과_chunk만_지운다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.count_chunks_of_document(1, OLD) == 3
    assert store.count_chunks_of_document(2, OLD) == 0
    assert OLD in store.list_collections()
    assert store.dropped == []


def test_활성_컬렉션의_행_없는_잔여_chunk는_지우지_않는다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_chunks(store, 9, 2, OLD)   # 행이 없어 찾을 방법이 없다. 같은 문서를 다시 받을 때 D-24가 지운다
    switcher.discard_staged_changes()
    assert store.count_chunks_of_document(9, OLD) == 2
    assert store.count_chunks_of_document(1, OLD) == 2


def test_행이_하나도_없는_활성_컬렉션도_지우지_않는다(switcher, connect, store):
    active_setup(connect)
    put_chunks(store, 9, 2, OLD)
    switcher.discard_staged_changes()
    assert OLD in store.list_collections()
    assert store.dropped == []


# ------------------------------------------------------------ 전체 재동기화가 끊긴 경우

def test_전체_재동기화가_끊기면_새_컬렉션을_통째로_지우고_활성_컬렉션은_그대로다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 1, NEW, "STAGED", 3)   # 같은 문서가 두 컬렉션에 있다
    doc_with_chunks(connect, store, 2, NEW, "STAGED", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.list_collections() == [OLD]
    assert store.count_chunks_of_document(1, OLD) == 3
    assert store.dropped == [NEW]
    assert store.deleted == []   # 컬렉션째 지우므로 문서별로 지우지 않는다


def test_행이_생기기_전에_끊겨_chunk만_든_새_컬렉션도_지운다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_chunks(store, 5, 2, NEW)   # stage_document가 chunk를 넣고 행을 쓰기 전에 죽었다
    switcher.discard_staged_changes()
    assert store.list_collections() == [OLD]


def test_활성_컬렉션이_없으면_첫_동기화가_끊긴_새_컬렉션을_지운다(switcher, connect, store):
    doc_with_chunks(connect, store, 1, NEW, "STAGED", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == []
    assert store.list_collections() == []


def test_STAGED_행만_있고_Vector_DB에_없는_컬렉션은_행만_지우고_조회하지_않는다(switcher, connect, store):
    """chunk가 0개인 문서만 스테이징된 새 컬렉션은 Vector DB에 만들어지지 않는다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_doc(connect, 7, NEW, "STAGED", chunk_count=0)
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.deleted == [] and store.dropped == []


# ------------------------------------------------------------ 건드리면 안 되는 것

def test_REMOVING_행이_있는_이전_컬렉션은_건드리지_않는다(switcher, connect, store):
    active_setup(connect, NEW)
    doc_with_chunks(connect, store, 1, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 2)   # 전환 뒤 정리 대기. purge_removed(D-26)의 일
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "REMOVING"), (1, NEW, "ACTIVE")]
    assert store.list_collections() == [OLD, NEW]
    assert store.count_chunks_of_document(1, OLD) == 2


def test_한_컬렉션에_REMOVING과_STAGED가_섞이면_STAGED만_지우고_컬렉션은_남긴다(switcher, connect, store):
    """STAGED 행의 chunk는 행의 컬렉션에서 지운다. 같은 doc_id의 활성 컬렉션 chunk는 그대로다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 5, OTHER, "REMOVING", 2)
    doc_with_chunks(connect, store, 1, OTHER, "STAGED", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == [(5, OTHER, "REMOVING"), (1, OLD, "ACTIVE")]
    assert store.count_chunks_of_document(1, OTHER) == 0
    assert store.count_chunks_of_document(5, OTHER) == 2
    assert store.count_chunks_of_document(1, OLD) == 3
    assert store.deleted == [(1, OTHER)]   # 행의 컬렉션을 넘긴다(None이나 활성 컬렉션이 아니다)
    assert store.dropped == []


@pytest.mark.parametrize("active", [OLD, ""])
def test_활성이_아닌_컬렉션에_ACTIVE_행만_있으면_지우지_않는다(switcher, connect, store, active):
    """활성 컬렉션 이름이 어긋났거나 설정이 없는 손상 상태. 검색 가능한 문서의 chunk를 지우면 안 된다(D-28이 보고)."""
    if active:
        active_setup(connect, active)
    doc_with_chunks(connect, store, 3, NEW, "ACTIVE", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == [(3, NEW, "ACTIVE")]
    assert store.count_chunks_of_document(3, NEW) == 2
    assert store.dropped == []


def test_STAGED와_ACTIVE가_섞인_비활성_컬렉션은_지우지_않는다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 3, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 4, NEW, "STAGED", 2)
    switcher.discard_staged_changes()
    assert rows(connect) == [(3, NEW, "ACTIVE")]
    assert store.count_chunks_of_document(3, NEW) == 2 and store.count_chunks_of_document(4, NEW) == 0


def test_접두어가_없는_컬렉션은_행이_없어도_지우지_않는다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_chunks(store, 1, 2, "manual_chunks")   # 서버 기본 컬렉션 이름(같은 Chroma 경로를 쓰는 개발 환경)
    put_chunks(store, 1, 2, "other_data")
    put_chunks(store, 1, 2, "Chunks_1")    # 대소문자가 다르면 앱이 만든 이름이 아니다
    put_chunks(store, 1, 2, NEW)           # 접두어가 있고 행이 없는 것만 지운다
    switcher.discard_staged_changes()
    assert store.list_collections() == sorted(["Chunks_1", OLD, "manual_chunks", "other_data"])


def test_컬렉션_이름_접두어는_D_32가_같이_쓰는_상수다():
    assert COLLECTION_PREFIX == "chunks_"
    assert OLD.startswith(COLLECTION_PREFIX) and NEW.startswith(COLLECTION_PREFIX)


# ------------------------------------------------------------ 불완전한 흔적

def test_chunk가_일부만_있거나_없는_STAGED_행도_예외_없이_지운다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_doc(connect, 2, OLD, "STAGED", chunk_count=5)
    put_chunks(store, 2, 1, OLD)                     # 5개 중 1개만 들어갔다
    put_doc(connect, 3, OLD, "STAGED", chunk_count=4)  # chunk는 하나도 없다
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.count_chunks_of_document(2, OLD) == 0


def test_아무것도_없으면_아무_일도_하지_않는다(switcher, connect, store):
    switcher.discard_staged_changes()
    assert store.deleted == [] and store.dropped == []
    assert rows(connect) == []


def test_두_번_불러도_결과가_같고_두_번째는_아무것도_지우지_않는다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    doc_with_chunks(connect, store, 3, NEW, "STAGED", 2)
    switcher.discard_staged_changes()
    first = state(connect, store)
    store.reset_calls()
    switcher.discard_staged_changes()
    assert state(connect, store) == first
    assert store.deleted == [] and store.dropped == []


# ------------------------------------------------------------ 중간 실패 뒤 다시 부르기

def _crash_scenario(connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    doc_with_chunks(connect, store, 3, OLD, "STAGED", 2)
    doc_with_chunks(connect, store, 4, OTHER, "REMOVING", 2)
    doc_with_chunks(connect, store, 5, NEW, "STAGED", 2)


def _converged(connect, store):
    return (
        rows(connect) == [(4, OTHER, "REMOVING"), (1, OLD, "ACTIVE")]
        and store.list_collections() == [OTHER, OLD]   # 이름순: chunks_2... < chunks_3...
        and store.count_chunks_of_document(1, OLD) == 3
        and store.count_chunks_of_document(4, OTHER) == 2
        and store.count_chunks_of_document(2, OLD) == 0
        and store.count_chunks_of_document(3, OLD) == 0
    )


@pytest.mark.parametrize("fail_at", [1, 2])
def test_chunk를_지우다_실패하면_STAGED_행이_남고_다시_부르면_끝까지_지운다(switcher, connect, store, fail_at):
    _crash_scenario(connect, store)
    store.fail_delete_at = fail_at
    with pytest.raises(RuntimeError, match="delete 실패"):
        switcher.discard_staged_changes()
    left = [r for r in rows(connect) if r[2] == "STAGED"]
    assert {r[0] for r in left} == {2, 3, 5}   # 행이 할 일 목록이다. 하나도 지워지지 않았다
    assert NEW in store.list_collections()
    store.fail_delete_at = None
    switcher.discard_staged_changes()
    assert _converged(connect, store)


def test_컬렉션을_지우다_실패하면_행은_이미_없고_다시_부르면_컬렉션을_지운다(switcher, connect, store):
    _crash_scenario(connect, store)
    store.fail_drop = True
    with pytest.raises(RuntimeError, match="drop 실패"):
        switcher.discard_staged_changes()
    assert [r for r in rows(connect) if r[2] == "STAGED"] == []
    assert NEW in store.list_collections()          # 행 없는 비활성 접두어 컬렉션이 남아 다음 호출이 지운다
    store.fail_drop = False
    switcher.discard_staged_changes()
    assert _converged(connect, store)


def test_행을_지우다_실패하면_chunk는_지워졌고_컬렉션은_남고_다시_부르면_수렴한다(switcher, connect, store, monkeypatch):
    _crash_scenario(connect, store)
    real = switcher._catalog.delete_staged
    calls = []

    def failing(conn):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn)

    monkeypatch.setattr(switcher._catalog, "delete_staged", failing)
    with pytest.raises(sqlite3.OperationalError):
        switcher.discard_staged_changes()
    assert {r[0] for r in rows(connect) if r[2] == "STAGED"} == {2, 3, 5}   # 롤백됐다
    assert store.count_chunks_of_document(2, OLD) == 0
    assert NEW in store.list_collections()           # 행이 남아 있으니 컬렉션은 아직 지우지 않았다
    switcher.discard_staged_changes()
    assert _converged(connect, store)


def test_컬렉션_목록을_읽지_못하면_아무것도_바꾸지_않고_예외를_올린다(switcher, connect, store):
    _crash_scenario(connect, store)
    before = state(connect, store)
    store.fail_list = True
    with pytest.raises(RuntimeError, match="list 실패"):
        switcher.discard_staged_changes()
    store.fail_list = False   # 상태를 읽으려면 목록 조회가 되어야 한다
    assert state(connect, store) == before and store.deleted == [] and store.dropped == []


# ------------------------------------------------------------ 잠금

def _run_in_thread(fn, timeout=5):
    errors: list[BaseException] = []

    def target():
        try:
            fn()
        except BaseException as e:   # noqa: BLE001 - 스레드의 예외를 테스트로 가져온다
            errors.append(e)

    t = threading.Thread(target=target)
    t.start()
    t.join(timeout)
    return (not t.is_alive()), errors


def test_다른_스레드가_쓰기_잠금을_쥐고_있어도_막히지_않는다(switcher, connect, store):
    _crash_scenario(connect, store)
    held, release = threading.Event(), threading.Event()

    def hold():
        with switcher.index_lock.writing():
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    try:
        finished, errors = _run_in_thread(switcher.discard_staged_changes)
    finally:
        release.set()
        holder.join(5)
    assert finished and errors == []
    assert _converged(connect, store)


def test_읽기_잠금이나_쓰기_잠금_안에서_불러도_IndexLockError가_나지_않는다(switcher, connect, store):
    _crash_scenario(connect, store)
    with switcher.index_lock.reading():
        switcher.discard_staged_changes()
    store.reset_calls()
    with switcher.index_lock.writing():
        switcher.discard_staged_changes()


# ------------------------------------------------------------ 이웃 항목과의 연계

def test_정리_뒤에도_검색_범위와_무결성_검사는_그대로이고_같은_문서를_다시_스테이징할_수_있다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    doc_with_chunks(connect, store, 3, NEW, "STAGED", 2)
    scope_before = switcher.current_scope(1)
    switcher.discard_staged_changes()
    assert switcher.current_scope(1) == scope_before
    assert switcher.check_integrity() is False
    # 같은 문서를 같은 컬렉션에 다시 받을 수 있다(충돌 ValueError가 나지 않는다)
    switcher.stage_document(
        entry(doc_id=2, chunk_count=2, version="1"),
        [page([item(doc_id=2, seq=0, version="1"), item(doc_id=2, seq=1, version="1")], doc_id=2, total=2)],
    )
    assert (2, OLD, "STAGED") in rows(connect)
    assert store.count_chunks_of_document(2, OLD) == 2


def test_vector_store_없이_만들면_RuntimeError이고_DB를_건드리지_않는다(connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    with pytest.raises(RuntimeError, match="vector_store"):
        LocalIndexSwitcher(connect).discard_staged_changes()
    assert rows(connect) == [(2, OLD, "STAGED")]


def test_vector_store_없으면_DB_연결을_열기_전에_RuntimeError(connect):
    opened = []

    def counting_connect():
        opened.append(1)
        return connect()

    with pytest.raises(RuntimeError, match="vector_store"):
        LocalIndexSwitcher(counting_connect).discard_staged_changes()
    assert opened == []


def test_활성_컬렉션과_행_목록은_한_연결_한_읽기_트랜잭션에서_읽는다(connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    seen: list[tuple[str, int, bool]] = []

    class SpySettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            seen.append(("settings", id(conn), conn.in_transaction))
            return super().get_many(conn, keys)

    class SpyCatalog(LocalCatalogRepository):
        def list_docs(self, conn, collection=None, status=None):
            seen.append(("rows", id(conn), conn.in_transaction))
            return super().list_docs(conn, collection, status)

    LocalIndexSwitcher(connect, catalog=SpyCatalog(), settings=SpySettings(), vector_store=store).discard_staged_changes()
    assert [s[0] for s in seen] == ["settings", "rows"]
    assert seen[0][1] == seen[1][1]                  # 같은 연결
    assert seen[0][2] is True and seen[1][2] is True  # 설정을 읽을 때 이미 읽기 트랜잭션이 열려 있다
    assert rows(connect) == []


def test_chunk_삭제가_중간에_실패해도_검색_범위와_무결성_검사는_그대로이고_다시_불러야_스테이징할_수_있다(switcher, connect, store):
    """2단계 실패 뒤: chunk가 일부 지워진 STAGED 행이 남는다. 검색·D-28에는 안 보이지만 D-24는 충돌로 거절한다
    (그래서 D-22는 정리가 실패하면 그 동기화를 중단해야 한다). 다시 부르면 수렴하고 스테이징이 된다."""
    _crash_scenario(connect, store)
    scope_before = switcher.current_scope(1)
    store.fail_delete_at = 2   # 문서 2의 chunk는 지워졌고 문서 3에서 실패
    with pytest.raises(RuntimeError, match="delete 실패"):
        switcher.discard_staged_changes()
    assert store.count_chunks_of_document(2, OLD) == 0 and store.count_chunks_of_document(3, OLD) == 2
    assert switcher.current_scope(1) == scope_before
    assert switcher.check_integrity() is False
    doc2 = entry(doc_id=2, chunk_count=2, version="1")
    pages2 = [page([item(doc_id=2, seq=0, version="1"), item(doc_id=2, seq=1, version="1")], doc_id=2, total=2)]
    with pytest.raises(ValueError, match="discard_staged_changes"):
        switcher.stage_document(doc2, pages2)
    store.fail_delete_at = None
    switcher.discard_staged_changes()
    assert _converged(connect, store)
    switcher.stage_document(doc2, pages2)
    assert (2, OLD, "STAGED") in rows(connect)


def test_돌려주는_값은_None이다(switcher, connect, store):
    _crash_scenario(connect, store)
    assert switcher.discard_staged_changes() is None


def test_지운_것이_있을_때만_INFO_로그를_남긴다(switcher, connect, store, caplog):
    active_setup(connect)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.discard_staged_changes()
    assert [r for r in caplog.records if r.name == SWITCHER_LOGGER] == []
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    doc_with_chunks(connect, store, 3, NEW, "STAGED", 2)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.discard_staged_changes()
    infos = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1 and "STAGED 행 2개" in infos[0] and NEW in infos[0]


@pytest.mark.parametrize("what", ["STAGED 행만", "컬렉션만"])
def test_STAGED_행만_지웠거나_컬렉션만_지웠어도_INFO_로그를_남기고_chunk_수를_센다(switcher, connect, store, caplog, what):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    if what == "STAGED 행만":
        doc_with_chunks(connect, store, 2, OLD, "STAGED", 3)
        doc_with_chunks(connect, store, 3, OLD, "STAGED", 2)
    else:
        put_chunks(store, 5, 2, NEW)   # 행이 생기기 전에 끊긴 새 컬렉션
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.discard_staged_changes()
    infos = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1
    if what == "STAGED 행만":
        assert "STAGED 행 2개(chunk 5개)" in infos[0]
    else:
        assert "STAGED 행 0개" in infos[0] and NEW in infos[0]


# ------------------------------------------------------------ 지울 컬렉션 판정

@pytest.mark.parametrize(
    ("existing", "active", "kept", "expected"),
    [
        ([NEW, OLD, OTHER], OLD, {OTHER}, [NEW]),                        # 활성과 행이 있는 컬렉션은 남긴다
        (["manual_chunks", "x", NEW], "", set(), [NEW]),                 # 접두어가 없으면 남긴다
        (["chunks", "chunks1", "chunksX_1", NEW], "", set(), [NEW]),     # 밑줄까지가 접두어다
        ([OTHER, NEW, OLD], "", set(), sorted([OTHER, NEW, OLD])),       # 정렬해서 돌려준다
        ([], OLD, set(), []),
        ([OLD], OLD, set(), []),                                         # 행이 없어도 활성이면 남긴다
    ],
)
def test_collections_to_drop(existing, active, kept, expected):
    assert LocalIndexSwitcher._collections_to_drop(existing, active, kept) == expected


# ------------------------------------------------------------ 여러 컬렉션에 흩어진 흔적

def test_여러_컬렉션의_STAGED_행과_지울_컬렉션을_모두_처리한다(switcher, connect, store):
    """행은 컬렉션 이름순으로 읽힌다. 컬렉션째 지울 컬렉션의 STAGED 행이 앞에 와도 뒤의 행의 chunk를 지우고,
    지울 컬렉션이 여럿이면 모두 지운다."""
    first = "chunks_1_20260901T000000"   # 이름순으로 활성 컬렉션보다 앞이다
    missing = "chunks_0_20260801T000000"  # chunk 0개 문서만 스테이징돼 Vector DB에 없다
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_doc(connect, 6, missing, "STAGED", chunk_count=0)
    doc_with_chunks(connect, store, 5, first, "STAGED", 2)
    doc_with_chunks(connect, store, 2, OLD, "STAGED", 2)
    put_chunks(store, 7, 2, NEW)   # 행이 생기기 전에 끊긴 또 하나의 새 컬렉션
    switcher.discard_staged_changes()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.deleted == [(2, OLD)]
    assert store.dropped == [first, NEW]
    assert store.list_collections() == [OLD]
    assert store.count_chunks_of_document(1, OLD) == 2


def test_Vector_DB를_다루는_동안에는_읽기_트랜잭션을_잡고_있지_않는다(connect, db_path):
    """롤백 저널 모드에서 읽기 트랜잭션이 열려 있으면 다른 연결의 commit이 막힌다(check_integrity와 같은 이유)."""
    active_setup(connect)
    blocked: list[str] = []

    class ProbeStore(SpyStore):
        def _probe(self, where):
            other = sqlite3.connect(str(db_path), timeout=0)
            try:
                other.execute("INSERT INTO device_settings (key, value) VALUES ('probe', '1')")
                other.execute("DELETE FROM device_settings WHERE key = 'probe'")
                other.commit()
            except sqlite3.OperationalError:
                blocked.append(where)
            finally:
                other.close()

        def list_collections(self):
            self._probe("list_collections")
            return super().list_collections()

        def delete_chunks_of_document(self, doc_id, collection=None):
            self._probe("delete_chunks_of_document")
            return super().delete_chunks_of_document(doc_id, collection)

    probe = ProbeStore()
    doc_with_chunks(connect, probe, 2, OLD, "STAGED", 2)
    LocalIndexSwitcher(connect, vector_store=probe).discard_staged_changes()
    assert blocked == []
    assert rows(connect) == []
