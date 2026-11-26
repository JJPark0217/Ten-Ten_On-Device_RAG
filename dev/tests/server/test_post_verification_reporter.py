"""사후 검증 결과 리포터 시험 (P-07 summarize, P-08 results_for, heartbeat results_ready).

실제 schema.sql을 적용한 메모리 DB에 오프라인 이력·판정을 직접 넣고 리포터의 계약(모듈 머리말)을 본다.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from ondevice_rag.ragcore.domain.api_schemas import HeartbeatQuery
from ondevice_rag.ragcore.domain.enums import DeviceStatus, Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity
from ondevice_rag.server.storage.offline_record_repository import utc_text
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository
from ondevice_rag.server.verification import post_verification_reporter as module
from ondevice_rag.server.verification.post_verification_reporter import (
    VERIFICATION_DB_ID_KEY,
    PostVerificationReporter,
)

DID = "123e4567-e89b-42d3-a456-426614174000"
OTHER = "223e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
LOGGER = "ondevice_rag.server.verification.post_verification_reporter"


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


@pytest.fixture(autouse=True)
def _kst(monkeypatch):
    monkeypatch.setattr(module, "_local_tz", lambda: KST)


@pytest.fixture
def service(conn) -> DeviceRegistryService:
    svc = DeviceRegistryService(conn, admin_verifier=OkVerifier())
    for did in (DID, OTHER):
        svc.request_registration(did, "단말", SECRET)
        svc.approve(did, "승인", 2, "pw")
    return svc


@pytest.fixture
def reporter(conn, service) -> PostVerificationReporter:
    return PostVerificationReporter(conn, now=lambda: NOW)


def _identity(did=DID, level=2, status=DeviceStatus.ACTIVE) -> DeviceIdentity:
    return DeviceIdentity(did, status, level, None, False, 0)


def _src(doc="문서", version="1", no=1) -> SourceRef:
    return SourceRef(no=no, doc_name=doc, version=version, page=1, section="1", chunk_id=f"{doc}-{version}-{no}")


def _doc(conn, name="문서", version="1", level=1, status="REGISTERED"):
    conn.execute(
        """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash,
           uploaded_at) VALUES (?, ?, ?, ?, 1, 'p', 'h', '2026-01-01T00:00:00')""",
        (name, version, level, status),
    )
    conn.commit()


_counter = iter(range(1, 10**6))


def _record(conn, did=DID, asked_at=None, status="DONE", answer="오프라인 답", risk="R1", question=None) -> str:
    rid = f"rec-{next(_counter):06d}"
    conn.execute(
        """INSERT INTO offline_records(record_id, device_id, asked_at, question, risk_level, processing_mode,
               answer_text, evidence_json, db_version, access_level_at_query, received_at, verify_status)
           VALUES (?, ?, ?, ?, ?, 'OFFLINE', ?, '[]', 1, 2, ?, ?)""",
        (rid, did, utc_text(asked_at or NOW), question or f"질문 {rid}", risk, answer, utc_text(NOW), status),
    )
    conn.commit()
    return rid


def _verdict(conn, verdict, did=DID, asked_at=None, sources=(), server_answer="서버 답", **kw) -> tuple[str, int]:
    rid = _record(conn, did=did, asked_at=asked_at, **kw)
    seq = PostVerificationRepository(conn).save(
        rid, verdict, server_answer=server_answer, server_sources=list(sources), server_processing_mode="SERVER",
        ensemble=None, verified_at=NOW,
    )
    conn.commit()
    return rid, seq


def _db_id(conn) -> str:
    return conn.execute("SELECT value FROM server_settings WHERE key = ?", (VERIFICATION_DB_ID_KEY,)).fetchone()[0]


def _delivered(conn, rid):
    return conn.execute("SELECT delivered_at FROM post_verifications WHERE record_id = ?", (rid,)).fetchone()[0]


# ================================================================ summarize (P-07)

def test_summarize_counts_rate_and_details(conn, reporter):
    t0 = NOW - timedelta(hours=5)
    _verdict(conn, Verdict.MATCH, asked_at=t0)
    _verdict(conn, Verdict.MATCH, asked_at=t0)
    mismatch, _ = _verdict(conn, Verdict.MISMATCH, asked_at=t0 + timedelta(minutes=1))
    unconfirmed, _ = _verdict(conn, Verdict.SERVER_UNCONFIRMED, asked_at=t0 + timedelta(minutes=2))
    _verdict(conn, Verdict.NEW_ANSWER, asked_at=t0)
    _verdict(conn, Verdict.BOTH_ABSTAINED, asked_at=t0)
    _record(conn, status="FAILED")
    _record(conn, status="QUEUED")
    _record(conn, status="RUNNING")
    summary = reporter.summarize(None, None, None)
    assert summary.counts == {"MATCH": 2, "MISMATCH": 1, "NEW_ANSWER": 1, "BOTH_ABSTAINED": 1,
                              "SERVER_UNCONFIRMED": 1}
    assert summary.agreement_rate == pytest.approx(2 / 4)       # NEW_ANSWER·BOTH_ABSTAINED·실패·대기는 분모 밖
    assert summary.failed == 1 and summary.pending == 2
    # 불일치 상세는 MISMATCH·SERVER_UNCONFIRMED만, 질문 시각 최신순
    assert [m.record_id for m in summary.mismatches] == [unconfirmed, mismatch]
    first = summary.mismatches[1]
    assert first.verdict is Verdict.MISMATCH and first.device_id == DID
    assert first.offline_answer == "오프라인 답" and first.server_answer == "서버 답" and first.risk_level == "R1"
    body = summary.to_json()
    assert set(body) == {"counts", "agreement_rate", "failed", "pending", "mismatches", "mismatches_total"}
    assert body["mismatches_total"] == 2
    assert body["mismatches"][0]["verdict"] == "SERVER_UNCONFIRMED"
    assert set(body["mismatches"][0]) == {"record_id", "device_id", "verdict", "asked_at", "question",
                                          "risk_level", "offline_answer", "server_answer", "verified_at"}


def test_summarize_empty_rate_is_none(conn, reporter):
    _verdict(conn, Verdict.NEW_ANSWER)
    _verdict(conn, Verdict.BOTH_ABSTAINED)
    summary = reporter.summarize(None, None, None)
    assert summary.agreement_rate is None
    assert summary.to_json()["agreement_rate"] is None
    assert reporter.summarize(None, None, None).counts["MATCH"] == 0
    empty = PostVerificationReporter(conn).summarize("없는-단말기", None, None)
    assert empty.counts == {v.value: 0 for v in Verdict}
    assert empty.mismatches == () and empty.failed == 0 and empty.pending == 0


def test_summarize_period_uses_local_day_boundaries(conn, reporter):
    # 2026-11-24(KST) = [2026-11-23T15:00Z, 2026-11-24T15:00Z)
    start = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
    _verdict(conn, Verdict.MISMATCH, asked_at=start - timedelta(seconds=1))     # 11-23 KST 23:59:59 → 밖
    inside_a, _ = _verdict(conn, Verdict.MATCH, asked_at=start)
    inside_b, _ = _verdict(conn, Verdict.MATCH, asked_at=start + timedelta(hours=24) - timedelta(seconds=1))
    _verdict(conn, Verdict.MISMATCH, asked_at=start + timedelta(hours=24))      # 11-25 KST 00:00 → 밖
    _record(conn, status="FAILED", asked_at=start - timedelta(seconds=1))
    _record(conn, status="QUEUED", asked_at=start)
    day = date(2026, 11, 24)
    summary = reporter.summarize(None, day, day)
    assert summary.counts["MATCH"] == 2 and summary.counts["MISMATCH"] == 0
    assert summary.agreement_rate == 1.0
    assert summary.failed == 0 and summary.pending == 1
    # 한쪽 끝만
    assert reporter.summarize(None, date(2026, 11, 25), None).counts["MISMATCH"] == 1
    assert reporter.summarize(None, None, date(2026, 11, 23)).counts["MISMATCH"] == 1
    assert sum(reporter.summarize(None, date(2026, 11, 23), date(2026, 11, 25)).counts.values()) == 4


def test_summarize_rejects_reversed_period(reporter):
    with pytest.raises(ValueError):
        reporter.summarize(None, date(2026, 11, 25), date(2026, 11, 24))


def test_summarize_device_filter(conn, reporter):
    _verdict(conn, Verdict.MATCH, did=DID)
    other, _ = _verdict(conn, Verdict.MISMATCH, did=OTHER)
    _record(conn, did=OTHER, status="FAILED")
    mine = reporter.summarize(DID, None, None)
    assert mine.counts["MATCH"] == 1 and mine.counts["MISMATCH"] == 0 and mine.failed == 0
    theirs = reporter.summarize(OTHER, None, None)
    assert theirs.agreement_rate == 0.0 and theirs.failed == 1
    assert [m.record_id for m in theirs.mismatches] == [other]
    assert sum(reporter.summarize(None, None, None).counts.values()) == 2


def test_summarize_leaves_connection_clean(conn, reporter):
    reporter.summarize(None, None, None)
    assert not conn.in_transaction
    conn.execute("BEGIN")
    with pytest.raises(RuntimeError):
        reporter.summarize(None, None, None)
    conn.rollback()


# ================================================================ results_for (P-08)

def test_first_request_returns_from_start_without_ack(conn, reporter):
    a, seq_a = _verdict(conn, Verdict.MATCH)
    b, seq_b = _verdict(conn, Verdict.MISMATCH)
    page = reporter.results_for(_identity(), None)
    db_id = _db_id(conn)
    assert len(db_id) == 32
    assert [r.record_id for r in page.results] == [a, b]
    assert page.next_cursor == f"{db_id}:{seq_b}"
    assert page.results[0].server_answer == "서버 답" and page.results[0].verdict is Verdict.MATCH
    assert page.results[0].verified_at == NOW
    assert _delivered(conn, a) is None and _delivered(conn, b) is None     # 커서 없음은 확인하지 않는다
    assert not conn.in_transaction


def test_db_id_is_stable_and_existing_value_kept(conn, reporter):
    reporter.results_for(_identity(), None)
    first = _db_id(conn)
    reporter.results_for(_identity(), None)
    assert _db_id(conn) == first
    conn.execute("UPDATE server_settings SET value = 'fixed' WHERE key = ?", (VERIFICATION_DB_ID_KEY,))
    conn.commit()
    _, seq = _verdict(conn, Verdict.MATCH)
    assert reporter.results_for(_identity(), None).next_cursor == f"fixed:{seq}"


def test_next_cursor_acknowledges_and_empty_page_acknowledges_last(conn, reporter):
    a, _ = _verdict(conn, Verdict.MATCH)
    b, _ = _verdict(conn, Verdict.MATCH)
    c, seq_c = _verdict(conn, Verdict.MATCH)
    page1 = reporter.results_for(_identity(), None, limit=2)
    assert [r.record_id for r in page1.results] == [a, b]
    page2 = reporter.results_for(_identity(), page1.next_cursor, limit=2)
    assert [r.record_id for r in page2.results] == [c]
    assert _delivered(conn, a) == utc_text(NOW) and _delivered(conn, b) == utc_text(NOW)
    assert _delivered(conn, c) is None
    page3 = reporter.results_for(_identity(), page2.next_cursor, limit=2)
    assert page3.results == [] and page3.next_cursor == page2.next_cursor == f"{_db_id(conn)}:{seq_c}"
    assert _delivered(conn, c) == utc_text(NOW)
    # 새 판정은 커서 뒤로 이어진다
    d, _ = _verdict(conn, Verdict.MISMATCH)
    assert [r.record_id for r in reporter.results_for(_identity(), page3.next_cursor).results] == [d]


def test_lost_response_resends_with_old_cursor(conn, reporter):
    a, _ = _verdict(conn, Verdict.MATCH)
    page = reporter.results_for(_identity(), None)
    # 응답이 유실돼 단말기가 다시 커서 없이 묻는다 → 같은 것을 다시 받고 확인은 아직 없다
    again = reporter.results_for(_identity(), None)
    assert [r.record_id for r in again.results] == [a] and again.next_cursor == page.next_cursor
    assert _delivered(conn, a) is None


@pytest.mark.parametrize("broken", ["", "abc", ":5", "xyz:", "xyz:-1", "xyz:1.0", "xyz:١", "xyz: 1", "xyz:9" * 1])
def test_broken_cursor_restarts_without_ack(conn, reporter, broken, caplog):
    a, _ = _verdict(conn, Verdict.MATCH)
    reporter.results_for(_identity(), None)
    db_id = _db_id(conn)
    cursor = broken.replace("xyz", db_id)
    caplog.set_level(logging.INFO, logger=LOGGER)
    page = reporter.results_for(_identity(), cursor)
    assert [r.record_id for r in page.results] == [a]
    assert _delivered(conn, a) is None
    assert caplog.records


def test_cursor_beyond_max_seq_is_broken(conn, reporter):
    a, seq = _verdict(conn, Verdict.MATCH)
    reporter.results_for(_identity(), None)
    page = reporter.results_for(_identity(), f"{_db_id(conn)}:{seq + 1}")
    assert [r.record_id for r in page.results] == [a] and _delivered(conn, a) is None


def test_foreign_db_id_restarts_and_empty_gives_none(conn, reporter):
    page = reporter.results_for(_identity(), "0" * 32 + ":3")
    assert page.results == [] and page.next_cursor is None
    a, _ = _verdict(conn, Verdict.MATCH)
    page = reporter.results_for(_identity(), "0" * 32 + ":3")
    assert [r.record_id for r in page.results] == [a] and _delivered(conn, a) is None


def test_no_cursor_and_no_results_gives_none(reporter):
    page = reporter.results_for(_identity(), None)
    assert page.results == [] and page.next_cursor is None


def test_other_device_results_not_returned_or_acked(conn, reporter):
    mine, _ = _verdict(conn, Verdict.MATCH, did=DID)
    theirs, _ = _verdict(conn, Verdict.MATCH, did=OTHER)
    page = reporter.results_for(_identity(DID), None)
    assert [r.record_id for r in page.results] == [mine]
    reporter.results_for(_identity(DID), page.next_cursor)
    assert _delivered(conn, mine) is not None and _delivered(conn, theirs) is None
    assert [r.record_id for r in reporter.results_for(_identity(OTHER), None).results] == [theirs]


def test_limit_validation_and_page_max(conn, reporter):
    with pytest.raises(ValueError):
        reporter.results_for(_identity(), None, limit=0)
    with pytest.raises(ValueError):
        reporter.results_for(_identity(), None, limit=True)
    for _ in range(module.POST_VERIFICATION_PAGE_MAX + 3):
        _verdict(conn, Verdict.MATCH)
    page = reporter.results_for(_identity(), None)
    assert len(page.results) == module.POST_VERIFICATION_PAGE_MAX
    rest = reporter.results_for(_identity(), page.next_cursor)
    assert len(rest.results) == 3


def test_visible_sources_are_sent(conn, reporter):
    _doc(conn, "공개", level=1)
    _doc(conn, "중간", level=2)
    rid, _ = _verdict(conn, Verdict.MISMATCH, sources=[_src("공개"), _src("중간", no=2)])
    result = reporter.results_for(_identity(level=2), None).results[0]
    assert result.server_answer == "서버 답"
    assert [s.doc_name for s in result.server_sources] == ["공개", "중간"]


@pytest.mark.parametrize("case", ["downgraded", "deleted", "deleting", "processing"])
def test_hidden_when_source_not_visible_and_counted_delivered(conn, reporter, service, case):
    _doc(conn, "공개", level=1)
    if case == "downgraded":
        _doc(conn, "비밀", level=3)
    elif case == "deleting":
        _doc(conn, "비밀", level=1, status="DELETING")
    elif case == "processing":     # 지웠다가 같은 이름·버전으로 다시 올리는 중
        _doc(conn, "비밀", level=1, status="PROCESSING")
    rid, _ = _verdict(conn, Verdict.MATCH, sources=[_src("공개"), _src("비밀", no=2)])
    page = reporter.results_for(_identity(level=2), None)
    result = page.results[0]
    assert result.record_id == rid and result.verdict is Verdict.MATCH and result.verified_at == NOW
    assert result.server_answer is None and result.server_sources == []
    # 숨긴 것도 다음 커서로 전달 확인되고 results_ready가 거짓이 된다
    reporter.results_for(_identity(level=2), page.next_cursor)
    assert _delivered(conn, rid) is not None
    reply = service.record_heartbeat(_identity(level=2), HeartbeatQuery(db_version=0, applied_level=2))
    assert reply.results_ready is False


def test_same_name_other_version_does_not_count(conn, reporter):
    _doc(conn, "문서", version="2", level=1)       # 근거는 버전 1을 가리킨다(행 없음 = 삭제)
    _verdict(conn, Verdict.MATCH, sources=[_src("문서", version="1")])
    assert reporter.results_for(_identity(), None).results[0].server_answer is None


def test_results_for_requires_clean_connection(conn, reporter):
    conn.execute("BEGIN")
    with pytest.raises(RuntimeError):
        reporter.results_for(_identity(), None)
    conn.rollback()


# ================================================================ heartbeat results_ready

def test_heartbeat_results_ready_true_until_delivered(conn, reporter, service):
    def ready():
        return service.record_heartbeat(_identity(), HeartbeatQuery(db_version=0, applied_level=2)).results_ready

    assert ready() is False
    _verdict(conn, Verdict.MATCH)
    _verdict(conn, Verdict.MISMATCH)
    assert ready() is True
    page = reporter.results_for(_identity(), None, limit=1)
    assert ready() is True                         # 받기만 하고 확인 전
    page = reporter.results_for(_identity(), page.next_cursor, limit=1)
    assert ready() is True                         # 마지막 것은 아직 확인 전
    page = reporter.results_for(_identity(), page.next_cursor, limit=1)
    assert page.results == []
    assert ready() is False


# ---- 변이 시험 보강 ----
def test_foreign_db_id_with_valid_seq_restarts_without_ack(conn, reporter):
    """순번은 범위 안인데 식별값만 다른 커서(서버 DB를 새로 만든 뒤의 옛 커서)도 처음부터, 확인 없이."""
    a, seq = _verdict(conn, Verdict.MATCH)
    reporter.results_for(_identity(), None)
    page = reporter.results_for(_identity(), "0" * 32 + f":{seq}")
    assert [r.record_id for r in page.results] == [a] and _delivered(conn, a) is None


def test_summarize_open_end_date_max(conn, reporter):
    _verdict(conn, Verdict.MATCH)
    summary = reporter.summarize(None, None, date.max)
    assert summary.counts["MATCH"] == 1 and summary.agreement_rate == 1.0


def test_summarize_very_early_start_date_means_no_start_limit(conn, reporter):
    """date_from=0001-01-01은 현지→UTC 변환에서 범위를 넘는다(OverflowError). 시작 제한 없음으로 본다."""
    _verdict(conn, Verdict.MATCH)
    summary = reporter.summarize(None, date.min, None)
    assert summary.counts["MATCH"] == 1
    assert reporter.summarize(None, date.min, date.max).counts["MATCH"] == 1


def test_summarize_end_date_overflow_means_no_end_limit(conn, reporter, monkeypatch):
    """끝 날짜의 시간대 변환이 범위를 넘으면 끝 제한을 두지 않는다."""
    _verdict(conn, Verdict.MATCH)

    def boom(day, tz):
        raise OverflowError("범위 초과")

    monkeypatch.setattr(module, "_day_start_utc", boom)
    assert reporter.summarize(None, None, date(9999, 12, 30)).counts["MATCH"] == 1


def test_summarize_mismatch_detail_is_capped_but_counts_and_rate_are_total(conn, reporter):
    """불일치 상세는 최신순 MISMATCH_DETAIL_MAX건만, 건수·일치율·mismatches_total은 상한과 무관한 전체 기준이다."""
    cap = module.MISMATCH_DETAIL_MAX
    assert cap == 500
    t0 = NOW - timedelta(days=2)
    for _ in range(5):
        _verdict(conn, Verdict.MATCH, asked_at=t0)
    ids = []
    for n in range(cap + 2):
        verdict = Verdict.MISMATCH if n % 2 == 0 else Verdict.SERVER_UNCONFIRMED
        ids.append(_verdict(conn, verdict, asked_at=t0 + timedelta(minutes=n + 1))[0])
    summary = reporter.summarize(None, None, None)
    assert len(summary.mismatches) == cap
    assert [m.record_id for m in summary.mismatches] == ids[::-1][:cap]          # 최신순, 가장 오래된 2건이 빠진다
    assert summary.mismatches_total == cap + 2
    assert summary.counts["MISMATCH"] == (cap + 2) // 2 and summary.counts["SERVER_UNCONFIRMED"] == (cap + 2) // 2
    assert summary.counts["MATCH"] == 5
    assert summary.agreement_rate == pytest.approx(5 / (cap + 2 + 5))
    assert summary.to_json()["mismatches_total"] == cap + 2 and len(summary.to_json()["mismatches"]) == cap


def test_summarize_mismatch_total_follows_device_and_period_filters(conn, reporter):
    _verdict(conn, Verdict.MISMATCH)
    _verdict(conn, Verdict.MISMATCH, did=OTHER)
    _verdict(conn, Verdict.MATCH)
    assert reporter.summarize(DID, None, None).mismatches_total == 1
    assert reporter.summarize(None, None, None).mismatches_total == 2
    assert reporter.summarize(None, None, date(2000, 1, 1)).mismatches_total == 0
