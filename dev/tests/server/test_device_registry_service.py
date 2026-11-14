"""DeviceRegistryService.request_registration 시험 (S-21). 실제 schema.sql을 적용한다."""
from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import uuid

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import (
    DEVICE_NAME_MAX_LENGTH,
    REG_SECRET_MAX_LENGTH,
    REG_SECRET_MIN_LENGTH,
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


# ---- hash_credential ----
def test_hash_is_sha256_hex_of_utf8():
    assert hash_credential("한글 secret") == hashlib.sha256("한글 secret".encode("utf-8")).hexdigest()
    assert len(hash_credential("x")) == 64
    assert hash_credential("x") == hash_credential("x")
    assert hash_credential("x") != hash_credential("x ")   # 가공하지 않음


# ---- 정상 등록 ----
def test_new_device_is_pending_with_hashed_secret(service, conn):
    assert service.request_registration(DID, "단말1", SECRET) == DeviceStatus.PENDING
    rec = DeviceRepository(conn).get(DID)
    assert rec.status == "PENDING"
    assert rec.device_name == "단말1"
    assert rec.reg_secret_hash == hashlib.sha256(SECRET.encode()).hexdigest()
    assert SECRET not in str(rec)
    assert rec.device_token_hash is None and rec.wipe_required is False


def test_device_name_is_stripped(service, conn):
    service.request_registration(DID, "  단말1  ", SECRET)
    assert DeviceRepository(conn).get(DID).device_name == "단말1"


def test_commit_visible_from_other_connection(tmp_path, schema_sql):
    path = tmp_path / "s.sqlite3"
    a = connect_database(path)
    a.executescript(schema_sql)
    DeviceRegistryService(a).request_registration(DID, "단말1", SECRET)
    assert not a.in_transaction
    b = connect_database(path)
    try:
        assert DeviceRepository(b).get(DID) is not None
    finally:
        b.close()
        a.close()


# ---- 재요청(멱등) ----
def test_same_request_again_is_idempotent(service, conn):
    service.request_registration(DID, "단말1", SECRET)
    before = DeviceRepository(conn).get(DID)
    assert service.request_registration(DID, "단말1", SECRET) == DeviceStatus.PENDING
    assert _count(conn) == 1
    assert DeviceRepository(conn).get(DID) == before


def test_retry_with_other_name_keeps_name(service, conn):
    service.request_registration(DID, "단말1", SECRET)
    service.request_registration(DID, "다른이름", SECRET)
    assert DeviceRepository(conn).get(DID).device_name == "단말1"


@pytest.mark.parametrize("state", ["ACTIVE", "SUSPENDED"])
def test_retry_returns_current_status_without_change(service, conn, state):
    service.request_registration(DID, "단말1", SECRET)
    repo = DeviceRepository(conn)
    repo.approve(DID, "승인", 2)
    repo.claim_credential(DID, "tok-hash")
    if state == "SUSPENDED":
        repo.suspend(DID)
    conn.commit()
    before = repo.get(DID)
    assert service.request_registration(DID, "단말1", SECRET) == DeviceStatus(state)
    assert repo.get(DID) == before


# ---- 비밀값 불일치 ----
@pytest.mark.parametrize("state", ["PENDING", "ACTIVE", "SUSPENDED"])
def test_other_secret_is_rejected_and_nothing_changes(service, conn, state):
    service.request_registration(DID, "단말1", SECRET)
    repo = DeviceRepository(conn)
    if state != "PENDING":
        repo.approve(DID, "승인", 2)
        repo.claim_credential(DID, "tok-hash")
        if state == "SUSPENDED":
            repo.suspend(DID)
        conn.commit()
    before = repo.get(DID)
    with pytest.raises(RegistrationSecretMismatch):
        service.request_registration(DID, "단말1", OTHER_SECRET)
    assert not conn.in_transaction
    assert repo.get(DID) == before
    assert _count(conn) == 1


def test_mismatch_message_has_no_secret_or_hash(service, caplog):
    service.request_registration(DID, "단말1", SECRET)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RegistrationSecretMismatch) as exc:
            service.request_registration(DID, "단말1", OTHER_SECRET)
    text = str(exc.value) + caplog.text
    for leak in (SECRET, OTHER_SECRET, hash_credential(SECRET), hash_credential(OTHER_SECRET)):
        assert leak not in text


