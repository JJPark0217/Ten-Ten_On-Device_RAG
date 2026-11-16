"""SyncPlanner.plan_for 시험(S-33). 실제 schema.sql을 쓴다. 설계: docs/S-33_plan_for_구현_설계.md."""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import RuleRef, SyncDocEntry, SyncPlan, SyncPlanRequest
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered, DeviceRegistryService
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity, DeviceSuspended
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync import sync_planner as module
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger
from ondevice_rag.server.sync.sync_planner import SyncPlanner, SyncPlanUnavailable

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
MODEL = "multilingual-e5-small"
LOGGER = "ondevice_rag.server.sync.sync_planner"


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


@pytest.fixture
def planner(conn) -> SyncPlanner:
    return SyncPlanner(conn)


@pytest.fixture
def registry(conn) -> DeviceRegistryService:
    return DeviceRegistryService(conn, admin_verifier=OkVerifier())


def _set(conn, key, value) -> None:
    ServerSettingsRepository(conn).set(key, value)
    conn.commit()


@pytest.fixture(autouse=True)
def _model_setting(conn):
    _set(conn, "embedding_model_id", MODEL)


def _active(registry, level=2, did=DID) -> None:
    registry.request_registration(did, "단말", SECRET)
    registry.approve(did, "승인", level, "pw")
    registry.issue_credential(did, SECRET)


def _doc(conn, level=1, name=None, version="1", status="REGISTERED", chunks=3, bump=True) -> int:
    """문서 한 건을 넣는다. REGISTERED면 등록 커밋처럼 DOC_ADDED bump를 같은 커밋에 한다."""
    n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    cur = conn.execute(
        """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash, uploaded_at)
           VALUES (?, ?, ?, ?, ?, 'p', 'h', '2026-01-01T00:00:00')""",
        (name or f"문서{n}", version, level, status, chunks),
    )
    doc_id = cur.lastrowid
    if status == "REGISTERED" and bump:
        DbVersionLedger.bump(conn, "DOC_ADDED", doc_id=doc_id)
    conn.commit()
    return doc_id


def _ident(did=DID) -> DeviceIdentity:
    return DeviceIdentity(did, DeviceStatus.ACTIVE, 2, None, False, 0)


def _req(doc_ids=(), db_version=0, applied=2, rules=None, model=MODEL, damaged=False) -> SyncPlanRequest:
    return SyncPlanRequest(db_version=db_version, doc_ids=list(doc_ids), applied_level=applied,
                           rules_version=rules, embedding_model_id=model, catalog_damaged=damaged)


def _plan(planner, req, ident=None) -> SyncPlan:
    return planner.plan_for(ident or _ident(), req)


def _ids(entries) -> list[int]:
    return [e.doc_id for e in entries]


def _version(conn) -> int:
    return DbVersionLedger.current_version(conn)


# ---- 1. 정상 증분 ----
def test_incremental_adds_missing_docs_in_doc_id_order(planner, registry, conn):
    _active(registry, 2)
    a = _doc(conn, name="Z문서")      # doc_name 순과 doc_id 순이 다르게
    b = _doc(conn, name="A문서")
    c = _doc(conn, name="M문서")
    plan = _plan(planner, _req([a], db_version=1))
    assert plan == SyncPlan(
        target_db_version=3, full_resync=False, applied_level=2,
        add=[SyncDocEntry(doc_id=b, doc_name="A문서", version="1", access_level=1, chunk_count=3),
             SyncDocEntry(doc_id=c, doc_name="M문서", version="1", access_level=1, chunk_count=3)],
        remove=[], rules=None,
    )


def test_incremental_remove_is_sorted(planner, registry, conn):
    _active(registry, 2)
    keep = _doc(conn)
    plan = _plan(planner, _req([99, keep, 7], db_version=1))
    assert plan.remove == [7, 99]
    assert plan.add == [] and plan.full_resync is False


