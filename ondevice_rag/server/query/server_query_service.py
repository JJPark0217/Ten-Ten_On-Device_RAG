"""서버 질의 서비스 ServerQueryService (상세설계서 5.1절·5.6절, 체크리스트 S-31).

단말기의 권한 등급으로 검색 범위(SearchScope)를 만들어 공통 코어(QueryPipeline)를 실행한다. 서버는 자원 상태를
보지 않으므로 resource=None이다(ECO 모드 없음, 4.5절).

- answer_for_device(device, question): 내부망 질의(FR-20). 단말기의 access_level(관리자가 지정한 권한 등급)로
  검색한다. 단말기 DB에 반영된 applied_level이 아니다(5.5절 표: '내부망 질의는 바로 이 등급으로 검색').
- answer_with_level(question, access_level): 사후 검증(PostVerificationWorker, 7.6절)이 정한 등급으로 실행한다.

결과는 언제나 서버 답변이므로 processed_by=SERVER, operating_mode=INTERNAL로 맞춘다.

진행 단계·취소 (ISS-125):
    설계서의 QueryPipeline.run(question, scope, resource)에는 진행 단계 알림과 취소 요청을 넘길 통로가 없다.
    파이프라인의 run이 on_stage·cancel_requested 키워드 인자를 받으면 넘기고(ISS-125 제안), 받지 않으면 넘기지
    않는다. 어느 쪽이든 실행 전에 첫 단계(analyze)를 알리므로, 파이프라인이 단계를 알리지 않으면 작업의
    단계는 처음부터 끝까지 analyze(단말기 화면 '검색 중')다.

device_id (ISS-162):
    run이 device_id를 받으면 질문한 단말기의 device_id를 넘겨 서버 처리 로그(4.10절)에 남긴다. 사후 검증처럼 단말기 없이
    등급만으로 실행하면 넘기지 않는다.
"""
from __future__ import annotations

import inspect
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol

from ondevice_rag.ragcore.domain.enums import OperatingMode, ProcessedBy
from ondevice_rag.ragcore.domain.objects import QueryResult, SearchScope
from ondevice_rag.server.documents.document_catalog_service import DocumentCatalogService
from ondevice_rag.server.query.query_job_board import STAGE_KEYS, CancelCheck, QueryDevice, StageReporter

logger = logging.getLogger(__name__)

FIRST_STAGE = STAGE_KEYS[0]       # analyze
_OPTIONAL_RUN_ARGS = ("on_stage", "cancel_requested", "device_id")
_VALID_LEVELS = (1, 2, 3)


class QueryPipelineLike(Protocol):
    """공통 코어(C-20). run(question, scope, resource) -> QueryResult. on_stage·cancel_requested·device_id는 선택."""

    def run(self, question: str, scope: SearchScope, resource: Any, **kwargs: Any) -> QueryResult: ...


def _supported_run_args(run: Callable[..., Any]) -> frozenset[str]:
    """run이 받는 선택 키워드 인자(on_stage, cancel_requested, device_id). 서명을 읽지 못하면 넘기지 않는다."""
    try:
        params = inspect.signature(run).parameters
    except (TypeError, ValueError):
        return frozenset()
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return frozenset(_OPTIONAL_RUN_ARGS)
    keyword_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return frozenset(name for name in _OPTIONAL_RUN_ARGS
                     if name in params and params[name].kind in keyword_kinds)


def _check_level(access_level: Any) -> int:
    if isinstance(access_level, bool) or access_level not in _VALID_LEVELS:
        raise ValueError(f"권한 등급은 1, 2, 3 중 하나여야 합니다: {access_level!r}")
    return int(access_level)


class ServerQueryService:
    """단말기 등급으로 검색 범위를 만들고 공통 코어를 실행한다(S-31)."""

    def __init__(
        self,
        pipeline: QueryPipelineLike,
        db_connect: Callable[[], sqlite3.Connection],
    ) -> None:
        self._pipeline = pipeline
        self._db_connect = db_connect
        self._run_args = _supported_run_args(pipeline.run)
        if "on_stage" not in self._run_args:
            logger.info("QueryPipeline.run이 on_stage를 받지 않아 내부망 질의의 진행 단계는 '%s'만 보입니다(ISS-125)",
                        FIRST_STAGE)

    def answer_for_device(
        self,
        device: QueryDevice,
        question: str,
        *,
        on_stage: StageReporter | None = None,
        cancel_requested: CancelCheck | None = None,
    ) -> QueryResult:
        """내부망 질의(FR-20). 단말기의 access_level로 검색한다. 등급이 없으면(승인 전) ValueError."""
        access_level = getattr(device, "access_level", None)
        if access_level is None:
            raise ValueError(f"단말기 {getattr(device, 'device_id', '?')}에 권한 등급이 없습니다")
        device_id = getattr(device, "device_id", None)
        return self.answer_with_level(question, access_level, on_stage=on_stage, cancel_requested=cancel_requested,
                                      device_id=device_id if isinstance(device_id, str) and device_id else None)

    def answer_with_level(
        self,
        question: str,
        access_level: int,
        *,
        on_stage: StageReporter | None = None,
        cancel_requested: CancelCheck | None = None,
        device_id: str | None = None,
    ) -> QueryResult:
        """정한 등급으로 공통 코어를 실행한다(사후 검증 7.6절도 쓴다). device_id는 처리 로그용(ISS-162)."""
        level = _check_level(access_level)
        if not isinstance(question, str) or not question.strip():
            raise ValueError("빈 질문은 처리하지 않습니다")
        if on_stage is not None:
            on_stage(FIRST_STAGE)
        scope = self._scope(level)
        kwargs: dict[str, Any] = {}
        if on_stage is not None and "on_stage" in self._run_args:
            kwargs["on_stage"] = on_stage
        if cancel_requested is not None and "cancel_requested" in self._run_args:
            kwargs["cancel_requested"] = cancel_requested
        if device_id is not None and "device_id" in self._run_args:
            kwargs["device_id"] = device_id
        result = self._pipeline.run(question, scope, None, **kwargs)
        if not isinstance(result, QueryResult):
            raise TypeError(f"QueryPipeline.run이 QueryResult가 아닌 값을 돌려주었습니다: {type(result).__name__}")
        if result.processed_by is not ProcessedBy.SERVER or result.operating_mode is not OperatingMode.INTERNAL:
            result = replace(result, processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL)
        return result

    def _scope(self, access_level: int) -> SearchScope:
        """요청마다 새 연결로 검색 범위를 만든다(풀 스레드 여러 개가 같은 연결을 나눠 쓰지 않게)."""
        connection = self._db_connect()
        try:
            return DocumentCatalogService(connection).current_scope(access_level)
        finally:
            connection.close()
