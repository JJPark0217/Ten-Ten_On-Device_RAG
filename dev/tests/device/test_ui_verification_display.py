"""검증 표시(V-17)와 검증 실패 보류 안내(V-18) 화면 시험(SCR-D02~D04, FR-17·FR-21·FR-22).

실제 UiEndpoints를 FastAPI 라우터(TestClient)에 붙여 GET /ui/query/{job_id} 응답에 AnswerCheck 표시 문구, 보류 문구,
근거 원문·출처가 실려 오는지 본다. 보류 문구는 실제 AbstainResponder가 만든 것을 쓴다. 화면 스크립트가 그 문구를
말풍선에 넣는 부분은 test_chat_screen_js.py(브라우저)가 본다.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import DeviceStatusView  # noqa: E402
from ondevice_rag.device.ui.ui_routes import JobState, JobView, UiEndpoints, mount_ui  # noqa: E402
from ondevice_rag.ragcore.domain.enums import (  # noqa: E402
    AbstainReason,
    AnswerCheckMethod,
    DeviceStatus,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    ResourceLevel,
)
from ondevice_rag.ragcore.domain.objects import (  # noqa: E402
    AnswerCheck,
    QueryResult,
    RetrievedChunk,
    SourceRef,
)
from ondevice_rag.ragcore.generation.abstain_responder import AbstainResponder  # noqa: E402

NOW = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)
SRC = SourceRef(1, "MEP-803A 운용교범", "2", 34, "비상 정지", "803-34")
TEXTS = {"803-34": "비상 시에는 먼저 주 차단기를 OFF 위치로 내려 부하를 분리한다."}


class _Worker:
    busy = False

    def __init__(self) -> None:
        self.views: dict[str, JobView] = {}

    def view(self, job_id):
        return self.views.get(job_id)


class _Presenter:
    def snapshot(self) -> DeviceStatusView:
        return DeviceStatusView(
            operating_mode=OperatingMode.INTERNAL, resource_level=ResourceLevel.GOOD, access_level=2, db_version=57,
            synced_at=NOW, db_stale=False, stale_warning_days=7, offline_locked=False,
            device_status=DeviceStatus.ACTIVE, reachable=True, settings_ok=True)


def _result(by=ProcessedBy.SERVER, *, status=QueryStatus.ANSWERED, check=None, abstain=None, sources=(SRC,)):
    return QueryResult(
        query_id="q1", status=status,
        processing_mode=FinalProcessingMode.ABSTAIN if status is QueryStatus.ABSTAINED else FinalProcessingMode.NORMAL,
        processed_by=by, operating_mode=OperatingMode.INTERNAL if by is ProcessedBy.SERVER else OperatingMode.OFFLINE,
        db_version=57, answer="주 차단기를 내린다 [1]" if status is QueryStatus.ANSWERED else None,
        sources=tuple(sources), abstain=abstain, answer_check=check)


def _ensemble(agreeing, total, *, timed_out=0, passed=True) -> AnswerCheck:
    return AnswerCheck(method=AnswerCheckMethod.ENSEMBLE, passed=passed, agreeing=agreeing, total=total,
                       timed_out=timed_out)


@pytest.fixture
def screen():
    """(client, show). show(result)는 그 결과를 완료된 작업으로 올리고 GET /ui/query/{id}의 result를 돌려준다."""
    worker = _Worker()
    endpoints = UiEndpoints(worker=worker, presenter=_Presenter(), connect=None, monitor=None,
                            source_text=TEXTS.get, now=lambda: NOW)
    app = FastAPI()
    mount_ui(app, endpoints)
    with TestClient(app) as client:
        def show(result: QueryResult) -> dict:
            worker.views["j1"] = JobView(job_id="j1", question="질문", state=JobState.DONE,
                                         cancel_requested=False, progress=None, result=result,
                                         status_at_answer=_Presenter().snapshot())
            reply = client.get("/ui/query/j1")
            assert reply.status_code == 200
            return reply.json()["result"]
        yield client, show


# ---------------------------------------------------------------- V-17 검증 표시

@pytest.mark.parametrize("check, text", [
    (_ensemble(3, 3), "3개 모델 중 3개 일치"),
    (_ensemble(2, 3), "3개 모델 중 2개 일치"),
    (_ensemble(2, 2, timed_out=1), "2개 모델 응답, 2개 일치"),
    (AnswerCheck(method=AnswerCheckMethod.NONE, passed=True, agreeing=1, total=1, timed_out=2), "서버 검증 미완료"),
])
def test_server_answer_shows_verification_text(screen, check, text):
    _, show = screen
    result = show(_result(check=check))
    assert result["verification_text"] == text
    assert result["answer"] == "주 차단기를 내린다 [1]"          # 미검증 답변도 숨기지 않는다(Q-03은 팀 확인 중)


@pytest.mark.parametrize("check", [
    None,                                                                                         # 검증 기록 없음
    AnswerCheck(method=AnswerCheckMethod.NONE, passed=True, agreeing=1, total=1),                # 기본 구현(검증 없음)
    AnswerCheck(method=AnswerCheckMethod.RECHECK, passed=True, agreeing=1, total=1),             # 단말기 재확인
])
def test_no_verification_text_without_ensemble_result(screen, check):
    _, show = screen
    assert show(_result(check=check))["verification_text"] is None


def test_offline_answer_has_no_verification_text(screen):
    _, show = screen
    assert show(_result(ProcessedBy.DEVICE, check=_ensemble(3, 3)))["verification_text"] is None


def test_abstain_has_no_verification_text(screen):
    _, show = screen
    notice = AbstainResponder().build_notice(AbstainReason.ENSEMBLE_DISAGREE)
    result = show(_result(status=QueryStatus.ABSTAINED, abstain=notice, check=_ensemble(1, 3, passed=False)))
    assert result["verification_text"] is None


def test_chat_page_has_verification_slot_and_script_fills_it(screen):
    client, _ = screen
    page = client.get("/")
    assert 'data-slot="verify"' in page.text
    script = client.get("/static/chat.js").text
    assert "verification_text" in script


# ---------------------------------------------------------------- V-18 보류 안내

def test_ensemble_disagree_shows_message_and_evidence(screen):
    # 서버 보류 안내: 근거는 출처만 오고 원문은 단말기 색인에서 찾는다
    _, show = screen
    notice = AbstainResponder().build_notice(AbstainReason.ENSEMBLE_DISAGREE)
    result = show(_result(status=QueryStatus.ABSTAINED, abstain=notice, check=_ensemble(1, 3, passed=False)))
    a = result["abstain"]
    assert a["reason"] == "ENSEMBLE_DISAGREE" and a["warn"] is True
    assert a["message"] == "모델 간 답변이 일치하지 않습니다. 아래 원문을 확인하세요."
    assert (a["headline"], a["detail"]) == ("모델 간 답변이 일치하지 않습니다.", "아래 원문을 확인하세요.")
    assert result["answer"] is None
    assert [(s["label"], s["text"]) for s in result["sources"]] == [("[1] MEP-803A 운용교범 v2 p.34", TEXTS["803-34"])]


def test_offline_uncertain_shows_message_and_evidence_text(screen):
    # 단말기 보류 안내: 근거 chunk 본문이 결과에 실려 있다
    _, show = screen
    chunk = RetrievedChunk(chunk_id="803-34", doc_id=1, doc_name="MEP-803A 운용교범", version="2", page=34,
                           section="비상 정지", access_level=1, equipment="MEP-803A", text="근거 본문", similarity=0.8)
    notice = AbstainResponder().build_notice(AbstainReason.OFFLINE_UNCERTAIN, {"evidence": (chunk,)})
    result = show(_result(ProcessedBy.DEVICE, status=QueryStatus.ABSTAINED, abstain=notice, sources=()))
    a = result["abstain"]
    assert a["reason"] == "OFFLINE_UNCERTAIN" and a["warn"] is True
    assert a["message"] == "답변을 확신할 수 없습니다. 아래 원문을 확인하세요."
    assert (a["headline"], a["detail"]) == ("답변을 확신할 수 없습니다.", "아래 원문을 확인하세요.")
    assert [(s["label"], s["sub"], s["text"]) for s in result["sources"]] == [
        ("[1] MEP-803A 운용교범 v2 p.34", "p.34 · §비상 정지", "근거 본문")]
    assert result["offline_notice"] is None and result["verification_text"] is None


def test_abstain_message_matches_design_table():
    # 4.8절 보류 사유 표의 화면 메시지(두 번째 문장 '아래 원문을 확인하세요.' 포함)
    responder = AbstainResponder()
    assert responder.build_notice(AbstainReason.ENSEMBLE_DISAGREE).message == "모델 간 답변이 일치하지 않습니다. 아래 원문을 확인하세요."
    assert responder.build_notice(AbstainReason.OFFLINE_UNCERTAIN).message == "답변을 확신할 수 없습니다. 아래 원문을 확인하세요."


# ---------------------------------------------------------------- 변이 시험 공백(독립 변이 시험 #4·13·14·16·26·31·33)

def test_verification_text_function_cases():
    from ondevice_rag.device.ui.ui_routes import VERIFICATION_INCOMPLETE, verification_text
    server = ProcessedBy.SERVER
    # 통과하지 못한 앙상블은 표시하지 않는다(#4)
    assert verification_text(_ensemble(1, 3, passed=False), server) is None
    assert verification_text(_ensemble(1, 2, timed_out=1, passed=False), server) is None
    # 미응답이 정확히 1건인 NONE도 '서버 검증 미완료'(#13)
    assert verification_text(AnswerCheck(method=AnswerCheckMethod.NONE, passed=True, agreeing=1, total=1,
                                         timed_out=1), server) == VERIFICATION_INCOMPLETE
    # NONE이 아닌 방식은 미응답이 있어도 '서버 검증 미완료'가 아니다(#14)
    recheck = AnswerCheck(method=AnswerCheckMethod.RECHECK, passed=False, agreeing=1, total=3, timed_out=2)
    assert verification_text(recheck, server) is None
    assert verification_text(_ensemble(1, 3, timed_out=2, passed=False), server) is None
    # 미응답 문구의 total·agreeing 자리(#16)
    assert verification_text(_ensemble(2, 3, timed_out=1), server) == "3개 모델 응답, 2개 일치"
    assert verification_text(_ensemble(3, 3), server) == "3개 모델 중 3개 일치"


def test_no_verification_text_for_abstained_result_even_with_passed_ensemble_check(screen):
    _, show = screen
    notice = AbstainResponder().build_notice(AbstainReason.LOW_CONFIDENCE)
    result = show(_result(status=QueryStatus.ABSTAINED, abstain=notice, check=_ensemble(3, 3)))
    assert result["verification_text"] is None


def test_ensemble_disagree_notice_has_both_sentences():
    notice = AbstainResponder().build_notice(AbstainReason.ENSEMBLE_DISAGREE)
    assert notice.message == "모델 간 답변이 일치하지 않습니다. 아래 원문을 확인하세요."
    assert notice.next_action == "근거 문서를 직접 확인하세요."


def test_verify_slot_is_hidden_until_the_script_fills_it():
    from pathlib import Path
    from ondevice_rag.device.ui import ui_routes
    template = (Path(ui_routes.__file__).parent / "templates" / "answer.html").read_text(encoding="utf-8")
    assert 'data-slot="verify" hidden' in template
