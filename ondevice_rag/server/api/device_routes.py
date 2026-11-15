"""단말기용 API (상세설계서 8.1절·8.2절).

지금은 단말기 등록 요청 1개(I-02)와 내부망 질의 3개(I-05~I-07)가 있다. 토큰 수령·heartbeat·동기화·오프라인 이력
API(I-03·I-04, I-08~I-11)는 각 담당이 같은 router에 더한다.

- POST   /api/v1/devices/register  등록 요청 → 200 {status}                       (I-02, 토큰 인증 없음)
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

요청 본문은 인증한 뒤에 검사한다(토큰 없는 요청은 본문과 상관없이 401). 본문 오류는 {code, message} 형식의
422 INVALID_INPUT이다. 다만 JSON으로 읽을 수 없는 본문은 FastAPI가 먼저 기본 형식 422로 거절한다.

{code, message} 형식이 아닌 응답(ErrorCode에 해당 코드가 없음): 인증기나 질의 작업판이 조립되지 않았거나(S-40 전)
서버를 끄는 중이면 503, 한 단말기의 진행 작업이 상한에 닿으면 429 ({"detail": …}).
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitRequest,
    QuerySubmitResponse,
    RegisterRequest,
    RegisterResponse,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.server.api.device_auth import authenticate_device, error_response
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService, RegistrationSecretMismatch
from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint
from ondevice_rag.server.query.query_job_board import InvalidQuery, TooManyQueries

logger = logging.getLogger(__name__)

router = APIRouter()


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


@router.post(api_paths.DEVICE_REGISTER, response_model=RegisterResponse)
def register_device(request: Request, body: Any = Body(None)) -> Any:
    """등록 요청(I-02). 토큰이 없는 라우트라 인증하지 않는다. 같은 device_id·reg_secret의 재요청은 현재 상태를 돌려준다.

    알려진 한계(설계서에 정해진 것이 없어 이번에는 구현하지 않았다. 이슈로 다룬다)
    - 서버: 요청 제한이 없다. 내부망의 누구나 PENDING 행을 계속 만들 수 있고, 본문 크기 제한도 없다. 등록 때 보낸
      device_name이 관리자 승인 화면에 그대로 보여 다른 단말기 이름을 사칭해 승인을 유도할 수 있다. 요청이 몰리면
      스레드풀과 DB 쓰기 잠금을 차지해 heartbeat(2초 제한)가 늦어질 수 있다. 완화 후보: PENDING 개수 상한, 본문
      크기 제한, 승인 화면에 등록 시각·device_id 일부를 함께 표시.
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


@router.post(api_paths.QUERIES, status_code=202, response_model=QuerySubmitResponse)
def submit_query(request: Request, body: Any = Body(None)) -> Any:
    """질문 제출(I-05). 처리는 질의 처리 풀이 하고, 여기서는 job_id만 돌려준다.

    본문(QuerySubmitRequest)은 인증한 뒤에 검사한다. FastAPI가 먼저 검사하면 토큰 없는 요청에도 검증 상세를 준다.
    """
    device = authenticate_device(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    board = _job_board(request)
    try:
        payload = QuerySubmitRequest.model_validate(body)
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
    return QueryJobResponse(status=view.status, stage=view.stage, result=result)


@router.delete(api_paths.QUERY_JOB, status_code=204)
def cancel_query_job(job_id: str, request: Request) -> Response:
    """작업 취소(I-07)."""
    device = authenticate_device(request, DeviceEndpoint.QUERY)
    if isinstance(device, JSONResponse):
        return device
    if not _job_board(request).cancel(job_id, device):
        return error_response(404, ErrorCode.NOT_FOUND, "질의 작업이 없거나 보관 시간이 지났습니다.")
    return Response(status_code=204)
