"""수신 중 행(STAGED, staged_at=NULL) 테스트: stage_document가 행을 먼저 쓰는 순서(D-24), 실패 정리, D-27 복구, D-25 거절."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher, SwitchError

from .fake_vector_store import FakeVectorStore
from .test_local_index_switcher_commit import OLD, ent, make_plan, put_doc, put_setting
from .test_local_index_switcher_stage import (  # noqa: F401  (픽스처 포함)
    ACTIVE_COLLECTION,
    NEW_COLLECTION,
    entry,
    item,
    page,
    rows,
    store,
    switcher,
)

T0 = datetime(2026, 11, 11, tzinfo=timezone.utc)


def two_items():
    return [page([item(seq=0), item(seq=1)])]


def state(connect, collection=ACTIVE_COLLECTION):
    """(doc_id, status, 수신 중 여부)."""
    return [(r.doc_id, r.status.value, r.staged_at is None) for r in rows(connect, collection)]


def broken_pages():
    """chunk를 하나 넣은 뒤 끊기는 페이지 공급."""
    yield page([item(seq=0)], total=2)
    raise ConnectionError("끊김")


# ---------------------------------------------------------------- 저장소
def test_insert_receiving은_수신_중_STAGED_행을_넣는다(connect):
    with connect() as conn:
        LocalCatalogRepository().insert_receiving(conn, entry(), ACTIVE_COLLECTION)
    [r] = rows(connect)
    assert (r.status.value, r.staged_at, r.equipment, r.activated_at, r.chunk_count) == ("STAGED", None, "", None, 2)


def test_insert_receiving은_같은_행이_있으면_IntegrityError(connect):
    repo = LocalCatalogRepository()
    with connect() as conn:
        repo.insert_receiving(conn, entry(), ACTIVE_COLLECTION)
    with pytest.raises(sqlite3.IntegrityError):
        with connect() as conn:
            repo.insert_receiving(conn, entry(), ACTIVE_COLLECTION)


def test_complete_staged는_staged_at과_equipment를_채운다(connect):
    repo = LocalCatalogRepository()
    with connect() as conn:
        repo.insert_receiving(conn, entry(), ACTIVE_COLLECTION)
        repo.complete_staged(conn, 1, ACTIVE_COLLECTION, T0, "펌프")
    [r] = rows(connect)
    assert (r.status.value, r.staged_at, r.equipment) == ("STAGED", T0.isoformat(), "펌프")


@pytest.mark.parametrize("setup", ["none", "complete", "active", "other_collection"])
def test_complete_staged는_수신_중_행이_아니면_RuntimeError(connect, setup):
    if setup == "complete":
        put_doc(connect, 1, ACTIVE_COLLECTION, "STAGED")
    elif setup == "active":
        put_doc(connect, 1, ACTIVE_COLLECTION, "ACTIVE")
    elif setup == "other_collection":
        put_doc(connect, 1, NEW_COLLECTION, "STAGED", staged_at=None)
    with pytest.raises(RuntimeError):
        with connect() as conn:
            LocalCatalogRepository().complete_staged(conn, 1, ACTIVE_COLLECTION, T0, "x")
    assert len(rows(connect)) == (0 if setup == "none" else 1)


def test_delete_receiving은_수신_중_행만_지운다(connect):
    repo = LocalCatalogRepository()
    put_doc(connect, 1, ACTIVE_COLLECTION, "STAGED", staged_at=None)
    put_doc(connect, 2, ACTIVE_COLLECTION, "STAGED")
    put_doc(connect, 3, ACTIVE_COLLECTION, "ACTIVE")
    put_doc(connect, 4, ACTIVE_COLLECTION, "REMOVING")
    put_doc(connect, 1, NEW_COLLECTION, "STAGED", staged_at=None)
    with connect() as conn:
        assert [repo.delete_receiving(conn, d, ACTIVE_COLLECTION) for d in (1, 2, 3, 4, 9)] == [1, 0, 0, 0, 0]
    assert sorted((r.doc_id, r.collection) for r in rows(connect)) == sorted(
        [(2, ACTIVE_COLLECTION), (3, ACTIVE_COLLECTION), (4, ACTIVE_COLLECTION), (1, NEW_COLLECTION)]
    )


# ---------------------------------------------------------------- stage_document 순서·정리
def test_chunk를_넣는_동안에는_수신_중_행이_이미_있다(switcher, connect, store):
    seen = []
    original = store.add_chunks

    def spy(records, vectors, collection=None):
        seen.append(state(connect))
        return original(records, vectors, collection)

    store.add_chunks = spy
    switcher.stage_document(entry(), two_items())
    assert seen == [[(1, "STAGED", True)]]
    assert state(connect) == [(1, "STAGED", False)]


def test_충돌_검사에_걸리면_행도_chunk도_만들지_않는다(switcher, connect, store):
    put_doc(connect, 1, ACTIVE_COLLECTION, "REMOVING")
    with pytest.raises(ValueError, match="이미"):
        switcher.stage_document(entry(), two_items())
    assert state(connect) == [(1, "REMOVING", False)]
    assert store.list_collections() == []


def test_chunk를_넣다_실패하면_chunk와_수신_중_행을_모두_지운다(switcher, connect, store):
    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), broken_pages())
    assert rows(connect) == []
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0


def test_정리가_chunk를_못_지우면_수신_중_행을_남기고_D27이_지운다(switcher, connect, store, monkeypatch):
    original = store.delete_chunks_of_document
    calls = []

    def flaky(doc_id, collection=None):
        calls.append(1)
        if len(calls) > 1:   # 첫 호출은 잔여 정리, 이후가 실패 뒤 정리
            raise OSError("삭제 실패")
        return original(doc_id, collection)

    monkeypatch.setattr(store, "delete_chunks_of_document", flaky)
    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), broken_pages())
    assert state(connect) == [(1, "STAGED", True)]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 1
    # 행이 할 일 목록이다: D-27이 활성 컬렉션의 chunk까지 지운다
    monkeypatch.setattr(store, "delete_chunks_of_document", original)
    switcher.discard_staged_changes()
    assert rows(connect) == [] and store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0


def test_정리에서_행을_읽지_못하면_아무것도_지우지_않는다(switcher, connect, store, monkeypatch):
    original_find = LocalCatalogRepository.find
    calls = []

    def flaky_find(self, conn, doc_id, collection):
        calls.append(1)
        if len(calls) > 1:   # 첫 호출은 충돌 검사
            raise sqlite3.OperationalError("읽기 실패")
        return original_find(self, conn, doc_id, collection)

    monkeypatch.setattr(LocalCatalogRepository, "find", flaky_find)
    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), broken_pages())
    monkeypatch.setattr(LocalCatalogRepository, "find", original_find)
    assert state(connect) == [(1, "STAGED", True)]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 1


def test_행이_이미_완료였으면_정리가_아무것도_지우지_않는다(switcher, connect, store, monkeypatch):
    """완료 커밋 직후 연결을 닫는 중에 중단된 경우(KeyboardInterrupt 등)."""
    completed = []
    original = LocalCatalogRepository.complete_staged

    def mark(self, *args, **kwargs):
        original(self, *args, **kwargs)
        completed.append(True)

    monkeypatch.setattr(LocalCatalogRepository, "complete_staged", mark)
    real_connect = switcher._connect

    class DieAfterCommit:
        def __init__(self):
            self._ctx = real_connect()

        def __enter__(self):
            return self._ctx.__enter__()

        def __exit__(self, *exc):
            result = self._ctx.__exit__(*exc)   # 커밋은 끝났다
            if completed and not exc[0]:
                completed.clear()
                raise KeyboardInterrupt
            return result

    monkeypatch.setattr(switcher, "_connect", DieAfterCommit)
    with pytest.raises(KeyboardInterrupt):
        switcher.stage_document(entry(), two_items())
    monkeypatch.undo()
    assert state(connect) == [(1, "STAGED", False)]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2


def test_정리_코드가_못_돌고_죽어도_D27이_활성_컬렉션의_chunk를_지운다(switcher, connect, store, monkeypatch):
    """강제 종료: 서버에서 삭제돼 다시 add로 오지 않는 문서의 chunk가 활성 컬렉션에 남던 문제."""
    monkeypatch.setattr(switcher, "_abort_receiving", lambda *args: None)

    def pages():
        yield page([item(seq=0)], total=2)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        switcher.stage_document(entry(), pages())
    assert state(connect) == [(1, "STAGED", True)]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 1
    switcher.discard_staged_changes()
    assert rows(connect) == [] and store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0


def test_새_컬렉션으로_받다_죽으면_D27이_컬렉션째_지운다(switcher, connect, store, monkeypatch):
    monkeypatch.setattr(switcher, "_abort_receiving", lambda *args: None)

    def pages():
        yield page([item(seq=0)], total=2)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        switcher.stage_document(entry(), pages(), collection=NEW_COLLECTION)
    switcher.discard_staged_changes()
    assert rows(connect) == [] and NEW_COLLECTION not in store.list_collections()


def test_행만_쓰고_chunk_전에_죽어도_행이_남아_D27이_정리한다(switcher, connect, store, monkeypatch):
    monkeypatch.setattr(switcher, "_abort_receiving", lambda *args: None)

    def die(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(store, "delete_chunks_of_document", die)   # 잔여 정리 단계에서 죽음
    with pytest.raises(KeyboardInterrupt):
        switcher.stage_document(entry(), two_items())
    assert state(connect) == [(1, "STAGED", True)]
    monkeypatch.undo()
    switcher.discard_staged_changes()
    assert rows(connect) == []


# ---------------------------------------------------------------- commit_switch 거절
def test_commit_switch는_수신_중_행이_있으면_SwitchError이고_아무것도_바꾸지_않는다(connect):
    put_setting(connect, active_collection=OLD, db_version=3, applied_level=1)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 2, OLD, "STAGED")
    put_doc(connect, 3, OLD, "STAGED", staged_at=None)
    before = state(connect, OLD)
    for add in ([ent(2), ent(3)], [ent(2)]):   # 수신 중 행이 계획에 있어도 없어도 정리가 먼저
        with pytest.raises(SwitchError, match="수신"):
            LocalIndexSwitcher(connect).commit_switch(make_plan(add=add))
        assert state(connect, OLD) == before


def test_수신_중_행을_D27로_정리하면_전환된다(connect):
    put_setting(connect, active_collection=OLD, db_version=3, applied_level=1)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 3, OLD, "STAGED", staged_at=None)
    sw = LocalIndexSwitcher(connect, vector_store=FakeVectorStore())
    sw.discard_staged_changes()
    sw.commit_switch(make_plan(add=[]))
    assert [(r.doc_id, r.status.value) for r in rows(connect, OLD)] == [(1, "ACTIVE")]


# ---------------------------------------------------------------- 검증 보강
def test_수신_중_행이_사라졌어도_정리는_넣은_chunk를_지운다(switcher, connect, store):
    def pages():
        yield page([item(seq=0)], total=2)
        with connect() as conn:
            conn.execute("DELETE FROM local_documents")
        raise ConnectionError("끊김")

    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), pages())
    assert rows(connect) == []
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0


@pytest.mark.parametrize("status", ["ACTIVE", "REMOVING"])
def test_STAGED가_아닌_staged_at_NULL_행은_저장소_메서드가_건드리지_않는다(connect, status):
    put_doc(connect, 1, ACTIVE_COLLECTION, status, staged_at=None)
    repo = LocalCatalogRepository()
    with pytest.raises(RuntimeError):
        with connect() as conn:
            repo.complete_staged(conn, 1, ACTIVE_COLLECTION, T0, "x")
    with connect() as conn:
        assert repo.delete_receiving(conn, 1, ACTIVE_COLLECTION) == 0
    [r] = rows(connect)
    assert (r.status.value, r.staged_at, r.equipment) == (status, None, "공통")


@pytest.mark.parametrize("status", ["ACTIVE", "REMOVING"])
def test_정리는_STAGED가_아닌_행의_chunk를_지우지_않는다(switcher, connect, store, status):
    def pages():
        yield page([item(seq=0)], total=2)
        with connect() as conn:
            conn.execute("UPDATE local_documents SET status = ?", (status,))
        raise ConnectionError("끊김")

    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), pages())
    assert [r.status.value for r in rows(connect)] == [status]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 1


def test_정리_중_행_삭제가_실패하면_행이_남고_원래_예외가_올라간다(switcher, connect, store, monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("쓰기 실패")

    monkeypatch.setattr(LocalCatalogRepository, "delete_receiving", boom)
    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), broken_pages())
    assert [(r.doc_id, r.staged_at) for r in rows(connect)] == [(1, None)]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0
    monkeypatch.undo()
    switcher.discard_staged_changes()
    assert rows(connect) == []


# ---------------------------------------------------------------- D-27이 지우다 멈춘 경우
def test_mark_staged_receiving은_완료된_STAGED_행만_수신_중으로_되돌린다(connect):
    put_doc(connect, 1, ACTIVE_COLLECTION, "STAGED")
    put_doc(connect, 2, ACTIVE_COLLECTION, "STAGED", staged_at=None)
    put_doc(connect, 3, ACTIVE_COLLECTION, "ACTIVE")
    put_doc(connect, 4, NEW_COLLECTION, "STAGED")
    with connect() as conn:
        assert LocalCatalogRepository().mark_staged_receiving(conn) == 2
    assert state(connect) == [(1, "STAGED", True), (2, "STAGED", True), (3, "ACTIVE", False)]
    assert state(connect, NEW_COLLECTION) == [(4, "STAGED", True)]


def test_D27이_chunk를_지우다_멈추면_행이_수신_중으로_남아_commit_switch가_거절한다(connect, store, monkeypatch):
    put_setting(connect, active_collection=OLD, db_version=3, applied_level=1)
    sw = LocalIndexSwitcher(connect, vector_store=store)
    sw.stage_document(entry(), two_items(), collection=OLD)   # 완료된 STAGED 행 + chunk 2개
    assert state(connect, OLD) == [(1, "STAGED", False)]

    def die(*args, **kwargs):
        raise OSError("삭제 실패")

    monkeypatch.setattr(store, "delete_chunks_of_document", die)
    with pytest.raises(OSError):
        sw.discard_staged_changes()
    assert state(connect, OLD) == [(1, "STAGED", True)]
    with pytest.raises(SwitchError, match="수신"):
        sw.commit_switch(make_plan(add=[ent(1, version="2", chunk_count=2)]))
    monkeypatch.undo()
    sw.discard_staged_changes()
    assert rows(connect) == [] and store.count_chunks_of_document(1, OLD) == 0


def test_STAGED가_없으면_D27은_행을_쓰지_않는다(connect, store):
    put_setting(connect, active_collection=OLD, db_version=3, applied_level=1)
    put_doc(connect, 1, OLD, "ACTIVE", staged_at=None)
    LocalIndexSwitcher(connect, vector_store=store).discard_staged_changes()
    assert state(connect, OLD) == [(1, "ACTIVE", True)]
