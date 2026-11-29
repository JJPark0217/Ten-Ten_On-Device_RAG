"""
API 스키마 계약 테스트: 상세설계서 8.2절 예시 JSON이 모델로 읽히고 다시 같은 값으로 나가는지 확인한다.

클로드피셜: 아래 9개 함수 잘 작동하는 것 확인(즉, 통과)"""

import pytest
from pydantic import ValidationError

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    ERROR_HTTP_STATUS,
    ErrorResponse,
    HeartbeatReply,
    OfflineRecordsRequest,
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitRequest,
    SyncPlan,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode, QueryStatus

RESULT_EXAMPLE = {
    "query_id": "srv-20261017-0042",
    "status": "ANSWERED",
    "processed_by": "SERVER",
    "operating_mode": "INTERNAL",
    "db_version": 57,
    "processing_mode": "SAFE",
    "answer": "1. 주 차단기를 내린다 [1]\n2. 냉각팬 정지 후 30초 대기한다 [2]",
    "sources": [
        {"no": 1, "doc_name": "MEP-803A 운용교범", "version": "2", "page": 34, "section": "비상 정지", "chunk_id": "12-00034"},
        {"no": 2, "doc_name": "MEP-803A 운용교범", "version": "2", "page": 35, "section": "비상 정지", "chunk_id": "12-00036"},
    ],
    "answer_check": {"method": "ENSEMBLE", "passed": True, "agreeing": 3, "total": 3, "timed_out": 0},
    "abstain": None,
}

PLAN_EXAMPLE = {
    "target_db_version": 57,
    "full_resync": False,
    "applied_level": 2,
    "add": [{"doc_id": 31, "doc_name": "발전기 점검 매뉴얼", "version": "3", "access_level": 2, "chunk_count": 184}],
    "remove": [12, 27],
    "rules": {"version": 6},
}


def test_query_result_example_roundtrip():
    body = QueryResultBody.model_validate(RESULT_EXAMPLE)
    assert body.status is QueryStatus.ANSWERED
    assert body.sources[1].chunk_id == "12-00036"
    assert body.answer_check.agreeing == 3
    dumped = body.model_dump(mode="json")
    assert dumped["sources"] == RESULT_EXAMPLE["sources"]
    assert dumped["processing_mode"] == "SAFE"


def test_query_job_done_carries_result():
    job = QueryJobResponse.model_validate({"status": "DONE", "stage": None, "result": RESULT_EXAMPLE})
    assert job.result.query_id == "srv-20261017-0042"
    assert job.fail_reason is None                     # 옛 서버 응답(원인 없음)도 읽는다


@pytest.mark.parametrize("reason", ["ERROR", "TIMEOUT", "ACCESS_LEVEL_LOWERED", "LATER_REASON"])
def test_query_job_fail_reason_is_read_as_text(reason):
    # 서버가 원인을 더 늘려도 옛 단말기가 응답을 읽을 수 있게 문자열로 받는다(ISS-147 ③)
    job = QueryJobResponse.model_validate({"status": "FAILED", "stage": None, "result": None, "fail_reason": reason})
    assert job.fail_reason == reason


def test_sync_plan_example():
    plan = SyncPlan.model_validate(PLAN_EXAMPLE)
    assert plan.add[0].chunk_count == 184
    assert plan.remove == [12, 27]
    assert plan.rules.version == 6


def test_heartbeat_reply_fields():
    reply = HeartbeatReply.model_validate({
        "device_status": "ACTIVE", "access_level": 2, "server_db_version": 57,
        "sync_required": True, "wipe_required": False, "wipe_seq": 0, "stale_warning_days": 7, "results_ready": False,
    })
    assert reply.sync_required is True


def test_request_rejects_unknown_field_and_empty_question():
    with pytest.raises(ValidationError):
        QuerySubmitRequest.model_validate({"question": "x", "client_query_id": "c", "extra": 1})
    with pytest.raises(ValidationError):
        QuerySubmitRequest.model_validate({"question": "", "client_query_id": "c"})


def test_offline_upload_limit_is_50():
    def rec(i):
        return {"record_id": str(i), "asked_at": "2026-10-17T09:00:00+09:00", "question": "q",
                "processing_mode": "NORMAL", "evidence": [], "db_version": 1, "access_level_at_query": 1}
    OfflineRecordsRequest.model_validate({"records": [rec(i) for i in range(50)]})
    with pytest.raises(ValidationError):
        OfflineRecordsRequest.model_validate({"records": [rec(i) for i in range(51)]})


def test_every_error_code_has_http_status():
    assert set(ERROR_HTTP_STATUS) == set(ErrorCode)
    assert ErrorResponse(code=ErrorCode.DOC_DELETING, message="m").model_dump(mode="json")["code"] == "DOC_DELETING"


def test_paths_format():
    assert api_paths.DEVICE_CREDENTIAL.format(device_id="d1") == "/api/v1/devices/d1/credential"
    assert api_paths.SYNC_CHUNKS.format(doc_id=31).endswith("/documents/31/chunks")


def test_from_domain_converts_abstain_evidence_to_sources():
    from ondevice_rag.ragcore.domain.enums import (AbstainReason, FinalProcessingMode, OperatingMode,
                                                   ProcessedBy)
    from ondevice_rag.ragcore.domain.objects import AbstainNotice, QueryResult, RetrievedChunk

    chunk = RetrievedChunk(chunk_id="1-00001", doc_id=1, doc_name="m", version="1", page=3, section="s",
                           access_level=1, equipment="공통", text="본문", similarity=0.9)
    result = QueryResult(
        query_id="dev-1", status=QueryStatus.ABSTAINED, processing_mode=FinalProcessingMode.ABSTAIN,
        processed_by=ProcessedBy.DEVICE, operating_mode=OperatingMode.OFFLINE, db_version=5,
        abstain=AbstainNotice(reason=AbstainReason.LOW_CONFIDENCE, message="m", next_action="n", evidence=(chunk,)),
    )
    dumped = QueryResultBody.from_domain(result).model_dump(mode="json")
    assert dumped["abstain"]["evidence"] == [
        {"no": 1, "doc_name": "m", "version": "1", "page": 3, "section": "s", "chunk_id": "1-00001"}]
    assert "text" not in dumped["abstain"]["evidence"][0]


def test_sync_complete_wipe_seq_rules():
    from pydantic import ValidationError
    from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest

    ok = SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=2)
    assert ok.wipe_seq == 2
    assert SyncCompleteRequest(db_version=1, applied_level=1, doc_count=1).wipe_seq is None
    for bad in (
        dict(wiped=True),                       # wiped인데 번호 없음
        dict(wiped=True, wipe_seq=0),           # 번호는 1 이상
        dict(wiped=False, wipe_seq=1),          # wiped가 아니면 번호를 보내지 않는다
    ):
        with pytest.raises(ValidationError):
            SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, **bad)


def test_heartbeat_reply_requires_nonnegative_wipe_seq():
    from pydantic import ValidationError

    base = {
        "device_status": "ACTIVE", "access_level": 2, "server_db_version": 1,
        "sync_required": False, "wipe_required": True, "stale_warning_days": 7, "results_ready": False,
    }
    with pytest.raises(ValidationError):
        HeartbeatReply.model_validate(base)
    with pytest.raises(ValidationError):
        HeartbeatReply.model_validate({**base, "wipe_seq": -1})
    assert HeartbeatReply.model_validate({**base, "wipe_seq": 3}).wipe_seq == 3
