"""단말기 토큰 확인과 상태별 허용 API 판단 (상세설계서 v3 5.5절 6·7·8번, S-28).

규칙
- 토큰 원문(str)만 받는다. `Authorization: Bearer` 헤더 파싱은 라우트 몫이다. 헤더가 없거나 형식이 틀려도
  라우트는 FastAPI 기본 오류가 아니라 DeviceTokenInvalid와 같은 401 {"code": "TOKEN_INVALID", ...}로 내야 한다
  (단말기가 본문 code로 토큰 거절을 구분해 새 토큰을 요청한다. 6.3절).
- 읽기만 한다. last_seen_at 갱신은 heartbeat(S-26)의 몫이다. 인스턴스는 요청 하나의 연결 하나에 묶이고,
  열린 트랜잭션이 있는 연결로 부르면 RuntimeError, 호출이 끝나면 열린 트랜잭션이 남지 않는다.
- 토큰이 없거나 형식이 틀렸거나 모르는 값이거나(재설정으로 무효가 된 옛 토큰, 서버 DB 초기화 포함) 토큰을 가질 수
  없는 상태(PENDING)면 모두 같은 DeviceTokenInvalid다. 이유를 구분해 알려 주지 않는다.
- 예외 메시지와 로그에 토큰·해시를 넣지 않고, 응답 본문이 될 메시지에는 device_id도 넣지 않는다(로그에만 남긴다).
- 반환값은 조회 시점의 스냅샷이다. 직후에 사용 중지·재설정이 커밋되면 그 요청 하나는 옛 상태로 처리될 수 있고,
  쓰기는 저장소의 조건부 UPDATE가 다시 막는다.
- POST /sync/complete는 본문의 wiped 값을 읽은 뒤에야 endpoint(WIPE_REPORT/SYNC_REPORT)를 정할 수 있으므로
  라우트 본문 안에서 부른다. 그래서 토큰이 틀리고 본문도 틀린 요청은 401이 아니라 422를 받을 수 있다.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ondevice_rag.ragcore.domain.enums import DeviceStatus, _StrEnum
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.storage.device_repository import DeviceRepository

logger = logging.getLogger(__name__)

TOKEN_MAX_LENGTH = 512  # 해시할 입력 크기 상한. 서버가 만드는 토큰(token_urlsafe(32))은 43자


class DeviceEndpoint(_StrEnum):
    """토큰이 필요한 단말기 API 분류. SUSPENDED에 허용할지를 가르는 단위다."""

    HEARTBEAT = "HEARTBEAT"                  # GET /devices/me/heartbeat
    WIPE_REPORT = "WIPE_REPORT"              # POST /sync/complete, wiped=true
    SYNC_REPORT = "SYNC_REPORT"              # POST /sync/complete, wiped=false
    SYNC = "SYNC"                            # POST /sync/plan, GET /sync/documents/.../chunks, GET /sync/rules/...
    QUERY = "QUERY"                          # POST·GET·DELETE /queries
    OFFLINE_RECORDS = "OFFLINE_RECORDS"      # POST /offline-records
    POST_VERIFICATIONS = "POST_VERIFICATIONS"  # GET /post-verifications


# 사용 중지 단말기가 삭제 지시를 받고 완료를 보고할 수 있게 하는 API (5.5절 6번)
_ALLOWED_WHEN_SUSPENDED = frozenset({DeviceEndpoint.HEARTBEAT, DeviceEndpoint.WIPE_REPORT})


class DeviceTokenInvalid(Exception):
    """토큰이 없거나 틀렸다. 라우트가 401 TOKEN_INVALID로 바꾼다."""


class DeviceSuspended(Exception):
    """사용 중지 단말기가 허용되지 않은 API를 호출했다. 라우트가 403 DEVICE_SUSPENDED로 바꾼다."""


@dataclass(frozen=True)
class DeviceIdentity:
    """인증된 단말기의 조회 시점 스냅샷. applied_level은 서버가 마지막으로 기록한 값이다."""

    device_id: str
    status: DeviceStatus
    access_level: int
    applied_level: int | None
    wipe_required: bool
    wipe_seq: int


class DeviceTokenVerifier:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._devices = DeviceRepository(connection)

    def authenticate(self, token: object, endpoint: DeviceEndpoint) -> DeviceIdentity:
        """토큰으로 단말기를 찾고 endpoint를 호출할 수 있는지 판단한다.

        ACTIVE는 모든 endpoint를 쓴다(삭제 완료 전에 재승인된 단말기의 wiped=true 보고 포함).
        SUSPENDED는 HEARTBEAT·WIPE_REPORT만 쓰고 나머지는 DeviceSuspended.
        토큰이 str이 아니거나 비었거나 512자를 넘거나(strip하지 않는다) 어느 단말기와도 맞지 않으면
        DeviceTokenInvalid. endpoint가 DeviceEndpoint가 아니면 ValueError(호출 쪽 오류).
        """
        if not isinstance(endpoint, DeviceEndpoint):
            raise ValueError("endpoint는 DeviceEndpoint여야 합니다.")
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")
        if not isinstance(token, str) or not 1 <= len(token) <= TOKEN_MAX_LENGTH:
            raise DeviceTokenInvalid("단말기 토큰이 거절되었습니다.")
        try:
            record = self._devices.get_by_token_hash(hash_credential(token))
        finally:
            self._connection.rollback()  # 읽기만 했다. 열린 트랜잭션이 남지 않게 한다
        if record is None:
            raise DeviceTokenInvalid("단말기 토큰이 거절되었습니다.")
        status = DeviceStatus(record.status)
        if status is DeviceStatus.PENDING or record.access_level is None:
            # 상태 전이상 있을 수 없는 조합(토큰을 가진 PENDING, 등급 없는 승인 단말기). 데이터 이상이므로 거절하고 남긴다.
            logger.warning("토큰이 있는 단말기의 상태가 비정상이라 거절 device_id=%s status=%s", record.device_id, status)
            raise DeviceTokenInvalid("단말기 토큰이 거절되었습니다.")
        if status is DeviceStatus.SUSPENDED and endpoint not in _ALLOWED_WHEN_SUSPENDED:
            logger.info("사용 중지 단말기의 요청 거부 device_id=%s endpoint=%s", record.device_id, endpoint)
            raise DeviceSuspended("사용 중지된 단말기는 이 API를 사용할 수 없습니다.")
        return DeviceIdentity(
            device_id=record.device_id,
            status=status,
            access_level=record.access_level,
            applied_level=record.applied_level,
            wipe_required=record.wipe_required,
            wipe_seq=record.wipe_seq,
        )


class PerRequestDeviceTokenVerifier:
    """앱 전체가 함께 쓰는 인증기. 호출마다 새 연결을 열어 DeviceTokenVerifier에 맡기고 닫는다.

    DeviceTokenVerifier는 연결 하나에 묶여 있고(위 머리말) 그 연결을 여러 스레드가 함께 쓰면 다른 단말기의 신원이
    돌아오거나 사용 중지 단말기가 통과하는 등 결과가 어긋난다(동시 요청 시험으로 확인). FastAPI의 동기 라우트는
    스레드풀에서 동시에 돌므로, 라우트에는 이것을 넣는다. 연결은 다른 쓰기와 공유하지 않는다(db_connect가 새 연결을 준다).
    연결을 열지 못하는 오류(sqlite3.Error)는 그대로 올라간다.
    """

    def __init__(self, db_connect: Callable[[], sqlite3.Connection]) -> None:
        self._db_connect = db_connect

    def authenticate(
        self, token: object, endpoint: DeviceEndpoint, *, db_wait_s: float | None = None,
    ) -> DeviceIdentity:
        """db_wait_s를 주면 이 호출의 연결만 잠금을 그만큼만 기다린다(기본 연결의 대기 시간보다 짧게 할 때).
        기다리다 포기하면 sqlite3.OperationalError(BUSY)가 그대로 올라가므로 부르는 쪽이 503 등으로 바꾼다."""
        connection = self._db_connect()
        try:
            if db_wait_s is not None:
                connection.execute(f"PRAGMA busy_timeout = {max(0, int(db_wait_s * 1000))}")
            return DeviceTokenVerifier(connection).authenticate(token, endpoint)
        finally:
            connection.close()
