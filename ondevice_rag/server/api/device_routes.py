"""단말기용 API (상세설계서 8.1절·8.2절).

지금은 단말기 등록 요청(I-02)·토큰 수령(I-03)·heartbeat(I-04)·동기화 완료 보고(I-11)와 내부망 질의 3개(I-05~I-07)가
있다. 동기화 계획(I-08)·chunk 내려받기(I-09)·규칙 묶음 내려받기(I-10)를 더했고, 오프라인 이력 API(P-14)는 담당이 같은 router에 더한다.

- POST   /api/v1/devices/register  등록 요청 → 200 {status}                       (I-02, 토큰 인증 없음)
- POST   /api/v1/devices/{device_id}/credential  토큰 수령 → 200 {status, device_token}  (I-03, 토큰 인증 없음)
- GET    /api/v1/devices/me/heartbeat  연결 확인 → 200 HeartbeatReply                    (I-04)
- POST   /api/v1/sync/plan         동기화 계획 요청 → 200 SyncPlan                       (I-08)
- GET    /api/v1/sync/documents/{doc_id}/chunks  chunk 페이지 → 200 gzip JSON(ChunkPage)  (I-09)
- GET    /api/v1/sync/rules/{version}  규칙 묶음 → 200 RuleBundle JSON                    (I-10)
- POST   /api/v1/sync/complete     동기화·전체 삭제 완료 보고 → 204                      (I-11)
- POST   /api/v1/queries           질문 제출 → 202 {job_id}                       (I-05)
- GET    /api/v1/queries/{job_id}  진행 단계와 결과 → {status, stage, result}     (I-06)
- DELETE /api/v1/queries/{job_id}  작업 취소 → 204                              (I-07)

인증(I-42, S-28 DeviceTokenVerifier): 공통 구현과 계약은 device_auth.py에 있다. 새 라우트는 거기의 authenticate_device를 쓴다.
    `Authorization: Bearer <단말기 토큰>`을 app.state.device_token_verifier.authenticate(token, endpoint)로 확인한다.
    endpoint에는 `DeviceEndpoint.QUERY`를 넘긴다(세 API 모두). 돌려받은 단말기 정보(DeviceIdentity)는 device_id와
    access_level을 가져야 한다(QueryJobBoard.QueryDevice). 인증 실패는 DeviceTokenInvalid → 401 TOKEN_INVALID,
    DeviceSuspended → 403 DEVICE_SUSPENDED로 바꾼다(문구는 이 모듈의 고정 문구). 인증기가 ErrorCode를 담은 `code`
    속성이 있는 다른 예외로 알려도 같은 응답이 된다. 그 밖의 예외는 그대로 500이 된다(ISS-145).
    인증기는 여러 요청 스레드에서 동시에 불린다. 그래서 스레드에 안전해야 하고, 다른 쓰기와 연결을 공유하면 안 된다.
    DeviceTokenVerifier는 연결 하나에 묶이므로 그대로 넣지 말고 PerRequestDeviceTokenVerifier로 감싼다
    (create_app이 그대로 넣으면 거절한다).

작업은 낸 단말기만 조회·취소할 수 있다. 다른 단말기의 job_id는 없는 작업과 같게 404 NOT_FOUND로 답한다.
조회할 때 단말기의 현재 등급이 검색 등급보다 낮으면 FAILED로 답한다(QueryJobBoard 문서).

등록 요청(I-02): 인증이 없다. 본문(RegisterRequest) 오류와 서비스의 입력 오류는 422 INVALID_INPUT, 같은 device_id에 다른
reg_secret이면 401 TOKEN_INVALID(message "등록 비밀값이 일치하지 않습니다."로 토큰 거절과 구분, 8.1절). DB 잠금 대기가 끝나면
{"detail": …} 503, 그 밖의 DB 오류는 500이다. 요청마다 새 연결을 열고 닫는다. reg_secret·해시·이름은 로그에 남기지 않는다.

토큰 수령(I-03): 인증이 없다(reg_secret이 자격). 등록되지 않은 device_id는 404 NOT_FOUND, reg_secret 불일치는 401
TOKEN_INVALID(message "등록 비밀값이 일치하지 않습니다."), 형식 오류는 422 INVALID_INPUT이다. 누가 토큰을 받는지는 전부
DeviceRegistryService.issue_credential이 정하고 여기서는 다시 판정하지 않는다. DB 쓰기 잠금은 CREDENTIAL_DB_WAIT_S(0.5초)만
기다린다(단말기의 일반 수령 제한 시간 10초·복구 12초보다 한참 짧게. 서버가 늦게 토큰을 저장하면 단말기는 이미 끊어 토큰을 잃는다).
응답에는 Cache-Control: no-store를 붙이고, 토큰·reg_secret·해시는 로그에 남기지 않는다.

heartbeat(I-04): endpoint는 DeviceEndpoint.HEARTBEAT(SUSPENDED도 허용). 쿼리(HeartbeatQuery)는 인증한 뒤 검사하고 오류는 422
INVALID_INPUT이다. 인증 뒤에 단말기가 없어졌으면(DeviceNotRegistered) 404가 아니라 401 TOKEN_INVALID(토큰 거절 문구)다.
요청마다 새 연결을 열고 닫으며(연결·읽기 대기는 HEARTBEAT_DB_WAIT_S, 단말기 제한 시간 2초보다 짧게) 응답에 Cache-Control: no-store를
붙인다. DB 잠금 대기가 끝나면 503({"detail": …}, code 없음. 503은 모든 단말기 라우트가 같은 형식이다).

동기화 완료 보고(I-11): endpoint는 본문의 wiped로 정한다(true면 WIPE_REPORT, SUSPENDED도 허용. false면 SYNC_REPORT). 그래서 이
라우트만 **본문을 먼저 검사하고 인증한다**(토큰·본문이 둘 다 틀리면 422). 기록했든 무시했든 204이고, 본문 오류와 서비스의
입력 오류는 422 INVALID_INPUT, DB 잠금 대기(10초)가 끝나면 {"detail": …} 503이다. 요청마다 새 연결을 열고 닫는다.

동기화 계획(I-08): endpoint는 DeviceEndpoint.SYNC(SUSPENDED 거절). 인증 → DB 경로 확인 → 본문(SyncPlanRequest) 검사 순이며 본문 오류는
422 INVALID_INPUT이다. 계획은 SyncPlanner.plan_for가 모두 정하고 여기서는 예외만 바꾼다: DeviceNotRegistered(인증 뒤 단말기 없음·ACTIVE 아님)는
401 TOKEN_INVALID(heartbeat와 같다), DeviceSuspended는 403 DEVICE_SUSPENDED, SyncPlanUnavailable(server_settings.embedding_model_id 없음.
S-40이 시작 때 채우기 전까지 모든 동기화가 이 응답)과 DB 잠금 대기 종료(SYNC_PLAN_DB_WAIT_S)는 {"detail": …} 503이다. 단말기는 5xx를
실패 횟수에 세지 않고 다음 주기에 다시 한다. ValueError·계약 검사 RuntimeError·pydantic 오류는 DB 데이터 이상이지 요청 오류가 아니므로 422가
아니라 500이다(RuntimeError는 error 로그). 요청마다 새 연결을 열고 닫으며 응답에 Cache-Control: no-store를 붙인다. 읽기 전용이다.

chunk 내려받기(I-09): endpoint는 DeviceEndpoint.SYNC. 인증 → DB 경로·vector_store 확인 → 경로·쿼리 검사 순이다. doc_id는 경로에서 문자열로
받아 인증 뒤에 직접 읽는다(int로 선언하면 FastAPI가 인증 전에 기본 형식 422를 낸다). doc_id(ASCII 숫자, 1~2**63-1)와 offset(0 이상)·limit(1 이상, 둘 다
필수)의 오류는 422 INVALID_INPUT이다. 한 번에 보내는 chunk 수는 서버 상한(1000)으로 줄이며 거절하지 않는다(S-34). 응답은 encode_page_gzip의
본문에 Content-Encoding: gzip·Content-Type: application/json·Cache-Control: no-store를 붙인다(ISS-021: 단말기는 이 헤더가 있을 때만 읽는다).
줄 수 없는 문서(없음·PROCESSING·DELETING·단말기 등급 밖)는 사유를 구분하지 않고 404 NOT_FOUND 하나다(ChunkNotAvailable, 설계서 12장 40번).
DeviceNotRegistered는 401 TOKEN_INVALID, DeviceSuspended는 403 DEVICE_SUSPENDED, DB 잠금(SYNC_CHUNK_DB_WAIT_S)·database_path·vector_store 없음은
{"detail": …} 503이다. ChunkDataInvalid(저장된 chunk가 전송 약속 위반, S-34가 error 로그)·Vector DB 오류·ValueError·RuntimeError는 500이다(ValueError는
요청 값이 아니라 DB 데이터 이상이다. 요청 값은 이미 이 라우트가 검사했다). 요청마다 새 연결을 열고 닫으며 읽기 전용이다.
알려진 한계: vector_store가 조립되기 전(C-26~29, S-40)에는 모든 요청이 503이다. 압축을 요청 스레드에서 하므로 큰 페이지(1000개·768차원, JSON 6MB
이상)는 수백 ms~초 걸려 동시 단말기가 많으면 스레드풀을 오래 쓴다(단말기 page_size 기본 200이면 작다). Accept-Encoding과 무관하게 항상 gzip으로 보낸다
(단말기 ServerApiClient는 httpx라 자동으로 푼다). 같은 vector_store를 여러 요청 스레드가 함께 쓴다(어댑터의 스레드 안전성은 C-26~29의 몫). 하향이
반영되는 동안 경쟁이 나면 404를 받아 단말기의 sync_fail_count가 1 오른다.

규칙 묶음 내려받기(I-10): endpoint는 DeviceEndpoint.SYNC. 인증 → rule_bundle_service 확인 → version 검사 → 조회 순이다. version은 경로에서 문자열로 받아
인증 뒤에 직접 읽는다(int로 선언하면 인증 전에 기본 형식 422가 난다). ASCII 숫자·앞자리 0 없음·1~2**63-1이 아니면 422 INVALID_INPUT이다
(S-32 publish·동기화 계획과 같은 parse_rules_version). 쿼리 문자열은 정의된 것이 없어 무시한다(chunk 내려받기와 달리 거절하지 않는다).
보관된 버전이면 옛 버전도 200 RuleBundle(Cache-Control: no-store, gzip 없음)이다. 그 버전의 파일이 없으면 404 NOT_FOUND인데, 계획이 가리키는
버전의 파일은 항상 있으므로 정상 운영에서는 나오지 않고(warning 로그), 나오면 파일이 지워지거나 잃은 것이다. 단말기는 규칙 단계 예외로 동기화
전체를 실패시켜 문서 동기화까지 매 주기 막히므로, 현재 버전 파일은 지우지 말고 잘못 낸 묶음은 N+1로 다시 배포해 회수한다(S-32).
DeviceNotRegistered는 이 라우트가 인증 뒤 DB를 읽지 않아 나올 수 없다. 서비스 예외(OSError·ValueError·RuntimeError)와 서비스가 요청과 다른
버전·RuleBundle이 아닌 값을 돌려준 경우(계약 위반)는 error 로그를 남기고 500이다(사전 내용은 로그에 없다. 파일 이름은 있다).
알려진 한계: rule_bundle_service가 조립되기 전(S-40)에는 모든 요청이 503이다. 서버 설정에 rules_version이 있는데 서비스가 없으면 매 주기 503이다
(단말기는 5xx를 세지 않고 다음 주기에 다시 한다). 단말기가 이 응답({version, dictionaries})을 그대로 저장하는데 규칙 로더(rule_loader.load_rules)는
평평한 형태를 기대한다. 이 불일치는 단말기 적재 코드(D-21/D-40)가 편다(S-32 설계서).

두 인증 없는 라우트(I-02·I-03)는 본문이 MAX_OPEN_BODY_BYTES(16KiB)를 넘으면 읽지 않고 413 INVALID_INPUT으로 거절한다.

요청 본문은 인증한 뒤에 검사한다(토큰 없는 요청은 본문과 상관없이 401. 동기화 완료 보고 I-11만 예외). 본문 오류는 {code, message} 형식의
422 INVALID_INPUT이다. 다만 JSON으로 읽을 수 없는 본문은 FastAPI가 먼저 기본 형식 422로 거절한다.

{code, message} 형식이 아닌 응답(ErrorCode에 해당 코드가 없음): 인증기나 질의 작업판이 조립되지 않았거나(S-40 전)
서버를 끄는 중이면 503, 토큰 수령에서 DB 쓰기 잠금 대기가 끝났거나 DB 경로가 조립되지 않았어도 503, 한 단말기의 진행 작업이 상한에 닿으면 429 ({"detail": …}).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    CredentialRequest,
    CredentialResponse,
    ErrorResponse,
    HeartbeatQuery,
    HeartbeatReply,
    OfflineRecordsRequest,
    OfflineRecordsResponse,
    PostVerificationPage,
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitRequest,
    QuerySubmitResponse,
    RegisterRequest,
    RegisterResponse,
    RuleBundle,
    SyncCompleteRequest,
    SyncPlan,
    SyncPlanRequest,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.ragcore.domain.versions import parse_rules_version
from ondevice_rag.server.api.device_auth import (
    authenticate_device,
    device_suspended_response,
    error_response,
    token_invalid_response,
)
from ondevice_rag.server.devices.device_registry_service import (
    DeviceNotRegistered,
    DeviceRegistryService,
    RegistrationSecretMismatch,
)
from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint, DeviceSuspended
from ondevice_rag.server.query.query_job_board import InvalidQuery, TooManyQueries
from ondevice_rag.server.sync.chunk_package_exporter import ChunkNotAvailable, ChunkPackageExporter, encode_page_gzip
from ondevice_rag.server.sync.sync_planner import SyncPlanner, SyncPlanUnavailable
from ondevice_rag.server.verification.offline_record_receiver import OfflineRecordReceiver

logger = logging.getLogger(__name__)

# 토큰 없이 부르는 라우트(I-02·I-03)의 본문 상한. 정상 본문은 device_id 36자·이름 64자·reg_secret 512자 이하이며 JSON
# \uXXXX 이스케이프(비BMP는 12바이트)를 모두 써도 7KB 안이다.
MAX_OPEN_BODY_BYTES = 16 * 1024
# 토큰 수령의 DB 쓰기 잠금 대기. 단말기 일반 수령 제한 시간(10초)·복구(12초)보다 한참 짧아야 한다(모듈 머리말).
CREDENTIAL_DB_WAIT_S = 0.5
# heartbeat의 연결·읽기 단계 DB 대기. 단말기 heartbeat 제한 시간(2초)보다 짧아야 하고, 쓰기 단계는 서비스가 따로 1초로 줄인다.
HEARTBEAT_DB_WAIT_S = 0.5
# 동기화 완료 보고(I-11)의 DB 대기. 단말기 기본 제한 시간(10초)보다 짧아야 서버의 503이 단말기에 닿는다. 같거나 길면 단말기가
# 먼저 시간 초과가 나 재시도(A-07)한 보고가 서버에 남은 원래 요청과 겹친다(보고는 멱등이라 무해하지만 바쁜 서버의 부하만 는다).
SYNC_REPORT_DB_WAIT_S = 5.0
# 동기화 계획(I-08)의 DB 대기. 단말기 기본 제한 시간(10초)보다 짧아야 서버의 503이 단말기에 닿는다. 읽기 전용이라 실제로 기다릴 일은 드물다.
SYNC_PLAN_DB_WAIT_S = 5.0
# chunk 내려받기(I-09)의 DB 대기. 단말기 chunk 제한 시간(30초)보다 한참 짧아야 서버의 503이 닿는다. 읽기 전용이라 실제로 기다릴 일은 드물다.
SYNC_CHUNK_DB_WAIT_S = 5.0
# 오프라인 이력 업로드(P-14)의 DB 대기. 단말기 기본 제한 시간(10초)보다 짧아야 서버의 503이 단말기에 닿는다. 업로드는
# record_id로 멱등이라 503을 받은 단말기는 같은 묶음을 다시 보내면 된다.
OFFLINE_UPLOAD_DB_WAIT_S = 5.0
_MAX_DOC_ID = 2**63 - 1      # SQLite INTEGER 상한


class _BoundedBodyRoute(APIRoute):
    """본문이 MAX_OPEN_BODY_BYTES를 넘으면 FastAPI가 읽기 전에 413으로 거절하는 라우트(인증 없는 라우트용).

    Content-Length가 크면 바로 거절하고, 없거나 거짓인 요청(chunked)은 읽다가 넘는 순간 멈춘다. 읽은 본문은
    Request에 보관해 FastAPI가 같은 값을 다시 쓴다.
    """

    def get_route_handler(self):
        inner = super().get_route_handler()

        async def handler(request: Request) -> Response:
            too_large = error_response(
                413, ErrorCode.INVALID_INPUT, f"요청 본문이 너무 큽니다(최대 {MAX_OPEN_BODY_BYTES}바이트)."
            )
            declared = request.headers.get("content-length")
            # 정상 헤더(ASCII 숫자 19자리 이하)만 미리 비교한다. 그 밖의 값(비 ASCII 숫자 '²' 등은 isdigit()가 참이어도
            # int()가 못 읽고, 4300자리를 넘는 숫자열은 int()가 ValueError를 낸다)은 건너뛰고 아래 스트림 읽기가 상한을 지킨다.
            # 실서버(h11·httptools)는 이런 헤더를 먼저 400으로 거절하므로 직접 ASGI 호출·시험용 방어다.
            if (declared is not None and declared.isascii() and declared.isdigit() and len(declared) <= 19
                    and int(declared) > MAX_OPEN_BODY_BYTES):
                return too_large
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_OPEN_BODY_BYTES:
                    return too_large
                chunks.append(chunk)
            request._body = b"".join(chunks)
            return await inner(request)

        return handler


_INVALID_BODY = object()   # JSON이 아니거나 JSON이라고 밝히지 않은 본문. 어떤 모델로도 검증에 실패한다(422)


class _JsonBodyRoute(APIRoute):
    """인증이 있는 라우트용. 본문을 FastAPI가 해석하지 않고 JSON으로 읽어 request.state에 둔다(ISS-165 ②).

    FastAPI는 판(0.115 등)에 따라 `Body(None)` 매개변수를 라우트 함수보다 먼저 해석해, 토큰 없이 깨진 JSON을 보내면 401이
    아니라 422가 먼저 나갔다. 여기서는 해석 실패를 _INVALID_BODY로 남기기만 하고, 라우트가 인증한 뒤 `_json_body`로 꺼내
    검증하므로 판과 무관하게 인증이 먼저다. 본문이 없으면 None, Content-Type이 JSON이 아니거나 깨졌으면 _INVALID_BODY다.
    """

    def get_route_handler(self):
        inner = super().get_route_handler()

        async def handler(request: Request) -> Response:
            raw = await request.body()
            body: Any = None
            if raw:
                content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
                # FastAPI와 같게 대분류가 application인 JSON만 받는다(text/foo+json은 받지 않는다)
                if content_type == "application/json" or (
                    content_type.startswith("application/") and content_type.endswith("+json")
                ):
                    try:
                        body = json.loads(raw)
                    except (ValueError, RecursionError):
                        # ValueError: JSON 문법 오류·UnicodeDecodeError. RecursionError: 아주 깊은 중첩(인증 전에 500이 되지 않게)
                        body = _INVALID_BODY
                else:
                    body = _INVALID_BODY
            request.state.json_body = body
            return await inner(request)

        return handler


def _json_body(request: Request) -> Any:
    """_JsonBodyRoute가 읽어 둔 본문. 본문이 없으면 None, 읽을 수 없으면 _INVALID_BODY."""
    return getattr(request.state, "json_body", None)


def _canonical_id(text: str) -> int | None:
    """정규형 십진 정수(ASCII 숫자만, 부호·공백·선행 0 없음)를 1 이상 _MAX_DOC_ID 이하로 읽는다. 아니면 None.

    길이를 int() 전에 막는다: 4300자리를 넘는 숫자열은 int()가 ValueError를 내 422가 아니라 500이 된다.
    """
    if not 1 <= len(text) <= 19 or not (text.isascii() and text.isdigit()) or text[0] == "0":
        return None
    value = int(text)
    return value if value <= _MAX_DOC_ID else None


class _ChunkQuery(BaseModel):
    """chunk 내려받기 쿼리. 둘 다 필수다(단말기는 항상 보낸다). limit 상한은 오류가 아니라 S-34가 줄인다."""

    model_config = ConfigDict(extra="forbid")
    offset: int = Field(ge=0, le=_MAX_DOC_ID)    # 상한을 넘는 offset은 어차피 total을 넘어 빈 페이지이고, SQL 바인딩 OverflowError를 막는다
    limit: int = Field(ge=1)


router = APIRouter()
# 본문을 JSON으로 직접 읽는 인증 라우트(동기화 계획·완료 보고·질문 제출)는 여기에 단다. 파일 맨 아래에서 router에 합친다.
_json_router = APIRouter(route_class=_JsonBodyRoute)
# 인증 없는 라우트는 여기에 단다. 파일 맨 아래에서 router에 합친다(include_router가 라우트 종류를 그대로 옮긴다).
_open_router = APIRouter(route_class=_BoundedBodyRoute)


def _job_board(request: Request) -> Any:
    board = getattr(request.app.state, "query_jobs", None)
    if board is None:
        raise HTTPException(status_code=503, detail="내부망 질의가 준비되지 않았습니다.")
    return board


def _body_error(exc: ValidationError) -> str:
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(part) for part in first.get("loc", ())) or "본문"
    return f"요청 본문이 올바르지 않습니다: {where}: {first.get('msg', '형식 오류')}"


_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6   # 확장 코드(517 등)는 & 0xFF로 이 값이 된다
_REGISTER_SECRET_MISMATCH = "등록 비밀값이 일치하지 않습니다."
_NOT_ENCODABLE = "UTF-8로 나타낼 수 없는 문자가 있습니다."


def _is_db_busy(exc: sqlite3.OperationalError) -> bool:
    """다른 쓰기가 잠금을 쥐어 기다리다 포기한 오류인지(BUSY·LOCKED)."""
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)


@_open_router.post(api_paths.DEVICE_REGISTER, response_model=RegisterResponse)
def register_device(request: Request, body: Any = Body(None)) -> Any:
    """등록 요청(I-02). 토큰이 없는 라우트라 인증하지 않는다. 같은 device_id·reg_secret의 재요청은 현재 상태를 돌려준다.

    알려진 한계(설계서에 정해진 것이 없어 이번에는 구현하지 않았다. 이슈로 다룬다)
    - 서버: 요청 제한이 없다(본문 크기만 MAX_OPEN_BODY_BYTES로 막았다). 내부망의 누구나 PENDING 행을 계속 만들 수
      있고, 등록 때 보낸 device_name이 관리자 승인 화면에 그대로 보여 다른 단말기 이름을 사칭해 승인을 유도할 수
      있다. 요청이 몰리면 스레드풀과 DB 쓰기 잠금을 차지해 heartbeat(2초 제한)가 늦어질 수 있다. 완화 후보: PENDING
      개수 상한, 승인 화면에 등록 시각·device_id 일부를 함께 표시.
    - 단말기(D-15·D-16): 이 라우트의 401(등록 비밀값 불일치)을 받으면 DeviceIdentityStore가 등록 완료로 기록하지
      않고, ConnectionMonitor가 이를 "서버가 단말기 토큰을 받지 않는다"(_TOKEN_REJECTED_NOTE)로 안내한 채 5초마다 다시
      등록을 보낸다. 그때마다 아래 불일치 warning이 서버 로그에 쌓인다. message("등록 비밀값이 일치하지 않습니다.")로
      토큰 거절과 구분할 수 있으나 단말기는 message를 보지 않는다.
    """
    connect = getattr(request.app.state, "db_connection", None)
    if connect is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    try:
        payload = RegisterRequest.model_validate(body)
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    connection = None
    try:
        connection = connect()
        status = DeviceRegistryService(connection).request_registration(
            payload.device_id, payload.device_name, payload.reg_secret
        )
    except RegistrationSecretMismatch:
        logger.warning("단말기 등록 요청 거절(등록 비밀값 불일치): device_id=%s", payload.device_id)
        return error_response(401, ErrorCode.TOKEN_INVALID, _REGISTER_SECRET_MISMATCH)
    except UnicodeError:               # ValueError의 하위. stdlib 문구에 비밀값 위치·문자가 실리므로 고정 문구를 쓴다
        return error_response(422, ErrorCode.INVALID_INPUT, _NOT_ENCODABLE)
    except ValueError as exc:          # 서비스가 직접 만든 입력 오류 문구(입력값 자체는 없다)
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("단말기 등록 요청을 DB 잠금 때문에 처리하지 못했습니다")
        raise HTTPException(status_code=503, detail="서버가 바빠 등록을 처리하지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    logger.info("단말기 등록 요청: device_id=%s status=%s", payload.device_id, status.value)
    return RegisterResponse(status=status)


@_open_router.post(
    api_paths.DEVICE_CREDENTIAL,
    response_model=CredentialResponse,
    responses={
        401: {"model": ErrorResponse, "description": "등록 비밀값 불일치(TOKEN_INVALID)"},
        404: {"model": ErrorResponse, "description": "등록되지 않은 단말기(NOT_FOUND)"},
        413: {"model": ErrorResponse, "description": "본문이 너무 큼(INVALID_INPUT)"},
        422: {"model": ErrorResponse, "description": "형식 오류(INVALID_INPUT)"},
        503: {"description": "DB 쓰기 잠금 대기 초과 또는 서버 조립 전. {detail}"},
    },
)
def pickup_credential(device_id: str, request: Request, body: Any = Body(None)) -> Any:
    """토큰 수령(I-03). 토큰이 없는 라우트라 인증하지 않는다(reg_secret이 자격).

    누가 토큰을 받는지는 서비스 issue_credential이 정한다. 토큰 원문은 승인 뒤 첫 수령 응답에만 한 번 실린다.
    동기 def라 스레드풀에서 돈다(SQLite가 블로킹이다).

    알려진 한계: commit은 됐는데 응답이 단말기에 닿지 못하면 토큰을 잃는다(관리자 재설정으로 푼다). 비밀값 불일치
    요청 제한이 없다(reg_secret은 32자 이상 무작위라 추측은 어렵다). 404와 401이 device_id 존재 여부를 알려 주나
    설계서(8.1절)가 요구한 구분이고 device_id는 추측하기 어려운 UUID다.
    """
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    try:
        payload = CredentialRequest.model_validate(body)
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다.
        connection = connect_database(db_path, timeout=CREDENTIAL_DB_WAIT_S, check_same_thread=False)
        reply = DeviceRegistryService(connection).issue_credential(device_id, payload.reg_secret)
    except UnicodeError:               # ValueError의 하위. 입력 문자·위치가 문구에 실리므로 고정 문구를 쓴다
        return error_response(422, ErrorCode.INVALID_INPUT, _NOT_ENCODABLE)
    except ValueError as exc:          # 서비스가 만든 입력 오류 문구(입력값 자체는 없다). DB의 깨진 status도 여기로 온다
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except DeviceNotRegistered:
        return error_response(404, ErrorCode.NOT_FOUND, "등록되지 않은 단말기입니다.")
    except RegistrationSecretMismatch:
        # 틀린 비밀값 요청이 반복되면 로그가 쌓이므로 info로 둔다
        logger.info("토큰 수령 거절(등록 비밀값 불일치): device_id=%s", device_id)
        return error_response(401, ErrorCode.TOKEN_INVALID, _REGISTER_SECRET_MISMATCH)
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("토큰 수령을 DB 잠금 때문에 처리하지 못했습니다: device_id=%s", device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 토큰 수령을 처리하지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    logger.info(
        "토큰 수령: device_id=%s status=%s token_issued=%s", device_id, reply.status.value, reply.device_token is not None
    )
    return JSONResponse(reply.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.get(
    api_paths.DEVICE_HEARTBEAT,
    response_model=HeartbeatReply,
    responses={
        401: {"model": ErrorResponse, "description": "단말기 토큰 거절 또는 단말기 없음(TOKEN_INVALID)"},
        422: {"model": ErrorResponse, "description": "쿼리 형식 오류(INVALID_INPUT)"},
        503: {"description": "DB 잠금 대기 초과 또는 서버 조립 전. {detail}"},
    },
)
def device_heartbeat(request: Request) -> Any:
    """연결 확인(I-04). 단말기가 가진 db_version·applied_level을 받아 상태·동기화 필요·삭제 지시를 돌려준다.

    사용 중지(SUSPENDED) 단말기도 부를 수 있다(삭제 지시를 받아야 한다). 쿼리는 인증한 뒤에 검사한다. 응답은 계산·기록
    모두 DeviceRegistryService.record_heartbeat가 하며(last_seen_at 기록이 잠금으로 밀리면 서비스가 건너뛴다), 여기서는
    다시 판정하지 않는다. 인증 뒤에 단말기 레코드가 사라졌으면 404가 아니라 401 TOKEN_INVALID다. 단말기는 heartbeat의
    401에서 토큰 복구 → /credential 404 → 재등록으로 간다. 5초마다 오므로 성공 로그를 남기지 않는다.
    """
    try:
        # 인증도 기록·계산과 같이 짧게만 기다린다(ISS-175). 기본 연결은 10초까지 기다려 단말기 제한 시간을 넘긴다.
        device = authenticate_device(request, DeviceEndpoint.HEARTBEAT, db_wait_s=HEARTBEAT_DB_WAIT_S)
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.debug("heartbeat 인증을 DB 잠금 때문에 처리하지 못했습니다")
        raise HTTPException(status_code=503, detail="서버가 바빠 연결 확인을 처리하지 못했습니다.") from None
    if isinstance(device, JSONResponse):
        return device
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    try:
        report = HeartbeatQuery.model_validate(dict(request.query_params))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다. 기본 연결(10초)이 아니라 짧게 기다린다.
        connection = connect_database(db_path, timeout=HEARTBEAT_DB_WAIT_S, check_same_thread=False)
        reply = DeviceRegistryService(connection).record_heartbeat(device, report)
    except DeviceNotRegistered:
        return token_invalid_response()
    except ValueError as exc:          # 서비스가 만든 입력 오류 문구(범위 밖 db_version·applied_level)
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.debug("heartbeat를 DB 잠금 때문에 처리하지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 연결 확인을 처리하지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    return JSONResponse(reply.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@_json_router.post(
    api_paths.SYNC_PLAN,
    response_model=SyncPlan,
    responses={
        401: {"model": ErrorResponse, "description": "단말기 토큰 거절 또는 단말기 없음(TOKEN_INVALID)"},
        403: {"model": ErrorResponse, "description": "사용 중지 단말기(DEVICE_SUSPENDED)"},
        422: {"model": ErrorResponse, "description": "본문 형식 오류(INVALID_INPUT)"},
        503: {"description": "서버 임베딩 모델 설정 없음·DB 잠금 대기 초과·서버 조립 전. {detail}"},
    },
)
def request_sync_plan(request: Request) -> Any:
    """동기화 계획 요청(I-08). 단말기가 가진 문서 목록과 서버의 목표 목록을 대조한 계획을 돌려준다(상세설계서 5.7절).

    계산은 모두 SyncPlanner.plan_for(S-33)가 한다. 본문은 인증한 뒤에 검사하며, 그 검사 try는 model_validate 한 줄만 감싼다(plan_for
    안의 오류가 422로 둔갑하지 않게). 예외 변환은 모듈 머리말. 단말기가 삭제 대기(wipe_required)여도 ACTIVE면 정상 계획을 준다.

    알려진 한계: 서버 임베딩 모델 ID 설정이 채워지기 전(S-40)에는 모든 단말기가 503을 받는다. 계획 계약 검사 실패(RuntimeError)는
    그 등급 단말기 전체에 500이다. 요청 제한과 본문 상한이 없다(인증 뒤 호출이고 doc_ids가 문서 수만큼 커진다).
    """
    device = authenticate_device(request, DeviceEndpoint.SYNC)
    if isinstance(device, JSONResponse):
        return device
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    try:
        report = SyncPlanRequest.model_validate(_json_body(request))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다.
        connection = connect_database(db_path, timeout=SYNC_PLAN_DB_WAIT_S, check_same_thread=False)
        plan = SyncPlanner(connection).plan_for(device, report)
    except DeviceNotRegistered:
        return token_invalid_response()
    except DeviceSuspended:
        return device_suspended_response()
    except SyncPlanUnavailable as exc:
        logger.warning("동기화 계획을 만들 수 없습니다: device_id=%s: %s", device.device_id, exc)
        raise HTTPException(status_code=503, detail="서버가 동기화 계획을 만들 준비가 되지 않았습니다.") from None
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("동기화 계획을 DB 잠금 때문에 만들지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 동기화 계획을 만들지 못했습니다.") from None
    except RuntimeError as exc:        # 계획 계약 검사 실패(데이터 이상). 500으로 두되 원인을 남긴다
        logger.error("동기화 계획 계약 검사에 실패했습니다: device_id=%s: %s", device.device_id, exc)
        raise
    finally:
        if connection is not None:
            connection.close()
    return JSONResponse(plan.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.get(
    api_paths.SYNC_CHUNKS,
    responses={
        200: {"content": {"application/json": {}}, "description": "ChunkPage(gzip JSON, Content-Encoding: gzip)"},
        401: {"model": ErrorResponse, "description": "단말기 토큰 거절 또는 단말기 없음(TOKEN_INVALID)"},
        403: {"model": ErrorResponse, "description": "사용 중지 단말기(DEVICE_SUSPENDED)"},
        404: {"model": ErrorResponse, "description": "줄 수 없는 문서(NOT_FOUND, 사유 구분 없음)"},
        422: {"model": ErrorResponse, "description": "경로·쿼리 형식 오류(INVALID_INPUT)"},
        503: {"description": "DB 잠금 대기 초과·서버 조립 전. {detail}"},
    },
)
def download_chunks(doc_id: str, request: Request) -> Any:
    """chunk 페이지 내려받기(I-09). 문서 하나의 chunk를 offset번째부터 최대 limit개 gzip JSON(ChunkPage)으로 돌려준다.

    계산·권한 확인은 모두 ChunkPackageExporter.export_page(S-34)가 한다(그 요청에서 다시 읽은 현재 등급, Vector DB 읽기 전후 두 번 확인).
    여기서는 입력 검사·예외 변환·응답 조립만 한다. 변환표와 알려진 한계는 모듈 머리말.
    """
    device = authenticate_device(request, DeviceEndpoint.SYNC)
    if isinstance(device, JSONResponse):
        return device
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        logger.warning("chunk 내려받기: database_path가 조립되지 않았습니다")
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    vector_store = getattr(request.app.state, "vector_store", None)
    if vector_store is None:
        logger.warning("chunk 내려받기: vector_store가 조립되지 않았습니다")
        raise HTTPException(status_code=503, detail="서버 chunk 저장소가 준비되지 않았습니다.")
    doc = _canonical_id(doc_id)
    if doc is None:
        return error_response(422, ErrorCode.INVALID_INPUT, "doc_id는 1 이상의 정수여야 합니다.")
    try:
        query = _ChunkQuery.model_validate(dict(request.query_params))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    connection = None
    try:
        # 연결을 여는 중과 export_page 안의 BEGIN에서 나는 BUSY도 아래 503 판정을 거친다.
        connection = connect_database(db_path, timeout=SYNC_CHUNK_DB_WAIT_S, check_same_thread=False)
        page = ChunkPackageExporter(connection, vector_store).export_page(device, doc, query.offset, query.limit)
    except DeviceNotRegistered:
        return token_invalid_response()
    except DeviceSuspended:
        return device_suspended_response()
    except ChunkNotAvailable as exc:
        logger.info("chunk 내려받기 거절(404): device_id=%s doc_id=%s", device.device_id, doc)
        return error_response(404, ErrorCode.NOT_FOUND, str(exc))
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("chunk 내려받기를 DB 잠금 때문에 처리하지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 chunk를 내려보내지 못했습니다.") from None
    except (ValueError, RuntimeError) as exc:   # 요청 값은 위에서 검사했으므로 데이터 이상이다. 500으로 두되 원인을 남긴다
        logger.error("chunk 내려받기 실패: device_id=%s doc_id=%s: %s", device.device_id, doc, exc)
        raise
    finally:
        if connection is not None:
            connection.close()
    return Response(
        content=encode_page_gzip(page),
        media_type="application/json",
        headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"},
    )


@router.get(
    api_paths.SYNC_RULES,
    responses={
        200: {"model": RuleBundle, "description": "규칙 묶음(RuleBundle). 보관된 버전이면 옛 버전도 준다"},
        401: {"model": ErrorResponse, "description": "단말기 토큰 거절(TOKEN_INVALID)"},
        403: {"model": ErrorResponse, "description": "사용 중지 단말기(DEVICE_SUSPENDED)"},
        404: {"model": ErrorResponse, "description": "그 버전의 규칙 묶음 파일이 없음(NOT_FOUND)"},
        422: {"model": ErrorResponse, "description": "version 형식 오류(INVALID_INPUT)"},
        503: {"description": "서버 조립 전(인증기·규칙 서비스 없음). {detail}"},
    },
)
def download_rules(version: str, request: Request) -> Any:
    """규칙 묶음 내려받기(I-10). 동기화 계획(I-08)이 가리킨 버전의 묶음을 RuleBundle JSON으로 돌려준다.

    파일 읽기와 검증은 모두 RuleBundleService.bundle(S-32)이 한다. 여기서는 인증·입력 검사·예외 변환·응답 조립만 한다. DB 연결은 열지 않는다.
    """
    device = authenticate_device(request, DeviceEndpoint.SYNC)
    if isinstance(device, JSONResponse):
        return device
    service = getattr(request.app.state, "rule_bundle_service", None)
    if service is None:
        logger.warning("규칙 묶음 내려받기: rule_bundle_service가 조립되지 않았습니다")
        raise HTTPException(status_code=503, detail="서버 규칙 저장소가 준비되지 않았습니다.")
    number = parse_rules_version(version)
    if number is None:
        return error_response(422, ErrorCode.INVALID_INPUT, "version은 1 이상의 정수여야 합니다.")
    try:
        bundle = service.bundle(number)
    except (OSError, ValueError, RuntimeError) as exc:   # 사전 내용은 서비스가 메시지에 넣지 않는다. 파일 이름은 운영자에게 필요하다
        logger.error("규칙 묶음 내려받기 실패: device_id=%s version=%s: %s", device.device_id, number, exc)
        raise
    if bundle is None:
        # 계획이 가리키는 버전의 파일은 항상 있어야 한다. 없으면 파일이 지워지거나 잃은 것이라 info가 아니라 warning이다
        logger.warning("규칙 묶음 내려받기 거절(404): device_id=%s version=%s", device.device_id, number)
        return error_response(404, ErrorCode.NOT_FOUND, "해당 버전의 규칙 묶음이 없습니다.")
    if not isinstance(bundle, RuleBundle) or bundle.version != number:
        logger.error("규칙 묶음 서비스가 요청과 다른 묶음을 돌려줬습니다: device_id=%s version=%s", device.device_id, number)
        raise RuntimeError("RuleBundleService.bundle이 요청한 버전의 RuleBundle을 돌려주지 않았습니다.")
    return JSONResponse(bundle.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@_json_router.post(
    api_paths.SYNC_COMPLETE,
    status_code=204,
    responses={
        401: {"model": ErrorResponse, "description": "단말기 토큰 거절(TOKEN_INVALID)"},
        403: {"model": ErrorResponse, "description": "사용 중지 단말기의 동기화 보고(DEVICE_SUSPENDED)"},
        422: {"model": ErrorResponse, "description": "본문 형식 오류(INVALID_INPUT)"},
        503: {"description": "DB 잠금 대기 초과 또는 서버 조립 전. {detail}"},
    },
)
def report_sync_complete(request: Request) -> Response:
    """동기화 완료 보고(I-11). wiped=true면 사용 중지 단말기의 전체 삭제 완료 보고다.

    endpoint(WIPE_REPORT/SYNC_REPORT)가 본문의 wiped에 달려 있어 본문을 먼저 검사하고 인증한다. 그래서 토큰도 틀리고
    본문도 틀린 요청은 401이 아니라 422가 먼저 나간다(의도된 한계. device_auth.py 머리말). 기록 여부(낡은·중복·삭제
    지시 중·사용 중지·없는 단말기의 보고는 무시)는 DeviceRegistryService.record_sync_complete가 정하고, 어느 쪽이든
    204다(멱등). doc_count는 저장하지 않아 버린다. 요청마다 새 연결을 열고 닫으며 성공 로그는 서비스가 남긴다.

    알려진 한계: 순서 번호가 없어 늦게 온 옛 보고가 최신 기록을 덮을 수 있다(서비스 문서). 무시된 보고도 204라 단말기는
    성공으로 안다(삭제는 heartbeat의 wipe_required로 이어진다). DB 잠금은 기본 대기(10초)만큼 기다린다: 보고는 멱등이고
    못 보내면 단말기가 다시 보낸다(wiped=false는 보류 보고 재전송, wiped=true는 heartbeat의 삭제 지시로 다시 지우고 보고).
    """
    try:
        payload = SyncCompleteRequest.model_validate(_json_body(request))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    device = authenticate_device(
        request, DeviceEndpoint.WIPE_REPORT if payload.wiped else DeviceEndpoint.SYNC_REPORT
    )
    if isinstance(device, JSONResponse):
        return device
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다.
        connection = connect_database(db_path, timeout=SYNC_REPORT_DB_WAIT_S, check_same_thread=False)
        DeviceRegistryService(connection).record_sync_complete(
            device.device_id,
            db_version=payload.db_version,
            applied_level=payload.applied_level,
            wiped=payload.wiped,
            wipe_seq=payload.wipe_seq,
        )
    except ValueError as exc:          # 서비스가 만든 입력 오류 문구(범위 밖 db_version·applied_level·wipe_seq)
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("동기화 완료 보고를 DB 잠금 때문에 처리하지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 동기화 완료 보고를 처리하지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    return Response(status_code=204)


@_json_router.post(api_paths.QUERIES, status_code=202, response_model=QuerySubmitResponse)
def submit_query(request: Request) -> Any:
    """질문 제출(I-05). 처리는 질의 처리 풀이 하고, 여기서는 job_id만 돌려준다.

    본문(QuerySubmitRequest)은 인증한 뒤에 검사한다. FastAPI가 먼저 검사하면 토큰 없는 요청에도 검증 상세를 준다.
    """
    device = authenticate_device(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    board = _job_board(request)
    try:
        payload = QuerySubmitRequest.model_validate(_json_body(request))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    try:
        job_id = board.submit(device, payload.question, payload.client_query_id)
    except InvalidQuery as exc:        # 공백뿐인 질문, 같은 client_query_id로 다른 질문
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except TooManyQueries as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except RuntimeError:               # 서버를 끄는 중(작업판이 닫힘)
        logger.warning("질의 작업판이 닫혀 질문을 받지 못했습니다")
        raise HTTPException(status_code=503, detail="서버가 종료 중입니다.") from None
    return QuerySubmitResponse(job_id=job_id)


@router.get(api_paths.QUERY_JOB, response_model=QueryJobResponse)
def get_query_job(job_id: str, request: Request) -> Any:
    """진행 단계와 결과(I-06). 결과는 8.2절 형식(QueryResultBody)이다."""
    device = authenticate_device(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    view = _job_board(request).status(job_id, device)
    if view is None:
        return error_response(404, ErrorCode.NOT_FOUND, "질의 작업이 없거나 보관 시간이 지났습니다.")
    result = QueryResultBody.from_domain(view.result) if view.result is not None else None
    fail_reason = view.fail_reason.value if view.fail_reason is not None else None   # FAILED의 원인(ISS-147 ③)
    return QueryJobResponse(status=view.status, stage=view.stage, result=result, fail_reason=fail_reason)


@router.delete(api_paths.QUERY_JOB, status_code=204)
def cancel_query_job(job_id: str, request: Request) -> Response:
    """작업 취소(I-07)."""
    device = authenticate_device(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    if not _job_board(request).cancel(job_id, device):
        return error_response(404, ErrorCode.NOT_FOUND, "질의 작업이 없거나 보관 시간이 지났습니다.")
    return Response(status_code=204)


# ---------------------------------------------------------------- 사후 검증 (FR-25, FR-26)

@_json_router.post(api_paths.OFFLINE_RECORDS, response_model=OfflineRecordsResponse)
def upload_offline_records(request: Request) -> Any:
    """오프라인 이력 업로드(P-14). 본문 OfflineRecordsRequest(최대 50건) → accepted, duplicates.

    인증(DeviceEndpoint.OFFLINE_RECORDS) → 본문 검사(422) → OfflineRecordReceiver.receive_batch(요청마다 새 연결).
    접수기의 ValueError는 422 INVALID_INPUT, DB 잠금 대기 초과는 503. 새 건이 있으면 app.state.post_verification_worker의
    notify를 접수기의 on_queued로 넘긴다(워커가 없으면 넘기지 않는다).
    """
    device = authenticate_device(request, DeviceEndpoint.OFFLINE_RECORDS)
    if isinstance(device, JSONResponse):
        return device
    try:
        payload = OfflineRecordsRequest.model_validate(_json_body(request))
    except ValidationError as exc:
        return error_response(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    worker = getattr(request.app.state, "post_verification_worker", None)
    on_queued = getattr(worker, "notify", None) if worker is not None else None
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다.
        connection = connect_database(db_path, timeout=OFFLINE_UPLOAD_DB_WAIT_S, check_same_thread=False)
        receipt = OfflineRecordReceiver(connection, on_queued=on_queued).receive_batch(device, payload.records)
    except ValueError as exc:          # 접수기가 만든 입력 오류 문구(ERROR 모드·답변/보류 불일치·등급 범위 등)
        return error_response(422, ErrorCode.INVALID_INPUT, str(exc))
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("오프라인 이력을 DB 잠금 때문에 받지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 오프라인 이력을 받지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    return OfflineRecordsResponse(accepted=list(receipt.accepted), duplicates=list(receipt.duplicates))


@router.get(api_paths.POST_VERIFICATIONS, response_model=PostVerificationPage)
def get_post_verifications(request: Request, cursor: str | None = None) -> Any:
    """판정 결과 수신(P-15). 쿼리 cursor(선택) → results, next_cursor.

    인증(DeviceEndpoint.POST_VERIFICATIONS) → PostVerificationReporter.results_for(device, cursor)(요청마다 새 연결).
    DB 잠금 대기 초과는 503. 응답에 Cache-Control: no-store.

    커서 해석·전달 확인·권한 재확인 숨김은 모두 리포터가 한다(깨진 커서도 422가 아니라 처음부터 돌려준다).
    전달 확인을 찍으므로 쓰기 잠금을 잡는다. DB 대기는 단말기 기본 제한 시간(10초)보다 짧은 5초다.
    """
    from ondevice_rag.server.verification.post_verification_reporter import PostVerificationReporter

    db_wait_s = 5.0
    device = authenticate_device(request, DeviceEndpoint.POST_VERIFICATIONS)
    if isinstance(device, JSONResponse):
        return device
    db_path = getattr(request.app.state, "database_path", None)
    if db_path is None:
        raise HTTPException(status_code=503, detail="서버 DB가 준비되지 않았습니다.")
    connection = None
    try:
        # 연결을 여는 중의 BUSY도 아래 503 판정을 거치도록 try 안에서 연다.
        connection = connect_database(db_path, timeout=db_wait_s, check_same_thread=False)
        page = PostVerificationReporter(connection).results_for(device, cursor)
    except sqlite3.OperationalError as exc:
        if not _is_db_busy(exc):
            raise
        logger.warning("판정 결과를 DB 잠금 때문에 보내지 못했습니다: device_id=%s", device.device_id)
        raise HTTPException(status_code=503, detail="서버가 바빠 판정 결과를 보내지 못했습니다.") from None
    finally:
        if connection is not None:
            connection.close()
    return JSONResponse(page.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


router.include_router(_open_router)
router.include_router(_json_router)
