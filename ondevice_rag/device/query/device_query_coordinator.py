"""질문 처리 조정 DeviceQueryCoordinator (상세설계서 6.3절, 체크리스트 D-17~D-20, FR-06·FR-19·FR-20·FR-25).

질문 한 건을 받아 운용 모드에 따라 서버로 보내거나 단말기에서 처리한다. 질의 워커(2.2절, 1개)가 ask()를
부르고, 화면의 '취소'는 다른 스레드에서 cancel()을 부른다.

    ask(question)
      ├─ 단말기 상태가 ACTIVE가 아니면 DeviceNotActive (저장된 값이 없으면 PENDING으로 본다, ISS-006)
      ├─ 내부망(INTERNAL): _ask_server ─ 제출 후 1초마다 조회, 30초 제한(초기값)
      │     ├─ 연결 끊김·시간 초과: "서버 연결이 끊겨 단말기에서 답변합니다" 알림 후 같은 질문을 오프라인 처리
      │     │   (시간 초과면 서버 작업을 먼저 취소한다)
      │     └─ 403 DEVICE_SUSPENDED: 단말기 상태를 SUSPENDED로 저장하고 DeviceNotActive
      └─ 오프라인(OFFLINE·OFFLINE_LOCKED): _answer_offline
            읽기 잠금 안에서 검색 범위 계산 → 문서가 없으면 EmptyLocalIndex → 파이프라인 실행.
            잠금을 푼 뒤 답변·보류를 offline_history에 PENDING으로 기록한다(사후 검증 대상, FR-25).

예외와 결과:
    DeviceNotActive   승인 대기·사용 중지. 화면이 안내 팝업을 띄운다
    EmptyLocalIndex   단말기에 쓸 문서가 없다(첫 동기화 전 포함, ISS-107). '단말기에 문서가 없습니다' 팝업
    QueryCancelled    사용자가 취소했다. 이력은 남기지 않는다
    ServerApiError    서버가 거절했다(5xx 등). 오프라인으로 넘기지 않는다(device/models.py의 예외 구분)
    처리 실패         검색 범위 계산·파이프라인이 실패하면 status=FAILED(최종 모드 ERROR) 결과를 돌려준다

취소 (D-20):
    cancel()은 취소 플래그를 세운다. 단계 사이(서버 조회 대기, 검색 범위 계산 뒤, 파이프라인 실행 전)에서
    확인하고, sLLM 생성 중에는 LlamaCppEngine의 중단 콜백(C-31)이 cancel_requested()를 토큰마다 확인한다.
    조립(D-40)에서 LlamaCppEngine(cancel_requested=coordinator.cancel_requested)으로 잇는다.

알아 둘 것:
    - QueryResult에는 위험도가 없어서 offline_history.risk_level은 지금 NULL로 남는다(파이프라인이 결과에 담게
      되면 넘긴다). 질문 원문·시각·당시 권한 등급은 이 클래스가 넘긴다.
    - 파이프라인(QueryPipeline)은 운용 모드를 모르므로, 단말기에서 처리한 결과의 operating_mode·processed_by는
      이 클래스가 실제 값으로 고친다.
    - 403으로 SUSPENDED를 저장한 직후 연결 모니터가 heartbeat 응답으로 상태를 다시 쓸 수 있다(최대 한 주기,
      ISS-006 ①). 서버가 정말 사용 중지했다면 heartbeat도 SUSPENDED를 돌려준다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from ondevice_rag.device.models import (
    DeviceNotActive,
    DeviceRejected,
    EmptyLocalIndex,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.device.query.query_progress import STAGE_SUBMIT, QueryProgress
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.ragcore.domain.api_schemas import (
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitResponse,
)
from ondevice_rag.ragcore.domain.enums import (
    DeviceStatus,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import AbstainNotice, QueryResult, ResourceSnapshot, SearchScope

logger = logging.getLogger(__name__)

SWITCH_NOTICE = "서버 연결이 끊겨 단말기에서 답변합니다"
SERVER_TIMEOUT_S = 30.0     # device.server_timeout_s 초기값 (6.3절)
POLL_INTERVAL_S = 1.0       # 서버 작업 조회 주기 (5.6절)
_FIRST_STAGE = "analyze"    # 오프라인 처리의 첫 단계 키(파이프라인이 다음 단계를 알린다)


class QueryCancelled(Exception):
    """사용자가 답변 로딩 말풍선의 '취소'를 눌러 질문 처리를 멈췄다 (D-20)."""


# ---------------------------------------------------------------- 받는 객체의 모양

class _Settings(Protocol):          # DeviceSettingsView
    device_status: DeviceStatus | None

    @property
    def applied_level(self) -> int | None: ...

    @property
    def db_version(self) -> int | None: ...


class _Runtime(Protocol):           # AdaptiveRuntimeController
    def decide_operating_mode(self) -> OperatingMode: ...

    def current_resource(self) -> ResourceSnapshot: ...


class _Server(Protocol):            # ServerApiClient
    def submit_query(self, question: str, client_query_id: str) -> QuerySubmitResponse: ...

    def poll_query(self, job_id: str) -> QueryJobResponse: ...

    def cancel_query(self, job_id: str) -> None: ...


class _Index(Protocol):             # LocalIndexSwitcher
    index_lock: IndexLock

    def current_scope(self, access_level: int) -> SearchScope: ...


class _Pipeline(Protocol):          # QueryPipeline
    def run(self, question: str, scope: SearchScope, resource: ResourceSnapshot | None) -> QueryResult: ...


# ---------------------------------------------------------------- 서버 결과 변환

def result_from_body(body: QueryResultBody) -> QueryResult:
    """서버 질의 결과(QueryResultBody)를 QueryResult로 바꾼다(QueryResultBody.from_domain의 반대).

    서버는 보류 안내의 근거 chunk 본문을 보내지 않고 출처(SourceRef)만 보낸다. AbstainNotice.evidence는
    RetrievedChunk(본문 포함)라서 비워 두고, 보류일 때 그 출처를 sources에 담는다.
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
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        if server_timeout_s <= 0 or poll_interval_s <= 0:
            raise ValueError("server_timeout_s와 poll_interval_s는 0보다 커야 합니다")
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
        self._clock = clock
        self._now = now
        self._cancel = threading.Event()
        self._busy = threading.Lock()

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
            status = self.settings.device_status
            if status is not DeviceStatus.ACTIVE:          # 마지막으로 확인한 상태(연결이 끊겨도 유지)
                raise DeviceNotActive(status if status is not None else DeviceStatus.PENDING)
            asked_at = self._now()
            mode = self.runtime.decide_operating_mode()
            if mode is OperatingMode.INTERNAL:
                try:
                    return self._ask_server(question)
                except (ServerUnreachable, ServerTimeout) as e:
                    logger.info("서버 질의를 단말기 처리로 전환합니다: %s", e)
                    self.progress.notify(SWITCH_NOTICE)
                    return self._answer_offline(question, asked_at, True, OperatingMode.OFFLINE)
                except DeviceRejected:                     # 403 DEVICE_SUSPENDED: 질문 사이에 사용 중지됨
                    self.settings.device_status = DeviceStatus.SUSPENDED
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
        """제출 후 poll_interval_s마다 조회한다. server_timeout_s가 지나면 서버 작업을 취소하고 ServerTimeout."""
        self._raise_if_cancelled()
        self.progress.set_stage(STAGE_SUBMIT)
        job_id = self.server.submit_query(question, uuid.uuid4().hex).job_id
        deadline = self._clock() + self.server_timeout_s
        while True:
            if self._cancel.is_set():
                self._cancel_server_job(job_id)
                raise QueryCancelled()
            reply = self.server.poll_query(job_id)
            self.progress.set_stage(reply.stage)
            if reply.status is not QueryJobStatus.RUNNING:
                return self._server_result(reply, job_id)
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
            self.server.cancel_query(job_id)
        except Exception as e:   # 연결 끊김·시간 초과·서버 오류 모두 기록만 한다
            logger.warning("서버 작업 %s를 취소하지 못했습니다: %s", job_id, e)

    # ------------------------------------------------------------ 오프라인 (D-19)

    def _answer_offline(
        self, question: str, asked_at: datetime, switched_to_offline: bool, mode: OperatingMode
    ) -> QueryResult:
        self._raise_if_cancelled()
        self.progress.set_stage(_FIRST_STAGE)
        resource = self.runtime.current_resource()            # 질문 처리를 시작할 때의 스냅샷(6.2절)
        with self.index.index_lock.reading():                 # 검색 범위 계산부터 답변까지 동기화 정리와 겹치지 않게
            applied_level = self.settings.applied_level
            if applied_level is None:                         # 첫 동기화 전(ISS-107)
                raise EmptyLocalIndex()
            try:
                scope = self.index.current_scope(applied_level)
            except (ValueError, TypeError, sqlite3.Error):
                logger.exception("단말기 검색 범위를 만들지 못했습니다")
                return self._failed(None, ProcessedBy.DEVICE, mode)
            if not scope.doc_ids:
                raise EmptyLocalIndex()
            self._raise_if_cancelled()
            try:
                result = self.pipeline.run(question, scope, resource)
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

    def _record(
        self, result: QueryResult, switched: bool, question: str, asked_at: datetime, access_level: int
    ) -> None:
        """오프라인 이력을 남긴다. 실패해도 사용자에게 답은 보여 줘야 하므로 기록만 하고 넘어간다."""
        try:
            with self._connect() as conn:
                self.history.record_offline(
                    conn, result, switched,
                    question=question, asked_at=asked_at, access_level_at_query=access_level,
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
