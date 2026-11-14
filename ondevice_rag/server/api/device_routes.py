"""단말기용 API (상세설계서 8.1절·8.2절).

지금은 내부망 질의 3개만 있다(체크리스트 I-05~I-07). 등록·heartbeat·동기화·오프라인 이력 API(I-02~I-04, I-08~I-11)는
각 담당이 같은 router에 더한다.

- POST   /api/v1/queries           질문 제출 → 202 {job_id}                       (I-05)
- GET    /api/v1/queries/{job_id}  진행 단계와 결과 → {status, stage, result}     (I-06)
- DELETE /api/v1/queries/{job_id}  작업 취소 → 204                              (I-07)

인증(S-28 DeviceTokenVerifier):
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

요청 본문은 인증한 뒤에 검사한다(토큰 없는 요청은 본문과 상관없이 401). 본문 오류는 {code, message} 형식의
422 INVALID_INPUT이다. 다만 JSON으로 읽을 수 없는 본문은 FastAPI가 먼저 기본 형식 422로 거절한다.

{code, message} 형식이 아닌 응답(ErrorCode에 해당 코드가 없음): 인증기나 질의 작업판이 조립되지 않았거나(S-40 전)
서버를 끄는 중이면 503, 한 단말기의 진행 작업이 상한에 닿으면 429 ({"detail": …}).
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    ERROR_HTTP_STATUS,
    ErrorResponse,
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitRequest,
    QuerySubmitResponse,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.server.devices.device_token_verifier import (
    DeviceEndpoint,
    DeviceSuspended,
    DeviceTokenInvalid,
)
from ondevice_rag.server.query.query_job_board import InvalidQuery, TooManyQueries

logger = logging.getLogger(__name__)

router = APIRouter()

_AUTH_ERROR_CODES = (ErrorCode.TOKEN_INVALID, ErrorCode.DEVICE_SUSPENDED)
_AUTH_ERROR_MESSAGES = {
    ErrorCode.TOKEN_INVALID: "단말기 토큰이 없거나 맞지 않습니다.",
    ErrorCode.DEVICE_SUSPENDED: "사용 중지된 단말기입니다.",
}


def _error(status_code: int, code: ErrorCode, message: str) -> JSONResponse:
    body = ErrorResponse(code=code, message=message)
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def _auth_error(code: ErrorCode, message: str | None = None) -> JSONResponse:
    return _error(ERROR_HTTP_STATUS[code], code, message or _AUTH_ERROR_MESSAGES[code])


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def _authenticate(request: Request, endpoint: DeviceEndpoint) -> Any:
    """단말기를 확인한다. 성공하면 단말기 정보, 실패하면 오류 응답(JSONResponse)을 돌려준다."""
    verifier = getattr(request.app.state, "device_token_verifier", None)
    if verifier is None:
        raise HTTPException(status_code=503, detail="단말기 인증이 준비되지 않았습니다.")
    token = _bearer_token(request)
    if token is None:
        return _auth_error(ErrorCode.TOKEN_INVALID, "단말기 토큰이 없습니다.")
    try:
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
    if device is None:                 # 인증기가 예외 대신 None으로 실패를 알리는 경우도 거절한다
        return _auth_error(ErrorCode.TOKEN_INVALID)
    return device


def _job_board(request: Request) -> Any:
    board = getattr(request.app.state, "query_jobs", None)
    if board is None:
        raise HTTPException(status_code=503, detail="내부망 질의가 준비되지 않았습니다.")
    return board


def _body_error(exc: ValidationError) -> str:
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(part) for part in first.get("loc", ())) or "본문"
    return f"요청 본문이 올바르지 않습니다: {where}: {first.get('msg', '형식 오류')}"


@router.post(api_paths.QUERIES, status_code=202, response_model=QuerySubmitResponse)
def submit_query(request: Request, body: Any = Body(None)) -> Any:
    """질문 제출(I-05). 처리는 질의 처리 풀이 하고, 여기서는 job_id만 돌려준다.

    본문(QuerySubmitRequest)은 인증한 뒤에 검사한다. FastAPI가 먼저 검사하면 토큰 없는 요청에도 검증 상세를 준다.
    """
    device = _authenticate(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    board = _job_board(request)
    try:
        payload = QuerySubmitRequest.model_validate(body)
    except ValidationError as exc:
        return _error(422, ErrorCode.INVALID_INPUT, _body_error(exc))
    try:
        job_id = board.submit(device, payload.question, payload.client_query_id)
    except InvalidQuery as exc:        # 공백뿐인 질문, 같은 client_query_id로 다른 질문
        return _error(422, ErrorCode.INVALID_INPUT, str(exc))
    except TooManyQueries as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except RuntimeError:               # 서버를 끄는 중(작업판이 닫힘)
        logger.warning("질의 작업판이 닫혀 질문을 받지 못했습니다")
        raise HTTPException(status_code=503, detail="서버가 종료 중입니다.") from None
    return QuerySubmitResponse(job_id=job_id)


@router.get(api_paths.QUERY_JOB, response_model=QueryJobResponse)
def get_query_job(job_id: str, request: Request) -> Any:
    """진행 단계와 결과(I-06). 결과는 8.2절 형식(QueryResultBody)이다."""
    device = _authenticate(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    view = _job_board(request).status(job_id, device)
    if view is None:
        return _error(404, ErrorCode.NOT_FOUND, "질의 작업이 없거나 보관 시간이 지났습니다.")
    result = QueryResultBody.from_domain(view.result) if view.result is not None else None
    return QueryJobResponse(status=view.status, stage=view.stage, result=result)


@router.delete(api_paths.QUERY_JOB, status_code=204)
def cancel_query_job(job_id: str, request: Request) -> Response:
    """작업 취소(I-07)."""
    device = _authenticate(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    if not _job_board(request).cancel(job_id, device):
        return _error(404, ErrorCode.NOT_FOUND, "질의 작업이 없거나 보관 시간이 지났습니다.")
    return Response(status_code=204)
