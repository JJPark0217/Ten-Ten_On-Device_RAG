"""LocalIndexSwitcher.commit_switch(D-25) 테스트. 실제 schema.sql을 적용한 파일 DB를 쓴다(Vector DB 없이 동작해야 한다)."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.local_index_switcher import (
    COLLECTION_PREFIX,
    LocalIndexSwitcher,
    SwitchError,
    SwitchResult,
)
from ondevice_rag.ragcore.domain.api_schemas import RuleRef, SyncDocEntry, SyncPlan

from .conftest import open_connection
from .fake_vector_store import FakeVectorStore
from .test_local_index_switcher_stage import entry as stage_entry
from .test_local_index_switcher_stage import item, page

OLD = "chunks_3_20261101T000000"
NEW = "chunks_4_20261110T090000"
OTHER = "chunks_2_20261001T000000"
SWITCHER_LOGGER = "ondevice_rag.device.sync.local_index_switcher"
NOW = datetime(2026, 11, 11, 9, 30, tzinfo=timezone(timedelta(hours=9)))


@pytest.fixture
def switcher(connect) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect)


def ent(doc_id, level=1, version="1", chunk_count=2) -> SyncDocEntry:
    """put_doc의 기본 행과 같은 계획 항목."""
    return SyncDocEntry(doc_id=doc_id, doc_name=f"매뉴얼{doc_id}", version=version, access_level=level, chunk_count=chunk_count)


def make_plan(add=(), remove=(), *, full=False, level=1, db_version=5, rules=None) -> SyncPlan:
    return SyncPlan(
        target_db_version=db_version, full_resync=full, applied_level=level, add=list(add), remove=list(remove),
        rules=None if rules is None else RuleRef(version=rules),
    )


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def put_doc(connect, doc_id, collection, status, level=1, version="1", chunk_count=2, staged_at="2026-11-01T00:00:00+09:00") -> None:
    """staged_at=None인 STAGED 행은 "수신 중"(스테이징이 죽은 잔여)이다."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
            "chunk_count, status, staged_at) VALUES (?, ?, ?, ?, ?, '공통', ?, ?, ?)",
            (doc_id, collection, f"매뉴얼{doc_id}", version, level, chunk_count, status, staged_at),
        )


def rows(connect):
    with connect() as conn:
        return [(d.doc_id, d.collection, d.status.value) for d in LocalCatalogRepository().list_docs(conn)]


def settings(connect) -> dict[str, str]:
    with connect() as conn:
        return dict(conn.execute("SELECT key, value FROM device_settings").fetchall())


def snapshot(connect):
    """행(activated_at 포함)과 설정 전체."""
    with connect() as conn:
        docs = conn.execute("SELECT * FROM local_documents ORDER BY collection, doc_id").fetchall()
        return [tuple(r) for r in docs], settings(connect)


def base(connect, level=1) -> None:
    """활성 컬렉션 OLD, DB 버전 3, 등급 level."""
    put_setting(connect, active_collection=OLD, db_version=3, applied_level=level, sync_fail_count=2)


# ------------------------------------------------------------ 일반 동기화

def test_일반_동기화는_add를_활성화하고_remove를_내리고_설정을_한번에_쓴다(switcher, connect):
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 2, OLD, "ACTIVE")
    put_doc(connect, 3, OLD, "ACTIVE")
    put_doc(connect, 4, OLD, "STAGED")

    result = switcher.commit_switch(make_plan([ent(4)], [2], level=2, db_version=7), now=NOW)

    assert rows(connect) == [(1, OLD, "ACTIVE"), (2, OLD, "REMOVING"), (3, OLD, "ACTIVE"), (4, OLD, "ACTIVE")]
    s = settings(connect)
    assert (s["db_version"], s["applied_level"], s["sync_fail_count"]) == ("7", "2", "0")
    assert s["synced_at"] == NOW.isoformat()
    assert s["active_collection"] == OLD
    with connect() as conn:
        activated = conn.execute("SELECT activated_at FROM local_documents WHERE doc_id = 4").fetchone()[0]
    assert activated == NOW.isoformat()
    assert result == SwitchResult(
        added_doc_ids=frozenset({4}), removed_doc_ids=frozenset({2}), rows_demoted=1, doc_count=3, full_resync=False,
        collection=OLD, previous_collection=OLD, previous_applied_level=1, applied_level=2, db_version=7,
    )


