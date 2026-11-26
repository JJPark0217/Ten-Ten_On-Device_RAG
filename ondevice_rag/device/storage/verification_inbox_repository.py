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

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.device.storage.offline_history_repository import (
    _evidence_json,
    _source_from,
    _stored_time,
    _time_text,
)
from ondevice_rag.ragcore.domain.api_schemas import PostVerificationResult
from ondevice_rag.ragcore.domain.enums import RiskLevel, Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef

logger = logging.getLogger(__name__)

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


_SELECT = (
    "SELECT v.record_id, v.verdict, v.notify, v.acknowledged, v.verified_at, v.server_answer, v.server_sources_json, "
    "h.question, h.asked_at, h.risk_level, h.answer_text, h.abstain_reason, h.evidence_json "
    "FROM verification_inbox v JOIN offline_history h ON h.record_id = v.record_id"
)
# 확인하지 않은 HIGH 위험 MISMATCH가 먼저(0), 나머지(1). 같은 무리 안에서는 질문 시각 최신순, 같으면 record_id
_ORDER = (
    " ORDER BY CASE WHEN v.acknowledged = 0 AND v.verdict = ? AND h.risk_level = ? THEN 0 ELSE 1 END, "
    "h.asked_at DESC, v.record_id"
)


def _sources(text: object) -> tuple[SourceRef, ...]:
    """출처 JSON을 되돌린다. NULL이면 빈 목록. 형이 틀리면 TypeError·ValueError."""
    if text is None:
        return ()
    if not isinstance(text, str):
        raise TypeError(f"출처 JSON이 문자열이 아닙니다: {text!r}")
    items = json.loads(text)
    if not isinstance(items, list):
        raise TypeError(f"출처 JSON이 목록이 아닙니다: {text!r}")
    return tuple(_source_from(item) for item in items)


def _flag(name: str, value: object) -> bool:
    if value not in (0, 1) or isinstance(value, float):
        raise ValueError(f"{name}이 0·1이 아닙니다: {value!r}")
    return bool(value)


def _to_entry(row: tuple) -> InboxEntry:
    """_SELECT 순서의 행 하나를 InboxEntry로. 값이 깨졌으면 ValueError·TypeError."""
    verdict = Verdict(row[1])
    server_answer = row[5]
    if server_answer is not None and not isinstance(server_answer, str):
        raise TypeError(f"server_answer가 문자열이 아닙니다: {server_answer!r}")
    question = row[7]
    if not isinstance(question, str):
        raise TypeError(f"question이 문자열이 아닙니다: {question!r}")
    risk_level = RiskLevel(row[9]).value if row[9] is not None else None
    return InboxEntry(
        record_id=row[0],
        verdict=verdict,
        notify=_flag("notify", row[2]),
        acknowledged=_flag("acknowledged", row[3]),
        verified_at=_stored_time(row[4]),
        server_answer=server_answer,
        server_sources=_sources(row[6]),
        withheld=verdict in ANSWER_VERDICTS and server_answer is None,
        question=question,
        asked_at=_stored_time(row[8]),
        risk_level=risk_level,
        offline_answer=row[10],
        offline_abstain_reason=row[11],
        offline_sources=_sources(row[12]),
    )


class VerificationInboxRepository:
    """verification_inbox 테이블 접근. 상태를 갖지 않으므로 하나를 여러 곳에서 같이 써도 된다."""

    def save(self, conn: sqlite3.Connection, result: PostVerificationResult) -> bool:
        """판정 하나를 저장한다. 새로 넣었으면 True, 이미 있었으면 False.

        offline_history에 그 record_id가 없으면 저장하지 않고 False(FK 위반을 내지 않는다. 6.5절 전체 삭제 뒤의
        판정 등). 호출자는 has_history로 먼저 걸러도 된다.
        verified_at은 offline_history.asked_at과 같은 형식(UTC, 마이크로초까지)으로 저장한다. 시간대가 없으면 ValueError.
        """
        verdict = Verdict(result.verdict)
        verified_at = _time_text(result.verified_at)
        if not self.has_history(conn, result.record_id):
            return False
        cursor = conn.execute(
            "INSERT OR IGNORE INTO verification_inbox "
            "(record_id, verdict, server_answer, server_sources_json, verified_at, notify, acknowledged) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                result.record_id,
                verdict.value,
                result.server_answer,
                _evidence_json(result.server_sources),
                verified_at,
                1 if verdict in NOTIFY_VERDICTS else 0,
            ),
        )
        return cursor.rowcount == 1

    def has_history(self, conn: sqlite3.Connection, record_id: str) -> bool:
        row = conn.execute("SELECT 1 FROM offline_history WHERE record_id = ?", (record_id,)).fetchone()
        return row is not None

    def unread_count(self, conn: sqlite3.Connection) -> int:
        """notify=1이고 acknowledged=0인 건수(알림 배지)."""
        return conn.execute(
            "SELECT COUNT(*) FROM verification_inbox WHERE notify = 1 AND acknowledged = 0"
        ).fetchone()[0]

    def list_for_review(self, conn: sqlite3.Connection, limit: int | None = None) -> list[InboxEntry]:
        """모듈 머리말의 순서로. 값이 깨진 행은 경고를 남기고 건너뛴다. limit은 None(전부) 또는 1 이상 정수.

        limit은 '확인하지 않은 알림 대상(notify=1, acknowledged=0)을 모두 넣은 뒤 남는 자리만 나머지 판정으로 채우는
        상한'이다. 미확인 알림 대상은 그 수가 limit을 넘어도 전부 나온다(배지가 세는 건을 화면에서 확인할 수 있어야
        하므로). 나머지(확인했거나 MATCH 등)는 정렬 순서상 앞에서부터 남은 자리만큼이다. 돌려주는 순서는 _ORDER 그대로다.
        """
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise ValueError(f"limit은 None 또는 1 이상 정수여야 합니다: {limit!r}")
        entries: list[InboxEntry] = []
        # 다 읽어 둔다. 읽는 중인 문장을 남긴 채 경고 로그가 예외(→ 이 프레임)를 붙잡으면, 연결을 닫아도 읽기 잠금이
        # 남아 다른 연결의 쓰기가 막힌다(sqlite3_close_v2의 지연 닫기)
        rows = conn.execute(_SELECT + _ORDER, (Verdict.MISMATCH.value, RiskLevel.HIGH.value)).fetchall()
        for row in rows:
            try:
                entries.append(_to_entry(tuple(row)))
            except (ValueError, TypeError, KeyError) as e:
                logger.warning("verification_inbox 행을 읽지 못해 건너뜁니다: record_id=%r (%s)", row[0], e)
        if limit is None:
            return entries
        pending = sum(1 for e in entries if e.notify and not e.acknowledged)
        room = max(0, limit - pending)         # 미확인 알림 대상을 넣고 남는 자리
        result: list[InboxEntry] = []
        for e in entries:
            if e.notify and not e.acknowledged:
                result.append(e)
            elif room > 0:
                result.append(e)
                room -= 1
        return result

    def acknowledge(self, conn: sqlite3.Connection, record_id: str) -> bool:
        """acknowledged=1로 바꾼다. 바뀌었으면 True(없거나 이미 확인했으면 False)."""
        cursor = conn.execute(
            "UPDATE verification_inbox SET acknowledged = 1 WHERE record_id = ? AND acknowledged = 0", (record_id,)
        )
        return cursor.rowcount == 1
