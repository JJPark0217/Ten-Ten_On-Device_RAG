"""verification_inbox 테이블 저장소 (상세설계서 6.6절, 7.3절, 체크리스트 P-13).

서버에서 받은 사후 검증 판정을 보관한다. offline_history와 같은 방식으로 상태를 갖지 않고, 메서드마다 연결을
받는다(commit/rollback은 호출자). record_id는 offline_history를 가리키는 FK다.

- notify: MISMATCH·NEW_ANSWER·SERVER_UNCONFIRMED이면 1(알림 대상). 저장할 때 verdict로 정한다.
- 같은 record_id가 다시 오면 INSERT OR IGNORE로 둔다(확인 상태를 지우지 않는다. 처음 받은 서버 답변이 남는다).
- 숨김(서버가 권한 재확인으로 비운 것): verdict가 MATCH·MISMATCH·NEW_ANSWER인데 server_answer가 None이다.

목록 순서(2026-11-24 결정): 확인하지 않은 HIGH 위험 MISMATCH를 맨 위에(그 안에서 질문 시각 최신순), 나머지는
질문 시각(offline_history.asked_at) 최신순이다. 목록에는 MATCH를 포함한 모든 판정이 나온다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.ragcore.domain.api_schemas import PostVerificationResult
from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef

NOTIFY_VERDICTS = frozenset({Verdict.MISMATCH, Verdict.NEW_ANSWER, Verdict.SERVER_UNCONFIRMED})
ANSWER_VERDICTS = frozenset({Verdict.MATCH, Verdict.MISMATCH, Verdict.NEW_ANSWER})   # 정상이면 서버 답변이 있다


@dataclass(frozen=True)
class InboxEntry:
    """수신함 한 건과 그 원래 오프라인 이력(화면 비교용)."""

    record_id: str
    verdict: Verdict
    notify: bool
    acknowledged: bool
    verified_at: datetime              # UTC
    server_answer: str | None
    server_sources: tuple[SourceRef, ...]
    withheld: bool                     # 서버가 권한 재확인으로 답변·출처를 비운 것
    question: str
    asked_at: datetime                 # UTC
    risk_level: str | None
    offline_answer: str | None         # 보류면 None
    offline_abstain_reason: str | None
    offline_sources: tuple[SourceRef, ...]


class VerificationInboxRepository:
    def save(self, conn: sqlite3.Connection, result: PostVerificationResult) -> bool:
        """판정 하나를 저장한다. 새로 넣었으면 True, 이미 있었으면 False.

        offline_history에 그 record_id가 없으면 저장하지 않고 False(FK 위반을 내지 않는다. 6.5절 전체 삭제 뒤의
        판정 등). 호출자는 has_history로 먼저 걸러도 된다.
        """
        raise NotImplementedError

    def has_history(self, conn: sqlite3.Connection, record_id: str) -> bool:
        raise NotImplementedError

    def unread_count(self, conn: sqlite3.Connection) -> int:
        """notify=1이고 acknowledged=0인 건수(알림 배지)."""
        raise NotImplementedError

    def list_for_review(self, conn: sqlite3.Connection, limit: int | None = None) -> list[InboxEntry]:
        """모듈 머리말의 순서로. 값이 깨진 행은 경고를 남기고 건너뛴다."""
        raise NotImplementedError

    def acknowledge(self, conn: sqlite3.Connection, record_id: str) -> bool:
        """acknowledged=1로 바꾼다. 바뀌었으면 True(없거나 이미 확인했으면 False)."""
        raise NotImplementedError
