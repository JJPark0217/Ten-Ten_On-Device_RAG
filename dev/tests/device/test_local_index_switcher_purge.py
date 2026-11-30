"""LocalIndexSwitcher.purge_removed(D-26) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.index_lock import IndexLock, IndexLockError
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry, SyncPlan

from .test_local_index_switcher_discard import (
    NEW,
    OLD,
    OTHER,
    SWITCHER_LOGGER,
    SpyStore,
    put_chunks,
    put_setting,
    rows,
    state,
)
from .test_local_index_switcher_stage import item, page

T = 5.0
FIRST = "chunks_1_20260901T000000"     # 이름순으로 OTHER·OLD·NEW보다 앞
MISSING = "chunks_0_20260801T000000"   # 행만 있고 Vector DB에는 없는 컬렉션(chunk 0개 문서만 있었다)


class LockSpyStore(SpyStore):
    """SpyStore + 호출 때 쓰기 잠금을 쥐고 있었는지 기록."""

    def __init__(self) -> None:
        super().__init__()
        self.lock: IndexLock | None = None
        self.under_lock: list[tuple[str, bool]] = []

    def _note(self, what):
        if self.lock is not None:
            self.under_lock.append((what, self.lock.writer_active))

    def delete_chunks_of_document(self, doc_id, collection=None):
        self._note("delete")
        return super().delete_chunks_of_document(doc_id, collection)

    def drop_collection(self, collection):
        self._note("drop")
        super().drop_collection(collection)


@pytest.fixture
def store() -> LockSpyStore:
    return LockSpyStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    return s


def put_doc(connect, doc_id, collection, status, chunk_count=2, staged_at=None) -> None:
    """discard 테스트의 put_doc과 같은 행. staged_at=None인 STAGED 행은 수신 중이다."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status, staged_at) VALUES (?, ?, ?, '1', 1, '공통', ?, ?, ?)",
            (doc_id, collection, f"매뉴얼{doc_id}", chunk_count, status, staged_at),
        )


def doc_with_chunks(connect, store, doc_id, collection, status, n=2, staged_at=None) -> None:
    put_doc(connect, doc_id, collection, status, chunk_count=n, staged_at=staged_at)
    put_chunks(store, doc_id, n, collection)


def active_setup(connect, active=OLD):
    put_setting(connect, active_collection=active, db_version=3, applied_level=1)


def _run_in_thread(fn):
    errors: list[BaseException] = []

    def target():
        try:
            fn()
        except BaseException as e:   # noqa: BLE001 - 스레드의 예외를 테스트로 가져온다
            errors.append(e)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, errors


def wait_until(pred, timeout=T) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.001)
    return pred()


def hold_read_lock(lock: IndexLock):
    """다른 스레드에서 읽기 잠금을 쥔다. (스레드, 쥠 이벤트, 놓기 이벤트)."""
    held, release = threading.Event(), threading.Event()

    def hold():
        with lock.reading():
            held.set()
            release.wait(T)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert held.wait(T)
    return t, release


# ------------------------------------------------------------ 일반

def test_활성_컬렉션의_REMOVING_행과_chunk만_지우고_ACTIVE_STAGED는_그대로다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    doc_with_chunks(connect, store, 3, OLD, "STAGED", 2, staged_at="2026-11-01T00:00:00+09:00")
    doc_with_chunks(connect, store, 4, OLD, "STAGED", 1)   # 수신 중
    switcher.purge_removed()
    assert rows(connect) == [(1, OLD, "ACTIVE"), (3, OLD, "STAGED"), (4, OLD, "STAGED")]
    assert store.count_chunks_of_document(2, OLD) == 0
    assert [store.count_chunks_of_document(d, OLD) for d in (1, 3, 4)] == [3, 2, 1]
    assert store.deleted == [(2, OLD)]   # 행의 컬렉션을 넘긴다(None이 아니다)
    assert store.dropped == []


def test_전체_재동기화_뒤_이전_컬렉션은_문서별로_지우지_않고_통째로_drop한다(switcher, connect, store):
    active_setup(connect, NEW)
    doc_with_chunks(connect, store, 1, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 3)
    doc_with_chunks(connect, store, 3, OLD, "REMOVING", 2)
    switcher.purge_removed()
    assert rows(connect) == [(1, NEW, "ACTIVE"), (2, NEW, "ACTIVE")]
    assert store.list_collections() == [NEW]
    assert store.deleted == []
    assert store.dropped == [OLD]
    assert store.count_chunks_of_document(1, NEW) == 2


