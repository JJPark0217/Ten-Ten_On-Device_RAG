"""DeviceRegistryService.issue_credential 시험 (S-23). 실제 schema.sql을 적용한다."""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import uuid

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import CredentialResponse
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import (
    DeviceNotRegistered,
    DeviceRegistryService,
    RegistrationSecretMismatch,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
DID2 = "223e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64


@pytest.fixture
def service(conn: sqlite3.Connection) -> DeviceRegistryService:
    return DeviceRegistryService(conn)


@pytest.fixture
def repo(conn: sqlite3.Connection) -> DeviceRepository:
    return DeviceRepository(conn)


def _register(service, conn, device_id=DID, secret=SECRET, approve=False):
    service.request_registration(device_id, "단말", secret)
    if approve:
        DeviceRepository(conn).approve(device_id, "승인", 2)
        conn.commit()


# ---- 상태별 응답 ----
def test_pending_returns_status_only(service, conn, repo):
    _register(service, conn)
    reply = service.issue_credential(DID, SECRET)
    assert isinstance(reply, CredentialResponse)
    assert type(reply.status) is DeviceStatus and reply.status == DeviceStatus.PENDING
    assert reply.device_token is None
    assert repo.get(DID).device_token_hash is None
    assert not conn.in_transaction


def test_first_pickup_issues_token_once(service, conn, repo):
    _register(service, conn, approve=True)
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.ACTIVE
    token = reply.device_token
    assert token is not None and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)  # token_urlsafe(32)
    rec = repo.get(DID)
    assert rec.device_token_hash == hash_credential(token)
    assert token not in str(rec)
    assert rec.credential_pickup_pending is False
    assert repo.get_by_token_hash(hash_credential(token)).device_id == DID
    assert not conn.in_transaction


def test_second_pickup_has_no_token_and_keeps_hash(service, conn, repo):
    _register(service, conn, approve=True)
    first = service.issue_credential(DID, SECRET)
    stored = repo.get(DID).device_token_hash
    second = service.issue_credential(DID, SECRET)
    assert second.status == DeviceStatus.ACTIVE and second.device_token is None
    assert repo.get(DID).device_token_hash == stored == hash_credential(first.device_token)


def test_token_is_visible_from_other_connection(tmp_path, schema_sql):
    path = tmp_path / "s.sqlite3"
    a = connect_database(path)
    a.executescript(schema_sql)
    svc = DeviceRegistryService(a)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(a).approve(DID, "승인", 1)
    a.commit()
    token = svc.issue_credential(DID, SECRET).device_token
    b = connect_database(path)
    try:
        assert DeviceRepository(b).get_by_token_hash(hash_credential(token)) is not None
    finally:
        b.close()
        a.close()


def test_two_devices_get_different_tokens(service, conn):
    _register(service, conn, DID, SECRET, approve=True)
    _register(service, conn, DID2, OTHER_SECRET, approve=True)
    t1 = service.issue_credential(DID, SECRET).device_token
    t2 = service.issue_credential(DID2, OTHER_SECRET).device_token
    assert t1 and t2 and t1 != t2


def test_reapproved_device_keeps_token_and_gets_none(service, conn, repo):
    _register(service, conn, approve=True)
    token = service.issue_credential(DID, SECRET).device_token
    repo.suspend(DID)
    repo.approve(DID, "재승인", 3)
    conn.commit()
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.ACTIVE and reply.device_token is None
    assert repo.get(DID).device_token_hash == hash_credential(token)


def test_suspended_before_pickup_gets_no_token_then_token_after_reapproval(service, conn, repo):
    _register(service, conn, approve=True)
    repo.suspend(DID)
    conn.commit()
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.SUSPENDED and reply.device_token is None
    rec = repo.get(DID)
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True
    repo.approve(DID, "재승인", 2)
    conn.commit()
    assert service.issue_credential(DID, SECRET).device_token is not None


def test_suspended_after_pickup_returns_suspended(service, conn, repo):
    _register(service, conn, approve=True)
    service.issue_credential(DID, SECRET)
    repo.suspend(DID)
    conn.commit()
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.SUSPENDED and reply.device_token is None


# ---- 재설정 뒤 사용 중지 (PR #32 검토 1번) ----
def _reset_then_suspend(service, conn, repo, synced=True):
    """수령 → (동기화 기록) → 토큰 재설정 → 사용 중지. 단말기는 옛 토큰을 잃은 채 로컬 데이터를 가진다."""
    _register(service, conn, approve=True)
    service.issue_credential(DID, SECRET)
    if synced:
        assert repo.record_sync_complete(DID, 2, 5, False)
    assert repo.reset_credential(DID)
    assert repo.suspend(DID)
    conn.commit()


