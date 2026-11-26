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

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef
from ondevice_rag.server.storage.offline_record_repository import (
    StoredOfflineRecord,
    _COLUMNS as _RECORD_COLUMNS,
    _range_clause,
    record_from_row,
    sources_from_json,
    sources_json,
    utc_text,
)

_PV_COLUMNS = ("p.rowid, p.record_id, p.verdict, p.server_answer, p.server_sources_json, p.server_processing_mode, "
               "p.ensemble_json, p.verified_at, p.delivered_at")
_JOIN_COLUMNS = _PV_COLUMNS + ", " + ", ".join(f"o.{c.strip()}" for c in _RECORD_COLUMNS.split(","))
_PV_WIDTH = 9

# CROSS JOIN은 SQLite가 왼쪽(판정)부터 읽게 고정한다. 기본 JOIN은 단말기 이력 인덱스에서 시작해 그 단말기의 이력
# 전체(수만 건)를 훑었다(EXPLAIN QUERY PLAN으로 확인). 판정 쪽에서 시작하면 미전달 건·seq 범위만 읽는다.
_HAS_UNDELIVERED_SQL = (
    "SELECT EXISTS (SELECT 1 FROM post_verifications p CROSS JOIN offline_records o ON o.record_id = p.record_id "
    "WHERE p.delivered_at IS NULL AND o.device_id = ?)"
)
_LIST_AFTER_SQL = (
    "SELECT {columns} FROM post_verifications p CROSS JOIN offline_records o ON o.record_id = p.record_id "
    "WHERE p.rowid > ? AND o.device_id = ? ORDER BY p.rowid LIMIT ?"
)


def _row_from(values: Sequence) -> PostVerificationRow:
    return PostVerificationRow(
        seq=int(values[0]), record_id=values[1], verdict=Verdict(values[2]), server_answer=values[3],
        server_sources=sources_from_json(values[4]), server_processing_mode=values[5],
        ensemble=json.loads(values[6]) if values[6] is not None else None,
        verified_at=values[7], delivered_at=values[8],
    )


def _join_from(row: Sequence) -> VerificationJoin:
    values = tuple(row)
    return VerificationJoin(record=record_from_row(values[_PV_WIDTH:]), result=_row_from(values[:_PV_WIDTH]))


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
        cursor = self._connection.execute(
            "INSERT INTO post_verifications (record_id, verdict, server_answer, server_sources_json, "
            "server_processing_mode, ensemble_json, verified_at, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                record_id, Verdict(verdict).value, server_answer, sources_json(server_sources), server_processing_mode,
                json.dumps(ensemble, ensure_ascii=False) if ensemble is not None else None, utc_text(verified_at),
            ),
        )
        return int(cursor.lastrowid)

    def get(self, record_id: str) -> PostVerificationRow | None:
        row = self._connection.execute(
            f"SELECT {_PV_COLUMNS} FROM post_verifications p WHERE p.record_id = ?", (record_id,)
        ).fetchone()
        return _row_from(tuple(row)) if row is not None else None

    def max_seq(self) -> int:
        """가장 큰 seq. 행이 없으면 0."""
        return int(self._connection.execute("SELECT COALESCE(MAX(rowid), 0) FROM post_verifications").fetchone()[0])

    def list_after(self, device_id: str, after_seq: int, limit: int) -> list[VerificationJoin]:
        """그 단말기(offline_records.device_id)의 판정 가운데 seq > after_seq인 것을 seq 순으로 최대 limit개."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit은 1 이상의 정수여야 합니다: {limit!r}")
        rows = self._connection.execute(
            _LIST_AFTER_SQL.format(columns=_JOIN_COLUMNS), (int(after_seq), device_id, limit)
        )
        return [_join_from(r) for r in rows]

    def mark_delivered(self, device_id: str, up_to_seq: int, delivered_at: datetime) -> int:
        """그 단말기의 판정 가운데 seq <= up_to_seq이고 delivered_at이 비어 있는 것에 시각을 찍는다. 바뀐 행 수."""
        cursor = self._connection.execute(
            "UPDATE post_verifications SET delivered_at = ? WHERE delivered_at IS NULL AND rowid <= ? "
            "AND record_id IN (SELECT record_id FROM offline_records WHERE device_id = ?)",
            (utc_text(delivered_at), int(up_to_seq), device_id),
        )
        return max(0, int(cursor.rowcount))

    def has_undelivered(self, device_id: str) -> bool:
        """그 단말기에 delivered_at이 비어 있는 판정이 있는가(heartbeat의 results_ready)."""
        row = self._connection.execute(_HAS_UNDELIVERED_SQL, (device_id,)).fetchone()
        return bool(row[0])

    @staticmethod
    def _summary_where(device_id: str | None, asked_from: str | None, asked_to: str | None) -> tuple[str, list]:
        clause, params = _range_clause("o.asked_at", asked_from, asked_to)
        conditions = [c for c in (clause, "o.device_id = ?" if device_id is not None else "") if c]
        if device_id is not None:
            params.append(device_id)
        return (f" WHERE {' AND '.join(conditions)}" if conditions else ""), params

    def count_by_verdict(
        self, device_id: str | None, asked_from: str | None, asked_to: str | None
    ) -> dict[str, int]:
        """list_for_summary와 같은 조건의 판정별 건수(Verdict 값 → 건수, 없는 판정은 빠진다)."""
        where, params = self._summary_where(device_id, asked_from, asked_to)
        rows = self._connection.execute(
            "SELECT p.verdict, COUNT(*) FROM post_verifications p JOIN offline_records o ON o.record_id = p.record_id"
            f"{where} GROUP BY p.verdict",
            params,
        )
        return {verdict: int(count) for verdict, count in rows}

    def list_for_summary_verdicts(
        self, device_id: str | None, asked_from: str | None, asked_to: str | None,
        verdicts: Sequence[Verdict], limit: int,
    ) -> list[VerificationJoin]:
        """list_for_summary와 같은 조건·순서에서 verdicts에 드는 판정만 최신순 최대 limit개."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit은 1 이상의 정수여야 합니다: {limit!r}")
        where, params = self._summary_where(device_id, asked_from, asked_to)
        values = [Verdict(v).value for v in verdicts]
        marks = ", ".join("?" for _ in values)
        verdict_clause = f"p.verdict IN ({marks})"
        where = f"{where} AND {verdict_clause}" if where else f" WHERE {verdict_clause}"
        rows = self._connection.execute(
            f"SELECT {_JOIN_COLUMNS} FROM post_verifications p JOIN offline_records o ON o.record_id = p.record_id"
            f"{where} ORDER BY o.asked_at DESC, p.rowid DESC LIMIT ?",
            [*params, *values, limit],
        )
        return [_join_from(r) for r in rows]

    def list_for_summary(
        self, device_id: str | None, asked_from: str | None, asked_to: str | None
    ) -> list[VerificationJoin]:
        """관리 화면 집계용. offline_records.asked_at이 [asked_from, asked_to) 안인 판정(None이면 그쪽 끝 제한 없음).

        asked_from·asked_to는 UTC ISO-8601 문자열이다. 질문 시각 최신순.
        """
        clause, params = _range_clause("o.asked_at", asked_from, asked_to)
        conditions = [c for c in (clause, "o.device_id = ?" if device_id is not None else "") if c]
        if device_id is not None:
            params.append(device_id)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self._connection.execute(
            f"SELECT {_JOIN_COLUMNS} FROM post_verifications p JOIN offline_records o ON o.record_id = p.record_id"
            f"{where} ORDER BY o.asked_at DESC, p.rowid DESC",
            params,
        )
        return [_join_from(r) for r in rows]
