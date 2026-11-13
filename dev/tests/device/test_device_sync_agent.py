"""DeviceSyncAgent.sync_database(D-22)·progress(D-23)·flush_pending_report 테스트.

실제 schema.sql을 적용한 파일 DB, 실제 LocalIndexSwitcher(호출 기록·고장 주입용 하위 클래스), FakeVectorStore,
메서드별로 응답과 예외를 정할 수 있는 가짜 API를 쓴다."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager

import pytest

from ondevice_rag.device.models import DeviceRejected, ServerApiError, ServerTimeout, ServerUnreachable
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync import device_sync_agent as agent_module
from ondevice_rag.device.sync.device_sync_agent import (
    DeviceSyncAgent,
    SyncFailed,
    SyncProgress,
    SyncStage,
    SyncSummary,
    is_counted_failure,
)
from ondevice_rag.device.sync.index_lock import IndexLockError
from ondevice_rag.device.sync.local_index_switcher import COLLECTION_PREFIX, LocalIndexSwitcher, SwitchError
from ondevice_rag.ragcore.domain.api_schemas import (
    ChunkPage,
    RuleBundle,
    RuleRef,
    SyncCompleteRequest,
    SyncDocEntry,
    SyncPlan,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode

from .fake_vector_store import FakeVectorStore
from .test_local_index_switcher_purge import put_doc
from .test_local_index_switcher_stage import item

MODEL_ID = "multilingual-e5-small"


# ------------------------------------------------------------ 가짜와 보조

class FakeApi:
    """서버 흉내. docs에 문서별 chunk 수를 두면 그만큼 chunk 페이지를 만든다. 호출은 events에 기록한다."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.plan: SyncPlan | None = None
        self.plan_error: BaseException | None = None
        self.docs: dict[int, int] = {}
        self.page_errors: dict[tuple[int, int], BaseException] = {}
        self.page_hook = None            # (doc_id, offset) -> None. 페이지를 줄 때마다 부름
        self.page_override = None        # (doc_id, offset, limit) -> ChunkPage | None
        self.rules: dict[int, RuleBundle] = {}
        self.rules_error: BaseException | None = None
        self.report_error: BaseException | None = None
        self.requests = []
        self.page_calls: list[tuple[int, int, int]] = []
        self.reports: list[SyncCompleteRequest] = []

    def request_sync_plan(self, request):
        self.events.append("plan")
        self.requests.append(request)
        if self.plan_error is not None:
            raise self.plan_error
        return self.plan

    def download_chunk_page(self, doc_id, offset, limit):
        self.events.append(f"page:{doc_id}:{offset}")
        self.page_calls.append((doc_id, offset, limit))
        if self.page_hook is not None:
            self.page_hook(doc_id, offset)
        if (doc_id, offset) in self.page_errors:
            raise self.page_errors[(doc_id, offset)]
        if self.page_override is not None:
            page = self.page_override(doc_id, offset, limit)
            if page is not None:
                return page
        total = self.docs[doc_id]
        items = [item(doc_id=doc_id, seq=s) for s in range(offset, min(total, offset + limit))]
        return ChunkPage(doc_id=doc_id, offset=offset, total=total, items=items)

    def download_rule_bundle(self, version):
        self.events.append(f"rules:{version}")
        if self.rules_error is not None:
            raise self.rules_error
        return self.rules.get(version, RuleBundle(version=version, dictionaries={"risk": ["고압"]}))

    def report_sync_complete(self, request):
        self.events.append("report")
        if self.report_error is not None:
            raise self.report_error
        self.reports.append(request)


class CountFailStore(FakeVectorStore):
    """count_fail이 참이면 chunk 세기가 예외(Vector DB 조회 실패 흉내)."""

    def __init__(self) -> None:
        super().__init__()
        self.count_fail = False

    def count_chunks_of_document(self, doc_id, collection=None):
        if self.count_fail:
            raise RuntimeError("chroma count 실패")
        return super().count_chunks_of_document(doc_id, collection)


