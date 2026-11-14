"""DeviceRegistryService.suspend 시험(S-25). 실제 schema.sql과 실제 AdminAuthService를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.auth.admin_auth_service import AdminAuthService
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import (
    AdminPasswordMismatch,
    DeviceNotActive,
    DeviceNotRegistered,
    DeviceRegistryService,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
ADMIN_PW = "Admin1234"


class FakeVerifier:
    def __init__(self, ok: bool = True, conn: sqlite3.Connection | None = None) -> None:
        self.ok, self.conn, self.calls, self.in_tx = ok, conn, [], []

    def verify_password(self, password: str) -> bool:
        self.calls.append(password)
        if self.conn is not None:
            self.in_tx.append(self.conn.in_transaction)
        return self.ok


@pytest.fixture
def verifier(conn) -> FakeVerifier:
    return FakeVerifier(True, conn)


@pytest.fixture
def service(conn, verifier) -> DeviceRegistryService:
    return DeviceRegistryService(conn, admin_verifier=verifier)


@pytest.fixture
def repo(conn) -> DeviceRepository:
    return DeviceRepository(conn)


def _issued(service, conn, device_id=DID) -> str:
    service.request_registration(device_id, "단말", SECRET)
    DeviceRepository(conn).approve(device_id, "승인", 2)
    conn.commit()
    return service.issue_credential(device_id, SECRET).device_token


# ---- 정상 ----
def test_suspend_active_with_token_sets_wipe_instruction_and_keeps_token(service, conn, repo):
    token = _issued(service, conn)
    before = repo.get(DID)
    assert service.suspend(DID, ADMIN_PW) is None
    after = repo.get(DID)
    assert after == replace(before, status="SUSPENDED", wipe_required=True, wipe_seq=1)
    assert repo.get_by_token_hash(hash_credential(token)) is not None
    assert not conn.in_transaction


def test_suspend_active_without_token_or_record_raises_no_instruction(service, conn, repo):
    service.request_registration(DID, "단말", SECRET)
    repo.approve(DID, "승인", 2)
    conn.commit()
    before = repo.get(DID)
    service.suspend(DID, ADMIN_PW)
    assert repo.get(DID) == replace(before, status="SUSPENDED")


def test_suspend_after_reset_with_sync_record_raises_instruction(service, conn, repo):
    _issued(service, conn)
    assert repo.record_sync_complete(DID, 2, 5, False)
    repo.reset_credential(DID)
    conn.commit()
    service.suspend(DID, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.status == "SUSPENDED" and rec.wipe_required and rec.wipe_seq == 1


# ---- 이미 중지(A안: 멱등) ----
def test_already_suspended_is_idempotent_and_changes_nothing(service, conn, repo):
    _issued(service, conn)
    service.suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    assert service.suspend(DID, ADMIN_PW) is None
    assert repo.get(DID) == before and before.wipe_seq == 1
    assert not conn.in_transaction


def test_already_suspended_after_wipe_complete_does_not_reissue_instruction(service, conn, repo):
    _issued(service, conn)
    service.suspend(DID, ADMIN_PW)
    assert repo.record_sync_complete(DID, None, None, True, wipe_seq=1)
    conn.commit()
    before = repo.get(DID)
    service.suspend(DID, ADMIN_PW)
    assert repo.get(DID) == before and before.wipe_required is False and before.wipe_seq == 1


def test_already_suspended_with_wrong_password_is_mismatch(conn, repo):
    _issued(DeviceRegistryService(conn), conn)
    DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)).suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.suspend(DID, "wrong")
    assert repo.get(DID) == before


def test_second_connection_suspend_keeps_wipe_seq_one(tmp_path, schema_sql):
    path = tmp_path / "s.sqlite3"
    a, b = connect_database(path), connect_database(path)
    try:
        a.executescript(schema_sql)
        _issued(DeviceRegistryService(a), a)
        DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)).suspend(DID, ADMIN_PW)
        DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b)).suspend(DID, ADMIN_PW)
        assert DeviceRepository(a).get(DID).wipe_seq == 1
        assert not a.in_transaction and not b.in_transaction
    finally:
        a.close()
        b.close()


def test_suspend_reapprove_suspend_again_bumps_seq_and_old_report_is_stale(service, conn, repo):
    _issued(service, conn)
    service.suspend(DID, ADMIN_PW)
    repo.approve(DID, "재승인", 2)
    conn.commit()
    service.suspend(DID, ADMIN_PW)
    assert repo.get(DID).wipe_seq == 2
    assert repo.record_sync_complete(DID, None, None, True, wipe_seq=1) is False
    assert repo.get(DID).wipe_required is True


# ---- 거절 ----
def test_pending_is_rejected_and_nothing_changes(service, conn, repo):
    service.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(DeviceNotActive) as exc:
        service.suspend(DID, ADMIN_PW)
    assert "승인 대기" in str(exc.value)
    assert repo.get(DID) == before and not conn.in_transaction


def test_unregistered_raises_not_registered(service, conn):
    with pytest.raises(DeviceNotRegistered):
        service.suspend(DID, ADMIN_PW)
    assert not conn.in_transaction


def test_unexpected_status_after_refusal_is_runtime_error(conn):
    class Refusing(DeviceRepository):
        def suspend(self, device_id):       # 저장소가 거부했는데 상태는 ACTIVE인 모순
            return False

    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(True))
    _issued(svc, conn)
    svc._devices = Refusing(conn)
    with pytest.raises(RuntimeError):
        svc.suspend(DID, ADMIN_PW)
    assert not conn.in_transaction


def test_wrong_admin_password_changes_nothing(conn, repo):
    _issued(DeviceRegistryService(conn), conn)
    before = repo.get(DID)
    verifier = FakeVerifier(False, conn)
    with pytest.raises(AdminPasswordMismatch):
        DeviceRegistryService(conn, admin_verifier=verifier).suspend(DID, "wrong")
    assert verifier.calls == ["wrong"] and repo.get(DID) == before


def test_password_checked_before_existence_and_state(conn):
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.suspend(DID, "wrong")                 # 미등록이어도 암호 불일치가 먼저


def test_password_checked_without_open_transaction_and_verbatim(service, conn, verifier):
    _issued(service, conn)
    service.suspend(DID, "  Pw 1  ")
    assert verifier.calls == ["  Pw 1  "] and verifier.in_tx == [False]


def test_no_verifier_configured_is_runtime_error(conn, repo):
    svc = DeviceRegistryService(conn)
    _issued(svc, conn)
    before = repo.get(DID)
    with pytest.raises(RuntimeError):
        svc.suspend(DID, ADMIN_PW)
    assert repo.get(DID) == before


@pytest.mark.parametrize(
    "args",
    [("not-a-uuid", ADMIN_PW), (DID.upper(), ADMIN_PW), (None, ADMIN_PW), (DID, ""), (DID, None), (DID, b"pw")],
    ids=["id-bad", "id-upper", "id-none", "pw-empty", "pw-none", "pw-bytes"],
)
def test_invalid_input_is_value_error_before_verifier(conn, args):
    verifier = FakeVerifier(True)
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    with pytest.raises(ValueError):
        svc.suspend(*args)
    assert verifier.calls == []


def test_verifier_error_propagates_without_db_change(conn, repo):
    class Boom:
        def verify_password(self, password):
            raise sqlite3.OperationalError("settings db locked")

    _issued(DeviceRegistryService(conn), conn)
    before = repo.get(DID)
    with pytest.raises(sqlite3.OperationalError):
        DeviceRegistryService(conn, admin_verifier=Boom()).suspend(DID, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


# ---- 트랜잭션 ----
def test_open_transaction_is_rejected_before_verifier(service, conn, repo, verifier):
    _issued(service, conn)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(RuntimeError):
        service.suspend(DID, ADMIN_PW)
    assert conn.in_transaction and repo.get(DID).device_name == "미커밋" and verifier.calls == []


class _CommitFails:
    def __init__(self, real, exc):
        self._real, self._exc = real, exc

    def commit(self):
        raise self._exc

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("exc", [sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()], ids=["sqlite", "kbint"])
def test_commit_failure_rolls_back(conn, repo, exc, caplog):
    _issued(DeviceRegistryService(conn), conn)
    before = repo.get(DID)
    svc = DeviceRegistryService(_CommitFails(conn, exc), admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO), pytest.raises(type(exc)):
        svc.suspend(DID, ADMIN_PW)
    assert not conn.in_transaction and repo.get(DID) == before
    assert "사용 중지 device_id" not in caplog.text


def test_commit_is_visible_from_other_connection(tmp_path, schema_sql):
    path = tmp_path / "v.sqlite3"
    a = connect_database(path)
    a.executescript(schema_sql)
    svc = DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a))
    _issued(svc, a)
    svc.suspend(DID, ADMIN_PW)
    b = connect_database(path)
    try:
        assert DeviceRepository(b).get(DID).status == "SUSPENDED"
    finally:
        b.close()
        a.close()


# ---- 로그 ----
def test_log_has_device_id_but_no_secrets(service, conn, caplog):
    token = _issued(service, conn)
    with caplog.at_level(logging.DEBUG):
        service.suspend(DID, ADMIN_PW)
        service.suspend(DID, ADMIN_PW)           # 멱등 경로도
    assert DID in caplog.text and caplog.text.count("사용 중지 device_id") == 1
    for leak in (ADMIN_PW, token, hash_credential(token), SECRET, hash_credential(SECRET)):
        assert leak not in caplog.text


# ---- 실제 AdminAuthService 통합 ----
def test_with_real_admin_auth_service(conn, schema_sql):
    admin_conn = connect_database(":memory:")
    admin_conn.executescript(schema_sql)
    auth = AdminAuthService(ServerSettingsRepository(admin_conn))
    svc = DeviceRegistryService(conn, admin_verifier=auth)
    _issued(svc, conn)
    with pytest.raises(AdminPasswordMismatch):          # 암호 설정 전
        svc.suspend(DID, ADMIN_PW)
    auth.initialize_password(ADMIN_PW)
    with pytest.raises(AdminPasswordMismatch):
        svc.suspend(DID, "Wrong1234")
    svc.suspend(DID, ADMIN_PW)
    assert DeviceStatus(DeviceRepository(conn).get(DID).status) is DeviceStatus.SUSPENDED
    admin_conn.close()


# ---- 변이 시험으로 보강한 항목 ----
class _Spy:
    def __init__(self, real):
        self._real, self.calls = real, []

    def commit(self):
        self.calls.append("commit")
        self._real.commit()

    def rollback(self):
        self.calls.append("rollback")
        self._real.rollback()

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_success_commits_and_idempotent_rolls_back_without_commit(conn):
    _issued(DeviceRegistryService(conn), conn)
    spy = _Spy(conn)
    svc = DeviceRegistryService(spy, admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    svc.suspend(DID, ADMIN_PW)
    assert spy.calls == ["commit"]
    spy.calls.clear()
    svc.suspend(DID, ADMIN_PW)
    assert spy.calls == ["rollback"]


def test_log_levels_info_on_success_debug_on_idempotent(service, conn, caplog):
    logger_name = "ondevice_rag.server.devices.device_registry_service"
    _issued(service, conn)

    def records():
        return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == logger_name]

    with caplog.at_level(logging.DEBUG, logger=logger_name):
        caplog.clear()
        service.suspend(DID, ADMIN_PW)
        first = records()
        caplog.clear()
        service.suspend(DID, ADMIN_PW)
        second = records()
    assert len(first) == 1 and first[0][0] == logging.INFO and DID in first[0][1]
    assert len(second) == 1 and second[0][0] == logging.DEBUG and DID in second[0][1]


def test_bad_id_is_reported_before_bad_password(service):
    with pytest.raises(ValueError, match="device_id"):
        service.suspend("not-a-uuid", "")
