"""DeviceRegistryService.approve 시험(S-22)과 DeviceRepository.approve의 상태 조건. 실제 schema.sql과 실제 AdminAuthService를 쓴다."""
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
    DeviceAlreadyActive,
    DeviceNotActive,
    DeviceNotRegistered,
    DeviceRegistryService,
    RegistrationSecretMismatch,
)
from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint, DeviceTokenVerifier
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


def _pending(service) -> None:
    service.request_registration(DID, "등록이름", SECRET)


def _approved_with_token(service) -> str:
    _pending(service)
    service.approve(DID, "승인", 2, ADMIN_PW)
    return service.issue_credential(DID, SECRET).device_token


# ---- 상태 전이 ----
def test_pending_becomes_active_with_pickup_pending_and_no_token(service, conn, repo):
    _pending(service)
    assert service.approve(DID, "  새이름  ", 3, ADMIN_PW) is None
    rec = repo.get(DID)
    assert (rec.status, rec.device_name, rec.access_level) == ("ACTIVE", "새이름", 3)
    assert rec.credential_pickup_pending is True and rec.device_token_hash is None
    assert rec.applied_level is None and rec.synced_db_version is None
    assert not conn.in_transaction


def test_approve_then_issue_credential_hands_out_token(service):
    _pending(service)
    service.approve(DID, "승인", 1, ADMIN_PW)
    reply = service.issue_credential(DID, SECRET)
    assert reply.status is DeviceStatus.ACTIVE and reply.device_token


def test_reapprove_suspended_with_token_keeps_token_and_pickup_off(service, conn, repo):
    token = _approved_with_token(service)
    service.suspend(DID, ADMIN_PW)
    service.approve(DID, "재승인", 1, ADMIN_PW)
    rec = repo.get(DID)
    assert (rec.status, rec.device_name, rec.access_level) == ("ACTIVE", "재승인", 1)
    assert rec.device_token_hash == hash_credential(token) and rec.credential_pickup_pending is False
    assert DeviceTokenVerifier(conn).authenticate(token, DeviceEndpoint.HEARTBEAT).status is DeviceStatus.ACTIVE


def test_reapprove_suspended_without_token_requires_pickup(service, conn, repo):
    _pending(service)
    service.approve(DID, "승인", 2, ADMIN_PW)      # 토큰 수령 전에 중지
    service.suspend(DID, ADMIN_PW)
    assert repo.get(DID).device_token_hash is None
    service.approve(DID, "재승인", 2, ADMIN_PW)
    rec = repo.get(DID)
    assert rec.status == "ACTIVE" and rec.credential_pickup_pending is True and rec.device_token_hash is None


def test_reapprove_suspended_keeps_unfinished_wipe_instruction_and_sync_record(service, conn, repo):
    _approved_with_token(service)
    assert repo.record_sync_complete(DID, 2, 5, False)
    conn.commit()
    service.suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    assert before.wipe_required and before.wipe_seq == 1
    service.approve(DID, "재승인", 3, ADMIN_PW)
    after = repo.get(DID)
    assert after == replace(before, status="ACTIVE", device_name="재승인", access_level=3)
    assert (after.wipe_required, after.wipe_seq, after.applied_level, after.synced_db_version) == (True, 1, 2, 5)


def test_suspend_approve_roundtrip_keeps_wipe_seq_and_next_suspend_bumps(service, conn, repo):
    _approved_with_token(service)
    service.suspend(DID, ADMIN_PW)
    service.approve(DID, "재승인", 2, ADMIN_PW)
    assert repo.get(DID).wipe_seq == 1
    service.suspend(DID, ADMIN_PW)
    assert repo.get(DID).wipe_seq == 2


# ---- 이미 ACTIVE(A안: 같은 값은 멱등, 다르면 거절) ----
@pytest.mark.parametrize("with_token", [False, True], ids=["pickup-pending", "token-held"])
def test_active_same_values_is_idempotent_and_changes_nothing(service, conn, repo, with_token):
    if with_token:
        _approved_with_token(service)
    else:
        _pending(service)
        service.approve(DID, "승인", 2, ADMIN_PW)
    before = repo.get(DID)
    assert service.approve(DID, "  승인  ", 2, ADMIN_PW) is None      # 앞뒤 공백만 다른 이름도 같은 값
    assert repo.get(DID) == before
    assert before.credential_pickup_pending is (not with_token)
    assert not conn.in_transaction


