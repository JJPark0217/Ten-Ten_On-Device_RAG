"""오프라인 이력 업로더 OfflineHistoryUploader (상세설계서 6.6절, 9.2절 3번, 체크리스트 P-01).

동기화 에이전트(DeviceSyncAgent)의 3단계가 upload_pending()을 부른다(HistoryUploader 프로토콜).
PENDING 이력을 50건(OFFLINE_UPLOAD_MAX)씩 POST /api/v1/offline-records로 올리고, 서버가 받았거나(accepted) 이미
있다고(duplicates) 답한 건 가운데 보낸 묶음에 있던 것만 UPLOADED로 바꾼다.

되풀이 규칙(ISS-120): count_pending이 0이 될 때까지 되풀이하지 않는다. 깨진 행은 list_pending이 건너뛰고 PENDING으로
남아 계속 세어지기 때문이다. 한 번 올린 묶음의 결과로만 진행한다: 묶음이 가득 찼고(50건) 그 묶음에서 바뀐 행이
1건 이상이면 다음 묶음을 올리고, 아니면 멈춘다. 한 번 부를 때 최대 max_batches 묶음까지. 남은 수(count_pending)는
화면 표시용으로만 쓴다.

거절된 묶음(422): 서버 접수기는 묶음 가운데 한 건이라도 규칙에 어긋나면 묶음 전체를 422로 거절한다. 그대로 두면 같은 앞
묶음을 영영 되풀이해 보내 뒤의 이력이 막힌다. 그래서 묶음 요청이 ServerApiError(status 422)면 묶음을 반으로 나눠 다시
보내(이분) 서버가 받는 건과 거절하는 건을 가른다. 받아들여진 건은 평소처럼 UPLOADED로 바꾸고 묶음마다(이분 조각마다)
바로 커밋한다. 한 건짜리 요청이 422면 그 record_id를 rejected_ids(이 인스턴스의 메모리)에 넣고 경고를 남긴다. 그 건은
PENDING으로 남고(스키마에 다른 상태가 없다) 이후 묶음을 고를 때 걸러져 뒤 이력을 막지 않는다. 앱을 다시 시작하면 목록이
비어 한 번씩 다시 시도한다. 묶음당 이분 요청은 최대 batch_size * BISECT_REQUEST_FACTOR번이고, 넘으면 남은 건은 이번
호출에서 포기하고(거절 목록에 넣지 않는다) PENDING으로 둔다. pending_count는 화면 표시용이라 거절된 건도 센다.

예외: ServerUnreachable·ServerTimeout·DeviceRejected는 그대로 올린다(앞 묶음에서 바꾼 것은 이미 커밋되어 있다).
그 밖의 서버 오류(422가 아닌 ServerApiError)도 그대로 올린다. 이분 중에 그런 오류가 나도 앞서 받아들여진 건의 변경은
이미 커밋되어 있다.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from ondevice_rag.device.models import ServerApiError
from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord, OfflineRecordsResponse
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository

logger = logging.getLogger(__name__)

BISECT_REQUEST_FACTOR = 2     # 묶음 하나를 가르는 데 쓸 수 있는 요청 수 = batch_size * 이 값(50건 전부 거절돼도 99번)
HTTP_UNPROCESSABLE = 422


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
        self.rejected_ids: set[str] = set()      # 서버가 한 건짜리 요청으로도 422 거절한 record_id(메모리만)

    def upload_pending(self) -> int:
        """UPLOADED로 바꾼 건수의 합을 돌려준다. 올릴 것이 없으면 서버에 요청하지 않고 0."""
        total = 0
        for _ in range(self._max_batches):
            with self._connect() as conn:
                # 거절된 건이 앞자리를 차지해 뒤 이력을 막지 않게 그만큼 더 읽어 걸러 낸다
                pending = self._history.list_pending(conn, self._batch_size + len(self.rejected_ids))
            records = [r for r in pending if r.record_id not in self.rejected_ids][: self._batch_size]
            if not records:
                break
            rejected_before = len(self.rejected_ids)
            changed, gave_up = self._upload_batch(records)
            total += changed
            progressed = changed > 0 or len(self.rejected_ids) > rejected_before   # 거절을 가려낸 것도 진전이다
            # ISS-120: 묶음이 가득 찼고 이번에 진전이 있을 때만 다음 묶음으로 간다(count_pending으로 되풀이하지 않는다)
            if gave_up or len(records) < self._batch_size or not progressed:
                break
        return total

    def _upload_batch(self, records: list) -> tuple[int, bool]:
        """묶음 하나를 올린다. (UPLOADED로 바꾼 건수, 이분 요청 상한에 닿아 포기했는지).

        422면 반으로 나눠 왼쪽(오래된 쪽)부터 다시 보낸다. 조각마다 결과를 바로 커밋한다."""
        changed_total = 0
        requests = 0
        limit = self._batch_size * BISECT_REQUEST_FACTOR
        groups = [records]
        while groups:
            group = groups.pop(0)
            if requests >= limit:
                logger.warning("이분 요청 상한(%d번)에 닿아 이번에는 남은 이력 %d건을 PENDING으로 두고 멈춥니다",
                               limit, len(group) + sum(len(g) for g in groups))
                return changed_total, True
            requests += 1
            try:
                # 요청 중에는 연결(DB 잠금)을 쥐지 않는다. 질의 기록(D-19)이 같은 DB에 써야 하기 때문이다
                response = self._api.upload_offline_records([r.to_offline_record() for r in group])
            except ServerApiError as e:
                if e.status != HTTP_UNPROCESSABLE or type(e) is not ServerApiError:
                    raise
                if len(group) == 1:
                    record_id = group[0].record_id
                    self.rejected_ids.add(record_id)
                    logger.warning("서버가 이 이력을 규칙에 어긋난다며 거절해 올리지 않고 PENDING으로 남깁니다: record_id=%s (%s)",
                                   record_id, e.message)
                else:
                    middle = len(group) // 2
                    groups[0:0] = [group[:middle], group[middle:]]
                continue
            changed_total += self._mark_answered(group, response)
        return changed_total, False

    def _mark_answered(self, group: list, response: OfflineRecordsResponse) -> int:
        sent = [r.record_id for r in group]
        answered = set(response.accepted) | set(response.duplicates)
        unknown = answered.difference(sent)
        if unknown:
            logger.warning("서버가 보내지 않은 record_id를 돌려줘 무시합니다: %s", sorted(unknown))
        done = [record_id for record_id in sent if record_id in answered]
        with self._connect() as conn:
            changed = self._history.mark_uploaded(conn, done)
            conn.commit()   # 다음 묶음이나 요청이 실패해도 이 묶음의 결과는 남긴다
        missing = len(sent) - len(done)
        if missing:
            logger.warning("서버가 답하지 않은 이력 %d건은 PENDING으로 남깁니다", missing)
        return changed

    def pending_count(self) -> int:
        """화면 표시용 남은 수(count_pending)."""
        with self._connect() as conn:
            return self._history.count_pending(conn)
