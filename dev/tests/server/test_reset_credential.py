"""DeviceRegistryService.reset_credential 시험(토큰 재설정). 실제 schema.sql과 실제 AdminAuthService를 쓴다."""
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
    RegistrationSecretMismatch,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64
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


def _issued(service, conn, device_id=DID, secret=SECRET) -> str:
    """등록 → 승인 → 토큰 수령까지 마친 ACTIVE 단말기. 받은 토큰을 돌려준다."""
    service.request_registration(device_id, "단말", secret)
    DeviceRepository(conn).approve(device_id, "승인", 2)
    conn.commit()
    return service.issue_credential(device_id, secret).device_token


# ---- 정상 ----
def test_reset_invalidates_old_token_and_allows_new_pickup(service, conn, repo):
    old = _issued(service, conn)
    assert service.reset_credential(DID, ADMIN_PW) is None
    assert not conn.in_transaction
    rec = repo.get(DID)
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True
    assert repo.get_by_token_hash(hash_credential(old)) is None
    new = service.issue_credential(DID, SECRET)
    assert new.status == DeviceStatus.ACTIVE and new.device_token and new.device_token != old
    assert repo.get_by_token_hash(hash_credential(new.device_token)).device_id == DID
    assert repo.get_by_token_hash(hash_credential(old)) is None


def test_reset_keeps_other_fields(service, conn, repo):
    _issued(service, conn)
    repo.record_sync_complete(DID, 2, 7, wiped=False, now="2026-01-01T00:00:00+00:00")
    repo.touch_last_seen(DID, "2026-01-02T00:00:00+00:00")
    conn.commit()
    before = repo.get(DID)
    service.reset_credential(DID, ADMIN_PW)
    after = repo.get(DID)
    assert after == replace(before, device_token_hash=None, credential_pickup_pending=True)


