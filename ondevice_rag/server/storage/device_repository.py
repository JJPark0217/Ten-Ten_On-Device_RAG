"""devices 테이블 저장소 (상세설계서 v4.1 5.5절, 7.2절).

규칙
- 연결은 생성자로 받고 commit/rollback은 호출자가 한다(상태 변경은 한 건마다 커밋).
  명령 하나가 끝나면 호출자가 반드시 commit 또는 rollback 해야 한다(조회만 한 경우 포함).
- 한 연결은 한 스레드만 쓴다. 요청마다 새 연결을 열어야 다른 요청의 미커밋 쓰기가 섞이지 않는다.
- 토큰·등록 비밀값의 해시 계산과 비교는 서비스 책임이다. 여기서는 이미 해시된 문자열만 받는다.
- 시각은 UTC ISO-8601 문자열이다. 변경 메서드는 행이 바뀌었으면 True를 돌려준다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

_VALID_LEVELS = (1, 2, 3)


@dataclass(frozen=True)
class DeviceRecord:
    device_id: str
    device_name: str | None
    status: str
    access_level: int | None
    applied_level: int | None
    reg_secret_hash: str
    device_token_hash: str | None
    credential_pickup_pending: bool
    wipe_required: bool
    wipe_seq: int
    synced_db_version: int | None
    synced_at: str | None
    last_seen_at: str | None
    registered_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_level(level: int | None, *, allow_none: bool = False) -> None:
    if level is None and allow_none:
        return
    if isinstance(level, bool) or level not in _VALID_LEVELS:
        raise ValueError("access_level은 1, 2, 3 중 하나여야 합니다.")


def _to_record(row: sqlite3.Row) -> DeviceRecord:
    return DeviceRecord(
        device_id=row["device_id"],
        device_name=row["device_name"],
        status=row["status"],
        access_level=row["access_level"],
        applied_level=row["applied_level"],
        reg_secret_hash=row["reg_secret_hash"],
        device_token_hash=row["device_token_hash"],
        credential_pickup_pending=bool(row["credential_pickup_pending"]),
        wipe_required=bool(row["wipe_required"]),
        wipe_seq=row["wipe_seq"],
        synced_db_version=row["synced_db_version"],
        synced_at=row["synced_at"],
        last_seen_at=row["last_seen_at"],
        registered_at=row["registered_at"],
    )


class DeviceRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    # ---- 조회 ----
    def get(self, device_id: str) -> DeviceRecord | None:
        row = self._connection.execute(
            "SELECT * FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()
        return None if row is None else _to_record(row)

    def get_by_token_hash(self, token_hash: str) -> DeviceRecord | None:
        if not token_hash:
            return None
        row = self._connection.execute(
            "SELECT * FROM devices WHERE device_token_hash = ?", (token_hash,)
        ).fetchone()
        return None if row is None else _to_record(row)

    def list_all(self) -> list[DeviceRecord]:
        rows = self._connection.execute(
            "SELECT * FROM devices ORDER BY registered_at, device_id"
        ).fetchall()
        return [_to_record(row) for row in rows]

    # ---- 등록·승인 ----
    def register(
        self,
        device_id: str,
        device_name: str,
        reg_secret_hash: str,
        now: str | None = None,
    ) -> tuple[DeviceRecord, bool]:
        """PENDING 행을 넣는다. 이미 있으면 바꾸지 않고 (기존 레코드, False)를 돌려준다.

        reg_secret_hash가 기존과 같은지는 서비스가 돌려받은 레코드로 비교한다.
        """
        cursor = self._connection.execute(
            """INSERT INTO devices(device_id, device_name, status, reg_secret_hash, registered_at)
               VALUES (?, ?, 'PENDING', ?, ?)
               ON CONFLICT(device_id) DO NOTHING""",
            (device_id, device_name, reg_secret_hash, now or _now()),
        )
        created = cursor.rowcount == 1
        record = self.get(device_id)
        assert record is not None
        return record, created

    def approve(self, device_id: str, device_name: str, access_level: int) -> bool:
        """PENDING·SUSPENDED 단말기를 ACTIVE로 바꾸고 이름·등급을 정한다.

        토큰이 아직 없으면 credential_pickup_pending=1, 이미 있으면(사용 중지 후 재승인) 기존
        토큰을 그대로 쓰도록 0으로 둔다. wipe_required는 건드리지 않는다.
        이미 ACTIVE인 단말기는 바꾸지 않는다(이름·등급이 조용히 덮어써지지 않게. 등급 변경은 set_access_level).
        없는 단말기와 이미 ACTIVE인 단말기는 모두 False이므로 구분이 필요하면 호출자가 get으로 확인한다.
        """
        _check_level(access_level)
        cursor = self._connection.execute(
            """UPDATE devices
               SET status = 'ACTIVE', device_name = ?, access_level = ?,
                   credential_pickup_pending = CASE WHEN device_token_hash IS NULL THEN 1 ELSE 0 END
               WHERE device_id = ? AND status IN ('PENDING', 'SUSPENDED')""",
            (device_name, access_level, device_id),
        )
        return cursor.rowcount == 1

    def claim_credential(self, device_id: str, token_hash: str) -> bool:
        """토큰 해시 저장과 수령 대기 해제를 한 문장으로 처리한다. 동시에 불러도 한 번만 True.

        ACTIVE이면서 수령 대기인 단말기가 대상이다. 예외로 SUSPENDED이면서 수령 대기이고 삭제 지시가 남은
        (wipe_required=1) 단말기도 받는다. 토큰을 재설정한 뒤 사용 중지하면 이 상태가 되는데, 토큰이 없으면
        heartbeat가 401이라 삭제 지시를 영영 받지 못하기 때문이다. 사용 중지 단말기의 토큰은 heartbeat와 삭제
        완료 보고에만 쓸 수 있다(DeviceTokenVerifier). 삭제 지시가 없는 사용 중지 단말기는 받지 못한다.
        """
        if not token_hash:
            raise ValueError("token_hash가 비어 있습니다.")
        cursor = self._connection.execute(
            """UPDATE devices SET device_token_hash = ?, credential_pickup_pending = 0
               WHERE device_id = ? AND credential_pickup_pending = 1
                 AND (status = 'ACTIVE' OR (status = 'SUSPENDED' AND wipe_required = 1))""",
            (token_hash, device_id),
        )
        return cursor.rowcount == 1

    def reset_credential(self, device_id: str) -> bool:
        """토큰 응답이 유실된 ACTIVE 단말기를 위해 토큰을 비우고 다시 수령 대기로 돌린다."""
        cursor = self._connection.execute(
            """UPDATE devices SET device_token_hash = NULL, credential_pickup_pending = 1
               WHERE device_id = ? AND status = 'ACTIVE'""",
            (device_id,),
        )
        return cursor.rowcount == 1

    # ---- 상태 변경 ----
    def set_access_level(self, device_id: str, access_level: int) -> bool:
        """ACTIVE 단말기의 권한 등급을 바꾼다. applied_level·토큰·삭제 지시는 건드리지 않는다.

        없는 단말기, ACTIVE가 아닌 단말기(승인 때 정하므로), 이미 같은 등급인 단말기는 모두 False이므로
        구분이 필요하면 호출자가 get으로 확인한다. 등급이 NULL인 ACTIVE 행(비정상)은 `IS NOT` 덕에 고쳐진다.
        """
        _check_level(access_level)
        cursor = self._connection.execute(
            """UPDATE devices SET access_level = ?
               WHERE device_id = ? AND status = 'ACTIVE' AND access_level IS NOT ?""",
            (access_level, device_id, access_level),
        )
        return cursor.rowcount == 1

    def suspend(self, device_id: str) -> bool:
        """ACTIVE만 SUSPENDED로 바꾼다. 토큰은 그대로 둔다.

        삭제할 로컬 데이터가 있을 수 있으면 wipe_required=1로 올리고 wipe_seq(삭제 지시 번호)를 1 올린다.
        "있을 수 있다"는 다음 셋 중 하나라도 해당하는 경우다.
        - 토큰이 있다(수령한 적이 있음).
        - heartbeat 기록(last_seen_at)이 있다. heartbeat는 유효한 토큰이 있어야 성공하고 last_seen_at은 heartbeat만
          쓰므로, 토큰을 받아 쓴 적이 있다는 증거다. 단말기는 heartbeat로 연결을 확인한 뒤에야 동기화하므로 동기화를
          했다면 이 기록이 먼저 남는다. 토큰 재설정(reset_credential)은 토큰을 비우지만 이 기록은 남긴다(ISS-154 ①:
          동기화를 마쳤으나 완료 보고가 서버에 닿기 전에 재설정 → 사용 중지하면 동기화 기록이 NULL이어도 지시가 간다).
        - 동기화 기록(applied_level·synced_db_version)이 남아 있다.
        셋 다 없으면 새 지시를 올리지 않고 wipe_required·wipe_seq를 그대로 둔다(재승인 뒤 삭제가 끝나지 않은
        단말기의 기존 지시는 지우지 않는다).
        삭제 완료 뒤 재승인한 단말기는 토큰이나 heartbeat 기록이 남으므로, 그 뒤 동기화하지 않았더라도 다시
        사용 중지하면 지시가 또 걸린다(재설정 여부와 같다. 빈 삭제 한 번이 더 들고, 데이터가 남는 쪽보다 안전하다).
        토큰이 없는 채 지시가 올라간 단말기는 수령 대기(credential_pickup_pending=1)이므로 사용 중지 상태에서도
        issue_credential로 토큰을 한 번 받아 heartbeat에서 지시를 받는다.
        남는 한계: heartbeat의 last_seen_at 쓰기는 잠금 대기가 길면 건너뛰므로, 첫 heartbeat부터 동기화를 마칠
        때까지 기록이 한 번도 남지 않고 완료 보고도 유실된 극단 사례는 놓친다. 서버 DB를 초기화한 뒤 같은 id로
        다시 등록(새 행)한 단말기는 수령 전에 사용 중지하면 옛 데이터가 있어도 지시가 가지 않는다(원래 있던 틈).
        없는 단말기와 이미 중지된 단말기는 모두 False이므로 구분이 필요하면 호출자가 get으로 확인한다.
        """
        cursor = self._connection.execute(
            """UPDATE devices
               SET status = 'SUSPENDED',
                   wipe_required = CASE WHEN device_token_hash IS NOT NULL OR last_seen_at IS NOT NULL
                       OR applied_level IS NOT NULL OR synced_db_version IS NOT NULL THEN 1 ELSE wipe_required END,
                   wipe_seq = CASE WHEN device_token_hash IS NOT NULL OR last_seen_at IS NOT NULL
                       OR applied_level IS NOT NULL OR synced_db_version IS NOT NULL THEN wipe_seq + 1 ELSE wipe_seq END
               WHERE device_id = ? AND status = 'ACTIVE'""",
            (device_id,),
        )
        return cursor.rowcount == 1

    def touch_last_seen(self, device_id: str, now: str | None = None) -> bool:
        cursor = self._connection.execute(
            "UPDATE devices SET last_seen_at = ? WHERE device_id = ?",
            (now or _now(), device_id),
        )
        return cursor.rowcount == 1

    def record_sync_complete(
        self,
        device_id: str,
        applied_level: int | None,
        synced_db_version: int | None,
        wiped: bool,
        now: str | None = None,
        wipe_seq: int | None = None,
    ) -> bool:
        """동기화 완료 보고를 기록한다.

        wiped=True는 삭제 완료 보고다. 보고한 wipe_seq가 현재 삭제 지시 번호와 같고 wipe_required=1일 때만
        적용한다(applied_level·synced_db_version을 비우고 wipe_required=0, 전달된 두 값은 무시).
        번호가 다르거나 이미 완료된 낡은·중복 보고는 False이며 아무것도 바꾸지 않는다(서비스는 204로 멱등 처리).
        wiped=True에 wipe_seq가 없거나 1 미만이면 ValueError.
        wiped=False는 ACTIVE이고 wipe_required=0일 때만 반영한다(삭제 지시 중이거나 사용 중지인 단말기의 보고는 무시).
        남는 한계: 사용 중지 전에 보낸 wiped=False 요청 하나가 지연된 채 삭제 완료와 재승인까지 모두 끝난 뒤에야
        도착하면 구분하지 못한다(보고에 번호가 없다). 재승인 직후 단말기가 바로 동기화를 보고하므로 값이 곧 덮인다.
        """
        _check_level(applied_level, allow_none=True)
        stamp = now or _now()
        if wiped:
            if isinstance(wipe_seq, bool) or not isinstance(wipe_seq, int) or wipe_seq < 1:
                raise ValueError("wiped=True 보고에는 1 이상의 wipe_seq가 필요합니다.")
            cursor = self._connection.execute(
                """UPDATE devices
                   SET applied_level = NULL, synced_db_version = NULL, synced_at = ?, wipe_required = 0
                   WHERE device_id = ? AND wipe_required = 1 AND wipe_seq = ?""",
                (stamp, device_id, wipe_seq),
            )
        else:
            cursor = self._connection.execute(
                """UPDATE devices
                   SET applied_level = ?, synced_db_version = ?, synced_at = ?
                   WHERE device_id = ? AND status = 'ACTIVE' AND wipe_required = 0""",
                (applied_level, synced_db_version, stamp, device_id),
            )
        return cursor.rowcount == 1