def test_active_different_name_is_rejected_and_nothing_changes(service, conn, repo):
    _approved_with_token(service)
    before = repo.get(DID)
    with pytest.raises(DeviceAlreadyActive) as exc:
        service.approve(DID, "다른이름", 2, ADMIN_PW)
    assert "이름" in str(exc.value)
    assert repo.get(DID) == before and not conn.in_transaction


def test_active_different_level_is_rejected_with_pointer_to_access_level_change(service, conn, repo):
    _approved_with_token(service)
    before = repo.get(DID)
    with pytest.raises(DeviceAlreadyActive) as exc:
        service.approve(DID, "승인", 3, ADMIN_PW)
    assert "권한 수정" in str(exc.value) and "change_access_level" not in str(exc.value)   # 메시지는 화면에 그대로 나갈 수 있다
    assert repo.get(DID) == before and not conn.in_transaction


def test_active_after_repository_level_change_rejects_original_level(service, conn, repo):
    _approved_with_token(service)
    assert repo.set_access_level(DID, 3)       # S-24 구현 전이라 저장소로 흉내 낸다
    conn.commit()
    with pytest.raises(DeviceAlreadyActive):
        service.approve(DID, "승인", 2, ADMIN_PW)
    assert repo.get(DID).access_level == 3


def test_already_active_error_is_independent_exception():
    # 라우트가 서비스 예외를 차례로 잡을 때 404·403 등으로 잘못 바뀌지 않게 다른 도메인 예외의 하위가 아니어야 한다
    assert DeviceAlreadyActive.__bases__ == (Exception,)
    assert not issubclass(
        DeviceAlreadyActive,
        (ValueError, RuntimeError, LookupError, DeviceNotRegistered, DeviceNotActive,
         AdminPasswordMismatch, RegistrationSecretMismatch),
    )


def test_active_name_differing_only_in_case_is_rejected(service, conn, repo):
    _pending(service)
    service.approve(DID, "Pi-A", 2, ADMIN_PW)
    with pytest.raises(DeviceAlreadyActive):
        service.approve(DID, "pi-a", 2, ADMIN_PW)
    assert repo.get(DID).device_name == "Pi-A" and not conn.in_transaction


def test_second_connection_with_different_value_is_rejected_and_first_value_stays(tmp_path, schema_sql):
    path = tmp_path / "a.sqlite3"
    a, b = connect_database(path), connect_database(path)
    try:
        a.executescript(schema_sql)
        DeviceRegistryService(a).request_registration(DID, "단말", SECRET)
        DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a)).approve(DID, "먼저", 1, ADMIN_PW)
        svc_b = DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b))
        svc_b.approve(DID, "먼저", 1, ADMIN_PW)                     # 같은 값: 멱등
        with pytest.raises(DeviceAlreadyActive):
            svc_b.approve(DID, "나중", 3, ADMIN_PW)                 # 다른 값: 거절
        rec = DeviceRepository(a).get(DID)
        assert (rec.device_name, rec.access_level) == ("먼저", 1)
        assert not a.in_transaction and not b.in_transaction
    finally:
        a.close()
        b.close()


def test_stale_approve_after_suspend_reactivates_device(tmp_path, schema_sql):
    # 알려진 한계를 고정한다: 낡은 화면의 승인은 그사이 사용 중지된 단말기를 다시 ACTIVE로 되돌린다(12장 팀 확인 항목).
    path = tmp_path / "s.sqlite3"
    a, b = connect_database(path), connect_database(path)
    try:
        a.executescript(schema_sql)
        svc_a = DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a))
        svc_a.request_registration(DID, "단말", SECRET)
        svc_a.approve(DID, "승인", 2, ADMIN_PW)
        svc_a.suspend(DID, ADMIN_PW)
        DeviceRegistryService(b, admin_verifier=FakeVerifier(True, b)).approve(DID, "낡은화면", 2, ADMIN_PW)
        assert DeviceRepository(a).get(DID).status == "ACTIVE"
    finally:
        a.close()
        b.close()


# ---- 거절·순서 ----
def test_unregistered_raises_not_registered(service, conn):
    with pytest.raises(DeviceNotRegistered):
        service.approve(DID, "이름", 2, ADMIN_PW)
    assert not conn.in_transaction


def test_wrong_admin_password_changes_nothing(conn, repo):
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    verifier = FakeVerifier(False, conn)
    with pytest.raises(AdminPasswordMismatch):
        DeviceRegistryService(conn, admin_verifier=verifier).approve(DID, "이름", 2, "wrong")
    assert verifier.calls == ["wrong"] and repo.get(DID) == before and before.status == "PENDING"


