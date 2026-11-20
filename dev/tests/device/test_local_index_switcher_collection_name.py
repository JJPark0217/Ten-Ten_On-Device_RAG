"""LocalIndexSwitcher.new_collection_name(D-32) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore를 쓴다.

충돌 테스트는 모두 now를 잔여 이름의 시각과 같게 고정한다(실제 시계를 쓰면 확인을 빼도 이름이 우연히 달라 통과한다)."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone, tzinfo

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.device.sync.local_index_switcher import (
    COLLECTION_PREFIX,
    LocalIndexSwitcher,
    _format_collection_name,
)
from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry, SyncPlan

from .test_local_index_switcher_discard import OLD, SpyStore, put_chunks, put_setting, rows, state
from .test_local_index_switcher_purge import active_setup, doc_with_chunks, ent2, put_doc, stage
from .test_local_index_switcher_stage import item, page

UTC = timezone.utc
KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 11, 12, 6, 30, 12, 123000, tzinfo=UTC)
NAME_RE = re.compile(r"^chunks_\d+_\d{8}T\d{9}Z$")


def name_at(k: int, version: int = 5, base: datetime = T0) -> str:
    """base + k ms의 이름(테스트 기대값)."""
    return _format_collection_name(version, base + timedelta(milliseconds=k))


class CallSpyStore(SpyStore):
    """SpyStore + list_collections 호출 횟수와 순서 기록."""

    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__()
        self.list_calls = 0
        self.events = events if events is not None else []

    def list_collections(self):
        self.list_calls += 1
        self.events.append("list")
        return super().list_collections()


@pytest.fixture
def store() -> CallSpyStore:
    return CallSpyStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    return LocalIndexSwitcher(connect, vector_store=store)


def counting(connect, events: list[str]):
    def _connect():
        events.append("connect")
        return connect()
    return _connect


def all_settings(connect) -> dict[str, str]:
    with connect() as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM device_settings")}


# ------------------------------------------------------------ 형식

def test_형식은_접두어_목표_버전_UTC_밀리초다(switcher):
    name = switcher.new_collection_name(57, now=T0)
    assert name == "chunks_57_20261112T063012123Z"
    assert NAME_RE.match(name) and name.startswith(COLLECTION_PREFIX)


@pytest.mark.parametrize("version", [0, 1, 57, 12345678901234567890])
def test_버전_자리는_인자_그대로다(switcher, version):
    name = switcher.new_collection_name(version, now=T0)
    assert NAME_RE.match(name)
    assert name == f"chunks_{version}_20261112T063012123Z"


def test_설정의_db_version이_아니라_인자를_쓴다(switcher, connect):
    put_setting(connect, db_version=3)
    assert switcher.new_collection_name(9, now=T0).startswith("chunks_9_")


def test_시간대가_다른_now도_같은_UTC_문자열이다(switcher):
    kst = T0.astimezone(KST)
    assert kst.hour == 15
    assert switcher.new_collection_name(5, now=kst) == switcher.new_collection_name(5, now=T0)


def test_날짜가_바뀌는_시간대도_UTC_날짜를_쓴다(switcher):
    now = datetime(2026, 1, 1, 8, 0, 0, tzinfo=KST)   # UTC로는 전날 23시
    assert switcher.new_collection_name(1, now=now) == "chunks_1_20251231T230000000Z"


def test_밀리초_아래는_반올림하지_않고_버린다(switcher):
    now = datetime(2026, 11, 12, 6, 30, 12, 123999, tzinfo=UTC)
    assert switcher.new_collection_name(5, now=now) == "chunks_5_20261112T063012123Z"
    now = datetime(2026, 11, 12, 6, 30, 12, 999999, tzinfo=UTC)
    assert switcher.new_collection_name(5, now=now) == "chunks_5_20261112T063012999Z"


def test_순수_함수는_연도와_각_자리를_0으로_채운다():
    t = datetime(999, 1, 2, 3, 4, 5, 6789, tzinfo=UTC)
    assert _format_collection_name(1, t) == "chunks_1_09990102T030405006Z"


def test_기본_now는_호출_전후_UTC_사이다(switcher):
    before = datetime.now(UTC)
    name = switcher.new_collection_name(5)
    after = datetime.now(UTC)
    m = re.match(r"^chunks_5_(\d{8}T\d{6})(\d{3})Z$", name)
    assert m
    t = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=UTC) + timedelta(milliseconds=int(m.group(2)))
    assert before.replace(microsecond=before.microsecond // 1000 * 1000) <= t <= after


def test_63자는_되고_64자는_ValueError이며_DB와_Vector_DB를_건드리지_않는다(connect):
    ok = 10 ** 35   # 36자리 → 7 + 36 + 1 + 19 = 63자
    events: list[str] = []
    store = CallSpyStore(events)
    s = LocalIndexSwitcher(counting(connect, events), vector_store=store)
    assert len(s.new_collection_name(ok, now=T0)) == 63
    events.clear()
    with pytest.raises(ValueError, match="63자"):
        s.new_collection_name(ok * 10, now=T0)
    assert events == []


def test_만든_이름은_commit_switch의_이름_검사를_통과한다(switcher, connect):
    name = switcher.new_collection_name(4, now=T0)
    result = switcher.commit_switch(
        SyncPlan(target_db_version=4, full_resync=True, applied_level=1, add=[], remove=[]), new_collection=name,
    )
    assert result.collection == name and result.db_version == 4


# ------------------------------------------------------------ 입력 검사(DB·Vector DB를 건드리기 전)

def _untouched_switcher(connect, vector_store=True):
    events: list[str] = []
    store = CallSpyStore(events)
    s = LocalIndexSwitcher(counting(connect, events), vector_store=store if vector_store else None)
    return s, events


@pytest.mark.parametrize("bad", [True, False, -1, 1.0, "5", None])
def test_db_version이_0_이상_정수가_아니면_ValueError(connect, bad):
    s, events = _untouched_switcher(connect)
    with pytest.raises(ValueError, match="db_version"):
        s.new_collection_name(bad, now=T0)
    assert events == []


@pytest.mark.parametrize("bad", ["2026-11-12T06:30:12+00:00", date(2026, 11, 12), 1762929012, 1.5])
def test_now가_datetime이_아니면_TypeError(connect, bad):
    s, events = _untouched_switcher(connect)
    with pytest.raises(TypeError, match="now"):
        s.new_collection_name(5, now=bad)
    assert events == []


def test_시간대_없는_now는_ValueError(connect):
    s, events = _untouched_switcher(connect)
    with pytest.raises(ValueError, match="시간대"):
        s.new_collection_name(5, now=datetime(2026, 11, 12, 6, 30, 12))
    assert events == []


class _NoOffset(tzinfo):
    """tzinfo는 있지만 utcoffset이 None인 시간대. 파이썬 정의상 naive다(astimezone은 로컬 시각으로 본다)."""

    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return None


def test_tzinfo가_있어도_utcoffset이_None이면_naive로_보고_ValueError(connect):
    s, events = _untouched_switcher(connect)
    now = datetime(2026, 11, 12, 6, 30, 12, tzinfo=_NoOffset())
    assert now.tzinfo is not None and now.utcoffset() is None
    with pytest.raises(ValueError, match="시간대"):
        s.new_collection_name(5, now=now)
    assert events == []


def test_기본_now는_datetime_now에_UTC를_넘겨_얻는다(switcher, monkeypatch):
    """naive datetime.now()를 astimezone으로 바꾸는 방식은 서머타임이 끝나는 겹친 시간대에 1시간 어긋난다.
    시간대가 없는 기계(KST)에서는 결과로 구분되지 않으므로 받은 tz를 직접 확인한다."""
    import ondevice_rag.device.sync.local_index_switcher as mod

    seen: list[object] = []

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            seen.append(tz)
            if tz is None:
                return datetime(2026, 11, 12, 15, 30, 12, 123000)   # naive(로컬 시각처럼)
            return T0.astimezone(tz)

    monkeypatch.setattr(mod, "datetime", FakeDatetime)
    assert switcher.new_collection_name(5) == "chunks_5_20261112T063012123Z"
    assert seen == [UTC]


def test_vector_store_없으면_RuntimeError(connect):
    s, events = _untouched_switcher(connect, vector_store=False)
    with pytest.raises(RuntimeError, match="vector_store"):
        s.new_collection_name(5, now=T0)
    assert events == []


# ------------------------------------------------------------ 충돌 회피: 출처별 단독

def occupy(connect, store, source: str, name: str, doc_id: int = 9) -> None:
    """name을 한 출처에만 남긴다."""
    if source == "chroma":
        put_chunks(store, doc_id, 1, name)            # 행 없이 남은 컬렉션(drop 실패)
    elif source == "receiving":
        put_doc(connect, doc_id, name, "STAGED")      # 수신 중 행만, 컬렉션은 아직 없음
    elif source == "staged":
        put_doc(connect, doc_id, name, "STAGED", staged_at="2026-11-12T00:00:00+09:00")
    elif source in ("active", "removing"):
        put_doc(connect, doc_id, name, source.upper())   # 비활성 컬렉션의 행, Vector DB에는 없음
    elif source == "setting":
        put_setting(connect, active_collection=name)  # 문서 0개 활성 컬렉션: 행도 Vector DB도 없음
    else:
        raise AssertionError(source)


SOURCES = ["chroma", "receiving", "staged", "active", "removing", "setting"]


@pytest.mark.parametrize("source", SOURCES)
def test_한_출처에만_있는_이름은_피해_1ms_뒤_이름을_돌려준다(switcher, connect, store, source):
    occupy(connect, store, source, name_at(0))
    if source != "chroma":
        assert name_at(0) not in store.list_collections()
    if source != "setting":
        assert all_settings(connect).get("active_collection") is None
    assert switcher.new_collection_name(5, now=T0) == name_at(1)


def test_버전이_다른_같은_시각_이름은_충돌이_아니다(switcher, connect, store):
    occupy(connect, store, "chroma", name_at(0, version=4))
    occupy(connect, store, "receiving", name_at(0, version=6))
    assert switcher.new_collection_name(5, now=T0) == name_at(0)


def test_비어_있으면_now_그대로의_이름이다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    assert switcher.new_collection_name(5, now=T0) == name_at(0)


def test_연속_3개가_차_있으면_3ms_뒤_이름이다(switcher, connect, store):
    occupy(connect, store, "chroma", name_at(0))
    occupy(connect, store, "receiving", name_at(1))
    occupy(connect, store, "setting", name_at(2))
    occupy(connect, store, "chroma", name_at(4))   # 건너뛴 자리 뒤에 있는 것은 상관없다
    assert switcher.new_collection_name(5, now=T0) == name_at(3)


def _fill(connect, store, ks) -> None:
    for k in ks:
        if k % 2:
            put_chunks(store, 9, 1, name_at(k))
        else:
            put_doc(connect, 9, name_at(k), "REMOVING")


def test_0부터_98까지_차_있으면_99ms_뒤_이름이다(switcher, connect, store):
    _fill(connect, store, range(99))
    assert switcher.new_collection_name(5, now=T0) == name_at(99)


def test_100개가_모두_차_있으면_101번째가_비어도_RuntimeError(switcher, connect, store):
    _fill(connect, store, range(100))
    assert name_at(100) not in store.list_collections()
    with pytest.raises(RuntimeError, match="100개"):
        switcher.new_collection_name(5, now=T0)


def test_목록과_스냅샷은_충돌이_많아도_각_한_번만_읽고_목록을_먼저_읽는다(connect):
    events: list[str] = []
    store = CallSpyStore(events)
    _fill(connect, store, range(50))
    s = LocalIndexSwitcher(counting(connect, events), vector_store=store)
    assert s.new_collection_name(5, now=T0) == name_at(50)
    assert events == ["list", "connect"]


def test_활성_컬렉션과_행은_한_연결_한_읽기_트랜잭션에서_읽는다(connect, store):
    seen: list[tuple[str, int, bool]] = []

    class SpySettings(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            seen.append(("settings", id(conn), conn.in_transaction))
            return super().get_many(conn, keys)

    class SpyCatalog(LocalCatalogRepository):
        def list_docs(self, conn, collection=None, status=None):
            seen.append(("rows", id(conn), conn.in_transaction))
            return super().list_docs(conn, collection, status)

    occupy(connect, store, "setting", name_at(0))
    s = LocalIndexSwitcher(connect, catalog=SpyCatalog(), settings=SpySettings(), vector_store=store)
    assert s.new_collection_name(5, now=T0) == name_at(1)
    assert [x[0] for x in seen] == ["settings", "rows"]
    assert seen[0][1] == seen[1][1] and seen[0][2] is True and seen[1][2] is True


# ------------------------------------------------------------ 부수효과·잠금

def test_아무것도_바꾸지_않고_같은_now면_같은_결과다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    occupy(connect, store, "receiving", name_at(0))
    before = (state(connect, store), all_settings(connect))
    first = switcher.new_collection_name(5, now=T0)
    assert switcher.new_collection_name(5, now=T0) == first == name_at(1)
    assert (state(connect, store), all_settings(connect)) == before
    assert name_at(1) not in store.list_collections()
    assert store.deleted == [] and store.dropped == []


class CountingLock(IndexLock):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def reading(self, **kwargs):
        self.calls.append("reading")
        return super().reading(**kwargs)

    def writing(self, timeout=None):
        self.calls.append("writing")
        return super().writing(timeout)

    def ensure_not_held(self):
        self.calls.append("ensure_not_held")
        return super().ensure_not_held()


def test_잠금을_잡지_않고_읽기_쓰기_잠금_안에서도_부를_수_있다(connect, store):
    lock = CountingLock()
    s = LocalIndexSwitcher(connect, index_lock=lock, vector_store=store)
    assert s.new_collection_name(5, now=T0) == name_at(0)
    assert lock.calls == []
    with lock.reading():
        assert s.new_collection_name(5, now=T0) == name_at(0)
    with lock.writing():
        assert s.new_collection_name(5, now=T0) == name_at(0)
    assert lock.calls == ["reading", "writing"]   # 테스트가 잡은 것뿐


def test_Vector_DB_목록을_읽는_동안_SQLite_트랜잭션을_잡고_있지_않다(connect, db_path):
    blocked: list[str] = []

    class ProbeStore(CallSpyStore):
        def list_collections(self):
            other = sqlite3.connect(str(db_path), timeout=0, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("INSERT INTO device_settings (key, value) VALUES ('probe', '1')")
                other.execute("DELETE FROM device_settings WHERE key = 'probe'")
                other.execute("COMMIT")
            except sqlite3.OperationalError:
                blocked.append("list_collections")
            finally:
                other.close()
            return super().list_collections()

    probe = ProbeStore()
    assert LocalIndexSwitcher(connect, vector_store=probe).new_collection_name(5, now=T0) == name_at(0)
    assert probe.list_calls == 1 and blocked == []


def test_목록을_읽지_못하면_DB를_열지_않고_예외를_올린다(connect):
    events: list[str] = []
    store = CallSpyStore(events)
    store.fail_list = True
    s = LocalIndexSwitcher(counting(connect, events), vector_store=store)
    with pytest.raises(RuntimeError, match="list 실패"):
        s.new_collection_name(5, now=T0)
    assert "connect" not in events


# ------------------------------------------------------------ 통합: 전체 재동기화 경로

def full_plan(version, *docs) -> SyncPlan:
    return SyncPlan(target_db_version=version, full_resync=True, applied_level=1, add=list(docs), remove=[])


def full_resync(switcher, version, doc_ids, now=T0) -> str:
    name = switcher.new_collection_name(version, now=now)
    for d in doc_ids:
        stage(switcher, d, name)
    switcher.commit_switch(full_plan(version, *(ent2(d) for d in doc_ids)), new_collection=name)
    return name


def test_통합_처음_동기화는_새_이름으로_받고_활성이_된다(switcher, connect, store):
    name = full_resync(switcher, 7, [1, 2])
    assert name == name_at(0, version=7)
    assert all_settings(connect)["active_collection"] == name
    scope = switcher.current_scope(1)
    assert (scope.collection, scope.doc_ids, scope.db_version) == (name, {1, 2}, 7)
    assert switcher.check_integrity() is False


def test_통합_기존_활성에서_전체_재동기화하면_purge가_이전_컬렉션을_지운다(switcher, connect, store):
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    name = full_resync(switcher, 9, [1, 2])
    store.reset_calls()
    switcher.purge_removed()
    assert store.dropped == [OLD]
    assert store.list_collections() == [name]
    assert rows(connect) == [(1, name, "ACTIVE"), (2, name, "ACTIVE")]
    assert switcher.check_integrity() is False


def test_통합_같은_목표_버전으로_연달아_전체_재동기화해도_이름이_겹치지_않는다(switcher, connect, store):
    """무결성 오류로 같은 target 버전의 전체 재동기화가 반복되는 경우. now를 같게 고정한다."""
    first = full_resync(switcher, 5, [1, 2])
    second = full_resync(switcher, 5, [1, 2])
    assert (first, second) == (name_at(0), name_at(1))
    switcher.purge_removed()
    assert store.list_collections() == [second]
    assert rows(connect) == [(1, second, "ACTIVE"), (2, second, "ACTIVE")]
    assert switcher.check_integrity() is False


def test_통합_purge의_drop이_실패해_남은_컬렉션_이름도_피한다(switcher, connect, store):
    first = full_resync(switcher, 5, [1])
    second = full_resync(switcher, 5, [1])
    store.fail_drop = True
    with pytest.raises(RuntimeError, match="drop 실패"):
        switcher.purge_removed()
    store.fail_drop = False
    # first는 행도 활성도 아니고 Vector DB 목록에만 남았다
    assert first in store.list_collections() and all(r[1] == second for r in rows(connect))
    assert switcher.new_collection_name(5, now=T0) == name_at(2)


@pytest.mark.parametrize("fail", ["list", "drop"])
def test_통합_스테이징_실패_뒤_discard도_실패하면_잔여와_다른_이름을_낸다(switcher, connect, store, fail):
    """list: discard가 아무것도 못 지워 행과 컬렉션이 남는다. drop: 행은 지웠지만 컬렉션이 남는다."""
    active_setup(connect)
    doc_with_chunks(connect, store, 1, OLD, "ACTIVE", 2)
    first = switcher.new_collection_name(5, now=T0)
    stage(switcher, 1, first)
    with pytest.raises(ValueError):
        switcher.stage_document(ent2(2), [page([item(doc_id=2, seq=0)], doc_id=2, total=2)], collection=first)
    setattr(store, f"fail_{fail}", True)
    with pytest.raises(RuntimeError, match=f"{fail} 실패"):
        switcher.discard_staged_changes()
    setattr(store, f"fail_{fail}", False)
    assert first in store.list_collections()
    assert (any(r[1] == first for r in rows(connect))) is (fail == "list")
    second = switcher.new_collection_name(5, now=T0)
    assert second == name_at(1)
    # 다음 시도: discard가 잔여를 지우고 새 이름으로 끝까지 간다
    switcher.discard_staged_changes()
    stage(switcher, 1, second)
    stage(switcher, 2, second)
    switcher.commit_switch(full_plan(5, ent2(1), ent2(2)), new_collection=second)
    switcher.purge_removed()
    assert store.list_collections() == [second]
    assert switcher.check_integrity() is False


def test_통합_chunk_0개_문서만_받고_중단된_잔여_행의_이름도_피한다(switcher, connect, store):
    """chunk 0개 문서는 행만 생기고 Vector DB 컬렉션은 생기지 않는다. discard가 실패하면 행에만 이름이 남는다."""
    first = switcher.new_collection_name(5, now=T0)
    switcher.stage_document(
        SyncDocEntry(doc_id=1, doc_name="매뉴얼", version="2", access_level=1, chunk_count=0), [], collection=first,
    )
    with pytest.raises(ValueError, match="페이지"):   # 첫 add 전에 실패(컬렉션이 생기지 않는다)
        switcher.stage_document(ent2(2), [page([item(doc_id=3, seq=0)], doc_id=3, total=2)], collection=first)
    store.fail_list = True
    with pytest.raises(RuntimeError, match="list 실패"):
        switcher.discard_staged_changes()
    store.fail_list = False
    assert first not in store.list_collections()
    assert rows(connect) == [(1, first, "STAGED")]
    assert switcher.new_collection_name(5, now=T0) == name_at(1)


def test_통합_문서_0개_전체_재동기화_뒤_같은_now로_다시_불러도_다른_이름이다(switcher, connect, store):
    first = full_resync(switcher, 5, [])
    assert all_settings(connect)["active_collection"] == first
    assert first not in store.list_collections() and rows(connect) == []
    second = switcher.new_collection_name(5, now=T0)
    assert second == name_at(1)
    switcher.commit_switch(full_plan(5), new_collection=second)
    assert all_settings(connect)["active_collection"] == second