def test_비활성_컬렉션의_잔여_REMOVING은_다른_행이_있으면_문서별로만_지운다(switcher, connect, store):
    active_setup(connect, NEW)
    doc_with_chunks(connect, store, 1, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 5, OTHER, "REMOVING", 2)
    doc_with_chunks(connect, store, 6, OTHER, "ACTIVE", 2)   # 비활성 컬렉션의 ACTIVE 잔여 행(전체 재동기화가 내릴 때까지 대상 아님)
    switcher.purge_removed()
    assert rows(connect) == [(6, OTHER, "ACTIVE"), (1, NEW, "ACTIVE")]
    assert store.deleted == [(5, OTHER)]
    assert store.dropped == []
    assert store.count_chunks_of_document(6, OTHER) == 2 and store.count_chunks_of_document(5, OTHER) == 0


def test_행_없는_비활성_접두어_컬렉션을_drop한다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_chunks(store, 9, 2, OTHER)   # drop 실패나 비정상 종료로 남은 컬렉션
    switcher.purge_removed()
    assert store.dropped == [OTHER]
    assert store.list_collections() == [OLD]
    assert rows(connect) == [(1, OLD, "ACTIVE")]


def test_활성_컬렉션과_접두어_없는_컬렉션은_행이_없어도_지우지_않고_기본_컬렉션의_같은_doc_id_chunk도_남긴다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    put_chunks(store, 2, 3, "manual_chunks")   # 서버 기본 컬렉션 이름에 같은 doc_id(같은 Chroma 경로를 쓰는 개발 환경)
    put_chunks(store, 9, 2, OLD)           # 활성 컬렉션의 행 없는 chunk
    put_chunks(store, 1, 2, "other_data")
    put_chunks(store, 1, 2, "Chunks_1")
    switcher.purge_removed()
    assert rows(connect) == []
    assert store.deleted == [(2, OLD)]
    assert store.dropped == []
    assert store.count_chunks_of_document(2, "manual_chunks") == 3
    assert store.count_chunks_of_document(9, OLD) == 2
    assert store.list_collections() == sorted(["Chunks_1", OLD, "manual_chunks", "other_data"])


