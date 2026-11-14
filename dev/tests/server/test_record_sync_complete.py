"""DeviceRegistryService.record_sync_complete 시험(S-27). 실제 schema.sql을 쓴다."""
from __future__ import annotations

import logging
from dataclasses import replace

import pytest

from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.storage.device_repository import DeviceRepository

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


def _suspended_with_wipe(service, repo, conn) -> int:
    _active(service)
    service.record_sync_complete(DID, db_version=4, applied_level=2)
    service.suspend(DID, "pw")
    return repo.get(DID).wipe_seq


# ---- wiped=False 정상 ----
def test_records_reported_values_and_nothing_else(service, conn, repo):
    _active(service)
    before = repo.get(DID)
    assert service.record_sync_complete(DID, db_version=17, applied_level=3) is True
    rec = repo.get(DID)
    assert rec.applied_level == 3 and rec.synced_db_version == 17 and rec.synced_at is not None
    assert replace(rec, applied_level=before.applied_level, synced_db_version=None, synced_at=before.synced_at) == before
    assert not conn.in_transaction


def test_columns_are_not_swapped(service, repo):
    _active(service)
    service.record_sync_complete(DID, db_version=2, applied_level=1)
    rec = repo.get(DID)
    assert (rec.applied_level, rec.synced_db_version) == (1, 2)


def test_report_is_kept_even_if_higher_than_access_level_pending_reflection(service, repo):
    _active(service, level=3)
    service.record_sync_complete(DID, db_version=5, applied_level=3)
    service.change_access_level(DID, 1, "pw")
    service.record_sync_complete(DID, db_version=6, applied_level=3)    # 하향 전 상태를 그대로 보고
    rec = repo.get(DID)
    assert rec.access_level == 1 and rec.applied_level == 3             # 덮이지 않음: "반영 대기" 유지
    service.record_sync_complete(DID, db_version=7, applied_level=1)
    assert repo.get(DID).applied_level == 1


def test_db_version_zero_and_none_level_are_accepted(service, repo):
    _active(service)
    assert service.record_sync_complete(DID, db_version=0, applied_level=None)
    rec = repo.get(DID)
    assert rec.synced_db_version == 0 and rec.applied_level is None


def test_other_devices_untouched(service, repo):
    _active(service)
    _active(service, OTHER)
    before = repo.get(OTHER)
    service.record_sync_complete(DID, db_version=9, applied_level=2)
    assert repo.get(OTHER) == before


# ---- wiped=False 무시 ----
def test_ignored_when_wipe_pending(service, conn, repo):
    _suspended_with_wipe(service, repo, conn)
    service.approve(DID, "승인", 2, "pw")           # 삭제 완료 전 재승인: ACTIVE, wipe_required=1
    before = repo.get(DID)
    assert before.wipe_required
    assert service.record_sync_complete(DID, db_version=99, applied_level=3) is False
    assert repo.get(DID) == before and not conn.in_transaction


def test_ignored_when_suspended(service, conn, repo):
    _active(service)
    service.suspend(DID, "pw")
    before = repo.get(DID)
    assert service.record_sync_complete(DID, db_version=99, applied_level=3) is False
    assert repo.get(DID) == before


def test_ignored_when_pending_or_unknown(service, conn, repo):
    service.request_registration(DID, "단말", SECRET)
    before = repo.get(DID)
    assert service.record_sync_complete(DID, db_version=1, applied_level=1) is False
    assert repo.get(DID) == before
    assert service.record_sync_complete(OTHER, db_version=1, applied_level=1) is False
    assert not conn.in_transaction


def test_false_return_releases_write_lock(schema_sql, tmp_path):
    db = tmp_path / "s.db"
    c1 = connect_database(db)
    c1.executescript(schema_sql)
    s1 = DeviceRegistryService(c1, admin_verifier=OkVerifier())
    c2 = connect_database(db)
    s1.request_registration(DID, "단말", SECRET)
    assert s1.record_sync_complete(DID, db_version=1, applied_level=1) is False    # PENDING
    c2.execute("PRAGMA busy_timeout = 0")
    c2.execute("UPDATE devices SET device_name = 'x'")
    c2.commit()