def test_reset_then_suspended_with_wipe_pending_gets_token(service, conn, repo):
    _reset_then_suspend(service, conn, repo)
    rec = repo.get(DID)
    assert rec.status == "SUSPENDED" and rec.wipe_required and rec.credential_pickup_pending
    assert rec.device_token_hash is None
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.SUSPENDED and reply.device_token
    rec = repo.get(DID)
    assert rec.device_token_hash == hash_credential(reply.device_token)
    assert rec.credential_pickup_pending is False and rec.wipe_required and rec.status == "SUSPENDED"
    again = service.issue_credential(DID, SECRET)                       # 한 번만
    assert again.status == DeviceStatus.SUSPENDED and again.device_token is None


def test_reset_then_suspended_without_local_data_gets_no_token(service, conn, repo):
    _reset_then_suspend(service, conn, repo, synced=False)             # 동기화한 적이 없어 지울 것이 없다
    assert repo.get(DID).wipe_required is False
    reply = service.issue_credential(DID, SECRET)
    assert reply.status == DeviceStatus.SUSPENDED and reply.device_token is None
    assert repo.get(DID).device_token_hash is None


def test_token_from_suspended_pickup_works_for_heartbeat_and_wipe_report_only(service, conn, repo):
    from ondevice_rag.server.devices.device_token_verifier import (
        DeviceEndpoint,
        DeviceSuspended,
        DeviceTokenVerifier,
    )

    _reset_then_suspend(service, conn, repo)
    token = service.issue_credential(DID, SECRET).device_token
    verifier = DeviceTokenVerifier(conn)
    assert verifier.authenticate(token, DeviceEndpoint.HEARTBEAT).device_id == DID
    assert verifier.authenticate(token, DeviceEndpoint.WIPE_REPORT).device_id == DID
    with pytest.raises(DeviceSuspended):
        verifier.authenticate(token, DeviceEndpoint.QUERY)
    seq = repo.get(DID).wipe_seq
    assert repo.record_sync_complete(DID, None, None, True, wipe_seq=seq)   # 삭제 완료까지 간다
    assert repo.get(DID).wipe_required is False


def test_lost_sync_report_then_reset_and_suspend_still_delivers_wipe(service, conn, repo):
    """ISS-154 ①: 수령 → heartbeat(실제 record_heartbeat) → (단말기가 동기화했으나 완료 보고 유실: 서버 동기화 기록은
    NULL 그대로) → 재설정 → 사용 중지. heartbeat 기록으로 지시가 걸리고, 단말기는 토큰을 받아 삭제까지 간다."""
    from ondevice_rag.ragcore.domain.api_schemas import HeartbeatQuery
    from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint, DeviceTokenVerifier

    _register(service, conn, approve=True)
    old = service.issue_credential(DID, SECRET).device_token
    verifier = DeviceTokenVerifier(conn)
    first = service.record_heartbeat(verifier.authenticate(old, DeviceEndpoint.HEARTBEAT), HeartbeatQuery(db_version=0))
    assert first.sync_required                                          # 이 응답으로 동기화를 시작한다(보고는 유실)
    rec = repo.get(DID)
    assert rec.last_seen_at is not None and rec.applied_level is None and rec.synced_db_version is None
    reset_done = repo.reset_credential(DID)
    suspended = repo.suspend(DID)
    conn.commit()
    assert reset_done and suspended
    rec = repo.get(DID)
    assert rec.status == "SUSPENDED" and rec.wipe_required and rec.wipe_seq == 1

    token = service.issue_credential(DID, SECRET).device_token          # 사용 중지 상태에서 한 번 받는다
    assert token
    reply = service.record_heartbeat(verifier.authenticate(token, DeviceEndpoint.HEARTBEAT),
                                     HeartbeatQuery(db_version=5, applied_level=2))
    assert reply.wipe_required and reply.wipe_seq == 1 and not reply.sync_required
    verifier.authenticate(token, DeviceEndpoint.WIPE_REPORT)
    wiped = repo.record_sync_complete(DID, None, None, True, wipe_seq=reply.wipe_seq)
    conn.commit()
    assert wiped
    assert repo.get(DID).wipe_required is False


