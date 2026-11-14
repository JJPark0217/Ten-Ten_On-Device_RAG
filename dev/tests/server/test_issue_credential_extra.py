"""issue_credential 변이 시험에서 살아남은 변이를 잡는 보강 시험: 순서, 잠금 대기, 예외 범위, 비밀 미노출."""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices import device_registry_service as drs
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import (
    DeviceNotRegistered,
    DeviceRegistryService,
    RegistrationSecretMismatch,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64


def _setup(path, schema_sql, *, approve=True, pickup=False, suspend=False):
    c = connect_database(path)
    c.executescript(schema_sql)
    svc = DeviceRegistryService(c)
    svc.request_registration(DID, "단말", SECRET)
    if approve:
        DeviceRepository(c).approve(DID, "승인", 2)
        c.commit()
    if pickup:
        svc.issue_credential(DID, SECRET)
    if suspend:
        DeviceRepository(c).suspend(DID)
        c.commit()
    c.close()


def _call_while_write_locked(path, secret=SECRET):
    holder = connect_database(path)
    waiter = connect_database(path, timeout=0.05)
    try:
        holder.execute("BEGIN IMMEDIATE")
        try:
            return DeviceRegistryService(waiter).issue_credential(DID, secret)
        finally:
            assert not waiter.in_transaction
    finally:
        holder.rollback()
        holder.close()
        waiter.close()


# ---- 순서: 형식 검증은 DB 조회보다 먼저 (M03) ----
@pytest.mark.parametrize("args", [("not-a-uuid", SECRET), (DID, "a" * 31), (DID, None)])
def test_invalid_input_never_touches_repository(conn, args):
    svc = DeviceRegistryService(conn)

    def boom(*_a, **_k):
        raise AssertionError("형식 검증 전에 DB를 조회했다")

    svc._devices.get = boom  # type: ignore[method-assign]
    svc._devices.claim_credential = boom  # type: ignore[method-assign]
    with pytest.raises(ValueError):
        svc.issue_credential(*args)


# ---- 읽기 전용 경로는 UPDATE를 시도하지 않는다 = 쓰기 잠금을 기다리지 않는다 (M07, M09, M10, M12, M13) ----
@pytest.mark.parametrize(
    "state, expected",
    [
        ({"approve": True, "suspend": True}, DeviceStatus.SUSPENDED),   # 수령 전 사용 중지
        ({"approve": True, "pickup": True}, DeviceStatus.ACTIVE),       # 이미 수령한 ACTIVE
        ({"approve": True, "pickup": True, "suspend": True}, DeviceStatus.SUSPENDED),
    ],
    ids=["suspended-before-pickup", "active-picked-up", "suspended-after-pickup"],
)
def test_status_only_paths_do_not_wait_for_write_lock(tmp_path, schema_sql, state, expected):
    path = tmp_path / "r.sqlite3"
    _setup(path, schema_sql, **state)
    reply = _call_while_write_locked(path)
    assert reply.status == expected and reply.device_token is None


def test_wrong_secret_on_pickup_pending_is_rejected_without_waiting_for_lock(tmp_path, schema_sql):
    path = tmp_path / "w.sqlite3"
    _setup(path, schema_sql, approve=True)
    with pytest.raises(RegistrationSecretMismatch):
        _call_while_write_locked(path, secret=OTHER_SECRET)


@pytest.mark.parametrize("secret", [SECRET, OTHER_SECRET])
@pytest.mark.parametrize("state", ["pending", "suspended", "picked-up"])
def test_claim_is_called_only_for_active_pickup_with_right_secret(conn, state, secret):
    svc = DeviceRegistryService(conn)
    repo = DeviceRepository(conn)
    svc.request_registration(DID, "단말", SECRET)
    if state != "pending":
        repo.approve(DID, "승인", 2)
        conn.commit()
    if state == "picked-up":
        svc.issue_credential(DID, SECRET)
    if state == "suspended":
        repo.suspend(DID)
        conn.commit()
    called = []
    svc._devices.claim_credential = lambda *a: called.append(a) or False  # type: ignore[method-assign]
    try:
        svc.issue_credential(DID, secret)
    except RegistrationSecretMismatch:
        assert secret == OTHER_SECRET
    assert called == []


def test_wrong_secret_never_calls_claim_even_when_pickup_pending(conn):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(conn).approve(DID, "승인", 2)
    conn.commit()
    called = []
    svc._devices.claim_credential = lambda *a: called.append(a) or True  # type: ignore[method-assign]
    with pytest.raises(RegistrationSecretMismatch):
        svc.issue_credential(DID, OTHER_SECRET)
    assert called == []


# ---- 재조회에서 레코드가 사라진 경우 (M29) ----
def test_lost_race_and_record_gone_raises_not_registered(conn):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(conn).approve(DID, "승인", 2)
    conn.commit()
    real_get = svc._devices.get
    calls = {"n": 0}

    def get_then_gone(device_id):
        calls["n"] += 1
        return real_get(device_id) if calls["n"] == 1 else None

    svc._devices.get = get_then_gone  # type: ignore[method-assign]
    svc._devices.claim_credential = lambda *a: False  # type: ignore[method-assign]
    with pytest.raises(DeviceNotRegistered):
        svc.issue_credential(DID, SECRET)
    assert not conn.in_transaction


# ---- 예외 범위: Exception이 아닌 예외·sqlite 외 예외에도 rollback (M32, M33) ----
class _CommitRaises:
    def __init__(self, real, exc):
        self._real, self._exc = real, exc

    def commit(self):
        raise self._exc

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), RuntimeError("x")], ids=["kbint", "runtime"])
def test_non_sqlite_failure_after_claim_rolls_back(conn, exc):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(conn).approve(DID, "승인", 2)
    conn.commit()
    with pytest.raises(type(exc)):
        DeviceRegistryService(_CommitRaises(conn, exc)).issue_credential(DID, SECRET)  # type: ignore[arg-type]
    assert not conn.in_transaction
    rec = DeviceRepository(conn).get(DID)
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True