# ---- wiped=True ----
def test_wipe_report_clears_state_and_keeps_rest(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    before = repo.get(DID)
    assert before.wipe_required and before.applied_level == 2
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq) is True
    rec = repo.get(DID)
    assert not rec.wipe_required and rec.applied_level is None and rec.synced_db_version is None
    assert rec.wipe_seq == seq and rec.status == before.status == "SUSPENDED"
    assert rec.device_token_hash == before.device_token_hash and rec.access_level == before.access_level
    assert not conn.in_transaction


@pytest.mark.parametrize("seq_delta", [-1, 1], ids=["lower", "higher"])
def test_wipe_report_with_wrong_number_ignored(service, conn, repo, seq_delta):
    seq = _suspended_with_wipe(service, repo, conn) + 0
    before = repo.get(DID)
    wrong = seq + seq_delta
    if wrong < 1:
        wrong = seq + 5
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=wrong) is False
    assert repo.get(DID) == before


def test_duplicate_wipe_report_is_ignored(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq)
    done = repo.get(DID)
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq) is False
    assert repo.get(DID) == done


def test_wipe_report_accepted_after_reapproval(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    service.approve(DID, "승인", 2, "pw")
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq)
    rec = repo.get(DID)
    assert rec.status == "ACTIVE" and not rec.wipe_required


def test_wipe_report_ignores_out_of_range_unused_values(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    assert service.record_sync_complete(DID, db_version=-1, applied_level=7, wiped=True, wipe_seq=seq) is True
    assert not repo.get(DID).wipe_required


def test_suspend_after_report_raises_wipe_seq(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq)
    service.approve(DID, "승인", 2, "pw")
    service.record_sync_complete(DID, db_version=3, applied_level=2)
    service.suspend(DID, "pw")
    rec = repo.get(DID)
    assert rec.wipe_seq == seq + 1 and rec.wipe_required


# ---- 계약: 단말기가 실제 보내는 본문 ----
def test_device_wire_bodies_are_accepted(service, conn, repo):
    seq = _suspended_with_wipe(service, repo, conn)
    wipe = SyncCompleteRequest.model_validate_json(
        SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=seq).model_dump_json()
    )
    assert service.record_sync_complete(
        DID, db_version=wipe.db_version, applied_level=wipe.applied_level, wiped=wipe.wiped, wipe_seq=wipe.wipe_seq
    )
    service.approve(DID, "승인", 2, "pw")
    plain = SyncCompleteRequest.model_validate_json(
        SyncCompleteRequest(db_version=0, applied_level=2, doc_count=0).model_dump_json()
    )
    assert service.record_sync_complete(
        DID, db_version=plain.db_version, applied_level=plain.applied_level, wiped=plain.wiped, wipe_seq=plain.wipe_seq
    )


# ---- 입력 검사 ----
BAD = [
    dict(db_version=-1, applied_level=2),
    dict(db_version=True, applied_level=2),
    dict(db_version="3", applied_level=2),
    dict(db_version=None, applied_level=2),
    dict(db_version=2**63, applied_level=2),
    dict(db_version=1, applied_level=0),
    dict(db_version=1, applied_level=4),
    dict(db_version=1, applied_level=2.0),
    dict(db_version=1, applied_level=True),
    dict(db_version=1, applied_level="2"),
    dict(db_version=1, applied_level=2, wipe_seq=1),
    dict(db_version=1, applied_level=2, wiped=1),
    dict(db_version=1, applied_level=2, wiped="true"),
    dict(db_version=1, applied_level=2, wiped=0),
    dict(db_version=1, applied_level=2, wiped=1, wipe_seq=1),
    dict(db_version=0, applied_level=None, wiped="true", wipe_seq=1),
    dict(db_version=0, applied_level=None, wiped=True),
    dict(db_version=0, applied_level=None, wiped=True, wipe_seq=0),
    dict(db_version=0, applied_level=None, wiped=True, wipe_seq=True),
    dict(db_version=0, applied_level=None, wiped=True, wipe_seq="1"),
    dict(db_version=0, applied_level=None, wiped=True, wipe_seq=2**63),
]