# ---- 2. 상태별 문서 ----
def test_deleting_and_processing_docs_are_not_targets(planner, registry, conn):
    _active(registry, 2)
    ok = _doc(conn)
    deleting = _doc(conn, status="DELETING")
    processing = _doc(conn, status="PROCESSING")
    plan = _plan(planner, _req([ok, deleting], db_version=1))
    assert plan.add == [] and plan.remove == [deleting]
    assert processing not in _ids(plan.add)


# ---- 3. 하향·상향 ----
def test_downgrade_removes_docs_above_level(planner, registry, conn):
    _active(registry, 2)
    l1, l2, l3 = _doc(conn, level=1), _doc(conn, level=2), _doc(conn, level=3)
    plan = _plan(planner, _req([l1, l2, l3], db_version=3, applied=3))
    assert plan.remove == [l3] and plan.add == []
    assert plan.applied_level == 2


def test_upgrade_adds_docs_up_to_new_level(planner, registry, conn):
    _active(registry, 3)
    l1, l2, l3 = _doc(conn, level=1), _doc(conn, level=2), _doc(conn, level=3)
    plan = _plan(planner, _req([l1], db_version=3, applied=1), _ident())
    assert _ids(plan.add) == [l2, l3] and plan.applied_level == 3


# ---- 4. 보고값이 아니라 현재 등급(재조회) ----
def test_plan_level_comes_from_record_not_report_or_identity(planner, registry, conn):
    _active(registry, 1)
    _doc(conn, level=1)
    stale = DeviceIdentity(DID, DeviceStatus.ACTIVE, 3, 3, False, 0)   # 인증 시점의 옛 등급
    plan = _plan(planner, _req([5], db_version=1, applied=3), stale)
    assert plan.applied_level == 1
    assert all(e.access_level <= 1 for e in plan.add)


def test_level_change_after_auth_is_respected(planner, registry, conn):
    _active(registry, 3)
    l3 = _doc(conn, level=3)
    keep = _doc(conn, level=1)
    registry.change_access_level(DID, 1, "pw")
    plan = _plan(planner, _req([keep, l3], db_version=2, applied=3))
    assert plan.applied_level == 1 and plan.remove == [l3]


