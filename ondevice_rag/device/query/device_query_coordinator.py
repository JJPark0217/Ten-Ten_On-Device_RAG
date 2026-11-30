"""질문 처리 조정 DeviceQueryCoordinator (상세설계서 6.3절, 체크리스트 D-17~D-20, FR-06·FR-19·FR-20·FR-25).

질문 한 건을 받아 운용 모드에 따라 서버로 보내거나 단말기에서 처리한다. 질의 워커(2.2절, 1개)가 ask()를
부르고, 화면의 '취소'는 다른 스레드에서 cancel()을 부른다.

    ask(question)
      ├─ 단말기 상태가 ACTIVE가 아니면 DeviceNotActive (저장된 값이 없으면 PENDING으로 본다, ISS-006)
      ├─ 내부망(INTERNAL): _ask_server ─ 제출 후 1초마다 조회, 30초 제한(초기값, 제출 직전부터 잰다)
      │     ├─ 연결 끊김·시간 초과: "서버 연결이 끊겨 단말기에서 답변합니다" 알림 후 같은 질문을 오프라인 처리
      │     │   (서버가 늦은 것이면, 즉 제한 시간이 지났거나 조회가 시간 초과면 서버 작업을 먼저 취소한다)
      │     ├─ 서버가 지금 답할 수 없다는 응답(429·5xx, 조회 중 404): "서버가 지금 답할 수 없어 단말기에서
      │     │   답변합니다" 알림 후 같은 질문을 오프라인 처리. 로그는 WARNING(응답 상태·코드). 조회 중이고 404가
      │     │   아니면 서버 작업을 먼저 취소한다(ISS-147 ⑥, 11-14 결정)
      │     ├─ 서버 작업이 처리 실패(FAILED)로 끝났고 원인이 ERROR·TIMEOUT(Ollama 꺼짐·파이프라인 예외·작업 마감):
      │     │   위와 같은 알림 후 같은 질문을 오프라인 처리(ISS-147 ③). 원인이 ACCESS_LEVEL_LOWERED(권한 등급 하락)이거나
      │     │   없으면(옛 서버)·모르는 값이면 서버의 처리 실패 결과를 그대로 돌려준다. 등급이 낮아진 단말기에는
      │     │   동기화 전의 상위 등급 문서가 남아 있을 수 있어서다
      │     └─ 403 DEVICE_SUSPENDED: 단말기 상태를 SUSPENDED로 저장하고 DeviceNotActive(저장에 실패해도 알린다)
      └─ 오프라인(OFFLINE·OFFLINE_LOCKED): _answer_offline
            읽기 잠금 안에서 검색 범위 계산(등급 applied_level과 범위를 index.current_scope_at_applied_level()이 한 번에
            읽는다, ISS-122. 반영된 등급이 없으면 None) → 문서가 없으면 EmptyLocalIndex → 파이프라인 실행.
            잠금을 푼 뒤 답변·보류를 offline_history에 PENDING으로 기록한다(사후 검증 대상, FR-25).

예외와 결과:
    DeviceNotActive   승인 대기·사용 중지. 화면이 안내 팝업을 띄운다
    EmptyLocalIndex   단말기에 쓸 문서가 없다(첫 동기화 전 포함, ISS-107). '단말기에 문서가 없습니다' 팝업
    QueryCancelled    사용자가 취소했다. 이력은 남기지 않는다
    ServerApiError    서버가 거절했는데 단말기에서 답해도 풀리지 않는 경우(422 등 4xx, 2xx인데 본문을 해석하지
                      못함). 오프라인으로 넘기지 않는다(device/models.py의 예외 구분).
                      429·5xx·조회 중 404, 401 TOKEN_INVALID는 오프라인으로 넘기므로 여기로 올라오지 않는다
                      (토큰이 거절돼도 단말기 문서로 답할 수 있다. 인증 복구는 ConnectionMonitor가 한다)
    처리 실패         status=FAILED(최종 모드 ERROR) 결과를 돌려준다. 경우와 결과의 처리 주체·운용 모드:
                      - 단말기 상태·운용 모드를 읽지 못함(sqlite3.Error): DEVICE·OFFLINE(모드를 정하기 전이라)
                      - 권한 등급·검색 범위를 만들지 못함(sqlite3.Error, 깨진 db_version 등의 ValueError·
                        TypeError, ISS-107): DEVICE·그 질문의 모드
                      - 파이프라인 예외: DEVICE·그 질문의 모드
                      - 서버 작업이 결과 없이 끝남(서버 결함): SERVER·INTERNAL
                      - 서버 작업이 권한 등급 하락으로 실패했거나 원인을 알 수 없음: 서버가 준 결과(SERVER·INTERNAL)
                      DeviceSettingsView·decide_operating_mode는 DB 오류를 그대로 올리고 이 클래스가 다룬다
                      (체크리스트 의존 관계)

제한 시간의 한계:
    조회 한 번은 ServerApiClient의 요청 제한 시간(10초)까지 걸릴 수 있어, 제한 직전에 보낸 조회가 늦으면
    전환이 그만큼 늦어진다. 취소 요청도 같다. 호출마다 제한 시간을 줄 수 있게 되면 남은 시간으로 줄인다.

취소 (D-20):
    cancel()은 취소 플래그를 세운다. 단계 사이(서버 제출 전·조회 대기·조회 직후, 오프라인 전환 전, 검색 범위
    계산 뒤, 파이프라인 실행 전후)에서 확인하고, sLLM 생성 중에는 LlamaCppEngine의 중단 콜백(C-31)이
    cancel_requested()를 토큰마다 확인한다. 조립(D-40)에서 LlamaCppEngine(cancel_requested=
    coordinator.cancel_requested)으로 잇는다. 진행 중인 HTTP 요청·읽기 잠금 대기·자원 스냅샷 대기는 끊지 못하고,
    끝난 뒤에 확인한다. ask()가 시작할 때 플래그를 지우므로, ask()가 불리기 전에 누른 취소는 듣지 않는다.

알아 둘 것:
    - QueryResult.risk_level은 파이프라인이 담는다(ISS-124). 서버 응답 본문(8.2절 result)에는 이 칸이 없어서
      result_from_body로 만든 결과와 전송 실패 결과는 None이다. 이력에는 단말기가 처리한 결과만 남으므로, 이 클래스가
      그 값을 record_offline에 넘겨 offline_history.risk_level에 적는다(파이프라인이 담지 않았으면 NULL). 값이
      RiskLevel로 읽히지 않으면 경고를 남기고 NULL로 적는다(위험도 하나 때문에 이력을 잃지 않게). 질문 원문·시각·당시
      권한 등급도 이 클래스가 넘긴다.
    - 파이프라인이 run()에서 운용 모드를 받지 않는 모양이어도 맞도록, 단말기에서 처리한 결과의 operating_mode·
      processed_by는 이 클래스가 실제 값으로 고친다(받는 파이프라인에는 OPTIONAL_RUN_ARGS로 넘긴다).
    - 403으로 SUSPENDED를 저장할 때 이미 보낸 heartbeat가 있어도, 연결 모니터는 요청을 보내는 사이 저장된
      상태가 바뀌었으면 그 응답으로 덮어쓰지 않는다(ISS-006 ①). 서버가 정말 사용 중지했다면 다음 heartbeat도
      SUSPENDED를 돌려주고, 서버가 ACTIVE로 되돌렸다면 다음 확인이 ACTIVE로 맞춘다.
"""
from __future__ import annotations

