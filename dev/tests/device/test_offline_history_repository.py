"""OfflineHistoryRepository 시험 (체크리스트 D-36, T-24). 실제 storage/schema.sql로 만든 SQLite를 쓴다."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.storage.offline_history_repository import (
    OfflineHistoryRecord,
    OfflineHistoryRepository,
    UploadStatus,
)
from ondevice_rag.ragcore.domain.api_schemas import OfflineRecord, OfflineRecordsRequest
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    AnswerCheckMethod,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    RiskLevel,
)
from ondevice_rag.ragcore.domain.objects import (
    AbstainNotice,
    AnswerCheck,
    QueryResult,
    RetrievedChunk,
    SourceRef,
)

KST = timezone(timedelta(hours=9))
ASKED = datetime(2026, 11, 12, 14, 3, 21, 123456, tzinfo=KST)


@pytest.fixture
def repo() -> OfflineHistoryRepository:
    return OfflineHistoryRepository()


def answered(**overrides) -> QueryResult:
    values = dict(
        query_id="dev-1",
        status=QueryStatus.ANSWERED,
        processing_mode=FinalProcessingMode.NORMAL,
        processed_by=ProcessedBy.DEVICE,
        operating_mode=OperatingMode.OFFLINE,
        db_version=57,
        answer="1. 주 차단기를 내린다 [1]",
        sources=(SourceRef(no=1, doc_name="MEP-803A 운용교범", version="2", page=34, section="비상 정지",
                           chunk_id="12-00034"),),
    )
    values.update(overrides)
    return QueryResult(**values)


def chunk(n: int) -> RetrievedChunk:
    return RetrievedChunk(chunk_id=f"7-{n:05d}", doc_id=7, doc_name="점검 매뉴얼", version="3", page=n,
                          section=f"절 {n}", access_level=1, equipment="공통", text="본문", similarity=0.5)


def abstained(**overrides) -> QueryResult:
    values = dict(
        query_id="dev-2",
        status=QueryStatus.ABSTAINED,
        processing_mode=FinalProcessingMode.ABSTAIN,
        processed_by=ProcessedBy.DEVICE,
        operating_mode=OperatingMode.OFFLINE_LOCKED,
        db_version=57,
        abstain=AbstainNotice(reason=AbstainReason.VALUE_CONFLICT, message="문서 간 내용이 다릅니다",
                              next_action="출처 확인", evidence=(chunk(3), chunk(9))),
    )
    values.update(overrides)
    return QueryResult(**values)


def record(repo, conn, result=None, switched=False, **kw):
    params = dict(question="발전기 비상 정지 절차는?", asked_at=ASKED, access_level_at_query=2)
    params.update(kw)
    return repo.record_offline(conn, result or answered(), switched, **params)


def raw_row(conn, record_id):
    return dict(conn.execute("SELECT * FROM offline_history WHERE record_id = ?", (record_id,)).fetchone())


# ---------------------------------------------------------------- record_offline

def test_답변을_PENDING으로_기록하고_모든_열을_채운다(repo, conn):
    check = AnswerCheck(method=AnswerCheckMethod.RECHECK, passed=True, agreeing=3, total=3,
                        answer_confidence=0.71, regenerations=2)
    rec = record(repo, conn, answered(answer_check=check), switched=True, risk_level=RiskLevel.HIGH)
    row = raw_row(conn, rec.record_id)
    assert uuid.UUID(row["record_id"])                       # UUID 문자열
    assert row["asked_at"] == "2026-11-12T05:03:21.123456+00:00"   # UTC, 마이크로초까지
    assert row["question"] == "발전기 비상 정지 절차는?"
    assert row["risk_level"] == "HIGH"
    assert row["processing_mode"] == "NORMAL"
    assert row["answer_text"] == "1. 주 차단기를 내린다 [1]"
    assert row["abstain_reason"] is None
    assert json.loads(row["evidence_json"]) == [
        {"no": 1, "doc_name": "MEP-803A 운용교범", "version": "2", "page": 34, "section": "비상 정지",
         "chunk_id": "12-00034"}]
    assert row["answer_confidence"] == pytest.approx(0.71)
    assert row["regenerations"] == 2
    assert row["switched_to_offline"] == 1
    assert row["db_version"] == 57
    assert row["access_level_at_query"] == 2
    assert row["upload_status"] == "PENDING"
    assert repo.find(conn, rec.record_id) == rec             # 돌려준 값과 저장한 값이 같다


def test_보류는_본문_없이_사유와_근거_출처를_기록한다(repo, conn):
    rec = record(repo, conn, abstained())
    row = raw_row(conn, rec.record_id)
    assert row["answer_text"] is None
    assert row["abstain_reason"] == "VALUE_CONFLICT"
    assert row["processing_mode"] == "ABSTAIN"
    assert [e["chunk_id"] for e in json.loads(row["evidence_json"])] == ["7-00003", "7-00009"]
    assert [e["no"] for e in json.loads(row["evidence_json"])] == [1, 2]
    assert rec.evidence[1] == SourceRef(no=2, doc_name="점검 매뉴얼", version="3", page=9, section="절 9",
                                        chunk_id="7-00009")


def test_근거가_없는_보류는_빈_출처_목록이다(repo, conn):
    no_result = abstained(abstain=AbstainNotice(reason=AbstainReason.NO_RESULT, message="없음", next_action="다시"))
    rec = record(repo, conn, no_result)
    assert raw_row(conn, rec.record_id)["evidence_json"] == "[]"
    assert rec.evidence == ()


def test_답변_검증이_없으면_신뢰도는_NULL_재생성은_0(repo, conn):
    rec = record(repo, conn, answered(answer_check=None))
    row = raw_row(conn, rec.record_id)
    assert row["answer_confidence"] is None and row["regenerations"] == 0
    assert row["switched_to_offline"] == 0 and row["risk_level"] is None


def test_처리_실패는_기록하지_않는다(repo, conn):
    failed = answered(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None, sources=())
    with pytest.raises(ValueError, match="답변·보류만"):
        record(repo, conn, failed)
    assert repo.count_pending(conn) == 0


@pytest.mark.parametrize("bad", [
    {"result": answered(answer=None)},
    {"result": abstained(abstain=None)},
    {"question": ""},
    {"question": "   "},
    {"asked_at": datetime(2026, 11, 12, 14, 3)},            # 시간대 없음
])
def test_어긋난_값은_ValueError(repo, conn, bad):
    result = bad.pop("result", None)
    with pytest.raises(ValueError):
        record(repo, conn, result, **bad)
    assert repo.count_pending(conn) == 0


@pytest.mark.parametrize("bad", [
    {"asked_at": "2026-11-12T14:03:21+09:00"},
    {"access_level_at_query": True},
    {"access_level_at_query": "2"},
    {"risk_level": "HIGH"},
])
def test_형이_다른_값은_TypeError(repo, conn, bad):
    with pytest.raises(TypeError):
        record(repo, conn, **bad)


def test_switched_to_offline이_bool이_아니면_TypeError(repo, conn):
    with pytest.raises(TypeError):
        repo.record_offline(conn, answered(), 1, question="q", asked_at=ASKED, access_level_at_query=1)


def test_record_id는_기록마다_새로_만든다(repo, conn):
    ids = {record(repo, conn).record_id for _ in range(5)}
    assert len(ids) == 5


def test_같은_record_id는_덮어쓰지_않는다(repo, conn):
    rec = record(repo, conn)
    with pytest.raises(sqlite3.IntegrityError):
        repo.insert(conn, rec)


def test_commit은_호출_쪽이_한다(repo, conn):
    rec = record(repo, conn)
    conn.rollback()
    assert repo.find(conn, rec.record_id) is None


def test_파일_DB에서_commit하면_다른_연결에서도_보인다(repo, connect):
    with connect() as c:
        rec = record(repo, c)
    with connect() as c:
        assert repo.find(c, rec.record_id) == rec


# ---------------------------------------------------------------- 읽기

def test_find는_없으면_None(repo, conn):
    assert repo.find(conn, "no-such-id") is None


def test_list_pending은_시간대와_무관하게_오래된_순(repo, conn):
    later_kst = record(repo, conn, asked_at=datetime(2026, 11, 12, 10, 0, tzinfo=KST))          # 01:00Z
    earlier_utc = record(repo, conn, asked_at=datetime(2026, 11, 12, 0, 30, tzinfo=timezone.utc))  # 00:30Z
    latest = record(repo, conn, asked_at=datetime(2026, 11, 12, 1, 0, 0, 1, tzinfo=timezone.utc))
    assert [r.record_id for r in repo.list_pending(conn)] == [
        earlier_utc.record_id, later_kst.record_id, latest.record_id]


def test_list_pending은_limit개만_PENDING만(repo, conn):
    recs = [record(repo, conn, asked_at=ASKED + timedelta(seconds=i)) for i in range(5)]
    repo.mark_uploaded(conn, [recs[0].record_id])
    assert [r.record_id for r in repo.list_pending(conn, limit=2)] == [recs[1].record_id, recs[2].record_id]
    assert len(repo.list_pending(conn)) == 4


@pytest.mark.parametrize("limit, error", [(0, ValueError), (-1, ValueError), (True, TypeError), (2.0, TypeError)])
def test_list_pending_limit_검사(repo, conn, limit, error):
    with pytest.raises(error):
        repo.list_pending(conn, limit=limit)


def test_깨진_행은_건너뛰고_경고하며_PENDING으로_남긴다(repo, conn, caplog):
    good = record(repo, conn, asked_at=ASKED + timedelta(seconds=1))
    bad = record(repo, conn)
    conn.execute("UPDATE offline_history SET evidence_json = '{not json' WHERE record_id = ?", (bad.record_id,))
    with caplog.at_level(logging.WARNING):
        pending = repo.list_pending(conn)
    assert [r.record_id for r in pending] == [good.record_id]
    assert bad.record_id in caplog.text
    assert repo.count_pending(conn) == 2


def test_깨진_행을_건너뛰어도_limit개를_채운다(repo, conn):
    bad = record(repo, conn, asked_at=ASKED)
    goods = [record(repo, conn, asked_at=ASKED + timedelta(seconds=i + 1)) for i in range(2)]
    conn.execute("UPDATE offline_history SET processing_mode = 'BROKEN' WHERE record_id = ?", (bad.record_id,))
    # CHECK 제약이 없는 열이라 직접 손상을 흉내 낼 수 있다
    assert [r.record_id for r in repo.list_pending(conn, limit=2)] == [g.record_id for g in goods]


def test_count_pending(repo, conn):
    recs = [record(repo, conn) for _ in range(3)]
    repo.mark_uploaded(conn, [recs[0].record_id])
    assert repo.count_pending(conn) == 2


# ---------------------------------------------------------------- mark_uploaded

def test_mark_uploaded는_PENDING만_바꾸고_바뀐_수를_준다(repo, conn):
    a, b = record(repo, conn), record(repo, conn)
    assert repo.mark_uploaded(conn, [a.record_id, a.record_id, "missing"]) == 1   # 중복·없는 id
    assert repo.mark_uploaded(conn, [a.record_id, b.record_id]) == 1              # a는 이미 UPLOADED
    assert repo.find(conn, a.record_id).upload_status is UploadStatus.UPLOADED
    assert repo.mark_uploaded(conn, []) == 0


def test_mark_uploaded는_한도보다_많은_id도_나눠_처리한다(repo, conn):
    recs = [record(repo, conn) for _ in range(3)]
    ids = [f"missing-{i}" for i in range(1200)] + [r.record_id for r in recs]
    assert repo.mark_uploaded(conn, ids) == 3
    assert repo.count_pending(conn) == 0


# ---------------------------------------------------------------- 업로드 형식

def test_to_offline_record는_업로드_모델로_그대로_바뀐다(repo, conn):
    rec = record(repo, conn, abstained(), switched=True, risk_level=RiskLevel.MEDIUM)
    body = rec.to_offline_record()
    assert isinstance(body, OfflineRecord)
    assert body.record_id == rec.record_id
    assert body.asked_at == ASKED                        # 같은 순간(UTC로 저장해도)
    assert body.risk_level == "MEDIUM"
    assert body.abstain_reason is AbstainReason.VALUE_CONFLICT
    assert body.answer_text is None
    assert [e.chunk_id for e in body.evidence] == ["7-00003", "7-00009"]
    request = OfflineRecordsRequest(records=[body])      # 업로드 요청으로 묶어도 검증을 통과한다
    assert json.loads(request.model_dump_json())["records"][0]["evidence"][0]["page"] == 3


def test_저장한_시각은_UTC지만_같은_순간이다(repo, conn):
    rec = record(repo, conn)
    found = repo.find(conn, rec.record_id)
    assert found.asked_at == ASKED and found.asked_at.utcoffset() == timedelta(0)


def test_OfflineHistoryRecord는_바꿀_수_없다(repo, conn):
    rec = record(repo, conn)
    with pytest.raises(AttributeError):
        rec.question = "x"
    assert isinstance(rec, OfflineHistoryRecord)
