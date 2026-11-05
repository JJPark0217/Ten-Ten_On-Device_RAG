"""서버 API 호출 클라이언트 (상세설계서 8.1절, 체크리스트 D-10).

단말기에서 서버로 가는 모든 HTTPS 요청의 공통 처리를 맡는다: 서버 주소, 토큰 헤더, 요청별 제한 시간,
오류 응답·연결 오류를 예외로 변환, 응답 본문 검증. 개별 API 메서드(D-11~D-14)는 _call 한 줄로 만든다.

예외 (device/models.py):
    ServerUnreachable   연결 실패
    ServerTimeout       제한 시간 안에 응답 없음
    ServerApiError      서버의 오류 응답, 또는 응답 본문 해석 실패
    DeviceRejected      403 DEVICE_SUSPENDED (ServerApiError의 하위)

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
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.ragcore.domain.api_schemas import ErrorResponse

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
        timeout: float = TIMEOUT_DEFAULT,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        body: BaseModel | None = None,
    ) -> _M | None:
        """요청을 보내고 응답 본문을 response_model로 검증해 돌려준다.

        response_model이 None이거나 응답이 204면 None을 돌려준다.
        본문이 깨졌거나 모델과 맞지 않으면 ServerApiError(상태, None, ...)로 감싼다.
        """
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
