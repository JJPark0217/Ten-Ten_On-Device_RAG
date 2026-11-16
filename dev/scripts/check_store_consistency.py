"""저장소 불일치 검사 스크립트 (체크리스트 E-07, 상세설계서 10.2절 M9).

SQLite와 Vector DB(ChromaDB)를 대조해 "문서 상태와 chunk 수가 맞지 않는 문서 수"(M9)를 센다.
E4 무결성 시험(등록·삭제·동기화 도중 강제 종료 → 재시작 → 복구가 끝난 뒤)에서 쓴다. 합격 기준은 0건이다.

사용법
    python dev/scripts/check_store_consistency.py server --data-root var
    python dev/scripts/check_store_consistency.py device --data-root <단말기 데이터 폴더> --json
    python dev/scripts/check_store_consistency.py both --server-root var --device-root var_device

    server  서버: db/server.sqlite3 의 documents 와 chroma/ 의 manual_chunks 를 대조한다.
    device  단말기: db/device.sqlite3 의 local_documents 와 chroma/ 의 활성 컬렉션(device_settings.active_collection)을 대조한다.
    both    둘 다. 서버와 단말기가 한 컴퓨터에 있으면 데이터 폴더를 따로 준다(--server-root, --device-root).

    --allow-inflight  실행 중인 시스템을 볼 때 쓴다. 등록 중(PROCESSING)·삭제 중(DELETING)·수신 중(STAGED)·제거 대기(REMOVING)를
                      불일치로 세지 않는다. 기본은 끄기(엄격)다: 재시작 뒤 복구가 끝났으면 이런 상태가 남아 있으면 안 된다.
    --json            결과를 JSON으로 낸다.

M9에 세는 것(문서 단위: 같은 doc_id 는 컬렉션이 여러 곳이어도 한 번만 센다. doc_id 를 알 수 없는 chunk 는 컬렉션마다 한 건)
    서버
        REGISTERED 문서의 documents.chunk_count 와 Vector DB의 chunk 수가 다르다.
        PROCESSING·DELETING 이 남아 있다(엄격). 그 문서에 chunk가 남아 있으면 같이 적는다.
        documents 에 없는 doc_id 의 chunk 가 Vector DB 에 있다(고아 chunk).
    단말기
        ACTIVE 문서의 local_documents.chunk_count 와 자기 컬렉션의 chunk 수가 다르다. ACTIVE 문서가 활성 컬렉션이 아닌
        곳에 있어도 불일치다.
        STAGED·REMOVING 이 남아 있다(엄격). 재시작 때 discard_staged_changes·purge_removed 가 지웠어야 한다.
        활성 컬렉션에 ACTIVE 행이 없는 doc_id 의 chunk 가 있다(고아 chunk).
        어떤 행도 가리키지 않고 활성도 아닌 chunks_ 컬렉션에 든 문서(이전 컬렉션 잔여물). 앱이 만들지 않은 이름(chunks_ 로 시작하지
        않음)은 앱이 지우지 않으므로 세지 않고 경고만 한다(설계서 6.5절).
세지 않고 경고만 하는 것: 비어 있는 잔여 컬렉션, 접두어 없는 컬렉션, 알 수 없는 상태, chunk 0개인 REGISTERED 문서(등록 워커가
NO_TEXT 로 막으므로 정상 경로에서는 없다).
DB 파일(db/server.sqlite3, db/device.sqlite3)이 없으면 검사하지 못한 것이므로 0건(합격)이 아니라 오류(종료 코드 2)다. 데이터 폴더를
잘못 가리킨 실행이 합격으로 보이지 않게 한다. 한쪽만 볼 때는 both 대신 server 나 device 를 쓴다. Vector DB 폴더(chroma/)만 없는
것은 chunk 0개로 본다(문서가 있으면 불일치로 잡히고, 문서가 0개면 실제로 맞는 상태다).

E4 에서 쓰는 절차(엄격 검사는 "복구가 모두 끝난" 상태를 본다)
    서버: 재시작 → 시작 때 복구(PROCESSING 문서의 재등록은 등록 워커가 한다)가 끝나 PROCESSING 이 없어질 때까지 기다린 뒤 검사.
    단말기: 시작 직후 동기화 워커가 새 STAGED 를 만들 수 있으므로 서버를 끊거나 오프라인 고정을 켠 채 재시작한 뒤 검사.
    실행 중인 시스템을 그대로 볼 때는 --allow-inflight.

종료 코드: 0 = M9가 0건, 1 = 불일치가 있음, 2 = 사용 오류 또는 저장소를 읽지 못함(DB 파일이 없는 경우 포함).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

SERVER_COLLECTION = "manual_chunks"
APP_COLLECTION_PREFIX = "chunks_"   # 단말기 앱이 만드는 컬렉션 이름(LocalIndexSwitcher.new_collection_name)
SERVER_DB = "server.sqlite3"
DEVICE_DB = "device.sqlite3"
_PAGE = 5000   # Chroma get() 한 번에 읽는 chunk 수

# 재시작·복구가 끝난 뒤에는 남아 있으면 안 되는 중간 상태
SERVER_INFLIGHT = ("PROCESSING", "DELETING")
DEVICE_INFLIGHT = ("STAGED", "REMOVING")


@dataclass
class Mismatch:
    """불일치 문서 하나. doc_id 가 None 이면 doc_id 를 알 수 없는 chunk 묶음이다."""

    doc_id: int | None
    kind: str          # count_mismatch | unfinished | orphan_chunks | wrong_collection | stale_collection | chunk_without_doc_id
    detail: str


@dataclass
class Report:
    role: str
    documents_checked: int = 0
    mismatches: list[Mismatch] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def m9(self) -> int:
        return len(self.mismatches)


# ---------------------------------------------------------------- 순수 대조 (입출력 없음)


def compare_server(
    documents: list[dict], chunk_counts: dict[int | None, int], *, allow_inflight: bool = False,
) -> Report:
    """documents: {doc_id, status, chunk_count} 목록. chunk_counts: Vector DB 의 doc_id → chunk 수(doc_id 없는 chunk 는 키 None)."""
    report = Report("server", documents_checked=len(documents))
    known: set[int] = set()
    for doc in documents:
        doc_id, status, expected = doc["doc_id"], doc["status"], doc["chunk_count"]
        known.add(doc_id)
        actual = chunk_counts.get(doc_id, 0)
        if status == "REGISTERED":
            if actual != expected:
                report.mismatches.append(Mismatch(
                    doc_id, "count_mismatch", f"REGISTERED: chunk_count={expected}, Vector DB={actual}"))
            elif expected == 0:
                report.warnings.append(f"문서 {doc_id}: REGISTERED 인데 chunk 가 0개입니다(정상 경로에서는 생기지 않음)")
        elif status in SERVER_INFLIGHT:
            if not allow_inflight:
                report.mismatches.append(Mismatch(
                    doc_id, "unfinished", f"{status} 가 남아 있음 (Vector DB chunk {actual}개)"))
        else:
            report.warnings.append(f"문서 {doc_id}: 알 수 없는 상태 {status!r}")
    for doc_id, count in sorted(chunk_counts.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        if doc_id is None:
            report.mismatches.append(Mismatch(None, "chunk_without_doc_id", f"doc_id 메타데이터가 없는 chunk {count}개"))
        elif doc_id not in known and count > 0:
            report.mismatches.append(Mismatch(doc_id, "orphan_chunks", f"documents 에 없는 문서의 chunk {count}개"))
    return report


def compare_device(
    rows: list[dict], active_collection: str, collection_counts: dict[str, dict[int | None, int]],
    *, allow_inflight: bool = False,
) -> Report:
    """rows: local_documents 의 {doc_id, collection, status, chunk_count}.
    collection_counts: Vector DB 컬렉션 이름 → {doc_id → chunk 수}. 활성 컬렉션이 비어 있으면(문서 0개) 키가 없어도 된다."""
    report = Report("device", documents_checked=len(rows))
    reported: set[tuple[int | None, str | None]] = set()   # 문서(doc_id)를 한 번만 센다. doc_id 를 모르면 컬렉션마다 한 건

    def add(doc_id: int | None, collection: str, kind: str, detail: str) -> None:
        key = (doc_id, None if doc_id is not None else collection)
        if key in reported:
            return
        reported.add(key)
        report.mismatches.append(Mismatch(doc_id, kind, f"[{collection or '-'}] {detail}"))

    referenced = {row["collection"] for row in rows}
    for row in rows:
        doc_id, coll, status, expected = row["doc_id"], row["collection"], row["status"], row["chunk_count"]
        actual = collection_counts.get(coll, {}).get(doc_id, 0)
        if status == "ACTIVE":
            if coll != active_collection:
                add(doc_id, coll, "wrong_collection",
                    f"ACTIVE 문서가 활성 컬렉션({active_collection or '없음'})이 아닌 곳에 있음")
            elif actual != expected:
                add(doc_id, coll, "count_mismatch", f"ACTIVE: chunk_count={expected}, Vector DB={actual}")
        elif status in DEVICE_INFLIGHT:
            if not allow_inflight:
                add(doc_id, coll, "unfinished", f"{status} 가 남아 있음 (Vector DB chunk {actual}개)")
        else:
            report.warnings.append(f"문서 {doc_id}: 알 수 없는 상태 {status!r}")

    active_rows = {(r["doc_id"], r["collection"]) for r in rows if r["status"] == "ACTIVE"}
    for coll, counts in sorted(collection_counts.items()):
        if coll == active_collection:
            for doc_id, count in sorted(counts.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
                if doc_id is None:
                    add(None, coll, "chunk_without_doc_id", f"doc_id 메타데이터가 없는 chunk {count}개")
                elif (doc_id, coll) not in active_rows and count > 0:
                    # STAGED·REMOVING 이 같은 컬렉션에 있으면(전환 전 같은 컬렉션 안의 추가·제거) 위에서 이미 다뤘다
                    in_flight = any(r["doc_id"] == doc_id and r["collection"] == coll for r in rows)
                    if not in_flight:
                        add(doc_id, coll, "orphan_chunks", f"ACTIVE 행이 없는 문서의 chunk {count}개")
        elif coll not in referenced:
            if not coll.startswith(APP_COLLECTION_PREFIX):
                report.warnings.append(f"앱이 만들지 않은 컬렉션(chunks_ 로 시작하지 않음)이라 세지 않습니다: {coll}")
                continue
            if not counts:
                report.warnings.append(f"비어 있는 잔여 컬렉션: {coll}")
            for doc_id, count in sorted(counts.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
                add(doc_id, coll, "stale_collection", f"어떤 행도 가리키지 않는 이전 컬렉션의 chunk {count}개")
    return report


# ---------------------------------------------------------------- 입출력


class StoreUnreadable(Exception):
    """저장소를 읽지 못했다(DB 파일 없음, 깨진 파일, 잠금 등). 종료 코드 2."""


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def read_chroma_counts(chroma_dir: Path) -> dict[str, dict[int | None, int]]:
    """컬렉션 이름 → {doc_id → chunk 수}. 폴더가 없으면 빈 딕셔너리(Chroma 를 열면 폴더가 생기므로 열지 않는다)."""
    if not chroma_dir.is_dir():
        return {}
    try:
        import chromadb
    except ImportError as e:
        raise StoreUnreadable("chromadb 를 불러오지 못했습니다") from e
    try:
        client = chromadb.PersistentClient(path=str(chroma_dir))
        result: dict[str, dict[int | None, int]] = {}
        for item in client.list_collections():
            name = item if isinstance(item, str) else item.name
            collection = client.get_collection(name)
            counts: Counter = Counter()
            offset = 0
            while True:
                page = collection.get(include=["metadatas"], limit=_PAGE, offset=offset)
                metadatas = page["metadatas"] or []
                for meta in metadatas:
                    raw = (meta or {}).get("doc_id")
                    counts[int(raw) if raw is not None else None] += 1
                if len(metadatas) < _PAGE:
                    break
                offset += _PAGE
            result[name] = dict(counts)
        return result
    except StoreUnreadable:
        raise
    except Exception as e:  # noqa: BLE001 - chromadb 가 던지는 예외 종류가 많다
        raise StoreUnreadable(f"Vector DB 를 읽지 못했습니다 ({chroma_dir}): {e}") from e


def check_server(data_root: Path, *, allow_inflight: bool = False) -> Report:
    db = data_root / "db" / SERVER_DB
    if not db.is_file():
        raise StoreUnreadable(f"서버 DB 가 없습니다: {db} (데이터 폴더 경로를 확인하세요)")
    try:
        with _open_readonly(db) as conn:
            documents = [dict(r) for r in conn.execute("SELECT doc_id, status, chunk_count FROM documents")]
    except sqlite3.Error as e:
        raise StoreUnreadable(f"서버 DB 를 읽지 못했습니다 ({db}): {e}") from e
    counts = read_chroma_counts(data_root / "chroma").get(SERVER_COLLECTION, {})
    return compare_server(documents, counts, allow_inflight=allow_inflight)


def check_device(data_root: Path, *, allow_inflight: bool = False) -> Report:
    db = data_root / "db" / DEVICE_DB
    if not db.is_file():
        raise StoreUnreadable(f"단말기 DB 가 없습니다: {db} (데이터 폴더 경로를 확인하세요)")
    try:
        with _open_readonly(db) as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT doc_id, collection, status, chunk_count FROM local_documents")]
            found = conn.execute("SELECT value FROM device_settings WHERE key = 'active_collection'").fetchone()
            active = (found["value"] if found else "") or ""
    except sqlite3.Error as e:
        raise StoreUnreadable(f"단말기 DB 를 읽지 못했습니다 ({db}): {e}") from e
    counts = read_chroma_counts(data_root / "chroma")
    return compare_device(rows, active, counts, allow_inflight=allow_inflight)


# ---------------------------------------------------------------- 출력·진입점


def format_report(report: Report) -> str:
    lines = [f"[{report.role}] 검사한 문서 {report.documents_checked}개, M9(불일치 문서) = {report.m9}"]
    for m in report.mismatches:
        who = f"doc_id={m.doc_id}" if m.doc_id is not None else "doc_id 없음"
        lines.append(f"  - {who}  {m.kind}: {m.detail}")
    for w in report.warnings:
        lines.append(f"  ! {w}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite 와 Vector DB 를 대조해 M9(저장소 불일치 문서 수)를 센다.")
    parser.add_argument("target", choices=("server", "device", "both"))
    parser.add_argument("--data-root", type=Path, default=Path("var"), help="데이터 기준 폴더(server·device 한쪽만 볼 때). 기본 var")
    parser.add_argument("--server-root", type=Path, help="both 에서 서버 데이터 폴더(기본 --data-root)")
    parser.add_argument("--device-root", type=Path, help="both 에서 단말기 데이터 폴더(기본 --data-root)")
    parser.add_argument("--allow-inflight", action="store_true", help="등록·삭제·수신 중 상태를 불일치로 세지 않는다")
    parser.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    reports: list[Report] = []
    try:
        if args.target in ("server", "both"):
            reports.append(check_server(args.server_root or args.data_root, allow_inflight=args.allow_inflight))
        if args.target in ("device", "both"):
            reports.append(check_device(args.device_root or args.data_root, allow_inflight=args.allow_inflight))
    except StoreUnreadable as e:
        print(f"오류: {e}", file=sys.stderr)
        return 2
    total = sum(r.m9 for r in reports)
    if args.json:
        payload = {"m9": total, "reports": [{**asdict(r), "m9": r.m9} for r in reports]}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for r in reports:
            print(format_report(r))
        print(f"M9 합계: {total}건 ({'합격' if total == 0 else '불합격'})")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
