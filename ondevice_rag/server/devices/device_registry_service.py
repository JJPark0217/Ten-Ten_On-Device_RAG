"""단말기 등록·승인·토큰 발급 서비스 (상세설계서 v4.1 5.5절). 지금은 S-21 request_registration, S-22 approve, S-23 issue_credential, S-24 change_access_level, 토큰 재설정 reset_credential, S-25 suspend, S-26 record_heartbeat, S-27 record_sync_complete가 있다.

규칙
- 인스턴스는 요청 하나가 쓰는 연결 하나에 묶인다(요청마다 새로 만든다). 연결은
  ragcore.database.connect_database로 만든 것이어야 한다(row_factory=sqlite3.Row 필요).
- 공개 메서드 하나가 트랜잭션 하나다. 성공하면 commit, 예외면 rollback한 상태로 돌아온다.
  같은 연결에 다른 쓰기를 이어 붙이려면 이 점을 전제로 해야 한다. 열린 트랜잭션이 있는 연결로 부르면
  호출자의 미커밋 쓰기까지 지우게 되므로 RuntimeError로 거부한다.
  예외: record_heartbeat는 읽기 트랜잭션(직접 BEGIN, rollback으로 닫음)과 last_seen_at 쓰기 트랜잭션 두 개를
  차례로 쓴다. 쓰기는 busy_timeout을 짧게 두고, 잠금 대기 실패(SQLITE_BUSY)는 기록만 건너뛰고 응답을 돌려준다.
  어느 경로든 돌아올 때 열린 트랜잭션은 없고 busy_timeout은 원래 값이다. 읽기 트랜잭션을 연 채 쓰면 SQLite가
  기다리지 않고 바로 BUSY를 내므로 반드시 닫는다.
- 비밀값 원문과 해시는 로그·예외 메시지에 넣지 않는다.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import sqlite3
import uuid
from typing import Protocol

from ondevice_rag.ragcore.domain.api_schemas import CredentialResponse, HeartbeatQuery, HeartbeatReply
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.server.devices.credential_hash import hash_credential
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

logger = logging.getLogger(__name__)

HEARTBEAT_LAST_SEEN_WAIT_MS = 1000   # last_seen_at 쓰기가 잠금을 기다리는 최대 시간. 단말기 heartbeat 제한 시간(2초)보다 짧게
STALE_WARNING_DAYS_DEFAULT = 7       # 설계서 6.7절 초기값. 단말기 presenter 기본값과 같다
STALE_WARNING_DAYS_MAX = 36500
_SQLITE_BUSY = 5                     # 확장 코드(BUSY_SNAPSHOT=517 등)는 & 0xFF로 이 값이 된다

REG_SECRET_MIN_LENGTH = 32     # 단말기는 secrets.token_hex(32) = 64자를 보낸다. 솔트 없는 해시의 전제를 지키는 하한
REG_SECRET_MAX_LENGTH = 512
DEVICE_NAME_MAX_LENGTH = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class RegistrationSecretMismatch(Exception):
    """이미 등록된 device_id에 다른 reg_secret으로 등록을 요청했다. 라우트가 401 TOKEN_INVALID로 바꾼다."""


class AdminPasswordVerifier(Protocol):
    """관리자 암호 확인기. PR #20의 AdminAuthService.verify_password가 그대로 들어맞는다."""

    def verify_password(self, password: str) -> bool: ...


class AdminPasswordMismatch(Exception):
    """관리자 암호가 틀렸다(설정 전 포함). 라우트가 403 ADMIN_PASSWORD_MISMATCH로 바꾼다."""


class DeviceNotActive(Exception):
    """작업이 허용하지 않는 상태의 단말기에 요청했다(reset_credential·change_access_level은 PENDING·SUSPENDED,
    suspend는 PENDING).
    라우트가 422 INVALID_INPUT으로 바꾼다."""


class DeviceNotRegistered(Exception):
    """등록되지 않은 device_id. 라우트가 404 NOT_FOUND로 바꾼다.
    예외: heartbeat 라우트는 record_heartbeat가 이 예외를 올리면 401 TOKEN_INVALID로 바꾼다(단말기 토큰 거절 문구).
    단말기는 heartbeat의 401에서 토큰 복구·재등록 경로로 가고, 404를 받으면 실패만 세기 때문이다."""


