"""단말기 데이터 객체·예외 (상세설계서 6.1절, 6.3절, 체크리스트 D-41).

단말기 안에서만 쓰는 것을 둔다. 서버와 주고받는 약속(ErrorCode, ErrorResponse 등)은 ragcore/domain에 있다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode, OperatingMode, ResourceLevel


# ---------------------------------------------------------------- 예외
#
# 서버 통신 예외는 '서버에 닿지 못함'과 '서버가 오류로 답함'을 나눈다. 앞의 것은 오프라인으로 전환한다.
# 뒤의 것(ServerApiError)은 상태에 따라 다르다. 서버가 지금 답할 수 없다는 응답(429·5xx, 질의 결과 조회 중
# 404)은 DeviceQueryCoordinator가 오프라인으로 넘기고(server_cannot_answer, ISS-147 ⑥), 단말기에서 답해도
# 풀리지 않는 거절(403 사용 중지, 그 밖의 4xx, 본문 해석 실패)은 넘기지 않는다. 401 TOKEN_INVALID(서버가 단말기 토큰을
# 거절함)도 서버가 질문을 처리하지 못하는 것이라 오프라인으로 넘긴다(인증 복구는 ConnectionMonitor가 한다).
#
#   ServerUnreachable      연결 실패
#   ServerTimeout          제한 시간 안에 응답 없음
#   ServerApiError         서버가 오류 응답을 보냄(또는 응답 본문을 해석할 수 없음)
#   ├── DeviceRejected     그중 403 DEVICE_SUSPENDED
#   └── TokenMissing       단말기에 토큰이 없어 보내지 않음(401 TOKEN_INVALID와 같게 다루고 안내만 가른다, ISS-154 ④)

class ServerUnreachable(Exception):
    """서버에 연결하지 못했을 때 ServerApiClient가 던진다 (연결 거부·DNS 실패·TLS 검증 실패 등).

    DeviceQueryCoordinator는 이 예외를 받으면 오프라인 답변으로 전환한다.

    아래 세 값은 ServerApiClient가 재시도 여부를 가를 때만 쓴다(호출 측은 신경 쓰지 않아도 된다).
        never_sent   요청이 서버에 닿기 전에 실패했다(연결 거부·연결 시간 초과·TLS 실패). 서버가 처리했을 수 없다
        timed_out    연결 시간 초과다. 제한 시간을 다 기다린 실패라 느리다
        tls_failure  TLS 검증·설정 문제다. 설정을 고치기 전에는 다시 해도 같은 결과다
    """

    never_sent: bool = False
    timed_out: bool = False
    tls_failure: bool = False


class ServerTimeout(Exception):
    """연결은 됐지만 요청별 제한 시간(heartbeat 2초, 일반 10초, chunk 30초) 안에 응답이 없을 때 던진다."""

    never_sent: bool = False   # 요청을 보낸 뒤라 서버가 처리했을 수 있다(풀 대기 시간 초과도 보수적으로 같게 본다)
    timed_out: bool = True
    tls_failure: bool = False


class ServerApiError(Exception):
    """서버가 오류 응답(4xx·5xx)을 보냈거나, 성공 응답의 본문을 해석할 수 없을 때 ServerApiClient가 던진다.

    - 오류 응답: status는 HTTP 상태, code는 본문 {"code", "message"}의 code(8.1절).
      본문이 이 형식이 아니면(5xx 등) code는 None이다.
    - 본문 해석 실패: 깨진 JSON이나 api_schemas 모델과 맞지 않는 본문. status는 받은 HTTP 상태(2xx), code는 None.
      pydantic·JSON 예외가 상위로 새지 않게 이 예외로 감싼다.

    401 TOKEN_INVALID는 토큰을 다시 받아야 한다는 신호일 수 있으므로 호출 측이 code로 구분한다.
    """

    def __init__(self, status: int, code: ErrorCode | None, message: str) -> None:
        super().__init__(f"{status} {code}: {message}" if code else f"{status}: {message}")
        self.status = status
        self.code = code
        self.message = message


class DeviceRejected(ServerApiError):
    """서버가 403 DEVICE_SUSPENDED로 거절했을 때 ServerApiClient가 던진다 (질문 사이에 사용 중지된 경우).

    받은 쪽이 device_status를 SUSPENDED로 바꾸고 DeviceNotActive로 이어 알린다.
    ServerApiError를 잡는 곳에서도 함께 잡힌다.
    """

    def __init__(self, message: str = "") -> None:
        super().__init__(403, ErrorCode.DEVICE_SUSPENDED, message)


class TokenMissing(ServerApiError):
    """단말기에 토큰이 없어 요청을 보내지 않았을 때 ServerApiClient가 던진다(서버의 거절이 아님).

    status·code는 서버의 401 TOKEN_INVALID와 같아 그 응답을 다루는 곳은 그대로 동작한다. 질문 처리는 이 예외로
    '서버가 토큰을 거절함'과 '토큰이 아직 없음'의 안내를 가른다(ISS-154 ④).
    """

    def __init__(self, message: str = "단말기 토큰이 없습니다") -> None:
        super().__init__(401, ErrorCode.TOKEN_INVALID, message)


class DeviceNotActive(Exception):
    """단말기 상태가 ACTIVE가 아니어서 질의를 받을 수 없을 때 던진다. 화면은 status에 맞는 안내 팝업을 띄운다."""

    def __init__(self, status: DeviceStatus) -> None:
        super().__init__(f"device not active: {status}")
        self.status = status   # PENDING(승인 대기) 또는 SUSPENDED(사용 중지)


class EmptyLocalIndex(Exception):
    """오프라인 답변을 해야 하는데 단말기에 동기화된 문서가 없을 때 던진다. 화면은 '단말기에 문서가 없습니다' 팝업을 띄운다."""


# ---------------------------------------------------------------- 데이터 객체

@dataclass(frozen=True)
class LinkStatus:
    """서버 연결 상태. ConnectionMonitor(D-07~D-09)가 만들어 통째로 교체한다.

    reachable은 heartbeat가 2회 연속 실패하기 전까지 참으로 남는다. device_status는 마지막으로
    확인한 단말기 상태라 연결이 끊겨도 그대로 둔다(6.3절). 나머지는 마지막 heartbeat 응답 값이며,
    연결이 끊기면 서버 DB 버전만 남기고 거짓(wipe_seq는 0)으로 돌린다.
    token_rejected는 서버가 단말기 토큰을 거절했거나(401), 이미 내줬다고 하는데 단말기에 토큰이 없어서(응답 ACTIVE에
    토큰 없음) 스스로 다시 받지도 못한 상태(관리자 토큰 재설정 필요).
    device_status처럼 마지막으로 확인한 사실이라 연결이 끊겨도 그대로 두고, heartbeat가 성공하면 거짓이 된다.
    저장하지 않으므로 재시작하면 거짓으로 시작한다.
    """

    reachable: bool
    device_status: DeviceStatus
    server_db_version: int | None = None   # 아직 heartbeat 응답을 받지 못했으면 None
    sync_required: bool = False            # 동기화 시작 조건 (6.5절 1단계)
    wipe_required: bool = False
    wipe_seq: int = 0                      # 전체 삭제 지시 번호(wipe_required일 때 1 이상). 삭제 완료 보고에 되돌려 보낸다
    results_ready: bool = False
    token_rejected: bool = False           # 마지막 필드로 둔다(기존 위치 인자 생성과 비교가 그대로 동작하게)


@dataclass(frozen=True)
class DeviceStatusView:
    """대화 화면(SCR-D01) 위쪽 상태 묶음. DeviceStatusPresenter.snapshot()(D-33)이 만들고 GET /ui/status가 보낸다.

    None은 읽지 못했거나 아직 없는 값이다. settings_ok가 False면 device_settings를 읽지 못한 것이라,
    권한 등급·DB 버전·동기화 시각이 None이어도 '동기화 전'이라는 뜻이 아니다(화면은 앞 값을 유지하면 된다).
    """

    operating_mode: OperatingMode | None
    resource_level: ResourceLevel | None
    access_level: int | None            # 단말기에 반영된 권한 등급(applied_level). 동기화 전이면 None
    db_version: int | None              # 동기화 전이면 None
    synced_at: datetime | None          # 마지막 동기화 시각(UTC). 동기화 전이거나 읽지 못하면 None
    db_stale: bool                      # 오래된 DB 경고를 띄울지 (D-34)
    stale_warning_days: int             # 판단에 쓴 경고 기간(일)
    offline_locked: bool | None         # 오프라인 모드 고정(자물쇠). 운용 모드를 모르면 None
    device_status: DeviceStatus         # 마지막으로 확인한 단말기 상태(승인 대기·사용 중지 안내)
    reachable: bool                     # 서버 연결 여부
    settings_ok: bool = True            # device_settings를 읽었는지
    token_rejected: bool = False        # 서버가 단말기 토큰을 거절 중(관리자 토큰 재설정 필요). device_status는 ACTIVE로 남을 수 있다