def test_빈_계획도_설정을_갱신하고_다시_불러도_된다(switcher, connect):
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    first = switcher.commit_switch(make_plan(db_version=9), now=NOW)
    second = switcher.commit_switch(make_plan(db_version=9), now=NOW)
    assert first.added_doc_ids == first.removed_doc_ids == frozenset() and first.doc_count == 1
    assert second == first
    assert settings(connect)["db_version"] == "9"
    assert rows(connect) == [(1, OLD, "ACTIVE")]


def test_rules가_있을_때만_rules_version을_쓴다(switcher, connect):
    base(connect)
    put_setting(connect, rules_version=4)
    switcher.commit_switch(make_plan(), now=NOW)
    assert settings(connect)["rules_version"] == "4"
    switcher.commit_switch(make_plan(rules=6), now=NOW)
    assert settings(connect)["rules_version"] == "6"


def test_성공하면_sync_fail_count가_0이_된다_설정에_없어도_쓴다(switcher, connect):
    base(connect)
    switcher.commit_switch(make_plan(), now=NOW)
    assert settings(connect)["sync_fail_count"] == "0"
    with connect() as conn:
        conn.execute("DELETE FROM device_settings WHERE key = 'sync_fail_count'")
    switcher.commit_switch(make_plan(), now=NOW)
    assert settings(connect)["sync_fail_count"] == "0"


def test_now를_주지_않으면_현재_시각이고_시간대가_있다(switcher, connect):
    base(connect)
    before = datetime.now().astimezone()
    switcher.commit_switch(make_plan())
    synced = datetime.fromisoformat(settings(connect)["synced_at"])
    assert synced.tzinfo is not None and before <= synced <= datetime.now().astimezone()


def test_등급_하향은_remove로_상위_문서가_내려가고_이전_등급을_알려_준다(switcher, connect):
    base(connect, level=3)
    put_doc(connect, 1, OLD, "ACTIVE", level=1)
    put_doc(connect, 2, OLD, "ACTIVE", level=2)
    put_doc(connect, 3, OLD, "ACTIVE", level=3)
    result = switcher.commit_switch(make_plan(remove=[3], level=2), now=NOW)
    assert rows(connect)[2] == (3, OLD, "REMOVING")
    assert (result.previous_applied_level, result.applied_level, result.doc_count) == (3, 2, 2)


@pytest.mark.parametrize("stored", [None, "abc", ""])
def test_이전_등급이_없거나_깨졌으면_None이고_새_값으로_덮는다(switcher, connect, stored):
    put_setting(connect, active_collection=OLD)
    if stored is not None:
        put_setting(connect, applied_level=stored)
    result = switcher.commit_switch(make_plan(level=2), now=NOW)
    assert result.previous_applied_level is None
    assert settings(connect)["applied_level"] == "2"


def test_같은_문서의_다른_컬렉션_행은_건드리지_않는다(switcher, connect):
    base(connect)
    put_doc(connect, 1, OLD, "STAGED")
    put_doc(connect, 1, OTHER, "REMOVING")
    switcher.commit_switch(make_plan([ent(1)]), now=NOW)
    assert sorted(rows(connect)) == sorted([(1, OLD, "ACTIVE"), (1, OTHER, "REMOVING")])


def test_일반_동기화는_비활성_컬렉션의_ACTIVE_잔여_행을_그대로_둔다(switcher, connect):
    base(connect)
    put_doc(connect, 9, OTHER, "ACTIVE")
    result = switcher.commit_switch(make_plan(), now=NOW)
    assert rows(connect) == [(9, OTHER, "ACTIVE")] and result.rows_demoted == 0


# ------------------------------------------------------------ 전체 재동기화

