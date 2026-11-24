"""오프라인 이력 접수기 OfflineRecordReceiver (상세설계서 5.8절 1번, 체크리스트 P-03).

POST /api/v1/offline-records(P-14)가 인증한 단말기와 검사한 묶음을 넘긴다. 최대 50건(OFFLINE_UPLOAD_MAX)을
record_id 기준 INSERT OR IGNORE로 저장해 QUEUED로 두고, 새로 받은 건과 이미 있던 건을 함께 돌려준다. 업로드가
중간에 끊겨 단말기가 같은 묶음을 다시 보내도 같은 이력이 두 번 검증되지 않는다.

공개 메서드 하나가 트랜잭션 하나다(성공하면 commit, 예외면 rollback).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.ragcore.domain.api_schemas import OfflineRecord
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity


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
        raise NotImplementedError