def test_활성_컬렉션이_REMOVING만_남아도_drop하지_않는다(switcher, connect, store):
    """일반 동기화가 모든 문서를 remove한 경우. 활성 컬렉션은 이름으로 제외된다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 2)
    switcher.purge_removed()
    assert store.dropped == [] and OLD in store.list_collections()
    assert store.deleted == [(1, OLD)]


@pytest.mark.parametrize("staged_at", [None, "2026-11-01T00:00:00+09:00"], ids=["수신중", "완료"])
@pytest.mark.parametrize("with_removing", [True, False])
def test_STAGED_행만_남은_비활성_컬렉션은_지우지_않는다(switcher, connect, store, staged_at, with_removing):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 4, NEW, "STAGED", 2, staged_at=staged_at)
    if with_removing:
        doc_with_chunks(connect, store, 5, NEW, "REMOVING", 2)
    switcher.purge_removed()
    assert rows(connect) == [(1, OLD, "ACTIVE"), (4, NEW, "STAGED")]
    assert store.dropped == []
    assert store.count_chunks_of_document(4, NEW) == 2
    assert store.deleted == ([(5, NEW)] if with_removing else [])


def test_Vector_DB에_없는_컬렉션의_REMOVING_행은_조회하지_않고_행만_지운다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    put_doc(connect, 7, MISSING, "REMOVING", chunk_count=0)
    switcher.purge_removed()
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.deleted == [] and store.dropped == []


# ------------------------------------------------------------ 같은 doc_id가 두 컬렉션에

def test_같은_doc_id_이전_컬렉션을_drop해도_새_컬렉션의_chunk는_남는다(switcher, connect, store):
    active_setup(connect, NEW)
    doc_with_chunks(connect, store, 1, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 3)
    switcher.purge_removed()
    assert rows(connect) == [(1, NEW, "ACTIVE")]
    assert store.dropped == [OLD] and store.deleted == []
    assert store.count_chunks_of_document(1, NEW) == 2


def test_같은_doc_id_이전_컬렉션이_남아도_새_컬렉션의_chunk는_남는다(switcher, connect, store):
    active_setup(connect, NEW)
    doc_with_chunks(connect, store, 1, NEW, "ACTIVE", 2)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 3)
    doc_with_chunks(connect, store, 2, OLD, "ACTIVE", 2)   # OLD가 kept가 된다
    switcher.purge_removed()
    assert rows(connect) == [(2, OLD, "ACTIVE"), (1, NEW, "ACTIVE")]
    assert store.deleted == [(1, OLD)] and store.dropped == []
    assert store.count_chunks_of_document(1, NEW) == 2
    assert store.count_chunks_of_document(1, OLD) == 0


def test_활성_컬렉션의_REMOVING과_같은_doc_id의_다른_컬렉션_STAGED는_건드리지_않는다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 2)
    doc_with_chunks(connect, store, 1, NEW, "STAGED", 3, staged_at="2026-11-01T00:00:00+09:00")
    switcher.purge_removed()
    assert rows(connect) == [(1, NEW, "STAGED")]
    assert store.count_chunks_of_document(1, NEW) == 3
    assert store.deleted == [(1, OLD)]


# ------------------------------------------------------------ 여러 컬렉션

def test_여러_컬렉션의_REMOVING_행과_지울_컬렉션을_모두_처리한다(switcher, connect, store):
    """행은 컬렉션 이름순으로 읽힌다. Vector DB에 없는 컬렉션과 컬렉션째 지울 컬렉션의 행이 앞에 와도 뒤의 행의
    chunk를 지우고, 지울 컬렉션이 여럿이면 모두 지운다."""
    active_setup(connect)
    put_doc(connect, 7, MISSING, "REMOVING", chunk_count=0)     # 맨 앞, Vector DB에 없음
    doc_with_chunks(connect, store, 5, FIRST, "REMOVING", 2)    # FIRST는 ACTIVE 잔여 행이 있어 남는다
    doc_with_chunks(connect, store, 6, FIRST, "ACTIVE", 2)
    doc_with_chunks(connect, store, 8, OTHER, "REMOVING", 2)    # OTHER는 REMOVING뿐이라 drop
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    put_chunks(store, 9, 2, NEW)                                # 행 없는 비활성 접두어 컬렉션도 drop
    switcher.purge_removed()
    assert rows(connect) == [(6, FIRST, "ACTIVE"), (1, OLD, "ACTIVE")]
    assert store.deleted == [(5, FIRST), (2, OLD)]
    assert store.dropped == [OTHER, NEW]
    assert store.list_collections() == [FIRST, OLD]
    assert store.count_chunks_of_document(6, FIRST) == 2 and store.count_chunks_of_document(1, OLD) == 2


# ------------------------------------------------------------ 이웃 항목과의 통합

def ent2(doc_id) -> SyncDocEntry:
    """stage 테스트의 item() 기본값(문서명 '매뉴얼', 버전 '2', 등급 1)과 맞는 계획 항목."""
    return SyncDocEntry(doc_id=doc_id, doc_name="매뉴얼", version="2", access_level=1, chunk_count=2)


def stage(switcher, doc_id, collection=None):
    switcher.stage_document(
        ent2(doc_id), [page([item(doc_id=doc_id, seq=0), item(doc_id=doc_id, seq=1)], doc_id=doc_id, total=2)],
        collection=collection,
    )


def test_통합_일반_동기화_스테이징_전환_정리(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 3, OLD, "ACTIVE", 2)
    stage(switcher, 2)
    switcher.commit_switch(SyncPlan(target_db_version=4, full_resync=False, applied_level=1, add=[ent2(2)], remove=[1]))
    scope = switcher.current_scope(1)
    assert scope.doc_ids == {2, 3}
    switcher.purge_removed()
    assert rows(connect) == [(2, OLD, "ACTIVE"), (3, OLD, "ACTIVE")]
    assert store.count_chunks_of_document(1, OLD) == 0
    assert switcher.current_scope(1) == scope
    assert switcher.check_integrity() is False


def test_통합_전체_재동기화_스테이징_전환_정리(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 3, OLD, "ACTIVE", 2)
    stage(switcher, 1, NEW)
    stage(switcher, 2, NEW)
    switcher.commit_switch(
        SyncPlan(target_db_version=9, full_resync=True, applied_level=1, add=[ent2(1), ent2(2)], remove=[]),
        new_collection=NEW,
    )
    store.reset_calls()
    switcher.purge_removed()
    assert rows(connect) == [(1, NEW, "ACTIVE"), (2, NEW, "ACTIVE")]
    assert store.dropped == [OLD] and store.deleted == []
    assert store.list_collections() == [NEW]
    scope = switcher.current_scope(1)
    assert (scope.collection, scope.doc_ids) == (NEW, {1, 2})
    assert switcher.check_integrity() is False


def test_통합_등급_하향으로_내린_문서를_정리하면_같은_doc_id를_다시_스테이징할_수_있다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "REMOVING", 2)
    with pytest.raises(ValueError, match="purge_removed"):
        stage(switcher, 1)                 # REMOVING 행이 남아 충돌한다
    switcher.purge_removed()
    stage(switcher, 1)
    with connect() as conn:
        [row] = LocalCatalogRepository().list_docs(conn)
    assert (row.doc_id, row.collection, row.status.value) == (1, OLD, "STAGED") and row.staged_at is not None
    assert store.count_chunks_of_document(1, OLD) == 2


# ------------------------------------------------------------ 무동작

class CountingLock(IndexLock):
    def __init__(self) -> None:
        super().__init__()
        self.writing_calls = 0

    def writing(self, timeout=None):
        self.writing_calls += 1
        return super().writing(timeout)


@pytest.mark.parametrize("setup", ["빈 DB", "ACTIVE와 STAGED만"])
def test_지울_것이_없으면_쓰기_잠금을_잡지_않고_두_번_불러도_같다(connect, store, setup):
    lock = CountingLock()
    s = LocalIndexSwitcher(connect, index_lock=lock, vector_store=store)
    if setup != "빈 DB":
        active_setup(connect)
        doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
        doc_with_chunks(connect, store, 2, NEW, "STAGED", 2)
    before = state(connect, store)
    assert s.purge_removed() is None
    s.purge_removed()
    assert lock.writing_calls == 0
    assert state(connect, store) == before
    assert store.deleted == [] and store.dropped == []


def test_지운_뒤_다시_부르면_아무것도_하지_않고_잠금도_잡지_않는다(connect, store):
    lock = CountingLock()
    s = LocalIndexSwitcher(connect, index_lock=lock, vector_store=store)
    _scenario(connect, store)
    s.purge_removed()
    assert lock.writing_calls == 1
    first = state(connect, store)
    store.reset_calls()
    s.purge_removed()
    assert lock.writing_calls == 1
    assert state(connect, store) == first
    assert store.deleted == [] and store.dropped == []


@pytest.mark.parametrize("what", ["행만", "drop만"])
def test_행만_있거나_drop만_있어도_쓰기_잠금을_잡는다(connect, store, what):
    lock = CountingLock()
    s = LocalIndexSwitcher(connect, index_lock=lock, vector_store=store)
    active_setup(connect)
    if what == "행만":
        doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    else:
        put_chunks(store, 9, 2, OTHER)
    s.purge_removed()
    assert lock.writing_calls == 1


# ------------------------------------------------------------ 잠금

def _scenario(connect, store):
    """활성 OLD: ACTIVE 1·REMOVING 2. 이전 컬렉션 OTHER: REMOVING 1·4(drop 대상). FIRST: REMOVING 5·ACTIVE 6(kept)."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    doc_with_chunks(connect, store, 1, OTHER, "REMOVING", 2)
    doc_with_chunks(connect, store, 4, OTHER, "REMOVING", 2)
    doc_with_chunks(connect, store, 5, FIRST, "REMOVING", 2)
    doc_with_chunks(connect, store, 6, FIRST, "ACTIVE", 2)


