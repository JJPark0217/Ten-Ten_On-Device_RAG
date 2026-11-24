"""오프라인 이력 업로더 OfflineHistoryUploader (상세설계서 6.6절, 9.2절 3번, 체크리스트 P-01).

동기화 에이전트(DeviceSyncAgent)의 3단계가 upload_pending()을 부른다(HistoryUploader 프로토콜).
PENDING 이력을 50건(OFFLINE_UPLOAD_MAX)씩 POST /api/v1/offline-records로 올리고, 서버가 받았거나(accepted) 이미
있다고(duplicates) 답한 건 가운데 보낸 묶음에 있던 것만 UPLOADED로 바꾼다.

되풀이 규칙(ISS-120): count_pending이 0이 될 때까지 되풀이하지 않는다. 깨진 행은 list_pending이 건너뛰고 PENDING으로
남아 계속 세어지기 때문이다. 한 번 올린 묶음의 결과로만 진행한다: 묶음이 가득 찼고(50건) 그 묶음에서 바뀐 행이
1건 이상이면 다음 묶음을 올리고, 아니면 멈춘다. 한 번 부를 때 최대 max_batches 묶음까지. 남은 수(count_pending)는
화면 표시용으로만 쓴다.

예외: ServerUnreachable·ServerTimeout·DeviceRejected는 그대로 올린다(앞 묶음에서 바꾼 것은 이미 커밋되어 있다).
그 밖의 서버 오류(ServerApiError)도 그대로 올린다.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord, OfflineRecordsResponse
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository

logger = logging.getLogger(__name__)


class OfflineRecordsApi(Protocol):
    def upload_offline_records(self, records: list[OfflineRecord]) -> OfflineRecordsResponse: ...


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name}은 1 이상 정수여야 합니다: {value!r}")
    return value


class OfflineHistoryUploader:
    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        api: OfflineRecordsApi,
        history: OfflineHistoryRepository | None = None,
        *,
        batch_size: int = OFFLINE_UPLOAD_MAX,
        max_batches: int = 20,
    ) -> None:
        """connect는 부를 때마다 새 연결을 여는 `with connect() as conn:` 모양의 함수다(정상 종료면 commit, 예외면
        rollback하고 닫는다. device/main.py의 SqliteConnector와 같은 것). 호출자가 닫지 않는 공유 연결이면 안 된다.

        batch_size는 1~OFFLINE_UPLOAD_MAX, max_batches는 1 이상. 아니면 ValueError."""
        self._connect = connect
        self._api = api
        self._history = history if history is not None else OfflineHistoryRepository()
        self._batch_size = _positive_int("batch_size", batch_size)
        if self._batch_size > OFFLINE_UPLOAD_MAX:
            raise ValueError(f"batch_size는 {OFFLINE_UPLOAD_MAX} 이하여야 합니다: {batch_size!r}")
        self._max_batches = _positive_int("max_batches", max_batches)

    def upload_pending(self) -> int:
        """UPLOADED로 바꾼 건수의 합을 돌려준다. 올릴 것이 없으면 서버에 요청하지 않고 0."""
        total = 0
        for _ in range(self._max_batches):
            with self._connect() as conn:
                records = self._history.list_pending(conn, self._batch_size)
            if not records:
                break
            # 요청 중에는 연결(DB 잠금)을 쥐지 않는다. 질의 기록(D-19)이 같은 DB에 써야 하기 때문이다
            response = self._api.upload_offline_records([r.to_offline_record() for r in records])
            sent = [r.record_id for r in records]
            answered = set(response.accepted) | set(response.duplicates)
            unknown = answered.difference(sent)
            if unknown:
                logger.warning("서버가 보내지 않은 record_id를 돌려줘 무시합니다: %s", sorted(unknown))
            done = [record_id for record_id in sent if record_id in answered]
            with self._connect() as conn:
                changed = self._history.mark_uploaded(conn, done)
                conn.commit()   # 다음 묶음이나 요청이 실패해도 이 묶음의 결과는 남긴다
            total += changed
            missing = len(sent) - len(done)
            if missing:
                logger.warning("서버가 답하지 않은 이력 %d건은 PENDING으로 남깁니다", missing)
            # ISS-120: 묶음이 가득 찼고 이번에 바뀐 행이 있을 때만 다음 묶음으로 간다(count_pending으로 되풀이하지 않는다)
            if len(records) < self._batch_size or changed == 0:
                break
        return total

    def pending_count(self) -> int:
        """화면 표시용 남은 수(count_pending)."""
        with self._connect() as conn:
            return self._history.count_pending(conn)
