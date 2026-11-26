"""reset_credential·suspend 변이 시험에서 살아남은 변이를 잡는 보강 시험: 검사 순서, 연결 미사용, 예외 계층, 기존 삭제 지시 보존."""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.server.devices.device_registry_service import (
    AdminPasswordMismatch,
    DeviceNotActive,
    DeviceNotRegistered,
    DeviceRegistryService,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
ADMIN_PW = "Admin1234"


class FakeVerifier:
    def __init__(self, ok: bool = True, probe=None) -> None:
        self.ok, self.probe, self.calls, self.seen = ok, probe, [], []

    def verify_password(self, password: str) -> bool:
        self.calls.append(password)
        if self.probe is not None:
            self.seen.append(self.probe())
        return self.ok


class _CountingConn:
    """서비스 연결 대리. execute 호출을 기록한다."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real, self.executed = real, []

    def execute(self, sql, *args):
        self.executed.append(sql)
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _CommitFails:
    def __init__(self, real):
        self._real = real

    def commit(self):
        raise sqlite3.OperationalError("disk I/O error")

    def __getattr__(self, name):
        return getattr(self._real, name)


def _issued(conn, device_id=DID):
    svc = DeviceRegistryService(conn)
    svc.request_registration(device_id, "단말", SECRET)
    DeviceRepository(conn).approve(device_id, "승인", 2)
    conn.commit()
    return svc.issue_credential(device_id, SECRET).device_token


# ---- 순서: 입력 검사 → 검증기 None → 열린 트랜잭션 → 암호 ----
@pytest.mark.parametrize("args", [("not-a-uuid", ADMIN_PW), (DID, ""), (DID, None)])
def test_p1_input_checked_before_missing_verifier(conn, args):
    """[S01] 검증기가 없어도 형식 오류가 먼저 ValueError."""
    with pytest.raises(ValueError):
        DeviceRegistryService(conn).reset_credential(*args)


@pytest.mark.parametrize("args", [("not-a-uuid", ADMIN_PW), (DID, "")])
def test_p2_input_checked_before_open_transaction(conn, args):
    """[S02] 열린 트랜잭션이 있어도 형식 오류가 먼저 ValueError, 호출자 쓰기는 그대로."""
    _issued(conn)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(ValueError):
        DeviceRegistryService(conn, admin_verifier=FakeVerifier()).reset_credential(*args)
    assert conn.in_transaction


def test_p3_missing_verifier_reported_before_open_transaction(conn):
    """[S03] 검증기 None 검사가 열린 트랜잭션 검사보다 먼저(설정 오류를 먼저 알린다)."""
    _issued(conn)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    with pytest.raises(RuntimeError, match="확인기"):
        DeviceRegistryService(conn).reset_credential(DID, ADMIN_PW)
    assert conn.in_transaction


def test_p4_no_query_on_service_connection_before_password(conn):
    """[S10] 암호 확인 전에는 서비스 연결로 어떤 조회도 하지 않는다."""
    _issued(conn)
    proxy = _CountingConn(conn)
    verifier = FakeVerifier(True, probe=lambda: list(proxy.executed))
    DeviceRegistryService(proxy, admin_verifier=verifier).reset_credential(DID, ADMIN_PW)  # type: ignore[arg-type]
    assert verifier.seen == [[]]
    assert proxy.executed  # 그 뒤에는 실제로 갱신했다


def test_p4b_wrong_password_never_touches_service_connection(conn):
    """[S10] 암호가 틀리면 서비스 연결은 한 번도 쓰이지 않는다."""
    proxy = _CountingConn(conn)
    with pytest.raises(AdminPasswordMismatch):
        DeviceRegistryService(proxy, admin_verifier=FakeVerifier(False)).reset_credential(DID, "x")  # type: ignore[arg-type]
    assert proxy.executed == []


def test_p5_no_success_log_when_commit_fails(conn, caplog):
    """[S25] commit이 실패하면 성공 로그를 남기지 않는다."""
    _issued(conn)
    svc = DeviceRegistryService(_CommitFails(conn), admin_verifier=FakeVerifier())  # type: ignore[arg-type]
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(sqlite3.OperationalError):
            svc.reset_credential(DID, ADMIN_PW)
    assert "토큰 재설정" not in caplog.text


def test_p6_whitespace_only_password_goes_to_verifier(conn):
    """[S29] 비어 있지 않은 str이면 공백뿐이어도 형식 오류가 아니라 검증기 판정에 맡긴다."""
    verifier = FakeVerifier(False)
    with pytest.raises(AdminPasswordMismatch):
        DeviceRegistryService(conn, admin_verifier=verifier).reset_credential(DID, "   ")
    assert verifier.calls == ["   "]


def test_p7_domain_errors_are_not_value_or_runtime_errors():
    """[S38] 라우트가 ValueError→422 INVALID_INPUT 같은 일반 매핑에 잘못 걸리지 않도록 계층을 고정한다."""
    for exc in (AdminPasswordMismatch, DeviceNotActive, DeviceNotRegistered):
        assert not issubclass(exc, (ValueError, RuntimeError, LookupError))


# ---- suspend: 토큰·heartbeat 기록·동기화 기록이 모두 없으면 wipe_required=0, wipe_seq 불변(명세 고정) ----
def test_p8_suspend_without_token_or_record_keeps_existing_wipe_instruction(conn):
    """토큰·heartbeat 기록(last_seen_at)·동기화 기록이 모두 없으면 새 지시는 올리지 않되, 이미 걸린 삭제 지시(wipe_required=1, wipe_seq)는 지우지 않는다.
    (사용 중지 → 재승인 → 수령 전 재설정 → 다시 사용 중지)"""
    repo = DeviceRepository(conn)
    repo.register("d1", "n", "h")
    repo.approve("d1", "n", 2)
    repo.claim_credential("d1", "tok")
    repo.suspend("d1")                      # 토큰 있음 → wipe_required=1, seq=1
    repo.approve("d1", "n", 2)              # ACTIVE, wipe_required=1 유지
    repo.reset_credential("d1")             # 토큰 NULL, 동기화 기록 없음
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert (rec.wipe_required, rec.wipe_seq) == (True, 1)


def test_p9_suspend_without_token_or_record_raises_no_instruction(conn):
    repo = DeviceRepository(conn)
    repo.register("d1", "n", "h")
    repo.approve("d1", "n", 2)
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert (rec.wipe_required, rec.wipe_seq) == (False, 0)