def _converged(connect, store) -> bool:
    return (
        rows(connect) == [(6, FIRST, "ACTIVE"), (1, OLD, "ACTIVE")]
        and store.list_collections() == [FIRST, OLD]
        and store.count_chunks_of_document(1, OLD) == 3
        and store.count_chunks_of_document(6, FIRST) == 2
        and store.count_chunks_of_document(2, OLD) == 0
        and store.count_chunks_of_document(5, FIRST) == 0
    )


def test_정상_실행의_최종_상태(switcher, connect, store):
    _scenario(connect, store)
    switcher.purge_removed()
    assert _converged(connect, store)
    assert store.deleted == [(5, FIRST), (2, OLD)] and store.dropped == [OTHER]


def test_chunk_삭제_행_삭제_커밋_drop이_모두_쓰기_잠금_안에서_일어난다(connect, store, monkeypatch):
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    _scenario(connect, store)
    events: list[tuple[str, bool]] = []
    real_delete = s._catalog.delete_removing

    def spy_delete(conn, ids, collection):
        events.append(("delete_removing", s.index_lock.writer_active))
        return real_delete(conn, ids, collection)

    monkeypatch.setattr(s._catalog, "delete_removing", spy_delete)
    real_connect = s._connect

    class ExitSpy:
        def __init__(self):
            self._ctx = real_connect()

        def __enter__(self):
            return self._ctx.__enter__()

        def __exit__(self, *exc):
            result = self._ctx.__exit__(*exc)   # 여기서 커밋된다
            events.append(("commit", s.index_lock.writer_active))
            return result

    monkeypatch.setattr(s, "_connect", ExitSpy)
    s.purge_removed()
    assert _converged(connect, store)
    assert store.under_lock and all(held for _, held in store.under_lock)
    assert {w for w, _ in store.under_lock} == {"delete", "drop"}
    assert ("delete_removing", True) in events
    # 연결: 0단계 스냅샷(잠금 밖), 잠금 안 스냅샷, 행 삭제 커밋
    assert [held for what, held in events if what == "commit"] == [False, True, True]
    assert not s.index_lock.writer_active


