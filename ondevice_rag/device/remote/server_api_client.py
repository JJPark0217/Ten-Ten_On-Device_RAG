"""서버 API 호출 클라이언트 (상세설계서 8.1절, 체크리스트 D-10).

단말기에서 서버로 가는 모든 HTTPS 요청의 공통 처리를 맡는다: 서버 주소, 토큰 헤더, 요청별 제한 시간,
오류 응답·연결 오류를 예외로 변환, 응답 본문 검증. 개별 API 메서드(D-11~D-14)는 _call 한 줄로 만든다.

예외 (device/models.py):
    ServerUnreachable   연결 실패
    ServerTimeout       제한 시간 안에 응답 없음
    ServerApiError      서버의 오류 응답, 또는 응답 본문 해석 실패
    DeviceRejected      403 DEVICE_SUSPENDED (ServerApiError의 하위)

잘못된 인자는 요청 모델을 만드는 메서드에서만 클라이언트가 먼저 잡는다
(register_device, pickup_credential, heartbeat, submit_query. 예: heartbeat(db_version=None), submit_query("")).
요청 모델 검증에서 pydantic ValidationError(ValueError의 하위)로 올라오며, 서버와 통신하기 전에 나는
프로그램 오류라서 위 예외로 감싸지 않는다. 연결 문제만 처리하는 호출 측은 ServerUnreachable·ServerTimeout만
잡고, 이 오류는 잡지 않고 그대로 올라가게 둔다.
요청 모델을 거치지 않는 인자(poll_query·cancel_query의 job_id, download_rule_bundle의 version,
download_chunk_page의 offset·limit)는 클라이언트가 검사하지 않고 그대로 보낸다. 값이 잘못되면 서버가
거절한 응답이 ServerApiError(404·422 등)로 올라온다. request_sync_plan·report_sync_complete는 호출 측이
만든 요청 모델을 받으므로, 그 모델을 만드는 쪽에서 ValidationError가 난다.

아직 비워 둔 것:
    - 인증서 고정(A-05): verify에 인증서 경로를 넘기면 httpx가 그 인증서만 신뢰한다.
    - 재시도(A-07): _send_once를 호출하는 자리(_request)에 정책을 끼운다. 지금은 한 번만 보낸다.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ondevice_rag.device.models import (
    DeviceRejected,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    ChunkPage,
    CredentialRequest,
    CredentialResponse,
    ErrorResponse,
    HeartbeatQuery,
    HeartbeatReply,
    QueryJobResponse,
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

# 요청별 제한 시간(초). 8.1절
TIMEOUT_HEARTBEAT = 2.0
TIMEOUT_DEFAULT = 10.0
TIMEOUT_CHUNK = 30.0

_M = TypeVar("_M", bound=BaseModel)


class ServerApiClient:
    """서버 API 호출 클라이언트. 동기 방식이며 연결 모니터 스레드·동기화 워커가 하나를 같이 쓴다.

    base_url        device.server_url 값 (예: "https://192.168.0.10:8443"). 설정 로더가 생기면 거기서 읽어 넘긴다.
    token_provider  현재 단말기 토큰을 돌려주는 함수. 토큰이 없으면 None. 토큰은 승인 뒤에 생기므로 요청할 때마다 읽는다.
    verify          True/False 또는 고정할 서버 인증서 경로(tls.pinned_cert_path). A-05에서 경로를 넘긴다.
    transport       테스트용(httpx.MockTransport. 가짜 응답 생성)을 넘길 예정. 실제 실행에서는 None을 넘겨 httpx가 진짜 네트워크를 사용하게 함.
                    주의: transport를 넘기면 httpx가 verify를 무시한다. 인증서 고정이 조용히 꺼지고 기본 신뢰 저장소를 쓰게 되므로
                    (NFR-12) 실제 실행에서 재시도 등을 위해 transport를 넣을 때는 같은 SSL 설정을 넣은
                    httpx.HTTPTransport(verify=...)를 넘기고, 클라이언트의 verify에만 기대지 않는다.
    """

    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None] | None = None,
        *,
        verify: bool | str = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token_provider = token_provider

        # httpx.Client: 서버와 맺은 연결(TCP·TLS)을 열어 둔 채 재사용
        # 생성자에서 한 번 만들어둔 뒤, 다 쓰면 self.close()에서 닫아야 함
        self._http = httpx.Client(
            base_url=base_url,
            verify=verify,
            transport=transport,
        )

    # ------------------------------------------------------------ 자원 정리

    def close(self) -> None:
        """서버와 맺은 연결을 닫는다."""
        self._http.close()

    def __enter__(self) -> ServerApiClient:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------ 공통 요청 처리 (D-10)

    def _call(
        self,
        method: str,
        path: str,
        response_model: type[_M] | None,
        *,
        timeout: float | None = None,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        body: BaseModel | None = None,
    ) -> _M | None:
        """요청을 보내고 응답 본문을 response_model로 검증해 돌려준다.

        response_model이 None이거나 응답이 204면 None을 돌려준다.
        본문이 깨졌거나 모델과 맞지 않으면 ServerApiError(상태, None, ...)로 감싼다.
        params에서 값이 None인 항목은 뺀다(httpx는 None을 빈 문자열로 보내 서버 검증에서 422가 날 수 있다).
        """
        if timeout is None:
            timeout = TIMEOUT_DEFAULT  # 기본 인자로 두면 정의 시점 값이 굳어 상수를 바꿔도 반영되지 않는다
        if params is not None:
            params = {k: v for k, v in params.items() if v is not None}
        response = self._request(
            method, path, timeout=timeout, auth=auth, params=params, body=body,
        )
        if response_model is None or response.status_code == 204:
            return None
        try:
            return response_model.model_validate_json(response.content)
        except ValidationError as e:
            raise ServerApiError(response.status_code, None, f"응답 본문을 해석할 수 없습니다: {e}") from e

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        auth: bool,
        params: dict[str, Any] | None = None,
        body: BaseModel | None = None,
    ) -> httpx.Response:
        """요청 한 건을 보내고 성공 응답(2xx)을 돌려준다. 실패는 예외로 바꿔 던진다."""
        headers = self._auth_headers() if auth else {}
        response = self._send_once(method, path, headers, timeout, params, body)
        if response.is_success:
            return response
        raise self._error_from(response)

    def _send_once(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        timeout: float,
        params: dict[str, Any] | None,
        body: BaseModel | None,
    ) -> httpx.Response:
        """실제 전송 한 번. 연결 오류와 시간 초과를 예외로 바꾼다. 재시도(A-07)는 이 호출을 감싸서 붙인다."""
        if body is not None:
            headers = {**headers, "Content-Type": "application/json"}   # FastAPI는 이 헤더가 있어야 본문을 JSON으로 읽는다
        try:
            return self._http.request(
                method,
                path,
                headers=headers,
                params=params,
                content=body.model_dump_json() if body is not None else None,
                timeout=timeout,
            )
        except httpx.ConnectTimeout as e:   # 서버와 연결 자체가 안 된 것이므로 TimeoutException보다 먼저 잡는다
            raise ServerUnreachable(f"{method} {path}: 서버에 연결하지 못했습니다 (접속 시간 초과)") from e
        except httpx.TimeoutException as e:   # TransportError의 하위이므로 먼저 잡는다
            raise ServerTimeout(f"{method} {path}: {timeout}초 안에 응답이 없습니다") from e
        except httpx.TransportError as e:
            raise ServerUnreachable(f"{method} {path}: 서버에 연결하지 못했습니다 ({e})") from e

    # ------------------------------------------------------------ 내부 보조

    def _auth_headers(self) -> dict[str, str]:
        """Authorization 헤더. 토큰이 없으면 서버에 보내지 않고 바로 TOKEN_INVALID로 실패시킨다."""
        token = self._token_provider() if self._token_provider is not None else None
        if not token:
            raise ServerApiError(401, ErrorCode.TOKEN_INVALID, "단말기 토큰이 없습니다")
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _error_from(response: httpx.Response) -> ServerApiError:
        """오류 응답을 예외로 바꾼다. 본문이 {"code", "message"} 형식이 아니면 code는 None."""
        try:
            err = ErrorResponse.model_validate_json(response.content)
        except ValidationError:
            return ServerApiError(response.status_code, None, response.text[:200] or response.reason_phrase)
        if response.status_code == 403 and err.code is ErrorCode.DEVICE_SUSPENDED:
            return DeviceRejected(err.message)
        return ServerApiError(response.status_code, err.code, err.message)

    # ------------------------------------------------------------ 서버 API (D-11~D-14)
    #
    # 모두 경로를 채워 _call을 한 번 부르는 얇은 메서드다. 발생하는 예외는 _call/_request와 같다.
    # upload_offline_records, fetch_verification_results(P-02)는 같은 방식으로 이후에 추가한다.

    # D-11 등록·토큰 수령. 토큰이 생기기 전에 부르므로 토큰 헤더를 붙이지 않는다(auth=False).

    def register_device(
        self, device_id: str, device_name: str, reg_secret: str, *, timeout: float | None = None,
    ) -> RegisterResponse:
        """POST /devices/register. 등록을 요청한다(승인 대기 PENDING). timeout을 주지 않으면 TIMEOUT_DEFAULT."""
        return self._call(
            "POST", api_paths.DEVICE_REGISTER, RegisterResponse, auth=False, timeout=timeout,
            body=RegisterRequest(device_id=device_id, device_name=device_name, reg_secret=reg_secret),
        )

    def pickup_credential(
        self, device_id: str, reg_secret: str, *, timeout: float | None = None,
    ) -> CredentialResponse:
        """POST /devices/{device_id}/credential. 승인 뒤 첫 수령이면 device_token이 함께 온다(한 번만).

        timeout을 주지 않으면 TIMEOUT_DEFAULT. 토큰 복구(DeviceIdentityStore.recover_credential)는 연결 확인
        스레드에서 부르므로 짧은 값을 넘긴다. httpx에 넘기는 값은 connect·read 등 단계마다의 한도다.
        """
        return self._call(
            "POST", api_paths.DEVICE_CREDENTIAL.format(device_id=device_id), CredentialResponse, auth=False,
            timeout=timeout, body=CredentialRequest(reg_secret=reg_secret),
        )

    # D-12 연결 확인

    def heartbeat(self, db_version: int, applied_level: int | None = None) -> HeartbeatReply:
        """GET /devices/me/heartbeat. 연결 확인과 단말기 상태·서버 DB 버전 조회(제한 시간 2초)."""
        query = HeartbeatQuery(db_version=db_version, applied_level=applied_level)
        return self._call(
            "GET", api_paths.DEVICE_HEARTBEAT, HeartbeatReply, timeout=TIMEOUT_HEARTBEAT,
            params=query.model_dump(),
        )

    # D-13 내부망 질의

    def submit_query(self, question: str, client_query_id: str) -> QuerySubmitResponse:
        """POST /queries. 질문을 제출한다(202, job_id)."""
        return self._call(
            "POST", api_paths.QUERIES, QuerySubmitResponse,
            body=QuerySubmitRequest(question=question, client_query_id=client_query_id),
        )

    def poll_query(self, job_id: str) -> QueryJobResponse:
        """GET /queries/{job_id}. 진행 단계와 결과를 조회한다(호출 측이 1초마다)."""
        return self._call("GET", api_paths.QUERY_JOB.format(job_id=job_id), QueryJobResponse)

    def cancel_query(self, job_id: str) -> None:
        """DELETE /queries/{job_id}. 작업을 취소한다(204)."""
        self._call("DELETE", api_paths.QUERY_JOB.format(job_id=job_id), None)

    # D-14 동기화

    def request_sync_plan(self, request: SyncPlanRequest) -> SyncPlan:
        """POST /sync/plan. 동기화 계획을 요청한다."""
        return self._call("POST", api_paths.SYNC_PLAN, SyncPlan, body=request)

    def download_chunk_page(self, doc_id: int, offset: int, limit: int) -> ChunkPage:
        """GET /sync/documents/{doc_id}/chunks. chunk 페이지를 내려받는다(gzip JSON, 제한 시간 30초)."""
        return self._call(
            "GET", api_paths.SYNC_CHUNKS.format(doc_id=doc_id), ChunkPage, timeout=TIMEOUT_CHUNK,
            params={"offset": offset, "limit": limit},
        )

    def download_rule_bundle(self, version: int) -> RuleBundle:
        """GET /sync/rules/{version}. 규칙·사전 묶음을 내려받는다."""
        return self._call("GET", api_paths.SYNC_RULES.format(version=version), RuleBundle)

    def report_sync_complete(self, request: SyncCompleteRequest) -> None:
        """POST /sync/complete. 동기화 완료(또는 전체 삭제 완료 wiped=true)를 보고한다(204)."""
        self._call("POST", api_paths.SYNC_COMPLETE, None, body=request)
