"""단말기 화면 API ui_routes (상세설계서 6.7절·8.4절, 체크리스트 I-24~I-29, FR-06·FR-16·FR-17·FR-19·FR-23·FR-27).

대화 화면(SCR-D01~D04, templates/main.html·static/chat.js)이 127.0.0.1에서 부르는 API다.

    GET  /                          대화 화면(main.html)
    POST /ui/query                  질문 접수 → job_id (I-24). 본문 {"question", "equipment"(선택)}
    GET  /ui/query/{job_id}         처리 단계와 결과 (I-25)
    POST /ui/query/{job_id}/cancel  질문 처리 취소 (I-26)
    GET  /ui/status                 위쪽 상태 묶음(DeviceStatusPresenter)과 동기화 진행 (I-27)
    POST /ui/offline-lock           오프라인 모드 고정 켜기·끄기. 본문 {"locked": true|false} (I-28). 처리 중이면 409(ISS-137)
    POST /ui/sync                   '지금 동기화' (I-29)
    GET  /ui/verifications          사후 검증 판정 목록과 알림 건수 (P-10·P-17)
    POST /ui/verifications/{record_id}/ack  판정 '확인' 처리 (P-10·P-17)
    GET  /verifications             사후 검증 결과 독립 화면(SCR-D05, templates/verifications.html·static/verifications.js, P-19).
                                    대화 화면의 종 버튼은 이 화면으로 옮기지 않고 같은 목록을 패널(main.html #verify-panel)로 연다

    8.4절의 단말기 화면 API 8개(위의 /ui/… 8개)가 모두 여기에 있다.

구성:
    QueryWorker   질의 워커(2.2절, 1개). 질문 한 건씩 스레드에서 DeviceQueryCoordinator.ask()를 부르고, 화면이
                  job_id로 단계·결과를 읽게 한다. 처리 중에 들어온 질문은 받지 않는다(QueryBusy → 409). 오프라인
                  모드 고정을 바꾸는 동안에도 받지 않는다(QueryHeld → 409, ISS-137)
    UiEndpoints   엔드포인트의 본체. 요청 본문을 검사하고 화면에 보일 문구까지 만들어 (HTTP 상태, JSON 본문)을
                  돌려준다. FastAPI를 모르므로 FastAPI 없이 시험한다
    create_ui_router / mount_ui  FastAPI 라우터와 정적 파일. FastAPI가 설치되지 않은 환경에서도 이 모듈을 불러올 수
                  있고, 그때는 이 두 함수만 RuntimeError를 낸다

응답 형식:
    성공은 엔드포인트마다 정한 JSON, 실패는 {"code", "message"}(8.1절 오류 본문과 같은 모양)다. message는
    화면에 그대로 보이는 문구다. 화면 문구는 대부분 여기서 만든다(형식·조사·날짜 처리를 파이썬 시험으로 확인하려고).
    화면 스크립트는 받은 문구를 textContent로 넣기만 한다.

시각:
    synced_at은 UTC ISO 문자열로, 화면 문구(…_text)는 단말기 시간대(tz, 기본은 시스템 시간대)의 'MM-DD HH:MM'로 보낸다.

알아 둘 것:
    - 원문 창: 출처(SourceRef)에는 본문이 없어서 source_text(chunk_id → 본문)로 찾는다. 단말기 보류 안내는 근거
      chunk 본문을 결과에 담아 오므로 그것을 먼저 쓴다. 찾지 못하면 text는 None이고 화면은 '원문을 찾지 못했습니다'를
      보인다. 조립(D-40)은 활성 컬렉션에서 본문을 읽는 SourceTextLookup(VectorStore.get_texts)을 넘긴다(ISS-133).
    - 다음 행동 문구: AbstainNotice.next_action이 화면 문구인지 화면에 대한 지시(4.8절 표의 '충돌 문서의 출처 표시')인지
      정해지지 않아(ISS-134), 문장으로 안내하는 두 사유(NO_RESULT·LOW_CONFIDENCE)만 이 모듈의 문구를 쓴다. 나머지
      사유는 장비 후보 버튼·문서별 값·출처 버튼이 다음 행동이다.
    - 사후 검증 알림 배지(unread_count): verifications(PostVerificationInbox)를 넘기면 그 unread_count()를 쓴다.
      넘기지 않으면 None이고 화면은 배지와 종 버튼을 쓰지 않는다(ISS-132).
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

try:  # 단말기 앱(deploy/device/requirements.txt)에는 있다. 없으면 본체(UiEndpoints)만 쓸 수 있다
    from fastapi import APIRouter, Body, FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse
except ImportError:  # pragma: no cover - FastAPI가 없는 시험 환경
    APIRouter = Body = FastAPI = Request = HTMLResponse = JSONResponse = None  # type: ignore[assignment,misc]

from ondevice_rag.device.models import (
    DeviceNotActive,
    DeviceStatusView,
    EmptyLocalIndex,
    ServerApiError,
)
from ondevice_rag.device.query.device_query_coordinator import QueryCancelled
from ondevice_rag.device.query.query_progress import ProgressSnapshot
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.device_sync_agent import SyncProgress, SyncStage, SyncTrigger
from ondevice_rag.device.storage.verification_inbox_repository import InboxEntry
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    AnswerCheckMethod,
    DeviceStatus,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    ResourceLevel,
    RiskLevel,
    Verdict,
)
from ondevice_rag.ragcore.domain.objects import AnswerCheck, QueryResult, RetrievedChunk, SourceRef

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = UI_DIR / "templates"
STATIC_DIR = UI_DIR / "static"

MAX_QUESTION_CHARS = 500        # 입력창 maxlength와 같다. 설계서에 한도가 없어 화면에서 정했다(ISS-135)
MAX_EQUIPMENT_CHARS = 100
KEEP_JOBS = 8                   # 끝난 질문 결과를 job_id로 다시 읽을 수 있게 남겨 두는 수

# ---------------------------------------------------------------- 화면 문구 (6.7절 초안, 4.8절)

MODE_LABELS = {
    OperatingMode.INTERNAL: "내부망",
    OperatingMode.OFFLINE: "오프라인",
    OperatingMode.OFFLINE_LOCKED: "오프라인 고정",
}
RESOURCE_LABELS = {
    ResourceLevel.GOOD: "자원 좋음",
    ResourceLevel.NORMAL: "자원 보통",
    ResourceLevel.CRITICAL: "자원 위험",
}
PLACE_LABELS = {ProcessedBy.SERVER: "서버 답변", ProcessedBy.DEVICE: "오프라인 답변"}
OFFLINE_NOTICE = "단말기에 저장된 문서로 답했습니다. 연결되면 서버에서 다시 확인합니다."
FAILED_MESSAGE = "답변을 만들지 못했습니다. 다시 질문해 주세요."
CANCELLED_MESSAGE = "질문을 취소했습니다."
VERIFICATION_INCOMPLETE = "서버 검증 미완료"
SOURCE_TEXT_MISSING = "원문을 단말기에서 찾지 못했습니다."

# 답변 로딩 말풍선(SCR-D02)의 단계 줄. QueryProgress의 단계 문구를 이 순서의 칸으로 바꾼다
STEP_NAMES = ("검색", "검증", "답변 생성", "다시 확인")
_STEP_OF_LABEL = {"검색 중": 0, "검증 중": 1, "답변 생성 중": 2, "다시 확인 중": 3}

# 4.8절 '다음 행동 안내' 중 문장으로 안내하는 사유. 나머지 사유는 버튼·값·출처가 다음 행동이다
NEXT_ACTION_TEXT = {
    AbstainReason.NO_RESULT: "질문을 바꾸거나 관리자에게 문서 등록을 요청해 주세요.",
    AbstainReason.LOW_CONFIDENCE: "장비명과 상황을 넣어 다시 질문해 주세요.",
}
# 주황 테두리로 보이는 보류 사유(문서 간 충돌, 확신할 수 없음)
_WARN_REASONS = frozenset({
    AbstainReason.VALUE_CONFLICT, AbstainReason.OFFLINE_UNCERTAIN, AbstainReason.ENSEMBLE_DISAGREE,
})

DEVICE_NOTICES = {
    DeviceStatus.PENDING: {
        "kind": "warn",
        "title": "승인 대기 중인 단말기입니다",
        "message": "관리자가 승인하면 질문할 수 있습니다. 승인되면 이 화면이 바뀝니다.",
        "input_hint": "승인 후 질문할 수 있습니다",
    },
    DeviceStatus.SUSPENDED: {
        "kind": "bad",
        "title": "사용이 중지된 단말기입니다",
        "message": "관리자에게 문의하세요.",
        "input_hint": "사용이 중지된 단말기입니다",
    },
}

SYNC_STAGE_TEXT = {
    SyncStage.CLEANUP: "동기화 준비 중…",
    SyncStage.PLANNING: "동기화 준비 중…",
    SyncStage.STAGING: "동기화 중…",
    SyncStage.RULES: "새 문서로 바꾸는 중…",
    SyncStage.SWITCHING: "새 문서로 바꾸는 중…",
    SyncStage.PURGING: "새 문서로 바꾸는 중…",
    SyncStage.REPORTING: "동기화 마무리 중…",
}
SYNC_FAILED_TEXT = "동기화하지 못했습니다. 잠시 뒤 다시 시도해 주세요."

# 사후 검증 결과 화면(SCR-D05, P-17·P-19). 판정 5종(5.8절)의 화면 이름
VERDICT_TEXT = {
    Verdict.MATCH: "일치",
    Verdict.MISMATCH: "불일치",
    Verdict.NEW_ANSWER: "새 답변",
    Verdict.BOTH_ABSTAINED: "서버도 보류",
    Verdict.SERVER_UNCONFIRMED: "서버 미확인",
}
# 오프라인 답변이 보류였을 때 답변 자리에 보이는 사유(4.8절 사유 코드). 모르는 사유면 앞부분만 보인다
OFFLINE_ABSTAINED_TEXT = "단말기는 답하지 않고 보류했습니다"
ABSTAIN_REASON_TEXT = {
    AbstainReason.NO_RESULT: "관련 문서를 찾지 못함",
    AbstainReason.LOW_CONFIDENCE: "답변 확신이 낮음",
    AbstainReason.EQUIPMENT_AMBIGUOUS: "장비를 정하지 못함",
    AbstainReason.VALUE_CONFLICT: "문서 간 값이 다름",
    AbstainReason.OFFLINE_UNCERTAIN: "단말기에서 확신할 수 없음",
    AbstainReason.ENSEMBLE_DISAGREE: "모델 판단이 엇갈림",
}
# 서버 답변이 없을 때(숨김이 아닌 경우) 서버 답변 자리에 보이는 문구
SERVER_ABSTAINED_TEXT = {
    Verdict.BOTH_ABSTAINED: "서버도 답하지 않고 보류했습니다.",
    Verdict.SERVER_UNCONFIRMED: "서버는 이 질문에 답하지 않고 보류했습니다. 오프라인 답변을 서버 문서로 확인하지 못했습니다.",
}
SERVER_ANSWER_MISSING = "서버 답변이 없습니다."
WITHHELD_TEXT = "권한 밖이거나 삭제된 근거라 서버 답변을 표시하지 않습니다"
VERIFICATIONS_UNAVAILABLE = "지금은 사후 검증 결과를 볼 수 없습니다."
MAX_VERIFICATION_ITEMS = 200     # 확인하지 않은 알림을 뺀 나머지 판정의 자리 상한(알림 대상은 이 값과 무관하게 전부 나온다)


class JobState(str, Enum):
    """질문 한 건(job)의 상태. 화면은 RUNNING인 동안 1초마다 다시 읽는다."""

    RUNNING = "RUNNING"
    DONE = "DONE"            # result가 있다(답변·보류·처리 실패)
    CANCELLED = "CANCELLED"  # 사용자가 취소했다
    ERROR = "ERROR"          # error가 있다(승인 대기·사용 중지, 문서 없음, 서버 거절 등)

    def __str__(self) -> str:
        return self.value


class JobError(str, Enum):
    """질문 처리가 결과 없이 끝난 까닭(GET /ui/query/{job_id}의 error.code)."""

    DEVICE_NOT_ACTIVE = "DEVICE_NOT_ACTIVE"   # 승인 대기·사용 중지(DeviceNotActive)
    EMPTY_LOCAL_INDEX = "EMPTY_LOCAL_INDEX"   # 단말기에 문서가 없다(EmptyLocalIndex). 화면은 안내 창을 띄운다
    SERVER_ERROR = "SERVER_ERROR"             # 서버가 처리할 수 없다고 답했다(ServerApiError). 단말기에서 답해도 풀리지
                                              # 않는 경우만 온다: code가 없는 401, 그 밖의 4xx·3xx, 제출 때 404, 본문 해석 실패.
                                              # 429·5xx·조회 중 404·401 TOKEN_INVALID는 coordinator가 단말기 처리로 넘긴다(ISS-147 ⑥)
    INTERNAL = "INTERNAL"                     # 그 밖의 예외

    def __str__(self) -> str:
        return self.value


JOB_ERROR_MESSAGES = {
    JobError.EMPTY_LOCAL_INDEX: ("단말기에 문서가 없습니다",
                                 "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 "
                                 "'지금 동기화'를 눌러 문서를 받아 주세요."),
    JobError.SERVER_ERROR: (None, "서버가 이 질문을 처리할 수 없습니다. 같은 문제가 계속되면 관리자에게 알려 주세요."),
    JobError.INTERNAL: (None, "질문을 처리하지 못했습니다. 다시 질문해 주세요."),
}
# '문서 없음'(EmptyLocalIndex)은 첫 동기화 전에도, 동기화했지만 이 단말기 권한 등급으로 볼 문서가 0건일 때도 난다.
# 오프라인 모드 고정 중에는 '지금 동기화'가 거절되므로 고정을 먼저 풀라고 안내한다
EMPTY_INDEX_LOCKED = ("아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 오프라인 모드 고정을 풀고 서버에 연결되면 "
                      "위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요.")
# 서버가 단말기 토큰을 거절 중이다(관리자 토큰 재설정 필요). 화면에는 '토큰' 대신 '인증'이라고 쓴다.
# 뒤 문장은 동기화한 적이 있을 때만 붙인다. 첫 동기화 전에는 단말기에 문서가 없어 틀린 말이다(ISS-154 ⑧).
# 한계: 동기화했지만 이 권한 등급으로 볼 문서가 0건이면 뒤 문장이 붙어도 질문의 답은 '문서 없음'이다
LINK_BANNER_TOKEN_REJECTED_NO_DOCS = "서버 인증이 풀렸습니다. 관리자에게 인증 재설정을 요청하세요."
LINK_BANNER_TOKEN_REJECTED = LINK_BANNER_TOKEN_REJECTED_NO_DOCS + " 그동안은 단말기에 저장된 문서로 답합니다."
SYNC_TOKEN_REJECTED = "서버 인증이 풀려 동기화할 수 없습니다. 관리자에게 인증 재설정을 요청하세요."
EMPTY_INDEX_SYNCED = "이 단말기의 권한 등급으로 볼 수 있는 문서가 단말기에 없습니다. 관리자에게 문의하세요."


# ---------------------------------------------------------------- 받는 객체의 모양

class _Coordinator(Protocol):       # DeviceQueryCoordinator (D-17~D-20)
    @property
    def progress(self) -> _Progress: ...

    def ask(self, question: str) -> QueryResult: ...

    def cancel(self) -> None: ...


class _Progress(Protocol):          # QueryProgress (D-38)
    def reset(self) -> None: ...

    def snapshot(self) -> ProgressSnapshot: ...


class _Presenter(Protocol):         # DeviceStatusPresenter (D-33·D-34)
    def snapshot(self) -> DeviceStatusView: ...


class _Sync(Protocol):              # DeviceSyncAgent (D-21~D-23)
    def progress(self) -> SyncProgress: ...

    def request(self, trigger: SyncTrigger) -> None: ...


class _Monitor(Protocol):           # ConnectionMonitor (D-07~D-09)
    def pause(self) -> None: ...

    def start(self) -> None: ...


class _Verifications(Protocol):     # PostVerificationInbox (P-10)
    def unread_count(self) -> int: ...

    def list_for_review(self, limit: int | None = None) -> list[InboxEntry]: ...

    def acknowledge(self, record_id: str) -> bool: ...


class QueryBusy(Exception):
    """처리 중인 질문이 있는데 새 질문이 들어왔다(질의 워커 1개). POST /ui/query는 409로 알린다."""


class QueryHeld(QueryBusy):
    """오프라인 모드 고정을 바꾸는 동안 새 질문이 들어왔다(QueryWorker.hold_idle, ISS-137). POST /ui/query는 409로 알린다."""


@dataclass(frozen=True)
class UiReply:
    """엔드포인트 결과. status는 HTTP 상태, body는 JSON으로 보낼 dict다."""

    status: int
    body: dict[str, Any]


def _error(status: int, code: str, message: str, **extra: Any) -> UiReply:
    return UiReply(status, {"code": code, "message": message, **extra})


# ---------------------------------------------------------------- 질의 워커

@dataclass(frozen=True)
class JobView:
    """질문 한 건의 한 시점 상태. QueryWorker.view()가 만든다."""

    job_id: str
    question: str
    state: JobState
    cancel_requested: bool
    progress: ProgressSnapshot | None       # RUNNING일 때만
    result: QueryResult | None = None       # DONE일 때만
    # 처리가 끝난 직후의 상태 묶음. DONE이면 동기화 시각·오래된 DB 경고, EMPTY_LOCAL_INDEX면 안내 문구 고르기에 쓴다
    status_at_answer: DeviceStatusView | None = None
    error: JobError | None = None
    device_status: DeviceStatus | None = None          # error가 DEVICE_NOT_ACTIVE일 때


class _Job:
    """QueryWorker 안에서만 쓰는 가변 기록. 모든 필드는 QueryWorker._lock 안에서 읽고 쓴다."""

    def __init__(self, job_id: str, question: str) -> None:
        self.job_id = job_id
        self.question = question
        self.state = JobState.RUNNING
        self.cancel_requested = False
        self.result: QueryResult | None = None
        self.status_at_answer: DeviceStatusView | None = None
        self.error: JobError | None = None
        self.device_status: DeviceStatus | None = None


class QueryWorker:
    """질의 워커(2.2절, 1개). 질문 한 건마다 데몬 스레드(query-worker) 하나를 띄워 coordinator.ask()를 부른다.

    coordinator   DeviceQueryCoordinator. progress(QueryProgress)를 읽고 ask·cancel을 부른다.
    snapshot      결과가 나온 직후 부를 상태 묶음 함수(DeviceStatusPresenter.snapshot). 답변 말풍선의 동기화 시각과
                  오래된 DB 경고를 답한 시점 값으로 보이려고 쓴다. 실패하면 None으로 둔다.
    keep_jobs     끝난 질문을 남겨 두는 수. 넘치면 오래된 것부터 지운다(지워진 job_id는 404).

    동시에 하나만 처리한다. ask()가 끝난(돌아온) 뒤에 상태를 바꾸므로, 화면이 끝났다고 본 순간에는 코디네이터도
    다음 질문을 받을 수 있다. 오프라인 모드 고정을 바꾸는 동안(hold_idle)에는 새 질문을 받지 않는다(ISS-137).

    취소: cancel()은 기록에 취소 요청을 남기고 coordinator.cancel()을 부른다. ask()는 시작할 때 취소 플래그를 지우므로,
    스레드가 ask()를 부르기 전에 누른 취소는 이 클래스가 기록을 보고 ask()를 부르지 않는 것으로 처리한다. 기록을 본
    뒤 ask()가 플래그를 지우기 전의 짧은 사이에 누른 취소는 지워질 수 있어서, 취소 요청이 남은 질문을 view()로 읽을
    때마다(화면이 1초마다 읽는다) coordinator.cancel()을 다시 부른다(여러 번 불러도 같다). 그 1초 안에 답이 나오면
    답을 그대로 보인다.
    """

    def __init__(
        self,
        coordinator: _Coordinator,
        *,
        snapshot: Callable[[], DeviceStatusView] | None = None,
        keep_jobs: int = KEEP_JOBS,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ) -> None:
        if not isinstance(keep_jobs, int) or isinstance(keep_jobs, bool) or keep_jobs < 1:
            raise ValueError(f"keep_jobs는 1 이상의 정수여야 합니다: {keep_jobs!r}")
        self._coordinator = coordinator
        self._snapshot = snapshot
        self._keep = keep_jobs
        self._thread_factory = thread_factory
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, _Job] = OrderedDict()
        self._running: _Job | None = None
        self._held = False     # hold_idle 안이면 새 질문을 받지 않는다(ISS-137)

    @property
    def busy(self) -> bool:
        """처리 중인 질문이 있는지(GET /ui/status의 query_busy. 입력창과 오프라인 모드 고정 버튼을 막는 데 쓴다)."""
        with self._lock:
            return self._running is not None

    @contextmanager
    def hold_idle(self) -> Iterator[bool]:
        """처리 중인 질문이 없으면 True를 내고, 블록이 끝날 때까지 새 질문 접수를 QueryHeld로 막는다.

        처리 중이거나 다른 hold_idle이 이미 잡고 있으면 False를 내고 아무것도 막지 않는다. 오프라인 모드 고정을 바꾸는
        동안(UiEndpoints.post_offline_lock) 질문이 시작돼 바뀌기 전 고정 값으로 운용 모드를 정하지 않게 하려고 쓴다
        (ISS-137: 처리 중에는 고정을 바꾸지 않는다). post_offline_lock은 _lock_toggle로 한 줄로 세운 뒤 부르므로
        다른 hold와 겹치지 않는다.
        """
        with self._lock:
            idle = self._running is None and not self._held
            if idle:
                self._held = True
        try:
            yield idle
        finally:
            if idle:
                with self._lock:
                    self._held = False

    def submit(self, question: str) -> str:
        """질문을 접수하고 job_id를 돌려준다. 처리 중이면 QueryBusy, 고정을 바꾸는 중(hold_idle)이면 QueryHeld.
        질문 검사는 부르는 쪽(UiEndpoints)이 한다."""
        with self._lock:
            if self._running is not None:
                raise QueryBusy()
            if self._held:
                raise QueryHeld()
            job = _Job(uuid.uuid4().hex, question)
            self._running = job
            self._jobs[job.job_id] = job
            while len(self._jobs) > self._keep:
                self._jobs.popitem(last=False)
            # 앞 질문의 단계·전환 안내가 새 말풍선에 잠깐 보이지 않게 미리 지운다(ask도 시작할 때 다시 지운다)
            self._reset_progress()
        try:
            thread = self._thread_factory(target=self._run, args=(job,), name="query-worker", daemon=True)
            thread.start()
        except Exception:
            logger.exception("질의 워커 스레드를 시작하지 못했습니다")
            with self._lock:
                self._finish(job, JobState.ERROR, error=JobError.INTERNAL)
            raise
        return job.job_id

    def view(self, job_id: str) -> JobView | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            running = job.state is JobState.RUNNING
            if running and job.cancel_requested:     # ask()가 시작하며 지웠을 수 있는 취소를 다시 건다
                self._coordinator.cancel()
            view = JobView(
                job_id=job.job_id,
                question=job.question,
                state=job.state,
                cancel_requested=job.cancel_requested,
                progress=None,
                result=job.result,
                status_at_answer=job.status_at_answer,
                error=job.error,
                device_status=job.device_status,
            )
        if running:
            view = _with_progress(view, self._progress_snapshot())
        return view

    def cancel(self, job_id: str) -> JobView | None:
        """처리 중인 질문을 취소한다. 없는 job_id면 None, 이미 끝났으면 아무 일 없이 현재 상태를 돌려준다."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.state is JobState.RUNNING and not job.cancel_requested:
                job.cancel_requested = True
                self._coordinator.cancel()
        return self.view(job_id)

    # ------------------------------------------------------------ 워커 스레드

    def _run(self, job: _Job) -> None:
        state, result, error, status = JobState.ERROR, None, JobError.INTERNAL, None
        try:
            with self._lock:
                cancelled_early = job.cancel_requested
            if cancelled_early:
                state, error = JobState.CANCELLED, None
            else:
                result = self._coordinator.ask(job.question)
                state, error = JobState.DONE, None
        except QueryCancelled:
            state, error = JobState.CANCELLED, None
        except DeviceNotActive as e:
            error, status = JobError.DEVICE_NOT_ACTIVE, e.status
        except EmptyLocalIndex:
            error = JobError.EMPTY_LOCAL_INDEX
        except ServerApiError as e:
            logger.warning("서버가 질문을 거절했습니다: %s", e)
            error = JobError.SERVER_ERROR
        except Exception:
            logger.exception("질문을 처리하지 못했습니다")
        finally:
            # KeyboardInterrupt 등으로 빠져나가도 ERROR로 끝내 다음 질문을 막지 않는다.
            # 상태 묶음은 답변(동기화 시각·오래된 DB 경고)과 '문서 없음' 안내(동기화했는지·고정했는지)에 쓴다
            needs_status = state is JobState.DONE or error is JobError.EMPTY_LOCAL_INDEX
            at_answer = self._status_now() if needs_status else None
            with self._lock:
                self._finish(job, state, result=result, error=error, device_status=status, at_answer=at_answer)

    def _finish(
        self,
        job: _Job,
        state: JobState,
        *,
        result: QueryResult | None = None,
        error: JobError | None = None,
        device_status: DeviceStatus | None = None,
        at_answer: DeviceStatusView | None = None,
    ) -> None:
        job.state = state
        job.result = result
        job.error = error
        job.device_status = device_status
        job.status_at_answer = at_answer
        if self._running is job:
            self._running = None

    def _status_now(self) -> DeviceStatusView | None:
        if self._snapshot is None:
            return None
        try:
            return self._snapshot()
        except Exception:
            logger.warning("답변 직후의 상태 묶음을 읽지 못했습니다", exc_info=True)
            return None

    def _reset_progress(self) -> None:
        try:
            self._coordinator.progress.reset()
        except Exception:
            logger.warning("진행 단계를 지우지 못했습니다", exc_info=True)

    def _progress_snapshot(self) -> ProgressSnapshot | None:
        try:
            return self._coordinator.progress.snapshot()
        except Exception:
            logger.warning("진행 단계를 읽지 못했습니다", exc_info=True)
            return None


