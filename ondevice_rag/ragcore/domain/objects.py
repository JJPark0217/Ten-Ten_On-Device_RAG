"""데이터 객체 (상세설계서 4.3절).

공통 코어가 서버·단말기 양쪽에서 주고받는 값만 담는다. 외부 라이브러리 의존 없이
표준 라이브러리 dataclass로만 만들고, numpy는 타입 표기에만 쓴다.
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING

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
from .versions import version_key

if TYPE_CHECKING:
    import numpy as np


# ---------------------------------------------------------------- 검색 범위·질문 분석

@dataclass(frozen=True)
class SearchScope:
    """검색이 허용되는 범위. SearchScopeProvider가 질문마다 만들어 준다."""

    access_level: int
    doc_ids: frozenset[int]          # 검색 허용 문서
    latest_doc_ids: frozenset[int]   # 문서명별 최신 버전(versions.version_key로 판정)
    collection: str
    db_version: int
    # doc_id → 문서 버전 문자열. 질문에 버전이 있을 때(4.6절 3단계) doc_ids_with_version이 쓴다.
    # 필수다: SearchScopeProvider(서버·단말기)가 doc_ids의 모든 문서에 대해 채워야 하며, 빠진 doc_id가 있으면
    # 만들 때 ValueError(빠뜨리면 버전 질문이 오류 없이 항상 NO_RESULT가 되므로 기본값을 두지 않는다).
    # 만들 때 읽기 전용 사본으로 바꾼다(넘긴 dict를 나중에 바꿔도 범위가 바뀌지 않게). hash에서는 뺀다.
    doc_versions: Mapping[int, str] = field(hash=False)

    def __post_init__(self) -> None:
        missing = self.doc_ids.difference(self.doc_versions)
        if missing:
            raise ValueError(f"doc_versions에 doc_ids의 버전이 빠졌습니다: {sorted(missing)}")
        object.__setattr__(self, "doc_versions", MappingProxyType(dict(self.doc_versions)))

    def doc_ids_with_version(self, version: str) -> frozenset[int]:
        """doc_ids 중 버전이 version과 같은 문서(4.6절 3단계 "질문에 버전이 있으면 그 버전").

        같은지는 versions.version_key로 본다('01' = '1', '1.2' = '1.2.0'). 문서명과 무관하게 그 버전인 문서를
        모두 돌려준다(여러 문서명이 같은 버전이면 모두. 장비 등으로 더 좁히는 것은 호출 쪽 몫). 하나도 없으면 빈
        집합이며, 최신 버전으로 대신하지 않는다(다른 버전의 수치로 답하지 않도록. 호출 쪽은 검색 0건 → NO_RESULT
        보류로 처리). version이 형식에 맞지 않아도 빈 집합이다. 버전이 깨진 문서는 어떤 version과도 일치하지 않는다.

        버전 질문에서는 latest_doc_ids와 교집합을 내지 않는다. 내면 옛 버전을 물은 질문이 늘 빈 결과가 된다
        (latest_doc_ids는 버전 없는 질문용이다).
        """
        key = version_key(version)
        if key is None:
            return frozenset()
        return frozenset(d for d in self.doc_ids if version_key(self.doc_versions.get(d)) == key)


@dataclass(frozen=True)
class QueryMeta:
    """질문에서 뽑은 장비·버전·측정 대상. 없으면 None / 빈 튜플."""

    equipment: str | None = None
    # 숫자와 점만(versions.VERSION_PATTERN). 'v1.2', '1.2판', '버전 1.2'는 '1.2'로 넣는다(C-04).
    # 검색(C-07)은 SearchScope.doc_ids_with_version(version)으로 같은 버전 문서를 고른다.
    version: str | None = None
    measured_terms: tuple[str, ...] = ()
    # Unknown codes are kept for evidence checks, never used as equipment filters.
    unknown_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PageText:
    """One-based PDF page text with distinct font sizes in points (C-33/C-37)."""

    page_number: int
    text: str
    font_sizes: tuple[float, ...] = ()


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
class ConflictingValue:
    """충돌한 수치 하나. 어느 문서·버전의 어느 chunk에서 나왔는지 함께 담는다."""

    doc_name: str
    version: str
    value: float
    unit: str          # 통일된 단위(초, °C, kPa)
    chunk_id: str      # 출처(페이지·섹션)를 RetrievedChunk에서 찾기 위한 키


@dataclass(frozen=True)
class ValueConflict:
    """같은 측정 대상(term)에 대해 문서마다 값이 1% 넘게 다른 경우 (4.7절 4번)."""

    term: str
    values: tuple[ConflictingValue, ...]


@dataclass(frozen=True)
class ConsistencyReport:
    """SAFE 경로의 장비·수치 일치성 검증 결과 (4.7절)."""

    passed: bool
    reason: AbstainReason | None = None
    equipment_candidates: tuple[str, ...] = ()
    conflicts: tuple[ValueConflict, ...] = ()


# ---------------------------------------------------------------- chunk 저장·내보내기 (4.2절 VectorStore 포트, 7.4절)

@dataclass(frozen=True)
class ChunkRecord:
    """Vector DB에 넣을 chunk 한 건. 벡터는 add_chunks의 vectors 인자로 따로 넘긴다."""

    chunk_id: str        # '문서ID-순번(5자리)', 예: 12-00034 (Chroma의 id)
    doc_id: int
    doc_name: str
    version: str
    page: int            # chunk가 시작하는 페이지
    section: str         # 직전 섹션 제목
    access_level: int
    equipment: str       # 장비 정식 명칭 또는 '공통'
    text: str            # Chroma의 document 필드. ChromaVectorStore가 변환한다
    chunk_seq: int       # 문서 안에서의 순번


@dataclass(frozen=True)
class ChunkWithVector(ChunkRecord):
    """동기화용 내보내기 항목(S-34). ChunkRecord에 벡터를 더한 것."""

    embedding: np.ndarray = field(repr=False, compare=False)   # float32, L2 정규화


# ---------------------------------------------------------------- LLM 입출력 (4.2절 LlmEngine 포트)

@dataclass(frozen=True)
class GenerationOptions:
    max_tokens: int                # 모드별로 달라서 초기화 시 필수로 전달해야 함
    temperature: float = 0.0       # NFR-05: 같은 입력이면 같은 출력
    seed: int | None = None
    want_logprobs: bool = False    # 단말기 답변 신뢰도(answer_confidence) 계산에 필요


@dataclass(frozen=True)
class LlmOutput:
    text: str
    token_logprobs: list[float] | None   # want_logprobs=False거나 엔진이 지원하지 않으면 None. 설계서의 내용을 따라 list[float] | None 으로 구현했으나 GeneratedAnswer.token_logprobs는 이미 tuple[float, ...] | None이라, C-47의 from_output()을 만들 때 list를 tuple로 변환해야 함
    elapsed_ms: float
    truncated: bool = False

    truncated: bool = False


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
    system_prompt: str | None = None
    truncated: bool = False


@dataclass(frozen=True)
class AnswerCheck:
    method: AnswerCheckMethod
    passed: bool
    agreeing: int = 0
    total: int = 0
    timed_out: int = 0                  # 시간 초과·오류로 답하지 못한 모델 수
    answer_confidence: float | None = None
    regenerations: int = 0              # 설계서(v3): 0이면 재생성 없음(부록 A). 저장할 테이블 열도 NULL 허용하지 않음(7.2절, 7.3절)
    chosen_answer: str | None = None
    chosen_model_id: str | None = None
    chosen_token_logprobs: tuple[float, ...] | None = None
    chosen_seed: int | None = None      # 대표 답변을 만든 시드. None이면 파이프라인이 첫 답변의 시드를 그대로 둔다(NFR-10)
    fail_reason: AbstainReason | None = None

    @classmethod
    def recheck_passed(cls, answer_confidence: float, chosen_answer: GeneratedAnswer) -> AnswerCheck:
        """재확인 없이 통과(답변 신뢰도가 기준 이상). 대표 답변은 첫 답변 그대로다(6.4절)."""
        return cls(method=AnswerCheckMethod.RECHECK, passed=True, agreeing=1, total=1,
                   answer_confidence=answer_confidence, regenerations=0,
                   chosen_answer=chosen_answer.text, chosen_model_id=chosen_answer.model_id,
                   chosen_token_logprobs=chosen_answer.token_logprobs, chosen_seed=chosen_answer.seed)


@dataclass(frozen=True)
class AbstainNotice:
    reason: AbstainReason
    message: str
    next_action: str
    equipment_candidates: tuple[str, ...] = ()
    conflicts: tuple[ValueConflict, ...] = ()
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

    risk_level: RiskLevel | None = None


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
    decision_reason: str | None = None
    processing_mode: FinalProcessingMode | None = None
    expanded: str | None = None                      # SAFE 경로의 확장 질문
    second: RetrievalResult | None = None
    consistency: ConsistencyReport | None = None
    evidence: tuple[RetrievedChunk, ...] = ()        # 프롬프트에 실제로 넣은 k개
    answer: GeneratedAnswer | None = None
    answer_check: AnswerCheck | None = None
    # 오프라인 재확인(6.4절)이 시도한 재생성 시드. 처리 로그 answer_check.seeds로 남는다(NFR-10). 재생성이 없으면 None
    recheck_seeds: tuple[int, ...] | None = None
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