# ---- 5. 임베딩 모델 ----
def test_same_model_is_not_full_resync(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    assert _plan(planner, _req([d], db_version=1)).full_resync is False


@pytest.mark.parametrize("model", ["multilingual-e5-base", "Multilingual-E5-Small", MODEL + " ", ""])
def test_different_model_string_is_full_resync(planner, registry, conn, model):
    _active(registry)
    d = _doc(conn)
    plan = _plan(planner, _req([d], db_version=1, model=model))
    assert plan.full_resync is True


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_server_model_raises_and_changes_nothing(planner, registry, conn, value):
    _active(registry)
    d = _doc(conn)
    if value is None:
        conn.execute("DELETE FROM server_settings WHERE key='embedding_model_id'")
    else:
        conn.execute("UPDATE server_settings SET value=? WHERE key='embedding_model_id'", (value,))
    conn.commit()
    before = conn.total_changes
    with pytest.raises(SyncPlanUnavailable):
        _plan(planner, _req([d], db_version=1))
    assert conn.total_changes == before and not conn.in_transaction


# ---- 6. 전체 재동기화 조건 ----
@pytest.mark.parametrize("kwargs", [
    {"damaged": True},
    {"doc_ids": ()},
    {"db_version": 99},     # 서버(1)보다 큼
    {"db_version": -1},
    {"applied": None},
])
def test_full_resync_conditions(planner, registry, conn, kwargs):
    _active(registry)
    d = _doc(conn)
    base = {"doc_ids": [d], "db_version": 1, "applied": 2}
    base.update(kwargs)
    plan = _plan(planner, _req(**base))
    assert plan.full_resync is True
    assert _ids(plan.add) == [d] and plan.remove == []


def test_older_device_version_with_same_docs_is_empty_plan(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    _doc(conn, status="PROCESSING")
    DbVersionLedger.bump(conn, "RULES_UPDATED")
    conn.commit()
    plan = _plan(planner, _req([d], db_version=1))
    assert plan.full_resync is False and plan.add == [] and plan.remove == []
    assert plan.target_db_version == 2   # DOC_ADDED 1 + RULES_UPDATED 1 (PROCESSING 문서는 bump 없음)


def test_equal_device_version_is_not_full(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    assert _plan(planner, _req([d], db_version=1)).full_resync is False


# ---- 7. full 계약 ----
def test_full_resync_contract(planner, registry, conn):
    _active(registry, 2)
    docs = [_doc(conn, level=lv) for lv in (1, 2, 3, 2, 1)]
    plan = _plan(planner, _req([docs[0], 500, 600], db_version=5, model="다른모델"))
    assert plan.full_resync and plan.remove == []
    assert _ids(plan.add) == [docs[0], docs[1], docs[3], docs[4]]
    assert all(e.access_level <= plan.applied_level for e in plan.add)


def test_zero_target_docs_full_resync_repeats_but_is_valid(planner, registry, conn):
    _active(registry, 1)
    _doc(conn, level=3)
    plan = _plan(planner, _req([], db_version=1))
    assert plan.full_resync and plan.add == [] and plan.remove == []
    assert plan.target_db_version == 1 and plan.applied_level == 1


# ---- 8. 규칙 ----
@pytest.mark.parametrize("server,device,expected", [
    ("6", 5, 6), ("6", None, 6), ("6", 6, None), ("6", 7, 6),
    (None, 5, None), ("abc", 5, None), ("0", 5, None), ("-1", 5, None), ("", 5, None),
    # S-32: RuleBundleService와 같은 해석(parse_rules_version). 정규형 ASCII 정수만 규칙 버전이다
    (" 3", 5, None), ("+3", 5, None), ("3_0", 5, None), ("007", 5, None), ("３", 5, None), ("3 ", 5, None),
    ("1" * 4301, 5, None), (str(2**63), 5, None), (str(2**63 - 1), 5, 2**63 - 1), ("1", None, 1),
])
def test_rules_ref(planner, registry, conn, server, device, expected):
    _active(registry)
    d = _doc(conn)
    if server is not None:
        _set(conn, "rules_version", server)
    plan = _plan(planner, _req([d], db_version=1, rules=device))
    assert plan.rules == (None if expected is None else RuleRef(version=expected))


@pytest.mark.parametrize("server", [" 3", "abc", "0", "007", "1" * 4301])
def test_broken_rules_version_logs_debug_not_warning(planner, registry, conn, caplog, server):
    # 계획은 단말기 수 x 주기만큼 불리므로 깨진 값 때문에 경고가 쌓이면 안 된다(경고는 publish·current_version이 낸다)
    _active(registry)
    d = _doc(conn)
    _set(conn, "rules_version", server)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for _ in range(3):
            assert _plan(planner, _req([d], db_version=1)).rules is None
    records = [r for r in caplog.records if "rules_version" in r.getMessage()]
    assert records and all(r.levelno == logging.DEBUG for r in records)


def test_rules_condition_same_in_full_resync(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    _set(conn, "rules_version", "6")
    assert _plan(planner, _req([d], db_version=1, rules=6, damaged=True)).rules is None
    assert _plan(planner, _req([d], db_version=1, rules=5, damaged=True)).rules == RuleRef(version=6)


# ---- 9. S-26/S-29 계약 ----
def test_plan_turns_off_sync_required_after_completion(planner, registry, conn):
    _active(registry, 2)
    d = _doc(conn)
    plan = _plan(planner, _req([], db_version=0, applied=None))
    registry.record_sync_complete(DID, db_version=plan.target_db_version, applied_level=plan.applied_level)
    from ondevice_rag.ragcore.domain.api_schemas import HeartbeatQuery
    ident = _ident()
    reply = registry.record_heartbeat(ident, HeartbeatQuery(db_version=plan.target_db_version,
                                                           applied_level=plan.applied_level))
    assert reply.sync_required is False
    _doc(conn)
    reply = registry.record_heartbeat(ident, HeartbeatQuery(db_version=plan.target_db_version,
                                                           applied_level=plan.applied_level))
    assert reply.sync_required is True
    assert d in _ids(plan.add)


# ---- 10. 잘못된 version ----
def test_malformed_version_doc_is_excluded_with_error_log(planner, registry, conn, caplog):
    _active(registry)
    good = _doc(conn, version="2.1")
    bad = _doc(conn, version="v1.2")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        plan = _plan(planner, _req([], db_version=2))
    assert _ids(plan.add) == [good]
    assert any(str(bad) in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


# ---- 11. 단말기 상태·입력 ----
def test_unknown_device_raises(planner, conn):
    with pytest.raises(DeviceNotRegistered):
        _plan(planner, _req([1]))
    assert not conn.in_transaction


def test_suspended_device_raises(planner, registry, conn):
    _active(registry)
    registry.suspend(DID, "pw")
    with pytest.raises(DeviceSuspended):
        _plan(planner, _req([1]))
    assert not conn.in_transaction


def test_active_with_wipe_required_gets_normal_plan(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    conn.execute("UPDATE devices SET wipe_required=1, wipe_seq=1 WHERE device_id=?", (DID,))
    conn.commit()
    plan = _plan(planner, _req([], db_version=1))
    assert _ids(plan.add) == [d]


def test_open_transaction_connection_rejected(planner, registry, conn):
    _active(registry)
    conn.execute("BEGIN")
    conn.execute("SELECT 1")
    with pytest.raises(RuntimeError):
        _plan(planner, _req([1]))
    conn.rollback()


@pytest.mark.parametrize("bad", ["", None, 5])
def test_bad_device_id_is_value_error(planner, bad):
    with pytest.raises(ValueError):
        planner.plan_for(DeviceIdentity(bad, DeviceStatus.ACTIVE, 2, None, False, 0), _req([1]))


# ---- 12. 한 스냅샷 ----
def test_documents_and_version_come_from_one_snapshot(registry, tmp_path, schema_sql, monkeypatch):
    path = tmp_path / "s.sqlite3"
    main = connect_database(str(path))
    main.executescript(schema_sql)
    registry = DeviceRegistryService(main, admin_verifier=OkVerifier())
    _set(main, "embedding_model_id", MODEL)
    _active(registry)
    first = _doc(main)
    other = connect_database(str(path))
    real = DbVersionLedger.current_version
    fired = []

    def racing(connection):
        if not fired:    # 플래너는 문서를 먼저 읽고 버전을 나중에 읽는다. 그 사이에 다른 연결이 등록을 커밋한다(BEGIN이 없으면 어긋남)
            fired.append(1)
            _doc(other)
        return real(connection)

    monkeypatch.setattr(module.DbVersionLedger, "current_version", staticmethod(racing))
    plan = SyncPlanner(main).plan_for(_ident(), _req([], db_version=0))
    monkeypatch.undo()
    assert fired
    # 같은 스냅샷이면 문서 1개·버전 1(또는 둘 다 새 값 2개·버전 2). 어긋난 조합은 안 된다.
    assert len(plan.add) == plan.target_db_version
    assert first in _ids(plan.add)
    other.close()
    main.close()


# ---- 13. 트랜잭션 정리 ----
def test_no_open_transaction_after_normal_and_failure(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    _plan(planner, _req([d], db_version=1))
    assert not conn.in_transaction
    conn.execute("DROP TABLE server_settings")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        _plan(planner, _req([d], db_version=1))
    assert not conn.in_transaction


# ---- 14. 읽기 전용 ----
def test_plan_is_read_only(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    before = conn.total_changes
    snapshot = [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("devices", "documents", "db_versions", "server_settings")]
    _plan(planner, _req([d], db_version=1))
    after = [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("devices", "documents", "db_versions", "server_settings")]
    assert conn.total_changes == before
    assert [[tuple(r) for r in t] for t in snapshot] == [[tuple(r) for r in t] for t in after]


# ---- 15. 쓰기 잠금 ----
def test_plan_not_blocked_by_writer(registry, tmp_path, schema_sql):
    path = tmp_path / "s.sqlite3"
    main = connect_database(str(path))
    main.executescript(schema_sql)
    registry = DeviceRegistryService(main, admin_verifier=OkVerifier())
    _set(main, "embedding_model_id", MODEL)
    _active(registry)
    d = _doc(main)
    writer = connect_database(str(path))
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO server_settings(key, value) VALUES ('x', 'y')")
    plan = SyncPlanner(main).plan_for(_ident(), _req([d], db_version=1))
    writer.rollback()
    assert plan.full_resync is False
    writer.close()
    main.close()


# ---- 16. 스키마 왕복 ----
def test_plan_roundtrips_through_schema(planner, registry, conn):
    _active(registry)
    d = _doc(conn)
    plan = _plan(planner, _req([d], db_version=1))
    assert SyncPlan.model_validate(plan.model_dump(mode="json")) == plan
    assert plan.model_dump()["rules"] is None


# ---- 17. 계약 검사(자체 방어) ----
def test_contract_check_rejects_broken_plans():
    entry = SyncDocEntry(doc_id=1, doc_name="a", version="1", access_level=3, chunk_count=0)
    with pytest.raises(RuntimeError):
        module._check_contract(SyncPlan(target_db_version=1, full_resync=False, applied_level=2, add=[entry]))
    ok = entry.model_copy(update={"access_level": 1})
    with pytest.raises(RuntimeError):
        module._check_contract(SyncPlan(target_db_version=1, full_resync=True, applied_level=2, add=[ok], remove=[5]))
    with pytest.raises(RuntimeError):
        module._check_contract(SyncPlan(target_db_version=1, full_resync=False, applied_level=2, add=[ok], remove=[1]))
    with pytest.raises(RuntimeError):
        module._check_contract(SyncPlan(target_db_version=1, full_resync=False, applied_level=2, add=[ok, ok]))
    with pytest.raises(RuntimeError):
        module._check_contract(SyncPlan(target_db_version=1, full_resync=False, applied_level=2, remove=[2, 2]))
    module._check_contract(SyncPlan(target_db_version=1, full_resync=False, applied_level=2, add=[ok], remove=[2]))


# ---- 18. 변이 검증 보강: 정렬·계약 호출 ----
@pytest.mark.parametrize("full", [True, False])
def test_add_is_doc_id_order_even_when_name_order_differs(planner, registry, conn, full):
    _active(registry, 2)
    first = _doc(conn, name="z문서")   # doc_id가 작지만 이름은 뒤
    second = _doc(conn, name="a문서")
    third = _doc(conn, name="m문서")
    held = [] if full else [999]
    plan = _plan(planner, _req(held, db_version=3, damaged=full))
    assert _ids(plan.add) == [first, second, third]


def test_plan_for_rejects_catalog_result_that_breaks_contract(planner, registry, conn, monkeypatch):
    _active(registry, 2)
    d = _doc(conn, level=3)
    item = conn.execute("SELECT * FROM documents WHERE doc_id=?", (d,)).fetchone()
    from ondevice_rag.server.models import DocumentListItem
    leaked = DocumentListItem.model_validate(dict(item))
    monkeypatch.setattr(planner._catalog, "registered_docs_up_to", lambda level: [leaked])
    with pytest.raises(RuntimeError):
        _plan(planner, _req([999], db_version=1))
    assert not conn.in_transaction