# ---- 입력 검증 ----
def _bad_inputs():
    other = str(uuid.uuid4())
    return [
        ("id-not-uuid", ("not-a-uuid", "n", SECRET)),
        ("id-empty", ("", "n", SECRET)),
        ("id-upper", (str(uuid.uuid4()).upper(), "n", SECRET)),
        ("id-braces", ("{" + other + "}", "n", SECRET)),
        ("id-nohyphen", (uuid.uuid4().hex, "n", SECRET)),
        ("id-none", (None, "n", SECRET)),
        ("name-empty", (DID, "", SECRET)),
        ("name-blank", (DID, "   ", SECRET)),
        ("name-long", (DID, "가" * (DEVICE_NAME_MAX_LENGTH + 1), SECRET)),
        ("name-newline", (DID, "a\nb", SECRET)),
        ("name-nul", (DID, "a\x00b", SECRET)),
        ("name-del", (DID, "a\x7fb", SECRET)),
        ("name-none", (DID, None, SECRET)),
        ("secret-short", (DID, "n", "a" * (REG_SECRET_MIN_LENGTH - 1))),
        ("secret-empty", (DID, "n", "")),
        ("secret-long", (DID, "n", "a" * (REG_SECRET_MAX_LENGTH + 1))),
        ("secret-none", (DID, "n", None)),
        ("secret-bytes", (DID, "n", b"a" * 64)),
    ]


@pytest.mark.parametrize("args", [a for _, a in _bad_inputs()], ids=[i for i, _ in _bad_inputs()])
def test_invalid_input_raises_value_error_and_writes_nothing(service, conn, args):
    with pytest.raises(ValueError):
        service.request_registration(*args)
    assert _count(conn) == 0
    assert not conn.in_transaction


def test_boundary_lengths_are_accepted(service, conn):
    name = "가" * DEVICE_NAME_MAX_LENGTH
    assert service.request_registration(DID, name, "a" * REG_SECRET_MIN_LENGTH)
    other = str(uuid.uuid4())
    assert service.request_registration(other, "n", "a" * REG_SECRET_MAX_LENGTH)
    assert _count(conn) == 2


def test_secret_with_surrounding_spaces_is_hashed_as_is(service, conn):
    secret = " " + "a" * 40 + " "
    service.request_registration(DID, "n", secret)
    assert DeviceRepository(conn).get(DID).reg_secret_hash == hash_credential(secret)
    with pytest.raises(RegistrationSecretMismatch):
        service.request_registration(DID, "n", secret.strip().ljust(len(secret), "a"))


# ---- 실패 시 rollback ----
def test_unexpected_error_rolls_back(service, conn, monkeypatch):
    def boom(*a, **k):
        conn.execute(
            "INSERT INTO devices(device_id, device_name, status, reg_secret_hash, registered_at) "
            "VALUES ('x','x','PENDING','h','t')"
        )
        raise RuntimeError("boom")

    monkeypatch.setattr(service._devices, "register", boom)
    with pytest.raises(RuntimeError):
        service.request_registration(DID, "n", SECRET)
    assert not conn.in_transaction
    assert _count(conn) == 0


# ---- 동시 요청 ----
def _race(tmp_path, schema_sql, secrets_):
    path = tmp_path / "race.sqlite3"
    setup = connect_database(path)
    setup.executescript(schema_sql)
    setup.close()
    barrier = threading.Barrier(len(secrets_))
    results: list = [None] * len(secrets_)

    def work(i: int) -> None:
        c = connect_database(path)
        try:
            barrier.wait()
            try:
                results[i] = DeviceRegistryService(c).request_registration(DID, "n", secrets_[i])
            except Exception as e:  # noqa: BLE001
                results[i] = e
        finally:
            c.close()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(secrets_))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check = connect_database(path)
    try:
        return results, _count(check)
    finally:
        check.close()


def test_concurrent_same_secret_creates_one_row(tmp_path, schema_sql):
    results, count = _race(tmp_path, schema_sql, [SECRET, SECRET])
    assert results == [DeviceStatus.PENDING, DeviceStatus.PENDING]
    assert count == 1


def test_concurrent_different_secret_one_wins_one_mismatch(tmp_path, schema_sql):
    results, count = _race(tmp_path, schema_sql, [SECRET, OTHER_SECRET])
    assert count == 1
    assert sum(r == DeviceStatus.PENDING for r in results) == 1
    assert sum(isinstance(r, RegistrationSecretMismatch) for r in results) == 1
