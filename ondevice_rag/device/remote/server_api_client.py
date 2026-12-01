"""서버 API 호출 클라이언트 (상세설계서 8.1절, 체크리스트 D-10).

단말기에서 서버로 가는 모든 HTTPS 요청의 공통 처리를 맡는다: 서버 주소, 토큰 헤더, 요청별 제한 시간,
오류 응답·연결 오류를 예외로 변환, 응답 본문 검증. 개별 API 메서드(D-11~D-14)는 _call 한 줄로 만든다.

예외 (device/models.py):
    ServerUnreachable   연결 실패
    ServerTimeout       제한 시간 안에 응답 없음
    ServerApiError      서버의 오류 응답, 또는 응답 본문 해석 실패
    DeviceRejected      403 DEVICE_SUSPENDED (ServerApiError의 하위)
    TokenMissing        토큰이 없어 보내지 않음. 401 TOKEN_INVALID (ServerApiError의 하위)

잘못된 인자는 요청 모델을 만드는 메서드에서만 클라이언트가 먼저 잡는다
(register_device, pickup_credential, heartbeat, submit_query. 예: heartbeat(db_version=None), submit_query("")).
요청 모델 검증에서 pydantic ValidationError(ValueError의 하위)로 올라오며, 서버와 통신하기 전에 나는
프로그램 오류라서 위 예외로 감싸지 않는다. 연결 문제만 처리하는 호출 측은 ServerUnreachable·ServerTimeout만
잡고, 이 오류는 잡지 않고 그대로 올라가게 둔다.
요청 모델을 거치지 않는 인자(poll_query·cancel_query의 job_id, download_rule_bundle의 version,
download_chunk_page의 offset·limit)는 클라이언트가 검사하지 않고 그대로 보낸다. 값이 잘못되면 서버가
거절한 응답이 ServerApiError(404·422 등)로 올라온다. request_sync_plan·report_sync_complete는 호출 측이
만든 요청 모델을 받으므로, 그 모델을 만드는 쪽에서 ValidationError가 난다.

인증서 고정(A-05): verify에 고정할 서버 인증서 하나만 신뢰하는 ssl.SSLContext를 넘긴다(DeviceApp._tls_verify가 만든다).

재시도(A-06·A-07): 요청 단위로 RetryPolicy를 붙인다(아래 "재시도 정책" 참고). 서버 응답이 온 실패(4xx·5xx)는 재시도하지 않고
그대로 올린다. 5xx·503은 동기화 주기(백오프)와 호출 측 재전송이 이미 다시 시도하기 때문이다.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

import ssl
import threading
import time
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ValidationError

from ondevice_rag.device.models import (
    DeviceRejected,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
    TokenMissing,
)
from ondevice_rag.device.runtime.connection_monitor import tls_problem
from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    ChunkPage,
    CredentialRequest,
    CredentialResponse,
    ErrorResponse,
    HeartbeatQuery,
    HeartbeatReply,
    OfflineRecord,
    OfflineRecordsRequest,
    OfflineRecordsResponse,
    PostVerificationPage,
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

# 쉬고 있는 연결을 다시 쓰는 최대 시간(초). 서버(uvicorn)는 쉬는 연결을 5초 뒤에 닫는데 httpx 기본값도 5초라,
# 5초 가까이 쉰 연결로 보낸 요청이 서버가 닫는 순간과 겹쳐 'Server disconnected without sending a response'로 실패한다.
# heartbeat(5초 주기)와 질의 결과 조회가 클라이언트 하나를 같이 써서 자주 겹치고, 재시도하지 않는 결과 조회에서 나면
# 질문 하나가 통째로 단말기 처리로 넘어간다. 왕복 지연이 0.2초인 RunPod 서버에서 4.7~5.0초 쉰 연결은 48번 중 15번 실패,
# 2초로 줄이면 0번이었다(12-01). 서버의 5초보다 넉넉히 짧게 둔다.
KEEPALIVE_EXPIRY_S = 2.0

_M = TypeVar("_M", bound=BaseModel)


@dataclass(frozen=True)
class RetryPolicy:
    """실패한 요청의 재시도 정책(A-06 결정, 체크리스트 "재시도 정책 결정 기록").

    delays            재시도 앞의 대기 시간(초). 길이가 재시도 횟수다. 빈 튜플이면 재시도 없음
    on_any_transport  False면 서버에 요청이 닿기 전의 실패(연결 거부·연결 시간 초과)만 재시도한다.
                      서버가 요청을 받지 못했으므로 어떤 요청도 중복 처리될 수 없다.
                      True면 응답을 못 받은 모든 전송 실패를 재시도한다. 서버가 처리했을 수도 있으므로
                      같은 요청을 두 번 받아도 무해한(멱등) 요청에만 쓴다
    retry_timeouts    False면 제한 시간을 다 기다린 실패(읽기·연결 시간 초과)는 재시도하지 않는다.
                      재시도를 해도 같은 시간만큼 또 기다리므로, 전체 대기에 마감이 있는 요청(질의 제출)에 쓴다

    어느 정책에서든 TLS 오류는 재시도하지 않는다(인증서·설정을 고쳐야 풀린다). 인증서 검증 실패뿐 아니라 프로토콜·형식 오류를
    포함하며(connection_monitor.tls_problem), 연결이 끊긴 SSLEOFError 계열만 망 문제로 보아 재시도한다.
    """

    delays: tuple[float, ...] = ()
    on_any_transport: bool = False
    retry_timeouts: bool = True

    def allows(self, error: ServerUnreachable | ServerTimeout) -> bool:
        """이 전송 실패를 재시도해도 되는지."""
        if error.tls_failure:
            return False
        if error.timed_out and not self.retry_timeouts:
            return False
        return self.on_any_transport or error.never_sent


NO_RETRY = RetryPolicy()
# 질의 제출(서버가 client_query_id로 같은 제출을 걸러내므로 멱등). 시간 초과는 재시도하지 않고 빨리 실패한 것(연결 거부·
# 끊김)만 1초·2초 뒤에 다시 보낸다. 재시도 때문에 질의 제한 시간(server_timeout_s)을 넘지 않게 최악 3초만 더 쓴다
RETRY_QUERY_SUBMIT = RetryPolicy(delays=(1.0, 2.0), on_any_transport=True, retry_timeouts=False)
# 모든 전송 실패 2회(1초·2초 뒤). 동기화 계획·규칙·chunk·완료 보고(서버가 같은 요청을 두 번 받아도 같은 결과)
RETRY_IDEMPOTENT = RetryPolicy(delays=(1.0, 2.0), on_any_transport=True)
# 오프라인 이력 업로드(P-02): record_id로 서버가 중복을 걸러내므로 멱등. 서버 처리 시간을 고려해 간격을 더 둔다
RETRY_UPLOAD = RetryPolicy(delays=(2.0, 4.0), on_any_transport=True)


class ServerApiClient:
    """서버 API 호출 클라이언트. 동기 방식이며 연결 모니터 스레드·동기화 워커가 하나를 같이 쓴다.

    base_url        device.server_url 값 (예: "https://192.168.0.10:8443"). 설정 로더가 생기면 거기서 읽어 넘긴다.
    token_provider  현재 단말기 토큰을 돌려주는 함수. 토큰이 없으면 None. 토큰은 승인 뒤에 생기므로 요청할 때마다 읽는다.
    verify          True/False 또는 ssl.SSLContext. 인증서 고정(A-05)은 고정할 서버 인증서 하나만 cafile로 신뢰하는 SSLContext를
                    넘긴다(tls.pinned_cert_path로 DeviceApp._tls_verify가 만든다. 실제 핸드셰이크 시험: test_tls_pinning.py).
    transport       테스트용(httpx.MockTransport. 가짜 응답 생성)을 넘길 예정. 실제 실행에서는 None을 넘겨 httpx가 진짜 네트워크를 사용하게 함.
                    주의: transport를 넘기면 httpx가 verify를 무시한다. 인증서 고정이 조용히 꺼지고 기본 신뢰 저장소를 쓰게 되므로
                    (NFR-12) 실제 실행에서 재시도 등을 위해 transport를 넣을 때는 같은 SSL 설정을 넣은
                    httpx.HTTPTransport(verify=...)를 넘기고, 클라이언트의 verify에만 기대지 않는다.
    sleep           재시도 사이의 대기 함수. 기본은 close()가 깨울 수 있는 대기라서, 종료할 때 재시도 대기에 묶여 있지 않는다.
                    테스트에서 기다리지 않게 바꾼다.
    """

    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None] | None = None,
        *,
        verify: bool | ssl.SSLContext = True,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._closing = threading.Event()   # close()가 켠다. 재시도 대기를 깨우고 더 이상 재시도하지 않게 한다
        self._sleep = sleep if sleep is not None else self._closing.wait   # 테스트에서 가짜로 바꾼다

        # httpx.Client: 서버와 맺은 연결(TCP·TLS)을 열어 둔 채 재사용
        # 생성자에서 한 번 만들어둔 뒤, 다 쓰면 self.close()에서 닫아야 함
        # 연결 수 한도는 httpx 기본값(100·20) 그대로 두고 쉬는 연결의 재사용 시간만 줄인다(KEEPALIVE_EXPIRY_S).
        # transport를 넘기면(테스트) httpx가 limits를 쓰지 않는다
        self._http = httpx.Client(
            base_url=base_url,
            verify=verify,
            transport=transport,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                keepalive_expiry=KEEPALIVE_EXPIRY_S),
        )

    # ------------------------------------------------------------ 자원 정리

    def close(self) -> None:
        """서버와 맺은 연결을 닫는다. 재시도 대기 중인 요청은 바로 깨어나 마지막 예외를 올린다."""
        self._closing.set()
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
        retry: RetryPolicy = NO_RETRY,
    ) -> _M | None:
        """요청을 보내고 응답 본문을 response_model로 검증해 돌려준다.

        response_model이 None이면 None을 돌려준다. 본문이 필요한데(response_model이 있음) 204가 오면 서버가 계약을
        어긴 것이라 ServerApiError(204, None, ...)를 올린다(ISS-087: None을 돌려주면 호출 측이 AttributeError로 멈춘다).
        본문이 깨졌거나 모델과 맞지 않으면 ServerApiError(상태, None, ...)로 감싼다.
        params에서 값이 None인 항목은 뺀다(httpx는 None을 빈 문자열로 보내 서버 검증에서 422가 날 수 있다).
        """
        if timeout is None:
            timeout = TIMEOUT_DEFAULT  # 기본 인자로 두면 정의 시점 값이 굳어 상수를 바꿔도 반영되지 않는다
        if params is not None:
            params = {k: v for k, v in params.items() if v is not None}
        response = self._request(
            method, path, timeout=timeout, auth=auth, params=params, body=body, retry=retry,
        )
        if response_model is None:
            return None
        if response.status_code == 204:
            raise ServerApiError(204, None, "본문이 필요한 응답에 본문이 없습니다(204)")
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
        retry: RetryPolicy = NO_RETRY,
    ) -> httpx.Response:
        """요청 한 건을 보내고 성공 응답(2xx)을 돌려준다. 실패는 예외로 바꿔 던진다.

        전송 실패(ServerUnreachable·ServerTimeout)만 retry 정책대로 다시 보낸다. 서버가 응답을 준 오류는 재시도하지 않는다.
        정책을 다 쓰고도 실패하면 마지막 예외를 그대로 올린다.
        """
        attempt = 0
        while True:
            headers = self._auth_headers() if auth else {}   # 시도마다 읽는다: 재시도 사이에 토큰이 복구됐으면 새 토큰을 쓴다
            try:
                response = self._send_once(method, path, headers, timeout, params, body)
                break
            except (ServerUnreachable, ServerTimeout) as e:
                if attempt >= len(retry.delays) or self._closing.is_set() or not retry.allows(e):
                    raise
                self._sleep(retry.delays[attempt])
                if self._closing.is_set():   # 대기 중에 close()가 불렸다
                    raise
                attempt += 1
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
        """실제 전송 한 번. 연결 오류와 시간 초과를 예외로 바꾼다. 재시도는 _request가 이 호출을 감싸서 한다.

        재시도 쪽이 구분하도록 예외에 never_sent(요청이 닿기 전 실패), timed_out(연결 시간 초과), tls_failure를 단다."""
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
            raise self._flag(
                ServerUnreachable(f"{method} {path}: 서버에 연결하지 못했습니다 (접속 시간 초과)"),
                never_sent=True, timed_out=True) from e
        except httpx.TimeoutException as e:   # TransportError의 하위이므로 먼저 잡는다
            raise ServerTimeout(f"{method} {path}: {timeout}초 안에 응답이 없습니다") from e
        except httpx.ConnectError as e:   # 연결 거부·주소 오류·TLS 협상 실패. 요청은 보내지지 않았다
            raise self._flag(
                ServerUnreachable(f"{method} {path}: 서버에 연결하지 못했습니다 ({e})"),
                never_sent=True, tls_failure=tls_problem(e) is not None) from e
        except httpx.TransportError as e:   # 보낸 뒤 끊김(ReadError 등)은 서버가 처리했을 수 있다
            raise ServerUnreachable(f"{method} {path}: 서버에 연결하지 못했습니다 ({e})") from e

    @staticmethod
    def _flag(e: ServerUnreachable, *, never_sent: bool, timed_out: bool = False, tls_failure: bool = False):
        e.never_sent, e.timed_out, e.tls_failure = never_sent, timed_out, tls_failure
        return e

    # ------------------------------------------------------------ 내부 보조

    def _auth_headers(self) -> dict[str, str]:
        """Authorization 헤더. 토큰이 없으면 서버에 보내지 않고 바로 TokenMissing(401 TOKEN_INVALID)으로 실패시킨다."""
        token = self._token_provider() if self._token_provider is not None else None
        if not token:
            raise TokenMissing()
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
    # upload_offline_records, fetch_verification_results(P-02)는 맨 아래 사후 검증 확장에 있다.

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
            "POST", api_paths.QUERIES, QuerySubmitResponse, retry=RETRY_QUERY_SUBMIT,
            body=QuerySubmitRequest(question=question, client_query_id=client_query_id),
        )

    def poll_query(self, job_id: str, *, timeout: float | None = None) -> QueryJobResponse:
        """GET /queries/{job_id}. 진행 단계와 결과를 조회한다(호출 측이 1초마다).

        timeout을 주지 않으면 TIMEOUT_DEFAULT. 호출 측이 남은 마감 시간에 맞춰 줄이는 데 쓴다(ISS-127). httpx에
        넘기는 값이라 요청 전체가 아니라 연결·읽기 등 단계마다의 한도다."""
        return self._call("GET", api_paths.QUERY_JOB.format(job_id=job_id), QueryJobResponse, timeout=timeout)

    def cancel_query(self, job_id: str, *, timeout: float | None = None) -> None:
        """DELETE /queries/{job_id}. 작업을 취소한다(204). 재시도하지 않는다: 호출 측이 취소·마감 경로에서 동기로 부르고,
        못 보내도 서버가 다음 제출 때와 작업 마감으로 스스로 정리한다. timeout은 poll_query와 같다(ISS-127)."""
        self._call("DELETE", api_paths.QUERY_JOB.format(job_id=job_id), None, timeout=timeout)

    # D-14 동기화

    def request_sync_plan(self, request: SyncPlanRequest) -> SyncPlan:
        """POST /sync/plan. 동기화 계획을 요청한다."""
        return self._call("POST", api_paths.SYNC_PLAN, SyncPlan, body=request, retry=RETRY_IDEMPOTENT)

    def download_chunk_page(self, doc_id: int, offset: int, limit: int) -> ChunkPage:
        """GET /sync/documents/{doc_id}/chunks. chunk 페이지를 내려받는다(gzip JSON, 제한 시간 30초)."""
        return self._call(
            "GET", api_paths.SYNC_CHUNKS.format(doc_id=doc_id), ChunkPage, timeout=TIMEOUT_CHUNK,
            params={"offset": offset, "limit": limit}, retry=RETRY_IDEMPOTENT,
        )

    def download_rule_bundle(self, version: int) -> RuleBundle:
        """GET /sync/rules/{version}. 규칙·사전 묶음을 내려받는다."""
        return self._call("GET", api_paths.SYNC_RULES.format(version=version), RuleBundle, retry=RETRY_IDEMPOTENT)

    def report_sync_complete(self, request: SyncCompleteRequest) -> None:
        """POST /sync/complete. 동기화 완료(또는 전체 삭제 완료 wiped=true)를 보고한다(204)."""
        self._call("POST", api_paths.SYNC_COMPLETE, None, body=request, retry=RETRY_IDEMPOTENT)

    # P-02 사후 검증 확장

    def upload_offline_records(self, records: list[OfflineRecord]) -> OfflineRecordsResponse:
        """POST /offline-records. 오프라인 이력을 한 묶음(최대 OFFLINE_UPLOAD_MAX건) 올린다.

        서버가 record_id로 중복을 걸러내므로(duplicates) 다시 보내도 안전해 RETRY_UPLOAD로 재시도한다.
        50건을 넘기면 요청 모델 검증에서 ValidationError가 난다(보내기 전)."""
        return self._call(
            "POST", api_paths.OFFLINE_RECORDS, OfflineRecordsResponse,
            body=OfflineRecordsRequest(records=records), retry=RETRY_UPLOAD,
        )

    def fetch_verification_results(self, cursor: str | None) -> PostVerificationPage:
        """GET /post-verifications. 사후 검증 판정 한 페이지를 받는다. cursor가 None이면 처음부터.

        서버는 다음 요청에 실린 커서로 앞 페이지를 전달됨으로 찍으므로, 같은 요청을 다시 보내도 안전하다(RETRY_IDEMPOTENT)."""
        return self._call(
            "GET", api_paths.POST_VERIFICATIONS, PostVerificationPage,
            params={"cursor": cursor}, retry=RETRY_IDEMPOTENT,
        )