def test_전체_재동기화는_새_컬렉션이_아닌_모든_컬렉션의_ACTIVE를_내리고_활성_컬렉션을_바꾼다(switcher, connect):
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 2, OLD, "ACTIVE")
    put_doc(connect, 9, OTHER, "ACTIVE")       # 전환 잔여(D-28 메모 5번)
    put_doc(connect, 8, OTHER, "REMOVING")
    put_doc(connect, 1, NEW, "STAGED")
    put_doc(connect, 3, NEW, "STAGED")

    result = switcher.commit_switch(make_plan([ent(1), ent(3)], full=True, level=2, db_version=8), new_collection=NEW, now=NOW)

    assert sorted(rows(connect)) == sorted([
        (1, OLD, "REMOVING"), (2, OLD, "REMOVING"), (1, NEW, "ACTIVE"), (3, NEW, "ACTIVE"),
        (8, OTHER, "REMOVING"), (9, OTHER, "REMOVING"),
    ])
    s = settings(connect)
    assert (s["active_collection"], s["db_version"], s["applied_level"], s["sync_fail_count"]) == (NEW, "8", "2", "0")
    assert result == SwitchResult(
        added_doc_ids=frozenset({3}), removed_doc_ids=frozenset({2}), rows_demoted=3, doc_count=2, full_resync=True,
        collection=NEW, previous_collection=OLD, previous_applied_level=1, applied_level=2, db_version=8,
    )


def test_서버에_문서가_없는_전체_재동기화도_컬렉션_이름을_바꾼다(switcher, connect):
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    result = switcher.commit_switch(make_plan(full=True), new_collection=NEW, now=NOW)
    assert rows(connect) == [(1, OLD, "REMOVING")]
    assert settings(connect)["active_collection"] == NEW
    assert (result.doc_count, result.rows_demoted, result.removed_doc_ids) == (0, 1, frozenset({1}))


def test_처음_받는_전체_재동기화는_이전_컬렉션과_등급이_없다(switcher, connect):
    put_doc(connect, 1, NEW, "STAGED")
    result = switcher.commit_switch(make_plan([ent(1)], full=True), new_collection=NEW, now=NOW)
    assert (result.previous_collection, result.previous_applied_level, result.rows_demoted) == (None, None, 0)
    assert rows(connect) == [(1, NEW, "ACTIVE")] and settings(connect)["active_collection"] == NEW


def test_전체_재동기화_계획을_두_번_부르면_두_번째는_SwitchError(switcher, connect):
    """첫 호출 뒤 새 컬렉션이 이미 활성이라 같은 전환을 조용히 다시 받지 않는다."""
    put_doc(connect, 1, NEW, "STAGED")
    plan = make_plan([ent(1)], full=True)
    switcher.commit_switch(plan, new_collection=NEW, now=NOW)
    with pytest.raises(SwitchError):
        switcher.commit_switch(plan, new_collection=NEW, now=NOW)


# ------------------------------------------------------------ 스테이징 → 전환 → 검색 범위 통합

def test_스테이징한_문서가_전환_뒤_검색_범위와_무결성_검사에_보인다(connect):
    store = FakeVectorStore()
    sw = LocalIndexSwitcher(connect, vector_store=store)
    sw.stage_document(stage_entry(1), [page([item(1, 0), item(1, 1)])], collection=NEW)
    assert sw.current_scope(3).doc_ids == frozenset()        # 전환 전: 아직 보이지 않음
    sw.commit_switch(make_plan([stage_entry(1)], full=True, level=2, db_version=1), new_collection=NEW, now=NOW)
    scope = sw.current_scope(2)
    assert (scope.doc_ids, scope.collection, scope.db_version) == (frozenset({1}), NEW, 1)
    assert sw.check_integrity() is False


def test_전환_뒤_일반_동기화로_문서를_더하고_뺀다(connect):
    store = FakeVectorStore()
    sw = LocalIndexSwitcher(connect, vector_store=store)
    sw.stage_document(stage_entry(1), [page([item(1, 0), item(1, 1)])], collection=NEW)
    sw.commit_switch(make_plan([stage_entry(1)], full=True, db_version=1), new_collection=NEW, now=NOW)
    sw.stage_document(stage_entry(2), [page([item(2, 0), item(2, 1)], doc_id=2)])
    result = sw.commit_switch(make_plan([stage_entry(2)], [1], db_version=2), now=NOW)
    assert (result.added_doc_ids, result.removed_doc_ids, result.doc_count) == (frozenset({2}), frozenset({1}), 1)
    assert sw.current_scope(1).doc_ids == frozenset({2})


# ------------------------------------------------------------ 입력 검사(ValueError, DB 열기 전)