import inspect
import logging
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from ondevice_rag.device.models import (
    DeviceNotActive,
    DeviceRejected,
    EmptyLocalIndex,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
    TokenMissing,
)
from ondevice_rag.device.query.query_progress import STAGE_SUBMIT, QueryProgress
from ondevice_rag.device.query.query_summary_log import QuerySummaryLog
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.remote.server_api_client import TIMEOUT_DEFAULT
from ondevice_rag.device.sync.index_lock import IndexLock, IndexLockCancelled
from ondevice_rag.ragcore.domain.api_schemas import (
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitResponse,
)
from ondevice_rag.ragcore.domain.enums import (
    DeviceStatus,
    ErrorCode,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobFailReason,
    QueryJobStatus,
    QueryStatus,
    RiskLevel,
)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import AbstainNotice, QueryResult, ResourceSnapshot, SearchScope

logger = logging.getLogger(__name__)

SWITCH_NOTICE = "서버 연결이 끊겨 단말기에서 답변합니다"
SERVER_UNAVAILABLE_NOTICE = "서버가 지금 답할 수 없어 단말기에서 답변합니다"
TOKEN_REJECTED_NOTICE = "서버 인증이 풀려 단말기에서 답변합니다"
TOKEN_MISSING_NOTICE = "서버 인증 전이라 단말기에서 답변합니다"   # 단말기에 토큰이 아직 없음(ISS-154 ④)
SERVER_TIMEOUT_S = 30.0     # device.server_timeout_s 초기값 (6.3절)
POLL_INTERVAL_S = 1.0       # 서버 작업 조회 주기 (5.6절)
POLL_TIMEOUT_MIN_S = 1.0    # 조회 한 번의 제한 시간 하한. 남은 마감 시간이 이보다 짧아도 이만큼은 기다린다(ISS-127)
CANCEL_TIMEOUT_S = 3.0      # 서버 작업 취소 요청의 제한 시간. 취소·마감 경로가 오래 막히지 않게 짧게 둔다(ISS-121 ③)
INDEX_LOCK_WAIT_S = 60.0    # 읽기 잠금을 기다리는 상한. 기다리는 대상은 쓰기 잠금을 쥔 정리·전체 삭제이며 실측 전의 안전장치다(ISS-108)
INDEX_BUSY_NOTICE = "동기화 정리 중이라 지금은 처리하지 못했습니다. 잠시 뒤 다시 질문해 주세요"
_FIRST_STAGE = "analyze"    # 오프라인 처리의 첫 단계 키(파이프라인이 다음 단계를 알린다)


