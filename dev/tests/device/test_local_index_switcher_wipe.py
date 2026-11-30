"""LocalIndexSwitcher.wipe_all(D-29) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore를 쓴다."""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.index_lock import IndexLockError
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher, SwitchError

from .test_local_index_switcher_discard import (
    NEW,
    OLD,
    OTHER,
    SWITCHER_LOGGER,
    put_chunks,
    put_setting,
    rows,
)
from .test_local_index_switcher_purge import (
    LockSpyStore,
    doc_with_chunks,
    hold_read_lock,
    put_doc,
    wait_until,
)
from .test_local_index_switcher_stage import item, page

KEEP = {
    "device_token": "tok", "device_status": "ACTIVE", "offline_locked": "0", "rules_version": "7",
    "verification_cursor": "5", "device_id": "dev", "reg_secret": "s", "registered": "1",
    "stale_warning_days": "14", "embedding_model_id": "m",
}
WIPED = ("active_collection", "db_version", "applied_level", "synced_at", "sync_fail_count")


class FailDropStore(LockSpyStore):
    def __init__(self, fail_names=()):
        super().__init__()
        self.fail_names = set(fail_names)
        self.drop_calls: list[str] = []
        self.silent = set()   # drop해도 사라지지 않는 컬렉션(조용한 실패)

    def drop_collection(self, collection):
        self.drop_calls.append(collection)
        if collection in self.fail_names:
            raise RuntimeError(f"drop 실패 {collection}")
        if collection in self.silent:
            return
        super().drop_collection(collection)


@pytest.fixture
def store() -> FailDropStore:
    return FailDropStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    return s


def settings(connect) -> dict[str, str]:
    with connect() as conn:
        return dict(conn.execute("SELECT key, value FROM device_settings").fetchall())


def populate(connect, store):
    put_setting(
        connect, active_collection=OLD, db_version=3, applied_level=2, synced_at="2026-11-01T00:00:00",
        sync_fail_count=1, **KEEP,
    )
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 3)
    doc_with_chunks(connect, store, 2, OLD, "REMOVING", 2)
    doc_with_chunks(connect, store, 3, NEW, "STAGED", 2)
    put_doc(connect, 4, NEW, "STAGED", chunk_count=2, staged_at=None)   # 수신 중
    put_chunks(store, 4, 1, NEW)
    doc_with_chunks(connect, store, 5, OTHER, "ACTIVE", 1)              # 비활성 컬렉션의 잔여 행


def test_행_컬렉션_설정을_지우고_남길_키는_그대로다(switcher, connect, store):
    populate(connect, store)
    switcher.wipe_all()
    assert rows(connect) == []
    assert store.list_collections() == []
    s = settings(connect)
    assert not any(k in s for k in WIPED)
    assert {k: s[k] for k in KEEP} == KEEP


def test_접두어_없는_컬렉션은_지우지_않고_경고한다(switcher, connect, store, caplog):
    populate(connect, store)
    put_chunks(store, 9, 2, "manual_chunks")   # 서버 기본 컬렉션 이름(같은 Chroma 경로를 쓰는 개발 환경)
    put_chunks(store, 9, 1, "other_app")
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        switcher.wipe_all()
    assert store.list_collections() == ["manual_chunks", "other_app"]
    assert any("manual_chunks" in r.message and r.levelno == logging.WARNING for r in caplog.records)


def test_접두어_없는_컬렉션이_없으면_경고가_없다(switcher, connect, store, caplog):
    populate(connect, store)
    with caplog.at_level(logging.WARNING, logger=SWITCHER_LOGGER):
        switcher.wipe_all()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_아무것도_없어도_오류없이_두번_불러도_같다(switcher, connect, store, caplog):
    switcher.wipe_all()
    populate(connect, store)
    switcher.wipe_all()
    before = (rows(connect), store.list_collections(), settings(connect))
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.wipe_all()
    assert (rows(connect), store.list_collections(), settings(connect)) == before
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) == 1


def test_info_로그는_한_줄이다(switcher, connect, store, caplog):
    populate(connect, store)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.wipe_all()
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) == 1


