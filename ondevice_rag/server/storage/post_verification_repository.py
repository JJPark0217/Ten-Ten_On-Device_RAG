"""post_verifications 테이블 저장소 (상세설계서 5.8절, 7.2절, 체크리스트 P-12).

판정 결과 한 건은 offline_records 한 건에 붙는다(record_id PK·FK). 사후 검증 워커가 한 번 쓰고(save), 리포터가
전달 기록(delivered_at)만 고친다.

규칙(device_repository.py와 같다)
- 연결은 생성자로 받고 commit/rollback은 호출자가 한다. 한 연결은 한 스레드만 쓴다.
- 시각은 UTC ISO-8601 문자열이다.
- server_sources_json은 SourceRef 목록 JSON, ensemble_json은 서버 답변 검사 요약 JSON(dict)이다.

전달 순서(seq):
    seq는 post_verifications의 rowid다. 워커가 하나라 판정 순서대로 늘어나고, 행을 지우지 않으므로 다시 쓰이지
    않는다. 단말기 커서(next_cursor)는 "<서버 DB 식별값>:<seq>"다(PostVerificationReporter).
    record_id가 TEXT PK라 rowid는 별칭이 아니므로 VACUUM·INSERT OR REPLACE를 하면 번호가 바뀐다. 이 테이블에는
    일반 INSERT만 쓰고 VACUUM하지 않는다. VACUUM이 필요해지면 seq 열을 따로 더한다.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef
from ondevice_rag.server.storage.offline_record_repository import StoredOfflineRecord


@dataclass(frozen=True)
class PostVerificationRow:
    seq: int                                   # rowid
    record_id: str
    verdict: Verdict
    server_answer: str | None
    server_sources: tuple[SourceRef, ...]
    server_processing_mode: str | None
    ensemble: dict[str, Any] | None
    verified_at: str
    delivered_at: str | None


@dataclass(frozen=True)
class VerificationJoin:
    """판정 결과와 그 원래 오프라인 이력(관리 화면·전달용)."""

    record: StoredOfflineRecord
    result: PostVerificationRow


class PostVerificationRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def save(
        self,
        record_id: str,
        verdict: Verdict,
        *,
        server_answer: str | None,
        server_sources: Sequence[SourceRef],
        server_processing_mode: str | None,
        ensemble: dict[str, Any] | None,
        verified_at: datetime,
    ) -> int:
        """판정을 저장하고 seq(rowid)를 돌려준다. 같은 record_id가 이미 있으면 sqlite3.IntegrityError를 그대로 올린다."""
        raise NotImplementedError

    def get(self, record_id: str) -> PostVerificationRow | None:
        raise NotImplementedError

    def max_seq(self) -> int:
        """가장 큰 seq. 행이 없으면 0."""
        raise NotImplementedError

    def list_after(self, device_id: str, after_seq: int, limit: int) -> list[VerificationJoin]:
        """그 단말기(offline_records.device_id)의 판정 가운데 seq > after_seq인 것을 seq 순으로 최대 limit개."""
        raise NotImplementedError

    def mark_delivered(self, device_id: str, up_to_seq: int, delivered_at: datetime) -> int:
        """그 단말기의 판정 가운데 seq <= up_to_seq이고 delivered_at이 비어 있는 것에 시각을 찍는다. 바뀐 행 수."""
        raise NotImplementedError

    def has_undelivered(self, device_id: str) -> bool:
        """그 단말기에 delivered_at이 비어 있는 판정이 있는가(heartbeat의 results_ready)."""
        raise NotImplementedError

    def list_for_summary(
        self, device_id: str | None, asked_from: str | None, asked_to: str | None
    ) -> list[VerificationJoin]:
        """관리 화면 집계용. offline_records.asked_at이 [asked_from, asked_to) 안인 판정(None이면 그쪽 끝 제한 없음).

        asked_from·asked_to는 UTC ISO-8601 문자열이다. 질문 시각 최신순.
        """
        raise NotImplementedError
