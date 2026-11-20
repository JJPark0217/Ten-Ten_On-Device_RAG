"""DeviceTokenVerifier.authenticate 시험 (S-28). 실제 schema.sql을 적용한다."""
from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.devices.device_token_verifier import (
    TOKEN_MAX_LENGTH,
    DeviceEndpoint,
    DeviceIdentity,
    DeviceSuspended,
    DeviceTokenInvalid,
    DeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository

DID = "123e4567-e89b-42d3-a456-426614174000"
DID2 = "223e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
SUSPENDED_ALLOWED = {DeviceEndpoint.HEARTBEAT, DeviceEndpoint.WIPE_REPORT}
SUSPENDED_DENIED = [e for e in DeviceEndpoint if e not in SUSPENDED_ALLOWED]


@pytest.fixture
def repo(conn: sqlite3.Connection) -> DeviceRepository:
    return DeviceRepository(conn)


@pytest.fixture
def verifier(conn: sqlite3.Connection) -> DeviceTokenVerifier:
    return DeviceTokenVerifier(conn)


def _active_with_token(conn, device_id=DID, level=2) -> str:
    """등록 → 승인 → 토큰 수령까지 한 단말기의 토큰 원문."""
    service = DeviceRegistryService(conn)
    service.request_registration(device_id, "단말", SECRET)
    DeviceRepository(conn).approve(device_id, "승인", level)
    conn.commit()
    token = service.issue_credential(device_id, SECRET).device_token
    assert token
    return token


# ---- 정상 ----
def test_active_token_returns_identity(verifier, conn):
    token = _active_with_token(conn)
    identity = verifier.authenticate(token, DeviceEndpoint.QUERY)
    assert isinstance(identity, DeviceIdentity)
    assert identity.device_id == DID
    assert type(identity.status) is DeviceStatus and identity.status == DeviceStatus.ACTIVE
    assert identity.access_level == 2
    assert identity.applied_level is None
    assert identity.wipe_required is False and identity.wipe_seq == 0


@pytest.mark.parametrize("endpoint", list(DeviceEndpoint))
def test_active_allows_every_endpoint(verifier, conn, endpoint):
    token = _active_with_token(conn)
    assert verifier.authenticate(token, endpoint).device_id == DID


def test_picks_the_matching_device_among_several(verifier, conn):
    t1 = _active_with_token(conn, DID, 1)
    t2 = _active_with_token(conn, DID2, 3)
    assert verifier.authenticate(t1, DeviceEndpoint.HEARTBEAT).access_level == 1
    assert verifier.authenticate(t2, DeviceEndpoint.HEARTBEAT).device_id == DID2


def test_active_with_wipe_pending_can_report_wipe(verifier, conn, repo):
    # 삭제 완료 전에 재승인된 단말기: ACTIVE이면서 wipe_required=1
    token = _active_with_token(conn)
    repo.suspend(DID)
    repo.approve(DID, "재승인", 2)
    conn.commit()
    identity = verifier.authenticate(token, DeviceEndpoint.WIPE_REPORT)
    assert identity.status == DeviceStatus.ACTIVE
    assert identity.wipe_required is True and identity.wipe_seq == 1


# ---- 사용 중지 ----
@pytest.mark.parametrize("endpoint", sorted(SUSPENDED_ALLOWED))
def test_suspended_allows_heartbeat_and_wipe_report(verifier, conn, repo, endpoint):
    token = _active_with_token(conn)
    repo.suspend(DID)
    conn.commit()
    identity = verifier.authenticate(token, endpoint)
    assert identity.status == DeviceStatus.SUSPENDED
    assert identity.wipe_required is True and identity.wipe_seq == 1


@pytest.mark.parametrize("endpoint", SUSPENDED_DENIED)
def test_suspended_rejects_other_endpoints(verifier, conn, repo, endpoint):
    token = _active_with_token(conn)
    repo.suspend(DID)
    conn.commit()
    with pytest.raises(DeviceSuspended):
        verifier.authenticate(token, endpoint)
    assert not conn.in_transaction


def test_suspended_policy_is_exactly_heartbeat_and_wipe_report():
    assert set(SUSPENDED_DENIED) == {
        DeviceEndpoint.SYNC_REPORT, DeviceEndpoint.SYNC, DeviceEndpoint.QUERY,
        DeviceEndpoint.OFFLINE_RECORDS, DeviceEndpoint.POST_VERIFICATIONS,
    }


def test_reapprove_keeps_same_token(verifier, conn, repo):
    token = _active_with_token(conn)
    repo.suspend(DID)
    repo.approve(DID, "재승인", 3)
    conn.commit()
    identity = verifier.authenticate(token, DeviceEndpoint.QUERY)
    assert identity.status == DeviceStatus.ACTIVE and identity.access_level == 3


# ---- 거절 ----
def test_unknown_token_is_invalid(verifier, conn):
    _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("x" * 43, DeviceEndpoint.HEARTBEAT)


@pytest.mark.parametrize("token", [None, "", 123, b"abc", ["a"], "t" * (TOKEN_MAX_LENGTH + 1)])
def test_malformed_token_is_invalid(verifier, conn, token):
    _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)
    assert not conn.in_transaction


