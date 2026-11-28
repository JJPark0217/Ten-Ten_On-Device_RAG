"""대화 화면 스크립트(chat.js) 시험(SCR-D01~D04, I-36~I-40·I-47).

실제 main.html·style.css·chat.js로 만든 화면을 헤드리스 Chromium 계열 브라우저로 열고, dev/tests/device/js/
chat_screen_tests.js가 가짜 api로 상태를 바꿔 가며 확인한다. 가짜 api가 돌려주는 본문(FIXTURES)은 이 파일에서 실제
UiEndpoints로 만든다(화면이 서버가 실제로 보내는 모양을 읽는지 함께 본다).
가상 시간(--virtual-time-budget)으로 돌려 타이머가 결정적이다. 브라우저를 찾지 못하면 건너뛴다.
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ondevice_rag.device.models import DeviceStatusView
from ondevice_rag.device.query.query_progress import ProgressSnapshot
from ondevice_rag.device.sync.device_sync_agent import SyncProgress, SyncStage, SyncSummary
from ondevice_rag.device.ui.ui_routes import (
    STATIC_DIR,
    TEMPLATES_DIR,
    JobError,
    JobState,
    JobView,
    UiEndpoints,
)
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    AnswerCheckMethod,
    DeviceStatus,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    ResourceLevel,
)
from ondevice_rag.ragcore.domain.objects import (
    AbstainNotice,
    AnswerCheck,
    ConflictingValue,
    QueryResult,
    RetrievedChunk,
    SourceRef,
    ValueConflict,
)

from ondevice_rag.ragcore.generation.abstain_responder import AbstainResponder

jinja2 = pytest.importorskip("jinja2")

JS_DIR = Path(__file__).resolve().parent / "js"
BROWSER_ENV = "ONDEVICE_RAG_TEST_BROWSER"
BROWSER_NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge", "msedge")
WINDOWS_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)
KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)
SYNCED = datetime(2026, 11, 11, 0, 20, tzinfo=timezone.utc)
OLD = datetime(2026, 11, 3, 0, 20, tzinfo=timezone.utc)


def find_browser() -> str | None:
    """Chromium 계열 브라우저. 환경 변수로 정했는데 찾지 못하면 실패한다(조용히 건너뛰지 않게)."""
    configured = os.environ.get(BROWSER_ENV)
    if configured:
        found = configured if Path(configured).exists() else shutil.which(configured)
        if not found:
            pytest.fail(f"{BROWSER_ENV}={configured!r} 브라우저를 찾지 못했습니다")
        return found
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return next((path for path in WINDOWS_PATHS if Path(path).exists()), None)


# ---------------------------------------------------------------- 가짜 api가 돌려줄 본문(실제 UiEndpoints로 만든다)

class _Presenter:
    def snapshot(self):
        raise AssertionError("본문은 status_payload로 직접 만든다")


class _Worker:
    busy = False


class _Sync:
    def __init__(self) -> None:
        self.p = SyncProgress()

    def progress(self) -> SyncProgress:
        return self.p


def _view(**changes) -> DeviceStatusView:
    base = DeviceStatusView(
        operating_mode=OperatingMode.INTERNAL, resource_level=ResourceLevel.GOOD, access_level=2, db_version=57,
        synced_at=SYNCED, db_stale=False, stale_warning_days=7, offline_locked=False,
        device_status=DeviceStatus.ACTIVE, reachable=True)
    return replace(base, **changes)


def _result(by=ProcessedBy.SERVER, *, status=QueryStatus.ANSWERED, text=None, sources=(), abstain=None,
            check=None) -> QueryResult:
    return QueryResult(
        query_id="q", status=status,
        processing_mode={QueryStatus.ANSWERED: FinalProcessingMode.NORMAL, QueryStatus.ABSTAINED:
                         FinalProcessingMode.ABSTAIN, QueryStatus.FAILED: FinalProcessingMode.ERROR}[status],
        processed_by=by, operating_mode=OperatingMode.INTERNAL if by is ProcessedBy.SERVER else OperatingMode.OFFLINE,
        db_version=57, answer=text, sources=tuple(sources), abstain=abstain, answer_check=check)


def build_fixtures() -> dict:
    sync = _Sync()
    texts = {"803-34": "비상 시에는 먼저 주 차단기를 OFF 위치로 내려 부하를 분리한다."}
    ep = UiEndpoints(worker=_Worker(), presenter=_Presenter(), connect=None, monitor=None, sync=sync,
                     source_text=texts.get, now=lambda: NOW, tz=KST)
    src = [SourceRef(1, "MEP-803A 운용교범", "2", 34, "비상 정지", "803-34"),
           SourceRef(2, "MEP-803A 운용교범", "2", 35, "비상 정지", "803-35")]
    stop = "1. 주 차단기를 내린다 [1]\n2. 냉각팬 정지 후 30초 대기한다 [2]"
    f: dict = {}
    f["status_normal"] = ep.status_payload(_view())
    f["status_stale"] = ep.status_payload(_view(synced_at=OLD, db_stale=True))
    f["status_pending"] = ep.status_payload(_view(device_status=DeviceStatus.PENDING, operating_mode=OperatingMode.OFFLINE,
                                                  access_level=None, db_version=None, synced_at=None))
    f["status_suspended"] = ep.status_payload(_view(device_status=DeviceStatus.SUSPENDED))
    f["status_locked"] = ep.status_payload(_view(operating_mode=OperatingMode.OFFLINE_LOCKED, offline_locked=True,
                                                 reachable=False))
    f["status_token_rejected"] = ep.status_payload(_view(token_rejected=True))
    f["status_token_rejected_down"] = ep.status_payload(_view(token_rejected=True, operating_mode=OperatingMode.OFFLINE,
                                                              reachable=False))
    f["status_token_rejected_locked"] = ep.status_payload(_view(token_rejected=True, offline_locked=True,
                                                                operating_mode=OperatingMode.OFFLINE_LOCKED,
                                                                reachable=False))
    f["status_token_rejected_suspended"] = ep.status_payload(_view(token_rejected=True,
                                                                   device_status=DeviceStatus.SUSPENDED))
    f["status_token_rejected_suspended_down"] = ep.status_payload(_view(
        token_rejected=True, device_status=DeviceStatus.SUSPENDED, operating_mode=OperatingMode.OFFLINE, reachable=False))
    f["status_offline"] = ep.status_payload(_view(operating_mode=OperatingMode.OFFLINE, reachable=False))
    f["status_unreadable"] = ep.status_payload(_view(settings_ok=False, access_level=None, db_version=None,
                                                     synced_at=None))
    f["status_critical"] = ep.status_payload(_view(resource_level=ResourceLevel.CRITICAL))
    f["status_unknown_mode"] = ep.status_payload(_view(operating_mode=None, offline_locked=None, resource_level=None))
    sync.p = SyncProgress(stage=SyncStage.STAGING, docs_done=3, docs_total=5, received_chunks=62, total_chunks=100)
    f["status_syncing"] = ep.status_payload(_view())
    sync.p = SyncProgress(stage=SyncStage.PLANNING)
    f["status_sync_planning"] = ep.status_payload(_view())
    sync.p = SyncProgress(last_summary=SyncSummary(False, 1, 0, 12, 58, 3, 2, None, False, None, True))
    f["status_sync_done"] = ep.status_payload(_view(access_level=3, db_version=58))
    sync.p = SyncProgress(last_summary=sync.p.last_summary, last_error="".join(["동기화 실패"]))
    f["status_sync_failed"] = ep.status_payload(_view(access_level=3, db_version=58))
    restarted = _Sync()                              # 단말기 앱만 다시 시작했다(seq가 0부터, epoch가 다름)
    ep2 = UiEndpoints(worker=_Worker(), presenter=_Presenter(), connect=None, monitor=None, sync=restarted,
                      now=lambda: NOW, tz=KST)
    f["status_restart0"] = ep2.status_payload(_view(access_level=3, db_version=58))
    restarted.p = SyncProgress(last_summary=SyncSummary(False, 2, 1, 13, 59, 3, 3, None, False, None, True))
    f["status_restart1"] = ep2.status_payload(_view(access_level=3, db_version=59))
    busy_worker = _Worker()
    busy_worker.busy = True
    for name, count in (("status_unread", 3), ("status_unread_many", 120), ("status_unread_zero", 0)):
        f[name] = UiEndpoints(worker=_Worker(), presenter=_Presenter(), connect=None, monitor=None,
                              unread_count=lambda count=count: count, now=lambda: NOW, tz=KST).status_payload(_view())
    from .test_ui_verifications import FakeInbox, entry, make as make_verify
    f["verify_list"] = make_verify(verifications=FakeInbox([entry("r1"), entry("r2")])).get_verifications().body
    f["status_query_busy"] = UiEndpoints(worker=busy_worker, presenter=_Presenter(), connect=None, monitor=None,
                                         now=lambda: NOW, tz=KST).status_payload(_view())

    f["server_answer"] = ep.result_payload(_result(text=stop, sources=src))
    f["offline_answer"] = ep.result_payload(_result(ProcessedBy.DEVICE, text=stop, sources=src),
                                            _view(synced_at=OLD, db_stale=True))
    for name, check in (
            ("all", AnswerCheck(AnswerCheckMethod.ENSEMBLE, True, agreeing=3, total=3)),
            ("partial", AnswerCheck(AnswerCheckMethod.ENSEMBLE, True, agreeing=2, total=2, timed_out=1)),
            ("incomplete", AnswerCheck(AnswerCheckMethod.NONE, True, agreeing=1, total=1, timed_out=2)),
            ("none", AnswerCheck(AnswerCheckMethod.NONE, True, agreeing=1, total=1))):
        f[f"verify_{name}"] = ep.result_payload(_result(text=stop, sources=src, check=check))
    responder = AbstainResponder()
    f["ensemble_disagree"] = ep.result_payload(_result(status=QueryStatus.ABSTAINED, sources=src[:1],
                                                       abstain=responder.build_notice(AbstainReason.ENSEMBLE_DISAGREE)))
    f["offline_uncertain"] = ep.result_payload(_result(
        ProcessedBy.DEVICE, status=QueryStatus.ABSTAINED, abstain=responder.build_notice(
            AbstainReason.OFFLINE_UNCERTAIN, {"evidence": (RetrievedChunk(
                chunk_id="803-34", doc_id=1, doc_name="MEP-803A 운용교범", version="2", page=34, section="비상 정지",
                access_level=1, equipment="MEP-803A", text="오프라인 근거 원문", similarity=0.8),)})))
    f["xss_answer"] = ep.result_payload(_result(text='<img src=x onerror="window.__xss=1"> 확인 [1]', sources=src[:1]))
    f["conflict"] = ep.result_payload(_result(status=QueryStatus.ABSTAINED, sources=src, abstain=AbstainNotice(
        AbstainReason.VALUE_CONFLICT, "문서 간 내용이 다릅니다(A 문서: 30초 / B 문서: 60초). 관리자 확인이 필요합니다.",
        "충돌 문서의 출처 표시", conflicts=(ValueConflict("대기", (
            ConflictingValue("MEP-803A 운용교범", "2", 30.0, "초", "803-34"),
            ConflictingValue("MEP-803A 운용교범", "2", 60.0, "초", "803-35"))),))))
    f["ambiguous"] = ep.result_payload(_result(status=QueryStatus.ABSTAINED, abstain=AbstainNotice(
        AbstainReason.EQUIPMENT_AMBIGUOUS, "어떤 장비인지 선택해 주세요.", "장비 후보 버튼",
        equipment_candidates=("MEP-803A", "MEP-806B", "MEP-831A"))))
    f["no_result"] = ep.result_payload(_result(status=QueryStatus.ABSTAINED, abstain=AbstainNotice(
        AbstainReason.NO_RESULT, "질문과 관련된 등록 문서를 찾지 못했습니다.", "질문을 바꾸거나 관리자에게 문서 등록 요청")))
    f["failed"] = ep.result_payload(_result(ProcessedBy.DEVICE, status=QueryStatus.FAILED))

    def job(state, **kw) -> dict:
        return ep.job_payload(JobView(job_id="j1", question="비상 정지 절차는?", state=state,
                                      cancel_requested=kw.pop("cancel_requested", False), progress=kw.pop("progress", None),
                                      **kw))

    f["job_submit"] = job(JobState.RUNNING, progress=ProgressSnapshot("submit", "서버에 질문을 보내는 중", None, 0.0))
    f["job_generating"] = job(JobState.RUNNING, progress=ProgressSnapshot(
        "generate", "답변 생성 중", "서버 연결이 끊겨 단말기에서 답변합니다", 0.0))
    f["job_cancel_requested"] = job(JobState.RUNNING, cancel_requested=True,
                                    progress=ProgressSnapshot("retrieve_1", "검색 중", None, 0.0))
    f["job_cancelled"] = job(JobState.CANCELLED, cancel_requested=True)
    f["job_empty"] = job(JobState.ERROR, error=JobError.EMPTY_LOCAL_INDEX)
    f["job_pending"] = job(JobState.ERROR, error=JobError.DEVICE_NOT_ACTIVE, device_status=DeviceStatus.SUSPENDED)
    f["job_server_error"] = job(JobState.ERROR, error=JobError.SERVER_ERROR)
    for name in ("server_answer", "offline_answer", "xss_answer", "conflict", "ambiguous", "no_result", "failed",
                 "verify_all", "verify_partial", "verify_incomplete", "verify_none", "ensemble_disagree",
                 "offline_uncertain"):
        f[f"job_{name}"] = {**job(JobState.DONE), "result": f[name]}
    return f


# ---------------------------------------------------------------- 브라우저에서 돌리기

@pytest.fixture(scope="module")
def browser() -> str:
    found = find_browser()
    if found is None:
        pytest.skip(f"헤드리스 시험에 쓸 Chromium 계열 브라우저가 없습니다({BROWSER_ENV}로 지정)")
    return found


@pytest.fixture(scope="module")
def js_results(browser, tmp_path_factory) -> dict:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    page = env.get_template("main.html").render(
        url_for=lambda name, path: (STATIC_DIR / path.lstrip("/")).as_uri(), autostart=False)
    fixtures = json.dumps(build_fixtures(), ensure_ascii=False).replace("</", "<\\/")
    inject = (f"<script>window.FIXTURES = {fixtures};</script>"
              f'<script src="{(JS_DIR / "chat_screen_tests.js").as_uri()}"></script>')
    assert page.count("</body>") == 1
    work = tmp_path_factory.mktemp("chat-js")
    page_file = work / "chat_screen_tests.html"
    page_file.write_text(page.replace("</body>", inject + "</body>"), encoding="utf-8")
    command = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               f"--user-data-dir={work / 'profile'}", "--window-size=600,1024", "--virtual-time-budget=120000",
               "--dump-dom", page_file.as_uri()]
    completed = subprocess.run(command, capture_output=True, timeout=180)
    dom = completed.stdout.decode("utf-8", errors="replace")
    found = re.search(r'<pre id="chat-test-result">(.*?)</pre>', dom, flags=re.S)
    assert found, f"시험 결과를 찾지 못했습니다(종료 코드 {completed.returncode}): {completed.stderr[-500:]!r}"
    text = html.unescape(found.group(1))
    assert text != "running", "시험이 끝나기 전에 브라우저가 멈췄습니다(--virtual-time-budget을 늘려 보세요)"
    return json.loads(text)


def test_chat_screen_cases_all_pass(js_results):
    assert js_results["failed"] == []


def test_chat_screen_ran_every_scenario(js_results):
    # 시나리오가 통째로 빠지거나 중간에 멈추면 잡는다. 시나리오를 더하면 이 목록도 늘린다
    expected = {
        "status", "bell-badge", "verify-panel", "status-stale", "status-token-rejected", "status-pending", "status-suspended", "status-locked", "status-critical",
        "status-unknown", "sync-progress", "sync-events", "link-toasts", "settings-unreadable", "query-busy-status",
        "ask-answer", "empty-question", "source-sheet", "offline-answer", "xss", "abstain-conflict",
        "abstain-equipment", "abstain-no-result", "verification-text", "verification-partial", "verification-incomplete", "verification-none",
        "abstain-ensemble-disagree",
        "abstain-offline-uncertain", "failed-result", "cancel", "cancel-failure", "empty-index",
        "device-not-active", "server-error", "busy-409", "job-404", "new-chat", "new-chat-during-job",
        "lock-toggle", "lock-failure", "sync-request", "sync-refused", "touch-size", "busy-flag-cleared",
        "hidden-css", "sync-epoch", "http-api", "lock-pause-failure", "lock-during-job", "job-unreachable", "job-recovers",
        "job-unreachable-slow", "keep-bottom-on-shrink",
    }
    assert expected <= set(js_results["sections"]), expected - set(js_results["sections"])
    assert js_results["cases"] >= 291     # 11-29 처리 중 자물쇠 시험(ISS-137, 10개)을 더한 뒤 확인 수(더하기 전 281)(11-24 262, 11-20 233, 11-13 168, 11-14 223). 시험을 더하면 이 값도 올린다
