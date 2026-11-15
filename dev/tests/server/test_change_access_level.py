"""DeviceRegistryService.change_access_level 시험(S-24). 실제 schema.sql과 실제 AdminAuthService를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.server.auth.admin_auth_service import AdminAuthService
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint, DeviceTokenVerifier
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
LOGGER = "ondevice_rag.server.devices.device_registry_service"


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


def _active(service, level=2, *, token=True) -> str | None:
    service.request_registration(DID, "단말", SECRET)
    service.approve(DID, "승인", level, ADMIN_PW)
    return service.issue_credential(DID, SECRET).device_token if token else None


# ---- 정상 ----
@pytest.mark.parametrize("old,new", [(1, 3), (3, 1), (2, 3), (3, 2)], ids=["1to3", "3to1", "2to3", "3to2"])
def test_changes_level_and_nothing_else(service, conn, repo, old, new):
    _active(service, old)
    assert repo.record_sync_complete(DID, old, 5, False)
    conn.commit()
    before = repo.get(DID)
    assert service.change_access_level(DID, new, ADMIN_PW) is None
    assert repo.get(DID) == replace(before, access_level=new)    # applied_level·토큰·삭제 지시·동기화 기록 불변
    assert not conn.in_transaction


def test_change_makes_device_pending_reflection(service, conn, repo):
    _active(service, 3)
    repo.record_sync_complete(DID, 3, 5, False)
    conn.commit()
    service.change_access_level(DID, 1, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.access_level != rec.applied_level          # "반영 대기"


def test_active_waiting_for_token_pickup_can_change_and_pending_flag_is_kept(service, conn, repo):
    _active(service, 2, token=False)
    assert repo.get(DID).credential_pickup_pending is True
    service.change_access_level(DID, 3, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.access_level == 3 and rec.credential_pickup_pending is True and rec.device_token_hash is None


def test_active_with_unfinished_wipe_can_change_and_wipe_state_is_kept(service, conn, repo):
    _active(service, 2)
    service.suspend(DID, ADMIN_PW)
    service.approve(DID, "승인", 2, ADMIN_PW)          # 삭제 완료 전 재승인
    before = repo.get(DID)
    assert before.status == "ACTIVE" and before.wipe_required and before.wipe_seq == 1
    service.change_access_level(DID, 3, ADMIN_PW)
    assert repo.get(DID) == replace(before, access_level=3)


def test_new_level_is_visible_to_token_verifier_immediately(service, conn):
    token = _active(service, 3)
    service.change_access_level(DID, 1, ADMIN_PW)
    identity = DeviceTokenVerifier(conn).authenticate(token, DeviceEndpoint.QUERY)
    assert identity.access_level == 1


# ---- 같은 등급(멱등) ----
def test_same_level_is_idempotent_and_changes_nothing(service, conn, repo):
    _active(service, 2)
    before = repo.get(DID)
    assert service.change_access_level(DID, 2, ADMIN_PW) is None
    assert repo.get(DID) == before and not conn.in_transaction


def test_same_level_with_wrong_password_is_mismatch(conn, repo):
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.change_access_level(DID, 2, "wrong")
    assert repo.get(DID) == before


# ---- 거절 ----
def test_pending_is_rejected_and_nothing_changes(service, conn, repo):
    service.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(DeviceNotActive) as exc:
        service.change_access_level(DID, 2, ADMIN_PW)
    assert "승인할 때" in str(exc.value) and "change_access_level" not in str(exc.value)   # 화면에 나갈 수 있다
    assert repo.get(DID) == before and not conn.in_transaction


def test_suspended_is_rejected_and_nothing_changes(service, conn, repo):
    _active(service, 2)
    service.suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    with pytest.raises(DeviceNotActive):
        service.change_access_level(DID, 3, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


def test_suspended_with_same_level_is_rejected_not_idempotent(service, conn, repo):
    _active(service, 2)
    service.suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    with pytest.raises(DeviceNotActive):                     # 등급이 같아도 상태 검사가 먼저(멱등 성공으로 숨기지 않는다)
        service.change_access_level(DID, 2, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


def test_unregistered_raises_not_registered(service, conn):
    with pytest.raises(DeviceNotRegistered):
        service.change_access_level(DID, 2, ADMIN_PW)
    assert not conn.in_transaction


def test_unregistered_message_has_no_internal_method_name(service):
    with pytest.raises(DeviceNotRegistered) as exc:
        service.change_access_level(DID, 2, ADMIN_PW)
    assert "등록되어 있지 않습니다" in str(exc.value) and "change_access_level" not in str(exc.value)   # 화면에 나갈 수 있다


def test_contradictory_state_after_refusal_is_runtime_error(conn, repo):
    class Refusing(DeviceRepository):
        def set_access_level(self, device_id, access_level):    # 거부했는데 ACTIVE이고 등급도 다른 모순
            return False

    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(True))
    _active(svc, 2)
    before = repo.get(DID)
    svc._devices = Refusing(conn)
    with pytest.raises(RuntimeError):
        svc.change_access_level(DID, 3, ADMIN_PW)
    assert not conn.in_transaction and repo.get(DID) == before


def test_domain_errors_are_independent_of_value_runtime_lookup_errors():
    assert not issubclass(DeviceNotActive, (ValueError, RuntimeError, LookupError))


# ---- 관리자 암호 ----
def test_wrong_admin_password_changes_nothing(conn, repo):
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    verifier = FakeVerifier(False, conn)
    with pytest.raises(AdminPasswordMismatch):
        DeviceRegistryService(conn, admin_verifier=verifier).change_access_level(DID, 3, "wrong")
    assert verifier.calls == ["wrong"] and repo.get(DID) == before


def test_password_checked_before_existence_and_state(conn):
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.change_access_level(DID, 2, "wrong")             # 미등록이어도 암호 불일치가 먼저


def test_password_checked_without_open_transaction_and_verbatim(service, conn, verifier):
    _active(service)
    verifier.calls.clear()
    verifier.in_tx.clear()
    service.change_access_level(DID, 3, "  Pw 1  ")
    assert verifier.calls == ["  Pw 1  "] and verifier.in_tx == [False]


def test_no_verifier_configured_is_runtime_error(conn, repo):
    svc = DeviceRegistryService(conn)
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    with pytest.raises(RuntimeError):
        svc.change_access_level(DID, 3, ADMIN_PW)
    assert repo.get(DID) == before


def test_verifier_error_propagates_without_db_change(conn, repo):
    class Boom:
        def verify_password(self, password):
            raise sqlite3.OperationalError("settings db locked")

    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    with pytest.raises(sqlite3.OperationalError):
        DeviceRegistryService(conn, admin_verifier=Boom()).change_access_level(DID, 3, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


# ---- 입력 ----
@pytest.mark.parametrize("level", [0, 4, -1, True, False, "2", None, 2.0, b"2"],
                         ids=["0", "4", "neg", "True", "False", "str", "None", "float", "bytes"])
def test_invalid_level_is_value_error_before_verifier_and_db_unchanged(conn, repo, level):
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    verifier = FakeVerifier(True)
    with pytest.raises(ValueError):
        DeviceRegistryService(conn, admin_verifier=verifier).change_access_level(DID, level, ADMIN_PW)
    assert verifier.calls == [] and repo.get(DID) == before


@pytest.mark.parametrize(
    "args",
    [("not-a-uuid", 2, ADMIN_PW), (DID.upper(), 2, ADMIN_PW), (None, 2, ADMIN_PW), (DID, 2, ""), (DID, 2, None), (DID, 2, b"pw")],
    ids=["id-bad", "id-upper", "id-none", "pw-empty", "pw-none", "pw-bytes"],
)
def test_invalid_id_or_password_is_value_error_before_verifier(conn, args):
    verifier = FakeVerifier(True)
    with pytest.raises(ValueError):
        DeviceRegistryService(conn, admin_verifier=verifier).change_access_level(*args)
    assert verifier.calls == []


def test_bad_level_is_reported_before_bad_device_id_and_bad_password(service):
    with pytest.raises(ValueError, match="access_level"):
        service.change_access_level("not-a-uuid", 9, "")


def test_bad_id_is_reported_before_bad_password(service):
    with pytest.raises(ValueError, match="device_id"):
        service.change_access_level("not-a-uuid", 2, "")


# ---- 트랜잭션 ----
def test_open_transaction_is_rejected_before_verifier(service, conn, repo, verifier):
    _active(service)
    verifier.calls.clear()
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(RuntimeError):
        service.change_access_level(DID, 3, ADMIN_PW)
    assert conn.in_transaction and repo.get(DID).device_name == "미커밋" and verifier.calls == []
    assert repo.get(DID).access_level == 2


class _CommitFails:
    def __init__(self, real, exc):
        self._real, self._exc = real, exc

    def commit(self):
        raise self._exc

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("exc", [sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()], ids=["sqlite", "kbint"])
def test_commit_failure_rolls_back(conn, repo, exc, caplog):
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)))
    before = repo.get(DID)
    svc = DeviceRegistryService(_CommitFails(conn, exc), admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO), pytest.raises(type(exc)):
        svc.change_access_level(DID, 3, ADMIN_PW)
    assert not conn.in_transaction and repo.get(DID) == before
    assert "권한 등급 변경 device_id" not in caplog.text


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
    svc0 = DeviceRegistryService(conn, admin_verifier=FakeVerifier(True))
    _active(svc0, 2)
    spy = _Spy(conn)
    svc = DeviceRegistryService(spy, admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    svc.change_access_level(DID, 3, ADMIN_PW)
    assert spy.calls == ["commit"]
    spy.calls.clear()
    svc.change_access_level(DID, 3, ADMIN_PW)
    assert spy.calls == ["rollback"]


def test_second_connection_sees_committed_change_and_last_value_wins(tmp_path, schema_sql):
    # 순차 호출이라 직렬화 자체는 드러나지 않는다. 한 연결의 커밋을 다른 연결이 보고 이어서 바꾸는지만 고정한다.
    path = tmp_path / "s.sqlite3"
    a, b = connect_database(path), connect_database(path)
    try:
        a.executescript(schema_sql)
        _active(DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)), 1)
        DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)).change_access_level(DID, 2, ADMIN_PW)
        DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b)).change_access_level(DID, 3, ADMIN_PW)
        assert DeviceRepository(a).get(DID).access_level == 3
        DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b)).change_access_level(DID, 3, ADMIN_PW)   # 멱등
        assert not a.in_transaction and not b.in_transaction
    finally:
        a.close()
        b.close()


def test_suspend_committed_by_other_connection_makes_later_change_rejected(tmp_path, schema_sql):
    path = tmp_path / "s2.sqlite3"
    a, b = connect_database(path), connect_database(path)
    try:
        a.executescript(schema_sql)
        _active(DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)), 2)
        DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)).suspend(DID, ADMIN_PW)
        with pytest.raises(DeviceNotActive):
            DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b)).change_access_level(DID, 3, ADMIN_PW)
        assert DeviceRepository(b).get(DID).access_level == 2 and not b.in_transaction
    finally:
        a.close()
        b.close()


# ---- 로그 ----
def test_log_has_ids_and_levels_but_no_secrets(service, conn, caplog):
    token = _active(service, 3)
    with caplog.at_level(logging.DEBUG):
        service.change_access_level(DID, 1, ADMIN_PW)
        service.change_access_level(DID, 1, ADMIN_PW)           # 멱등 경로도
    assert DID in caplog.text and caplog.text.count("권한 등급 변경 device_id") == 1
    for leak in (ADMIN_PW, token, hash_credential(token), SECRET, hash_credential(SECRET)):
        assert leak not in caplog.text


def test_log_levels_info_on_success_with_applied_level_debug_on_idempotent(service, conn, repo, caplog):
    _active(service, 3)
    repo.record_sync_complete(DID, 3, 5, False)
    conn.commit()

    def records():
        return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == LOGGER]

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        caplog.clear()
        service.change_access_level(DID, 1, ADMIN_PW)
        first = records()
        caplog.clear()
        service.change_access_level(DID, 1, ADMIN_PW)
        second = records()
    assert len(first) == 1 and first[0][0] == logging.INFO
    assert DID in first[0][1] and "access_level=1" in first[0][1] and "applied_level=3" in first[0][1]
    assert len(second) == 1 and second[0][0] == logging.DEBUG and DID in second[0][1]


def test_idempotent_debug_log_has_device_id_and_level(service, caplog):
    _active(service, 3)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        caplog.clear()
        service.change_access_level(DID, 3, ADMIN_PW)           # 처음부터 같은 등급: 멱등 경로만 탄다
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.DEBUG]
    assert len(messages) == 1 and DID in messages[0] and "access_level=3" in messages[0]


# ---- 실제 AdminAuthService 통합 ----
def test_with_real_admin_auth_service(conn, schema_sql):
    admin_conn = connect_database(":memory:")
    admin_conn.executescript(schema_sql)
    auth = AdminAuthService(ServerSettingsRepository(admin_conn))
    svc = DeviceRegistryService(conn, admin_verifier=auth)
    _active(DeviceRegistryService(conn, admin_verifier=FakeVerifier(True)), 2)
    with pytest.raises(AdminPasswordMismatch):          # 암호 설정 전
        svc.change_access_level(DID, 3, ADMIN_PW)
    auth.initialize_password(ADMIN_PW)
    with pytest.raises(AdminPasswordMismatch):
        svc.change_access_level(DID, 3, "Wrong1234")
    svc.change_access_level(DID, 3, ADMIN_PW)
    assert DeviceRepository(conn).get(DID).access_level == 3
    admin_conn.close()