# ---- 비밀 미노출 보강 (M41, M43, M45) ----
@pytest.fixture
def issued_tokens(monkeypatch):
    real = drs.secrets.token_urlsafe
    tokens: list[str] = []

    def spy(n):
        t = real(n)
        tokens.append(t)
        return t

    monkeypatch.setattr(drs.secrets, "token_urlsafe", spy)
    return tokens


def _leaks(token):
    return (token, hash_credential(token))


def test_losing_race_does_not_leak_token(conn, caplog, issued_tokens):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(conn).approve(DID, "승인", 2)
    conn.commit()
    svc._devices.claim_credential = lambda *a: False  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        reply = svc.issue_credential(DID, SECRET)
    assert reply.device_token is None
    assert len(issued_tokens) == 1
    for leak in _leaks(issued_tokens[0]):
        assert leak not in caplog.text


def test_commit_failure_does_not_leak_token(conn, caplog, issued_tokens):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    DeviceRepository(conn).approve(DID, "승인", 2)
    conn.commit()
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(sqlite3.OperationalError) as exc:
            DeviceRegistryService(
                _CommitRaises(conn, sqlite3.OperationalError("disk I/O error"))
            ).issue_credential(DID, SECRET)  # type: ignore[arg-type]
    assert len(issued_tokens) == 1
    text = caplog.text + str(exc.value) + repr(exc.value)
    for leak in _leaks(issued_tokens[0]):
        assert leak not in text


def test_mismatch_message_has_no_secret_or_any_hash(conn):
    svc = DeviceRegistryService(conn)
    svc.request_registration(DID, "단말", SECRET)
    with pytest.raises(RegistrationSecretMismatch) as exc:
        svc.issue_credential(DID, OTHER_SECRET)
    text = str(exc.value) + repr(exc.value)
    for leak in (SECRET, OTHER_SECRET, hash_credential(SECRET), hash_credential(OTHER_SECRET)):
        assert leak not in text
