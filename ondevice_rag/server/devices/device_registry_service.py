"""단말기 등록·승인·토큰 발급 서비스 (상세설계서 v3 5.5절). 지금은 S-21 request_registration만 있다.

규칙
- 인스턴스는 요청 하나가 쓰는 연결 하나에 묶인다(요청마다 새로 만든다). 연결은
  ragcore.database.connect_database로 만든 것이어야 한다(row_factory=sqlite3.Row 필요).
- 공개 메서드 하나가 트랜잭션 하나다. 성공하면 commit, 예외면 rollback한 상태로 돌아온다.
  같은 연결에 다른 쓰기를 이어 붙이려면 이 점을 전제로 해야 한다.
- 비밀값 원문과 해시는 로그·예외 메시지에 넣지 않는다.
"""
from __future__ import annotations

import hmac
import re
import sqlite3
import uuid

from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.storage.device_repository import DeviceRepository

REG_SECRET_MIN_LENGTH = 32     # 단말기는 secrets.token_hex(32) = 64자를 보낸다. 솔트 없는 해시의 전제를 지키는 하한
REG_SECRET_MAX_LENGTH = 512
DEVICE_NAME_MAX_LENGTH = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class RegistrationSecretMismatch(Exception):
    """이미 등록된 device_id에 다른 reg_secret으로 등록을 요청했다. 라우트가 401 TOKEN_INVALID로 바꾼다."""


def _check_device_id(device_id: object) -> str:
    # 값을 고쳐서 받지 않고 정규형 UUID만 받는다. credential 경로의 원문과 어긋나지 않게 하기 위함.
    if not isinstance(device_id, str):
        raise ValueError("device_id는 문자열이어야 합니다.")
    try:
        canonical = str(uuid.UUID(device_id))
    except ValueError:
        raise ValueError("device_id는 UUID여야 합니다.") from None
    if canonical != device_id:
        raise ValueError("device_id는 소문자 하이픈 형식의 UUID여야 합니다.")
    return device_id


def _check_device_name(device_name: object) -> str:
    if not isinstance(device_name, str):
        raise ValueError("device_name은 문자열이어야 합니다.")
    name = device_name.strip()
    if not 1 <= len(name) <= DEVICE_NAME_MAX_LENGTH:
        raise ValueError(f"device_name은 1~{DEVICE_NAME_MAX_LENGTH}자여야 합니다.")
    if _CONTROL_CHARS.search(name):
        raise ValueError("device_name에 제어 문자를 넣을 수 없습니다.")
    return name


def _check_reg_secret(reg_secret: object) -> str:
    # strip하지 않는다. credential 요청이 보내는 원문과 해시가 달라지면 안 된다.
    if not isinstance(reg_secret, str):
        raise ValueError("reg_secret은 문자열이어야 합니다.")
    if not REG_SECRET_MIN_LENGTH <= len(reg_secret) <= REG_SECRET_MAX_LENGTH:
        raise ValueError(
            f"reg_secret은 {REG_SECRET_MIN_LENGTH}~{REG_SECRET_MAX_LENGTH}자여야 합니다."
        )
    return reg_secret


class DeviceRegistryService:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._devices = DeviceRepository(connection)

    def request_registration(
        self, device_id: str, device_name: str, reg_secret: str
    ) -> DeviceStatus:
        """등록을 요청한다(POST /devices/register). 새 단말기는 PENDING 레코드가 된다.

        같은 device_id·같은 reg_secret의 재요청(단말기 재시도, 응답 유실)은 레코드를 바꾸지 않고
        현재 상태(PENDING/ACTIVE/SUSPENDED)를 돌려준다. device_name도 바꾸지 않는다(승인 때 관리자가 정함).
        같은 device_id에 다른 reg_secret이면 RegistrationSecretMismatch.
        입력이 형식에 맞지 않으면 ValueError(DB에는 아무 일도 일어나지 않는다).
        """
        device_id = _check_device_id(device_id)
        name = _check_device_name(device_name)
        secret_hash = hash_credential(_check_reg_secret(reg_secret))
        try:
            record, created = self._devices.register(device_id, name, secret_hash)
            if not created and not hmac.compare_digest(record.reg_secret_hash, secret_hash):
                raise RegistrationSecretMismatch(
                    f"device_id {device_id}는 다른 등록 비밀값으로 이미 등록되어 있습니다."
                )
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        return DeviceStatus(record.status)