@pytest.mark.parametrize("kwargs", BAD)
def test_bad_input_rejected_without_db_change(service, conn, repo, kwargs, monkeypatch):
    _active(service)
    before = repo.get(DID)

    def must_not_be_called(*a, **k):
        raise AssertionError("서비스 검사가 저장소 호출 전에 거절해야 합니다.")

    monkeypatch.setattr(service._devices, "record_sync_complete", must_not_be_called)
    with pytest.raises(ValueError):
        service.record_sync_complete(DID, **kwargs)
    assert repo.get(DID) == before and not conn.in_transaction


def test_bad_level_message_names_applied_level(service):
    _active(service)
    with pytest.raises(ValueError, match="applied_level"):
        service.record_sync_complete(DID, db_version=1, applied_level=9)


@pytest.mark.parametrize("did", ["x", "123E4567-E89B-42D3-A456-426614174000", None, 5])
def test_bad_device_id_rejected(service, did):
    with pytest.raises(ValueError):
        service.record_sync_complete(did, db_version=1, applied_level=1)


def test_open_transaction_rejected(service, conn):
    _active(service)
    conn.execute("BEGIN")
    conn.execute("UPDATE devices SET device_name = device_name")
    with pytest.raises(RuntimeError):
        service.record_sync_complete(DID, db_version=1, applied_level=1)
    conn.rollback()


def test_repository_error_rolls_back(service, conn, monkeypatch):
    _active(service)

    def boom(*a, **k):
        conn.execute("UPDATE devices SET device_name = 'zzz'")
        raise RuntimeError("boom")

    monkeypatch.setattr(service._devices, "record_sync_complete", boom)
    with pytest.raises(RuntimeError):
        service.record_sync_complete(DID, db_version=1, applied_level=1)
    assert not conn.in_transaction
    assert conn.execute("SELECT device_name FROM devices").fetchone()[0] == "승인"


# ---- 로그 ----
def test_logs(service, caplog):
    _active(service)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.record_sync_complete(DID, db_version=8, applied_level=2)
    infos = [r for r in caplog.records if r.levelno == logging.INFO and "동기화 완료 보고" in r.getMessage()]
    assert len(infos) == 1 and DID in infos[0].getMessage() and "db_version=8" in infos[0].getMessage()
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.record_sync_complete(OTHER, db_version=8, applied_level=2)
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
    assert any("무시" in r.getMessage() for r in caplog.records)


# ---- 경계값 ----
def test_max_values_boundary(service, conn, repo):
    _active(service)
    big = 2**63 - 1
    assert service.record_sync_complete(DID, db_version=big, applied_level=1) is True
    assert repo.get(DID).synced_db_version == big
    before = repo.get(DID)
    assert service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=big) is False
    assert repo.get(DID) == before


def test_input_checked_before_connection_state(service, conn):
    _active(service)
    conn.execute("BEGIN")
    conn.execute("UPDATE devices SET device_name = device_name")
    with pytest.raises(ValueError):
        service.record_sync_complete(DID, db_version=-1, applied_level=1)
    conn.rollback()


@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_base_exceptions_roll_back(service, conn, monkeypatch, exc):
    _active(service)

    def boom(*a, **k):
        conn.execute("UPDATE devices SET device_name = 'zzz'")
        raise exc("boom")

    monkeypatch.setattr(service._devices, "record_sync_complete", boom)
    with pytest.raises(exc):
        service.record_sync_complete(DID, db_version=1, applied_level=1)
    assert not conn.in_transaction
    assert conn.execute("SELECT device_name FROM devices").fetchone()[0] == "승인"