def test_password_checked_before_existence_and_active_state(service, conn):
    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(False))
    with pytest.raises(AdminPasswordMismatch):
        svc.approve(DID, "이름", 2, "wrong")                     # 미등록이어도 암호 불일치가 먼저
    _approved_with_token(service)
    with pytest.raises(AdminPasswordMismatch):
        svc.approve(DID, "다른이름", 3, "wrong")                 # 이미 ACTIVE에 다른 값이어도 암호가 먼저


def test_password_checked_without_open_transaction_and_verbatim(service, conn, verifier):
    _pending(service)
    service.approve(DID, "이름", 2, "  Pw 1  ")
    assert verifier.calls == ["  Pw 1  "] and verifier.in_tx == [False]


def test_no_verifier_configured_is_runtime_error(conn, repo):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(RuntimeError):
        svc.approve(DID, "이름", 2, ADMIN_PW)
    assert repo.get(DID) == before


@pytest.mark.parametrize("suspended", [False, True], ids=["pending", "suspended"])
def test_unexpected_status_after_refusal_is_runtime_error(conn, repo, suspended):
    class Refusing(DeviceRepository):
        def approve(self, device_id, device_name, access_level):   # 저장소가 거부했는데 상태는 PENDING·SUSPENDED인 모순
            return False

    svc = DeviceRegistryService(conn, admin_verifier=FakeVerifier(True))
    svc.request_registration(DID, "단말", SECRET)
    if suspended:
        svc.approve(DID, "승인", 2, ADMIN_PW)
        svc.suspend(DID, ADMIN_PW)
    before = repo.get(DID)
    svc._devices = Refusing(conn)
    with pytest.raises(RuntimeError):
        svc.approve(DID, "이름", 2, ADMIN_PW)
    assert not conn.in_transaction and repo.get(DID) == before


# ---- 입력 검사 ----
@pytest.mark.parametrize(
    "name", ["", "   ", "a" * 65, "줄\n바꿈", "탭\t이름", "\x00", None, 123, b"x"],
    ids=["empty", "blank", "65chars", "newline", "tab", "nul", "none", "int", "bytes"],
)
def test_bad_device_name_is_value_error_before_verifier_and_db(conn, repo, name):
    verifier = FakeVerifier(True)
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    svc.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(ValueError):
        svc.approve(DID, name, 2, ADMIN_PW)
    assert verifier.calls == [] and repo.get(DID) == before


@pytest.mark.parametrize(
    "level", [0, 4, -1, True, False, None, "2", 2.0, 2.5, b"2"],
    ids=["zero", "four", "neg", "true", "false", "none", "str", "float-2.0", "float-2.5", "bytes"],
)
def test_bad_access_level_is_value_error_before_verifier_and_db(conn, repo, level):
    verifier = FakeVerifier(True)
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    svc.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(ValueError):
        svc.approve(DID, "이름", level, ADMIN_PW)
    assert verifier.calls == [] and repo.get(DID) == before


@pytest.mark.parametrize(
    "args",
    [("not-a-uuid", ADMIN_PW), (DID.upper(), ADMIN_PW), (None, ADMIN_PW), (DID, ""), (DID, None), (DID, b"pw")],
    ids=["id-bad", "id-upper", "id-none", "pw-empty", "pw-none", "pw-bytes"],
)
def test_invalid_id_or_password_is_value_error_before_verifier(conn, args):
    verifier = FakeVerifier(True)
    svc = DeviceRegistryService(conn, admin_verifier=verifier)
    with pytest.raises(ValueError):
        svc.approve(args[0], "이름", 2, args[1])
    assert verifier.calls == []


def test_valid_levels_one_to_three_all_accepted(service, repo):
    for index, level in enumerate((1, 2, 3)):
        device_id = f"123e4567-e89b-42d3-a456-42661417400{index}"
        service.request_registration(device_id, "단말", SECRET)
        service.approve(device_id, "이름", level, ADMIN_PW)
        assert repo.get(device_id).access_level == level


# ---- 트랜잭션 ----
def test_open_transaction_is_rejected_before_verifier(service, conn, repo, verifier):
    _pending(service)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(RuntimeError):
        service.approve(DID, "이름", 2, ADMIN_PW)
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
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    svc = DeviceRegistryService(_CommitFails(conn, exc), admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO), pytest.raises(type(exc)):
        svc.approve(DID, "이름", 2, ADMIN_PW)
    assert not conn.in_transaction and repo.get(DID) == before
    assert "단말기 승인 device_id" not in caplog.text