def _bad_plans():
    ok = ent(1)
    return {
        "음수 DB 버전": (make_plan(db_version=-1), None),
        "전체인데 new_collection 없음": (make_plan(full=True), None),
        "전체인데 접두어 없음": (make_plan(full=True), "other_1"),
        "전체인데 접두어만": (make_plan(full=True), COLLECTION_PREFIX),
        "전체인데 빈 이름": (make_plan(full=True), ""),
        "일반인데 new_collection": (make_plan(), NEW),
        "add 중복": (make_plan([ok, ok]), None),
        "remove 중복": (make_plan(remove=[5, 5]), None),
        "add와 remove 겹침": (make_plan([ok], [1]), None),
        "add 등급이 applied_level보다 높음": (make_plan([ent(1, level=3)], level=2), None),
        "전체인데 remove 있음": (make_plan(remove=[5], full=True), NEW),
        # 접두어보다 길지만 접두어로 시작하지 않는 이름(길이 검사만으로는 걸러지지 않는다)
        "전체인데 접두어 없는 긴 이름": (make_plan(full=True), "manual_chunks_4"),
        # pydantic 검증을 거치지 않은 계획(model_construct)의 정수가 아닌 값
        "applied_level이 정수가 아님": (
            SyncPlan.model_construct(target_db_version=5, full_resync=False, applied_level="2", add=[], remove=[], rules=None),
            None,
        ),
        "target_db_version이 bool": (
            SyncPlan.model_construct(target_db_version=True, full_resync=False, applied_level=1, add=[], remove=[], rules=None),
            None,
        ),
    }


@pytest.mark.parametrize("name", list(_bad_plans()))
def test_잘못된_계획과_인자는_DB를_열기_전에_ValueError(connect, name):
    opened = []

    def spy_connect():
        opened.append(1)
        return connect()

    sw = LocalIndexSwitcher(spy_connect)
    plan, new_collection = _bad_plans()[name]
    with pytest.raises(ValueError):
        sw.commit_switch(plan, new_collection=new_collection, now=NOW)
    assert opened == []


@pytest.mark.parametrize("bad", ["2026-11-11", 1.0])
def test_now가_datetime이_아니면_DB를_열기_전에_TypeError(switcher, connect, bad):
    base(connect)
    before = snapshot(connect)
    with pytest.raises(TypeError):
        switcher.commit_switch(make_plan(), now=bad)
    assert snapshot(connect) == before


@pytest.mark.parametrize("bad", ["2026-11-11", 1.0])
def test_now_타입_검사는_DB를_열기_전에_한다(connect, bad):
    """activate_staged의 시각 검사(트랜잭션 안의 TypeError)에 기대지 않고 연결을 열기 전에 거절한다."""
    opened = []

    def spy_connect():
        opened.append(1)
        return connect()

    with pytest.raises(TypeError):
        LocalIndexSwitcher(spy_connect).commit_switch(make_plan(), now=bad)
    assert opened == []


def test_now에_시간대가_없으면_DB를_열기_전에_ValueError(connect):
    """synced_at에 그대로 저장되는 값이다. 시간대가 없으면 상태 표시가 깨진 값으로 읽어 경고가 계속 켜진다."""
    opened = []

    def spy_connect():
        opened.append(1)
        return connect()

    with pytest.raises(ValueError, match="시간대"):
        LocalIndexSwitcher(spy_connect).commit_switch(make_plan(), now=datetime(2026, 11, 11, 9, 30))
    assert opened == []


# ------------------------------------------------------------ DB 상태가 계획과 다름(SwitchError, 아무것도 안 바뀜)