class DeviceAlreadyActive(Exception):
    """이미 사용 중(ACTIVE)인 단말기에 현재와 다른 이름·등급으로 승인을 요청했다.
    라우트가 422 INVALID_INPUT으로 바꾼다(409는 8.1절에서 문서 삭제 전용이라 쓰지 않는다).
    등급은 change_access_level로 바꾼다. 같은 값의 재승인은 이 예외 없이 정상 반환한다(멱등)."""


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


def _check_access_level(access_level: object) -> int:
    # 저장소 _check_level은 float 2.0도 통과시키므로 서비스에서는 int만 받는다(bool 제외).
    if isinstance(access_level, bool) or not isinstance(access_level, int):
        raise ValueError("access_level은 정수여야 합니다.")
    if access_level not in (1, 2, 3):
        raise ValueError("access_level은 1, 2, 3 중 하나여야 합니다.")
    return access_level


def _stale_warning_days(raw: object) -> int:
    """server_settings 값을 일수로. 행이 없으면(None, 설정을 쓰는 코드가 없어 기본 상태) 초기값, int()로 읽히지
    않거나 1~36500 밖이면 초기값이다(깨진 값은 debug 로그만). int()가 받는 표기(" 14 ", "+14", "1_4", 전각
    숫자)는 그대로 읽는다. 설정을 쓰는 코드가 없어 엄격하게 거르지 않았고, 설정 API가 생기면 저장 시점에 검증한다."""
    if raw is None:
        return STALE_WARNING_DAYS_DEFAULT
    try:
        days = int(raw)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        logger.debug("stale_warning_days 설정이 정수가 아니라 초기값을 씀")
        return STALE_WARNING_DAYS_DEFAULT
    if not 1 <= days <= STALE_WARNING_DAYS_MAX:
        logger.debug("stale_warning_days 설정이 범위 밖이라 초기값을 씀")
        return STALE_WARNING_DAYS_DEFAULT
    return days


_SQLITE_INT_MAX = 2**63 - 1   # 넘으면 sqlite3 바인딩이 OverflowError(라우트에서 500)가 된다


