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

import sqlite3
from collections.abc import Callable
from typing import Protocol

from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord, OfflineRecordsResponse
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository


class OfflineRecordsApi(Protocol):
    def upload_offline_records(self, records: list[OfflineRecord]) -> OfflineRecordsResponse: ...


class OfflineHistoryUploader:
    def __init__(
        self,
        connect: Callable[[], sqlite3.Connection],
        api: OfflineRecordsApi,
        history: OfflineHistoryRepository | None = None,
        *,
        batch_size: int = OFFLINE_UPLOAD_MAX,
        max_batches: int = 20,
    ) -> None:
        """connect는 부를 때마다 새 연결(호출자가 닫지 않는 공유 연결이면 안 된다. device/main.py의 connect와 같은 것)."""
        raise NotImplementedError

    def upload_pending(self) -> int:
        """UPLOADED로 바꾼 건수의 합을 돌려준다. 올릴 것이 없으면 서버에 요청하지 않고 0."""
        raise NotImplementedError

    def pending_count(self) -> int:
        """화면 표시용 남은 수(count_pending)."""
        raise NotImplementedError
