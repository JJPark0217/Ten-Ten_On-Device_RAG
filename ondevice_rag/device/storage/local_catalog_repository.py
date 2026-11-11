"""local_documents 테이블 읽기·쓰기 (상세설계서 6.5절·7.3절, 체크리스트 D-35).

단말기가 가진 문서의 목록이다. 행 하나가 "어느 컬렉션(collection)에 든 어느 문서(doc_id)"이며, 전체 재동기화
중에는 같은 문서가 이전 컬렉션(ACTIVE)과 새 컬렉션(STAGED)에 함께 있으므로 키는 (doc_id, collection)이다.

상태 흐름 (6.5절):
    STAGED   stage_document(D-24)가 chunk를 받기 전에 먼저 쓴다(staged_at NULL = 수신 중, 완료되면 시각이 채워진다).
             아직 검색되지 않는다
    ACTIVE   commit_switch(D-25)가 STAGED에서 바꾼다. 검색 대상
    REMOVING commit_switch(D-25)가 ACTIVE에서 바꾼다. 검색되지 않으며, purge_removed(D-26)가 chunk와 행을 지운다
    STAGED 행은 discard_staged_changes(D-27)가, 전체는 wipe_all(D-29)이 지운다.

이 클래스는 local_documents의 SQL만 맡는다. Vector DB와 device_settings는 LocalIndexSwitcher가 다룬다.

트랜잭션:
    모든 메서드의 첫 인자는 SQLite 연결(conn)이다. 이 클래스는 commit·rollback을 하지 않는다.
    commit_switch(D-25)는 문서 상태 전환과 device_settings 갱신(DB 버전·applied_level 등)을 한 트랜잭션으로
    묶어야 하므로, 호출 쪽이 같은 conn으로 두 저장소를 부르고 마지막에 한 번 commit한다
    (DeviceSettingsRepository, 서버 DbVersionLedger.bump(conn, ...)와 같은 방식).

바꾸거나 지우는 메서드는 실제로 바뀐 행 수를 돌려준다:
    기대한 상태가 아닌 행(예: ACTIVE로 바꾸라고 했는데 STAGED가 아닌 행)이나 없는 doc_id는 조용히 건너뛴다.
    대신 바뀐 행 수가 줄어드므로, 호출 쪽은 이를 넘긴 doc_id 수와 비교해 계획과 DB가 어긋났는지 알 수 있다.
    doc_ids의 중복은 한 번으로 친다. 빈 doc_ids는 아무것도 하지 않고 0을 돌려준다(빈 동기화 계획은 정상이다).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry

# 한 SQL 문에 넣는 doc_id 수. SQLite의 바인딩 변수 한도(오래된 빌드는 999)보다 작게 잡는다
_BATCH = 500


class LocalDocStatus(str, Enum):
    """local_documents.status (7.3절). schema.sql의 CHECK와 같은 세 값이다."""

    STAGED = "STAGED"
    ACTIVE = "ACTIVE"
    REMOVING = "REMOVING"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class LocalDocument:
    """local_documents 한 행. staged_at·activated_at은 저장된 문자열(ISO 8601) 그대로다.

    시각을 datetime으로 되돌리지 않는 이유: 이 값을 읽는 곳이 아직 없고, 검색 범위 계산(D-30)이 쓰는
    list_docs가 시각 문자열 하나가 깨졌다고 실패하면 안 되기 때문이다."""

    doc_id: int
    collection: str
    doc_name: str
    version: str
    access_level: int
    equipment: str
    chunk_count: int
    status: LocalDocStatus
    staged_at: str | None
    activated_at: str | None


_COLUMNS = (
    "doc_id, collection, doc_name, version, access_level, equipment, chunk_count, status, staged_at, activated_at"
)


def _to_document(row: tuple) -> LocalDocument:
    """_COLUMNS 순서의 행 하나를 LocalDocument로 바꾼다."""
    return LocalDocument(
        doc_id=row[0],
        collection=row[1],
        doc_name=row[2],
        version=row[3],
        access_level=row[4],
        equipment=row[5],
        chunk_count=row[6],
        status=LocalDocStatus(row[7]),
        staged_at=row[8],
        activated_at=row[9],
    )


def _to_text(at: datetime) -> str:
    """시각을 저장할 문자열(ISO 8601)로 바꾼다. datetime이 아니면 TypeError.

    문자열을 그대로 받으면 형식이 제각각인 값이 섞여 나중에 읽을 때 원인을 찾기 어렵다."""
    if not isinstance(at, datetime):
        raise TypeError(f"시각은 datetime이어야 합니다: {at!r} ({type(at).__name__})")
    return at.isoformat()


def _batches(doc_ids: Iterable[int]) -> Iterator[list[int]]:
    """중복을 없앤 doc_id를 _BATCH개씩 나눈다(순서 유지). 비어 있으면 아무것도 내지 않는다."""
    unique = list(dict.fromkeys(doc_ids))
    for start in range(0, len(unique), _BATCH):
        yield unique[start:start + _BATCH]


def _marks(batch: list[int]) -> str:
    return ", ".join("?" * len(batch))


class LocalCatalogRepository:
    """local_documents 테이블 접근. 상태를 갖지 않으므로 하나를 여러 곳에서 같이 써도 된다."""

    # ------------------------------------------------------------ 쓰기 (D-24, D-25)

    def insert_staged(
        self,
        conn: sqlite3.Connection,
        doc: SyncDocEntry,
        collection: str,
        staged_at: datetime,
        *,
        equipment: str,
    ) -> None:
        """동기화 계획의 문서 항목 하나를 STAGED로 넣는다(D-24 stage_document). activated_at은 비워 둔다.

        equipment는 따로 받는다. 계획의 문서 항목(SyncDocEntry, 8.2절)에는 장비명이 없고, 받은 chunk(ChunkItem)에만
        있기 때문이다. 호출 쪽이 chunk 페이지에서 꺼내 넘긴다.

        같은 (doc_id, collection) 행이 이미 있으면(상태와 무관) 덮어쓰지 않고 sqlite3.IntegrityError를 올린다.
        정상 흐름에서는 생기지 않는다: STAGED 잔여는 동기화 전에 discard_staged_changes(D-27)가 지우고,
        계획의 add에는 단말기가 ACTIVE로 보고한 문서가 들어오지 않는다(5.7절). 생겼다면 정리(D-26·D-27)가
        빠졌다는 뜻이므로, 이전 행(특히 REMOVING)을 조용히 STAGED로 되살리지 않고 호출 쪽에 알린다.
        chunk_count가 음수면 CHECK 제약으로 sqlite3.IntegrityError.
        """
        conn.execute(
            f"INSERT INTO local_documents ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                doc.doc_id,
                collection,
                doc.doc_name,
                doc.version,
                doc.access_level,
                equipment,
                doc.chunk_count,
                LocalDocStatus.STAGED.value,
                _to_text(staged_at),
            ),
        )

    def insert_receiving(
        self, conn: sqlite3.Connection, doc: SyncDocEntry, collection: str
    ) -> None:
        """chunk를 받기 시작했다는 표시로 STAGED 행을 먼저 넣는다(D-24 stage_document). 아직 완료가 아니다.

        staged_at=NULL, equipment=''인 STAGED 행이다("수신 중"). 이 행이 있으면 그 문서의 chunk가 Vector DB에
        들어갔을 수 있다는 뜻이라, 도중에 죽어도 discard_staged_changes(D-27)가 이 행을 보고 chunk를 지운다.
        완료되면 complete_staged가 staged_at·equipment를 채운다. commit_switch(D-25)는 수신 중인 행이 있으면
        전환하지 않는다. 같은 (doc_id, collection) 행이 이미 있으면 sqlite3.IntegrityError(insert_staged와 같다)."""
        conn.execute(
            f"INSERT INTO local_documents ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, '', ?, ?, NULL, NULL)",
            (
                doc.doc_id, collection, doc.doc_name, doc.version, doc.access_level,
                doc.chunk_count, LocalDocStatus.STAGED.value,
            ),
        )

    def complete_staged(
        self, conn: sqlite3.Connection, doc_id: int, collection: str, staged_at: datetime, equipment: str
    ) -> None:
        """수신 중인 행(STAGED, staged_at IS NULL)을 완료로 바꾼다: staged_at과 equipment를 채운다(D-24).

        바뀐 행이 정확히 하나가 아니면(행이 없거나 이미 완료·ACTIVE·REMOVING) RuntimeError. 호출 쪽이 쓴 행이
        누군가 지웠거나 바꿨다는 뜻이다."""
        cur = conn.execute(
            "UPDATE local_documents SET staged_at = ?, equipment = ? "
            "WHERE doc_id = ? AND collection = ? AND status = ? AND staged_at IS NULL",
            (_to_text(staged_at), equipment, doc_id, collection, LocalDocStatus.STAGED.value),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"doc_id={doc_id}(컬렉션 {collection!r})의 수신 중 행을 완료로 바꾸지 못했습니다(바뀐 행 {cur.rowcount}개)")

    def delete_receiving(self, conn: sqlite3.Connection, doc_id: int, collection: str) -> int:
        """수신 중인 행(STAGED, staged_at IS NULL) 하나를 지운다(D-24 실패 정리). 지운 행 수(0 또는 1)를 돌려준다.

        완료된 STAGED, ACTIVE, REMOVING 행은 지우지 않는다."""
        cur = conn.execute(
            "DELETE FROM local_documents WHERE doc_id = ? AND collection = ? AND status = ? AND staged_at IS NULL",
            (doc_id, collection, LocalDocStatus.STAGED.value),
        )
        return cur.rowcount

    def activate_staged(
        self, conn: sqlite3.Connection, doc_ids: Iterable[int], collection: str, now: datetime
    ) -> int:
        """collection에서 doc_ids 중 STAGED인 행을 ACTIVE로 바꾸고 activated_at=now를 쓴다(D-25).

        STAGED가 아닌 행(이미 ACTIVE, REMOVING)과 없는 doc_id는 건너뛴다. 이미 ACTIVE인 행의 activated_at도
        바꾸지 않는다. 돌려주는 값은 바뀐 행 수이며, 넘긴 doc_id 수(중복 제외)보다 작으면 스테이징되지 않은
        문서가 있다는 뜻이다. 호출 쪽(commit_switch)이 비교해 전환을 취소(rollback)할지 정한다.
        """
        activated_at = _to_text(now)
        changed = 0
        for batch in _batches(doc_ids):
            cur = conn.execute(
                "UPDATE local_documents SET status = ?, activated_at = ? "
                f"WHERE collection = ? AND status = ? AND doc_id IN ({_marks(batch)})",
                (LocalDocStatus.ACTIVE.value, activated_at, collection, LocalDocStatus.STAGED.value, *batch),
            )
            changed += cur.rowcount
        return changed

    def mark_removing(self, conn: sqlite3.Connection, doc_ids: Iterable[int], collection: str) -> int:
        """collection에서 doc_ids 중 ACTIVE인 행을 REMOVING으로 바꾼다(D-25). 그 순간부터 검색되지 않는다.

        ACTIVE가 아닌 행과 없는 doc_id는 건너뛰고, 바뀐 행 수를 돌려준다(activate_staged와 같은 규칙).
        전체 재동기화에서 이전 컬렉션을 내릴 때는 컬렉션마다 list_docs(collection, status=ACTIVE)의 doc_id를 넘긴다
        (commit_switch는 새 컬렉션이 아닌 모든 컬렉션을 내린다).
        """
        changed = 0
        for batch in _batches(doc_ids):
            cur = conn.execute(
                "UPDATE local_documents SET status = ? "
                f"WHERE collection = ? AND status = ? AND doc_id IN ({_marks(batch)})",
                (LocalDocStatus.REMOVING.value, collection, LocalDocStatus.ACTIVE.value, *batch),
            )
            changed += cur.rowcount
        return changed

    # ------------------------------------------------------------ 읽기 (D-22, D-28, D-30)

    def list_docs(
        self,
        conn: sqlite3.Connection,
        collection: str | None = None,
        status: LocalDocStatus | str | None = None,
    ) -> list[LocalDocument]:
        """행 목록을 (collection, doc_id) 순으로 돌려준다. None인 조건은 걸지 않는다.

        쓰는 곳: 검색 범위(D-30, 활성 컬렉션의 ACTIVE), 무결성 검사(D-28, ACTIVE의 chunk_count),
        계획 요청(D-22, ACTIVE doc_id), 정리(D-26, REMOVING).
        status가 세 값이 아니면 ValueError. 오타가 "해당 행 없음"(빈 목록)으로 조용히 넘어가지 않게 한다.
        """
        clauses: list[str] = []
        params: list[str] = []
        if collection is not None:
            clauses.append("collection = ?")
            params.append(collection)
        if status is not None:
            clauses.append("status = ?")
            params.append(LocalDocStatus(status).value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM local_documents{where} ORDER BY collection, doc_id", params
        ).fetchall()
        return [_to_document(row) for row in rows]

    def find(self, conn: sqlite3.Connection, doc_id: int, collection: str) -> LocalDocument | None:
        """(doc_id, collection) 행 하나(상태 무관). 없으면 None. 기본키 조회라 문서 수와 무관하게 한 번에 찾는다.

        쓰는 곳: 스테이징(D-24)의 같은 행 확인. list_docs로 컬렉션 전체를 읽어 찾으면 문서 N개 스테이징이 O(N²)이 된다.
        """
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM local_documents WHERE doc_id = ? AND collection = ?", (doc_id, collection)
        ).fetchone()
        return None if row is None else _to_document(row)

    def collections_with_rows(self, conn: sqlite3.Connection) -> set[str]:
        """행이 하나라도 남아 있는 컬렉션 이름(상태 무관). D-26에서 "활성이 아니면서 남은 행이 없는 컬렉션"을 고를 때,
        Vector DB의 컬렉션 목록에서 이 집합과 활성 컬렉션을 빼는 데 쓴다. D-27은 STAGED를 뺀 집합이 필요해서 쓰지
        않는다(STAGED 행만 있는 컬렉션도 "행 있음"이 되어 지워지지 않는다. list_docs로 상태를 거른다)."""
        return {row[0] for row in conn.execute("SELECT DISTINCT collection FROM local_documents")}

    # ------------------------------------------------------------ 지우기 (D-26, D-27, D-29)

    def delete_removing(self, conn: sqlite3.Connection, doc_ids: Iterable[int], collection: str) -> int:
        """collection에서 doc_ids 중 REMOVING인 행만 지운다(D-26 purge_removed). 지운 행 수를 돌려준다.

        REMOVING이 아닌 행은 doc_id가 맞아도 지우지 않는다. ACTIVE 행을 잘못 지우면 Vector DB에 chunk가 남은
        채 검색 범위에서만 빠지고, 무결성 검사(D-28)에도 걸리지 않기 때문이다.
        """
        deleted = 0
        for batch in _batches(doc_ids):
            cur = conn.execute(
                f"DELETE FROM local_documents WHERE collection = ? AND status = ? AND doc_id IN ({_marks(batch)})",
                (collection, LocalDocStatus.REMOVING.value, *batch),
            )
            deleted += cur.rowcount
        return deleted

    def mark_staged_receiving(self, conn: sqlite3.Connection) -> int:
        """모든 STAGED 행을 "수신 중"(staged_at=NULL)으로 되돌린다(D-27). 바꾼 행 수를 돌려준다.

        chunk를 지우기 전에 부른다. 지우다 멈춰도 chunk가 모자란 행이 "완료"로 남지 않아 commit_switch(D-25)가 거절한다."""
        cur = conn.execute(
            "UPDATE local_documents SET staged_at = NULL WHERE status = ? AND staged_at IS NOT NULL",
            (LocalDocStatus.STAGED.value,),
        )
        return cur.rowcount

    def delete_staged(self, conn: sqlite3.Connection) -> int:
        """모든 컬렉션의 STAGED 행을 지운다(D-27 discard_staged_changes). 지운 행 수를 돌려준다."""
        cur = conn.execute("DELETE FROM local_documents WHERE status = ?", (LocalDocStatus.STAGED.value,))
        return cur.rowcount

    def delete_collection_rows(self, conn: sqlite3.Connection, collection: str) -> int:
        """한 컬렉션의 행을 상태와 무관하게 모두 지운다(D-26에서 Vector DB 컬렉션을 통째로 지울 때.
        D-27은 상태와 무관하게 지우는 것이 위험해 쓰지 않는다).
        지운 행 수를 돌려준다. 활성 컬렉션인지는 확인하지 않으므로 호출 쪽이 활성이 아닌 컬렉션만 넘긴다."""
        cur = conn.execute("DELETE FROM local_documents WHERE collection = ?", (collection,))
        return cur.rowcount

    def delete_all(self, conn: sqlite3.Connection) -> int:
        """모든 행을 지운다(D-29 wipe_all). 지운 행 수를 돌려준다."""
        return conn.execute("DELETE FROM local_documents").rowcount