def test_verifier_error_propagates_without_db_change(conn, repo):
    class Boom:
        def verify_password(self, password):
            raise sqlite3.OperationalError("settings db locked")

    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    with pytest.raises(sqlite3.OperationalError):
        DeviceRegistryService(conn, admin_verifier=Boom()).approve(DID, "이름", 2, ADMIN_PW)
    assert repo.get(DID) == before and not conn.in_transaction


def test_commit_is_visible_from_other_connection(tmp_path, schema_sql):
    path = tmp_path / "v.sqlite3"
    a = connect_database(path)
    a.executescript(schema_sql)
    svc = DeviceRegistryService(a, admin_verifier=FakeVerifier(True, a))
    svc.request_registration(DID, "단말", SECRET)
    svc.approve(DID, "이름", 2, ADMIN_PW)
    b = connect_database(path)
    try:
        assert DeviceRepository(b).get(DID).status == "ACTIVE"
    finally:
        b.close()
        a.close()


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
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    spy = _Spy(conn)
    svc = DeviceRegistryService(spy, admin_verifier=FakeVerifier(True))  # type: ignore[arg-type]
    svc.approve(DID, "이름", 2, ADMIN_PW)
    assert spy.calls == ["commit"]
    spy.calls.clear()
    svc.approve(DID, "이름", 2, ADMIN_PW)
    assert spy.calls == ["rollback"]


# ---- 로그 ----
def test_log_levels_info_on_success_debug_on_idempotent(service, conn, caplog):
    logger_name = "ondevice_rag.server.devices.device_registry_service"
    _pending(service)

    def records():
        return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == logger_name]

    with caplog.at_level(logging.DEBUG, logger=logger_name):
        caplog.clear()
        service.approve(DID, "이름", 2, ADMIN_PW)
        first = records()
        caplog.clear()
        service.approve(DID, "이름", 2, ADMIN_PW)
        second = records()
    assert len(first) == 1 and first[0][0] == logging.INFO and DID in first[0][1]
    assert len(second) == 1 and second[0][0] == logging.DEBUG and DID in second[0][1]


def test_log_has_device_id_but_no_secrets(service, conn, caplog):
    _pending(service)
    with caplog.at_level(logging.DEBUG):
        service.approve(DID, "이름", 2, ADMIN_PW)
        service.approve(DID, "이름", 2, ADMIN_PW)
    assert DID in caplog.text
    for leak in (ADMIN_PW, SECRET, hash_credential(SECRET)):
        assert leak not in caplog.text


def test_log_has_no_token_or_hash_for_device_holding_token(service, conn, caplog):
    token = _approved_with_token(service)
    with caplog.at_level(logging.DEBUG):
        service.approve(DID, "승인", 2, ADMIN_PW)       # 멱등 경로
        service.suspend(DID, ADMIN_PW)
        service.approve(DID, "재승인", 2, ADMIN_PW)     # 성공 경로(토큰 유지)
    assert DID in caplog.text
    for leak in (ADMIN_PW, token, hash_credential(token), SECRET, hash_credential(SECRET)):
        assert leak not in caplog.text


# ---- 실제 AdminAuthService 통합 ----
def test_with_real_admin_auth_service(conn, schema_sql):
    admin_conn = connect_database(":memory:")
    admin_conn.executescript(schema_sql)
    auth = AdminAuthService(ServerSettingsRepository(admin_conn))
    svc = DeviceRegistryService(conn, admin_verifier=auth)
    svc.request_registration(DID, "단말", SECRET)
    with pytest.raises(AdminPasswordMismatch):          # 암호 설정 전
        svc.approve(DID, "이름", 2, ADMIN_PW)
    auth.initialize_password(ADMIN_PW)
    with pytest.raises(AdminPasswordMismatch):
        svc.approve(DID, "이름", 2, "Wrong1234")
    svc.approve(DID, "이름", 2, ADMIN_PW)
    assert DeviceStatus(DeviceRepository(conn).get(DID).status) is DeviceStatus.ACTIVE
    admin_conn.close()


# ---- 저장소: 상태 조건 ----
def test_repository_approve_refuses_active_and_keeps_values(repo):
    repo.register("d1", "단말", "h")
    assert repo.approve("d1", "첫이름", 2) is True
    before = repo.get("d1")
    assert repo.approve("d1", "덮어쓰기", 3) is False
    assert repo.get("d1") == before


def test_repository_approve_refuses_active_with_token_and_keeps_pickup_state(repo):
    repo.register("d1", "단말", "h")
    repo.approve("d1", "첫이름", 2)
    repo.claim_credential("d1", "tok")
    before = repo.get("d1")
    assert repo.approve("d1", "덮어쓰기", 1) is False
    assert repo.get("d1") == before and before.credential_pickup_pending is False
