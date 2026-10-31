"""데이터 객체 (상세설계서 4.3절).

공통 코어가 서버·단말기 양쪽에서 주고받는 값만 담는다. 외부 라이브러리 의존 없이
표준 라이브러리 dataclass로만 만들고, numpy는 타입 표기에만 쓴다.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .enums import (
    AbstainReason,
    AnswerCheckMethod,
    ConfidenceLevel,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    ProcessingMode,
    QueryStatus,
    ResourceLevel,
    RiskLevel,
)

if TYPE_CHECKING:
    import numpy as np


# ---------------------------------------------------------------- 검색 범위·질문 분석

@dataclass(frozen=True)
class SearchScope:
    """검색이 허용되는 범위. SearchScopeProvider가 질문마다 만들어 준다."""

    access_level: int
    doc_ids: frozenset[int]          # 검색 허용 문서
    latest_doc_ids: frozenset[int]   # 문서명별 최신 버전
    collection: str
    db_version: int


@dataclass(frozen=True)
class QueryMeta:
    """질문에서 뽑은 장비·버전·측정 대상. 없으면 None / 빈 튜플."""

    equipment: str | None = None
    version: str | None = None
    measured_terms: tuple[str, ...] = ()


# ---------------------------------------------------------------- 검색 결과

@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: str
    doc_id: int
    doc_name: str
    version: str
    page: int
    section: str
    access_level: int
    equipment: str
    text: str
    similarity: float
    embedding: np.ndarray | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class RetrievalResult:
    hits: tuple[RetrievedChunk, ...] = ()
    dropped_by_permission: int = 0   # NFR-02 근거: 항상 0이어야 한다


# ---------------------------------------------------------------- 판정 결과

@dataclass(frozen=True)
class RiskAssessment:
    keyword_level: RiskLevel
    classifier_level: RiskLevel | None   # 모델 파일이 없으면 None
    final_level: RiskLevel


@dataclass(frozen=True)
class ConfidenceAssessment:
    s1: float        # 최고 유사도
    mean_s: float    # 평균 유사도
    ec: float        # chunk 쌍 임베딩 코사인 유사도 평균
    sq: float        # 현재 1로 고정
    score: float
    level: ConfidenceLevel


@dataclass(frozen=True)
class ResourceSnapshot:
    cpu_percent: float
    ram_percent: float
    cpu_temp_c: float | None   # 읽지 못하면 None
    level: ResourceLevel
    measured_at: datetime


@dataclass(frozen=True)
class ConsistencyReport:
    """SAFE 경로의 장비·수치 일치성 검증 결과 (4.7절)."""

    passed: bool
    reason: AbstainReason | None = None
    equipment_candidates: tuple[str, ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()   # 문서별 값. 세부 형식은 4.7절 구현 때 확정


# ---------------------------------------------------------------- 답변

@dataclass(frozen=True)
class SourceRef:
    """출처 한 건. 프롬프트에 넣은 chunk에서 만든다(NFR-06)."""

    no: int
    doc_name: str
    version: str
    page: int
    section: str
    chunk_id: str


@dataclass(frozen=True)
class GeneratedAnswer:
    text: str
    sources: tuple[SourceRef, ...]
    mode: ProcessingMode
    k: int
    model_id: str
    prompt: str
    token_logprobs: tuple[float, ...] | None
    seed: int | None


@dataclass(frozen=True)
class AnswerCheck:
    method: AnswerCheckMethod
    passed: bool
    agreeing: int = 0
    total: int = 0
    timed_out: int = 0                  # 시간 초과·오류로 답하지 못한 모델 수
    answer_confidence: float | None = None
    regenerations: int = 0
    chosen_answer: str | None = None
    fail_reason: AbstainReason | None = None


@dataclass(frozen=True)
class AbstainNotice:
    reason: AbstainReason
    message: str
    next_action: str
    equipment_candidates: tuple[str, ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()
    evidence: tuple[RetrievedChunk, ...] = ()


@dataclass(frozen=True)
class QueryResult:
    query_id: str
    status: QueryStatus
    processing_mode: FinalProcessingMode
    processed_by: ProcessedBy
    operating_mode: OperatingMode
    db_version: int
    answer: str | None = None
    sources: tuple[SourceRef, ...] = ()
    abstain: AbstainNotice | None = None
    answer_check: AnswerCheck | None = None


# ---------------------------------------------------------------- 처리 문맥

@dataclass
class QueryContext:
    """질문 1건이 파이프라인을 지나며 단계별 결과를 채워 가는 가변 객체 (4.4절)."""

    query_id: str
    question: str
    asked_at: datetime
    access_level: int
    db_version: int
    operating_mode: OperatingMode = OperatingMode.INTERNAL
    device_id: str | None = None
    switched_to_offline: bool = False

    meta: QueryMeta | None = None
    query_vector: np.ndarray | None = field(default=None, repr=False)
    risk: RiskAssessment | None = None
    first: RetrievalResult | None = None
    confidence: ConfidenceAssessment | None = None
    resource: ResourceSnapshot | None = None
    decided_mode: ProcessingMode | None = None
    processing_mode: FinalProcessingMode | None = None
    expanded: str | None = None                      # SAFE 경로의 확장 질문
    second: RetrievalResult | None = None
    consistency: ConsistencyReport | None = None
    evidence: tuple[RetrievedChunk, ...] = ()        # 프롬프트에 실제로 넣은 k개
    answer: GeneratedAnswer | None = None
    answer_check: AnswerCheck | None = None
    abstain: AbstainNotice | None = None
    timing_ms: dict[str, float] = field(default_factory=dict)
    peak_rss_mb: float | None = None

    @classmethod
    def start(
        cls,
        question: str,
        scope: SearchScope,
        resource: ResourceSnapshot | None,
    ) -> QueryContext:
        # query_id 채번 규칙(srv-/dev- + 날짜 + 일련번호)은 호출 쪽 책임이므로 임시 고유값만 둔다.
        return cls(
            query_id=uuid.uuid4().hex,
            question=question,
            asked_at=datetime.now().astimezone(),
            access_level=scope.access_level,
            db_version=scope.db_version,
            resource=resource,
        )