def test_vector_store가_없으면_DB를_건드리기_전에_RuntimeError(connect):
    calls = []

    def spy_connect():
        calls.append(1)
        return connect()

    s = LocalIndexSwitcher(spy_connect)
    with pytest.raises(RuntimeError):
        s.wipe_all()
    assert calls == []


# ------------------------------------------------------------ 잠금

def test_drop과_행_삭제는_쓰기_잠금_안에서_한다(switcher, connect, store):
    populate(connect, store)
    seen = []
    orig = switcher._catalog.delete_all
    switcher._catalog.delete_all = lambda conn: (seen.append(switcher.index_lock.writer_active), orig(conn))[1]
    switcher.wipe_all()
    assert seen == [True]
    assert store.under_lock and all(locked for _, locked in store.under_lock)
    assert not switcher.index_lock.writer_active


def test_지울_것이_없어도_쓰기_잠금을_잡는다(switcher, store):
    seen = []
    orig = store.list_collections
    store.list_collections = lambda: (seen.append(switcher.index_lock.writer_active), orig())[1]
    switcher.wipe_all()
    assert seen and all(seen)


def test_읽기_잠금을_쥔_다른_스레드가_있으면_끝날_때까지_기다린다(switcher, connect, store):
    import threading
    populate(connect, store)
    t_hold, release = hold_read_lock(switcher.index_lock)
    done = threading.Event()

    def run():
        switcher.wipe_all()
        done.set()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert wait_until(lambda: switcher.index_lock.writers_waiting == 1)
    assert not done.is_set() and rows(connect) != []
    release.set()
    assert done.wait(5.0)
    t.join(5.0)
    t_hold.join(5.0)
    assert rows(connect) == []


@pytest.mark.parametrize("mode", ["reading", "writing"])
def test_잠금_안에서_부르면_IndexLockError이고_아무것도_지우지_않는다(switcher, connect, store, mode):
    populate(connect, store)
    snap = (rows(connect), store.list_collections(), settings(connect))
    with getattr(switcher.index_lock, mode)():
        with pytest.raises(IndexLockError):
            switcher.wipe_all()
    assert (rows(connect), store.list_collections(), settings(connect)) == snap


def test_잠금_안에서_불러도_지울_것이_없으면_IndexLockError(switcher):
    with switcher.index_lock.reading():
        with pytest.raises(IndexLockError):
            switcher.wipe_all()


# ------------------------------------------------------------ 고장 주입과 수렴

def test_drop이_하나_실패해도_나머지를_지우고_첫_예외를_올리며_행은_남는다(connect, store):
    populate(connect, store)
    store.fail_names = {OLD}
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    with pytest.raises(RuntimeError, match="drop 실패"):
        s.wipe_all()
    assert store.list_collections() == [OLD]
    assert set(store.drop_calls) == {OLD, NEW, OTHER}
    assert rows(connect) != [] and "db_version" in settings(connect)
    store.fail_names = set()
    s.wipe_all()
    assert rows(connect) == [] and store.list_collections() == []
    assert not any(k in settings(connect) for k in WIPED)


def test_조용한_drop_실패는_RuntimeError이고_행은_남는다(switcher, connect, store):
    populate(connect, store)
    store.silent = {NEW}
    with pytest.raises(RuntimeError, match="남아"):
        switcher.wipe_all()
    assert rows(connect) != [] and "active_collection" in settings(connect)
    store.silent = set()
    switcher.wipe_all()
    assert rows(connect) == [] and store.list_collections() == []


def test_list_collections가_실패하면_그대로_올리고_아무것도_안_지운다(switcher, connect, store):
    populate(connect, store)
    snap = (rows(connect), store.list_collections(), settings(connect))
    store.fail_list = True
    with pytest.raises(RuntimeError):
        switcher.wipe_all()
    store.fail_list = False
    assert (rows(connect), store.list_collections(), settings(connect)) == snap
    assert not switcher.index_lock.writer_active