@pytest.mark.parametrize("wrap", [" {} ", "{}\n", "\t{}", "{} "])
def test_token_is_not_stripped(verifier, conn, wrap):
    token = _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(wrap.format(token), DeviceEndpoint.HEARTBEAT)


def test_token_at_max_length_is_looked_up_not_rejected_by_length(verifier, conn):
    # 상한 이하는 해시 조회까지 간다(없는 값이라 거절되지만 이유는 길이가 아님). 상한 값 자체가 저장돼 있으면 통과.
    token = _active_with_token(conn)
    long_token = "k" * TOKEN_MAX_LENGTH
    conn.execute("UPDATE devices SET device_token_hash = ? WHERE device_id = ?", (hash_credential(long_token), DID))
    conn.commit()
    assert verifier.authenticate(long_token, DeviceEndpoint.HEARTBEAT).device_id == DID
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)


def test_reg_secret_is_not_a_token(verifier, conn):
    _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(SECRET, DeviceEndpoint.HEARTBEAT)


def test_token_hash_is_not_a_token(verifier, conn):
    token = _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(hash_credential(token), DeviceEndpoint.HEARTBEAT)


def test_old_token_invalid_after_reset(verifier, conn):
    token = _active_with_token(conn)
    DeviceRepository(conn).reset_credential(DID)
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)
    # 새로 받은 토큰은 통과
    new_token = DeviceRegistryService(conn).issue_credential(DID, SECRET).device_token
    assert new_token and new_token != token
    assert verifier.authenticate(new_token, DeviceEndpoint.HEARTBEAT).device_id == DID


def test_device_row_gone_is_invalid(verifier, conn):
    token = _active_with_token(conn)
    conn.execute("DELETE FROM devices")
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)


def test_pending_device_never_authenticates(verifier, conn, caplog):
    # 토큰을 가진 PENDING은 정상 경로에선 만들어지지 않는다. 직접 만들어 방어를 확인한다.
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    conn.execute("UPDATE devices SET device_token_hash = ? WHERE device_id = ?", (hash_credential("pending-secret-9f3"), DID))
    conn.commit()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(DeviceTokenInvalid):
            verifier.authenticate("pending-secret-9f3", DeviceEndpoint.HEARTBEAT)
    assert DID in caplog.text and "pending-secret-9f3" not in caplog.text


def test_active_without_access_level_is_invalid(verifier, conn):
    token = _active_with_token(conn)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE devices SET access_level = NULL WHERE device_id = ?", (DID,))
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)


def test_suspended_with_unknown_token_is_invalid_not_suspended(verifier, conn, repo):
    _active_with_token(conn)
    repo.suspend(DID)
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("z" * 43, DeviceEndpoint.QUERY)


def test_invalid_token_checked_before_suspension(verifier, conn, repo):
    # 사용 중지 여부는 올바른 토큰을 가진 쪽에만 알려 준다
    token = _active_with_token(conn)
    repo.suspend(DID)
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token + "x", DeviceEndpoint.QUERY)


# ---- 메시지·로그 ----
def test_messages_do_not_leak_secrets(verifier, conn, repo, caplog):
    token = _active_with_token(conn)
    repo.suspend(DID)
    conn.commit()
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(DeviceSuspended) as suspended:
            verifier.authenticate(token, DeviceEndpoint.QUERY)
        with pytest.raises(DeviceTokenInvalid) as invalid:
            verifier.authenticate("w" * 43, DeviceEndpoint.QUERY)
    for text in (str(suspended.value), str(invalid.value)):
        assert DID not in text and token not in text and hash_credential(token) not in text
    assert token not in caplog.text and hash_credential(token) not in caplog.text
    assert DID in caplog.text  # device_id는 로그에만
    assert "등록 비밀값" not in str(invalid.value) and "토큰이 없습니다" not in str(invalid.value)


# ---- 연결 규칙 ----
def test_no_transaction_left_after_success_and_failure(verifier, conn, repo):
    token = _active_with_token(conn)
    verifier.authenticate(token, DeviceEndpoint.QUERY)
    assert not conn.in_transaction
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("n" * 43, DeviceEndpoint.QUERY)
    assert not conn.in_transaction


