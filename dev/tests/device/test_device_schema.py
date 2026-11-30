"""단말기 SQLite 스키마(T-03, T-23) 시험: 열·기본키·제약·인덱스가 설계서 7.3절·체크리스트와 같은지 본다.

서버 devices 테이블(T-22)은 dev/tests/server/test_devices_schema.py가 같은 방식으로 본다.
"""
from __future__ import annotations

import sqlite3

import pytest

from .conftest import SCHEMA_PATH

# (이름, 타입, NOT NULL, 기본값)
LOCAL_DOCUMENTS = [
    ("doc_id", "INTEGER", True, None), ("collection", "TEXT", True, None), ("doc_name", "TEXT", True, None),
    ("version", "TEXT", True, None), ("access_level", "INTEGER", True, None), ("equipment", "TEXT", True, None),
    ("chunk_count", "INTEGER", True, None), ("status", "TEXT", True, None), ("staged_at", "TEXT", False, None),
    ("activated_at", "TEXT", False, None),
]
OFFLINE_HISTORY = [
    ("record_id", "TEXT", False, None), ("asked_at", "TEXT", True, None), ("question", "TEXT", True, None),
    ("risk_level", "TEXT", False, None), ("processing_mode", "TEXT", True, None), ("answer_text", "TEXT", False, None),
    ("abstain_reason", "TEXT", False, None), ("evidence_json", "TEXT", True, None),
    ("answer_confidence", "REAL", False, None), ("regenerations", "INTEGER", True, None),
    ("switched_to_offline", "INTEGER", True, None), ("db_version", "INTEGER", True, None),
    ("access_level_at_query", "INTEGER", True, None), ("upload_status", "TEXT", True, None),
]
VERIFICATION_INBOX = [
    ("record_id", "TEXT", False, None), ("verdict", "TEXT", True, None), ("server_answer", "TEXT", False, None),
    ("server_sources_json", "TEXT", False, None), ("verified_at", "TEXT", True, None), ("notify", "INTEGER", True, None),
    ("acknowledged", "INTEGER", True, "0"),
]
DEVICE_SETTINGS = [("key", "TEXT", False, None), ("value", "TEXT", True, None)]

# 체크리스트 T-03 device_settings 키 + 코드가 더 쓰는 키(스키마 주석에 적혀 있어야 한다)
SETTING_KEYS = [
    "device_id", "reg_secret", "device_token", "device_status", "device_name", "applied_level", "db_version",
    "synced_at", "offline_locked", "stale_warning_days", "active_collection", "rules_version",
    "embedding_model_id", "verification_cursor", "sync_fail_count", "registered", "wipe_pending_seq",
]


def table_columns(conn, table):
    return [(r["name"], r["type"], bool(r["notnull"]), r["dflt_value"]) for r in conn.execute(f"PRAGMA table_info({table})")]


def primary_key(conn, table):
    rows = [r for r in conn.execute(f"PRAGMA table_info({table})") if r["pk"]]
    return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]


def local_doc(**override):
    row = {"doc_id": 1, "collection": "chunks_1_a", "doc_name": "m", "version": "1.0", "access_level": 1,
           "equipment": "공통", "chunk_count": 3, "status": "ACTIVE", "staged_at": None, "activated_at": None}
    row.update(override)
    return row


def history(**override):
    row = {"record_id": "r1", "asked_at": "2026-11-16T00:00:00Z", "question": "q", "risk_level": None,
           "processing_mode": "NORMAL", "answer_text": None, "abstain_reason": None, "evidence_json": "[]",
           "answer_confidence": None, "regenerations": 0, "switched_to_offline": 0, "db_version": 1,
           "access_level_at_query": 1, "upload_status": "PENDING"}
    row.update(override)
    return row


def insert(conn, table, row):
    names = ", ".join(row)
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))


# ---------------------------------------------------------------- 열·기본키


@pytest.mark.parametrize("table, expected, pk", [
    ("local_documents", LOCAL_DOCUMENTS, ["doc_id", "collection"]),   # T-23: PK(doc_id, collection)
    ("offline_history", OFFLINE_HISTORY, ["record_id"]),
    ("verification_inbox", VERIFICATION_INBOX, ["record_id"]),
    ("device_settings", DEVICE_SETTINGS, ["key"]),
])
def test_열과_기본키가_설계와_같다(conn, table, expected, pk):
    columns = table_columns(conn, table)
    assert [c[0] for c in columns] == [c[0] for c in expected], "열 이름과 순서"
    for got, want in zip(columns, expected):
        name = want[0]
        assert got[1] == want[1], f"{table}.{name} 타입"
        assert got[3] == want[3], f"{table}.{name} 기본값"
        if name not in pk:   # 기본키 열의 NOT NULL 표기는 SQLite 방식에 따라 다르다
            assert got[2] == want[2], f"{table}.{name} NOT NULL"
    assert primary_key(conn, table) == pk


