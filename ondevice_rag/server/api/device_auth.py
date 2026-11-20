"""단말기 API 공통 토큰 인증 (체크리스트 I-42, 상세설계서 5.5절·6.3절·8.1절).

등록 요청(I-02)과 토큰 수령(I-03)을 뺀 모든 단말기 API 라우트가 `authenticate_device(request, endpoint)` 하나로
`Authorization: Bearer <단말기 토큰>`을 확인한다. 라우트마다 헤더 파싱·오류 변환을 따로 만들지 않는다.

계약
- 성공하면 인증기가 돌려준 단말기 정보(DeviceIdentity)를, 실패하면 오류 응답(JSONResponse)을 돌려준다.
  호출한 라우트는 `isinstance(result, JSONResponse)`이면 그대로 돌려준다.
- 실패는 모두 본문 `{"code": ..., "message": ...}` 형식이다. 헤더 없음·scheme이 Bearer가 아님(대소문자 무시)·토큰이 빔·
  모르는 토큰은 401 TOKEN_INVALID, 사용 중지 단말기가 허용되지 않은 API를 부르면 403 DEVICE_SUSPENDED.
  FastAPI 기본 오류(HTTPBearer의 403 {"detail": ...})를 쓰지 않는다. 단말기는 본문 code로 토큰 거절을 구분해 토큰 복구를
  시작하므로 형식이 다르면 복구가 시작되지 않는다(code=None).
- 빈 토큰과 토큰 앞뒤 공백은 인증기에 넘기기 전에 거른다·다듬는다(scheme과 토큰 사이 공백·탭은 여러 개여도 된다. 구분자는 str.split()의 공백 기준이라 ··  등도 포함한다).
  토큰 안의 공백("Bearer a b")은 그대로 인증기에 넘겨 같은 401이 된다.
- 인증기가 없으면(S-40 전) 503이다. 인증 실패가 아니므로 이것만 {code, message}가 아닌 {"detail": ...}이고, 헤더가 없거나
  틀려도 401보다 먼저 503이다. 인증기가 `code`(TOKEN_INVALID·DEVICE_SUSPENDED) 속성이 있는 예외를 올리면 그 예외 문구가
  응답 message로 나가므로 문구에 비밀값을 넣지 않는다. 그 밖의 인증기 예외는 그대로 올라가 500이 된다(ISS-145).
- 인증기는 여러 요청 스레드에서 동시에 불리므로 PerRequestDeviceTokenVerifier로 감싼 것을 app.state.device_token_verifier에
  둔다(create_app이 그대로 넣은 DeviceTokenVerifier는 거절한다).

endpoint 고르기(DeviceEndpoint): 사용 중지 단말기는 HEARTBEAT·WIPE_REPORT만 쓸 수 있다.
- GET /devices/me/heartbeat → HEARTBEAT.
  heartbeat 라우트는 인증 뒤 DeviceRegistryService.record_heartbeat가 DeviceNotRegistered를 올리면 404가 아니라 401
  TOKEN_INVALID로 바꾼다(단말기는 heartbeat의 401에서 토큰 복구 → /credential 404 → 재등록으로 간다).
- POST /sync/complete → 본문(SyncCompleteRequest)을 읽은 뒤 `WIPE_REPORT if body.wiped else SYNC_REPORT`로 라우트 안에서
  부른다. 그래서 토큰도 틀리고 본문도 틀린 요청은 401이 아니라 422가 먼저 나올 수 있다(의도된 한계).
- POST /sync/plan, GET /sync/documents/.../chunks, GET /sync/rules/... → SYNC.
- 질의 3개 → QUERY, POST /offline-records → OFFLINE_RECORDS, GET /post-verifications → POST_VERIFICATIONS.
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from ondevice_rag.ragcore.domain.api_schemas import ERROR_HTTP_STATUS, ErrorResponse
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.server.devices.device_token_verifier import (
    DeviceEndpoint,
    DeviceSuspended,
    DeviceTokenInvalid,
    PerRequestDeviceTokenVerifier,
)

_AUTH_ERROR_CODES = (ErrorCode.TOKEN_INVALID, ErrorCode.DEVICE_SUSPENDED)
_AUTH_ERROR_MESSAGES = {
    ErrorCode.TOKEN_INVALID: "단말기 토큰이 없거나 맞지 않습니다.",
    ErrorCode.DEVICE_SUSPENDED: "사용 중지된 단말기입니다.",
}


def error_response(status_code: int, code: ErrorCode, message: str) -> JSONResponse:
    """8.1절 오류 형식 {code, message}."""
    body = ErrorResponse(code=code, message=message)
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def _auth_error(code: ErrorCode, message: str | None = None) -> JSONResponse:
    return error_response(ERROR_HTTP_STATUS[code], code, message or _AUTH_ERROR_MESSAGES[code])


def token_invalid_response() -> JSONResponse:
    """인증 뒤에 단말기가 없어졌음을 알릴 때 쓰는 401 TOKEN_INVALID(토큰 거절과 같은 문구). heartbeat 라우트가 쓴다."""
    return _auth_error(ErrorCode.TOKEN_INVALID)


def device_suspended_response() -> JSONResponse:
    """인증 뒤에 단말기가 사용 중지됐음을 알릴 때 쓰는 403 DEVICE_SUSPENDED(인증기의 거절과 같은 문구). 동기화 라우트가 쓴다."""
    return _auth_error(ErrorCode.DEVICE_SUSPENDED)


def bearer_token(request: Request) -> str | None:
    """Authorization 헤더에서 토큰을 꺼낸다. 헤더가 없거나 scheme이 Bearer가 아니거나 토큰이 비면 None."""
    header = request.headers.get("authorization")
    if not header:
        return None
    parts = header.split(None, 1)          # 공백·탭이 여러 개여도 scheme과 나머지로 나눈다
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def authenticate_device(request: Request, endpoint: DeviceEndpoint, *, db_wait_s: float | None = None) -> Any:
    """단말기를 확인한다. 성공하면 단말기 정보, 실패하면 오류 응답(JSONResponse)을 돌려준다.

    db_wait_s는 인증 때 DB 잠금을 기다리는 시간(초)이다. PerRequestDeviceTokenVerifier에만 전달하며(다른 인증기는
    인자를 받지 않는다) 기다리다 포기한 sqlite3.OperationalError는 그대로 올라간다(ISS-175)."""
    verifier = getattr(request.app.state, "device_token_verifier", None)
    if verifier is None:
        raise HTTPException(status_code=503, detail="단말기 인증이 준비되지 않았습니다.")
    token = bearer_token(request)
    if token is None:
        return _auth_error(ErrorCode.TOKEN_INVALID, "단말기 토큰이 없습니다.")
    try:
        if db_wait_s is not None and isinstance(verifier, PerRequestDeviceTokenVerifier):
            device = verifier.authenticate(token, endpoint, db_wait_s=db_wait_s)
        else:
            device = verifier.authenticate(token, endpoint)
    except DeviceTokenInvalid:
        return _auth_error(ErrorCode.TOKEN_INVALID)
    except DeviceSuspended:
        return _auth_error(ErrorCode.DEVICE_SUSPENDED)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code in _AUTH_ERROR_CODES:
            return _auth_error(ErrorCode(code), str(exc) or None)
        raise
    if device is None:                     # 인증기가 예외 대신 None으로 실패를 알리는 경우도 거절한다
        return _auth_error(ErrorCode.TOKEN_INVALID)
    return device
