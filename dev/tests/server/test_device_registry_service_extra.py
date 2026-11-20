"""S-21 변이 시험에서 살아남은 변이를 잡는 보강 시험: 설계 상수, 제어문자, 예외·commit 실패 rollback, 메시지 비노출."""
from __future__ import annotations

import sqlite3

import pytest

from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import (
    DeviceRegistryService,
    RegistrationSecretMismatch,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64


@pytest.fixture
def service(conn: sqlite3.Connection) -> DeviceRegistryService:
    return DeviceRegistryService(conn)


def _count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]


# 상수를 import해 쓰면 상수 자체가 바뀐 변이를 못 잡는다. 설계값(32~512, 1~64)을 숫자로 고정한다.
@pytest.mark.parametrize(
    "name, secret, ok",
    [
        ("n", "a" * 31, False),
        ("n", "a" * 32, True),
        ("n", "a" * 512, True),
        ("n", "a" * 513, False),
        ("가" * 64, SECRET, True),
        ("가" * 65, SECRET, False),
    ],
    ids=["secret-31", "secret-32", "secret-512", "secret-513", "name-64", "name-65"],
)
def test_design_limits_as_literals(service, conn, name, secret, ok):
    if ok:
        assert service.request_registration(DID, name, secret) == DeviceStatus.PENDING
        assert _count(conn) == 1
    else:
        with pytest.raises(ValueError):
            service.request_registration(DID, name, secret)
        assert _count(conn) == 0


# 길이는 strip하지 않은 원문으로 센다.
def test_secret_length_counts_surrounding_spaces(service, conn):
    secret = " " + "a" * 31                       # 원문 32자, strip하면 31자
    service.request_registration(DID, "n", secret)
    assert DeviceRepository(conn).get(DID).reg_secret_hash == hash_credential(secret)
    with pytest.raises(ValueError):
        service.request_registration(DID, "n", "a" * 512 + " ")   # 원문 513자


# 공백이 붙은 비밀값으로 같은 요청을 다시 보내면 멱등이어야 한다(비교 때도 가공하지 않음).
def test_retry_with_spaced_secret_is_idempotent(service, conn):
    secret = " " + "a" * 40 + " "
    service.request_registration(DID, "n", secret)
    before = DeviceRepository(conn).get(DID)
    assert service.request_registration(DID, "n", secret) == DeviceStatus.PENDING
    assert DeviceRepository(conn).get(DID) == before


# 0x00~0x1f 전 범위(탭·CR·ESC 등)를 거부한다.
@pytest.mark.parametrize("ch", ["\t", "\r", "\x01", "\x0b", "\x1b", "\x1f"])
def test_all_c0_control_chars_rejected(service, conn, ch):
    with pytest.raises(ValueError):
        service.request_registration(DID, f"a{ch}b", SECRET)
    assert _count(conn) == 0


# 반환 형식은 str이 아니라 DeviceStatus.
def test_returns_device_status_instance(service):
    result = service.request_registration(DID, "n", SECRET)
    assert type(result) is DeviceStatus


# 해시 일부(앞 8자 등)도 메시지에 나오면 안 된다.
def test_mismatch_message_has_no_hash_fragment(service):
    service.request_registration(DID, "단말1", SECRET)
    with pytest.raises(RegistrationSecretMismatch) as exc:
        service.request_registration(DID, "단말1", OTHER_SECRET)
    text = str(exc.value)
    for h in (hash_credential(SECRET), hash_credential(OTHER_SECRET)):
        for i in range(len(h) - 7):
            assert h[i:i + 8] not in text


# Exception이 아닌 BaseException(KeyboardInterrupt 등)에도 rollback한다.
def test_base_exception_rolls_back(service, conn, monkeypatch):
    def boom(*a, **k):
        conn.execute(
            "INSERT INTO devices(device_id, device_name, status, reg_secret_hash, registered_at) "
            "VALUES ('x','x','PENDING','h','t')"
        )
        raise KeyboardInterrupt

    monkeypatch.setattr(service._devices, "register", boom)
    with pytest.raises(KeyboardInterrupt):
        service.request_registration(DID, "n", SECRET)
    assert not conn.in_transaction
    assert _count(conn) == 0


# commit 자체가 실패해도 rollback한 상태로 돌아온다(모듈 규칙).
class _CommitFails:
    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def commit(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_commit_failure_rolls_back(conn):
    svc = DeviceRegistryService(_CommitFails(conn))  # type: ignore[arg-type]
    with pytest.raises(sqlite3.OperationalError):
        svc.request_registration(DID, "n", SECRET)
    assert not conn.in_transaction
    assert _count(conn) == 0


# UTF-8로 인코딩할 수 없는 비밀값(짝 없는 서로게이트, JSON "\ud800"으로 들어올 수 있음)은
# ValueError로 거부하고 아무것도 쓰지 않는다.
def test_lone_surrogate_secret_rejected(service, conn):
    with pytest.raises(ValueError):
        service.request_registration(DID, "n", "a" * 40 + "\ud800")
    assert _count(conn) == 0
    assert not conn.in_transaction
