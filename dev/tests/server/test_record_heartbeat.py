"""DeviceRegistryService.record_heartbeat 시험(S-26). 실제 schema.sql을 쓴다.

results_ready는 P-08(판정 결과 전달) 전까지 False 고정이다. P-08에서 계산을 붙일 때
test_results_ready_is_false_until_p08을 함께 바꾼다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import HeartbeatQuery, HeartbeatReply
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices import device_registry_service as module
from ondevice_rag.server.devices.device_registry_service import (
    DeviceNotRegistered,
    DeviceRegistryService,
)
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

DID = "123e4567-e89b-42d3-a456-426614174000"
OTHER = "223e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
LOGGER = "ondevice_rag.server.devices.device_registry_service"


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


@pytest.fixture
def service(conn) -> DeviceRegistryService:
    return DeviceRegistryService(conn, admin_verifier=OkVerifier())


@pytest.fixture
def repo(conn) -> DeviceRepository:
    return DeviceRepository(conn)


def _active(service, did=DID, level=2) -> None:
    service.request_registration(did, "단말", SECRET)
    service.approve(did, "승인", level, "pw")
    service.issue_credential(did, SECRET)


def _identity(did=DID, status=DeviceStatus.ACTIVE, level=2, applied=None) -> DeviceIdentity:
    return DeviceIdentity(did, status, level, applied, False, 0)


def _hb(service, version, level, did=DID, identity=None) -> HeartbeatReply:
    return service.record_heartbeat(
        identity or _identity(did), HeartbeatQuery(db_version=version, applied_level=level)
    )


def _bump(conn, times=1) -> int:
    version = 0
    for _ in range(times):
        version = DbVersionLedger.bump(conn, "DOC_ADDED")
    conn.commit()
    return version


def _set_setting(conn, value: str) -> None:
    ServerSettingsRepository(conn).set("stale_warning_days", value)
    conn.commit()


def _busy_timeout(connection) -> int:
    return connection.execute("PRAGMA busy_timeout").fetchone()[0]


# ---- 1. 정상 ----
def test_active_in_sync_returns_full_reply_and_records_last_seen(service, conn, repo):
    _active(service, level=2)
    _bump(conn, 3)
    assert repo.get(DID).last_seen_at is None
    reply = _hb(service, 3, 2)
    assert reply == HeartbeatReply(
        device_status=DeviceStatus.ACTIVE, access_level=2, server_db_version=3, sync_required=False,
        wipe_required=False, wipe_seq=0, stale_warning_days=7, results_ready=False,
    )
    assert repo.get(DID).last_seen_at is not None
    assert not conn.in_transaction


def test_last_seen_is_committed_and_refreshed(service, conn, repo):
    _active(service)
    _hb(service, 0, 2)
    first = repo.get(DID).last_seen_at
    time.sleep(0.01)
    _hb(service, 0, 2)
    assert repo.get(DID).last_seen_at > first


def test_other_devices_are_not_touched(service, repo):
    _active(service)
    _active(service, OTHER)
    before = repo.get(OTHER)
    _hb(service, 0, 2)
    assert repo.get(OTHER) == before


def test_only_last_seen_changes(service, repo):
    _active(service)
    before = repo.get(DID)
    _hb(service, 5, 1)
    after = repo.get(DID)
    assert after.last_seen_at is not None
    from dataclasses import replace
    assert replace(after, last_seen_at=None) == replace(before, last_seen_at=None)


# ---- 2. sync_required ----
@pytest.mark.parametrize(
    "server_bumps,reported_version,reported_level,access,expected",
    [
        (3, 2, 2, 2, True),     # DB 버전 뒤처짐
        (3, 3, 3, 2, True),     # 하향(보고 3, access 2)
        (3, 3, 1, 3, True),     # 상향(보고 1, access 3)
        (3, 9, 2, 2, True),     # 단말기 버전이 서버보다 큼(서버 DB 초기화)
        (3, 3, 2, 2, False),
        (0, 0, 2, 2, False),
    ],
)
def test_sync_required_for_active(service, conn, server_bumps, reported_version, reported_level, access, expected):
    _active(service, level=access)
    _bump(conn, server_bumps) if server_bumps else None
    assert _hb(service, reported_version, reported_level).sync_required is expected


# ---- 3. 보고값 사용 ----
def test_uses_reported_applied_level_not_recorded_one(service, conn, repo):
    _active(service, level=2)
    service.record_sync_complete(DID, db_version=0, applied_level=2)      # 서버 기록은 2(맞음)
    assert _hb(service, 0, 3).sync_required is True                        # 단말기는 실제로 3을 들고 있다고 보고(보고 유실)
    service.change_access_level(DID, 1, "pw")
    service.record_sync_complete(DID, db_version=0, applied_level=1)      # 서버 기록은 1(하향 반영됨으로 보임)
    assert _hb(service, 0, 2).sync_required is True                        # 기록(1)=access여도 단말기 실제(보고 2) ≠ access 1 → 참
    assert _hb(service, 0, 1).sync_required is False


def test_identity_applied_level_is_ignored(service):
    _active(service, level=2)
    wrong = _identity(level=2, applied=3)
    assert _hb(service, 0, 2, identity=wrong).sync_required is False
    right = _identity(level=2, applied=2)
    assert _hb(service, 0, 3, identity=right).sync_required is True


# ---- 4. ISS-018 ----
def test_iss018_unsynced_device_combinations(service, conn):
    _active(service, level=2)
    assert _hb(service, 0, None).sync_required is True        # 서버 0, 동기화 전(applied None)
    assert _hb(service, 0, 2).sync_required is False          # 빈 서버에서 동기화를 마친 단말기
    _bump(conn, 5)
    assert _hb(service, 0, None).sync_required is True        # 서버 5


# ---- 5. SUSPENDED·삭제 지시 중 ----
def test_suspended_is_not_sync_required_but_reports_wipe(service, repo):
    _active(service)
    service.record_sync_complete(DID, db_version=4, applied_level=2)
    service.suspend(DID, "pw")
    reply = _hb(service, 0, None, identity=_identity(status=DeviceStatus.SUSPENDED))
    assert reply.device_status is DeviceStatus.SUSPENDED
    assert reply.sync_required is False
    assert reply.wipe_required is True and reply.wipe_seq == 1
    assert reply.access_level == 2
    assert repo.get(DID).last_seen_at is not None


def test_reapproved_with_pending_wipe_is_not_sync_required(service, repo):
    _active(service)
    service.record_sync_complete(DID, db_version=4, applied_level=2)
    service.suspend(DID, "pw")
    service.approve(DID, "승인", 2, "pw")
    assert repo.get(DID).wipe_required
    reply = _hb(service, 0, None)                                   # 서버와 다른 보고여도
    assert reply.device_status is DeviceStatus.ACTIVE
    assert reply.sync_required is False
    assert reply.wipe_required is True and reply.wipe_seq == 1


# ---- 6. wipe_seq와 삭제 완료 뒤 흐름 ----
def test_wipe_seq_is_in_reply_for_0_1_2(service):
    _active(service)
    assert _hb(service, 0, 2).wipe_seq == 0
    service.record_sync_complete(DID, db_version=1, applied_level=2)
    service.suspend(DID, "pw")
    assert _hb(service, 0, None).wipe_seq == 1
    service.approve(DID, "승인", 2, "pw")
    service.record_sync_complete(DID, db_version=None, applied_level=None, wiped=True, wipe_seq=1)
    service.record_sync_complete(DID, db_version=1, applied_level=2)
    service.suspend(DID, "pw")
    reply = _hb(service, 0, None)
    assert reply.wipe_seq == 2 and reply.wipe_required is True


def test_after_wipe_report_next_heartbeat_requires_sync(service):
    _active(service, level=2)
    service.record_sync_complete(DID, db_version=4, applied_level=2)
    service.suspend(DID, "pw")
    service.approve(DID, "승인", 2, "pw")
    assert _hb(service, 0, None).sync_required is False             # 삭제 지시 중
    assert service.record_sync_complete(DID, db_version=None, applied_level=None, wiped=True, wipe_seq=1)
    reply = _hb(service, 0, None)                                   # 단말기는 삭제 뒤 applied None·db 0을 보낸다
    assert reply.wipe_required is False
    assert reply.sync_required is True


# ---- 7. 다시 읽은 값 ----
def test_reply_follows_current_record_not_identity_snapshot(service):
    _active(service, level=2)
    stale = _identity(level=2)
    service.suspend(DID, "pw")                       # 인증 뒤 사용 중지
    reply = _hb(service, 0, 2, identity=stale)
    assert reply.device_status is DeviceStatus.SUSPENDED and reply.sync_required is False
    service.approve(DID, "승인", 2, "pw")
    service.change_access_level(DID, 3, "pw")        # 인증 뒤 등급 변경
    reply = _hb(service, 0, 2, identity=stale)
    assert reply.device_status is DeviceStatus.ACTIVE and reply.access_level == 3


# ---- 8. results_ready ----
def test_results_ready_follows_undelivered_and_is_false_when_suspended(service, conn):
    _active(service)
    assert _hb(service, 0, 2).results_ready is False          # 판정 없음
    conn.execute(
        """INSERT INTO offline_records(record_id, device_id, asked_at, question, processing_mode, evidence_json,
               db_version, access_level_at_query, received_at, verify_status)
           VALUES ('r1', ?, 't', 'q', 'OFFLINE', '[]', 1, 2, 't', 'DONE')""",
        (DID,),
    )
    conn.execute("INSERT INTO post_verifications(record_id, verdict, verified_at) VALUES ('r1', 'MATCH', 't')")
    conn.commit()
    assert _hb(service, 0, 2).results_ready is True           # 전달하지 않은 판정이 있다
    service.suspend(DID, "pw")                                # 사용 중지는 판정 결과 API를 못 쓰므로 거짓
    assert _hb(service, 0, None, identity=_identity(status=DeviceStatus.SUSPENDED)).results_ready is False
    service.approve(DID, "승인", 2, "pw")
    conn.execute("UPDATE post_verifications SET delivered_at = 't2' WHERE record_id = 'r1'")
    conn.commit()
    assert _hb(service, 0, 2).results_ready is False          # 전달 확인 뒤 거짓


# ---- 9. stale_warning_days ----
def test_stale_warning_days_default_when_setting_missing(service):
    _active(service)
    assert _hb(service, 0, 2).stale_warning_days == 7


@pytest.mark.parametrize("raw,expected", [("14", 14), ("1", 1), ("36500", 36500)])
def test_stale_warning_days_valid_values(service, conn, raw, expected):
    _active(service)
    _set_setting(conn, raw)
    assert _hb(service, 0, 2).stale_warning_days == expected


@pytest.mark.parametrize("raw", ["0", "-1", "36501", "abc", "", "7.0", "9" * 5000])
def test_stale_warning_days_broken_values_fall_back_without_warning(service, conn, caplog, raw):
    _active(service)
    _set_setting(conn, raw)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        reply = _hb(service, 0, 2)
    assert reply.stale_warning_days == 7
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


# ---- 10. 오류 ----
def test_unknown_device_raises_and_changes_nothing(service, conn, repo):
    _active(service)
    before = repo.get(DID)
    with pytest.raises(DeviceNotRegistered):
        _hb(service, 0, 2, did=OTHER)
    assert repo.get(DID) == before and not conn.in_transaction


def test_open_transaction_is_rejected(service, conn):
    _active(service)
    conn.execute("UPDATE devices SET device_name = 'x'")
    with pytest.raises(RuntimeError):
        _hb(service, 0, 2)
    assert conn.in_transaction                            # 호출자의 미커밋 쓰기를 지우지 않는다
    conn.rollback()


@pytest.mark.parametrize(
    "query",
    [
        {"db_version": -1, "applied_level": None},
        {"db_version": "5", "applied_level": None},
        {"db_version": True, "applied_level": None},
        {"db_version": None, "applied_level": None},
        {"db_version": 1, "applied_level": 4},
        {"db_version": 1, "applied_level": 0},
        {"db_version": 1, "applied_level": True},
        {"db_version": 1, "applied_level": "2"},
        {"db_version": 2**63, "applied_level": None},
    ],
)
def test_invalid_report_values_raise_and_change_nothing(service, conn, repo, query):
    _active(service)
    before = repo.get(DID)
    with pytest.raises(ValueError):
        service.record_heartbeat(_identity(), HeartbeatQuery.model_construct(**query))
    assert repo.get(DID) == before and not conn.in_transaction


@pytest.mark.parametrize("device_id", ["", "not-a-uuid", DID.upper(), 5, None])
def test_invalid_device_id_raises(service, device_id):
    with pytest.raises(ValueError):
        service.record_heartbeat(_identity(did=device_id), HeartbeatQuery(db_version=0))


def test_applied_level_omitted_in_query_is_none(service):
    _active(service)
    assert service.record_heartbeat(_identity(), HeartbeatQuery(db_version=0)).sync_required is True


# ---- 11. 읽기 단계 예외 ----
def test_read_phase_failure_rolls_back_and_leaves_state(service, conn, repo):
    _active(service)
    conn.execute("ALTER TABLE server_settings RENAME TO server_settings_gone")
    conn.commit()
    before = repo.get(DID)
    original = _busy_timeout(conn)
    with pytest.raises(sqlite3.OperationalError):
        _hb(service, 0, 2)
    assert repo.get(DID) == before and not conn.in_transaction
    assert _busy_timeout(conn) == original


# ---- 파일 DB 시험: 잠금 경쟁·스냅샷 ----
@pytest.fixture
def db_path(tmp_path, schema_sql):
    path = tmp_path / "hb.db"
    setup = connect_database(path)
    setup.executescript(schema_sql)
    setup.close()
    return path


@pytest.fixture
def file_env(db_path):
    """(서비스 연결, 서비스, 다른 연결)을 돌려준다. 서비스 쪽 연결은 busy_timeout을 4321로 바꿔 둔다."""
    svc_conn = connect_database(db_path)
    other = connect_database(db_path)
    svc = DeviceRegistryService(svc_conn, admin_verifier=OkVerifier())
    _active(svc)
    svc_conn.execute("PRAGMA busy_timeout = 4321")
    yield svc_conn, svc, other
    other.close()
    svc_conn.close()


def _last_seen(connection):
    return connection.execute("SELECT last_seen_at FROM devices WHERE device_id = ?", (DID,)).fetchone()[0]


def test_write_lock_held_elsewhere_still_returns_reply_quickly(file_env):
    svc_conn, svc, other = file_env
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        reply = _hb(svc, 0, 2)
        elapsed = time.monotonic() - started
    finally:
        other.rollback()
    assert reply.device_status is DeviceStatus.ACTIVE and reply.sync_required is False
    assert elapsed < 1.6                                   # 단말기 heartbeat 제한 시간(2초) 안
    assert _last_seen(svc_conn) is None                    # 기록은 건너뜀
    assert not svc_conn.in_transaction
    assert _busy_timeout(svc_conn) == 4321                 # 원래 값으로 복원


def test_write_lock_released_during_wait_is_recorded(file_env):
    svc_conn, svc, other = file_env
    other.execute("BEGIN IMMEDIATE")
    timer = threading.Timer(0.3, other.rollback)
    timer.start()
    try:
        _hb(svc, 0, 2)
    finally:
        timer.join()
    assert _last_seen(svc_conn) is not None


def test_read_phase_is_not_blocked_by_other_writers_pending_changes(file_env):
    svc_conn, svc, other = file_env
    other.execute("BEGIN IMMEDIATE")
    other.execute("UPDATE devices SET access_level = 3 WHERE device_id = ?", (DID,))      # 미커밋
    try:
        reply = _hb(svc, 0, 2)
    finally:
        other.rollback()
    assert reply.access_level == 2                         # 커밋 전 값을 본다


def test_busy_timeout_restored_after_success(file_env):
    svc_conn, svc, _ = file_env
    _hb(svc, 0, 2)
    assert _busy_timeout(svc_conn) == 4321
    assert _last_seen(svc_conn) is not None


def test_non_lock_write_failure_propagates_and_restores_timeout(db_path):
    setup = connect_database(db_path)
    svc = DeviceRegistryService(setup, admin_verifier=OkVerifier())
    _active(svc)
    setup.close()
    ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, isolation_level="DEFERRED")
    ro.row_factory = sqlite3.Row
    ro.execute("PRAGMA busy_timeout = 4321")
    try:
        ro_service = DeviceRegistryService(ro)
        with pytest.raises(sqlite3.OperationalError) as caught:
            _hb(ro_service, 0, 2)
        assert caught.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_READONLY
        assert not ro.in_transaction
        assert _busy_timeout(ro) == 4321
    finally:
        ro.close()


class _CommitFails:
    """commit만 지정한 예외로 실패시키는 연결 대리자(sqlite3.Connection.commit은 바꿀 수 없다)."""

    def __init__(self, connection, error):
        self._connection = connection
        self._error = error

    def commit(self):
        raise self._error

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _operational(message, code):
    error = sqlite3.OperationalError(message)
    error.sqlite_errorcode = code
    return error


def test_commit_busy_keeps_reply(file_env):
    svc_conn, _, _ = file_env
    svc = DeviceRegistryService(_CommitFails(svc_conn, _operational("database is locked", sqlite3.SQLITE_BUSY)))
    reply = _hb(svc, 0, 2)
    assert reply.access_level == 2
    assert not svc_conn.in_transaction and _busy_timeout(svc_conn) == 4321
    assert _last_seen(svc_conn) is None


def test_commit_non_lock_failure_propagates(file_env):
    svc_conn, _, _ = file_env
    svc = DeviceRegistryService(_CommitFails(svc_conn, _operational("disk I/O error", sqlite3.SQLITE_IOERR)))
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        _hb(svc, 0, 2)
    assert not svc_conn.in_transaction and _busy_timeout(svc_conn) == 4321


def test_commit_between_read_and_write_does_not_break_the_write(file_env, monkeypatch):
    """읽기 트랜잭션을 안 닫으면 사이의 커밋 때문에 쓰기가 BUSY_SNAPSHOT으로 실패하고 삼켜져 기록이 사라진다."""
    svc_conn, svc, other = file_env
    real_get = ServerSettingsRepository.get

    def get_then_other_commits(self, key):
        value = real_get(self, key)
        other.execute("UPDATE devices SET device_name = '바뀜' WHERE device_id = ?", (DID,))
        other.commit()
        return value

    monkeypatch.setattr(ServerSettingsRepository, "get", get_then_other_commits)
    _hb(svc, 0, 2)
    assert _last_seen(svc_conn) is not None


def test_reads_share_one_snapshot(file_env, monkeypatch):
    """BEGIN 없이 읽으면 세 읽기 사이의 다른 연결 커밋이 보인다. 레코드는 옛 값, DB 버전도 옛 값이어야 한다."""
    svc_conn, svc, other = file_env
    real_get = DeviceRepository.get

    def get_then_bump(self, device_id):
        record = real_get(self, device_id)
        DbVersionLedger.bump(other, "DOC_ADDED")
        other.commit()
        return record

    monkeypatch.setattr(DeviceRepository, "get", get_then_bump)
    reply = _hb(svc, 0, 2)
    assert reply.server_db_version == 0                    # 같은 스냅샷: 읽기 중간의 커밋은 보이지 않는다


def test_device_removed_between_read_and_write_keeps_reply(file_env, monkeypatch):
    svc_conn, svc, other = file_env
    real_get = ServerSettingsRepository.get

    def get_then_delete(self, key):
        value = real_get(self, key)
        other.execute("DELETE FROM devices WHERE device_id = ?", (DID,))
        other.commit()
        return value

    monkeypatch.setattr(ServerSettingsRepository, "get", get_then_delete)
    reply = _hb(svc, 0, 2)
    assert reply.device_status is DeviceStatus.ACTIVE
    assert not svc_conn.in_transaction


def test_concurrent_heartbeats_all_answer_in_time(db_path):
    setup = connect_database(db_path)
    _active(DeviceRegistryService(setup, admin_verifier=OkVerifier()))
    setup.close()
    results: list[tuple[float, HeartbeatReply] | BaseException] = []
    lock = threading.Lock()

    def run():
        connection = connect_database(db_path)
        try:
            started = time.monotonic()
            reply = DeviceRegistryService(connection).record_heartbeat(
                _identity(), HeartbeatQuery(db_version=0, applied_level=2)
            )
            with lock:
                results.append((time.monotonic() - started, reply))
        except BaseException as error:  # noqa: BLE001
            with lock:
                results.append(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 8 and all(isinstance(r, tuple) for r in results), results
    assert all(elapsed < 2.0 and reply.sync_required is False for elapsed, reply in results)
    check = connect_database(db_path)
    try:
        assert _last_seen(check) is not None
    finally:
        check.close()


# ---- 17. 로그 ----
def test_normal_path_logs_nothing_above_debug(service, caplog):
    _active(service)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        caplog.clear()
        _hb(service, 0, 2)
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_logs_have_no_secrets(service, caplog):
    _active(service)
    with caplog.at_level(logging.DEBUG):
        _hb(service, 0, 2)
        with pytest.raises(DeviceNotRegistered):
            _hb(service, 0, 2, did=OTHER)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert SECRET not in text


# ---- 18. S-24·S-27과 이어서 ----
def test_downgrade_flows_through_heartbeat_until_reported(service):
    _active(service, level=3)
    service.record_sync_complete(DID, db_version=0, applied_level=3)
    assert _hb(service, 0, 3).sync_required is False
    service.change_access_level(DID, 1, "pw")
    assert _hb(service, 0, 3).sync_required is True        # 하향 반영 대기
    service.record_sync_complete(DID, db_version=0, applied_level=1)
    assert _hb(service, 0, 1).sync_required is False


# ---- 변이 검증 보강 ----
def test_suspended_after_wipe_done_is_not_sync_required(service, conn):
    """삭제를 끝낸 SUSPENDED(wipe_required=0)도 서버 버전이 달라도 거짓이다(ACTIVE 조건을 따로 검증)."""
    _active(service, level=2)
    service.record_sync_complete(DID, db_version=0, applied_level=2)
    service.suspend(DID, "pw")
    assert service.record_sync_complete(DID, db_version=None, applied_level=None, wiped=True, wipe_seq=1)
    _bump(conn, 2)
    reply = _hb(service, 0, None, identity=_identity(status=DeviceStatus.SUSPENDED))
    assert reply.device_status is DeviceStatus.SUSPENDED and reply.wipe_required is False
    assert reply.sync_required is False


def test_pending_record_is_not_sync_required(service):
    service.request_registration(DID, "단말", SECRET)
    reply = _hb(service, 5, None)
    assert reply.device_status is DeviceStatus.PENDING and reply.sync_required is False


def test_server_db_version_is_server_value_not_reported(service, conn):
    _active(service, level=2)
    _bump(conn, 3)
    reply = _hb(service, 1, 2)
    assert reply.server_db_version == 3 and reply.sync_required is True
    assert _hb(service, 9, 2).server_db_version == 3


@pytest.mark.parametrize("code", [517, 261])      # BUSY_SNAPSHOT, BUSY_RECOVERY: & 0xFF로 BUSY가 되는 확장 코드
def test_commit_extended_busy_code_keeps_reply(file_env, code):
    svc_conn, _, _ = file_env
    svc = DeviceRegistryService(_CommitFails(svc_conn, _operational("database is locked", code)))
    assert _hb(svc, 0, 2).access_level == 2
    assert not svc_conn.in_transaction and _busy_timeout(svc_conn) == 4321
    assert _last_seen(svc_conn) is None


@pytest.mark.parametrize(
    "error", [sqlite3.DatabaseError("database disk image is malformed"), KeyboardInterrupt()]
)
def test_commit_other_exception_rolls_back_and_propagates(file_env, error):
    svc_conn, _, _ = file_env
    svc = DeviceRegistryService(_CommitFails(svc_conn, error))
    with pytest.raises(type(error)):
        _hb(svc, 0, 2)
    assert not svc_conn.in_transaction and _busy_timeout(svc_conn) == 4321
    assert _last_seen(svc_conn) is None


def test_commit_operational_error_without_code_propagates_unchanged(file_env):
    svc_conn, _, _ = file_env
    svc = DeviceRegistryService(_CommitFails(svc_conn, sqlite3.OperationalError("no code")))
    with pytest.raises(sqlite3.OperationalError, match="no code"):
        _hb(svc, 0, 2)
    assert not svc_conn.in_transaction and _busy_timeout(svc_conn) == 4321


class _RestoreFails:
    """busy_timeout을 되돌리는 PRAGMA만 실패시키는 연결 대리자."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, *args):
        if sql.startswith("PRAGMA busy_timeout = ") and not sql.endswith("= 1000"):
            raise sqlite3.OperationalError("restore failed")
        return self._connection.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def test_restore_failure_does_not_break_reply(file_env):
    svc_conn, _, _ = file_env
    reply = _hb(DeviceRegistryService(_RestoreFails(svc_conn)), 0, 2)
    assert reply.access_level == 2 and _last_seen(svc_conn) is not None


def test_device_removed_between_read_and_write_logs_debug(file_env, monkeypatch, caplog):
    svc_conn, svc, other = file_env
    real_get = ServerSettingsRepository.get

    def get_then_delete(self, key):
        value = real_get(self, key)
        other.execute("DELETE FROM devices WHERE device_id = ?", (DID,))
        other.commit()
        return value

    monkeypatch.setattr(ServerSettingsRepository, "get", get_then_delete)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _hb(svc, 0, 2)
    assert any("단말기가 없음" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("raw", ["14.0", "14.5", "1e1"])     # 기본값 7과 다른 소수·지수 표기: int(float(raw)) 변이를 잡는다
def test_stale_warning_days_float_like_values_fall_back(service, conn, raw):
    _active(service)
    _set_setting(conn, raw)
    assert _hb(service, 0, 2).stale_warning_days == 7


# ---- 상수 ----
def test_last_seen_wait_is_shorter_than_device_timeout():
    assert 0 < module.HEARTBEAT_LAST_SEEN_WAIT_MS < 2000
