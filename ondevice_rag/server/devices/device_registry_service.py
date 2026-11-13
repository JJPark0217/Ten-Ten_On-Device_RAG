"""단말기 등록·승인·토큰 발급 서비스 (상세설계서 v3 5.5절). 지금은 S-21 request_registration, S-23 issue_credential이 있다.

규칙
- 인스턴스는 요청 하나가 쓰는 연결 하나에 묶인다(요청마다 새로 만든다). 연결은
  ragcore.database.connect_database로 만든 것이어야 한다(row_factory=sqlite3.Row 필요).
- 공개 메서드 하나가 트랜잭션 하나다. 성공하면 commit, 예외면 rollback한 상태로 돌아온다.
  같은 연결에 다른 쓰기를 이어 붙이려면 이 점을 전제로 해야 한다. 열린 트랜잭션이 있는 연결로 부르면
  호출자의 미커밋 쓰기까지 지우게 되므로 RuntimeError로 거부한다.
- 비밀값 원문과 해시는 로그·예외 메시지에 넣지 않는다.
"""
from __future__ import annotations

import hmac
import re
import secrets
import sqlite3
import uuid

from ondevice_rag.ragcore.domain.api_schemas import CredentialResponse
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.storage.device_repository import DeviceRepository

REG_SECRET_MIN_LENGTH = 32     # 단말기는 secrets.token_hex(32) = 64자를 보낸다. 솔트 없는 해시의 전제를 지키는 하한
REG_SECRET_MAX_LENGTH = 512
DEVICE_NAME_MAX_LENGTH = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class RegistrationSecretMismatch(Exception):
    """이미 등록된 device_id에 다른 reg_secret으로 등록을 요청했다. 라우트가 401 TOKEN_INVALID로 바꾼다."""


class DeviceNotRegistered(Exception):
    """등록되지 않은 device_id. 라우트가 404 NOT_FOUND로 바꾼다."""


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
        self._require_clean_connection()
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

    def issue_credential(self, device_id: str, reg_secret: str) -> CredentialResponse:
        """토큰을 수령한다(POST /devices/{device_id}/credential). 승인 뒤 첫 수령에서만 토큰 원문을 준다.

        - 승인 전(PENDING)·사용 중지(SUSPENDED)·이미 수령한 ACTIVE: 상태만 돌려주고 토큰은 없다.
          (이미 수령했는데 단말기가 토큰을 잃었다면 이 요청으로는 복구할 수 없다. reset_credential로
          수령 대기를 되돌리는 관리 경로는 아직 설계에 없다.)
        - 승인 뒤 첫 수령: 토큰 생성 → claim_credential(해시만 저장) → commit 성공 → 원문 반환 순서다.
          commit이 실패하면 rollback하고 예외를 올리며 원문은 어디에도 나가지 않는다. 반대로 commit은
          됐는데 응답이 단말기에 닿지 못하면 토큰을 잃는다.
        - 동시에 불러도 claim_credential의 조건부 UPDATE 덕에 한 요청만 토큰을 받는다. 진 요청은 다시 읽은
          실제 상태를 토큰 없이 돌려준다. 조회는 잠금 없이 하고 UPDATE가 트랜잭션의 첫 문장이라 쓰기 잠금은
          busy 대기(연결의 timeout)로 잡힌다. 대기가 끝나면 OperationalError가 그대로 올라온다.
        등록되지 않은 device_id는 DeviceNotRegistered, 비밀값이 다르면 RegistrationSecretMismatch,
        형식 오류는 ValueError.
        """
        device_id = _check_device_id(device_id)
        secret_hash = hash_credential(_check_reg_secret(reg_secret))
        self._require_clean_connection()
        try:
            record = self._devices.get(device_id)
            if record is None:
                raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
            if not hmac.compare_digest(record.reg_secret_hash, secret_hash):
                raise RegistrationSecretMismatch(
                    f"device_id {device_id}의 등록 비밀값이 일치하지 않습니다."
                )
            status = DeviceStatus(record.status)
            if status is DeviceStatus.ACTIVE and record.credential_pickup_pending:
                token = secrets.token_urlsafe(32)
                if self._devices.claim_credential(device_id, hash_credential(token)):
                    self._connection.commit()
                    return CredentialResponse(status=DeviceStatus.ACTIVE, device_token=token)
                # 조회와 UPDATE 사이에 다른 요청이 먼저 수령했거나 상태가 바뀌었다. 실제 상태를 다시 읽는다.
                self._connection.rollback()
                latest = self._devices.get(device_id)
                if latest is None:
                    raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
                status = DeviceStatus(latest.status)
            self._connection.rollback()  # 읽기만 했다. 열린 트랜잭션이 남지 않게 한다
            return CredentialResponse(status=status)
        except BaseException:
            self._connection.rollback()
            raise

    def _require_clean_connection(self) -> None:
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")