def test_행_삭제가_실패하면_행과_설정이_함께_그대로다(switcher, connect, store):
    populate(connect, store)
    before_rows, before_settings = rows(connect), settings(connect)

    def boom(conn):
        raise sqlite3.OperationalError("disk")

    orig = switcher._catalog.delete_all

    def delete_then_fail(conn):
        orig(conn)
        boom(conn)

    switcher._catalog.delete_all = delete_then_fail
    with pytest.raises(sqlite3.OperationalError):
        switcher.wipe_all()
    assert rows(connect) == before_rows and settings(connect) == before_settings   # rollback
    assert store.list_collections() == []
    switcher._catalog.delete_all = orig
    switcher.wipe_all()
    assert rows(connect) == [] and not any(k in settings(connect) for k in WIPED)


def test_설정_삭제가_실패하면_행_삭제도_취소된다(switcher, connect, store):
    populate(connect, store)
    before = rows(connect)

    def boom(conn, keys):
        raise sqlite3.OperationalError("disk")

    switcher._settings.delete_many = boom
    with pytest.raises(sqlite3.OperationalError):
        switcher.wipe_all()
    assert rows(connect) == before


def test_Vector_DB_작업_중에는_SQLite_트랜잭션을_쥐지_않는다(switcher, connect, store, tmp_path):
    populate(connect, store)
    other = []
    orig = store.drop_collection

    def drop(name):
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")   # 다른 연결이 바로 쓸 수 있어야 한다
            other.append(name)
        orig(name)

    store.drop_collection = drop
    switcher.wipe_all()
    assert set(other) == {OLD, NEW, OTHER}


def test_끝나면_catalog_damaged가_None으로_돌아간다(switcher, connect, store):
    populate(connect, store)
    store.delete_chunks_of_document(1, OLD)   # 활성 문서의 chunk가 모자라 손상
    assert switcher.check_integrity() is True
    assert switcher.catalog_damaged is True
    switcher.wipe_all()
    assert switcher.catalog_damaged is None


# ------------------------------------------------------------ 지운 뒤 상태

def test_지운_뒤_검색범위는_비고_무결성은_정상이며_정리는_무동작이다(switcher, connect, store):
    populate(connect, store)
    switcher.wipe_all()
    # applied_level이 지워져 current_scope는 TypeError(D-17이 처리할 몫). 등급을 직접 주고 활성 컬렉션이 없음을 확인
    put_setting(connect, applied_level=2)
    assert switcher.current_scope(2).doc_ids == frozenset()
    assert switcher.check_integrity() is False
    switcher.discard_staged_changes()
    switcher.purge_removed()
    assert rows(connect) == [] and store.list_collections() == []


def test_지운_뒤_활성_컬렉션이_없어_collection_None_스테이징은_ValueError(switcher, connect, store):
    populate(connect, store)
    switcher.wipe_all()
    with pytest.raises(ValueError):
        switcher.stage_document(item_doc(), [page(item_doc())])


def item_doc():
    from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry
    return SyncDocEntry(doc_id=10, doc_name="m", version="1", access_level=1, chunk_count=1)


def test_지운_뒤_일반_전환은_SwitchError(switcher, connect, store):
    from ondevice_rag.ragcore.domain.api_schemas import SyncPlan
    populate(connect, store)
    switcher.wipe_all()
    plan = SyncPlan(full_resync=False, target_db_version=5, applied_level=1, add=[], remove=[])
    with pytest.raises((SwitchError, ValueError)):
        switcher.commit_switch(plan)
    assert rows(connect) == []


def test_delete_many는_없는_키를_무시하고_지운_수를_돌려준다(connect):
    repo = DeviceSettingsRepository()
    put_setting(connect, a="1", b="2")
    with connect() as conn:
        assert repo.delete_many(conn, ["a", "zzz"]) == 1
    assert settings(connect) == {"b": "2"}


# ------------------------------------------------------------ 검증이 짚은 빈틈

def test_여러_drop이_실패하면_정렬상_첫_예외를_올리고_나머지도_시도한다(connect, store):
    populate(connect, store)
    store.fail_names = {OLD, OTHER}   # 이름순: OTHER < OLD < NEW
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    with pytest.raises(RuntimeError, match=f"drop 실패 {OTHER}"):
        s.wipe_all()
    assert store.drop_calls == [OTHER, OLD, NEW]
    assert store.list_collections() == [OTHER, OLD]