def test_읽기_잠금을_쥔_다른_스레드가_끝날_때까지_기다린다(switcher, connect, store):
    _scenario(connect, store)
    before = state(connect, store)
    holder, release = hold_read_lock(switcher.index_lock)
    try:
        t, errors = _run_in_thread(switcher.purge_removed)
        assert wait_until(lambda: switcher.index_lock.writers_waiting == 1)
        t.join(0.2)
        assert t.is_alive()
        assert state(connect, store) == before and store.deleted == [] and store.dropped == []
    finally:
        release.set()
        holder.join(T)
    t.join(T)
    assert not t.is_alive() and errors == []
    assert _converged(connect, store)


@pytest.mark.parametrize("mode", ["reading", "writing"])
@pytest.mark.parametrize("has_work", [True, False])
def test_같은_스레드가_잠금을_쥔_채_부르면_지울_것이_없어도_IndexLockError(switcher, connect, store, mode, has_work):
    if has_work:
        _scenario(connect, store)
    before = state(connect, store)
    with getattr(switcher.index_lock, mode)():
        with pytest.raises(IndexLockError):
            switcher.purge_removed()
    assert state(connect, store) == before
    assert store.deleted == [] and store.dropped == []
    switcher.purge_removed()   # 잠금 밖에서는 정상
    if has_work:
        assert _converged(connect, store)


def test_잠금_안에서_부르면_DB와_Vector_DB를_건드리기_전에_거절한다(connect, store):
    opened = []

    def counting_connect():
        opened.append(1)
        return connect()

    s = LocalIndexSwitcher(counting_connect, vector_store=store)
    store.fail_list = True   # 목록을 읽었다면 이 예외가 먼저 났을 것
    with s.index_lock.reading():
        with pytest.raises(IndexLockError):
            s.purge_removed()
    assert opened == []