def _check_applied_level(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("applied_level은 정수여야 합니다.")
    if value not in (1, 2, 3):
        raise ValueError("applied_level은 1, 2, 3 중 하나여야 합니다.")
    return value


def _check_db_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("db_version은 정수여야 합니다.")
    if not 0 <= value <= _SQLITE_INT_MAX:
        raise ValueError("db_version은 0 이상의 정수여야 합니다.")
    return value


def _check_wipe_seq(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("wiped=true 보고에는 정수 wipe_seq가 필요합니다.")
    if not 1 <= value <= _SQLITE_INT_MAX:
        raise ValueError("wipe_seq는 1 이상의 정수여야 합니다.")
    return value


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
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        admin_verifier: AdminPasswordVerifier | None = None,
        require_admin_password: bool = True,
    ) -> None:
        """admin_verifier는 관리자 암호가 필요한 메서드(reset_credential 등)에만 쓴다.
        require_admin_password=False면 그 메서드들이 관리자 암호를 확인하지 않는다(admin.auth_enabled: false).

        검증기는 서비스 연결과 별개의 연결·잠금을 쓰는 앱 공유 객체여야 하고(AdminAuthService), 암호 확인은
        서비스 연결에 트랜잭션이 열리기 전에 한다(느린 PBKDF2 동안 쓰기 잠금을 잡지 않는다)."""
        self._connection = connection
        self._admin_verifier = admin_verifier
        self._require_admin_password = require_admin_password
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

        - 승인 전(PENDING)·이미 수령한 ACTIVE·삭제 지시가 없는 사용 중지(SUSPENDED): 상태만 돌려주고 토큰은 없다.
        - 예외: 토큰 재설정 뒤 사용 중지되어 수령 대기이면서 삭제 지시(wipe_required)가 남은 SUSPENDED는 토큰을
          받는다(status=SUSPENDED와 함께). 토큰이 없으면 heartbeat가 401이라 삭제 지시를 받지 못하기 때문이다.
          이 토큰은 heartbeat와 삭제 완료 보고에만 쓸 수 있다.
          (이미 수령했는데 단말기가 토큰을 잃었다면 이 요청으로는 복구할 수 없다. 관리자가
          reset_credential로 수령 대기를 되돌려야 한다.)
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
            if record.credential_pickup_pending and (
                status is DeviceStatus.ACTIVE or (status is DeviceStatus.SUSPENDED and record.wipe_required)
            ):
                token = secrets.token_urlsafe(32)
                if self._devices.claim_credential(device_id, hash_credential(token)):
                    # 조회와 UPDATE 사이에 상태가 바뀌었을 수 있다(ACTIVE → 삭제 지시가 남은 SUSPENDED도 UPDATE 조건을
                    # 만족한다). UPDATE로 쓰기 잠금을 쥔 지금 다시 읽은 상태를 돌려준다(ISS-154 낮음).
                    claimed = self._devices.get(device_id)
                    if claimed is not None:
                        status = DeviceStatus(claimed.status)
                    self._connection.commit()
                    return CredentialResponse(status=status, device_token=token)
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

    def reset_credential(self, device_id: str, admin_password: str) -> None:
        """토큰 응답이 유실된 단말기를 위해 관리자가 토큰을 재설정한다(관리자 암호 확인).

        옛 토큰은 즉시 무효가 되고 수령 대기로 돌아가, 단말기가 /credential로 새 토큰을 한 번 받는다.
        ACTIVE 단말기만 가능하다(사용 중지 단말기는 그 토큰으로 삭제 지시를 받아야 하므로 막는다. 토큰을 잃은
        사용 중지 단말기는 재승인 → 재설정 순서로 복구한다). 아직 수령 전인 ACTIVE에 불러도 성공한다(멱등).
        wipe_required·wipe_seq·동기화 기록은 건드리지 않는다.
        주의: 토큰을 잃지 않은 단말기를 재설정하면 그 단말기의 현재 토큰도 무효가 된다.
        순서: 입력 검사 → 관리자 암호 → 존재·상태. 암호가 틀리거나 설정 전이면 AdminPasswordMismatch,
        없는 단말기는 DeviceNotRegistered, ACTIVE가 아니면 DeviceNotActive, 형식 오류는 ValueError.
        """
        device_id = self._check_admin_request(device_id, admin_password)
        try:
            if not self._devices.reset_credential(device_id):
                record = self._devices.get(device_id)
                if record is None:
                    raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
                raise DeviceNotActive("사용 중(ACTIVE)인 단말기만 토큰을 재설정할 수 있습니다.")
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        logger.info("토큰 재설정 device_id=%s", device_id)

    def suspend(self, device_id: str, admin_password: str) -> None:
        """단말기를 사용 중지한다(관리자 암호 확인). 토큰은 무효로 하지 않는다(삭제 지시를 받아야 하므로).

        삭제할 로컬 데이터가 있을 수 있으면 wipe_required=1·wipe_seq+1이 된다(조건은 DeviceRepository.suspend).
        이미 SUSPENDED이면 아무것도 바꾸지 않고 정상 반환한다(멱등: 더블클릭·동시 요청·낡은 화면에서도 같은 결과).
        wipe_seq는 ACTIVE에서 처음 중지할 때만 오른다. 동시에 둘이 불러도 UPDATE가 트랜잭션의 첫 문장이라
        늦은 요청은 쓰기 잠금을 기다린 뒤 최신 상태를 보고 멱등 경로로 간다. 대기가 끝나면 OperationalError가
        그대로 올라온다.
        순서: 입력 검사 → 관리자 암호 → 존재·상태. 암호가 틀리거나 설정 전이면 AdminPasswordMismatch(이미 중지된
        단말기여도 암호가 먼저), 없는 단말기는 DeviceNotRegistered, 승인 대기(PENDING)는 DeviceNotActive,
        형식 오류는 ValueError. 토큰·해시·암호는 로그에 넣지 않는다.
        """
        device_id = self._check_admin_request(device_id, admin_password)
        try:
            changed = self._devices.suspend(device_id)
            if not changed:
                record = self._devices.get(device_id)
                if record is None:
                    raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
                status = DeviceStatus(record.status)
                if status is DeviceStatus.PENDING:
                    raise DeviceNotActive("승인 대기 단말기는 사용 중지할 수 없습니다.")
                if status is not DeviceStatus.SUSPENDED:
                    raise RuntimeError(f"사용 중지가 거부되었으나 단말기 상태가 {status}입니다.")
                self._connection.rollback()  # 이미 중지됨: 바꾼 것이 없고, 0행 UPDATE가 연 트랜잭션을 닫는다
                logger.debug("이미 사용 중지된 단말기 device_id=%s", device_id)
                return
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        logger.info("사용 중지 device_id=%s", device_id)

    def approve(
        self, device_id: str, device_name: str, access_level: int, admin_password: str
    ) -> None:
        """단말기를 승인한다(관리자 암호 확인). 이름·권한 등급을 정하고 ACTIVE로 바꾼다.

        - PENDING: 토큰은 만들지 않고 credential_pickup_pending=1(첫 수령은 issue_credential).
        - SUSPENDED(재승인): 토큰이 있으면 그대로 쓰도록 pending=0, 없으면 1. wipe_required·wipe_seq는 건드리지
          않는다(삭제 완료 전 재승인 가능). 토큰을 잃은 사용 중지 단말기는 재승인 뒤 reset_credential로 복구한다.
        - ACTIVE: 이름(strip 후)·등급이 현재와 같으면 아무것도 바꾸지 않고 정상 반환한다(멱등: 더블클릭·낡은
          화면). 다르면 DeviceAlreadyActive(등급은 change_access_level로 바꾼다).
        applied_level·synced_*·reg_secret은 건드리지 않고 이름 중복은 검사하지 않는다(식별은 device_id).
        동시에 둘이 불러도 UPDATE가 트랜잭션의 첫 문장이라 늦은 요청은 쓰기 잠금을 기다린 뒤 최신 상태를 보고
        멱등·거절 경로로 간다. 대기가 끝나면 OperationalError가 그대로 올라온다.
        순서: 입력 검사 → 관리자 암호 → 존재·상태. 암호가 틀리거나 설정 전이면 AdminPasswordMismatch(이미 ACTIVE
        여도 암호가 먼저), 없는 단말기는 DeviceNotRegistered, 형식 오류는 ValueError.
        알려진 한계: 현재 상태를 기대값으로 받지 않으므로, 오래된 화면(PENDING일 때 열어 둔)에서 보낸 승인이 그사이
        사용 중지된 단말기를 다시 ACTIVE로 되돌린다(토큰이 그대로라 다시 질의할 수 있다). ACTIVE 단말기의 이름만
        바꾸는 수단도 없다(사용 중지 후 재승인은 전체 삭제를 부른다). 둘 다 설계서 12장에 팀 확인 항목으로 둔다.
        토큰·해시·암호는 로그에 넣지 않는다.
        """
        name = _check_device_name(device_name)
        level = _check_access_level(access_level)
        device_id = self._check_admin_request(device_id, admin_password)
        try:
            if not self._devices.approve(device_id, name, level):
                record = self._devices.get(device_id)
                if record is None:
                    raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
                status = DeviceStatus(record.status)
                if status is not DeviceStatus.ACTIVE:
                    raise RuntimeError(f"승인이 거부되었으나 단말기 상태가 {status}입니다.")
                if record.device_name != name:
                    raise DeviceAlreadyActive("이미 사용 중인 단말기입니다. 이름은 바꿀 수 없습니다.")
                if record.access_level != level:
                    raise DeviceAlreadyActive(
                        "이미 사용 중인 단말기입니다. 권한 등급은 권한 수정 기능으로 바꾸세요."
                    )
                self._connection.rollback()  # 이미 같은 값으로 승인됨: 바꾼 것이 없고, 0행 UPDATE가 연 트랜잭션을 닫는다
                logger.debug("이미 같은 값으로 승인된 단말기 device_id=%s", device_id)
                return
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        logger.info("단말기 승인 device_id=%s access_level=%s", device_id, level)

    def change_access_level(self, device_id: str, access_level: int, admin_password: str) -> None:
        """사용 중(ACTIVE) 단말기의 권한 등급을 바꾼다(관리자 암호 확인). 상향·하향 모두 즉시 access_level만 바꾼다.

        applied_level·토큰·wipe_required·wipe_seq·동기화 기록은 건드리지 않는다. "반영 대기"는
        access_level ≠ applied_level로 계산하는 값이라 저장하지 않으며, 단말기가 연결되어 다음 동기화를 마치고
        보고하면 풀린다(5.5절).
        - 이미 같은 등급이면 아무것도 바꾸지 않고 정상 반환한다(멱등: 더블클릭·낡은 화면).
        - PENDING·SUSPENDED는 DeviceNotActive. 승인 대기·사용 중지 단말기의 등급은 (재)승인 때 정한다.
        - 0행 UPDATE도 쓰기 잠금을 잡은 채 트랜잭션을 열어 두므로 뒤이은 get은 같은 상태를 본다(경쟁 없음).
        순서: 입력 검사(등급 → device_id → 암호 형식) → 관리자 암호 → 존재·상태. 암호가 틀리거나 설정 전이면
        AdminPasswordMismatch(같은 등급이어도 암호가 먼저), 없는 단말기는 DeviceNotRegistered, 형식 오류는 ValueError.

        하향이 반영되려면 다른 쪽이 다음을 지켜야 한다(이 메서드는 바꾸지 않는다):
        S-26은 heartbeat가 보고한 applied_level과 비교해 sync_required를 정하고, S-27은 보고값을 그대로 기록하며,
        S-34는 페이지마다 그 요청에서 인증한 현재 access_level로 문서를 거르고, P-08은 전달할 때 현재 등급으로
        다시 거른다.
        알려진 한계(설계서 12장 팀 확인 항목): 동기화 커밋 전까지, 그리고 오프라인 모드 고정 중에는(heartbeat 없음)
        단말기가 기존 등급의 문서를 오프라인 질의로 검색할 수 있고, 단말기에 이미 받은 사후 검증 결과·오프라인
        이력의 근거는 하향 동기화로 지워지지 않는다. 현재 값을 기대값으로 받지 않으므로 낡은 화면의 요청이 늦게
        오면 마지막 쓰기가 이긴다(의도적인 하향을 낡은 상향이 되돌릴 수도 있다). S-28 인증 직후 변경이 커밋되면
        그 요청 하나는 옛 등급으로 처리된다(chunk 페이지는 최대 한 페이지).
        로그에는 device_id와 등급만 남기고 비밀값은 넣지 않는다.
        """
        level = _check_access_level(access_level)
        device_id = self._check_admin_request(device_id, admin_password)
        try:
            if not self._devices.set_access_level(device_id, level):
                record = self._devices.get(device_id)
                if record is None:
                    raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
                status = DeviceStatus(record.status)
                if status is not DeviceStatus.ACTIVE:
                    raise DeviceNotActive(
                        "승인 대기·사용 중지 단말기의 권한 등급은 승인할 때 정합니다."
                    )
                if record.access_level != level:
                    raise RuntimeError(
                        f"권한 등급 변경이 거부되었으나 단말기가 ACTIVE이고 등급이 {record.access_level}입니다."
                    )
                self._connection.rollback()  # 이미 같은 등급: 바꾼 것이 없고, 0행 UPDATE가 연 트랜잭션을 닫는다
                logger.debug("이미 같은 권한 등급의 단말기 device_id=%s access_level=%s", device_id, level)
                return
            record = self._devices.get(device_id)   # 같은 트랜잭션: 쓰기 잠금을 잡고 있어 방금 쓴 값이 보인다
            applied = None if record is None else record.applied_level
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        logger.info("권한 등급 변경 device_id=%s access_level=%s applied_level=%s", device_id, level, applied)

    def record_sync_complete(
        self,
        device_id: str,
        *,
        db_version: int | None,
        applied_level: int | None,
        wiped: bool = False,
        wipe_seq: int | None = None,
    ) -> bool:
        """동기화 완료 보고를 기록한다(POST /sync/complete, S-27). 단말기 토큰으로 인증된 내부 호출이라 관리자
        암호는 받지 않는다(device_id는 S-28이 돌려준 DeviceIdentity.device_id).

        - wiped=False: 보고한 applied_level·db_version과 서버 수신 시각을 그대로 기록한다. access_level로 덮거나
          깎지 않는다(하향 뒤 applied_level > access_level이 정상이고, 그 차이가 "반영 대기"다).
          ACTIVE이고 wipe_required=0일 때만 반영한다(삭제 지시 중이거나 사용 중지인 단말기의 보고는 무시).
        - wiped=True: 보고한 wipe_seq가 현재 번호와 맞고 wipe_required=1일 때만 wipe_required를 0으로 바꾸고
          applied_level·synced_db_version을 비운다(낡거나 중복된 보고는 무시). db_version·applied_level은
          기록하지 않으므로 검사하지 않는다(어떤 값이든 삭제 완료를 막지 않는다. 저장소로도 None을 넘긴다).
        반환: 기록했으면 True, 무시했으면 False. 라우트는 둘 다 204로 응답한다(멱등). 없는 단말기도 False다
        (인증을 거친 호출이라 구분하지 않는다). doc_count는 저장하지 않아 받지 않는다.
        형식 오류는 ValueError(DB 무변경): wipe_seq는 wiped=True일 때만, 1 이상 정수. db_version은 0 이상 정수
        (wiped=False). applied_level은 None 또는 1~3 정수(wiped=False).
        건드리지 않는 것: access_level·status·토큰·wipe_seq·last_seen_at(heartbeat 몫).
        남는 한계: 보고에 순서 번호가 없어 늦게 도착한 옛 wiped=False 보고가 최신 기록을 덮을 수 있고, 사용 중지 전
        지연된 보고 하나가 삭제 완료와 재승인 뒤에 도착하면 구분하지 못한다(동기화 워커가 하나라 드묾).
        """
        device_id = _check_device_id(device_id)
        if not isinstance(wiped, bool):
            raise ValueError("wiped는 true 또는 false여야 합니다.")
        if wiped:
            seq = _check_wipe_seq(wipe_seq)
            level: int | None = None
            version: int | None = None
        else:
            if wipe_seq is not None:
                raise ValueError("wipe_seq는 wiped=true 보고에만 보냅니다.")
            seq = None
            version = _check_db_version(db_version)
            level = None if applied_level is None else _check_applied_level(applied_level)
        self._require_clean_connection()
        try:
            recorded = self._devices.record_sync_complete(
                device_id,
                applied_level=level,
                synced_db_version=version,
                wiped=wiped,
                wipe_seq=seq,
            )
            if recorded:
                self._connection.commit()
            else:
                self._connection.rollback()  # 0행 UPDATE가 연 트랜잭션을 닫는다
        except BaseException:
            self._connection.rollback()
            raise
        if recorded:
            logger.info(
                "동기화 완료 보고 device_id=%s wiped=%s applied_level=%s db_version=%s",
                device_id, wiped, level, version,
            )
        else:
            logger.debug("무시한 동기화 완료 보고 device_id=%s wiped=%s", device_id, wiped)
        return recorded

    def record_heartbeat(self, device: DeviceIdentity, report: HeartbeatQuery) -> HeartbeatReply:
        """heartbeat를 처리한다(GET /devices/me/heartbeat, S-26). 단말기 토큰으로 인증된 내부 호출이라 관리자
        암호는 받지 않는다. 마지막 연결 시각을 기록하고 응답(동기화 필요·삭제 지시·결과 대기)을 계산한다.

        - device: S-28이 돌려준 DeviceIdentity. device_id만 쓴다(나머지는 인증 시점의 스냅샷이라 읽기 단계에서
          레코드를 다시 읽는다). report: 단말기가 보고한 db_version·applied_level.
        - sync_required: 레코드가 ACTIVE이고 wipe_required=0일 때만, 보고한 db_version이 서버 DB 버전과 다르거나
          **보고한** applied_level이 access_level과 다르면 참이다. 서버가 기록한 applied_level이나
          DeviceIdentity.applied_level을 쓰지 않는다(완료 보고가 유실돼 기록과 실제가 달라도 권한 하향이 동기화되게).
          SUSPENDED·삭제 지시 중에는 거짓이다. 그 동안의 동기화 완료 보고는 기록되지 않으며(record_sync_complete),
          삭제 완료 보고 뒤 단말기가 applied_level·db_version을 비우므로 다음 heartbeat에서 참이 되어 동기화가
          바로 시작된다. 설계서 5.5절 문구("값이 다르면 참")보다 좁은 규칙이다(팀 확인 필요).
        - wipe_required·wipe_seq: 레코드 값 그대로다. wipe_seq를 싣지 않으면 단말기가 삭제 완료 보고를 인정받지
          못한다.
        - stale_warning_days: server_settings 값이 1~36500의 정수면 그 값, 없거나 깨졌으면 7이다(깨진 값은 debug
          로그만 남긴다. 5초마다 단말기 수만큼 오므로 warning으로 쌓지 않는다).
        - results_ready: ACTIVE 단말기면 PostVerificationRepository.has_undelivered(그 단말기에 delivered_at이 빈
          판정이 있는가)를 같은 읽기 스냅샷에서 계산한다. SUSPENDED는 판정 결과 API를 부를 수 없으므로(403) 항상
          거짓이다(참이면 단말기가 주기마다 403을 받는다). delivered_at은 응답 시점이 아니라 단말기가 다음 요청에
          그 커서를 다시 보냈을 때 찍힌다(PostVerificationReporter.results_for: 커서 이하 확인). 단말기는 빈 페이지가
          올 때까지 되풀이하므로 마지막 요청이 앞의 것을 모두 확인하고 False로 돌아간다. 응답이 유실되면 참으로
          남아 옛 커서로 다시 받는다. 권한 재확인으로 답변·근거를 비워 보낸 판정도 전달로 세므로 되풀이되지 않는다.

        흐름(모듈 독스트링의 트랜잭션 예외): ① 입력 검사 → 열린 트랜잭션 검사 ② 읽기 단계: 직접 BEGIN으로 같은
        스냅샷에서 레코드·DB 버전·설정을 읽고 응답을 계산한 뒤 rollback으로 닫는다 ③ 쓰기 단계: busy_timeout을
        HEARTBEAT_LAST_SEEN_WAIT_MS로 줄여 last_seen_at을 기록하고 commit하며, 끝나면 원래 값으로 되돌린다.
        쓰기가 잠금 대기로 실패하면(다른 쓰기가 오래 잠금을 쥔 경우) 기록만 건너뛰고 응답은 돌려준다. 단말기는
        heartbeat 제한 시간(2초)을 넘기면 연결 실패로 세기 때문이다. 잠금이 아닌 실패(읽기 전용 DB, commit 실패
        등)는 그대로 올라온다. 응답은 last_seen_at 기록보다 조금 앞선 시점의 상태이며, 그 사이에 커밋된 사용 중지·
        삭제 완료 보고는 다음 heartbeat에 반영된다. 라우트는 요청마다 새 연결로 불러야 한다.
        없는 단말기는 DeviceNotRegistered(heartbeat 라우트는 401 TOKEN_INVALID로 바꾼다. 단말기가 토큰 복구·재등록
        경로로 가게 하려는 것이다), 형식 오류는 ValueError(DB 무변경).
        토큰·해시는 다루지 않고, 정상 경로는 debug 로그만 남긴다.
        """
        device_id = _check_device_id(device.device_id)
        version = _check_db_version(report.db_version)
        applied = None if report.applied_level is None else _check_applied_level(report.applied_level)
        self._require_clean_connection()
        reply = self._read_heartbeat_reply(device_id, version, applied)
        self._touch_last_seen(device_id)
        return reply

    def _read_heartbeat_reply(self, device_id: str, reported_version: int, reported_level: int | None) -> HeartbeatReply:
        try:
            # 이 연결 설정(DEFERRED)에서는 SELECT가 트랜잭션을 열지 않아 세 읽기 사이에 다른 연결의 커밋이 보인다.
            # 직접 BEGIN을 실행해 같은 스냅샷에서 읽는다.
            self._connection.execute("BEGIN")
            record = self._devices.get(device_id)
            if record is None:
                raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
            server_version = DbVersionLedger.current_version(self._connection)
            raw_days = ServerSettingsRepository(self._connection).get("stale_warning_days")
            results_ready = (
                DeviceStatus(record.status) is DeviceStatus.ACTIVE
                and PostVerificationRepository(self._connection).has_undelivered(device_id)
            )
        finally:
            # 읽기 트랜잭션을 연 채 쓰면 SQLite가 기다리지 않고 BUSY를 낸다. 성공·실패 모두 여기서 닫는다.
            self._connection.rollback()
        status = DeviceStatus(record.status)
        sync_required = (
            status is DeviceStatus.ACTIVE
            and not record.wipe_required
            and (reported_version != server_version or reported_level != record.access_level)
        )
        return HeartbeatReply(
            device_status=status,
            access_level=record.access_level,
            server_db_version=server_version,
            sync_required=sync_required,
            wipe_required=record.wipe_required,
            wipe_seq=record.wipe_seq,
            stale_warning_days=_stale_warning_days(raw_days),
            results_ready=results_ready,
        )

    def _touch_last_seen(self, device_id: str) -> None:
        """last_seen_at을 기록한다. 잠금 대기로 실패하면 기록만 건너뛴다. busy_timeout은 항상 원래 값으로 돌린다."""
        previous = int(self._connection.execute("PRAGMA busy_timeout").fetchone()[0])
        try:
            self._connection.execute(f"PRAGMA busy_timeout = {HEARTBEAT_LAST_SEEN_WAIT_MS}")
            try:
                touched = self._devices.touch_last_seen(device_id)
                self._connection.commit()
            except BaseException as error:
                self._connection.rollback()
                code = getattr(error, "sqlite_errorcode", None)
                if isinstance(error, sqlite3.OperationalError) and code is not None and code & 0xFF == _SQLITE_BUSY:
                    logger.debug("last_seen_at 기록을 건너뜀(쓰기 잠금 대기 초과) device_id=%s", device_id)
                    return
                raise
            if not touched:
                logger.debug("last_seen_at을 기록하려 했으나 단말기가 없음 device_id=%s", device_id)
        finally:
            try:
                self._connection.execute(f"PRAGMA busy_timeout = {previous}")
            except sqlite3.Error:
                logger.debug("busy_timeout 복원 실패", exc_info=True)

    def _check_admin_request(self, device_id: str, admin_password: str) -> str:
        """관리자 암호가 필요한 메서드의 공통 앞부분. 입력 검사 → 확인기 존재 → 열린 트랜잭션 → 암호 확인.
        암호 확인은 트랜잭션을 열기 전에 한다(느린 PBKDF2 동안 쓰기 잠금을 잡지 않는다).
        암호 확인을 끈 서비스(require_admin_password=False)는 입력 검사와 열린 트랜잭션 검사만 한다."""
        device_id = _check_device_id(device_id)
        if not self._require_admin_password:
            self._require_clean_connection()
            return device_id
        if not isinstance(admin_password, str) or not admin_password:
            raise ValueError("admin_password는 비어 있지 않은 문자열이어야 합니다.")
        if self._admin_verifier is None:
            raise RuntimeError("관리자 암호 확인기가 설정되지 않았습니다.")
        self._require_clean_connection()
        if not self._admin_verifier.verify_password(admin_password):
            raise AdminPasswordMismatch("관리자 암호가 일치하지 않습니다.")
        return device_id

    def _require_clean_connection(self) -> None:
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")
