"""오프라인 이력·사후 검증 저장소 시험 (P-12: OfflineRecordRepository, PostVerificationRepository).

실제 schema.sql을 적용한 메모리 DB(conftest의 conn)에 단말기 행을 직접 넣고 저장소만 부른다.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.ragcore.domain.api_schemas import OfflineRecord
from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository, utc_text
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository

DEV_A = "123e4567-e89b-42d3-a456-426614174001"
DEV_B = "123e4567-e89b-42d3-a456-426614174002"
T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
SRC = SourceRef(no=1, doc_name="정비 지침", version="v1", page=3, section="2.1", chunk_id="c-1")


def _device(conn: sqlite3.Connection, device_id: str) -> None:
    conn.execute(
        "INSERT INTO devices (device_id, status, reg_secret_hash, registered_at) VALUES (?, 'PENDING', 'h', ?)",
        (device_id, utc_text(T0)),
    )


@pytest.fixture
def db(conn: sqlite3.Connection) -> sqlite3.Connection:
    _device(conn, DEV_A)
    _device(conn, DEV_B)
    conn.commit()
    return conn


def rec(record_id: str, *, asked_at: datetime = T0, answer: str | None = "답", **kw) -> OfflineRecord:
    data = dict(
        record_id=record_id, asked_at=asked_at, question="질문?", processing_mode="NORMAL",
        answer_text=answer, abstain_reason=None if answer is not None else "NO_RESULT",
        evidence=[SRC] if answer is not None else [], db_version=3, access_level_at_query=2,
    )
    data.update(kw)
    return OfflineRecord.model_validate(data)


# ---------------------------------------------------------------- OfflineRecordRepository

def test_insert_queued_stores_queued_and_round_trips(db):
    repo = OfflineRecordRepository(db)
    kst = timezone(timedelta(hours=9))
    accepted, dups = repo.insert_queued(
        DEV_A, [rec("r1", asked_at=datetime(2026, 11, 1, 18, 0, tzinfo=kst), answer_confidence=0.7, regenerations=1)],
        T0,
    )
    assert (accepted, dups) == (["r1"], [])
    got = repo.get("r1")
    assert got.device_id == DEV_A and got.verify_status == "QUEUED"
    assert got.asked_at == "2026-11-01T09:00:00+00:00"      # UTC로 바꿔 저장
    assert got.received_at == utc_text(T0)
    assert got.evidence == (SRC,) and got.answer_confidence == 0.7 and got.regenerations == 1
    assert got.processing_mode == "NORMAL" and got.abstain_reason is None
    assert repo.get("없음") is None


def test_insert_queued_naive_asked_at_is_utc_and_abstain_stored(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1", asked_at=datetime(2026, 11, 1, 9, 0), answer=None)], T0)
    got = repo.get("r1")
    assert got.asked_at == "2026-11-01T09:00:00+00:00"
    assert got.answer_text is None and got.abstain_reason == "NO_RESULT" and got.evidence == ()


def test_insert_queued_duplicates_existing_and_within_batch(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1")], T0)
    accepted, dups = repo.insert_queued(DEV_A, [rec("r2"), rec("r1"), rec("r2", question="다른 질문"), rec("r3")], T0)
    assert accepted == ["r2", "r3"]
    assert dups == ["r1", "r2"]
    assert repo.get("r2").question == "질문?"       # 뒤에 온 같은 id는 덮어쓰지 않는다


def test_insert_queued_other_device_same_id_is_duplicate_and_kept(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1")], T0)
    accepted, dups = repo.insert_queued(DEV_B, [rec("r1", question="B 질문")], T0)
    assert (accepted, dups) == ([], ["r1"])
    got = repo.get("r1")
    assert got.device_id == DEV_A and got.question == "질문?"


def test_insert_queued_unknown_device_violates_fk(db):
    with pytest.raises(sqlite3.IntegrityError):
        OfflineRecordRepository(db).insert_queued("없는-단말기", [rec("r1")], T0)


def test_insert_check_violation_raises_instead_of_duplicate(db):
    """ISS-219: CHECK(regenerations >= 0) 위반은 OR IGNORE처럼 중복으로 숨지 않고 오류로 올라간다."""
    repo = OfflineRecordRepository(db)
    with pytest.raises(sqlite3.IntegrityError):
        repo.insert_queued(DEV_A, [rec("r1", regenerations=-1)], T0)
    assert repo.get("r1") is None


def test_insert_keeps_earlier_rows_in_transaction_after_duplicate(db):
    """기본 키 충돌은 그 문장만 되돌린다. 같은 트랜잭션의 앞뒤 건은 남는다."""
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1")], T0)
    assert repo.insert_queued(DEV_A, [rec("r2"), rec("r1"), rec("r3")], T0) == (["r2", "r3"], ["r1"])
    db.commit()
    assert repo.get("r2") is not None and repo.get("r3") is not None


def test_claim_next_oldest_received_then_rowid(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("late")], T0 + timedelta(minutes=5))
    repo.insert_queued(DEV_A, [rec("b"), rec("a")], T0)       # 같은 received_at이면 넣은 순서
    order = []
    while (claimed := repo.claim_next()) is not None:
        assert claimed.verify_status == "RUNNING"
        order.append(claimed.record_id)
    assert order == ["b", "a", "late"]
    assert repo.claim_next() is None


def test_claim_next_skips_non_queued(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1"), rec("r2")], T0)
    assert repo.set_status("r1", "DONE")
    assert repo.claim_next().record_id == "r2"
    assert repo.claim_next() is None


def test_claim_next_retries_when_candidate_taken(db):
    """후보를 고른 뒤 다른 쪽이 먼저 바꿨으면(조건부 UPDATE 실패) 다음 후보를 본다."""
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1"), rec("r2")], T0)
    real_set = repo.set_status
    calls = []

    def racing_set(record_id, status, *, expected=None):
        if not calls:
            db.execute("UPDATE offline_records SET verify_status='RUNNING' WHERE record_id=?", (record_id,))
        calls.append(record_id)
        return real_set(record_id, status, expected=expected)

    repo.set_status = racing_set
    assert repo.claim_next().record_id == "r2"
    assert calls == ["r1", "r2"]


def test_set_status_expected_and_invalid(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1")], T0)
    assert repo.set_status("r1", "DONE", expected="RUNNING") is False
    assert repo.get("r1").verify_status == "QUEUED"
    assert repo.set_status("r1", "RUNNING", expected="QUEUED") is True
    assert repo.set_status("r1", "FAILED") is True
    assert repo.get("r1").verify_status == "FAILED"
    assert repo.set_status("없음", "DONE") is False
    with pytest.raises(ValueError):
        repo.set_status("r1", "WAITING")
    with pytest.raises(ValueError):
        repo.set_status("r1", "DONE", expected="WAITING")


def test_requeue_running(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1"), rec("r2"), rec("r3")], T0)
    repo.set_status("r1", "RUNNING")
    repo.set_status("r2", "RUNNING")
    repo.set_status("r3", "DONE")
    assert repo.requeue_running() == 2
    assert [repo.get(i).verify_status for i in ("r1", "r2", "r3")] == ["QUEUED", "QUEUED", "DONE"]
    assert repo.requeue_running() == 0


def test_count_by_status_filters(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("a1", asked_at=T0), rec("a2", asked_at=T0 + timedelta(hours=1))], T0)
    repo.insert_queued(DEV_B, [rec("b1", asked_at=T0 + timedelta(hours=2))], T0)
    repo.set_status("a2", "DONE")
    assert repo.count_by_status() == {"QUEUED": 2, "RUNNING": 0, "DONE": 1, "FAILED": 0}
    assert repo.count_by_status(DEV_A) == {"QUEUED": 1, "RUNNING": 0, "DONE": 1, "FAILED": 0}
    # [from, to): 끝 시각은 빠진다
    h1, h2 = utc_text(T0 + timedelta(hours=1)), utc_text(T0 + timedelta(hours=2))
    assert repo.count_by_status(asked_from=h1, asked_to=h2) == {"QUEUED": 0, "RUNNING": 0, "DONE": 1, "FAILED": 0}
    assert repo.count_by_status(asked_from=h1)["QUEUED"] == 1
    assert repo.count_by_status(asked_to=h1) == {"QUEUED": 1, "RUNNING": 0, "DONE": 0, "FAILED": 0}
    assert repo.count_by_status(DEV_B, asked_to=h1) == dict.fromkeys(("QUEUED", "RUNNING", "DONE", "FAILED"), 0)
    assert repo.count_by_status(DEV_B, asked_from=h1)["QUEUED"] == 1


# ---------------------------------------------------------------- PostVerificationRepository

def _save(pv, record_id, verdict=Verdict.MATCH, at=T0, **kw):
    args = dict(server_answer="서버 답", server_sources=[SRC], server_processing_mode="NORMAL",
                ensemble={"agree": 2}, verified_at=at)
    args.update(kw)
    return pv.save(record_id, verdict, **args)


def _seed(db):
    OfflineRecordRepository(db).insert_queued(
        DEV_A, [rec("a1", asked_at=T0), rec("a2", asked_at=T0 + timedelta(hours=1)), rec("a3", asked_at=T0)], T0
    )
    OfflineRecordRepository(db).insert_queued(DEV_B, [rec("b1", asked_at=T0 + timedelta(hours=2))], T0)


def test_save_get_and_max_seq(db):
    _seed(db)
    pv = PostVerificationRepository(db)
    assert pv.max_seq() == 0
    s1 = _save(pv, "a1")
    s2 = _save(pv, "b1", Verdict.SERVER_UNCONFIRMED, server_answer=None, server_sources=[],
               server_processing_mode=None, ensemble=None)
    assert s2 > s1 >= 1 and pv.max_seq() == s2
    row = pv.get("a1")
    assert row.seq == s1 and row.verdict is Verdict.MATCH and row.server_answer == "서버 답"
    assert row.server_sources == (SRC,) and row.ensemble == {"agree": 2}
    assert row.verified_at == utc_text(T0) and row.delivered_at is None
    other = pv.get("b1")
    assert other.server_answer is None and other.server_sources == () and other.ensemble is None
    assert pv.get("a2") is None


def test_save_twice_and_unknown_record_raise(db):
    _seed(db)
    pv = PostVerificationRepository(db)
    _save(pv, "a1")
    with pytest.raises(sqlite3.IntegrityError):
        _save(pv, "a1", Verdict.MISMATCH)
    with pytest.raises(sqlite3.IntegrityError):
        _save(pv, "없음")
    with pytest.raises(ValueError):
        _save(pv, "a2", "WRONG")


def test_list_after_device_and_order(db):
    _seed(db)
    pv = PostVerificationRepository(db)
    s_a2 = _save(pv, "a2")
    _save(pv, "b1")
    s_a1 = _save(pv, "a1")
    s_a3 = _save(pv, "a3")
    got = pv.list_after(DEV_A, 0, 10)
    assert [j.result.seq for j in got] == [s_a2, s_a1, s_a3]
    assert [j.record.record_id for j in got] == ["a2", "a1", "a3"]
    assert got[0].record.device_id == DEV_A and got[0].result.record_id == "a2"
    assert [j.record.record_id for j in pv.list_after(DEV_A, s_a2, 1)] == ["a1"]
    assert pv.list_after(DEV_A, s_a3, 10) == []
    assert [j.record.record_id for j in pv.list_after(DEV_B, 0, 10)] == ["b1"]
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            pv.list_after(DEV_A, 0, bad)


def test_mark_delivered_and_has_undelivered(db):
    _seed(db)
    pv = PostVerificationRepository(db)
    assert pv.has_undelivered(DEV_A) is False
    s1 = _save(pv, "a1")
    _save(pv, "b1")
    s3 = _save(pv, "a2")
    assert pv.has_undelivered(DEV_A) and pv.has_undelivered(DEV_B)
    at = T0 + timedelta(days=1)
    assert pv.mark_delivered(DEV_A, s1, at) == 1
    assert pv.get("a1").delivered_at == utc_text(at)
    assert pv.get("a2").delivered_at is None
    assert pv.has_undelivered(DEV_A)
    # 이미 찍힌 것은 다시 바꾸지 않고, 다른 단말기 것은 건드리지 않는다
    assert pv.mark_delivered(DEV_A, s3, at + timedelta(hours=1)) == 1
    assert pv.get("a1").delivered_at == utc_text(at)
    assert pv.get("b1").delivered_at is None
    assert pv.has_undelivered(DEV_A) is False and pv.has_undelivered(DEV_B) is True
    assert pv.mark_delivered(DEV_A, s3, at) == 0


def test_list_for_summary_filters_and_order(db):
    _seed(db)
    pv = PostVerificationRepository(db)
    s_a1 = _save(pv, "a1")
    _save(pv, "a2")
    s_a3 = _save(pv, "a3")
    _save(pv, "b1")
    # 질문 시각 최신순, 같으면 seq 큰 것 먼저
    assert [j.record.record_id for j in pv.list_for_summary(None, None, None)] == ["b1", "a2", "a3", "a1"]
    assert s_a3 > s_a1
    assert [j.record.record_id for j in pv.list_for_summary(DEV_A, None, None)] == ["a2", "a3", "a1"]
    h1, h2 = utc_text(T0 + timedelta(hours=1)), utc_text(T0 + timedelta(hours=2))
    assert [j.record.record_id for j in pv.list_for_summary(None, h1, h2)] == ["a2"]
    assert [j.record.record_id for j in pv.list_for_summary(None, None, h1)] == ["a3", "a1"]
    assert [j.record.record_id for j in pv.list_for_summary(DEV_B, h1, None)] == ["b1"]
    assert pv.list_for_summary(DEV_B, None, h1) == []


def test_claim_next_exclude_ids_skips_them(db):
    repo = OfflineRecordRepository(db)
    repo.insert_queued(DEV_A, [rec("r1"), rec("r2"), rec("r3")], T0)
    assert repo.claim_next(exclude_ids={"r1"}).record_id == "r2"
    assert repo.claim_next(exclude_ids={"r1", "r3"}) is None       # 남은 후보가 모두 제외됨
    assert repo.get("r1").verify_status == "QUEUED" and repo.get("r3").verify_status == "QUEUED"
    assert repo.claim_next(exclude_ids=set()).record_id == "r1"    # 빈 집합은 제외 없음
    assert repo.claim_next(exclude_ids=None).record_id == "r3"
    assert repo.claim_next(exclude_ids={"r1"}) is None


def _plan(conn, sql, params):
    return " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_has_undelivered_walks_undelivered_verdicts_not_device_records(db):
    """단말기 이력 전체를 훑지 않는다: 판정 쪽(delivered_at 인덱스)에서 시작해 이력은 기본키로 찾는다."""
    from ondevice_rag.server.storage import post_verification_repository as module

    _seed(db)
    pv = PostVerificationRepository(db)
    _save(pv, "a1")
    plan = _plan(db, module._HAS_UNDELIVERED_SQL, (DEV_A,))
    assert "idx_post_verifications_delivery" in plan
    assert "idx_offline_records_device_asked" not in plan


def test_list_after_starts_from_verdict_rowid_range(db):
    """list_after는 seq(rowid) 범위에서 시작해 이력을 기본키로 찾는다(단말기 이력 전체를 훑고 정렬하지 않는다)."""
    from ondevice_rag.server.storage import post_verification_repository as module

    _seed(db)
    plan = _plan(db, module._LIST_AFTER_SQL.format(columns=module._JOIN_COLUMNS), (DEV_A, 5, 50))
    assert "rowid>?" in plan
    assert "idx_offline_records_device_asked" not in plan and "TEMP B-TREE" not in plan