def test_잠금을_기다리는_동안_추가된_REMOVING_행도_다시_읽어_지운다(switcher, connect, store):
    """0단계 결과를 그대로 쓰지 않고 쓰기 잠금 안에서 다시 읽는다(검토 L1)."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    holder, release = hold_read_lock(switcher.index_lock)
    try:
        t, errors = _run_in_thread(switcher.purge_removed)
        assert wait_until(lambda: switcher.index_lock.writers_waiting == 1)   # 0단계가 끝나고 잠금을 기다린다
        doc_with_chunks(connect, store, 3, OLD, "REMOVING", 2)
        put_chunks(store, 9, 2, OTHER)
    finally:
        release.set()
        holder.join(T)
    t.join(T)
    assert not t.is_alive() and errors == []
    assert rows(connect) == [(1, OLD, "ACTIVE")]
    assert store.count_chunks_of_document(3, OLD) == 0
    assert OTHER not in store.list_collections()


def test_잠금을_기다리는_동안_지울_것이_사라지면_아무것도_지우지_않고_로그도_없다(switcher, connect, store, caplog):
    active_setup(connect)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    holder, release = hold_read_lock(switcher.index_lock)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        try:
            t, errors = _run_in_thread(switcher.purge_removed)
            assert wait_until(lambda: switcher.index_lock.writers_waiting == 1)
            with connect() as conn:
                conn.execute("DELETE FROM local_documents")
        finally:
            release.set()
            holder.join(T)
        t.join(T)
    assert not t.is_alive() and errors == []
    assert store.deleted == [] and store.dropped == []
    assert store.count_chunks_of_document(2, OLD) == 2   # 행이 없으니 할 일 목록에서 빠졌다
    assert [r for r in caplog.records if r.name == SWITCHER_LOGGER] == []


def test_잠금을_기다리는_동안_다른_연결이_쓰기_트랜잭션을_시작할_수_있다(switcher, connect, store, db_path):
    """WAL 파일 DB. 쓰기 잠금을 기다리는 동안 SQLite 트랜잭션·연결을 쥐고 있지 않다."""
    _scenario(connect, store)
    holder, release = hold_read_lock(switcher.index_lock)
    try:
        t, errors = _run_in_thread(switcher.purge_removed)
        assert wait_until(lambda: switcher.index_lock.writers_waiting == 1)
        other = sqlite3.connect(str(db_path), timeout=0, isolation_level=None)
        try:
            assert other.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            other.execute("BEGIN IMMEDIATE")
            other.execute("INSERT INTO device_settings (key, value) VALUES ('probe', '1')")
            other.execute("DELETE FROM device_settings WHERE key = 'probe'")
            other.execute("COMMIT")
        finally:
            other.close()
    finally:
        release.set()
        holder.join(T)
    t.join(T)
    assert not t.is_alive() and errors == []
    assert _converged(connect, store)


def test_Vector_DB를_다루는_동안에는_SQLite_트랜잭션을_잡고_있지_않는다(connect, db_path):
    blocked: list[str] = []

    class ProbeStore(LockSpyStore):
        def _probe(self, where):
            other = sqlite3.connect(str(db_path), timeout=0, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("INSERT INTO device_settings (key, value) VALUES ('probe', '1')")
                other.execute("DELETE FROM device_settings WHERE key = 'probe'")
                other.execute("COMMIT")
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

        def drop_collection(self, collection):
            self._probe("drop_collection")
            super().drop_collection(collection)

    probe = ProbeStore()
    _scenario(connect, probe)
    LocalIndexSwitcher(connect, vector_store=probe).purge_removed()
    assert blocked == []
    assert _converged(connect, probe)


def test_활성_컬렉션과_행_목록은_한_연결_한_읽기_트랜잭션에서_읽는다(connect, store):
    _scenario(connect, store)
    seen: list[tuple[str, int, bool]] = []

    class SpySettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            seen.append(("settings", id(conn), conn.in_transaction))
            return super().get_many(conn, keys)

    class SpyCatalog(LocalCatalogRepository):
        def list_docs(self, conn, collection=None, status=None):
            seen.append(("rows", id(conn), conn.in_transaction))
            return super().list_docs(conn, collection, status)

    LocalIndexSwitcher(connect, catalog=SpyCatalog(), settings=SpySettings(), vector_store=store).purge_removed()
    assert [s[0] for s in seen] == ["settings", "rows", "settings", "rows"]   # 0단계와 잠금 안
    for a, b in (seen[0:2], seen[2:4]):
        assert a[1] == b[1] and a[2] is True and b[2] is True
    assert _converged(connect, store)


# ------------------------------------------------------------ 순서와 고장 주입

def test_drop이_실패하면_행은_이미_지워졌고_다시_부르면_컬렉션을_지운다(switcher, connect, store):
    _scenario(connect, store)
    store.fail_drop = True
    with pytest.raises(RuntimeError, match="drop 실패"):
        switcher.purge_removed()
    assert [r for r in rows(connect) if r[2] == "REMOVING"] == []   # 행 삭제가 drop보다 먼저다
    assert OTHER in store.list_collections()
    assert not switcher.index_lock.writer_active
    store.fail_drop = False
    switcher.purge_removed()
    assert _converged(connect, store)


@pytest.mark.parametrize("fail_at", [1, 2])
def test_chunk를_지우다_실패하면_REMOVING_행이_모두_남고_다시_부르면_끝까지_지운다(switcher, connect, store, fail_at):
    _scenario(connect, store)
    store.fail_delete_at = fail_at
    with pytest.raises(RuntimeError, match="delete 실패"):
        switcher.purge_removed()
    removing = {(r[0], r[1]) for r in rows(connect) if r[2] == "REMOVING"}
    assert removing == {(2, OLD), (1, OTHER), (4, OTHER), (5, FIRST)}   # 행은 Vector DB보다 나중에 지운다
    assert OTHER in store.list_collections() and store.dropped == []
    assert not switcher.index_lock.writer_active
    store.fail_delete_at = None
    switcher.purge_removed()
    assert _converged(connect, store)


@pytest.mark.parametrize("fail_on", [1, 2])
def test_행_삭제_커밋이_실패하면_모두_롤백되고_컬렉션은_남고_다시_부르면_수렴한다(switcher, connect, store, monkeypatch, fail_on):
    """fail_on=2: 첫 컬렉션의 행을 지운 뒤 둘째 컬렉션에서 실패해도 한 트랜잭션이라 모두 되돌아간다."""
    _scenario(connect, store)
    real = switcher._catalog.delete_removing
    calls = []

    def failing(conn, ids, collection):
        calls.append(collection)
        if len(calls) == fail_on:
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, ids, collection)

    monkeypatch.setattr(switcher._catalog, "delete_removing", failing)
    with pytest.raises(sqlite3.OperationalError):
        switcher.purge_removed()
    assert {(r[0], r[1]) for r in rows(connect) if r[2] == "REMOVING"} == {(2, OLD), (1, OTHER), (4, OTHER), (5, FIRST)}
    assert store.count_chunks_of_document(2, OLD) == 0
    assert OTHER in store.list_collections() and store.dropped == []
    monkeypatch.undo()
    switcher.purge_removed()
    assert _converged(connect, store)


def test_행_삭제_커밋_직후_중단돼도_다시_부르면_수렴한다(switcher, connect, store, monkeypatch):
    _scenario(connect, store)
    deleted_flag: list[bool] = []
    real_delete = switcher._catalog.delete_removing

    def mark(conn, ids, collection):
        deleted_flag.append(True)
        return real_delete(conn, ids, collection)

    monkeypatch.setattr(switcher._catalog, "delete_removing", mark)
    real_connect = switcher._connect

    class DieAfterCommit:
        def __init__(self):
            self._ctx = real_connect()

        def __enter__(self):
            return self._ctx.__enter__()

        def __exit__(self, *exc):
            result = self._ctx.__exit__(*exc)   # 커밋은 끝났다
            if deleted_flag and not exc[0]:
                deleted_flag.clear()
                raise KeyboardInterrupt
            return result

    monkeypatch.setattr(switcher, "_connect", DieAfterCommit)
    with pytest.raises(KeyboardInterrupt):
        switcher.purge_removed()
    monkeypatch.undo()
    assert [r for r in rows(connect) if r[2] == "REMOVING"] == []   # 커밋됐다
    assert OTHER in store.list_collections() and store.dropped == []
    assert not switcher.index_lock.writer_active
    switcher.purge_removed()
    assert _converged(connect, store)
    assert store.dropped == [OTHER]


def test_컬렉션_목록을_읽지_못하면_아무것도_바꾸지_않고_예외를_올린다(switcher, connect, store):
    _scenario(connect, store)
    before = state(connect, store)
    store.fail_list = True
    with pytest.raises(RuntimeError, match="list 실패"):
        switcher.purge_removed()
    store.fail_list = False
    assert state(connect, store) == before and store.deleted == [] and store.dropped == []


def test_목록을_읽는_사이_스테이징이_끼어도_그_새_컬렉션은_지우지_않는다(switcher, connect, store):
    """컬렉션 목록을 행 스냅샷보다 먼저 읽는 순서를 고정한다. 스테이징은 수신 중 행을 커밋한 뒤 chunk를 넣어 컬렉션을
    만들므로, 목록에 보이는 컬렉션의 행은 그 뒤에 읽는 스냅샷에 이미 있다. 스냅샷을 먼저 읽으면 끼어든 새 컬렉션이
    kept에서 빠져 통째로 drop된다. 전제(겹쳐 부르지 않음)가 지켜지면 일어나지 않지만 되돌릴 수 없는 삭제라 순서를 지킨다.
    첫 확인(잠금 밖)에 끼면 잠금 안 재확인이 순서와 무관하게 구해 주므로, 잠금 안 재확인(두 번째 목록 읽기)에 끼운다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 5, OLD, "REMOVING", 2)   # 지울 것이 있어야 잠금 안 재확인까지 간다
    calls = {"n": 0}
    original = store.list_collections

    def list_with_staging():
        calls["n"] += 1
        if calls["n"] == 2:
            # stage_document가 하는 일: 수신 중 행 커밋 → chunk 추가(컬렉션 생성). 그다음에 목록이 읽힌다
            put_doc(connect, 9, NEW, "STAGED", chunk_count=2, staged_at=None)
            put_chunks(store, 9, 2, NEW)
        return original()

    store.list_collections = list_with_staging
    switcher.purge_removed()
    assert calls["n"] == 2
    assert store.dropped == []
    assert rows(connect) == [(1, OLD, "ACTIVE"), (9, NEW, "STAGED")]
    assert store.count_chunks_of_document(9, NEW) == 2