def test_RuntimeError_외_예외도_나머지를_시도한_뒤_그대로_올린다(connect, store):
    populate(connect, store)
    orig = store.drop_collection

    def drop(name):
        if name == OTHER:
            raise OSError("chroma 고유 예외 대용")
        orig(name)

    store.drop_collection = drop
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    with pytest.raises(OSError):
        s.wipe_all()
    assert store.list_collections() == [OTHER]


def test_접두어가_이름_중간에_있는_컬렉션은_지우지_않는다(switcher, connect, store):
    populate(connect, store)
    put_chunks(store, 9, 1, "my_chunks_x")
    switcher.wipe_all()
    assert store.list_collections() == ["my_chunks_x"]


def test_실패하면_catalog_damaged를_그대로_둔다(connect, store):
    populate(connect, store)
    store.delete_chunks_of_document(1, OLD)
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    assert s.check_integrity() is True
    store.fail_names = {OLD}
    with pytest.raises(RuntimeError):
        s.wipe_all()
    assert s.catalog_damaged is True


def put_history(connect):
    with connect() as conn:
        for rid, status in (("r1", "PENDING"), ("r2", "UPLOADED")):
            conn.execute(
                "INSERT INTO offline_history (record_id, asked_at, question, processing_mode, answer_text, evidence_json, "
                "regenerations, switched_to_offline, db_version, access_level_at_query, upload_status) "
                "VALUES (?, '2999-01-01', '질문', 'LOCAL', '답', '[]', 0, 1, 3, 2, ?)", (rid, status),
            )
        conn.execute(
            "INSERT INTO verification_inbox (record_id, verdict, server_answer, verified_at, notify) "
            "VALUES ('r2', 'MISMATCH', '서버 답', '2026-11-02', 1)"
        )
        conn.execute(   # notify=0·acknowledged=1인 행도 지워야 FK 때문에 이력 삭제가 막히지 않는다
            "INSERT INTO verification_inbox (record_id, verdict, verified_at, notify, acknowledged) "
            "VALUES ('r1', 'MATCH', '2026-11-02', 0, 1)"
        )


def history_counts(connect):
    with connect() as conn:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("offline_history", "verification_inbox"))


def test_오프라인_이력과_검증_수신함도_지운다(switcher, connect, store):
    populate(connect, store)
    put_history(connect)
    assert history_counts(connect) == (2, 2)
    switcher.wipe_all()
    assert history_counts(connect) == (0, 0)


def test_이력_삭제가_실패하면_행_설정_이력이_모두_그대로다(switcher, connect, store):
    populate(connect, store)
    put_history(connect)
    with connect() as conn:
        conn.execute("CREATE TRIGGER block BEFORE DELETE ON offline_history BEGIN SELECT RAISE(ABORT, 'x'); END")
    before = (rows(connect), settings(connect), history_counts(connect))
    with pytest.raises(sqlite3.DatabaseError):
        switcher.wipe_all()
    assert (rows(connect), settings(connect), history_counts(connect)) == before


def test_행이_없어도_이력은_지운다(switcher, connect, store):
    put_history(connect)
    switcher.wipe_all()
    assert history_counts(connect) == (0, 0)


def test_drop이_실패하면_이력도_그대로다(connect, store):
    populate(connect, store)
    put_history(connect)
    store.fail_names = {OLD}
    s = LocalIndexSwitcher(connect, vector_store=store)
    store.lock = s.index_lock
    with pytest.raises(RuntimeError):
        s.wipe_all()
    assert history_counts(connect) == (2, 2)
    store.fail_names = set()
    store.silent = {OLD}   # 조용한 drop 실패
    with pytest.raises(RuntimeError, match="남아"):
        s.wipe_all()
    assert history_counts(connect) == (2, 2)


def test_설정_삭제가_실패하면_이력도_그대로다(switcher, connect, store):
    populate(connect, store)
    put_history(connect)

    def boom(conn, keys):
        raise sqlite3.OperationalError("disk")

    switcher._settings.delete_many = boom
    with pytest.raises(sqlite3.OperationalError):
        switcher.wipe_all()
    assert history_counts(connect) == (2, 2)