def _with_progress(view: JobView, progress: ProgressSnapshot | None) -> JobView:
    return JobView(
        job_id=view.job_id, question=view.question, state=view.state, cancel_requested=view.cancel_requested,
        progress=progress, result=view.result, status_at_answer=view.status_at_answer, error=view.error,
        device_status=view.device_status,
    )


# ---------------------------------------------------------------- 문구 도우미

def compose_question(question: str, equipment: str | None) -> str:
    """장비 후보 버튼(I-39): 질문에 장비명을 붙여 다시 처리한다. 질문에 이미 장비명이 있으면 그대로 둔다."""
    if not equipment or equipment in question:
        return question
    return f"{equipment} {question}"


_SENTENCE_ENDS = ".!?。"
_OPEN, _CLOSE = "([{", ")]}"


def split_first_sentence(message: str) -> tuple[str, str | None]:
    """'문서 간 내용이 다릅니다(…). 관리자 확인이 필요합니다.' → ('문서 간 내용이 다릅니다(…).', '관리자 확인이 필요합니다.').

    문장 끝은 괄호 밖에서 마침표·물음표·느낌표 뒤에 공백이 오고, 그다음 글자가 숫자가 아닌 곳이다. 괄호 안의 문서명
    ('운용교범 Vol. 2')이나 'Vol. 2'처럼 번호가 이어지는 곳에서는 나누지 않는다. 문장이 하나면 (메시지, None)."""
    text = message.strip()
    depth = 0
    for i, ch in enumerate(text):
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            depth = max(0, depth - 1)
        elif ch in _SENTENCE_ENDS and depth == 0 and i + 1 < len(text) and text[i + 1].isspace():
            rest = text[i + 1:].lstrip()
            if rest and not rest[0].isdigit():
                return text[:i + 1], rest
    return text, None


