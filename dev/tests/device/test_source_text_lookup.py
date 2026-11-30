"""SourceTextLookup(원문 창 본문 조회, ISS-133) 시험. 실제 단말기 DB(schema.sql)와 FakeVectorStore를 쓴다."""
from __future__ import annotations

import math
import threading
import time

import numpy as np
import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.index_lock import IndexLock, IndexLockError
from ondevice_rag.device.ui.source_text_lookup import SOURCE_LOCK_WAIT_S, SourceTextLookup
from ondevice_rag.ragcore.domain.objects import ChunkRecord

from .fake_vector_store import FakeVectorStore

OLD, NEW = "chunks_v1", "chunks_v2"


def _chunk(chunk_id: str, text: str) -> ChunkRecord:
    return ChunkRecord(chunk_id=chunk_id, doc_id=1, doc_name="펌프 매뉴얼", version="1.0", page=3, section="점검",
                       access_level=1, equipment="PUMP", text=text, chunk_seq=0)


def _put(store: FakeVectorStore, collection: str, *chunks: ChunkRecord) -> None:
    store.add_chunks(list(chunks), np.eye(len(chunks), 4, dtype=np.float32), collection)


def _activate(connect, collection: str) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set(conn, "active_collection", collection)


@pytest.fixture
def store() -> FakeVectorStore:
    s = FakeVectorStore()
    _put(s, OLD, _chunk("c1", "옛 판 본문"))
    _put(s, NEW, _chunk("c1", "새 판 본문"), _chunk("c2", "둘째 본문"))
    return s


def test_활성_컬렉션의_본문을_돌려준다(connect, store):
    _activate(connect, NEW)
    lookup = SourceTextLookup(store, connect, IndexLock())
    assert lookup("c1") == "새 판 본문" and lookup("c2") == "둘째 본문"


def test_활성_컬렉션은_부를_때마다_다시_읽는다(connect, store):
    lookup = SourceTextLookup(store, connect, IndexLock())
    _activate(connect, OLD)
    assert lookup("c1") == "옛 판 본문" and lookup("c2") is None      # 옛 컬렉션에는 c2가 없다
    _activate(connect, NEW)                                           # 전환 커밋(D-25) 뒤
    assert lookup("c1") == "새 판 본문"


def test_동기화한_적이_없으면_None이다(connect, store):
    calls = []

    class Spy(FakeVectorStore):
        def get_texts(self, chunk_ids, collection=None):
            calls.append(collection)
            return super().get_texts(chunk_ids, collection)

    assert SourceTextLookup(Spy(), connect, IndexLock())("c1") is None
    assert calls == []                                                # 기본 컬렉션을 조용히 읽지 않는다(ISS-084 ①)


@pytest.mark.parametrize("chunk_id", ["", None, 7])
def test_잘못된_chunk_id는_찾지_않는다(connect, store, chunk_id):
    _activate(connect, NEW)
    assert SourceTextLookup(store, connect, IndexLock())(chunk_id) is None


def test_읽기_잠금_안에서_컬렉션과_본문을_읽고_끝나면_푼다(connect, store):
    _activate(connect, NEW)
    lock = IndexLock()
    seen = []

    class Spy(FakeVectorStore):
        def get_texts(self, chunk_ids, collection=None):
            seen.append(("본문", lock.readers))
            return store.get_texts(chunk_ids, collection)

    def spy_connect():
        seen.append(("설정", lock.readers))        # 활성 컬렉션 이름도 잠금 안에서 읽는다(잠금 순서: index_lock → SQLite)
        return connect()

    assert SourceTextLookup(Spy(), spy_connect, lock)("c1") == "새 판 본문"
    assert seen == [("설정", 1), ("본문", 1)] and lock.readers == 0


def test_여러_건은_잠금_연결_조회를_한_번씩만_한다(connect, store):
    _activate(connect, NEW)
    lock, counts = IndexLock(), {"connect": 0, "get_texts": [], "reading": 0}

    class Spy(FakeVectorStore):
        def get_texts(self, chunk_ids, collection=None):
            counts["get_texts"].append(list(chunk_ids))
            return store.get_texts(chunk_ids, collection)

    class CountingLock:
        def reading(self, timeout=None, cancel=None):
            counts["reading"] += 1
            return lock.reading(timeout=timeout, cancel=cancel)

    def counting_connect():
        counts["connect"] += 1
        return connect()

    found = SourceTextLookup(Spy(), counting_connect, CountingLock()).many(["c1", "c2", "c1", "없음", "", None])
    assert found == {"c1": "새 판 본문", "c2": "둘째 본문"}                # 찾은 것만, 같은 컬렉션 시점
    assert counts == {"connect": 1, "get_texts": [["c1", "c2", "없음"]], "reading": 1}


def test_찾을_것이_없으면_잠금도_잡지_않는다(connect, store):
    class NoLock:
        def reading(self, timeout=None, cancel=None):
            raise AssertionError("잠금을 잡으면 안 된다")

    assert SourceTextLookup(store, connect, NoLock()).many(["", None]) == {}


def test_쓰기_잠금을_못_기다리면_TimeoutError(connect, store):
    # 정리(purge)·전체 삭제가 쓰기 잠금을 쥔 동안에는 읽지 않는다. 화면 요청은 wait_s만 기다리고 올린다
    _activate(connect, NEW)
    lock = IndexLock()
    held, release = threading.Event(), threading.Event()

    def writer():
        with lock.writing():
            held.set()
            release.wait(5)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            SourceTextLookup(store, connect, lock, wait_s=0.05).many(["c1", "c2"])
        assert time.monotonic() - started < 1.0          # wait_s만 기다린다(기본값 2초를 쓰지 않는다)
    finally:
        release.set()
        thread.join(5)
    assert SourceTextLookup(store, connect, lock, wait_s=0.05)("c1") == "새 판 본문"   # 정리가 끝나면 다시 읽는다


def test_같은_스레드가_읽기_잠금을_쥔_채_부르면_IndexLockError(connect, store):
    _activate(connect, NEW)
    lock = IndexLock()
    with lock.reading():
        with pytest.raises(IndexLockError):
            SourceTextLookup(store, connect, lock)("c1")


@pytest.mark.parametrize("wait_s", [0, -1, math.inf, math.nan, True, "2"])
def test_대기_상한은_양의_유한한_수(connect, store, wait_s):
    with pytest.raises(ValueError):
        SourceTextLookup(store, connect, IndexLock(), wait_s=wait_s)


def test_기본_대기_상한():
    assert 0 < SOURCE_LOCK_WAIT_S <= 5
