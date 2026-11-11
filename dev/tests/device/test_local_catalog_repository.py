"""LocalCatalogRepository(D-35) 테스트. 실제 schema.sql을 적용한 메모리 DB로 확인한다."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import (
    LocalCatalogRepository,
    LocalDocStatus,
    LocalDocument,
)
from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry

from .conftest import SCHEMA_PATH

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone(timedelta(hours=9)))
T1 = T0 + timedelta(minutes=5)


@pytest.fixture
def repo() -> LocalCatalogRepository:
    return LocalCatalogRepository()


def entry(doc_id: int, chunk_count: int = 10, access_level: int = 1) -> SyncDocEntry:
    return SyncDocEntry(
        doc_id=doc_id, doc_name=f"매뉴얼{doc_id}", version="1", access_level=access_level, chunk_count=chunk_count
    )


def stage(repo, conn, doc_id: int, collection: str = OLD, **kw) -> None:
    repo.insert_staged(conn, entry(doc_id, **kw), collection, T0, equipment="공통")


def statuses(conn) -> dict[tuple[int, str], str]:
    return {(r[0], r[1]): r[2] for r in conn.execute("SELECT doc_id, collection, status FROM local_documents")}


def count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM local_documents").fetchone()[0]


# ---------------------------------------------------------------- insert_staged

def test_insert_staged는_계획의_문서_항목을_STAGED로_넣는다(conn, repo):
    repo.insert_staged(conn, entry(31, chunk_count=184, access_level=2), NEW, T0, equipment="MEP-803A")
    assert repo.list_docs(conn) == [
        LocalDocument(
            doc_id=31, collection=NEW, doc_name="매뉴얼31", version="1", access_level=2, equipment="MEP-803A",
            chunk_count=184, status=LocalDocStatus.STAGED, staged_at=T0.isoformat(), activated_at=None,
        )
    ]


def test_insert_staged_시각이_datetime이_아니면_TypeError(conn, repo):
    with pytest.raises(TypeError):
        repo.insert_staged(conn, entry(1), OLD, "2026-11-10", equipment="공통")
    assert count(conn) == 0


def test_같은_doc_id_collection을_다시_넣으면_IntegrityError(conn, repo):
    stage(repo, conn, 1)
    with pytest.raises(sqlite3.IntegrityError):
        stage(repo, conn, 1, chunk_count=99)
    assert repo.list_docs(conn)[0].chunk_count == 10   # 이전 행이 덮어써지지 않았다


def test_REMOVING_행이_남아_있으면_같은_문서를_STAGED로_되살리지_않는다(conn, repo):
    stage(repo, conn, 1)
    repo.activate_staged(conn, [1], OLD, T1)
    repo.mark_removing(conn, [1], OLD)
    with pytest.raises(sqlite3.IntegrityError):
        stage(repo, conn, 1)
    assert statuses(conn) == {(1, OLD): "REMOVING"}


def test_같은_doc_id가_두_컬렉션에_함께_있을_수_있다(conn, repo):
    stage(repo, conn, 1, OLD)
    repo.activate_staged(conn, [1], OLD, T1)
    stage(repo, conn, 1, NEW)
    assert statuses(conn) == {(1, OLD): "ACTIVE", (1, NEW): "STAGED"}


def test_음수_chunk_count는_CHECK_제약으로_거부된다(conn, repo):
    with pytest.raises(sqlite3.IntegrityError):
        stage(repo, conn, 1, chunk_count=-1)
    assert count(conn) == 0


def test_잘못된_status는_CHECK_제약으로_거부된다(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status) VALUES (1, ?, 'a', '1', 1, '공통', 1, 'DELETED')",
            (OLD,),
        )


# ---------------------------------------------------------------- activate_staged / mark_removing

def test_activate_staged는_STAGED를_ACTIVE로_바꾸고_activated_at을_쓴다(conn, repo):
    stage(repo, conn, 1)
    stage(repo, conn, 2)
    assert repo.activate_staged(conn, [1, 2], OLD, T1) == 2
    docs = repo.list_docs(conn)
    assert [d.status for d in docs] == [LocalDocStatus.ACTIVE, LocalDocStatus.ACTIVE]
    assert [d.activated_at for d in docs] == [T1.isoformat()] * 2
    assert [d.staged_at for d in docs] == [T0.isoformat()] * 2


def test_activate_staged는_다른_컬렉션과_목록_밖의_행을_건드리지_않는다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 1, NEW)
    stage(repo, conn, 2, NEW)
    assert repo.activate_staged(conn, [1], NEW, T1) == 1
    assert statuses(conn) == {(1, OLD): "STAGED", (1, NEW): "ACTIVE", (2, NEW): "STAGED"}


def test_activate_staged는_STAGED가_아닌_행을_건너뛰고_바뀐_행_수로_알린다(conn, repo):
    stage(repo, conn, 1)
    stage(repo, conn, 2)
    stage(repo, conn, 3)
    repo.activate_staged(conn, [1], OLD, T0)
    repo.activate_staged(conn, [2], OLD, T0)
    repo.mark_removing(conn, [2], OLD)
    # 1은 이미 ACTIVE, 2는 REMOVING, 99는 없음 → 3만 바뀐다
    assert repo.activate_staged(conn, [1, 2, 3, 99], OLD, T1) == 1
    assert statuses(conn) == {(1, OLD): "ACTIVE", (2, OLD): "REMOVING", (3, OLD): "ACTIVE"}
    first = repo.list_docs(conn)[0]
    assert first.activated_at == T0.isoformat()   # 이미 ACTIVE였던 행의 시각은 그대로


def test_activate_staged_빈_목록과_중복(conn, repo):
    stage(repo, conn, 1)
    assert repo.activate_staged(conn, [], OLD, T1) == 0
    assert statuses(conn) == {(1, OLD): "STAGED"}
    assert repo.activate_staged(conn, [1, 1, 1], OLD, T1) == 1


def test_activate_staged_시각이_datetime이_아니면_TypeError(conn, repo):
    stage(repo, conn, 1)
    with pytest.raises(TypeError):
        repo.activate_staged(conn, [1], OLD, "now")
    assert statuses(conn) == {(1, OLD): "STAGED"}


def test_mark_removing은_ACTIVE만_REMOVING으로_바꾼다(conn, repo):
    stage(repo, conn, 1)
    stage(repo, conn, 2)
    stage(repo, conn, 3)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1, 2], OLD, T1)
    # 2는 ACTIVE → REMOVING, 3은 STAGED라 그대로, 99는 없음. NEW의 1은 다른 컬렉션이라 그대로
    assert repo.mark_removing(conn, [1, 3, 99], OLD) == 1
    assert statuses(conn) == {(1, OLD): "REMOVING", (2, OLD): "ACTIVE", (3, OLD): "STAGED", (1, NEW): "STAGED"}
    assert repo.list_docs(conn, OLD)[0].activated_at == T1.isoformat()   # 시각은 남긴다
    assert repo.mark_removing(conn, [], OLD) == 0
    assert repo.mark_removing(conn, [1], OLD) == 0   # 이미 REMOVING


def test_doc_id가_한_문장의_변수_한도보다_많아도_처리한다(conn, repo):
    ids = list(range(1, 1201))
    for i in ids:
        stage(repo, conn, i)
    assert repo.activate_staged(conn, ids, OLD, T1) == 1200
    assert repo.mark_removing(conn, ids, OLD) == 1200
    assert repo.delete_removing(conn, ids, OLD) == 1200
    assert count(conn) == 0


# ---------------------------------------------------------------- list_docs / collections_with_rows

def test_list_docs는_컬렉션과_상태로_거른다(conn, repo):
    stage(repo, conn, 2, OLD)
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 3, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1, 2], OLD, T1)
    repo.mark_removing(conn, [2], OLD)

    def keys(docs):
        return [(d.doc_id, d.collection) for d in docs]

    assert keys(repo.list_docs(conn)) == [(1, OLD), (2, OLD), (3, OLD), (1, NEW)]   # (collection, doc_id) 순
    assert keys(repo.list_docs(conn, OLD)) == [(1, OLD), (2, OLD), (3, OLD)]
    assert keys(repo.list_docs(conn, status=LocalDocStatus.STAGED)) == [(3, OLD), (1, NEW)]
    assert keys(repo.list_docs(conn, OLD, "ACTIVE")) == [(1, OLD)]
    assert keys(repo.list_docs(conn, OLD, LocalDocStatus.REMOVING)) == [(2, OLD)]
    assert repo.list_docs(conn, "없는컬렉션") == []


def test_list_docs_잘못된_status는_빈_목록이_아니라_ValueError(conn, repo):
    stage(repo, conn, 1)
    with pytest.raises(ValueError):
        repo.list_docs(conn, status="active")
    with pytest.raises(ValueError):
        repo.list_docs(conn, status="DELETED")


def test_find는_doc_id와_컬렉션이_모두_맞는_행_하나를_상태와_무관하게_찾는다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 2, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [2], OLD, T1)
    repo.mark_removing(conn, [2], OLD)

    found = repo.find(conn, 1, NEW)
    assert (found.doc_id, found.collection, found.status) == (1, NEW, LocalDocStatus.STAGED)
    assert found == [d for d in repo.list_docs(conn, NEW) if d.doc_id == 1][0]
    assert repo.find(conn, 2, OLD).status == LocalDocStatus.REMOVING
    assert repo.find(conn, 2, NEW) is None      # doc_id는 있지만 다른 컬렉션
    assert repo.find(conn, 3, OLD) is None      # 없는 doc_id
    assert repo.find(conn, 1, "없는컬렉션") is None


def test_list_docs는_row_factory가_없는_연결에서도_동작한다(repo):
    plain = sqlite3.connect(":memory:")
    plain.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    stage(repo, plain, 1)
    assert repo.list_docs(plain)[0].doc_id == 1
    assert repo.find(plain, 1, OLD).doc_id == 1
    assert repo.collections_with_rows(plain) == {OLD}
    plain.close()


def test_collections_with_rows는_상태와_무관하게_행이_남은_컬렉션(conn, repo):
    assert repo.collections_with_rows(conn) == set()
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 2, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1], OLD, T1)
    repo.mark_removing(conn, [1], OLD)
    assert repo.collections_with_rows(conn) == {OLD, NEW}
    repo.delete_staged(conn)
    assert repo.collections_with_rows(conn) == {OLD}   # REMOVING 행이 남아 있다


# ---------------------------------------------------------------- 지우기

def test_delete_removing은_REMOVING_행만_지운다(conn, repo):
    for i in (1, 2, 3):
        stage(repo, conn, i)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1, 2], OLD, T1)
    repo.mark_removing(conn, [1], OLD)
    repo.mark_removing(conn, [1], NEW)   # NEW의 1은 STAGED라 바뀌지 않는다
    # 1(REMOVING)만 지워지고, 2(ACTIVE)·3(STAGED)·99(없음)·NEW의 1은 남는다
    assert repo.delete_removing(conn, [1, 2, 3, 99], OLD) == 1
    assert statuses(conn) == {(2, OLD): "ACTIVE", (3, OLD): "STAGED", (1, NEW): "STAGED"}
    assert repo.delete_removing(conn, [], OLD) == 0


def test_delete_removing은_다른_컬렉션의_REMOVING을_지우지_않는다(conn, repo):
    for col in (OLD, NEW):
        stage(repo, conn, 1, col)
        repo.activate_staged(conn, [1], col, T1)
        repo.mark_removing(conn, [1], col)
    assert repo.delete_removing(conn, [1], NEW) == 1
    assert statuses(conn) == {(1, OLD): "REMOVING"}


def test_delete_staged는_모든_컬렉션의_STAGED만_지운다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 2, OLD)
    stage(repo, conn, 3, OLD)
    stage(repo, conn, 1, NEW)
    stage(repo, conn, 2, NEW)
    repo.activate_staged(conn, [1, 2], OLD, T1)
    repo.mark_removing(conn, [2], OLD)
    assert repo.delete_staged(conn) == 3
    assert statuses(conn) == {(1, OLD): "ACTIVE", (2, OLD): "REMOVING"}
    assert repo.delete_staged(conn) == 0


def test_delete_collection_rows는_그_컬렉션만_상태와_무관하게_지운다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 2, OLD)
    stage(repo, conn, 3, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1, 2], OLD, T1)
    repo.mark_removing(conn, [2], OLD)
    assert repo.delete_collection_rows(conn, OLD) == 3
    assert statuses(conn) == {(1, NEW): "STAGED"}
    assert repo.delete_collection_rows(conn, "없는컬렉션") == 0


def test_delete_all은_모든_행을_지운다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1], OLD, T1)
    assert repo.delete_all(conn) == 2
    assert count(conn) == 0
    assert repo.delete_all(conn) == 0


# ---------------------------------------------------------------- 트랜잭션 (commit은 호출 쪽)

def test_메서드는_commit하지_않으므로_rollback하면_모두_원상복구된다(conn, repo):
    stage(repo, conn, 1, OLD)
    stage(repo, conn, 2, OLD)
    repo.activate_staged(conn, [1, 2], OLD, T0)
    conn.commit()
    before = repo.list_docs(conn)

    stage(repo, conn, 3, OLD)
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [3], OLD, T1)
    repo.mark_removing(conn, [1], OLD)
    repo.delete_removing(conn, [1], OLD)
    repo.delete_staged(conn)
    repo.delete_collection_rows(conn, OLD)
    repo.delete_all(conn)
    assert conn.in_transaction
    conn.rollback()

    assert repo.list_docs(conn) == before


def test_rollback하면_새로_넣은_행도_남지_않는다(conn, repo):
    stage(repo, conn, 1, NEW)
    repo.activate_staged(conn, [1], NEW, T1)
    conn.rollback()
    assert count(conn) == 0
    assert repo.collections_with_rows(conn) == set()


def test_문서_전환과_설정_갱신을_한_트랜잭션으로_묶어_함께_취소된다(conn, repo):
    """commit_switch(D-25)처럼 같은 conn에서 local_documents와 device_settings를 바꾸다 실패하면 둘 다 원래대로."""
    settings = DeviceSettingsRepository()
    stage(repo, conn, 1, OLD)
    repo.activate_staged(conn, [1], OLD, T0)
    settings.set_many(conn, {"db_version": 3, "active_collection": OLD})
    stage(repo, conn, 1, NEW)   # 스테이징은 따로 커밋된다(D-24)
    conn.commit()

    with pytest.raises(RuntimeError):
        try:
            assert repo.activate_staged(conn, [1], NEW, T1) == 1
            assert repo.mark_removing(conn, [1], OLD) == 1
            settings.set_many(conn, {"db_version": 4, "active_collection": NEW})
            raise RuntimeError("전환 도중 실패")
        except Exception:
            conn.rollback()
            raise

    assert statuses(conn) == {(1, OLD): "ACTIVE", (1, NEW): "STAGED"}
    assert settings.get_many(conn, ["db_version", "active_collection"]) == {
        "db_version": "3", "active_collection": OLD,
    }


def test_한_트랜잭션으로_commit하면_문서와_설정이_함께_반영된다(connect, repo):
    """파일 DB에서 commit 뒤 다른 연결로 읽으면 전환 결과가 모두 보인다."""
    settings = DeviceSettingsRepository()
    with connect() as conn:
        stage(repo, conn, 1, NEW)
    with connect() as conn:
        repo.activate_staged(conn, [1], NEW, T1)
        settings.set(conn, "active_collection", NEW)
    with connect() as conn:
        assert [d.status for d in repo.list_docs(conn, NEW)] == [LocalDocStatus.ACTIVE]
        assert settings.get(conn, "active_collection") == NEW