def test_reapproval_after_suspended_pickup_keeps_the_token(service, conn, repo):
    _reset_then_suspend(service, conn, repo)
    token = service.issue_credential(DID, SECRET).device_token
    repo.approve(DID, "재승인", 2)
    conn.commit()
    rec = repo.get(DID)
    assert rec.status == "ACTIVE" and rec.credential_pickup_pending is False
    assert rec.device_token_hash == hash_credential(token)
    assert service.issue_credential(DID, SECRET).device_token is None


def test_suspended_pickup_still_checks_secret(service, conn, repo):
    _reset_then_suspend(service, conn, repo)
    with pytest.raises(RegistrationSecretMismatch):
        service.issue_credential(DID, OTHER_SECRET)
    assert repo.get(DID).device_token_hash is None


# ---- 거절 ----
def test_unregistered_device_raises_not_registered(service, conn):
    with pytest.raises(DeviceNotRegistered):
        service.issue_credential(DID, SECRET)
    assert not conn.in_transaction


@pytest.mark.parametrize("approve", [False, True])
def test_wrong_secret_is_rejected_before_status_and_changes_nothing(service, conn, repo, approve):
    _register(service, conn, approve=approve)
    before = repo.get(DID)
    with pytest.raises(RegistrationSecretMismatch):
        service.issue_credential(DID, OTHER_SECRET)
    assert repo.get(DID) == before
    assert before.credential_pickup_pending is approve
    assert not conn.in_transaction


@pytest.mark.parametrize(
    "args",
    [("not-a-uuid", SECRET), (DID.upper(), SECRET), (None, SECRET), (DID, "a" * 31), (DID, None), (DID, "a" * 513)],
    ids=["id-bad", "id-upper", "id-none", "secret-short", "secret-none", "secret-long"],
)
def test_invalid_input_is_value_error_even_when_unregistered(service, conn, args):
    with pytest.raises(ValueError):
        service.issue_credential(*args)
    assert not conn.in_transaction


# ---- 트랜잭션 ----
def test_open_transaction_is_rejected_and_callers_write_survives(service, conn, repo):
    _register(service, conn, approve=True)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    assert conn.in_transaction
    for call in (
        lambda: service.issue_credential(DID, SECRET),
        lambda: service.request_registration(DID2, "n", SECRET),
    ):
        with pytest.raises(RuntimeError):
            call()
    assert conn.in_transaction
    assert repo.get(DID).device_name == "미커밋"
    assert repo.get(DID2) is None