def test_reset_before_pickup_is_idempotent(service, conn, repo):
    service.request_registration(DID, "단말", SECRET)
    repo.approve(DID, "승인", 2)
    conn.commit()
    service.reset_credential(DID, ADMIN_PW)
    service.reset_credential(DID, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.credential_pickup_pending is True and rec.device_token_hash is None
    assert service.issue_credential(DID, SECRET).device_token is not None


def test_wrong_reg_secret_cannot_pick_up_after_reset(service, conn, repo):
    _issued(service, conn)
    service.reset_credential(DID, ADMIN_PW)
    with pytest.raises(RegistrationSecretMismatch):
        service.issue_credential(DID, OTHER_SECRET)
    assert repo.get(DID).device_token_hash is None


def test_reset_during_wipe_pending_keeps_wipe_flow(service, conn, repo):
    """재승인 뒤 삭제가 끝나지 않은(ACTIVE + wipe_required) 단말기를 재설정해도 삭제 보고가 통과한다."""
    _issued(service, conn)
    repo.record_sync_complete(DID, 2, 7, wiped=False)
    repo.suspend(DID)                       # wipe_seq=1
    repo.approve(DID, "재승인", 2)
    conn.commit()
    service.reset_credential(DID, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.wipe_required is True and rec.wipe_seq == 1
    assert service.issue_credential(DID, SECRET).device_token is not None
    assert repo.record_sync_complete(DID, None, None, wiped=True, wipe_seq=1) is True


def test_suspend_after_reset_keeps_wipe_instruction_through_recovery(service, conn, repo):
    """재설정 → 수령 전 사용 중지 → 재승인 → 수령 → 삭제 완료 보고."""
    _issued(service, conn)
    repo.record_sync_complete(DID, 2, 7, wiped=False)
    conn.commit()
    service.reset_credential(DID, ADMIN_PW)
    assert repo.suspend(DID) is True
    rec = repo.get(DID)
    assert rec.wipe_required is True and rec.wipe_seq == 1
    repo.approve(DID, "재승인", 2)
    conn.commit()
    assert service.issue_credential(DID, SECRET).device_token is not None
    assert repo.record_sync_complete(DID, None, None, wiped=True, wipe_seq=1) is True
    assert repo.get(DID).wipe_required is False


def test_suspended_device_lost_token_recovers_by_reapprove_then_reset(service, conn, repo):
    _issued(service, conn)
    repo.suspend(DID)
    conn.commit()
    with pytest.raises(DeviceNotActive):
        service.reset_credential(DID, ADMIN_PW)
    repo.approve(DID, "재승인", 2)   # 토큰 해시가 남아 있어 수령 대기가 되지 않는다
    conn.commit()
    assert service.issue_credential(DID, SECRET).device_token is None
    service.reset_credential(DID, ADMIN_PW)
    assert service.issue_credential(DID, SECRET).device_token is not None


def test_pickup_commit_then_reset_invalidates_just_issued_token(service, conn, repo):
    """수령 직후 재설정하면 방금 발급된 토큰이 무효가 된다(관리자 오판 시 알려진 동작)."""
    t1 = _issued(service, conn)
    service.reset_credential(DID, ADMIN_PW)
    assert repo.get_by_token_hash(hash_credential(t1)) is None
    t2 = service.issue_credential(DID, SECRET).device_token
    assert t2 != t1 and repo.get_by_token_hash(hash_credential(t2)) is not None


# ---- 거절 ----
@pytest.mark.parametrize("state", ["PENDING", "SUSPENDED"])
def test_not_active_is_rejected_and_nothing_changes(service, conn, repo, state):
    service.request_registration(DID, "단말", SECRET)
    if state == "SUSPENDED":
        repo.approve(DID, "승인", 2)
        repo.claim_credential(DID, hash_credential("t"))
        repo.suspend(DID)
        conn.commit()
    before = repo.get(DID)
    with pytest.raises(DeviceNotActive):
        service.reset_credential(DID, ADMIN_PW)
    assert repo.get(DID) == before
    assert not conn.in_transaction


def test_unregistered_raises_not_registered(service, conn):
    with pytest.raises(DeviceNotRegistered):
        service.reset_credential(DID, ADMIN_PW)
    assert not conn.in_transaction


def test_wrong_admin_password_changes_nothing(conn, repo):
    verifier = FakeVerifier(False, conn)
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    token = _issued(DeviceRegistryService(conn), conn)
    before = repo.get(DID)
    with pytest.raises(AdminPasswordMismatch):
        svc.reset_credential(DID, "wrong")
    assert verifier.calls == ["wrong"]
    assert repo.get(DID) == before
    assert repo.get_by_token_hash(hash_credential(token)) is not None


def test_password_checked_before_existence(conn):
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.reset_credential(DID, "wrong")        # 미등록 단말기여도 암호 불일치가 먼저


def test_password_checked_without_open_transaction(service, conn, verifier):
    _issued(service, conn)
    service.reset_credential(DID, ADMIN_PW)
    assert verifier.calls == [ADMIN_PW] and verifier.in_tx == [False]


def test_password_passed_verbatim(conn, verifier):
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    _issued(svc, conn)
    svc.reset_credential(DID, "  Pw 1  ")
    assert verifier.calls == ["  Pw 1  "]


def test_verifier_error_propagates_without_db_change(conn, repo):
    class Boom:
        def verify_password(self, password):
            raise sqlite3.OperationalError("settings db locked")

    svc = DeviceRegistryService(conn, admin_verifier=Boom())
    _issued(DeviceRegistryService(conn), conn)
    before = repo.get(DID)
    with pytest.raises(sqlite3.OperationalError):
        svc.reset_credential(DID, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


def test_no_verifier_configured_is_runtime_error(conn, repo):
    svc = DeviceRegistryService(conn)
    _issued(svc, conn)
    before = repo.get(DID)
    with pytest.raises(RuntimeError):
        svc.reset_credential(DID, ADMIN_PW)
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
        svc.reset_credential(*args)
    assert verifier.calls == []


# ---- 트랜잭션 ----
def test_open_transaction_is_rejected_before_verifier(service, conn, repo, verifier):
    _issued(service, conn)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(RuntimeError):
        service.reset_credential(DID, ADMIN_PW)
    assert conn.in_transaction and repo.get(DID).device_name == "미커밋"
    assert verifier.calls == []


class _CommitFails:
    def __init__(self, real, exc):
        self._real, self._exc = real, exc

    def commit(self):
        raise self._exc

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("exc", [sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()], ids=["sqlite", "kbint"])
def test_commit_failure_rolls_back(conn, repo, exc):
    token = _issued(DeviceRegistryService(conn), conn)
    svc = DeviceRegistryService(_CommitFails(conn, exc), admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    with pytest.raises(type(exc)):
        svc.reset_credential(DID, ADMIN_PW)
    assert not conn.in_transaction
    assert repo.get_by_token_hash(hash_credential(token)) is not None


def test_commit_is_visible_from_other_connection(tmp_path, schema_sql):
    path = tmp_path / "r.sqlite3"
    a = connect_database(path)
    a.executescript(schema_sql)
    svc = DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a))
    _issued(svc, a)
    svc.reset_credential(DID, ADMIN_PW)
    b = connect_database(path)
    try:
        assert DeviceRepository(b).get(DID).credential_pickup_pending is True
    finally:
        b.close()
        a.close()


# ---- 로그 ----
def test_log_has_device_id_but_no_secrets(service, conn, caplog):
    token = _issued(service, conn)
    with caplog.at_level(logging.DEBUG):
        service.reset_credential(DID, ADMIN_PW)
    assert DID in caplog.text
    for leak in (ADMIN_PW, token, hash_credential(token), SECRET, hash_credential(SECRET)):
        assert leak not in caplog.text


def test_mismatch_message_has_no_password(conn):
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch) as exc:
        svc.reset_credential(DID, "Secret99pw")
    assert "Secret99pw" not in str(exc.value) + repr(exc.value)


# ---- 실제 AdminAuthService 통합 ----
def test_with_real_admin_auth_service(conn, tmp_path, schema_sql):
    admin_conn = connect_database(":memory:")
    admin_conn.executescript(schema_sql)
    auth = AdminAuthService(ServerSettingsRepository(admin_conn))
    svc = DeviceRegistryService(conn, admin_verifier=auth)
    _issued(svc, conn)
    with pytest.raises(AdminPasswordMismatch):          # 암호 설정 전
        svc.reset_credential(DID, ADMIN_PW)
    auth.initialize_password(ADMIN_PW)
    with pytest.raises(AdminPasswordMismatch):
        svc.reset_credential(DID, "Wrong1234")
    svc.reset_credential(DID, ADMIN_PW)
    assert DeviceRepository(conn).get(DID).credential_pickup_pending is True
    admin_conn.close()