def test_시작_순서_중단_뒤_discard_purge_check가_수렴한다(switcher, connect, store):
    """purge가 2단계(chunk 삭제) 중 죽고, 다음 시작에서 discard → purge → check_integrity."""
    _scenario(connect, store)
    doc_with_chunks(connect, store, 7, OLD, "STAGED", 2)   # 끊긴 스테이징
    doc_with_chunks(connect, store, 8, NEW, "STAGED", 2)   # 끊긴 전체 재동기화
    store.fail_delete_at = 2
    with pytest.raises(RuntimeError, match="delete 실패"):
        switcher.purge_removed()
    store.fail_delete_at = None
    switcher.discard_staged_changes()
    switcher.purge_removed()
    assert switcher.check_integrity() is False
    assert _converged(connect, store)


# ------------------------------------------------------------ 로그·기타

def test_REMOVING_행을_기대보다_적게_지우면_WARNING만_남기고_계속한다(switcher, connect, store, monkeypatch, caplog):
    _scenario(connect, store)
    real = switcher._catalog.delete_removing

    def short(conn, ids, collection):
        if collection == OLD:   # 다른 누군가가 먼저 지운 것처럼
            conn.execute("DELETE FROM local_documents WHERE collection = ? AND status = 'REMOVING'", (OLD,))
        return real(conn, ids, collection)

    monkeypatch.setattr(switcher._catalog, "delete_removing", short)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    warnings = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and OLD in warnings[0] and "1개" in warnings[0] and "0개" in warnings[0]
    assert _converged(connect, store)