def server_cannot_answer(error: ServerApiError, *, polling: bool) -> bool:
    """서버에는 닿았지만 지금 이 질문에 답할 수 없다는 응답인지(ISS-147 ⑥). 참이면 단말기에서 처리한다.

    429(서버가 받을 수 없음), 500~599(서버 쪽 문제, 503 미조립·종료 중 포함), 결과 조회 중 404(서버 재시작으로
    작업이 사라짐), 401 TOKEN_INVALID(관리자 토큰 재설정으로 서버가 토큰을 거절함. ConnectionMonitor가 heartbeat로
    곧 알아채지만 그 전에 들어온 질문·처리 중이던 질문도 단말기 문서로 답한다. is_token_rejected로 구분해 안내한다).
    403 DEVICE_SUSPENDED, code가 없는 401(프록시 등 원인을 모름)·422 등 그 밖의 4xx, 2xx 본문 해석 실패는 단말기에서
    답해도 풀리지 않거나 드러나야 할 결함이라 거짓이다.
    """
    if isinstance(error, DeviceRejected):
        return False
    status = error.status
    if not isinstance(status, int) or isinstance(status, bool):
        return False
    return status == 429 or 500 <= status <= 599 or (polling and status == 404) or is_token_rejected(error)


def is_token_rejected(error: ServerApiError) -> bool:
    """서버가 단말기 토큰을 거절했는지(401 TOKEN_INVALID). 토큰이 없어 서버에 보내지 않은 경우(TokenMissing)도 같은 값이다.
    둘의 안내는 ask()가 TokenMissing으로 가른다(ISS-154 ④).
    code가 없는 401은 원인을 알 수 없어 거짓이다(device_sync_agent의 _is_token_invalid와 같은 기준)."""
    return not isinstance(error, DeviceRejected) and error.status == 401 and error.code is ErrorCode.TOKEN_INVALID


# QueryPipeline.run이 받으면 넘기는 선택 키워드 인자(ISS-011, ISS-125). 받지 않으면 넘기지 않는다.
#   operating_mode·switched_to_offline·asked_at  처리 로그(C-24, 4.10절)에 남길 운용 모드·전환 여부·질문 시각.
#       처리 중 오프라인으로 전환한 질문은 이 값으로 단말기 로그에 전체 형식·switched_to_offline=true로 남는다(D-39)
#   on_stage          단계 키를 받을 때마다 진행 표시를 바꾼다(D-38)
#   cancel_requested  단계 사이에서 취소를 확인한다(D-20). 생성 중 중단은 엔진의 중단 콜백(C-31)이 맡는다
#   device_id         처리 로그의 device_id(ISS-162). 생성자에 device_id 제공 함수를 준 경우에만 넘긴다
OPTIONAL_RUN_ARGS = ("operating_mode", "switched_to_offline", "asked_at", "on_stage", "cancel_requested", "device_id")


