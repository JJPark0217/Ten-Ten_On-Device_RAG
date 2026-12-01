"""서버·단말기 API 요청·응답 스키마 (상세설계서 8장).

서버 라우터(device_routes, admin_routes)와 단말기 ServerApiClient가 같은 모델을 import해
필드 이름이 어긋나지 않게 한다. FastAPI의 요청·응답 검증에 그대로 쓰므로 이 파일만 pydantic에 의존한다
(objects.py는 표준 라이브러리 dataclass만 쓴다).

- 요청 모델은 모르는 필드를 거부하고(extra="forbid"), 응답 모델은 무시한다(서버가 필드를 늘려도 단말기가 깨지지 않게).
- 설계서에 필드가 정해지지 않은 부분은 "가정"이라고 표시했다. 서비스를 구현하면서 확정하면 여기를 고친다.
- 관리 화면의 목록형 응답(문서 목록, 단말기 목록, 업로드 진행, 사후 검증 결과)은 설계서가 내용만 적어 두어
  서비스 구현 때 정의한다.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import (
    AbstainReason,
    DeviceStatus,
    ErrorCode,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
    Verdict,
)
from .objects import AnswerCheck, QueryResult, SourceRef, ValueConflict

OFFLINE_UPLOAD_MAX = 50   # POST /offline-records 한 번에 보낼 수 있는 최대 건수 (8.2절, sync.upload_batch)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore")


# ---------------------------------------------------------------- 오류 (8.1절)

# 오류 코드별 HTTP 상태. 422 INVALID_INPUT은 FastAPI 검증 오류도 이 형식으로 바꿔 돌려준다.
ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.TOKEN_INVALID: 401,
    ErrorCode.SESSION_EXPIRED: 401,
    ErrorCode.LOGIN_FAILED: 401,   # POST /admin/api/login의 암호 불일치. 세션 만료(SESSION_EXPIRED)와 구분한다
    ErrorCode.DEVICE_SUSPENDED: 403,
    ErrorCode.ADMIN_PASSWORD_MISMATCH: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.DOC_DELETING: 409,
    ErrorCode.INVALID_INPUT: 422,
    ErrorCode.INTERNAL_ERROR: 500,
}


class ErrorResponse(_Response):
    code: ErrorCode
    message: str


# ---------------------------------------------------------------- 단말기 등록·인증 (5.5절)

class RegisterRequest(_Request):
    device_id: str
    device_name: str
    reg_secret: str


class RegisterResponse(_Response):
    status: DeviceStatus = DeviceStatus.PENDING


class CredentialRequest(_Request):
    reg_secret: str


class CredentialResponse(_Response):
    """승인 전이면 status만, 승인 뒤 첫 수령이면 device_token을 함께 보낸다. 토큰은 이 응답으로 한 번만 나간다."""

    status: DeviceStatus
    device_token: str | None = None


# ---------------------------------------------------------------- heartbeat (FR-19, FR-23, FR-27)

class HeartbeatQuery(_Request):
    """GET 쿼리 파라미터. 단말기가 가진 DB 버전과 반영 등급."""

    db_version: int
    applied_level: int | None = None


class HeartbeatReply(_Response):
    device_status: DeviceStatus
    access_level: int | None
    server_db_version: int
    sync_required: bool
    wipe_required: bool
    wipe_seq: int = Field(ge=0)   # 전체 삭제 지시 번호. 삭제 완료 보고(SyncCompleteRequest.wipe_seq)에 그대로 돌려보낸다
    stale_warning_days: int
    results_ready: bool


# ---------------------------------------------------------------- 내부망 질의 (FR-20, FR-21)

class QuerySubmitRequest(_Request):
    question: str = Field(min_length=1)
    client_query_id: str


class QuerySubmitResponse(_Response):
    """202 응답."""

    job_id: str


class AbstainBody(_Response):
    """AbstainNotice의 전송용 형태. 근거 chunk 본문은 보내지 않고 출처만 보낸다."""

    reason: AbstainReason
    message: str
    next_action: str
    equipment_candidates: list[str] = Field(default_factory=list)
    conflicts: list[ValueConflict] = Field(default_factory=list)
    evidence: list[SourceRef] = Field(default_factory=list)


class QueryResultBody(_Response):
    """질의 결과(result). 필드는 8.2절 예시와 QueryResult를 따른다."""

    query_id: str
    status: QueryStatus
    processed_by: ProcessedBy
    operating_mode: OperatingMode
    db_version: int
    processing_mode: FinalProcessingMode
    answer: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)
    answer_check: AnswerCheck | None = None
    abstain: AbstainBody | None = None

    @classmethod
    def from_domain(cls, result: QueryResult) -> QueryResultBody:
        abstain = None
        if result.abstain is not None:
            a = result.abstain
            abstain = AbstainBody(
                reason=a.reason,
                message=a.message,
                next_action=a.next_action,
                equipment_candidates=list(a.equipment_candidates),
                conflicts=list(a.conflicts),
                evidence=[
                    SourceRef(no=i, doc_name=c.doc_name, version=c.version, page=c.page,
                              section=c.section, chunk_id=c.chunk_id)
                    for i, c in enumerate(a.evidence, start=1)
                ],
            )
        return cls(
            query_id=result.query_id,
            status=result.status,
            processed_by=result.processed_by,
            operating_mode=result.operating_mode,
            db_version=result.db_version,
            processing_mode=result.processing_mode,
            answer=result.answer,
            sources=list(result.sources),
            answer_check=result.answer_check,
            abstain=abstain,
        )


class QueryJobResponse(_Response):
    status: QueryJobStatus
    # 진행 단계 키. 처리 로그 timing_ms의 키와 같다(목록은 server/query/query_job_board.STAGE_KEYS가 기준).
    # 약속일 뿐 스키마가 강제하지 않으며, 단말기는 모르는 키를 '처리 중'으로 보인다(device/query/query_progress).
    # None인 때: 풀에서 기다리는 동안, 첫 단계 전에 실패했을 때(기다리다 마감된 경우 포함)
    stage: str | None = None
    # DONE·FAILED일 때만. FAILED는 status=FAILED 결과(최종 모드 ERROR)를 담는다(실행 중 예외·작업 마감·권한 등급 하락 포함)
    result: QueryResultBody | None = None
    # FAILED일 때만. 실패 원인 QueryJobFailReason의 값(ACCESS_LEVEL_LOWERED·TIMEOUT·ERROR, ISS-147 ③). 단말기는 ERROR·TIMEOUT이면
    # 같은 질문을 단말기에서 처리한다. 나중에 서버가 원인을 더 늘려도 그 전에 만든 단말기가 깨지지 않게 문자열로 받는다
    # (단말기는 모르는 값을 처리 실패로 본다)
    fail_reason: str | None = None


# ---------------------------------------------------------------- 동기화 (FR-23, FR-24)

class SyncPlanRequest(_Request):
    db_version: int
    doc_ids: list[int]
    applied_level: int | None
    rules_version: int | None
    embedding_model_id: str
    catalog_damaged: bool = False


class SyncDocEntry(_Response):
    """동기화 계획의 add 항목 하나 (5.7절).

    version   서버가 파일명에서 5.3절 정규식으로 뽑은 값만 넣는다(ragcore/domain/versions.VERSION_PATTERN).
              단말기는 그 밖의 값이면 거절한다(stage_document(D-24)가 ValueError, 호출하는 동기화 에이전트(D-22)가
              그 동기화 전체를 실패로 끝낸다). 문서 하나만 건너뛰면 DB
              버전은 올랐는데 문서가 빠진 상태가 조용히 생기기 때문이다.
    장비명    일부러 두지 않는다. 단말기는 chunk_seq가 가장 작은 chunk의 equipment를 쓰고, chunk 0개 문서는
              '공통'이다. 단말기에서 문서 단위 장비명을 읽는 곳이 없고, 출처가 둘이면 어긋날 때 규칙이 또 필요하다.
    chunk_count  ChunkPage.total과 같아야 한다.
    """

    doc_id: int
    doc_name: str
    version: str
    access_level: int
    chunk_count: int


class RuleRef(_Response):
    version: int


class SyncPlan(_Response):
    """동기화 계획 (5.7절, 서버 SyncPlanner.plan_for가 만든다).

    서버가 지킬 계약(단말기 commit_switch가 믿고, 어기면 그 동기화를 실패시킨다):
        - full_resync면 remove는 비어 있다(단말기가 이전 컬렉션 전체를 내린다).
        - 모든 add 문서의 access_level은 applied_level 이하다.
        - add와 remove는 겹치지 않고, 각각 doc_id 중복이 없다.
        - target_db_version은 서버의 현재 DB 버전, applied_level은 단말기의 현재 access_level이다
          (어긋나면 heartbeat의 sync_required가 꺼지지 않아 동기화가 반복된다).
    계획에 embedding_model_id는 싣지 않는다(모델 불일치는 서버가 full_resync로 처리한다).
    """

    target_db_version: int
    full_resync: bool
    applied_level: int
    add: list[SyncDocEntry] = Field(default_factory=list)
    remove: list[int] = Field(default_factory=list)
    rules: RuleRef | None = None    # 단말기 규칙 버전이 같으면 None. 본문은 GET /sync/rules/{version}으로 받는다


class ChunkItem(_Response):
    """동기화로 내려보내는 chunk 한 건 (5.7절). ChunkWithVector의 전송용 형태.

    doc_id·doc_name·version·access_level은 계획의 SyncDocEntry와 같아야 한다(단말기가 다르면 거절).
    embedding은 비어 있지 않은 float32 리틀엔디언 배열의 Base64이며 nan·inf가 없고, 한 문서 안에서 차원이 같아야 한다.
    또한 L2 정규화된 벡터여야 한다(길이 1, 0벡터 금지). ChunkWithVector와 EmbeddingModel 포트의 출력이 정규화된
    벡터이므로 서버는 저장된 값을 그대로 보내면 된다. 단말기는 이 요건을 검사하지 않는다(서버 책임). 어기면 오류 없이
    유사도 값만 틀어질 수 있다.
    """

    chunk_id: str
    text: str
    doc_id: int
    doc_name: str
    version: str
    page: int
    section: str
    access_level: int
    equipment: str
    chunk_seq: int
    embedding: str     # float32 리틀엔디언 배열을 Base64로 인코딩한 문자열


class ChunkPage(_Response):
    """chunk 페이지(gzip JSON). GET /sync/documents/{doc_id}/chunks?offset&limit의 응답.

    봉투 필드는 설계서에 없어 단말기 스테이징(D-24, 261111)이 정한 계약이다. 단말기는 어긋나면 그 동기화를 실패로 끝낸다.
        doc_id   요청한 doc_id
        offset   요청한 offset(단말기가 이미 받은 chunk 수와 같아야 함)
        total    그 문서의 전체 chunk 수. 계획의 SyncDocEntry.chunk_count와 같아야 함
        items    chunk_seq 오름차순으로 offset번째부터 최대 limit개(서버가 지킬 순서. 단말기는 순서를 검사하지 않는다)
    끝: offset + len(items) >= total이면 마지막 페이지다. 따라서 offset < total인데 items가 비면 안 된다.
    chunk 0개 문서: offset=0 요청에 total=0, items=[].
    줄 수 없는 문서(계획 뒤 삭제·삭제 중, 단말기 등급으로 볼 수 없게 됨, 없음)는 빈 페이지가 아니라 404 NOT_FOUND
    하나로 답한다(삭제 중도 409가 아니다. 등급이 낮은 단말기에 문서의 존재를 알리지 않으려고 사유를 구분하지 않는다).
    빈 페이지는 chunk 0개 문서와 구분되지 않는다. 단말기는 404를 세는 실패로 처리하고(401·403과 달리 주기는 멈추지 않는다)
    다음 주기에 새 계획을 받는다. 서버는 요청 limit이 서버 상한(1000)을 넘으면 거절하지 않고 상한으로 줄여 짧은 페이지를
    준다. 단말기는 받은 개수만큼 offset을 밀므로 정상이다.
    """

    doc_id: int
    offset: int
    total: int
    items: list[ChunkItem]


class RuleBundle(_Response):
    """위험 키워드·동의어·장비·측정 항목 사전 묶음 (RuleBundleService).

    사전별 내부 구조는 rules/ 원본 형식이 정해질 때 확정한다(가정): 이름 → 내용으로 담는다.
    """

    version: int
    dictionaries: dict[str, Any]


class SyncCompleteRequest(_Request):
    db_version: int
    applied_level: int | None
    doc_count: int
    wiped: bool = False     # 사용 중지 단말기의 전체 삭제 완료 보고
    wipe_seq: int | None = Field(default=None, ge=1)   # wiped=true일 때만, 따르는 삭제 지시의 번호(heartbeat의 wipe_seq)

    @model_validator(mode="after")
    def _wipe_seq_only_with_wiped(self) -> "SyncCompleteRequest":
        if self.wiped and self.wipe_seq is None:
            raise ValueError("wiped=true 보고에는 wipe_seq가 필요합니다.")
        if not self.wiped and self.wipe_seq is not None:
            raise ValueError("wipe_seq는 wiped=true 보고에만 보냅니다.")
        return self


# ---------------------------------------------------------------- 오프라인 이력·사후 검증 (FR-25, FR-26)

class OfflineRecord(_Request):
    """단말기 offline_history 한 건 중 서버로 올리는 부분 (7.2절 offline_records)."""

    record_id: str
    asked_at: datetime
    question: str
    risk_level: str | None = None
    processing_mode: FinalProcessingMode
    answer_text: str | None = None          # 보류면 None
    abstain_reason: AbstainReason | None = None
    evidence: list[SourceRef]               # 서버 DB의 evidence_json
    answer_confidence: float | None = None
    regenerations: int = 0
    db_version: int
    access_level_at_query: int


class OfflineRecordsRequest(_Request):
    records: list[OfflineRecord] = Field(max_length=OFFLINE_UPLOAD_MAX)


class OfflineRecordsResponse(_Response):
    accepted: list[str]      # 새로 받은 record_id
    duplicates: list[str]    # 이미 있던 record_id


class PostVerificationResult(_Response):
    """단말기로 전달하는 판정 결과 한 건 (7.3절 verification_inbox)."""

    record_id: str
    verdict: Verdict
    server_answer: str | None = None
    server_sources: list[SourceRef] = Field(default_factory=list)
    verified_at: datetime


class PostVerificationPage(_Response):
    results: list[PostVerificationResult]
    next_cursor: str | None = None


# ---------------------------------------------------------------- 관리 화면 (8.3절)

class SetupPasswordRequest(_Request):
    new_password: str


class LoginRequest(_Request):
    password: str


class ChangePasswordRequest(_Request):
    current_password: str
    new_password: str
    confirm_password: str


class DashboardResponse(_Response):
    db_version: int
    doc_count: int
    connected_devices: int     # 15초 안에 heartbeat가 온 단말기 수 (SCR-A02)


class UploadStartResponse(_Response):
    batch_id: str


class DeleteDocumentsRequest(_Request):
    doc_ids: list[int] = Field(min_length=1)


class ApproveDeviceRequest(_Request):
    device_name: str
    access_level: int = Field(ge=1, le=3)
    admin_password: str = ""    # admin.auth_enabled: false면 보내지 않아도 된다


class ChangeAccessLevelRequest(_Request):
    access_level: int = Field(ge=1, le=3)
    admin_password: str = ""    # admin.auth_enabled: false면 보내지 않아도 된다


class SuspendDeviceRequest(_Request):
    admin_password: str = ""    # admin.auth_enabled: false면 보내지 않아도 된다


class ResetCredentialRequest(_Request):
    admin_password: str = ""    # admin.auth_enabled: false면 보내지 않아도 된다