def test_WARNING은_기대한_수와_실제로_지운_수를_순서대로_적는다(switcher, connect, store, monkeypatch, caplog):
    """기대 2개 중 1개만 지운 경우. 두 수가 서로 바뀌어 찍히지 않는다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    doc_with_chunks(connect, store, 3, OLD, "REMOVING", 2)
    real = switcher._catalog.delete_removing

    def short(conn, ids, collection):
        conn.execute("DELETE FROM local_documents WHERE collection = ? AND doc_id = 3", (collection,))
        return real(conn, ids, collection)

    monkeypatch.setattr(switcher._catalog, "delete_removing", short)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    warnings = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "2개를 지우려 했는데 1개만" in warnings[0]
    assert rows(connect) == [(1, OLD, "ACTIVE")]


def test_지운_수가_맞으면_WARNING이_없다(switcher, connect, store, caplog):
    _scenario(connect, store)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    assert [r for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno >= logging.WARNING] == []


def test_vector_store_없으면_DB_연결을_열기_전에_RuntimeError(connect):
    opened = []

    def counting_connect():
        opened.append(1)
        return connect()

    s = LocalIndexSwitcher(counting_connect)
    with pytest.raises(RuntimeError, match="vector_store"):
        s.purge_removed()
    with s.index_lock.reading():   # 잠금 확인보다 먼저다
        with pytest.raises(RuntimeError, match="vector_store") as info:
            s.purge_removed()
        assert not isinstance(info.value, IndexLockError)
    assert opened == []


def test_vector_store_없이_만들면_행을_건드리지_않는다(connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    with pytest.raises(RuntimeError, match="vector_store"):
        LocalIndexSwitcher(connect).purge_removed()
    assert rows(connect) == [(2, OLD, "REMOVING")]


def test_지운_것이_있을_때만_INFO_로그를_한_줄_남긴다(switcher, connect, store, caplog):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    assert [r for r in caplog.records if r.name == SWITCHER_LOGGER] == []
    caplog.clear()
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 3)
    doc_with_chunks(connect, store, 5, FIRST, "REMOVING", 2)
    doc_with_chunks(connect, store, 6, FIRST, "ACTIVE", 2)   # FIRST는 남고 문서별로 지운다
    put_chunks(store, 9, 1, OTHER)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    infos = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1
    assert "REMOVING 행 2개(chunk 5개)" in infos[0] and OTHER in infos[0]


@pytest.mark.parametrize("what", ["행만", "drop만"])
def test_행만_지웠거나_컬렉션만_지웠어도_INFO_로그를_남긴다(switcher, connect, store, caplog, what):
    active_setup(connect)
    if what == "행만":
        doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    else:
        put_chunks(store, 9, 2, OTHER)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.purge_removed()
    infos = [r.getMessage() for r in caplog.records if r.name == SWITCHER_LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1
    if what == "행만":
        assert "REMOVING 행 1개(chunk 2개)" in infos[0] and "[]" in infos[0]
    else:
        assert "REMOVING 행 0개" in infos[0] and OTHER in infos[0]