def _setup_스테이징_모자람(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED")
    return make_plan([ent(1), ent(2)]), None


def _setup_STAGED_남음(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED")
    put_doc(c, 2, OLD, "STAGED")
    return make_plan([ent(1)]), None


def _setup_행이_계획과_다름(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED", version="1")
    return make_plan([ent(1, version="2")]), None


def _setup_문서명이_계획과_다름(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED")
    return make_plan([SyncDocEntry(doc_id=1, doc_name="다른 매뉴얼", version="1", access_level=1, chunk_count=2)]), None


def _setup_STAGED_행_등급이_계획보다_높음(c):
    """계획 항목은 등급 1이지만 STAGED 행은 등급 2: 그대로 켜면 applied_level 1 단말기에 상위 문서가 보인다(NFR-12)."""
    base(c)
    put_doc(c, 1, OLD, "STAGED", level=2)
    return make_plan([ent(1, level=1)], level=1), None


def _setup_chunk_count_다름(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED", chunk_count=3)
    return make_plan([ent(1, chunk_count=2)]), None


def _setup_이미_ACTIVE(c):
    base(c)
    put_doc(c, 1, OLD, "ACTIVE")
    return make_plan([ent(1)]), None


def _setup_remove가_REMOVING(c):
    base(c)
    put_doc(c, 1, OLD, "REMOVING")
    return make_plan(remove=[1]), None


def _setup_remove가_없음(c):
    base(c)
    return make_plan(remove=[7]), None


def _setup_remove가_다른_컬렉션의_ACTIVE(c):
    base(c)
    put_doc(c, 1, OTHER, "ACTIVE")
    return make_plan(remove=[1]), None


def _setup_활성_컬렉션_없음(c):
    put_setting(c, db_version=0)
    return make_plan(), None


def _setup_새_컬렉션이_활성과_같음(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED")
    return make_plan([ent(1)], full=True), OLD


def _setup_새_컬렉션에_ACTIVE_행(c):
    base(c)
    put_doc(c, 1, NEW, "ACTIVE")
    return make_plan(full=True), NEW


def _setup_새_컬렉션에_REMOVING_행(c):
    base(c)
    put_doc(c, 1, NEW, "REMOVING")
    return make_plan(full=True), NEW


def _setup_남는_문서가_상위_등급(c):
    base(c, level=3)
    put_doc(c, 1, OLD, "ACTIVE", level=3)
    return make_plan(level=2), None


def _setup_남는_문서의_등급이_정수가_아님(c):
    base(c)
    put_doc(c, 1, OLD, "ACTIVE", level="x")
    return make_plan(level=2), None


def _setup_전체인데_STAGED가_다른_컬렉션에만(c):
    base(c)
    put_doc(c, 1, OLD, "STAGED")
    return make_plan([ent(1)], full=True), NEW


_SWITCH_ERRORS = [v for k, v in sorted(globals().items()) if k.startswith("_setup_")]


@pytest.mark.parametrize("setup", _SWITCH_ERRORS, ids=lambda f: f.__name__.removeprefix("_setup_"))
def test_DB가_계획과_맞지_않으면_SwitchError이고_행도_설정도_그대로다(switcher, connect, setup, caplog):
    plan, new_collection = setup(connect)
    before = snapshot(connect)
    with caplog.at_level(logging.DEBUG, logger=SWITCHER_LOGGER):
        with pytest.raises(SwitchError):
            switcher.commit_switch(plan, new_collection=new_collection, now=NOW)
    assert snapshot(connect) == before
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]   # 로그는 호출 쪽(D-22) 몫


class _SpyCatalog(LocalCatalogRepository):
    def __init__(self, writes):
        self.writes = writes

    def activate_staged(self, conn, doc_ids, collection, now):
        self.writes.append("activate_staged")
        return super().activate_staged(conn, doc_ids, collection, now)

    def mark_removing(self, conn, doc_ids, collection):
        self.writes.append("mark_removing")
        return super().mark_removing(conn, doc_ids, collection)


class _SpySettings(DeviceSettingsRepository):
    def __init__(self, writes):
        self.writes = writes

    def set_many(self, conn, values):
        self.writes.append("set_many")
        return super().set_many(conn, values)


@pytest.mark.parametrize("setup", _SWITCH_ERRORS, ids=lambda f: f.__name__.removeprefix("_setup_"))
def test_DB_상태_검사는_모두_쓰기_전에_한다(connect, setup):
    """쓴 뒤 바뀐 행 수 대조(방어선)에 기대지 않고, 사전 검사만으로 쓰기 메서드를 하나도 부르지 않고 실패한다."""
    writes: list[str] = []
    sw = LocalIndexSwitcher(connect, catalog=_SpyCatalog(writes), settings=_SpySettings(writes))
    plan, new_collection = setup(connect)
    with pytest.raises(SwitchError):
        sw.commit_switch(plan, new_collection=new_collection, now=NOW)
    assert writes == []


def test_상위_등급_문서가_remove에_있으면_통과한다(switcher, connect):
    base(connect, level=3)
    put_doc(connect, 1, OLD, "ACTIVE", level=3)
    switcher.commit_switch(make_plan(remove=[1], level=2), now=NOW)
    assert rows(connect) == [(1, OLD, "REMOVING")]


# ------------------------------------------------------------ 쓰는 도중 실패하면 모두 원래대로

class _FailingSettings(DeviceSettingsRepository):
    def set_many(self, conn, values):
        raise RuntimeError("설정 쓰기 실패")


class _FailSecondDemote(LocalCatalogRepository):
    def __init__(self):
        self.calls = 0

    def mark_removing(self, conn, doc_ids, collection):
        self.calls += 1
        if self.calls == 2:
            raise RuntimeError("두 번째 컬렉션 실패")
        return super().mark_removing(conn, doc_ids, collection)


def test_설정을_쓰다_실패하면_문서_행도_원래대로(connect):
    sw = LocalIndexSwitcher(connect, settings=_FailingSettings())
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 2, OLD, "STAGED")
    before = snapshot(connect)
    with pytest.raises(RuntimeError, match="설정 쓰기 실패"):
        sw.commit_switch(make_plan([ent(2)], [1]), now=NOW)
    assert snapshot(connect) == before


def test_여러_컬렉션을_내리다_중간에_실패하면_먼저_바꾼_행도_원래대로(connect):
    catalog = _FailSecondDemote()
    sw = LocalIndexSwitcher(connect, catalog=catalog)
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 9, OTHER, "ACTIVE")
    put_doc(connect, 1, NEW, "STAGED")
    before = snapshot(connect)
    with pytest.raises(RuntimeError, match="두 번째"):
        sw.commit_switch(make_plan([ent(1)], full=True), new_collection=NEW, now=NOW)
    assert catalog.calls == 2
    assert snapshot(connect) == before


class _WrongCountCatalog(LocalCatalogRepository):
    """사전 검사를 통과한 뒤 바뀐 행 수가 모자라는 상황(방어선)을 만든다."""

    def activate_staged(self, conn, doc_ids, collection, now):
        return super().activate_staged(conn, list(doc_ids)[:-1], collection, now)


def test_바뀐_행_수가_기대와_다르면_SwitchError로_rollback(connect):
    sw = LocalIndexSwitcher(connect, catalog=_WrongCountCatalog())
    base(connect)
    put_doc(connect, 1, OLD, "STAGED")
    put_doc(connect, 2, OLD, "STAGED")
    before = snapshot(connect)
    with pytest.raises(SwitchError):
        sw.commit_switch(make_plan([ent(1), ent(2)]), now=NOW)
    assert snapshot(connect) == before


class _WrongDemoteCountCatalog(LocalCatalogRepository):
    """REMOVING으로 바꾼 행 수가 모자라는 상황(방어선)을 만든다."""

    def mark_removing(self, conn, doc_ids, collection):
        return super().mark_removing(conn, list(doc_ids)[:-1], collection)


@pytest.mark.parametrize("full", [False, True])
def test_내린_행_수가_기대와_다르면_SwitchError로_rollback(connect, full):
    sw = LocalIndexSwitcher(connect, catalog=_WrongDemoteCountCatalog())
    base(connect)
    put_doc(connect, 1, OLD, "ACTIVE")
    put_doc(connect, 2, OLD, "ACTIVE")
    before = snapshot(connect)
    with pytest.raises(SwitchError):
        if full:
            sw.commit_switch(make_plan(full=True), new_collection=NEW, now=NOW)
        else:
            sw.commit_switch(make_plan(remove=[1, 2]), now=NOW)
    assert snapshot(connect) == before


# ------------------------------------------------------------ 연결·잠금

def test_이미_트랜잭션이_열린_연결이면_RuntimeError(db_path):
    from contextlib import contextmanager

    @contextmanager
    def busy_connect():
        conn = open_connection(db_path)
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.rollback()
            conn.close()

    with pytest.raises(RuntimeError, match="트랜잭션"):
        LocalIndexSwitcher(busy_connect).commit_switch(make_plan(), now=NOW)


def test_index_lock_안팎_어디서_불러도_IndexLockError가_없다(switcher, connect):
    base(connect)
    with switcher.index_lock.reading():
        switcher.commit_switch(make_plan(), now=NOW)
    with switcher.index_lock.writing():
        switcher.commit_switch(make_plan(), now=NOW)


def test_vector_store_없이_만든_인스턴스에서도_동작한다(connect):
    base(connect)
    assert isinstance(LocalIndexSwitcher(connect).commit_switch(make_plan(), now=NOW), SwitchResult)


def test_다른_연결이_쓰기_잠금을_쥐고_있으면_sqlite_오류이고_아무것도_안_바뀐다(db_path):
    from contextlib import contextmanager

    @contextmanager
    def fast_connect():
        conn = open_connection(db_path)
        conn.execute("PRAGMA busy_timeout = 50")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    sw = LocalIndexSwitcher(fast_connect)
    with fast_connect() as c:
        DeviceSettingsRepository().set_many(c, {"active_collection": OLD, "db_version": 3})
    holder = open_connection(db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            sw.commit_switch(make_plan(db_version=9), now=NOW)
    finally:
        holder.rollback()
        holder.close()
    with fast_connect() as c:
        assert DeviceSettingsRepository().get(c, "db_version") == "3"


def test_읽는_동안_이미_쓰기_잠금을_쥐고_있어_다른_연결이_끼어_쓸_수_없다(connect, db_path):
    """BEGIN IMMEDIATE: 설정·행을 읽는 시점에 쓰기 잠금이 잡혀 있어야 읽은 값 위에 쓰는 사이에 다른 쓰기가 끼지 않는다.
    deferred BEGIN이나 BEGIN 없이 읽으면 이 시점에 다른 연결이 쓰기 잠금(RESERVED)을 잡을 수 있다."""
    outcome: list[str] = []

    class _Interloper(LocalCatalogRepository):
        def list_docs(self, conn, collection=None, status=None):
            if not outcome:
                other = sqlite3.connect(str(db_path), timeout=0.05, isolation_level=None)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    outcome.append("끼어듦")
                    other.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    outcome.append("막힘")
                finally:
                    other.close()
            return super().list_docs(conn, collection, status)

    base(connect)
    LocalIndexSwitcher(connect, catalog=_Interloper()).commit_switch(make_plan(db_version=9), now=NOW)
    assert outcome == ["막힘"]
    assert settings(connect)["db_version"] == "9"


def test_WAL에서는_읽기_트랜잭션이_열린_채로도_전환되고_읽던_쪽은_이전_값을_본다(db_path):
    from contextlib import contextmanager

    boot = sqlite3.connect(str(db_path))
    boot.execute("PRAGMA journal_mode=WAL")
    boot.close()

    @contextmanager
    def wal_connect():
        conn = open_connection(db_path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    sw = LocalIndexSwitcher(wal_connect)
    with wal_connect() as c:
        DeviceSettingsRepository().set_many(c, {"active_collection": OLD, "db_version": 3})
    put_doc(wal_connect, 1, OLD, "ACTIVE")
    put_doc(wal_connect, 2, OLD, "STAGED")

    reader = open_connection(db_path)
    reader.execute("BEGIN")
    assert reader.execute("SELECT value FROM device_settings WHERE key='db_version'").fetchone()[0] == "3"
    try:
        sw.commit_switch(make_plan([ent(2)], [1], db_version=4), now=NOW)
        # 읽기 트랜잭션은 전환 전 스냅샷을 계속 본다(전환 전 또는 후 한쪽만 보임, NFR-13)
        assert reader.execute("SELECT value FROM device_settings WHERE key='db_version'").fetchone()[0] == "3"
        assert [r[0] for r in reader.execute("SELECT doc_id FROM local_documents WHERE status='ACTIVE'")] == [1]
    finally:
        reader.rollback()
        reader.close()
    assert rows(wal_connect) == [(1, OLD, "REMOVING"), (2, OLD, "ACTIVE")]


# ------------------------------------------------------------ 로그

def test_성공하면_INFO_로그_한_줄(switcher, connect, caplog):
    base(connect)
    with caplog.at_level(logging.INFO, logger=SWITCHER_LOGGER):
        switcher.commit_switch(make_plan(db_version=6), now=NOW)
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(msgs) == 1 and "전환 완료" in msgs[0] and OLD in msgs[0]