def _ro(n: int) -> str:
    """숫자 뒤의 조사 '으로/로'. 끝 글자가 받침(ㄹ 제외)으로 끝나면 '으로'(0 영, 3 삼, 6 육, 10 십, 100 백 …)."""
    if n % 10 == 0 or n % 10 in (3, 6):
        return "으로"
    return "로"


def _version(version: str) -> str:
    return version if version[:1] in ("v", "V") else f"v{version}"


def format_value(value: float, unit: str) -> str:
    """문서별 값 표시: 30.0, '초' → '30초', 0.25, 'kPa' → '0.25kPa'."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        if float(value).is_integer():
            text = str(int(value))
        else:
            text = f"{value:.6f}".rstrip("0").rstrip(".")
    else:
        text = str(value)
    return f"{text}{unit}"


@dataclass(frozen=True)
class _Ref:
    no: int
    doc_name: str
    version: str
    page: int
    section: str
    chunk_id: str


def _source_entries(refs: list[_Ref], text_of: Callable[[str], str | None]) -> list[dict[str, Any]]:
    """출처 버튼(48px)과 원문 창의 문구. 앞 출처와 같은 문서면 '같은 문서'로 줄인다(시안 그림 2)."""
    entries = []
    previous: tuple[str, str] | None = None
    for ref in refs:
        doc = (ref.doc_name, ref.version)
        title = f"[{ref.no}] {ref.doc_name} {_version(ref.version)}"
        label = f"[{ref.no}] 같은 문서 p.{ref.page}" if doc == previous else f"{title} p.{ref.page}"
        previous = doc
        sub = f"p.{ref.page} · §{ref.section}" if ref.section else f"p.{ref.page}"
        entries.append({
            "no": ref.no,
            "doc_name": ref.doc_name,
            "version": ref.version,
            "page": ref.page,
            "section": ref.section,
            "chunk_id": ref.chunk_id,
            "label": label,
            "title": title,
            "sub": sub,
            "text": text_of(ref.chunk_id),
        })
    return entries


def verification_text(check: AnswerCheck | None, processed_by: ProcessedBy) -> str | None:
    """답변 말풍선의 검증 표시(SCR-D03, FR-21·FR-22). 서버 답변의 앙상블 결과만 보인다.

    ENSEMBLE 통과: 'N개 모델 중 N개 일치'. 미응답(timed_out)이 있으면 total이 응답한 모델 수라서 'N개 모델 응답, M개 일치'.
    NONE이고 timed_out이 1 이상이면 주 모델 말고 응답이 없던 것이라 '서버 검증 미완료'. 검증 없음(NONE, timed_out 0)·
    재확인(RECHECK)·단말기 답변은 표시하지 않는다."""
    if check is None or processed_by is not ProcessedBy.SERVER:
        return None
    if check.method is AnswerCheckMethod.ENSEMBLE and check.passed:
        if check.timed_out > 0:
            return f"{check.total}개 모델 응답, {check.agreeing}개 일치"
        return f"{check.total}개 모델 중 {check.agreeing}개 일치"
    if check.method is AnswerCheckMethod.NONE and check.timed_out > 0:
        return VERIFICATION_INCOMPLETE
    return None


def _local_text(at: datetime, tz: tzinfo | None) -> str:
    return at.astimezone(tz).strftime("%m-%d %H:%M")


def _elapsed_days(synced_at: datetime | None, now: datetime) -> int | None:
    """마지막 동기화 뒤 지난 날수(내림). 시계가 동기화 시각보다 이르면 None."""
    if synced_at is None:
        return None
    elapsed = now - synced_at
    if elapsed.total_seconds() < 0:
        return None
    return elapsed.days


# ---------------------------------------------------------------- 엔드포인트 본체

class UiEndpoints:
    """화면 API 엔드포인트의 본체(FastAPI 없이 시험한다). 메서드 하나가 엔드포인트 하나다.

    worker      QueryWorker(질의 워커).
    presenter   DeviceStatusPresenter. snapshot()은 예외를 올리지 않는다(D-33).
    sync        DeviceSyncAgent. None이면 '지금 동기화'를 쓸 수 없다(503).
    connect     DB 연결을 여는 함수(`with connect() as conn:`, 정상 종료면 commit). 오프라인 모드 고정 값을 쓴다.
    monitor     ConnectionMonitor. 고정을 켜면 pause(), 끄면 start()로 heartbeat를 다시 시작한다(6.3절).
    source_text chunk_id로 원문을 찾는 함수(없으면 원문 창이 '찾지 못했습니다'를 보인다, ISS-133). many(chunk_ids)
                -> dict도 있으면(SourceTextLookup) 말풍선 하나의 출처를 그것으로 한 번에 찾는다.
    verifications PostVerificationInbox(P-10). 사후 검증 결과 화면의 목록·확인과 알림 건수에 쓴다. None이면
                /ui/verifications가 503이고, unread_count를 따로 넘기지 않았으면 배지를 보이지 않는다.
    unread_count  사후 검증 알림 건수 함수(P-10). 예전 조립과의 호환용이다. verifications를 넘기면 이 값은 쓰지
                않는다(둘 다 넘기면 verifications.unread_count가 이긴다. 목록 화면과 배지 건수가 같은 수신함에서
                나와야 해서다). 둘 다 None이면 배지를 보이지 않는다(ISS-132).
    now, tz     지금 시각(시간대 있음)과 화면 문구의 시간대(None이면 시스템 시간대).

    여러 요청 스레드에서 동시에 불린다(FastAPI가 동기 함수를 스레드 풀에서 부른다).
    """

    def __init__(
        self,
        *,
        worker: QueryWorker,
        presenter: _Presenter,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        monitor: _Monitor,
        sync: _Sync | None = None,
        settings_repo: DeviceSettingsRepository | None = None,
        source_text: Callable[[str], str | None] | None = None,
        unread_count: Callable[[], int] | None = None,
        verifications: _Verifications | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        tz: tzinfo | None = None,
    ) -> None:
        self._worker = worker
        self._presenter = presenter
        self._connect = connect
        self._monitor = monitor
        self._sync = sync
        self._repo = settings_repo or DeviceSettingsRepository()
        self._source_text = source_text
        self._verifications = verifications
        self._unread_count = verifications.unread_count if verifications is not None else unread_count
        self._now = now
        self._tz = tz
        self._lock_toggle = threading.Lock()     # 고정 켜기·끄기가 겹쳐 쓰기·pause·start 순서가 섞이지 않게
        # 동기화 완료·실패 안내: 마지막으로 본 결과 객체와 바뀐 횟수(seq). 화면은 seq가 늘면 안내를 띄운다
        self._sync_lock = threading.Lock()
        self._seen_summary: object | None = None
        self._seen_error: object | None = None
        self._sync_seq = 0
        self._sync_event: dict[str, Any] | None = None
        # seq는 이 객체(단말기 앱 프로세스)마다 0부터 센다. 앱만 다시 시작하고 화면은 그대로면 seq가 줄어드므로,
        # 화면이 알아차리게 프로세스마다 다른 값을 함께 보낸다
        self._sync_epoch = uuid.uuid4().hex
        self._source_warned: set[str] = set()   # 원문 조회에서 이미 경고한 예외 종류
        if sync is not None:
            first = self._sync_progress()
            if first is not None:
                self._seen_summary, self._seen_error = first.last_summary, first.last_error

    # ------------------------------------------------------------ 질문 (I-24~I-26)

    def post_query(self, body: object) -> UiReply:
        """POST /ui/query. 202 {"job_id", "question"(장비명을 붙인 실제 질문)}."""
        if not isinstance(body, dict):
            return _error(400, "BAD_REQUEST", "요청 본문이 올바르지 않습니다.")
        question = body.get("question")
        equipment = body.get("equipment")
        if not isinstance(question, str):
            return _error(400, "BAD_REQUEST", "질문이 올바르지 않습니다.")
        question = question.strip()
        if not question:
            return _error(400, "EMPTY_QUESTION", "질문을 입력해 주세요.")
        if equipment is not None:
            if not isinstance(equipment, str) or not equipment.strip() or len(equipment.strip()) > MAX_EQUIPMENT_CHARS:
                return _error(400, "BAD_REQUEST", "장비 이름이 올바르지 않습니다.")
            equipment = equipment.strip()
        text = compose_question(question, equipment)
        if len(text) > MAX_QUESTION_CHARS:
            return _error(400, "QUESTION_TOO_LONG", f"질문은 {MAX_QUESTION_CHARS}자까지 입력할 수 있습니다.")
        try:
            job_id = self._worker.submit(text)
        except QueryHeld:
            return _error(409, "QUERY_BUSY", "오프라인 모드 고정을 바꾸는 중입니다. 잠시 뒤 다시 질문해 주세요.")
        except QueryBusy:
            return _error(409, "QUERY_BUSY", "답변이 끝나면 다음 질문을 할 수 있습니다.")
        except Exception:
            return _error(500, "INTERNAL", "질문을 받지 못했습니다. 다시 질문해 주세요.")
        return UiReply(202, {"job_id": job_id, "question": text})

    def get_query(self, job_id: str) -> UiReply:
        """GET /ui/query/{job_id}. 200 job 본문, 없으면 404."""
        view = self._worker.view(job_id)
        if view is None:
            return _error(404, "JOB_NOT_FOUND", "질문을 찾지 못했습니다.")
        return UiReply(200, self.job_payload(view))

    def cancel_query(self, job_id: str) -> UiReply:
        """POST /ui/query/{job_id}/cancel. 200 job 본문(취소가 반영되면 이후 조회에서 CANCELLED), 없으면 404."""
        view = self._worker.cancel(job_id)
        if view is None:
            return _error(404, "JOB_NOT_FOUND", "질문을 찾지 못했습니다.")
        return UiReply(200, self.job_payload(view))

    def job_payload(self, view: JobView) -> dict[str, Any]:
        progress = view.progress
        label = progress.label if progress is not None else None
        payload: dict[str, Any] = {
            "job_id": view.job_id,
            "question": view.question,
            "state": view.state.value,
            "cancel_requested": view.cancel_requested,
            "stage": progress.stage if progress is not None else None,
            "label": label,
            "step": _STEP_OF_LABEL.get(label) if label is not None else None,
            "steps": list(STEP_NAMES),
            "notice": progress.notice if progress is not None else None,
            "result": None,
            "error": None,
            "message": None,
        }
        if view.state is JobState.DONE and view.result is not None:
            payload["result"] = self.result_payload(view.result, view.status_at_answer)
        elif view.state is JobState.CANCELLED:
            payload["message"] = CANCELLED_MESSAGE
        elif view.state is JobState.ERROR:
            payload["error"] = self._job_error(view)
        return payload

    def _job_error(self, view: JobView) -> dict[str, Any]:
        code = view.error or JobError.INTERNAL
        if code is JobError.DEVICE_NOT_ACTIVE:
            status = view.device_status or DeviceStatus.PENDING
            notice = DEVICE_NOTICES.get(status, DEVICE_NOTICES[DeviceStatus.PENDING])
            return {"code": code.value, "title": notice["title"],
                    "message": f"{notice['title']}. {notice['message']}", "device_status": status.value}
        title, message = JOB_ERROR_MESSAGES[code]
        at = view.status_at_answer
        if code is JobError.EMPTY_LOCAL_INDEX and at is not None and at.settings_ok:
            if at.db_version is not None:
                message = EMPTY_INDEX_SYNCED
            elif at.offline_locked:
                message = EMPTY_INDEX_LOCKED
        return {"code": code.value, "title": title, "message": message, "device_status": None}

    # ------------------------------------------------------------ 답변·보류 말풍선 (SCR-D03·D04)

    def result_payload(self, result: QueryResult, at_answer: DeviceStatusView | None = None) -> dict[str, Any]:
        """QueryResult를 화면 본문으로. at_answer는 답한 직후의 상태 묶음(동기화 시각·오래된 DB 경고)."""
        offline = result.processed_by is ProcessedBy.DEVICE
        abstain = result.abstain
        evidence: tuple[RetrievedChunk, ...] = abstain.evidence if abstain is not None else ()
        evidence_text = {c.chunk_id: c.text for c in evidence}

        refs = [_Ref(s.no, s.doc_name, s.version, s.page, s.section, s.chunk_id) for s in result.sources]
        if not refs and evidence:     # 단말기 보류 안내: 출처 대신 근거 chunk가 온다
            refs = [_Ref(i, c.doc_name, c.version, c.page, c.section, c.chunk_id) for i, c in enumerate(evidence, 1)]
        # 말풍선 하나의 원문은 한 번에 찾는다(출처마다 잠금을 기다리면 정리 중에 응답이 출처 수만큼 늦어진다, ISS-133)
        found = self._lookup_sources([r.chunk_id for r in refs if r.chunk_id not in evidence_text])

        def text_of(chunk_id: str) -> str | None:
            if chunk_id in evidence_text:
                return evidence_text[chunk_id]
            return found.get(chunk_id)

        # DB 버전과 동기화 시각(I-38, 시안 'DB v57 · 11-11 09:20'). 동기화 시각은 단말기가 그 DB 버전을 받은 시각이라,
        # 서버 답변은 서버 DB 버전이 단말기 DB 버전과 같을 때만 붙인다(다르면 단말기 시각이 서버 DB의 시각처럼 보인다)
        meta = f"DB v{result.db_version}"
        stale_warning = None
        known = at_answer is not None and at_answer.settings_ok
        if known and at_answer.synced_at is not None and (offline or at_answer.db_version == result.db_version):
            meta += f" · {_local_text(at_answer.synced_at, self._tz)}"
        if offline and known:
            if at_answer.db_stale and result.status is QueryStatus.ANSWERED:
                days = _elapsed_days(at_answer.synced_at, self._now())
                stale_warning = (f"{days}일 전에 동기화한 문서로 답했습니다" if days is not None
                                 else "동기화 시각을 확인할 수 없는 문서로 답했습니다")

        payload: dict[str, Any] = {
            "query_id": result.query_id,
            "status": result.status.value,
            "processed_by": result.processed_by.value,
            "operating_mode": result.operating_mode.value,
            "processing_mode": result.processing_mode.value,
            "db_version": result.db_version,
            "place_label": PLACE_LABELS[result.processed_by],
            "meta_text": meta,
            "answer": result.answer,
            "verification_text": (verification_text(result.answer_check, result.processed_by)
                                  if result.status is QueryStatus.ANSWERED else None),
            "sources": _source_entries(refs, text_of),
            "offline_notice": OFFLINE_NOTICE if offline and result.status is QueryStatus.ANSWERED else None,
            "stale_warning": stale_warning,
            "abstain": None,
            "failure_message": None,
        }
        # 처리 실패, 또는 보류라는데 안내가 없는 결과(서버 쪽 결함)는 같은 실패 문구로 보인다
        if result.status is QueryStatus.FAILED or (result.status is QueryStatus.ABSTAINED and abstain is None):
            payload["failure_message"] = FAILED_MESSAGE
        if result.status is QueryStatus.ABSTAINED and abstain is not None:
            pages = {r.chunk_id: r for r in refs}
            headline, detail = split_first_sentence(abstain.message)
            payload["abstain"] = {
                "reason": abstain.reason.value,
                "message": abstain.message,
                "headline": headline,          # 첫 문장(주황 굵은 글씨로 보이는 사유가 있다, 시안 그림 2)
                "detail": detail,              # 나머지 문장. 없으면 None
                "next_action_text": NEXT_ACTION_TEXT.get(abstain.reason),
                "warn": abstain.reason in _WARN_REASONS,
                "equipment_candidates": list(abstain.equipment_candidates),
                "conflicts": [
                    {"term": conflict.term,
                     "values": [{"label": _value_label(v.doc_name, v.version, pages.get(v.chunk_id)),
                                 "value_text": format_value(v.value, v.unit),
                                 "chunk_id": v.chunk_id}
                                for v in conflict.values]}
                    for conflict in abstain.conflicts
                ],
            }
        return payload

    def _lookup_sources(self, chunk_ids: list[str]) -> dict[str, str]:
        """chunk_id들의 원문. 찾은 것만 돌려준다(빈 문자열·문자열이 아닌 값은 못 찾은 것).

        source_text에 묶음 조회(many(chunk_ids) -> dict)가 있으면 한 번만 부른다(SourceTextLookup: 잠금 한 번).
        없으면 하나씩 부르되, 예외가 나면 나머지는 찾지 않는다. 같은 원인으로 출처마다 기다리지 않게 하려는 것이다.
        """
        ids = list(dict.fromkeys(chunk_ids))
        if self._source_text is None or not ids:
            return {}
        found: dict[str, Any] = {}
        many = getattr(self._source_text, "many", None)
        try:
            if callable(many):
                found = dict(many(ids))
            else:
                for chunk_id in ids:
                    found[chunk_id] = self._source_text(chunk_id)
        except Exception as error:
            self._note_source_failure(error, ids)
        return {cid: text for cid, text in found.items() if cid in ids and isinstance(text, str) and text}

    def _note_source_failure(self, error: Exception, chunk_ids: list[str]) -> None:
        """원문 조회 실패를 남긴다. 읽기 잠금 대기 초과(정리·전체 삭제 중, 예상된 상황)는 INFO로 매번 남기고,
        그 밖의 예외는 종류마다 한 번만 경고한다(원문 창마다 같은 경고가 쌓이지 않게. 대기 초과가 경고 한 번을
        먼저 써 버려 나중의 진짜 오류가 묻히지 않게)."""
        if isinstance(error, TimeoutError):
            logger.info("동기화 정리 중이라 원문을 읽지 못했습니다(다시 질문하면 보입니다): chunk_id=%s", chunk_ids)
            return
        kind = type(error).__name__
        if kind not in self._source_warned:
            self._source_warned.add(kind)
            logger.warning("원문을 찾지 못했습니다: chunk_id=%s", chunk_ids, exc_info=True)

    # ------------------------------------------------------------ 상태 (I-27)

    def get_status(self) -> UiReply:
        """GET /ui/status. 200 위쪽 상태 묶음·동기화 진행·안내 문구."""
        return UiReply(200, self.status_payload(self._presenter.snapshot()))

    def status_payload(self, view: DeviceStatusView) -> dict[str, Any]:
        now = self._now()
        days = _elapsed_days(view.synced_at, now)
        meta_text = None
        if view.settings_ok:
            level = "-" if view.access_level is None else str(view.access_level)
            db = "-" if view.db_version is None else f"v{view.db_version}"
            if view.synced_at is not None:
                synced = f"마지막 동기화 {_local_text(view.synced_at, self._tz)}"
                if view.db_stale and days is not None:
                    synced += f" ({days}일 전)"
            elif view.db_version is None:
                synced = "동기화 전"
            else:
                synced = "마지막 동기화 -"
            meta_text = f"권한 등급 {level} · DB {db} · {synced}"
        stale_banner = None
        if view.db_stale:
            stale_banner = (f"마지막 동기화 후 {days}일이 지났습니다. 최신 문서가 아닐 수 있습니다" if days is not None
                            else "마지막 동기화 시각을 확인할 수 없습니다. 최신 문서가 아닐 수 있습니다")
        notice = DEVICE_NOTICES.get(view.device_status)
        # 승인 대기·사용 중지 안내가 우선이고, 오프라인 모드 고정 중에는 heartbeat가 멈춰 있어 알릴 것이 없다
        link_banner = None
        if view.token_rejected and view.device_status is DeviceStatus.ACTIVE and view.offline_locked is not True:
            # 동기화 기록(db_version)이 없으면(첫 동기화 전, 설정을 읽지 못함) 문서로 답한다고 하지 않는다
            link_banner = (LINK_BANNER_TOKEN_REJECTED if view.db_version is not None
                           else LINK_BANNER_TOKEN_REJECTED_NO_DOCS)
        return {
            "operating_mode": view.operating_mode.value if view.operating_mode is not None else None,
            "mode_label": MODE_LABELS.get(view.operating_mode) if view.operating_mode is not None else None,
            "resource_level": view.resource_level.value if view.resource_level is not None else None,
            "resource_label": RESOURCE_LABELS.get(view.resource_level) if view.resource_level is not None else None,
            "access_level": view.access_level,
            "db_version": view.db_version,
            "synced_at": view.synced_at.isoformat() if view.synced_at is not None else None,
            "meta_text": meta_text,
            "db_stale": view.db_stale,
            "stale_days": days if view.db_stale else None,
            "stale_banner": stale_banner,
            "offline_locked": view.offline_locked,
            "device_status": view.device_status.value,
            "device_notice": dict(notice) if notice is not None else None,
            "reachable": view.reachable,
            "token_rejected": view.token_rejected,
            "link_banner": link_banner,
            "settings_ok": view.settings_ok,
            "query_busy": self._worker.busy,
            "sync": self._sync_payload(),
            "unread_count": self._unread(),
        }

    def _unread(self) -> int | None:
        if self._unread_count is None:
            return None
        try:
            count = self._unread_count()
        except Exception:
            logger.warning("사후 검증 알림 건수를 읽지 못했습니다", exc_info=True)
            return None
        return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None

    def _sync_progress(self) -> SyncProgress | None:
        if self._sync is None:
            return None
        try:
            return self._sync.progress()
        except Exception:
            logger.warning("동기화 진행 상태를 읽지 못했습니다", exc_info=True)
            return None

    def _sync_payload(self) -> dict[str, Any]:
        progress = self._sync_progress()
        if progress is None:
            return {"available": False, "running": False, "stage": None, "fraction": None, "text": None,
                    "seq": self._sync_seq, "epoch": self._sync_epoch, "event": self._sync_event}
        running = progress.stage is not SyncStage.IDLE
        text = None
        if running:
            text = SYNC_STAGE_TEXT.get(progress.stage, "동기화 중…")
            if progress.stage is SyncStage.STAGING and progress.docs_total > 0:
                head = "전체 문서를 다시 받는 중…" if progress.full_resync else "동기화 중…"
                text = f"{head} 문서 {progress.docs_total}개 중 {progress.docs_done}개"
        fraction = progress.fraction
        seq, event = self._note_sync_result(progress)
        return {"available": True, "running": running, "stage": progress.stage.value,
                "fraction": fraction, "text": text, "seq": seq, "epoch": self._sync_epoch, "event": event}

    def _note_sync_result(self, progress: SyncProgress) -> tuple[int, dict[str, Any] | None]:
        """마지막 동기화 결과가 바뀌었으면 seq를 올리고 안내 문구를 만든다(동기화 완료·권한 변경·실패, 6.5절 9단계).

        DeviceSyncAgent는 동기화가 끝날 때마다 결과 객체(SyncSummary, 실패 문구)를 새로 만들어 넣으므로, 마지막으로 본
        객체와 같은 객체인지(is)로 바뀐 것을 안다. 본 객체를 들고 있으므로 id가 다시 쓰일 걱정은 없다.
        두 번 읽는 사이에 성공과 실패가 모두 있었으면 마지막 결과는 실패다(성공은 last_error를 None으로 돌린다).
        그때도 성공에서 바뀐 권한 등급 안내는 함께 보낸다."""
        with self._sync_lock:
            summary, error = progress.last_summary, progress.last_error
            new_summary = summary is not None and summary is not self._seen_summary
            new_error = error is not None and error is not self._seen_error
            if new_summary or new_error:
                self._sync_seq += 1
                level_text = None
                if new_summary and summary.level_changed and summary.previous_applied_level is not None:
                    prev, new = summary.previous_applied_level, summary.applied_level
                    level_text = f"권한 등급이 {prev}에서 {new}{_ro(new)} 바뀌었습니다"
                if new_error:
                    self._sync_event = {"kind": "failed", "text": SYNC_FAILED_TEXT, "level_text": level_text}
                else:
                    self._sync_event = {
                        "kind": "done",
                        "text": (f"동기화를 마쳤습니다 · DB v{summary.db_version} · "
                                 f"추가 {summary.added}건, 삭제 {summary.removed}건"),
                        "level_text": level_text,
                    }
            self._seen_summary, self._seen_error = summary, error
            return self._sync_seq, self._sync_event

    # ------------------------------------------------------------ 오프라인 모드 고정 (I-28)

    def post_offline_lock(self, body: object) -> UiReply:
        """POST /ui/offline-lock. 200 {"offline_locked"}.

        켜기: device_settings.offline_locked=1을 쓴 뒤 monitor.pause()(heartbeat를 멈추고 '연결 끊김'으로 둔다).
        끄기: 0을 쓴 뒤 monitor.start()(heartbeat를 바로 다시 시작한다). 쓰기에 실패하면 모니터는 건드리지 않는다(503).
        start()가 실패하면(이전 확인 스레드가 아직 안 끝남 등) 고정 값을 다시 1로 되돌리고 500을 알린다. 그러면 자물쇠
        표시와 실제 동작(서버와 통신하지 않음)이 어긋나지 않는다.

        처리 중인 질문이 있으면 켜기·끄기 모두 409 QUERY_BUSY로 거절한다(ISS-137). 운용 모드는 질문을 시작할 때 정하므로,
        처리 중에 고정을 켜도 그 질문은 끝날 때까지 서버와 통신하기 때문이다. 바꾸는 동안에는 새 질문도 받지 않는다
        (QueryWorker.hold_idle).
        """
        locked = body.get("locked") if isinstance(body, dict) else None
        if not isinstance(locked, bool):
            return _error(400, "BAD_REQUEST", "locked는 true 또는 false여야 합니다.")
        with self._lock_toggle, self._worker.hold_idle() as idle:
            if not idle:
                return _error(409, "QUERY_BUSY",
                              "질문을 처리하는 중에는 오프라인 모드 고정을 바꿀 수 없습니다. 답변이 끝난 뒤 눌러 주세요.")
            try:
                self._write_locked(locked)
            except (sqlite3.Error, OSError):
                logger.exception("오프라인 모드 고정 값을 저장하지 못했습니다")
                return _error(503, "SETTINGS_WRITE_FAILED", "설정을 저장하지 못했습니다. 다시 눌러 주세요.")
            if locked:
                try:
                    self._monitor.pause()
                except Exception:   # 고정 값은 이미 켜져 질문은 단말기에서 답한다. 고정은 그대로 둔다
                    logger.exception("오프라인 모드를 고정했지만 연결 확인을 멈추지 못했습니다")
                    # 다시 누르면 고정이 풀리므로 '다시 눌러'라고 하지 않는다
                    return _error(500, "MONITOR_PAUSE_FAILED",
                                  "오프라인 모드는 고정했지만 서버 연결 확인을 멈추지 못했습니다. 관리자에게 알려 주세요.",
                                  offline_locked=True)
                return UiReply(200, {"offline_locked": True, "message": "오프라인 모드를 고정했습니다"})
            try:
                self._monitor.start()
            except Exception:
                logger.exception("오프라인 모드 고정을 풀었지만 연결 확인을 다시 시작하지 못했습니다")
                try:
                    self._write_locked(True)
                except (sqlite3.Error, OSError):
                    logger.exception("오프라인 모드 고정 값을 되돌리지 못했습니다")
                return _error(500, "MONITOR_START_FAILED", "서버 연결 확인을 다시 시작하지 못했습니다. 다시 눌러 주세요.")
            return UiReply(200, {"offline_locked": False, "message": "오프라인 모드 고정을 풀었습니다"})

    def _write_locked(self, locked: bool) -> None:
        with self._connect() as conn:
            self._repo.set(conn, "offline_locked", locked)

    # ------------------------------------------------------------ 지금 동기화 (I-29)

    def post_sync(self) -> UiReply:
        """POST /ui/sync. 202 {"accepted": true}. 동기화 워커에 MANUAL을 요청한다(백오프를 무시, D-21).

        워커의 가드(고정·연결·단말기 상태)는 조용히 건너뛰므로, 화면이 까닭을 알릴 수 있게 여기서 먼저 확인한다.
        """
        if self._sync is None:
            return _error(503, "SYNC_UNAVAILABLE", "지금은 동기화를 할 수 없습니다.")
        view = self._presenter.snapshot()
        if view.offline_locked:
            return _error(409, "OFFLINE_LOCKED", "오프라인 모드 고정을 풀면 동기화할 수 있습니다.")
        if view.device_status is not DeviceStatus.ACTIVE:
            return _error(409, "DEVICE_NOT_ACTIVE",
                          "승인 후 동기화할 수 있습니다." if view.device_status is DeviceStatus.PENDING
                          else "사용이 중지된 단말기입니다.")
        if view.token_rejected:     # 연결 끊김 판정 뒤에는 reachable이 거짓이라, 이 검사가 먼저여야 원인이 가려지지 않는다
            return _error(409, "TOKEN_REJECTED", SYNC_TOKEN_REJECTED)
        if not view.reachable:
            return _error(409, "SERVER_UNREACHABLE", "서버에 연결되지 않아 동기화할 수 없습니다.")
        progress = self._sync_progress()
        if progress is not None and progress.stage is not SyncStage.IDLE:
            return _error(409, "SYNC_RUNNING", "이미 동기화 중입니다.")
        try:
            self._sync.request(SyncTrigger.MANUAL)
        except Exception:
            logger.exception("동기화를 요청하지 못했습니다")
            return _error(500, "INTERNAL", "동기화를 시작하지 못했습니다. 다시 눌러 주세요.")
        return UiReply(202, {"accepted": True})

    # ------------------------------------------------------------ 사후 검증 결과 (P-10·P-17, SCR-D05)

    def get_verifications(self) -> UiReply:
        """GET /ui/verifications. 200 {"items": [...], "unread": n | None}.

        순서는 수신함(list_for_review)이 정한 그대로다(확인하지 않은 HIGH 위험 불일치가 맨 위). 확인하지
        않은 알림 대상(MISMATCH·NEW_ANSWER·SERVER_UNCONFIRMED)은 MAX_VERIFICATION_ITEMS와 무관하게 전부 나오고(배지를
        내릴 수 있어야 한다), 그 수를 채우고 남는 자리(최대 MAX_VERIFICATION_ITEMS건 안)만 나머지 판정으로 채운다. 항목 하나를 문구로 바꾸지 못하면 경고를 남기고 그 항목만 뺀다.
        unread는 알림 배지와 같은 값이고, 읽지 못하면 None이다(목록은 그대로 보낸다)."""
        if self._verifications is None:
            return _error(503, "VERIFICATIONS_UNAVAILABLE", VERIFICATIONS_UNAVAILABLE)
        try:
            entries = self._verifications.list_for_review(limit=MAX_VERIFICATION_ITEMS)
        except Exception:
            logger.exception("사후 검증 결과를 읽지 못했습니다")
            return _error(500, "INTERNAL", "사후 검증 결과를 읽지 못했습니다. 잠시 뒤 다시 열어 주세요.")
        items = []
        for entry in entries:
            try:
                items.append(self.verification_item(entry))
            except Exception:
                logger.warning("사후 검증 결과 한 건을 보이지 못했습니다: record_id=%s",
                               getattr(entry, "record_id", None), exc_info=True)
        return UiReply(200, {"items": items, "unread": self._unread()})

    def ack_verification(self, record_id: str) -> UiReply:
        """POST /ui/verifications/{record_id}/ack. 200 {"record_id", "acknowledged": true, "changed", "unread"}.

        acknowledged는 처리 뒤의 상태라 200이면 늘 참이다. changed는 이번 요청으로 바뀌었는지다(이미 확인한 것을
        다시 누르면 거짓). 수신함의 acknowledge()는 '없음'과 '이미 확인함'을 모두 False로 돌려주므로, False이면
        목록에서 record_id를 찾아 없으면 404로 알린다."""
        if self._verifications is None:
            return _error(503, "VERIFICATIONS_UNAVAILABLE", VERIFICATIONS_UNAVAILABLE)
        try:
            changed = bool(self._verifications.acknowledge(record_id))
            found = changed or any(e.record_id == record_id for e in self._verifications.list_for_review())
        except Exception:
            logger.exception("사후 검증 결과를 확인 처리하지 못했습니다: record_id=%s", record_id)
            return _error(500, "INTERNAL", "확인 처리를 하지 못했습니다. 다시 눌러 주세요.")
        if not found:
            return _error(404, "VERIFICATION_NOT_FOUND", "사후 검증 결과를 찾지 못했습니다.")
        return UiReply(200, {"record_id": record_id, "acknowledged": True, "changed": changed,
                             "unread": self._unread()})

    def verification_item(self, entry: InboxEntry) -> dict[str, Any]:
        """수신함 한 건을 화면 본문으로. 오프라인 답변과 서버 답변을 나란히 비교할 수 있게 만든다.

        - 오프라인 답변이 보류였으면 offline_answer는 None이고 offline_abstain_text에 사유 문구가 온다.
        - 숨김(withheld, 서버가 권한 재확인으로 비운 것)이면 server_answer·server_sources를 비우고 withheld_text를 보낸다.
          수신함이 값을 들고 있어도 보내지 않는다.
        - 숨김이 아닌데 서버 답변이 없으면(서버도 보류·서버 미확인) server_note에 그 까닭을 보낸다.
        - 출처는 대화 화면과 같은 문구(label·title·sub)다. 이 화면에는 원문 창이 없어 text는 늘 None이다."""
        verdict = Verdict(entry.verdict)
        withheld = bool(entry.withheld)
        offline_answer = entry.offline_answer if entry.offline_answer else None
        offline_abstain_text = None
        if offline_answer is None:
            label = None
            if entry.offline_abstain_reason:
                try:
                    label = ABSTAIN_REASON_TEXT.get(AbstainReason(entry.offline_abstain_reason))
                except ValueError:
                    label = None
            offline_abstain_text = f"{OFFLINE_ABSTAINED_TEXT} · {label}" if label else f"{OFFLINE_ABSTAINED_TEXT}."
        server_answer = None if withheld else (entry.server_answer or None)
        server_note = None
        if server_answer is None and not withheld:
            server_note = SERVER_ABSTAINED_TEXT.get(verdict, SERVER_ANSWER_MISSING)
        return {
            "record_id": entry.record_id,
            "verdict": verdict.value,
            "verdict_text": VERDICT_TEXT[verdict],
            "notify": bool(entry.notify),
            "acknowledged": bool(entry.acknowledged),
            "question": entry.question,
            "asked_at": _utc(entry.asked_at).isoformat(),
            "asked_at_text": _local_text(_utc(entry.asked_at), self._tz),
            "risk_level": entry.risk_level,
            "high_risk": entry.risk_level == RiskLevel.HIGH.value,
            "offline_answer": offline_answer,
            "offline_abstain_reason": entry.offline_abstain_reason,
            "offline_abstain_text": offline_abstain_text,
            "offline_sources": _source_entries(_refs(entry.offline_sources), lambda _: None),
            "server_answer": server_answer,
            "server_sources": [] if withheld else _source_entries(_refs(entry.server_sources), lambda _: None),
            "server_note": server_note,
            "withheld": withheld,
            "withheld_text": WITHHELD_TEXT if withheld else None,
            "verified_at_text": _local_text(_utc(entry.verified_at), self._tz),
        }


def _utc(at: datetime) -> datetime:
    """수신함 시각은 UTC다. 시간대가 빠진 값이면 UTC로 본다(시스템 시간대로 잘못 읽지 않게)."""
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def _refs(sources: tuple[SourceRef, ...] | list[SourceRef]) -> list[_Ref]:
    return [_Ref(s.no, s.doc_name, s.version, s.page, s.section, s.chunk_id) for s in sources]


def _value_label(doc_name: str, version: str, ref: _Ref | None) -> str:
    base = f"{doc_name} {_version(version)}"
    return f"{base} · p.{ref.page}" if ref is not None else base


# ---------------------------------------------------------------- FastAPI 라우터 (R-05 조립에서 쓴다)

def _require_fastapi() -> None:
    if APIRouter is None:
        raise RuntimeError("FastAPI가 설치되지 않았습니다(deploy/device/requirements.txt)")


def create_ui_router(endpoints: UiEndpoints) -> APIRouter:
    """화면과 /ui API 라우터. 동기 함수라 FastAPI가 스레드 풀에서 부른다(상태 읽기의 DB 대기가 이벤트 루프를 막지 않음).

    이 모듈은 `from __future__ import annotations`를 쓰므로 FastAPI가 아래 함수의 주석(Request·Any·JSONResponse)을
    모듈 전역에서 찾는다. 그래서 FastAPI 이름은 함수 안이 아니라 모듈 맨 위에서 불러온다.

    화면은 Jinja2Templates.TemplateResponse 대신 jinja2로 직접 그린다. TemplateResponse는 Starlette 버전에 따라 인자
    순서가 달라(request가 첫 인자인 새 형식과 context에 request를 넣는 옛 형식), 폐쇄망에 가져간 버전에 따라 깨질 수
    있어서다. url_for는 base.html이 부르는 모양 그대로 request.url_for('static', path=…)로 넘긴다."""
    _require_fastapi()
    import jinja2

    router = APIRouter()
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)

    def reply(r: UiReply) -> JSONResponse:
        return JSONResponse(r.body, status_code=r.status, headers={"Cache-Control": "no-store"})

    def page(request: Request, name: str) -> HTMLResponse:
        def url_for(name: str, **params: Any) -> str:
            return str(request.url_for(name, **params))

        html = env.get_template(name).render(url_for=url_for, autostart=True)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    def chat_page(request: Request) -> HTMLResponse:
        return page(request, "main.html")

    @router.get("/verifications", response_class=HTMLResponse, include_in_schema=False)
    def verifications_page(request: Request) -> HTMLResponse:
        return page(request, "verifications.html")

    @router.post("/ui/query")
    def post_query(body: Any = Body(default=None)) -> JSONResponse:
        return reply(endpoints.post_query(body))

    @router.get("/ui/query/{job_id}")
    def get_query(job_id: str) -> JSONResponse:
        return reply(endpoints.get_query(job_id))

    @router.post("/ui/query/{job_id}/cancel")
    def cancel_query(job_id: str) -> JSONResponse:
        return reply(endpoints.cancel_query(job_id))

    @router.get("/ui/status")
    def get_status() -> JSONResponse:
        return reply(endpoints.get_status())

    @router.post("/ui/offline-lock")
    def post_offline_lock(body: Any = Body(default=None)) -> JSONResponse:
        return reply(endpoints.post_offline_lock(body))

    @router.post("/ui/sync")
    def post_sync() -> JSONResponse:
        return reply(endpoints.post_sync())

    @router.get("/ui/verifications")
    def get_verifications() -> JSONResponse:
        return reply(endpoints.get_verifications())

    @router.post("/ui/verifications/{record_id}/ack")
    def ack_verification(record_id: str) -> JSONResponse:
        return reply(endpoints.ack_verification(record_id))

    return router


def mount_ui(app: FastAPI, endpoints: UiEndpoints) -> None:
    """단말기 앱에 화면 라우터와 정적 파일(/static, name="static")을 붙인다.

    StaticFiles는 APIRouter가 아니라 앱에 마운트해야 url_for('static', ...)가 동작한다(base.html 주석)."""
    _require_fastapi()
    from fastapi.staticfiles import StaticFiles

    app.include_router(create_ui_router(endpoints))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
