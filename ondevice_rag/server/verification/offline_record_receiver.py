"""오프라인 이력 접수기 OfflineRecordReceiver (상세설계서 5.8절 1번, 체크리스트 P-03).

POST /api/v1/offline-records(P-14)가 인증한 단말기와 검사한 묶음을 넘긴다. 최대 50건(OFFLINE_UPLOAD_MAX)을
일반 INSERT로 저장해 QUEUED로 두고(record_id 기본 키 충돌만 이미 있던 건으로 센다. INSERT OR IGNORE는 쓰지 않는다,
ISS-219), 새로 받은 건과 이미 있던 건을 함께 돌려준다. 업로드가 중간에 끊겨 단말기가 같은 묶음을 다시 보내도
같은 이력이 두 번 검증되지 않는다. 기본 키 충돌이 아닌 제약 위반은 묶음 전체를 되돌려 오류(500)로 답한다. 단말기
업로더는 422가 아니면 묶음을 나누지 않아 같은 묶음을 다시 보내므로, 이런 위반은 접수 검사에서 422로 먼저 막아야 한다.

공개 메서드 하나가 트랜잭션 하나다(성공하면 commit, 예외면 rollback).
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord
from ondevice_rag.ragcore.domain.enums import FinalProcessingMode
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository

logger = logging.getLogger(__name__)

_LOG_IDS_MAX = 5      # 경고 로그에 싣는 record_id 수(질문·답변 본문은 싣지 않는다)


@dataclass(frozen=True)
class ReceiveReceipt:
    accepted: tuple[str, ...]      # 새로 받은 record_id
    duplicates: tuple[str, ...]    # 이미 있던 record_id


class OfflineRecordReceiver:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        on_queued: Callable[[], None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """on_queued: 새 건이 하나 이상 커밋된 뒤 부른다(PostVerificationWorker.notify). 예외는 로그만 남긴다."""
        self._connection = connection
        self._on_queued = on_queued
        self._now = now

    def receive_batch(self, device: DeviceIdentity, records: Sequence[OfflineRecord]) -> ReceiveReceipt:
        """묶음을 저장하고 영수증을 돌려준다.

        ValueError(라우트가 422 INVALID_INPUT으로 바꾼다):
        - records가 OFFLINE_UPLOAD_MAX보다 많다
        - processing_mode가 ERROR다(처리 실패는 올리지 않는다. 설계서 12장 44번·ISS-119)
        - access_level_at_query가 1~3이 아니다
        - 답변(answer_text 있음)인데 abstain_reason이 있거나, 보류(answer_text 없음)인데 abstain_reason이 없다
        - 질문이 비었다
        하나라도 걸리면 아무것도 저장하지 않는다. 빈 묶음은 저장 없이 빈 영수증이다.
        """
        records = list(records)
        if len(records) > OFFLINE_UPLOAD_MAX:
            raise ValueError(f"한 번에 {OFFLINE_UPLOAD_MAX}건까지 올릴 수 있습니다: {len(records)}건")
        for index, record in enumerate(records):
            _check_record(index, record)
        if not records:
            return ReceiveReceipt(accepted=(), duplicates=())
        received_at = self._now() if self._now is not None else datetime.now(timezone.utc)
        try:
            repository = OfflineRecordRepository(self._connection)
            accepted, duplicates = repository.insert_queued(device.device_id, records, received_at)
            foreign = _foreign_duplicates(repository, device.device_id, duplicates)
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        for owner, ids in foreign.items():
            # 동작은 그대로(duplicates)지만 이 단말기의 이력은 먼저 올린 단말기에만 검증된다. 운영자가 알 수 있게 남긴다.
            logger.warning(
                "다른 단말기가 이미 올린 record_id입니다(이 단말기의 검증은 이뤄지지 않습니다): "
                "요청 device_id=%s 먼저 올린 device_id=%s 건수=%d 앞쪽 id=%s",
                device.device_id, owner, len(ids), list(ids[:_LOG_IDS_MAX]),
            )
        if accepted:
            logger.info("오프라인 이력 접수 device_id=%s 새 건=%d 중복=%d", device.device_id, len(accepted),
                        len(duplicates))
            if self._on_queued is not None:
                try:
                    self._on_queued()
                except Exception:      # 알림 실패는 접수 결과를 바꾸지 않는다(워커가 다음 깨움·주기에 집는다)
                    logger.exception("사후 검증 워커 알림에 실패했습니다: device_id=%s", device.device_id)
        return ReceiveReceipt(accepted=tuple(accepted), duplicates=tuple(duplicates))


def _foreign_duplicates(
    repository: OfflineRecordRepository, device_id: str, duplicates: Sequence[str]
) -> dict[str, list[str]]:
    """중복 중 다른 단말기가 저장한 건을 먼저 올린 단말기별로 묶는다(같은 단말기 중복은 제외)."""
    if not duplicates:
        return {}
    foreign: dict[str, list[str]] = {}
    for record_id, owner in repository.owners_of(duplicates).items():
        if owner != device_id:
            foreign.setdefault(owner, []).append(record_id)
    order = {rid: n for n, rid in enumerate(duplicates)}
    for ids in foreign.values():
        ids.sort(key=order.__getitem__)
    return foreign


def _check_record(index: int, record: OfflineRecord) -> None:
    """한 건의 내용 규칙을 본다. 어긋나면 몇 번째 건인지 담은 ValueError."""
    where = f"records[{index}]"
    if str(getattr(record.processing_mode, "value", record.processing_mode)) == FinalProcessingMode.ERROR.value:
        raise ValueError(f"{where}: 처리 실패(ERROR) 이력은 올리지 않습니다.")
    level = record.access_level_at_query
    if isinstance(level, bool) or not isinstance(level, int) or not 1 <= level <= 3:
        raise ValueError(f"{where}: access_level_at_query는 1~3이어야 합니다: {level!r}")
    regenerations = record.regenerations
    if isinstance(regenerations, bool) or not isinstance(regenerations, int) or regenerations < 0:
        # 서버 표의 CHECK(regenerations >= 0)와 같다. 단말기 표에도 같은 CHECK가 있어 정상 단말기는 만들지 않는다(ISS-219)
        raise ValueError(f"{where}: regenerations는 0 이상 정수여야 합니다: {regenerations!r}")
    if record.answer_text is not None and (not isinstance(record.answer_text, str) or not record.answer_text.strip()):
        # 단말기도 빈 답변은 기록하지 않는다(offline_history_repository). 서버가 빈 답변을 받으면 판정 대상이 없는 건이 쌓인다
        raise ValueError(f"{where}: 답변 이력의 answer_text가 비었습니다.")
    if record.answer_text is not None and record.abstain_reason is not None:
        raise ValueError(f"{where}: 답변 이력에는 abstain_reason을 넣지 않습니다.")
    if record.answer_text is None and record.abstain_reason is None:
        raise ValueError(f"{where}: 보류 이력에는 abstain_reason이 필요합니다.")
    if not isinstance(record.question, str) or not record.question.strip():
        raise ValueError(f"{where}: 질문이 비었습니다.")