def supported_run_args(run: Callable[..., object]) -> frozenset[str]:
    """run이 받는 선택 키워드 인자. **kwargs면 모두(이름 자리에 이미 있는 것 제외), 서명을 읽지 못하면 하나도 넘기지
    않는다. 앞의 위치 인자 세 자리(question, scope, resource)에 놓인 이름은 위치로 이미 채워지므로 넘기지 않는다."""
    try:
        params = inspect.signature(run).parameters
    except (TypeError, ValueError):
        return frozenset()
    positional = [p.name for p in params.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    taken = set(positional[:3])
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return frozenset(name for name in OPTIONAL_RUN_ARGS if name not in taken)
    keyword_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return frozenset(name for name in OPTIONAL_RUN_ARGS
                     if name in params and params[name].kind in keyword_kinds and name not in taken)


class ServerCannotAnswer(Exception):
    """서버가 지금 답할 수 없다는 응답을 보냈다(server_cannot_answer). ask()가 같은 질문을 단말기에서 처리한다."""

    def __init__(self, error: ServerApiError, where: str) -> None:
        super().__init__(f"{where}: {error}")
        self.error = error
        self.where = where


# 서버 작업이 이 원인으로 실패하면 같은 질문을 단말기에서 처리한다(ISS-147 ③). 권한 등급 하락(ACCESS_LEVEL_LOWERED)과
# 원인이 없거나(옛 서버) 모르는 값은 넣지 않는다. 등급이 낮아진 단말기가 동기화 전의 상위 등급 문서로 답하지 않게 하려는 것이다
FALLBACK_FAIL_REASONS = frozenset({QueryJobFailReason.ERROR.value, QueryJobFailReason.TIMEOUT.value})


class ServerJobFailed(Exception):
    """서버 작업이 처리 실패로 끝났고 그 원인이 FALLBACK_FAIL_REASONS다. ask()가 같은 질문을 단말기에서 처리한다."""

    def __init__(self, job_id: str, reason: str) -> None:
        super().__init__(f"서버 작업 {job_id}가 처리 실패로 끝났습니다(원인 {reason})")
        self.job_id = job_id
        self.reason = reason


class QueryCancelled(Exception):
    """사용자가 답변 로딩 말풍선의 '취소'를 눌러 질문 처리를 멈췄다 (D-20)."""


# ---------------------------------------------------------------- 받는 객체의 모양

class _Settings(Protocol):          # DeviceSettingsView
    device_status: DeviceStatus | None

    @property
    def db_version(self) -> int | None: ...


class _Runtime(Protocol):           # AdaptiveRuntimeController
    def decide_operating_mode(self) -> OperatingMode: ...

    def current_resource(self) -> ResourceSnapshot | None: ...


class _Server(Protocol):            # ServerApiClient
    def submit_query(self, question: str, client_query_id: str) -> QuerySubmitResponse: ...

    def poll_query(self, job_id: str, *, timeout: float | None = None) -> QueryJobResponse: ...

    def cancel_query(self, job_id: str, *, timeout: float | None = None) -> None: ...


class _Index(Protocol):             # LocalIndexSwitcher
    index_lock: IndexLock

    def current_scope_at_applied_level(self) -> SearchScope | None: ...


class _Pipeline(Protocol):          # QueryPipeline
    def run(self, question: str, scope: SearchScope, resource: ResourceSnapshot | None) -> QueryResult: ...


# ---------------------------------------------------------------- 서버 결과 변환

def result_from_body(body: QueryResultBody) -> QueryResult:
    """서버 질의 결과(QueryResultBody)를 QueryResult로 바꾼다(QueryResultBody.from_domain의 반대).

    서버는 보류 안내의 근거 chunk 본문을 보내지 않고 출처(SourceRef)만 보낸다. AbstainNotice.evidence는
    RetrievedChunk(본문 포함)라서 비워 두고, 보류일 때 그 출처를 sources에 담는다. sources가 이미 있으면
    sources를 그대로 두고 근거 출처는 버린다. 화면(SCR-D04)이 근거 원문을 보이려면 chunk_id로 단말기
    색인에서 찾아야 한다.
    """
    abstain = None
    sources = tuple(body.sources)
    if body.abstain is not None:
        a = body.abstain
        abstain = AbstainNotice(
            reason=a.reason,
            message=a.message,
            next_action=a.next_action,
            equipment_candidates=tuple(a.equipment_candidates),
            conflicts=tuple(a.conflicts),
        )
        if not sources:
            sources = tuple(a.evidence)
    return QueryResult(
        query_id=body.query_id,
        status=body.status,
        processing_mode=body.processing_mode,
        processed_by=body.processed_by,
        operating_mode=body.operating_mode,
        db_version=body.db_version,
        answer=body.answer,
        sources=sources,
        abstain=abstain,
        answer_check=body.answer_check,
    )


def _history_risk_level(result: QueryResult) -> RiskLevel | None:
    """이력에 적을 위험도(ISS-124). 결과의 risk_level을 RiskLevel로 읽고, 없으면 None.

    문자열 값('HIGH')도 RiskLevel로 바꾼다. 읽을 수 없는 값이면 경고를 남기고 None이다. record_offline은
    RiskLevel이 아니면 TypeError를 내는데, 그러면 위험도 하나 때문에 이력 한 건을 통째로 잃기 때문이다."""
    value = getattr(result, "risk_level", None)
    if value is None or isinstance(value, RiskLevel):
        return value
    try:
        return RiskLevel(value)
    except (ValueError, TypeError):
        logger.warning("위험도 값 %r를 읽을 수 없어 이력에는 비워 둡니다: query_id=%s", value, result.query_id)
        return None


class DeviceQueryCoordinator:
    """질문 접수, 내부망 전송·제한 시간 감시, 오프라인 전환, 로컬 파이프라인 실행, 오프라인 이력 기록.

    connect  DB 연결을 여는 함수(`with connect() as conn:`, 정상 종료면 commit). 오프라인 이력 기록에 쓴다.
    now      질문 시각(시간대가 있는 datetime). clock은 제한 시간 계산용 단조 시계(time.monotonic).
    """

    def __init__(
        self,
        *,
        settings: _Settings,
        runtime: _Runtime,
        server: _Server,
        index: _Index,
        pipeline: _Pipeline,
        history: OfflineHistoryRepository,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        progress: QueryProgress | None = None,
        server_timeout_s: float = SERVER_TIMEOUT_S,
        poll_interval_s: float = POLL_INTERVAL_S,
        index_lock_wait_s: float = INDEX_LOCK_WAIT_S,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        summary_log: QuerySummaryLog | None = None,
        device_id: Callable[[], str | None] | None = None,
    ) -> None:
        # nan은 비교가 모두 False라 `<= 0` 검사를 지나 영원히 조회하게 되므로, 유한한 양수인지 묻는다
        if not (0 < server_timeout_s < math.inf and 0 < poll_interval_s < math.inf):
            raise ValueError("server_timeout_s와 poll_interval_s는 0보다 큰 유한한 값이어야 합니다")
        if not 0 < index_lock_wait_s < math.inf:
            raise ValueError("index_lock_wait_s는 0보다 큰 유한한 값이어야 합니다")
        self.settings = settings
        self.runtime = runtime
        self.server = server
        self.index = index
        self.pipeline = pipeline
        self.history = history
        self._connect = connect
        self.progress = progress if progress is not None else QueryProgress()
        self.server_timeout_s = server_timeout_s
        self.poll_interval_s = poll_interval_s
        self.index_lock_wait_s = index_lock_wait_s
        self._clock = clock
        self._now = now
        self.summary_log = summary_log           # 내부망 질의 요약 로그(D-39). None이면 남기지 않는다
        self._device_id = device_id              # 처리 로그의 device_id(ISS-162). 신원 저장소의 값을 그때그때 읽는다
        self._cancel = threading.Event()
        self._busy = threading.Lock()
        self._run_args = supported_run_args(pipeline.run)
        if device_id is None:
            self._run_args -= {"device_id"}
        missing = [name for name in OPTIONAL_RUN_ARGS if name not in self._run_args and
                   (name != "device_id" or device_id is not None)]
        if missing:
            logger.info("질의 파이프라인의 run이 %s를 받지 않아 넘기지 않습니다(ISS-125)", ", ".join(missing))

    # ------------------------------------------------------------ 공개 API

    def ask(self, question: str) -> QueryResult:
        """질문 한 건을 처리한다(D-17). 질의 워커 하나에서만 부르며, 처리 중에 다시 부르면 RuntimeError."""
        if not isinstance(question, str) or not question.strip():
            raise ValueError("빈 질문은 처리하지 않습니다")
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("이미 처리 중인 질문이 있습니다")
        try:
            self._cancel.clear()
            self.progress.reset()
            try:
                status = self.settings.device_status
                if status is not DeviceStatus.ACTIVE:      # 마지막으로 확인한 상태(연결이 끊겨도 유지)
                    raise DeviceNotActive(status if status is not None else DeviceStatus.PENDING)
                asked_at = self._now()
                mode = self.runtime.decide_operating_mode()
            except sqlite3.Error:
                logger.exception("단말기 상태·운용 모드를 읽지 못했습니다")
                return self._failed(None, ProcessedBy.DEVICE, OperatingMode.OFFLINE)
            if mode is OperatingMode.INTERNAL:
                try:
                    return self._ask_server(question)
                except (ServerUnreachable, ServerTimeout) as e:
                    self._raise_if_cancelled()             # 요청 중에 취소했으면 전환하지 않는다
                    logger.info("서버 질의를 단말기 처리로 전환합니다: %s", e)
                    self.progress.notify(SWITCH_NOTICE)
                    return self._answer_offline(question, asked_at, True, OperatingMode.OFFLINE)
                except ServerCannotAnswer as e:            # 서버는 닿지만 지금 답할 수 없음(429·5xx·조회 중 404)
                    self._raise_if_cancelled()
                    if isinstance(e.error, TokenMissing):  # 서버의 거절이 아니라 단말기에 토큰이 아직 없음(ISS-154 ④)
                        logger.warning("단말기에 서버 토큰이 없어 단말기 처리로 전환합니다: %s", e)
                        self.progress.notify(TOKEN_MISSING_NOTICE)
                    elif is_token_rejected(e.error):
                        logger.warning("서버가 단말기 토큰을 거절해(401 TOKEN_INVALID) 단말기 처리로 전환합니다: %s", e)
                        self.progress.notify(TOKEN_REJECTED_NOTICE)
                    else:
                        logger.warning("서버가 질문에 답할 수 없어 단말기 처리로 전환합니다: %s", e)
                        self.progress.notify(SERVER_UNAVAILABLE_NOTICE)
                    return self._answer_offline(question, asked_at, True, OperatingMode.OFFLINE)
                except ServerJobFailed as e:               # 서버 작업이 처리 실패(ERROR·TIMEOUT)로 끝남(ISS-147 ③)
                    self._raise_if_cancelled()
                    logger.warning("서버가 질문을 처리하지 못해 단말기 처리로 전환합니다: %s", e)
                    self.progress.notify(SERVER_UNAVAILABLE_NOTICE)
                    return self._answer_offline(question, asked_at, True, OperatingMode.OFFLINE)
                except DeviceRejected:                     # 403 DEVICE_SUSPENDED: 질문 사이에 사용 중지됨
                    self._save_suspended()
                    raise DeviceNotActive(DeviceStatus.SUSPENDED) from None
            return self._answer_offline(question, asked_at, False, mode)
        finally:
            self._busy.release()

    def cancel(self) -> None:
        """처리 중인 질문을 취소한다(D-20). 처리 중이 아니면 아무 일도 없다(다음 ask가 플래그를 지운다)."""
        self._cancel.set()

    def cancel_requested(self) -> bool:
        """취소가 요청됐는지. LlamaCppEngine의 중단 콜백(C-31)으로 넘긴다."""
        return self._cancel.is_set()

    # ------------------------------------------------------------ 내부망 (D-18)

    def _ask_server(self, question: str) -> QueryResult:
        """제출 후 poll_interval_s마다 조회한다. server_timeout_s가 지나면 서버 작업을 취소하고 ServerTimeout.

        제한 시간은 제출 직전부터 잰다(제출 응답이 늦은 시간도 사용자가 기다린 시간이다). 조회가 시간 초과
        (ServerTimeout)면 서버는 닿지만 느린 것이므로(5.6절 GPU 과부하) 작업을 취소한 뒤 그대로 올린다.
        서버가 지금 답할 수 없다는 응답이면 ServerCannotAnswer로 바꿔 올린다. 조회 중이고 404가 아니면 작업이
        서버에 남아 있을 수 있으므로 먼저 취소한다. 작업이 처리 실패로 끝났고 원인이 FALLBACK_FAIL_REASONS(ERROR·TIMEOUT)면
        ServerJobFailed를 올린다(ISS-147 ③). 그 밖의 처리 실패(권한 등급 하락, 원인 없음·모르는 원인)는 서버 결과를 그대로
        돌려준다.
        """
        self._raise_if_cancelled()
        self.progress.set_stage(STAGE_SUBMIT)
        started = self._clock()                               # 요약 로그의 통신 포함 전체 시간(D-39)도 여기서 잰다
        deadline = started + self.server_timeout_s
        try:
            job_id = self.server.submit_query(question, uuid.uuid4().hex).job_id
        except ServerApiError as e:
            if server_cannot_answer(e, polling=False):
                raise ServerCannotAnswer(e, "제출") from e
            raise
        remaining = self.server_timeout_s                     # 직전 조회 뒤 잰 남은 시간(첫 조회는 제출 시간을 빼지 않은 값)
        while True:
            if self._cancel.is_set():
                self._cancel_server_job(job_id)
                raise QueryCancelled()
            try:
                # 남은 마감 시간에 맞춰 조회 제한을 줄인다(마감 직전의 늦은 조회가 마감을 크게 넘기지 않게, ISS-127).
                # remaining은 직전 조회 직후에 잰 값이라 조회 주기(1초)만큼 낡았을 수 있다
                poll_timeout = min(TIMEOUT_DEFAULT, max(remaining, POLL_TIMEOUT_MIN_S))
                reply = self.server.poll_query(job_id, timeout=poll_timeout)
            except ServerTimeout:
                self._cancel_server_job(job_id)
                raise
            except ServerApiError as e:
                if not server_cannot_answer(e, polling=True):
                    raise
                # 404면 작업이 이미 없다. 토큰이 거절됐거나 없으면 같은 토큰으로 보내는 취소도 401이라 보내지 않는다
                # (서버 작업은 작업 마감으로 스스로 끝난다, ISS-154 ③)
                if e.status != 404 and not is_token_rejected(e):
                    self._cancel_server_job(job_id)
                raise ServerCannotAnswer(e, "조회") from e
            self.progress.set_stage(reply.stage)
            if reply.status is not QueryJobStatus.RUNNING:
                self._raise_if_cancelled()                    # 조회하는 동안 취소했으면 결과를 버린다
                if (reply.status is QueryJobStatus.FAILED and reply.result is not None
                        and reply.fail_reason in FALLBACK_FAIL_REASONS):
                    raise ServerJobFailed(job_id, reply.fail_reason)   # 끝난 작업이라 취소할 것이 없다(ISS-147 ③)
                result = self._server_result(reply, job_id)
                # 요약 줄(D-39)은 서버가 처리를 마친 DONE만 남긴다. FAILED는 서버 작업판이 새 query_id로 만든
                # 실패(예외·마감·등급 하락)일 수 있어 서버 처리 로그와 짝이 맞지 않는다
                if self.summary_log is not None and reply.status is QueryJobStatus.DONE and reply.result is not None:
                    self.summary_log.write(result.query_id, OperatingMode.INTERNAL.value,
                                           (self._clock() - started) * 1000)
                return result
            remaining = deadline - self._clock()
            if remaining <= 0:
                self._cancel_server_job(job_id)
                raise ServerTimeout(f"서버가 {self.server_timeout_s:g}초 안에 답하지 않았습니다")
            self._cancel.wait(min(self.poll_interval_s, remaining))   # 취소되면 바로 깨어난다

    def _server_result(self, reply: QueryJobResponse, job_id: str) -> QueryResult:
        if reply.result is not None:
            return result_from_body(reply.result)
        # 끝났다는데 결과가 없다(서버 쪽 결함). 오프라인으로 넘기지 않고 처리 실패로 알린다
        logger.error("서버 작업 %s가 %s인데 결과가 없습니다", job_id, reply.status)
        return self._failed(job_id, ProcessedBy.SERVER, OperatingMode.INTERNAL)

    def _cancel_server_job(self, job_id: str) -> None:
        """서버 작업 취소는 최선을 다할 뿐이다. 실패해도 단말기 처리를 막지 않는다."""
        try:
            self.server.cancel_query(job_id, timeout=CANCEL_TIMEOUT_S)
        except Exception as e:   # 연결 끊김·시간 초과·서버 오류 모두 기록만 한다
            logger.warning("서버 작업 %s를 취소하지 못했습니다: %s", job_id, e)

    def _save_suspended(self) -> None:
        """403을 받았을 때 SUSPENDED를 저장한다. 저장에 실패해도(DB 잠김 등) 사용자에게는 사용 중지를 알린다.
        다음 연결 확인(heartbeat)이 서버의 상태를 다시 저장한다."""
        try:
            self.settings.device_status = DeviceStatus.SUSPENDED
        except Exception:
            logger.exception("단말기 상태를 SUSPENDED로 저장하지 못했습니다")

    # ------------------------------------------------------------ 오프라인 (D-19)

    def _answer_offline(
        self, question: str, asked_at: datetime, switched_to_offline: bool, mode: OperatingMode
    ) -> QueryResult:
        self._raise_if_cancelled()
        self.progress.set_stage(_FIRST_STAGE)
        resource = self._resource()
        # 검색 범위 계산부터 답변까지 동기화 정리와 겹치지 않게 읽기 잠금을 잡는다. 정리가 멈춰도 끝없이 기다리지
        # 않고(시간 초과), 기다리는 중의 취소도 듣는다(ISS-108). 잠금을 얻는 부분만 예외를 가른다
        lock_stack = ExitStack()
        try:
            lock_stack.enter_context(
                self.index.index_lock.reading(timeout=self.index_lock_wait_s, cancel=self._cancel))
        except IndexLockCancelled:
            raise QueryCancelled() from None
        except TimeoutError:
            logger.error("인덱스 읽기 잠금을 %g초 안에 얻지 못해 질문을 처리하지 못했습니다(정리·전체 삭제가 끝나지 않음)",
                         self.index_lock_wait_s)
            self.progress.notify(INDEX_BUSY_NOTICE)
            return self._failed(None, ProcessedBy.DEVICE, mode)
        with lock_stack:
            try:
                scope = self.index.current_scope_at_applied_level()   # 등급과 범위를 한 번에 읽는다(ISS-122)
                if scope is None:                             # 반영된 등급이 없다: 첫 동기화 전(ISS-107)
                    raise EmptyLocalIndex()
            except (ValueError, TypeError, sqlite3.Error):
                logger.exception("단말기 검색 범위를 만들지 못했습니다")
                return self._failed(None, ProcessedBy.DEVICE, mode)
            if not scope.doc_ids:
                raise EmptyLocalIndex()
            self._raise_if_cancelled()
            try:
                result = self.pipeline.run(question, scope, resource,
                                           **self._run_kwargs(mode, switched_to_offline, asked_at))
            except GenerationCancelled:
                raise QueryCancelled() from None
            except Exception:
                logger.exception("단말기 질의 처리 중 오류가 났습니다")
                result = self._failed(None, ProcessedBy.DEVICE, mode, scope.db_version)
        if self._cancel.is_set():                             # 파이프라인이 취소를 처리 실패로 바꿔 돌려준 경우
            raise QueryCancelled()
        result = replace(result, processed_by=ProcessedBy.DEVICE, operating_mode=mode)
        if result.status in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED):
            self._record(result, switched_to_offline, question, asked_at, scope.access_level)
        return result

    def _run_kwargs(self, mode: OperatingMode, switched_to_offline: bool, asked_at: datetime) -> dict[str, object]:
        """run이 받는 선택 인자만 고른다. 전환한 질문은 결과와 같게 OFFLINE·switched_to_offline=True다."""
        values: dict[str, object] = {
            "operating_mode": mode, "switched_to_offline": switched_to_offline, "asked_at": asked_at,
            "on_stage": self._on_stage, "cancel_requested": self.cancel_requested,
        }
        if "device_id" in self._run_args:
            values["device_id"] = self._current_device_id()
        return {name: value for name, value in values.items() if name in self._run_args}

    def _current_device_id(self) -> str | None:
        """신원 저장소의 device_id. 읽지 못하면 None(로그에 null로 남을 뿐 질문 처리는 막지 않는다)."""
        try:
            value = self._device_id() if self._device_id is not None else None
        except Exception:
            logger.debug("device_id를 읽지 못해 처리 로그에 null로 남깁니다", exc_info=True)
            return None
        return value if isinstance(value, str) and value else None

    def _on_stage(self, stage: object) -> None:
        """파이프라인이 알린 단계 키로 진행 표시를 바꾼다. 진행 표시가 실패해도 질문 처리는 막지 않는다."""
        try:
            self.progress.set_stage(stage)  # type: ignore[arg-type]
        except Exception:
            logger.debug("진행 단계를 바꾸지 못했습니다: %r", stage, exc_info=True)

    def _resource(self) -> ResourceSnapshot | None:
        """질문 처리를 시작할 때의 자원 스냅샷(6.2절). 읽기 잠금 밖에서 부른다(최대 2초 기다릴 수 있어서,
        잠금 안에서 기다리면 그동안 색인 교체가 막힌다). 스냅샷이 낡았으면(ARC가 None을 준다, ISS-005) 또는 없으면
        (ResourceMonitor.start() 전 등) None을
        넘기고, 파이프라인은 None이면 자원 상태를 모르는 것으로 처리 모드를 정한다."""
        try:
            return self.runtime.current_resource()
        except Exception:
            logger.warning("자원 스냅샷을 얻지 못해 스냅샷 없이 처리합니다", exc_info=True)
            return None

    def _record(
        self, result: QueryResult, switched: bool, question: str, asked_at: datetime, access_level: int
    ) -> None:
        """오프라인 이력을 남긴다. 실패해도 사용자에게 답은 보여 줘야 하므로 기록만 하고 넘어간다.
        위험도는 파이프라인이 결과에 담은 값을 넘긴다(ISS-124). 단말기 사후 검증 수신함(P-10)이 HIGH 위험 불일치를
        먼저 보이는 정렬에 쓰고, 이력 업로드에도 실린다."""
        try:
            with self._connect() as conn:
                self.history.record_offline(
                    conn, result, switched,
                    question=question, asked_at=asked_at, access_level_at_query=access_level,
                    risk_level=_history_risk_level(result),
                )
        except Exception:
            logger.exception("오프라인 이력을 남기지 못했습니다: query_id=%s", result.query_id)

    # ------------------------------------------------------------ 공통

    def _raise_if_cancelled(self) -> None:
        if self._cancel.is_set():
            raise QueryCancelled()

    def _failed(
        self, query_id: str | None, by: ProcessedBy, mode: OperatingMode, db_version: int | None = None
    ) -> QueryResult:
        """처리 실패 결과(status=FAILED, 최종 모드 ERROR)."""
        if db_version is None:
            try:
                db_version = self.settings.db_version
            except Exception:                                 # 설정을 읽지 못해도 실패 결과는 돌려준다
                db_version = None
        return QueryResult(
            query_id=query_id or f"dev-{uuid.uuid4().hex}",
            status=QueryStatus.FAILED,
            processing_mode=FinalProcessingMode.ERROR,
            processed_by=by,
            operating_mode=mode,
            db_version=db_version if db_version is not None else 0,
        )