def test_테이블은_네_개뿐이다(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
    assert names == {"local_documents", "offline_history", "verification_inbox", "device_settings"}


def test_스키마는_여러_번_적용해도_된다(conn):
    insert(conn, "local_documents", local_doc())
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert conn.execute("SELECT COUNT(*) FROM local_documents").fetchone()[0] == 1


# ---------------------------------------------------------------- local_documents (T-23)


def test_같은_문서가_두_컬렉션에_있을_수_있다(conn):
    insert(conn, "local_documents", local_doc(collection="chunks_1_a"))
    insert(conn, "local_documents", local_doc(collection="chunks_2_b", status="STAGED"))   # 전체 재동기화 중
    with pytest.raises(sqlite3.IntegrityError):
        insert(conn, "local_documents", local_doc(collection="chunks_1_a"))   # 같은 (doc_id, collection)은 안 된다


@pytest.mark.parametrize("status", ["STAGED", "ACTIVE", "REMOVING"])
def test_문서_상태_세_값을_받는다(conn, status):
    insert(conn, "local_documents", local_doc(status=status))


@pytest.mark.parametrize("override", [{"status": "DELETING"}, {"status": "active"}, {"chunk_count": -1}])
def test_문서_행_제약(conn, override):
    with pytest.raises(sqlite3.IntegrityError):
        insert(conn, "local_documents", local_doc(**override))


def test_수신_중인_STAGED는_staged_at이_비어_있다(conn):
    insert(conn, "local_documents", local_doc(status="STAGED", staged_at=None))
    assert conn.execute("SELECT staged_at FROM local_documents").fetchone()[0] is None


# ---------------------------------------------------------------- offline_history


def test_이력_기본_행과_제약(conn):
    insert(conn, "offline_history", history())
    for bad in ({"upload_status": "DONE"}, {"regenerations": -1}, {"switched_to_offline": 2},
                {"question": None}, {"evidence_json": None}):
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "offline_history", history(record_id="bad", **bad))
    with pytest.raises(sqlite3.IntegrityError):
        insert(conn, "offline_history", history())   # record_id 중복


def test_업로드_대기_인덱스는_PENDING만_담는다(conn):
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_offline_history_pending'").fetchone()[0]
    assert "asked_at" in sql and "upload_status = 'PENDING'" in sql
    # 인덱스가 실제로 쓰이는지(PENDING을 오래된 순으로 찾는 질의)
    plan = " ".join(str(r[3]) for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT record_id FROM offline_history WHERE upload_status = 'PENDING' ORDER BY asked_at"))
    assert "idx_offline_history_pending" in plan


# ---------------------------------------------------------------- verification_inbox


@pytest.mark.parametrize("verdict", ["MATCH", "MISMATCH", "NEW_ANSWER", "BOTH_ABSTAINED", "SERVER_UNCONFIRMED"])
def test_판정_다섯_값을_받는다(conn, verdict):
    insert(conn, "offline_history", history())
    insert(conn, "verification_inbox", {"record_id": "r1", "verdict": verdict, "verified_at": "t", "notify": 0})
    assert conn.execute("SELECT acknowledged FROM verification_inbox").fetchone()[0] == 0


def test_판정_행_제약(conn):
    insert(conn, "offline_history", history())
    good = {"record_id": "r1", "verdict": "MATCH", "verified_at": "t", "notify": 1}
    for bad in ({"verdict": "UNKNOWN"}, {"notify": 2}, {"acknowledged": 2}, {"verified_at": None}):
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "verification_inbox", {**good, **bad})
    with pytest.raises(sqlite3.IntegrityError):   # 이력에 없는 record_id(FK)
        insert(conn, "verification_inbox", {**good, "record_id": "missing"})


# ---------------------------------------------------------------- device_settings (T-03)


def test_설정은_키_값_쌍이고_값은_비울_수_없다(conn):
    conn.execute("INSERT INTO device_settings VALUES ('db_version', '3')")
    conn.execute("INSERT OR REPLACE INTO device_settings VALUES ('db_version', '4')")
    assert conn.execute("SELECT value FROM device_settings WHERE key = 'db_version'").fetchone()[0] == "4"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO device_settings VALUES ('x', NULL)")


@pytest.mark.parametrize("key", SETTING_KEYS)
def test_가능한_키_목록에_적혀_있다(key):
    text = SCHEMA_PATH.read_text(encoding="utf-8")
    comment = text[text.index("[가능한 key 목록]"):]
    assert key in comment, f"{key}가 schema.sql 주석의 가능한 key 목록에 없다"


# ---------------------------------------------------------------- 스키마 버전 (ISS-178 ②)

def test_단말기_스키마는_버전_1을_밝힌다():
    from ondevice_rag.ragcore.database_initializer import _schema_version

    assert _schema_version(SCHEMA_PATH.read_text(encoding="utf-8")) == 1


def test_새_단말기_DB는_버전_1로_만들어진다(tmp_path):
    from ondevice_rag.ragcore.database import get_user_version
    from ondevice_rag.ragcore.database_initializer import initialize_database

    database = tmp_path / "device.sqlite3"
    initialize_database(database, SCHEMA_PATH)
    conn = sqlite3.connect(database)
    try:
        assert get_user_version(conn) == 1
    finally:
        conn.close()
    assert not list(tmp_path.glob("*.bak-v*"))


def test_버전_표시_전에_만든_단말기_DB는_값을_지키며_버전_1로_올라간다(tmp_path):
    """Pi에 이미 있는 단말기 DB(user_version 0, 표 있음): 이관 파일 없이 버전만 붙고 저장값·이력은 그대로다."""
    from ondevice_rag.ragcore.database import get_user_version
    from ondevice_rag.ragcore.database_initializer import initialize_database

    database = tmp_path / "device.sqlite3"
    legacy = SCHEMA_PATH.read_text(encoding="utf-8").replace("PRAGMA user_version = 1;", "")
    conn = sqlite3.connect(database)
    conn.executescript(legacy)
    conn.execute("INSERT INTO device_settings VALUES ('device_id', 'dev-1')")
    conn.commit()
    assert get_user_version(conn) == 0
    conn.close()

    initialize_database(database, SCHEMA_PATH)
    initialize_database(database, SCHEMA_PATH)          # 다시 시작해도 같다

    conn = sqlite3.connect(database)
    try:
        assert get_user_version(conn) == 1
        assert conn.execute("SELECT value FROM device_settings WHERE key = 'device_id'").fetchone()[0] == "dev-1"
    finally:
        conn.close()