class _CommitFails:
    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def commit(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_commit_failure_rolls_back_and_token_can_be_issued_later(conn, repo):
    svc_ok = DeviceRegistryService(conn)
    _register(svc_ok, conn, approve=True)
    with pytest.raises(sqlite3.OperationalError):
        DeviceRegistryService(_CommitFails(conn)).issue_credential(DID, SECRET)  # type: ignore[arg-type]
    assert not conn.in_transaction
    rec = repo.get(DID)
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True
    assert svc_ok.issue_credential(DID, SECRET).device_token is not None


def test_no_token_or_hash_in_logs(service, conn, caplog):
    _register(service, conn, approve=True)
    with caplog.at_level(logging.DEBUG):
        token = service.issue_credential(DID, SECRET).device_token
        with pytest.raises(RegistrationSecretMismatch) as exc:
            service.issue_credential(DID, OTHER_SECRET)
    text = caplog.text + str(exc.value)
    for leak in (token, hash_credential(token), SECRET, OTHER_SECRET, hash_credential(SECRET)):
        assert leak not in text


# ---- 파일 DB: 동시성·잠금 ----
def _file_db(tmp_path, schema_sql):
    path = tmp_path / "c.sqlite3"
    setup = connect_database(path)
    setup.executescript(schema_sql)
    svc = DeviceRegistryService(setup)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(setup).approve(DID, "승인", 2)
    setup.commit()
    setup.close()
    return path


def test_concurrent_pickup_gives_token_to_exactly_one(tmp_path, schema_sql):
    path = _file_db(tmp_path, schema_sql)
    n = 6
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def work(i):
        c = connect_database(path)
        try:
            barrier.wait()
            try:
                results[i] = DeviceRegistryService(c).issue_credential(DID, SECRET)
            except Exception as e:  # noqa: BLE001
                results[i] = e
        finally:
            c.close()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(isinstance(r, CredentialResponse) for r in results), results
    tokens = [r.device_token for r in results if r.device_token]
    assert len(tokens) == 1
    assert all(r.status == DeviceStatus.ACTIVE for r in results)
    check = connect_database(path)
    try:
        assert DeviceRepository(check).get(DID).device_token_hash == hash_credential(tokens[0])
    finally:
        check.close()


def test_losing_race_rereads_actual_status(tmp_path, schema_sql):
    """조회 뒤 UPDATE 전에 다른 연결이 사용 중지하면, 진 요청은 SUSPENDED를 토큰 없이 돌려준다."""
    path = _file_db(tmp_path, schema_sql)
    a = connect_database(path)
    other = connect_database(path)
    try:
        svc = DeviceRegistryService(a)
        real_get = svc._devices.get
        calls = {"n": 0}

        def get_then_suspend(device_id):
            record = real_get(device_id)
            calls["n"] += 1
            if calls["n"] == 1:
                DeviceRepository(other).suspend(DID)
                other.commit()
            return record

        svc._devices.get = get_then_suspend  # type: ignore[method-assign]
        reply = svc.issue_credential(DID, SECRET)
        assert reply.status == DeviceStatus.SUSPENDED and reply.device_token is None
        assert calls["n"] == 2
        assert not a.in_transaction
        rec = DeviceRepository(other).get(DID)
        assert rec.device_token_hash is None and rec.credential_pickup_pending is True
    finally:
        other.close()
        a.close()


def test_status_changed_between_read_and_claim_is_reread_for_the_winner(tmp_path, schema_sql):
    """ISS-154 낮음: 조회(ACTIVE) 뒤 UPDATE 전에 삭제 지시가 남은 사용 중지가 되면 UPDATE 조건은 여전히 맞아 토큰을
    받는다. 이때 돌려주는 상태는 조회 때의 ACTIVE가 아니라 UPDATE 뒤의 실제 상태(SUSPENDED)여야 한다."""
    path = _file_db(tmp_path, schema_sql)
    setup = connect_database(path)
    service = DeviceRegistryService(setup)
    service.issue_credential(DID, SECRET)                            # 첫 수령
    repo = DeviceRepository(setup)
    assert repo.record_sync_complete(DID, 2, 5, False)
    assert repo.reset_credential(DID)                                # 수령 대기로 되돌림(ACTIVE)
    setup.commit()
    setup.close()

    a = connect_database(path)
    other = connect_database(path)
    try:
        svc = DeviceRegistryService(a)
        real_get = svc._devices.get
        calls = {"n": 0}

        def get_then_suspend(device_id):
            record = real_get(device_id)
            calls["n"] += 1
            if calls["n"] == 1:
                assert record.status == "ACTIVE"
                assert DeviceRepository(other).suspend(DID)           # 동기화 기록이 있어 wipe_required=1
                other.commit()
            return record

        svc._devices.get = get_then_suspend  # type: ignore[method-assign]
        reply = svc.issue_credential(DID, SECRET)
        assert reply.device_token and reply.status == DeviceStatus.SUSPENDED
        assert not a.in_transaction
        rec = DeviceRepository(other).get(DID)
        assert rec.status == "SUSPENDED" and rec.wipe_required
        assert rec.device_token_hash == hash_credential(reply.device_token)
    finally:
        other.close()
        a.close()


def test_write_lock_held_elsewhere_times_out_without_issuing(tmp_path, schema_sql):
    path = _file_db(tmp_path, schema_sql)
    holder = connect_database(path)
    waiter = connect_database(path, timeout=0.2)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            DeviceRegistryService(waiter).issue_credential(DID, SECRET)
        assert not waiter.in_transaction
        holder.rollback()
        rec = DeviceRepository(waiter).get(DID)
        assert rec.device_token_hash is None and rec.credential_pickup_pending is True
        assert DeviceRegistryService(waiter).issue_credential(DID, SECRET).device_token is not None
    finally:
        holder.close()
        waiter.close()


def test_read_only_polls_do_not_wait_for_write_lock(tmp_path, schema_sql):
    path = tmp_path / "p.sqlite3"
    setup = connect_database(path)
    setup.executescript(schema_sql)
    DeviceRegistryService(setup).request_registration(DID, "단말", SECRET)  # PENDING
    setup.close()
    holder = connect_database(path)
    waiter = connect_database(path, timeout=0.05)
    try:
        holder.execute("BEGIN IMMEDIATE")
        reply = DeviceRegistryService(waiter).issue_credential(DID, SECRET)
        assert reply.status == DeviceStatus.PENDING
    finally:
        holder.rollback()
        holder.close()
        waiter.close()