# ---- 저장소로 넘기는 값 ----
def test_repository_receives_normalized_values(service, conn, monkeypatch):
    _active(service)
    calls = []
    monkeypatch.setattr(service._devices, "record_sync_complete", lambda *a, **k: calls.append((a, k)) or False)
    service.record_sync_complete(DID, db_version=-5, applied_level=9, wiped=True, wipe_seq=3)
    service.record_sync_complete(DID, db_version=7, applied_level=2)
    assert calls[0] == ((DID,), dict(applied_level=None, synced_db_version=None, wiped=True, wipe_seq=3))
    assert calls[1] == ((DID,), dict(applied_level=2, synced_db_version=7, wiped=False, wipe_seq=None))


# ---- 오류 메시지 ----
@pytest.mark.parametrize(
    "kwargs,field",
    [
        (dict(db_version=1, applied_level=0), "applied_level"),
        (dict(db_version=1, applied_level=4), "applied_level"),
        (dict(db_version=1, applied_level=True), "applied_level"),
        (dict(db_version=1, applied_level="2"), "applied_level"),
        (dict(db_version=-1, applied_level=1), "db_version"),
        (dict(db_version="3", applied_level=1), "db_version"),
        (dict(db_version=0, applied_level=None, wiped=True, wipe_seq=0), "wipe_seq"),
        (dict(db_version=0, applied_level=None, wiped=True, wipe_seq="1"), "wipe_seq"),
        (dict(db_version=0, applied_level=None, wiped=True), "wipe_seq"),
        (dict(db_version=1, applied_level=1, wipe_seq=1), "wipe_seq"),
        (dict(db_version=1, applied_level=1, wiped=1), "wiped"),
    ],
)
def test_error_message_names_the_field(service, kwargs, field):
    _active(service)
    with pytest.raises(ValueError) as e:
        service.record_sync_complete(DID, **kwargs)
    assert field in str(e.value)


# ---- 로그 내용·비밀값 ----
def test_log_contents(service, conn, repo, caplog):
    _active(service)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.record_sync_complete(DID, db_version=8, applied_level=2)
    msg = [r.getMessage() for r in caplog.records if "동기화 완료 보고" in r.getMessage()][0]
    assert "wiped=False" in msg and "applied_level=2" in msg
    service.suspend(DID, "pw")
    seq = repo.get(DID).wipe_seq
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.record_sync_complete(DID, db_version=0, applied_level=None, wiped=True, wipe_seq=seq)
    assert any("wiped=True" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.record_sync_complete(OTHER, db_version=1, applied_level=1)
    assert any(OTHER in r.getMessage() and "무시" in r.getMessage() for r in caplog.records)


def test_logs_have_no_secrets(service, caplog):
    token = None
    service.request_registration(DID, "단말", SECRET)
    service.approve(DID, "승인", 2, "pw")
    token = service.issue_credential(DID, SECRET).device_token
    with caplog.at_level(logging.DEBUG):
        service.record_sync_complete(DID, db_version=1, applied_level=2)
    text = " | ".join(r.getMessage() for r in caplog.records)
    assert token not in text and SECRET not in text


# ---- 두 연결: 사용 중지 커밋 뒤 늦게 온 보고 ----
def test_late_report_after_suspend_commit_is_ignored(schema_sql, tmp_path):
    db = tmp_path / "t.db"
    c1 = connect_database(db)
    c1.executescript(schema_sql)
    c2 = connect_database(db)
    s1 = DeviceRegistryService(c1, admin_verifier=OkVerifier())
    s2 = DeviceRegistryService(c2, admin_verifier=OkVerifier())
    s1.request_registration(DID, "단말", SECRET)
    s1.approve(DID, "승인", 2, "pw")
    s1.record_sync_complete(DID, db_version=4, applied_level=2)
    s2.suspend(DID, "pw")
    assert s1.record_sync_complete(DID, db_version=9, applied_level=3) is False
    rec = DeviceRepository(c1).get(DID)
    assert rec.synced_db_version == 4 and rec.applied_level == 2