class SpySwitcher(LocalIndexSwitcher):
    """호출을 events에 남기고, fail[이름]에 예외를 넣으면 그 메서드가 예외를 낸다."""

    def __init__(self, *args, events: list[str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.events = events
        self.fail: dict[str, BaseException] = {}
        self.names: list[str] = []
        self.stage_collections: list[str | None] = []
        self.commit_collections: list[str | None] = []
        self.after_commit = None
        self.lock_state_at_purge: list[bool] = []

    def _maybe_fail(self, name: str) -> None:
        self.events.append(name)
        if name in self.fail:
            raise self.fail[name]

    def discard_staged_changes(self):
        self._maybe_fail("discard")
        return super().discard_staged_changes()

    def purge_removed(self):
        self._maybe_fail("purge")
        self.lock_state_at_purge.append(self.index_lock.writer_active or self.index_lock.readers > 0)
        return super().purge_removed()

    def check_integrity(self):
        self._maybe_fail("check")
        return super().check_integrity()

    def new_collection_name(self, db_version, *, now=None):
        self._maybe_fail("name")
        name = super().new_collection_name(db_version, now=now)
        self.names.append(name)
        return name

    def stage_document(self, doc, pages, *, collection=None):
        self._maybe_fail(f"stage:{doc.doc_id}")
        self.stage_collections.append(collection)
        return super().stage_document(doc, pages, collection=collection)

    def commit_switch(self, plan, *, new_collection=None, now=None):
        self._maybe_fail("commit")
        self.commit_collections.append(new_collection)
        result = super().commit_switch(plan, new_collection=new_collection, now=now)
        if self.after_commit is not None:
            self.after_commit()
        return result


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def store() -> CountFailStore:
    return CountFailStore()


@pytest.fixture
def switcher(connect, store, events) -> SpySwitcher:
    return SpySwitcher(connect, vector_store=store, events=events)


@pytest.fixture
def api(events) -> FakeApi:
    return FakeApi(events)


@pytest.fixture
def rules_dir(tmp_path):
    return tmp_path / "rules"


@pytest.fixture
def agent(connect, switcher, api, rules_dir) -> DeviceSyncAgent:
    return DeviceSyncAgent(connect, switcher, api, embedding_model_id=MODEL_ID, rules_dir=rules_dir, page_size=2)


def ent(doc_id: int, n: int = 2, level: int = 1) -> SyncDocEntry:
    """item()과 같은 문서명·버전(매뉴얼, '2')."""
    return SyncDocEntry(doc_id=doc_id, doc_name="매뉴얼", version="2", access_level=level, chunk_count=n)


def full_plan(*docs: SyncDocEntry, version: int = 5, level: int = 1, rules: int | None = None) -> SyncPlan:
    return SyncPlan(target_db_version=version, full_resync=True, applied_level=level, add=list(docs),
                    rules=RuleRef(version=rules) if rules is not None else None)


def plan(*docs: SyncDocEntry, remove=(), version: int = 6, level: int = 1, rules: int | None = None) -> SyncPlan:
    return SyncPlan(target_db_version=version, full_resync=False, applied_level=level, add=list(docs),
                    remove=list(remove), rules=RuleRef(version=rules) if rules is not None else None)


def settings(connect) -> dict[str, str]:
    with connect() as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM device_settings")}


def put_setting(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def rows(connect):
    with connect() as conn:
        return LocalCatalogRepository().list_docs(conn)


def initial(agent, api, *doc_ids, n=2, version=5) -> SyncSummary:
    """처음 동기화(전체 재동기화)로 활성 컬렉션을 만든다."""
    for d in doc_ids:
        api.docs[d] = n
    api.plan = full_plan(*(ent(d, n) for d in doc_ids), version=version)
    return agent.sync_database()


def active(connect) -> str:
    return settings(connect)["active_collection"]


# ------------------------------------------------------------ 생성자

@pytest.mark.parametrize("bad", [0, -1, True, 2.0, "200"])
def test_page_size가_1이상_정수가_아니면_ValueError(connect, switcher, api, rules_dir, bad):
    with pytest.raises(ValueError):
        DeviceSyncAgent(connect, switcher, api, embedding_model_id=MODEL_ID, rules_dir=rules_dir, page_size=bad)


def test_embedding_model_id가_비면_ValueError(connect, switcher, api, rules_dir):
    with pytest.raises(ValueError):
        DeviceSyncAgent(connect, switcher, api, embedding_model_id="", rules_dir=rules_dir)


# ------------------------------------------------------------ 정상 흐름

def test_처음_동기화는_빈_doc_ids로_요청하고_새_컬렉션_하나로_받는다(agent, api, switcher, connect, store):
    summary = initial(agent, api, 1, 2)
    req = api.requests[0]
    assert req.doc_ids == [] and req.db_version == 0 and req.applied_level is None and req.rules_version is None
    assert req.embedding_model_id == MODEL_ID and req.catalog_damaged is False
    assert len(switcher.names) == 1
    name = switcher.names[0]
    assert name.startswith(f"{COLLECTION_PREFIX}5_")
    assert switcher.stage_collections == [name, name] and switcher.commit_collections == [name]
    assert active(connect) == name
    assert store.count_chunks_of_document(1, name) == 2
    assert summary == SyncSummary(
        full_resync=True, added=2, removed=0, doc_count=2, db_version=5, applied_level=1,
        previous_applied_level=None, rules_version=None, purge_failed=False, integrity_damaged_after=False,
        reported=True,
    )
    assert api.reports == [SyncCompleteRequest(db_version=5, applied_level=1, doc_count=2)]
    assert switcher.catalog_damaged is False


def test_일반_동기화는_활성_컬렉션에_받고_이름을_정하지_않는다(agent, api, switcher, connect, store):
    initial(agent, api, 1, 2)
    name = active(connect)
    switcher.names.clear()
    api.docs[3] = 3
    api.plan = plan(ent(3, 3), remove=[2], version=6)
    summary = agent.sync_database()
    assert sorted(api.requests[1].doc_ids) == [1, 2] and api.requests[1].db_version == 5
    assert api.requests[1].applied_level == 1
    assert switcher.names == [] and switcher.stage_collections[-1] is None and switcher.commit_collections[-1] is None
    assert (summary.added, summary.removed, summary.doc_count, summary.full_resync) == (1, 1, 2, False)
    assert summary.integrity_damaged_after is None
    assert store.count_chunks_of_document(3, name) == 3
    assert store.count_chunks_of_document(2, name) == 0   # 전환 뒤 purge가 지움
    assert {(r.doc_id, r.status.value) for r in rows(connect)} == {(1, "ACTIVE"), (3, "ACTIVE")}


def test_빈_계획도_전환하고_보고한다(agent, api, switcher, connect):
    initial(agent, api, 1)
    before = settings(connect)["synced_at"]
    api.plan = plan(version=5)
    summary = agent.sync_database()
    assert "commit" in switcher.events[-4:] and api.reports[-1] == SyncCompleteRequest(db_version=5, applied_level=1, doc_count=1)
    assert (summary.added, summary.removed) == (0, 0)
    assert settings(connect)["synced_at"] >= before


def test_전체_재동기화_뒤_이전_컬렉션이_지워지고_다시_검사한다(agent, api, switcher, connect, store):
    initial(agent, api, 1)
    old = active(connect)
    api.plan = full_plan(ent(1), ent(2), version=7)
    api.docs[2] = 2
    switcher.events.clear()
    summary = agent.sync_database()
    new = active(connect)
    assert new != old and old not in store.list_collections()
    assert switcher.events[-3:] == ["purge", "check", "report"]
    assert summary.integrity_damaged_after is False and summary.added == 1 and summary.removed == 0


def test_호출_순서(agent, api, switcher, events):
    api.docs.update({1: 3, 2: 0})
    api.plan = full_plan(ent(1, 3), ent(2, 0), rules=4)
    agent.sync_database()
    assert events == [
        "discard", "purge", "check", "plan", "name",
        "stage:1", "page:1:0", "page:1:2", "stage:2", "page:2:0",
        "rules:4", "commit", "purge", "check", "report",
    ]


def test_무결성_결과가_있으면_동기화_전에_검사하지_않는다(agent, api, switcher, events):
    initial(agent, api, 1)
    assert switcher.catalog_damaged is False
    events.clear()
    api.plan = plan(version=5)
    agent.sync_database()
    assert events[:3] == ["discard", "purge", "plan"]


def test_손상_True도_다시_검사하지_않고_그대로_싣는다(agent, api, switcher, events):
    initial(agent, api, 1)
    switcher._catalog_damaged = True
    events.clear()
    api.plan = full_plan(ent(1), version=5)
    agent.sync_database()
    assert events[:3] == ["discard", "purge", "plan"] and api.requests[-1].catalog_damaged is True


# ------------------------------------------------------------ 요청 내용

def test_doc_ids는_활성_컬렉션의_ACTIVE만(agent, api, connect):
    initial(agent, api, 1, 2)
    name = active(connect)
    put_doc(connect, 3, name, "STAGED", staged_at="2026-11-12T00:00:00")
    put_doc(connect, 4, name, "REMOVING")
    put_doc(connect, 5, "chunks_1_20261101T000000000Z", "ACTIVE")
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert sorted(api.requests[-1].doc_ids) == [1, 2]


def test_활성_컬렉션이_없으면_다른_컬렉션에_ACTIVE가_있어도_빈_목록(agent, api, connect):
    put_doc(connect, 5, "chunks_1_20261101T000000000Z", "ACTIVE")
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert api.requests[-1].doc_ids == []


def test_설정값을_싣는다(agent, api, connect, switcher):
    put_setting(connect, db_version=9, applied_level=2, rules_version=4)
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    req = api.requests[-1]
    assert (req.db_version, req.applied_level, req.rules_version, req.catalog_damaged) == (9, 2, 4, False)


@pytest.mark.parametrize("count, damaged", [(None, False), (0, False), (2, False), (3, True), (7, True)])
def test_실패_횟수_3회부터_손상으로_보낸다(agent, api, connect, switcher, count, damaged):
    if count is not None:
        put_setting(connect, sync_fail_count=count)
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert switcher.catalog_damaged is False
    assert api.requests[-1].catalog_damaged is damaged


@pytest.mark.parametrize("key, damaged", [("db_version", True), ("applied_level", True),
                                          ("rules_version", False), ("sync_fail_count", False)])
def test_깨진_설정값(agent, api, connect, key, damaged):
    put_setting(connect, **{key: "abc"})
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    req = api.requests[-1]
    assert req.catalog_damaged is damaged
    if key == "db_version":
        assert req.db_version == 0
    if key in ("applied_level", "rules_version"):
        assert getattr(req, key) is None


def test_검사_결과_손상이면_싣는다(agent, api, connect, store, switcher):
    initial(agent, api, 1)
    store.count_fail = True
    switcher._catalog_damaged = None
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert api.requests[-1].catalog_damaged is True


# ------------------------------------------------------------ 정리 실패(세지 않음)

def test_discard_실패면_계획을_요청하지_않고_세지_않는다(agent, api, switcher, connect, events):
    put_setting(connect, sync_fail_count=1)
    cause = RuntimeError("discard 고장")
    switcher.fail["discard"] = cause
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.CLEANUP and exc.value.counted is False and exc.value.fail_count is None
    assert exc.value.__cause__ is cause
    assert events == ["discard"] and settings(connect)["sync_fail_count"] == "1"


def test_purge_실패는_계속_진행한다(agent, api, switcher):
    switcher.fail["purge"] = RuntimeError("purge 고장")
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    summary = agent.sync_database()
    assert summary.purge_failed is True and summary.reported is True


def test_검사_실패도_계속_진행한다(agent, api, switcher, connect):
    switcher.fail["check"] = sqlite3.OperationalError("disk I/O error")
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    summary = agent.sync_database()
    assert api.requests[0].catalog_damaged is False
    assert summary.integrity_damaged_after is True   # 전환 뒤 검사도 실패 → 고쳐지지 않은 손상으로 봄


@pytest.mark.parametrize("error", [
    ServerUnreachable("x"), ServerTimeout("x"), ServerApiError(404, ErrorCode.NOT_FOUND, "x"),
    ServerApiError(200, None, "본문"), ValueError("x"),
])
def test_계획_요청_실패는_종류와_무관하게_세지_않는다(agent, api, connect, error):
    put_setting(connect, sync_fail_count=2)
    api.plan_error = error
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.PLANNING and exc.value.counted is False and exc.value.__cause__ is error
    assert settings(connect)["sync_fail_count"] == "2"


# ------------------------------------------------------------ 계획을 받은 뒤 실패

COUNTED = [
    ServerApiError(404, ErrorCode.NOT_FOUND, "삭제됨"),
    ServerApiError(409, ErrorCode.DOC_DELETING, "삭제 중"),
    ServerApiError(422, ErrorCode.INVALID_INPUT, "x"),
    ServerApiError(200, None, "본문 해석 실패"),
    ServerApiError(499, None, "x"),
    ValueError("계약 위반"),
    RuntimeError("chroma"),
    sqlite3.OperationalError("no such table: x"),
    sqlite3.IntegrityError("x"),
]
UNCOUNTED = [
    ServerUnreachable("x"),
    ServerTimeout("x"),
    DeviceRejected("정지"),
    ServerApiError(401, ErrorCode.TOKEN_INVALID, "x"),
    ServerApiError(403, None, "x"),
    ServerApiError(408, None, "x"),
    ServerApiError(429, None, "x"),
    ServerApiError(500, None, "x"),
    ServerApiError(503, None, "x"),
    sqlite3.OperationalError("database is locked"),
]


@pytest.mark.parametrize("error", COUNTED)
def test_세는_실패(error):
    assert is_counted_failure(error) is True


@pytest.mark.parametrize("error", UNCOUNTED)
def test_세지_않는_실패(error):
    assert is_counted_failure(error) is False


def test_sqlite_errorcode로_busy를_가린다():
    e = sqlite3.OperationalError("문구와 무관")
    e.sqlite_errorcode = sqlite3.SQLITE_BUSY
    assert is_counted_failure(e) is False
    e.sqlite_errorcode = 5 | (1 << 8)   # 확장 코드(SQLITE_BUSY_RECOVERY)
    assert is_counted_failure(e) is False
    e.sqlite_errorcode = sqlite3.SQLITE_LOCKED
    assert is_counted_failure(e) is False
    e.sqlite_errorcode = 1
    assert is_counted_failure(e) is True


def test_스테이징_실패는_정리하고_센다(agent, api, switcher, connect, store, events):
    initial(agent, api, 1)
    name = active(connect)
    api.docs.update({2: 2, 3: 2})
    cause = ServerApiError(404, ErrorCode.NOT_FOUND, "삭제됨")
    api.page_errors[(3, 0)] = cause
    api.plan = plan(ent(2), ent(3), version=6)
    events.clear()
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.STAGING and exc.value.counted is True and exc.value.fail_count == 1
    assert exc.value.__cause__ is cause
    assert events[-1] == "discard" and "commit" not in events and not any(e.startswith("rules") for e in events)
    assert settings(connect)["sync_fail_count"] == "1"
    assert {(r.doc_id, r.status.value) for r in rows(connect)} == {(1, "ACTIVE")}
    assert store.count_chunks_of_document(2, name) == 0


@pytest.mark.parametrize("error", UNCOUNTED[:4])
def test_계획_뒤_연결_인증_실패는_세지_않고_카운터를_그대로_둔다(agent, api, switcher, connect, error):
    put_setting(connect, sync_fail_count=2)
    api.docs[1] = 2
    api.page_errors[(1, 0)] = error
    api.plan = full_plan(ent(1))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.counted is False and exc.value.fail_count is None and exc.value.__cause__ is error
    assert settings(connect)["sync_fail_count"] == "2"
    assert switcher.events[-1] == "discard"


def test_깨진_카운터에서_실패하면_1이_된다(agent, api, connect):
    put_setting(connect, sync_fail_count="abc")
    api.docs[1] = 2
    api.page_errors[(1, 0)] = ValueError("x")
    api.plan = full_plan(ent(1))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.fail_count == 1 and settings(connect)["sync_fail_count"] == "1"


def test_이름_정하기_실패도_센다(agent, api, switcher, connect):
    switcher.fail["name"] = RuntimeError("list_collections 실패")
    api.plan = full_plan(ent(1))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.STAGING and exc.value.fail_count == 1


def test_전환_실패는_SWITCHING으로_센다(agent, api, switcher, connect):
    switcher.fail["commit"] = SwitchError("어긋남")
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.SWITCHING and exc.value.fail_count == 1
    assert rows(connect) == [] and "active_collection" not in settings(connect)


def test_실제_전환_거절도_정리된다(agent, api, switcher, connect):
    """서버가 등급 밖 문서를 add로 보내 commit_switch가 ValueError → 새 컬렉션 STAGED 행이 지워짐."""
    api.docs[1] = 2
    api.page_override = lambda d, o, lim: ChunkPage(doc_id=d, offset=o, total=2,
                                                     items=[item(doc_id=d, seq=s, access_level=3) for s in range(2)])
    api.plan = full_plan(ent(1, level=3), level=1)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.SWITCHING and exc.value.counted is True
    assert rows(connect) == []


def test_실패_후_정리와_카운터가_실패해도_원래_예외가_남는다(agent, api, switcher, connect, monkeypatch):
    cause = ValueError("계약 위반")
    api.docs[1] = 2
    api.page_errors[(1, 0)] = cause
    api.plan = full_plan(ent(1))
    calls = {"n": 0}
    original = LocalIndexSwitcher.discard_staged_changes

    def discard_second_fails(self):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("정리 고장")
        return original(self)

    monkeypatch.setattr(SpySwitcher, "discard_staged_changes", discard_second_fails)
    monkeypatch.setattr(DeviceSyncAgent, "_increment_fail_count", lambda self: (_ for _ in ()).throw(sqlite3.OperationalError("x")))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.__cause__ is cause and exc.value.counted is True and exc.value.fail_count is None
    assert calls["n"] == 2


def test_실패_정리_순서는_discard_다음_카운터(agent, api, switcher, connect, monkeypatch, events):
    api.docs[1] = 2
    api.page_errors[(1, 0)] = ValueError("x")
    api.plan = full_plan(ent(1))
    original = DeviceSyncAgent._increment_fail_count

    def spy(self):
        events.append("+1")
        return original(self)

    monkeypatch.setattr(DeviceSyncAgent, "_increment_fail_count", spy)
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert events[-2:] == ["discard", "+1"]


def test_연속_3회_실패하면_전체_재동기화로_빠지고_성공하면_0(agent, api, switcher, connect):
    initial(agent, api, 1)
    api.docs[2] = 2
    api.page_errors[(2, 0)] = ValueError("REMOVING 충돌 흉내")
    for i in range(3):
        api.plan = plan(ent(2), version=6)
        with pytest.raises(SyncFailed) as exc:
            agent.sync_database()
        assert exc.value.fail_count == i + 1
        assert api.requests[-1].catalog_damaged is False   # 이번 요청 때 카운터는 i(< 3)
    api.page_errors.clear()
    api.plan = full_plan(ent(1), ent(2), version=6)
    agent.sync_database()
    assert api.requests[-1].catalog_damaged is True
    assert settings(connect)["sync_fail_count"] == "0"


def test_전환_뒤_실패는_정리_카운터를_부르지_않는다(agent, api, switcher, connect, monkeypatch, events):
    initial(agent, api, 1)
    put_setting(connect, sync_fail_count=0)
    called = []
    monkeypatch.setattr(DeviceSyncAgent, "_increment_fail_count", lambda self: called.append(1) or 99)
    api.report_error = ServerUnreachable("끊김")
    api.plan = plan(version=5)
    events.clear()
    original_purge = LocalIndexSwitcher.purge_removed
    state = {"n": 0}

    def purge_fails_after_commit(self):
        state["n"] += 1
        self.events.append("purge")
        if state["n"] == 2:
            raise RuntimeError("전환 뒤 purge 고장")
        return original_purge(self)

    monkeypatch.setattr(SpySwitcher, "purge_removed", purge_fails_after_commit)
    summary = agent.sync_database()
    assert summary.purge_failed is True and summary.reported is False
    assert called == [] and events.count("discard") == 1


# ------------------------------------------------------------ 지연 페이지

def test_페이지는_받은_만큼_offset을_민다(agent, api, switcher):
    api.docs[1] = 5
    api.plan = full_plan(ent(1, 5))
    agent.sync_database()
    assert api.page_calls == [(1, 0, 2), (1, 2, 2), (1, 4, 2)]


def test_chunk_0개_문서는_한_번만_요청(agent, api):
    api.docs[1] = 0
    api.plan = full_plan(ent(1, 0))
    agent.sync_database()
    assert api.page_calls == [(1, 0, 2)]


def test_서버가_limit보다_적게_줘도_받은_만큼_민다(agent, api):
    api.docs[1] = 3
    api.page_override = lambda d, o, lim: ChunkPage(doc_id=d, offset=o, total=3, items=[item(doc_id=d, seq=o)])
    api.plan = full_plan(ent(1, 3))
    agent.sync_database()
    assert [c[1] for c in api.page_calls] == [0, 1, 2]


def test_끝나기_전_빈_페이지면_무한히_돌지_않고_실패(agent, api):
    api.docs[1] = 3
    api.page_override = lambda d, o, lim: ChunkPage(doc_id=d, offset=o, total=3, items=[])
    api.plan = full_plan(ent(1, 3))
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert isinstance(exc.value.__cause__, ValueError) and exc.value.counted is True
    assert len(api.page_calls) == 1


def test_빈_페이지_생성기_단독(agent, api):
    """stage_document가 막기 전에 생성기 자체가 ValueError(이중 방어)."""
    api.page_override = lambda d, o, lim: ChunkPage(doc_id=d, offset=o, total=3, items=[])
    with pytest.raises(ValueError):
        list(agent._pages(ent(1, 3)))


# ------------------------------------------------------------ 규칙

def test_규칙을_전환_전에_버전_파일로_저장한다(agent, api, switcher, connect, rules_dir):
    bundle = RuleBundle(version=4, dictionaries={"synonym": {"펌프": ["pump"]}})
    api.rules[4] = bundle
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    seen = []
    orig_commit = switcher.commit_switch

    def spy_commit(p, **kw):
        seen.append((rules_dir / "4.json").exists())
        return orig_commit(p, **kw)

    switcher.commit_switch = spy_commit
    summary = agent.sync_database()
    assert seen == [True]
    assert json.loads((rules_dir / "4.json").read_text(encoding="utf-8")) == json.loads(bundle.model_dump_json())
    assert summary.rules_version == 4 and settings(connect)["rules_version"] == "4"
    assert [p.name for p in rules_dir.iterdir()] == ["4.json"]


def test_규칙이_없으면_파일을_만들지_않는다(agent, api, rules_dir):
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    summary = agent.sync_database()
    assert summary.rules_version is None and not rules_dir.exists()


def test_규칙_버전이_다르면_전환하지_않고_센다(agent, api, switcher, connect, events):
    api.rules[4] = RuleBundle(version=3, dictionaries={})
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.RULES and exc.value.fail_count == 1
    assert "commit" not in events and rows(connect) == []


def test_규칙_내려받기_연결_끊김은_세지_않는다(agent, api, connect):
    api.rules_error = ServerTimeout("x")
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.RULES and exc.value.counted is False


def test_규칙_폴더를_만들_수_없으면_센다(agent, api, rules_dir):
    rules_dir.write_text("파일", encoding="utf-8")
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.RULES and exc.value.counted is True


def test_저장_실패면_임시_파일이_없고_기존_파일이_그대로(agent, api, rules_dir, monkeypatch):
    rules_dir.mkdir()
    (rules_dir / "4.json").write_text("옛 내용", encoding="utf-8")

    def broken_replace(src, dst):
        raise OSError("replace 실패")

    monkeypatch.setattr(agent_module.os, "replace", broken_replace)
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.stage is SyncStage.RULES
    assert [p.name for p in rules_dir.iterdir()] == ["4.json"]
    assert (rules_dir / "4.json").read_text(encoding="utf-8") == "옛 내용"


def test_같은_버전_파일은_덮어쓴다(agent, api, rules_dir):
    rules_dir.mkdir()
    (rules_dir / "4.json").write_text("옛 내용", encoding="utf-8")
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    agent.sync_database()
    assert json.loads((rules_dir / "4.json").read_text(encoding="utf-8"))["version"] == 4


# ------------------------------------------------------------ 전환 뒤

def test_전환_뒤_purge는_잠금_밖에서_부른다(agent, api, switcher):
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    agent.sync_database()
    assert switcher.lock_state_at_purge == [False, False]


def test_전체_재동기화_뒤_검사가_손상이면_고쳐지지_않은_손상(agent, api, switcher, store):
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    switcher.after_commit = lambda: setattr(store, "count_fail", True)
    summary = agent.sync_database()
    assert summary.integrity_damaged_after is True and summary.reported is True
    assert switcher.catalog_damaged is True


def test_전체_재동기화_뒤_검사_예외도_고쳐지지_않은_손상(agent, api, switcher, monkeypatch):
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    state = {"n": 0}
    original = LocalIndexSwitcher.check_integrity

    def check(self):
        state["n"] += 1
        self.events.append("check")
        if state["n"] == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return original(self)

    monkeypatch.setattr(SpySwitcher, "check_integrity", check)
    summary = agent.sync_database()
    assert summary.integrity_damaged_after is True


def test_일반_동기화_뒤에는_다시_검사하지_않는다(agent, api, switcher, events):
    initial(agent, api, 1)
    events.clear()
    api.plan = plan(version=5)
    summary = agent.sync_database()
    assert events.count("check") == 0 and summary.integrity_damaged_after is None


# ------------------------------------------------------------ 완료 보고

def test_보고_실패는_성공으로_끝나고_다시_보낸다(agent, api):
    api.report_error = ServerUnreachable("끊김")
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    summary = agent.sync_database()
    assert summary.reported is False and agent.has_pending_report
    assert agent.progress().last_error is None
    assert agent.flush_pending_report() is False and agent.has_pending_report
    api.report_error = None
    assert agent.flush_pending_report() is True and not agent.has_pending_report
    assert api.reports == [SyncCompleteRequest(db_version=5, applied_level=1, doc_count=1)]
    assert agent.flush_pending_report() is True and len(api.reports) == 1


def test_다음_동기화의_보고가_미룬_보고를_덮어쓴다(agent, api):
    api.report_error = ServerUnreachable("끊김")
    initial(agent, api, 1, version=5)
    api.report_error = None
    api.plan = plan(version=6)
    summary = agent.sync_database()
    assert summary.reported is True and not agent.has_pending_report
    assert api.reports == [SyncCompleteRequest(db_version=6, applied_level=1, doc_count=1)]


def test_등급_변경(agent, api):
    initial(agent, api, 1)
    api.plan = plan(version=5, level=2)
    summary = agent.sync_database()
    assert summary.level_changed and summary.previous_applied_level == 1 and summary.applied_level == 2
    assert summary.message() == "동기화 완료: 추가 0건, 삭제 0건"


def test_처음_동기화는_등급_변경_안내를_하지_않는다(agent, api):
    assert initial(agent, api, 1).level_changed is False


# ------------------------------------------------------------ 진행률

def test_스테이징_중_진행률(agent, api):
    seen: list[SyncProgress] = []
    api.page_hook = lambda d, o: seen.append(agent.progress())
    api.docs.update({1: 3, 2: 1})
    api.plan = full_plan(ent(1, 3), ent(2, 1))
    agent.sync_database()
    assert [(p.stage, p.docs_done, p.docs_total, p.received_chunks, p.total_chunks) for p in seen] == [
        (SyncStage.STAGING, 0, 2, 0, 4), (SyncStage.STAGING, 0, 2, 2, 4), (SyncStage.STAGING, 1, 2, 3, 4),
    ]
    assert seen[1].fraction == 0.5 and seen[1].full_resync is True
    done = agent.progress()
    assert done.stage is SyncStage.IDLE and done.last_summary is not None and done.last_error is None
    assert done.fraction is None


def test_fraction은_스테이징_전이나_total_0이면_None():
    assert SyncProgress(stage=SyncStage.PLANNING, received_chunks=1, total_chunks=2).fraction is None
    assert SyncProgress(stage=SyncStage.STAGING, total_chunks=0).fraction is None
    assert SyncProgress(stage=SyncStage.STAGING, received_chunks=1, total_chunks=4).fraction == 0.25


def test_실패_뒤_진행률은_IDLE과_오류(agent, api):
    initial(agent, api, 1)
    first = agent.progress().last_summary
    api.plan_error = ServerUnreachable("끊김")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    p = agent.progress()
    assert p.stage is SyncStage.IDLE and p.last_error and "PLANNING" in p.last_error
    assert p.last_summary == first and p.received_chunks == 0


def test_단계별_진행(agent, api, switcher, monkeypatch):
    stages = []
    original = SpySwitcher._maybe_fail

    def record(self, name):
        stages.append((name, agent.progress().stage))
        return original(self, name)

    monkeypatch.setattr(SpySwitcher, "_maybe_fail", record)
    api.docs[1] = 0
    api.plan = full_plan(ent(1, 0))
    agent.sync_database()
    assert stages == [
        ("discard", SyncStage.CLEANUP), ("purge", SyncStage.CLEANUP), ("check", SyncStage.CLEANUP),
        ("name", SyncStage.STAGING), ("stage:1", SyncStage.STAGING), ("commit", SyncStage.SWITCHING),
        ("purge", SyncStage.PURGING), ("check", SyncStage.PURGING),
    ]


# ------------------------------------------------------------ 겹침과 잠금 해제

def test_겹쳐_부르면_RuntimeError(agent, api):
    entered, release = threading.Event(), threading.Event()

    def hook(d, o):
        entered.set()
        release.wait(5)

    api.page_hook = hook
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    errors = []
    t = threading.Thread(target=lambda: errors.append(None) if agent.sync_database() else None)
    t.start()
    try:
        assert entered.wait(5)
        with pytest.raises(RuntimeError):
            agent.sync_database()
        with pytest.raises(RuntimeError):
            agent.flush_pending_report()
    finally:
        release.set()
        t.join(5)
    assert not t.is_alive()


def test_실패_뒤_다시_부를_수_있다(agent, api):
    api.plan_error = ServerUnreachable("끊김")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    api.plan_error = None
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    assert agent.sync_database().reported is True


def test_BaseException_뒤에도_잠금이_풀리고_다음_동기화가_정리한다(agent, api, connect):
    api.docs[1] = 4
    api.page_errors[(1, 2)] = KeyboardInterrupt()
    api.plan = full_plan(ent(1, 4))
    with pytest.raises(KeyboardInterrupt):
        agent.sync_database()
    p = agent.progress()
    assert p.stage is SyncStage.IDLE and "KeyboardInterrupt" in p.last_error
    assert "sync_fail_count" not in settings(connect)
    api.page_errors.clear()
    assert agent.sync_database().reported is True
    assert {(r.doc_id, r.status.value) for r in rows(connect)} == {(1, "ACTIVE")}


def test_잠금을_쥔_채_부르면_purge와_검사가_거절돼도_계획_요청까지_간다(agent, api, switcher, monkeypatch, caplog):
    """워커 스레드 전용 전제를 어겨 index_lock을 쥔 채 부른 경우: purge·check의 IndexLockError는 로그만 남고 진행한다."""
    api.plan_error = ServerUnreachable("끊김")
    with switcher.index_lock.reading():
        with pytest.raises(SyncFailed) as exc:
            agent.sync_database()
    assert exc.value.stage is SyncStage.PLANNING
    assert switcher.catalog_damaged is None
    assert any(isinstance(r.exc_info[1], IndexLockError) for r in caplog.records if r.exc_info)


# ------------------------------------------------------------ 독립 검증(변형 시험)에서 더한 것

def test_sqlite_코드가_없으면_busy_문구로도_가린다():
    assert is_counted_failure(sqlite3.OperationalError("database is busy")) is False


def test_purge가_실패해_남은_REMOVING은_doc_ids에_넣지_않는다(agent, api, switcher, connect):
    """사전 purge가 실패하면 활성 컬렉션에 REMOVING 행이 남은 채 계획을 요청한다. ACTIVE만 보고해야 한다."""
    initial(agent, api, 1, 2)
    put_doc(connect, 3, active(connect), "REMOVING")
    switcher.fail["purge"] = RuntimeError("purge 고장")
    api.plan_error = RuntimeError("요청만 본다")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert sorted(api.requests[-1].doc_ids) == [1, 2]


def test_규칙_파일은_fsync_뒤에_replace한다(agent, api, rules_dir, monkeypatch):
    calls = []
    real_fsync, real_replace = agent_module.os.fsync, agent_module.os.replace
    monkeypatch.setattr(agent_module.os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(agent_module.os, "replace", lambda s, d: (calls.append("replace"), real_replace(s, d))[1])
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    agent.sync_database()
    assert calls == ["fsync", "replace"]


@pytest.mark.parametrize("error", [
    ServerApiError(500, None, "x"), DeviceRejected("정지"), ServerApiError(200, None, "본문"), RuntimeError("x"),
])
def test_보고_실패는_종류와_무관하게_성공으로_끝나고_미룬다(agent, api, error):
    api.report_error = error
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    summary = agent.sync_database()
    assert summary.reported is False and agent.has_pending_report
    assert agent.progress().last_error is None and agent.progress().last_summary == summary


def test_진행_중에도_이전_실패_문구를_유지한다(agent, api):
    api.plan_error = ServerUnreachable("끊김")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    previous = agent.progress().last_error
    assert previous
    seen = []
    api.plan_error = None
    api.page_hook = lambda d, o: seen.append(agent.progress().last_error)
    api.docs[1] = 2
    api.plan = full_plan(ent(1))
    agent.sync_database()
    assert seen == [previous] and agent.progress().last_error is None


def test_계획_요청과_규칙_내려받기_중_단계(agent, api, monkeypatch):
    stages = {}
    original_plan, original_rules = api.request_sync_plan, api.download_rule_bundle
    monkeypatch.setattr(api, "request_sync_plan",
                        lambda r: (stages.setdefault("plan", agent.progress().stage), original_plan(r))[1])
    monkeypatch.setattr(api, "download_rule_bundle",
                        lambda v: (stages.setdefault("rules", agent.progress().stage), original_rules(v))[1])
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    agent.sync_database()
    assert stages == {"plan": SyncStage.PLANNING, "rules": SyncStage.RULES}


def test_계획_요청은_읽기_트랜잭션_카운터는_BEGIN_IMMEDIATE(connect, switcher, api, rules_dir):
    """같은 시점 읽기(설정·doc_ids)와 읽고 쓰기(+1)의 트랜잭션 시작을 SQL 기록으로 확인한다."""
    sessions: list[list[str]] = []

    @contextmanager
    def traced():
        with connect() as conn:
            sql: list[str] = []
            sessions.append(sql)
            conn.set_trace_callback(sql.append)
            yield conn

    agent = DeviceSyncAgent(traced, switcher, api, embedding_model_id=MODEL_ID, rules_dir=rules_dir, page_size=2)
    put_setting(connect, active_collection="chunks_1_20261101T000000000Z", db_version=1, applied_level=1)
    api.docs[1] = 2
    api.page_errors[(1, 0)] = ValueError("x")
    api.plan = plan(ent(1), version=2)
    with pytest.raises(SyncFailed) as exc:
        agent.sync_database()
    assert exc.value.fail_count == 1
    plan_sql, count_sql = sessions
    assert plan_sql[0] == "BEGIN" and any("device_settings" in s for s in plan_sql[1:])
    assert any("local_documents" in s for s in plan_sql[1:])
    assert count_sql[0] == "BEGIN IMMEDIATE" and any("INSERT" in s for s in count_sql)


# ------------------------------------------------------------ 검증 뒤 수정(L1·L2)

def test_전환_뒤_끊겨도_미룬_보고는_이번_값으로_바뀐다(agent, api, switcher):
    """이전 보고(db5)가 미뤄진 채 다음 동기화가 db6으로 전환한 뒤 KeyboardInterrupt로 끊기면, 남는 보고는 db6이다."""
    api.report_error = ServerUnreachable("끊김")
    initial(agent, api, 1, version=5)
    assert agent.has_pending_report
    api.report_error = None
    # 전환이 돌아온 뒤 8단계 purge에서 끊긴다(commit_switch 안에서 끊으면 전환 뒤 줄까지 가지 않는다)
    switcher.after_commit = lambda: switcher.fail.__setitem__("purge", KeyboardInterrupt())
    api.plan = plan(version=6, level=2)
    with pytest.raises(KeyboardInterrupt):
        agent.sync_database()
    assert agent.flush_pending_report() is True
    assert api.reports == [SyncCompleteRequest(db_version=6, applied_level=2, doc_count=1)]


def test_전환_전에_실패하면_미룬_보고는_그대로(agent, api):
    api.report_error = ServerUnreachable("끊김")
    initial(agent, api, 1, version=5)
    api.report_error = None
    api.plan_error = ServerUnreachable("끊김")
    with pytest.raises(SyncFailed):
        agent.sync_database()
    assert agent.flush_pending_report() is True
    assert api.reports == [SyncCompleteRequest(db_version=5, applied_level=1, doc_count=1)]


def test_남은_규칙_임시_파일을_지운다(agent, api, rules_dir):
    rules_dir.mkdir()
    (rules_dir / ".3.abc.tmp").write_text("죽은 쓰기", encoding="utf-8")
    (rules_dir / "3.json").write_text("{}", encoding="utf-8")
    api.docs[1] = 2
    api.plan = full_plan(ent(1), rules=4)
    agent.sync_database()
    assert sorted(p.name for p in rules_dir.iterdir()) == ["3.json", "4.json"]