def test_open_transaction_is_refused_and_untouched(verifier, conn):
    token = _active_with_token(conn)
    conn.execute("UPDATE devices SET device_name = '미커밋' WHERE device_id = ?", (DID,))
    assert conn.in_transaction
    with pytest.raises(RuntimeError):
        verifier.authenticate(token, DeviceEndpoint.QUERY)
    assert conn.in_transaction  # 호출자의 쓰기를 지우지 않았다
    assert conn.execute("SELECT device_name FROM devices").fetchone()[0] == "미커밋"


def test_does_not_write(verifier, conn):
    token = _active_with_token(conn)
    before = conn.execute("SELECT * FROM devices").fetchall()
    verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)
    after = conn.execute("SELECT * FROM devices").fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]  # last_seen_at 포함 그대로


@pytest.mark.parametrize("endpoint", ["HEARTBEAT", None, 1])
def test_endpoint_must_be_device_endpoint(verifier, conn, endpoint):
    token = _active_with_token(conn)
    with pytest.raises(ValueError):
        verifier.authenticate(token, endpoint)


# ---- 변이 시험으로 보강한 항목 ----
def test_pending_with_token_and_level_is_still_invalid(verifier, conn):
    # 등급이 있어도 PENDING은 토큰으로 인증되지 않는다(None 방어와 별개)
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    conn.execute("UPDATE devices SET device_token_hash = ?, access_level = 2 WHERE device_id = ?",
                 (hash_credential("p-tok-77"), DID))
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("p-tok-77", DeviceEndpoint.HEARTBEAT)


def test_pending_guard_leaks_nothing(verifier, conn, caplog):
    DeviceRegistryService(conn).request_registration(DID, "단말", SECRET)
    conn.execute("UPDATE devices SET device_token_hash = ? WHERE device_id = ?", (hash_credential("p-tok-77"), DID))
    conn.commit()
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(DeviceTokenInvalid) as e:
            verifier.authenticate("p-tok-77", DeviceEndpoint.HEARTBEAT)
    assert DID not in str(e.value) and hash_credential("p-tok-77") not in caplog.text


def test_overlong_token_is_rejected_by_length_even_if_stored(verifier, conn):
    _active_with_token(conn)
    long = "t" * (TOKEN_MAX_LENGTH + 1)
    conn.execute("UPDATE devices SET device_token_hash = ? WHERE device_id = ?", (hash_credential(long), DID))
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(long, DeviceEndpoint.HEARTBEAT)


def test_overlong_token_is_not_hashed(verifier, conn, monkeypatch):
    from ondevice_rag.server.devices import device_token_verifier as module
    calls = []
    monkeypatch.setattr(module, "hash_credential", lambda t: calls.append(t) or "h")
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("t" * (TOKEN_MAX_LENGTH + 1), DeviceEndpoint.HEARTBEAT)
    assert calls == []


def test_token_max_length_is_512():
    assert TOKEN_MAX_LENGTH == 512


def test_empty_token_is_invalid_even_if_its_hash_is_stored(verifier, conn):
    _active_with_token(conn)
    conn.execute("UPDATE devices SET device_token_hash = ? WHERE device_id = ?", (hash_credential(""), DID))
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate("", DeviceEndpoint.HEARTBEAT)


def test_open_transaction_checked_before_token_format(verifier, conn):
    _active_with_token(conn)
    conn.execute("UPDATE devices SET device_name = 'x'")
    with pytest.raises(RuntimeError):
        verifier.authenticate(None, DeviceEndpoint.HEARTBEAT)


def test_endpoint_checked_before_token_format(verifier):
    with pytest.raises(ValueError):
        verifier.authenticate(None, "QUERY")


def test_suspended_without_access_level_is_invalid(verifier, conn, repo):
    token = _active_with_token(conn)
    repo.suspend(DID)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE devices SET access_level = NULL")
    conn.commit()
    with pytest.raises(DeviceTokenInvalid):
        verifier.authenticate(token, DeviceEndpoint.QUERY)


@pytest.mark.parametrize("bad", ["w" * 43, "q" * (TOKEN_MAX_LENGTH + 1)])
def test_presented_wrong_token_is_not_echoed(verifier, conn, bad):
    _active_with_token(conn)
    with pytest.raises(DeviceTokenInvalid) as e:
        verifier.authenticate(bad, DeviceEndpoint.QUERY)
    assert bad[:10] not in str(e.value)


def test_wipe_required_follows_flag_not_seq(verifier, conn, repo):
    token = _active_with_token(conn)
    repo.suspend(DID)
    assert repo.record_sync_complete(DID, None, None, True, wipe_seq=1)
    conn.commit()
    identity = verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)
    assert identity.wipe_required is False and identity.wipe_seq == 1
