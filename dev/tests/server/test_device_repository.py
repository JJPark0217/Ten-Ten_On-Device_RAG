"""DeviceRepository 시험 (S-36). 실제 schema.sql을 적용한 메모리 DB를 쓴다."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.server.storage.device_repository import DeviceRepository

T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-01-02T00:00:00+00:00"


@pytest.fixture
def repo(conn: sqlite3.Connection) -> DeviceRepository:
    return DeviceRepository(conn)


def _active(repo: DeviceRepository, device_id: str = "d1", level: int = 2) -> None:
    repo.register(device_id, "단말1", "rs-hash", now=T0)
    assert repo.approve(device_id, "승인이름", level)


def test_register_creates_pending(repo):
    rec, created = repo.register("d1", "단말1", "rs-hash", now=T0)
    assert created is True
    assert (rec.device_id, rec.device_name, rec.status) == ("d1", "단말1", "PENDING")
    assert rec.reg_secret_hash == "rs-hash"
    assert rec.registered_at == T0
    assert rec.access_level is None and rec.device_token_hash is None
    assert rec.credential_pickup_pending is False and rec.wipe_required is False


def test_register_again_keeps_record(repo):
    repo.register("d1", "단말1", "rs-hash", now=T0)
    repo.approve("d1", "승인이름", 2)
    rec, created = repo.register("d1", "다른이름", "other-hash", now=T1)
    assert created is False
    assert rec.device_name == "승인이름" and rec.status == "ACTIVE"
    assert rec.reg_secret_hash == "rs-hash" and rec.registered_at == T0


def test_register_default_now_is_utc_iso(repo):
    rec, _ = repo.register("d1", "n", "h")
    assert datetime.fromisoformat(rec.registered_at).utcoffset().total_seconds() == 0


def test_get_missing_and_list_order(repo):
    assert repo.get("nope") is None
    repo.register("b", "n", "h", now=T1)
    repo.register("a", "n", "h", now=T1)
    repo.register("c", "n", "h", now=T0)
    assert [d.device_id for d in repo.list_all()] == ["c", "a", "b"]


def test_get_by_token_hash(repo):
    _active(repo)
    assert repo.get_by_token_hash("tok") is None
    repo.claim_credential("d1", "tok")
    assert repo.get_by_token_hash("tok").device_id == "d1"
    assert repo.get_by_token_hash("") is None
    assert repo.get_by_token_hash(None) is None
    assert repo.get_by_token_hash("other") is None


def test_approve_sets_active_and_pickup(repo):
    repo.register("d1", "단말1", "h", now=T0)
    assert repo.approve("d1", "새이름", 3) is True
    rec = repo.get("d1")
    assert (rec.status, rec.device_name, rec.access_level) == ("ACTIVE", "새이름", 3)
    assert rec.credential_pickup_pending is True and rec.device_token_hash is None


def test_approve_missing_returns_false(repo):
    assert repo.approve("nope", "n", 1) is False


@pytest.mark.parametrize("level", [0, 4, -1, True, None])
def test_approve_rejects_bad_level(repo, level):
    repo.register("d1", "n", "h")
    with pytest.raises(ValueError):
        repo.approve("d1", "n", level)
    assert repo.get("d1").status == "PENDING"


def test_reapprove_suspended_keeps_token(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.suspend("d1")
    assert repo.approve("d1", "n2", 1) is True
    rec = repo.get("d1")
    assert rec.status == "ACTIVE" and rec.device_token_hash == "tok"
    assert rec.credential_pickup_pending is False
    assert rec.wipe_required is True  # 삭제 완료 보고 전까지 유지


def test_reapprove_suspended_without_token_requires_pickup(repo):
    _active(repo)
    repo.suspend("d1")
    repo.approve("d1", "n2", 1)
    assert repo.get("d1").credential_pickup_pending is True


def test_claim_credential_once(repo):
    _active(repo)
    assert repo.claim_credential("d1", "tok1") is True
    assert repo.claim_credential("d1", "tok2") is False
    rec = repo.get("d1")
    assert rec.device_token_hash == "tok1" and rec.credential_pickup_pending is False


def test_claim_credential_conditions(repo):
    repo.register("d1", "n", "h")
    assert repo.claim_credential("d1", "tok") is False  # PENDING
    assert repo.get("d1").device_token_hash is None
    assert repo.claim_credential("nope", "tok") is False
    with pytest.raises(ValueError):
        repo.claim_credential("d1", "")


def test_claim_credential_blocked_when_suspended_before_pickup(repo):
    _active(repo)
    repo.suspend("d1")
    assert repo.claim_credential("d1", "tok") is False
    assert repo.get("d1").device_token_hash is None


def test_claim_credential_allowed_when_suspended_with_wipe_pending(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.record_sync_complete("d1", 2, 5, False)
    repo.reset_credential("d1")
    repo.suspend("d1")
    rec = repo.get("d1")
    assert rec.status == "SUSPENDED" and rec.wipe_required and rec.credential_pickup_pending
    assert repo.claim_credential("d1", "tok2") is True
    assert repo.claim_credential("d1", "tok3") is False
    rec = repo.get("d1")
    assert rec.device_token_hash == "tok2" and rec.credential_pickup_pending is False and rec.status == "SUSPENDED"


def test_claim_credential_race_across_connections(tmp_path, schema_sql):
    """서로 다른 두 연결이 동시에 수령해도 한 번만 성공한다."""
    path = tmp_path / "s.db"
    c1, c2 = connect_database(path), connect_database(path)
    try:
        c1.executescript(schema_sql)
        r1, r2 = DeviceRepository(c1), DeviceRepository(c2)
        r1.register("d1", "n", "h")
        r1.approve("d1", "n", 1)
        c1.commit()
        first = r1.claim_credential("d1", "tok1")
        c1.commit()
        second = r2.claim_credential("d1", "tok2")
        c2.commit()
        assert (first, second) == (True, False)
        assert r2.get("d1").device_token_hash == "tok1"
    finally:
        c1.close()
        c2.close()


def test_reset_credential(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    assert repo.reset_credential("d1") is True
    rec = repo.get("d1")
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True
    assert repo.claim_credential("d1", "tok2") is True


def test_reset_credential_requires_active(repo):
    repo.register("d1", "n", "h")
    assert repo.reset_credential("d1") is False  # PENDING
    _active(repo, "d2")
    repo.claim_credential("d2", "tok")
    repo.suspend("d2")
    assert repo.reset_credential("d2") is False
    assert repo.get("d2").device_token_hash == "tok"


def test_set_access_level(repo):
    _active(repo, level=1)
    assert repo.set_access_level("d1", 3) is True
    assert repo.get("d1").access_level == 3
    assert repo.set_access_level("d1", 3) is False           # 같은 등급
    assert repo.set_access_level("nope", 3) is False
    with pytest.raises(ValueError):
        repo.set_access_level("d1", 9)
    with pytest.raises(ValueError):
        repo.set_access_level("d1", True)
    assert repo.get("d1").access_level == 3


def test_set_access_level_requires_active_and_changes_nothing_else(repo):
    repo.register("p1", "n", "h")
    assert repo.set_access_level("p1", 2) is False          # PENDING: 등급은 승인 때 정한다
    assert repo.get("p1").access_level is None
    _active(repo, "d2", level=1)
    repo.claim_credential("d2", "tok")
    repo.suspend("d2")
    before = repo.get("d2")
    assert repo.set_access_level("d2", 3) is False          # SUSPENDED
    assert repo.get("d2") == before
    _active(repo, "d3", level=1)
    before = repo.get("d3")
    assert repo.set_access_level("d3", 2) is True
    assert repo.get("d3") == replace(before, access_level=2)   # 다른 열은 그대로


def test_set_access_level_fixes_active_row_with_null_level(repo, conn):
    _active(repo, level=1)
    conn.execute("UPDATE devices SET access_level = NULL WHERE device_id = 'd1'")
    assert repo.set_access_level("d1", 1) is True            # NULL IS NOT 1
    assert repo.get("d1").access_level == 1


def test_set_access_level_changes_only_the_given_device(repo):
    _active(repo, "d1", level=1)
    _active(repo, "d2", level=1)
    other = repo.get("d2")
    assert repo.set_access_level("d1", 3) is True             # 같은 상태의 다른 ACTIVE 단말기가 있어도 한 행만
    assert repo.get("d1").access_level == 3
    assert repo.get("d2") == other


def test_set_access_level_rejects_none(repo):
    _active(repo, level=2)
    with pytest.raises(ValueError):
        repo.set_access_level("d1", None)                     # ACTIVE 단말기의 등급을 NULL로 비울 수 없다
    assert repo.get("d1").access_level == 2


def test_suspend_with_token_requires_wipe_and_keeps_token(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.status == "SUSPENDED" and rec.wipe_required is True
    assert rec.device_token_hash == "tok"


def test_suspend_without_token_does_not_require_wipe(repo):
    _active(repo)
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.status == "SUSPENDED" and rec.wipe_required is False


@pytest.mark.parametrize("record", [(2, None), (None, 5), (2, 5)], ids=["level", "version", "both"])
def test_suspend_after_reset_credential_still_requires_wipe(repo, record):
    """토큰만 비워진(재설정) 단말기도 동기화 기록이 있으면 삭제 지시가 걸린다."""
    _active(repo)
    repo.claim_credential("d1", "tok")
    assert repo.record_sync_complete("d1", record[0], record[1], wiped=False)
    assert repo.reset_credential("d1") is True
    assert repo.get("d1").device_token_hash is None
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.wipe_required is True and rec.wipe_seq == 1 and rec.device_token_hash is None


def test_suspend_reset_after_wipe_report_without_heartbeat_does_not_require_wipe_again(repo):
    """heartbeat 기록이 한 번도 없으면 삭제 완료 → 재승인 → 재설정 → 사용 중지에서 새 지시가 없다.
    실제로는 heartbeat의 last_seen_at 쓰기가 모두 잠금 대기로 건너뛰어진 극단 사례에서만 생긴다(조건을 하나씩 떼어 본다)."""
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.record_sync_complete("d1", 2, 5, wiped=False)
    repo.suspend("d1")
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1) is True
    repo.approve("d1", "n", 2)
    repo.reset_credential("d1")
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.wipe_required is False and rec.wipe_seq == 1


def test_suspend_reset_after_wipe_report_with_heartbeat_requires_wipe_again(repo):
    """삭제 보고 뒤 heartbeat가 있었으면 재승인→재설정→사용 중지에서 다시 지시한다(토큰을 그대로 둔 재승인과 같은 동작)."""
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.record_sync_complete("d1", 2, 5, wiped=False)
    repo.suspend("d1")
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1, now="2026-11-26T00:00:10Z") is True
    repo.touch_last_seen("d1", "2026-11-26T00:00:15Z")         # 삭제 보고 뒤 heartbeat만 남긴다(사용 중지 중에도 온다)
    repo.approve("d1", "n", 2)
    repo.reset_credential("d1")
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.wipe_required is True and rec.wipe_seq == 2 and rec.device_token_hash is None
    assert rec.credential_pickup_pending is True                # 사용 중지 상태에서도 토큰을 한 번 받아 지시를 받는다


def test_suspend_after_reset_with_heartbeat_but_lost_sync_report_requires_wipe(repo):
    """ISS-154 ①: 동기화는 마쳤지만 완료 보고가 닿기 전(서버 동기화 기록 NULL)에 재설정→사용 중지해도 지시한다."""
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.touch_last_seen("d1", "2026-11-26T00:00:00Z")         # 동기화 전 heartbeat(동기화는 연결 확인 뒤에만 시작)
    rec = repo.get("d1")
    assert rec.applied_level is None and rec.synced_db_version is None
    assert repo.reset_credential("d1") is True
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.wipe_required is True and rec.wipe_seq == 1
    assert rec.device_token_hash is None and rec.credential_pickup_pending is True


def test_suspend_with_only_heartbeat_record_requires_wipe(repo):
    """토큰·동기화 기록 없이 heartbeat 기록만 남은 ACTIVE 단말기도 지시한다(각 조건이 단독으로 충분한지)."""
    _active(repo)
    repo.touch_last_seen("d1", "2026-11-26T00:00:00Z")
    assert repo.suspend("d1") is True
    rec = repo.get("d1")
    assert rec.wipe_required is True and rec.wipe_seq == 1


def test_suspend_only_active(repo):
    repo.register("d1", "n", "h")
    assert repo.suspend("d1") is False
    assert repo.get("d1").status == "PENDING"
    _active(repo, "d2")
    repo.claim_credential("d2", "tok")
    repo.suspend("d2")
    assert repo.suspend("d2") is False
    assert repo.suspend("nope") is False


def test_touch_last_seen(repo):
    _active(repo)
    assert repo.touch_last_seen("d1", now=T1) is True
    assert repo.get("d1").last_seen_at == T1
    assert repo.touch_last_seen("nope", now=T1) is False
    repo.touch_last_seen("d1")
    stamp = repo.get("d1").last_seen_at
    assert stamp is not None and stamp != T1 and stamp.endswith("+00:00")
    assert datetime.fromisoformat(stamp).tzinfo is not None


def test_record_sync_complete_normal(repo):
    _active(repo)
    assert repo.record_sync_complete("d1", 2, 7, wiped=False, now=T1) is True
    rec = repo.get("d1")
    assert (rec.applied_level, rec.synced_db_version, rec.synced_at) == (2, 7, T1)


def test_record_sync_complete_wiped_clears_state(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.record_sync_complete("d1", 2, 7, wiped=False, now=T0)
    repo.suspend("d1")
    assert repo.get("d1").wipe_required is True
    assert repo.record_sync_complete("d1", 3, 9, wiped=True, now=T1, wipe_seq=1) is True
    rec = repo.get("d1")
    assert rec.wipe_required is False and rec.status == "SUSPENDED"
    assert rec.applied_level is None and rec.synced_db_version is None
    assert rec.synced_at == T1


def test_record_sync_complete_ignores_non_wipe_report_when_suspended(repo):
    _active(repo)
    repo.claim_credential("d1", "tok")
    repo.record_sync_complete("d1", 1, 3, wiped=False, now=T0)
    repo.suspend("d1")
    assert repo.record_sync_complete("d1", 3, 9, wiped=False, now=T1) is False
    rec = repo.get("d1")
    assert (rec.applied_level, rec.synced_db_version, rec.synced_at) == (1, 3, T0)
    assert rec.wipe_required is True


def test_record_sync_complete_validation_and_missing(repo):
    _active(repo)
    with pytest.raises(ValueError):
        repo.record_sync_complete("d1", 5, 1, wiped=False)
    assert repo.record_sync_complete("d1", None, None, wiped=False, now=T1) is True
    assert repo.record_sync_complete("nope", 1, 1, wiped=False) is False
    assert repo.record_sync_complete("nope", None, None, wiped=True, wipe_seq=1) is False


def test_repository_does_not_commit(tmp_path, schema_sql):
    path = tmp_path / "s.db"
    c1, c2 = connect_database(path), connect_database(path)
    try:
        c1.executescript(schema_sql)
        DeviceRepository(c1).register("d1", "n", "h")
        assert DeviceRepository(c2).get("d1") is None  # 커밋 전에는 안 보임
        c1.commit()
        assert DeviceRepository(c2).get("d1") is not None
    finally:
        c1.close()
        c2.close()


def test_get_by_token_hash_never_matches_empty_string_token(conn, repo):
    _active(repo)
    conn.execute("UPDATE devices SET device_token_hash = '' WHERE device_id = 'd1'")
    assert repo.get_by_token_hash("") is None


def _suspended_with_token(repo, device_id="d1"):
    _active(repo, device_id)
    repo.claim_credential(device_id, "tok-" + device_id)
    repo.suspend(device_id)


def test_suspend_increments_wipe_seq_only_when_token_exists(repo):
    _active(repo)
    assert repo.get("d1").wipe_seq == 0
    repo.suspend("d1")  # 토큰 없음
    assert repo.get("d1").wipe_seq == 0 and repo.get("d1").wipe_required is False
    _suspended_with_token(repo, "d2")
    assert (repo.get("d2").wipe_seq, repo.get("d2").wipe_required) == (1, True)


def test_wiped_report_requires_current_wipe_seq(repo):
    _suspended_with_token(repo)
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=2, now=T1) is False
    assert repo.get("d1").wipe_required is True
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1, now=T1) is True
    assert repo.get("d1").wipe_required is False


@pytest.mark.parametrize("seq", [None, 0, -1, True, "1"])
def test_wiped_report_rejects_missing_or_bad_wipe_seq(repo, seq):
    _suspended_with_token(repo)
    with pytest.raises(ValueError):
        repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=seq)
    assert repo.get("d1").wipe_required is True


def test_duplicate_wiped_report_is_ignored(repo):
    _suspended_with_token(repo)
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1, now=T0) is True
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1, now=T1) is False
    assert repo.get("d1").synced_at == T0


def test_stale_wiped_report_does_not_clear_new_wipe_instruction(repo):
    """사용 중지 → 삭제 보고 → 재승인 → 재사용 중지 뒤 도착한 첫 삭제의 중복 보고는 새 지시를 지우지 못한다."""
    _suspended_with_token(repo)
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1) is True
    repo.approve("d1", "n", 2)
    repo.suspend("d1")
    rec = repo.get("d1")
    assert (rec.wipe_required, rec.wipe_seq) == (True, 2)
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1) is False
    assert repo.get("d1").wipe_required is True
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=2) is True
    assert repo.get("d1").wipe_required is False


def test_completed_wipe_duplicate_does_not_erase_resynced_state(repo):
    _suspended_with_token(repo)
    repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1)
    repo.approve("d1", "n", 2)
    repo.record_sync_complete("d1", 2, 9, wiped=False, now=T1)
    assert repo.record_sync_complete("d1", None, None, wiped=True, wipe_seq=1) is False
    rec = repo.get("d1")
    assert (rec.applied_level, rec.synced_db_version) == (2, 9)


def test_non_wipe_report_ignored_while_wipe_pending_even_if_active(repo):
    """재승인했지만 삭제 완료 전(ACTIVE이면서 wipe_required=1)에 온 일반 보고는 반영하지 않는다."""
    _suspended_with_token(repo)
    repo.approve("d1", "n", 2)
    rec = repo.get("d1")
    assert rec.status == "ACTIVE" and rec.wipe_required is True
    assert repo.record_sync_complete("d1", 2, 9, wiped=False, now=T1) is False
    assert repo.get("d1").synced_db_version is None


def test_schema_rejects_wipe_required_without_seq(conn):
    repo = DeviceRepository(conn)
    _active(repo)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE devices SET wipe_required = 1 WHERE device_id = 'd1'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE devices SET wipe_seq = -1 WHERE device_id = 'd1'")
