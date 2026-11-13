"""서버 SQLite devices 테이블(T-22, 상세설계서 7.2절) 테스트. 실제 server/storage/schema.sql로 확인한다."""
from __future__ import annotations

import sqlite3

import pytest

from ondevice_rag.ragcore.database import database_connection
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus

EXPECTED_COLUMNS = {
    # 이름: (타입, NOT NULL, 기본값)
    "device_id": ("TEXT", False, None),   # PRIMARY KEY (TEXT PK는 notnull 표시가 0)
    "device_name": ("TEXT", False, None),
    "status": ("TEXT", True, None),
    "access_level": ("INTEGER", False, None),
    "applied_level": ("INTEGER", False, None),
    "reg_secret_hash": ("TEXT", True, None),
    "device_token_hash": ("TEXT", False, None),
    "credential_pickup_pending": ("INTEGER", True, "0"),
    "wipe_required": ("INTEGER", True, "0"),
    "wipe_seq": ("INTEGER", True, "0"),   # 전체 삭제 지시 번호(PR #25)
    "synced_db_version": ("INTEGER", False, None),
    "synced_at": ("TEXT", False, None),
    "last_seen_at": ("TEXT", False, None),
    "registered_at": ("TEXT", True, None),
}


def insert_device(conn: sqlite3.Connection, **overrides) -> None:
    row = {
        "device_id": "dev-1",
        "status": "PENDING",
        "reg_secret_hash": "hash",
        "registered_at": "2026-11-13T00:00:00+00:00",
    }
    row.update(overrides)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO devices ({columns}) VALUES ({marks})", list(row.values()))


def test_foreign_keys_are_on(conn):
    """이 파일의 FK 시험이 의미 있으려면 fixture 연결에서 FK가 켜져 있어야 한다."""
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_devices_columns_match_design(conn):
    info = {r["name"]: (r["type"], bool(r["notnull"]), r["dflt_value"]) for r in conn.execute("PRAGMA table_info(devices)")}
    assert set(info) == set(EXPECTED_COLUMNS)
    for name, (type_, notnull, default) in EXPECTED_COLUMNS.items():
        got_type, got_notnull, got_default = info[name]
        assert got_type == type_, name
        assert got_default == default, name
        if name != "device_id":
            assert got_notnull == notnull, name
    pk = [r["name"] for r in conn.execute("PRAGMA table_info(devices)") if r["pk"]]
    assert pk == ["device_id"]


def test_pending_row_needs_only_required_columns(conn):
    """PENDING 단말기는 access_level·device_token_hash 없이도 들어가고, 기본값이 채워진다(5.5절)."""
    insert_device(conn)
    row = conn.execute("SELECT * FROM devices").fetchone()
    assert row["access_level"] is None
    assert row["device_token_hash"] is None
    assert row["credential_pickup_pending"] == 0
    assert row["wipe_required"] == 0
    assert row["wipe_seq"] == 0


@pytest.mark.parametrize("status", [s.value for s in DeviceStatus])
def test_every_device_status_enum_value_is_accepted(conn, status):
    """DeviceStatus 값과 CHECK 목록이 어긋나지 않는다."""
    insert_device(conn, status=status)


@pytest.mark.parametrize("status", ["active", "UNKNOWN", "", None])
def test_invalid_or_null_status_is_rejected(conn, status):
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, status=status)


@pytest.mark.parametrize("missing", ["reg_secret_hash", "registered_at"])
def test_required_columns_reject_null(conn, missing):
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, **{missing: None})


def test_duplicate_device_id_is_rejected(conn):
    insert_device(conn)
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn)


@pytest.mark.parametrize("level", [1, 2, 3])
def test_existing_access_level_is_accepted(conn, level):
    insert_device(conn, access_level=level)


@pytest.mark.parametrize("level", [0, 4, -1])
def test_unknown_access_level_is_rejected(conn, level):
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, access_level=level)


@pytest.mark.parametrize("column", ["credential_pickup_pending", "wipe_required"])
@pytest.mark.parametrize("value", [2, -1])
def test_flag_columns_accept_only_zero_or_one(conn, column, value):
    # wipe_required는 번호 CHECK가 아니라 0/1 CHECK 때문에 거부되는지 보려고 번호를 1로 준다
    extra = {"wipe_seq": 1} if column == "wipe_required" else {}
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, **{column: value}, **extra)


@pytest.mark.parametrize("column", ["credential_pickup_pending", "wipe_required"])
def test_flag_columns_accept_one(conn, column):
    extra = {"wipe_seq": 1} if column == "wipe_required" else {}   # 삭제 지시 중이면 번호는 1 이상
    insert_device(conn, **{column: 1}, **extra)
    assert conn.execute(f"SELECT {column} FROM devices").fetchone()[0] == 1


def test_wipe_seq_cannot_be_negative(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, wipe_seq=-1)


def test_wipe_required_needs_wipe_seq_of_one_or_more(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, wipe_required=1, wipe_seq=0)
    with pytest.raises(sqlite3.IntegrityError):
        insert_device(conn, wipe_required=1)   # 기본값 0이므로 거부


def test_wipe_seq_may_stay_positive_after_wipe_is_done(conn):
    """삭제 완료(wipe_required=0) 뒤에도 번호는 그대로 남는다."""
    insert_device(conn, wipe_required=0, wipe_seq=3)
    assert conn.execute("SELECT wipe_seq FROM devices").fetchone()[0] == 3


def test_referenced_access_level_cannot_be_deleted(conn):
    insert_device(conn, status="ACTIVE", access_level=2)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM access_levels WHERE level = 2")


def test_access_levels_seed(conn):
    rows = [tuple(r) for r in conn.execute("SELECT level, name FROM access_levels ORDER BY level")]
    assert rows == [(1, "일반"), (2, "제한"), (3, "기밀")]


def test_schema_is_idempotent_and_keeps_data(conn, schema_sql):
    """스키마를 다시 적용해도 단말기 행이 남고 시드가 늘어나거나 바뀌지 않는다."""
    insert_device(conn, status="ACTIVE", access_level=3, device_name="현장 1호")
    conn.commit()
    conn.executescript(schema_sql)
    assert conn.execute("SELECT device_name, access_level FROM devices").fetchall()[0][:] == ("현장 1호", 3)
    assert [tuple(r) for r in conn.execute("SELECT level, name FROM access_levels ORDER BY level")] == [
        (1, "일반"), (2, "제한"), (3, "기밀"),
    ]


def test_schema_applies_inside_one_transaction(schema_sql, tmp_path):
    """PR #8의 initialize_database는 스키마를 BEGIN/COMMIT으로 감싸 실행한다. 그 안에서도 오류가 없어야 한다.
    파일 DB를 쓴다: 메모리 DB는 WAL 전환 요청을 무시해서, 스키마에 PRAGMA journal_mode가 들어가도 못 잡는다."""
    connection = sqlite3.connect(tmp_path / "server.sqlite3")
    try:
        connection.executescript("BEGIN;\n" + schema_sql + "\nCOMMIT;")
        assert connection.execute("SELECT COUNT(*) FROM access_levels").fetchone()[0] == 3
    finally:
        connection.close()


def test_schema_applies_inside_one_transaction_on_wal_connection(schema_sql, tmp_path):
    """PR #8처럼 연결을 먼저 WAL로 바꾼 뒤 적용해도 오류가 없고 WAL이 유지된다(스키마가 모드를 바꾸면 실패)."""
    connection = sqlite3.connect(tmp_path / "server.sqlite3")
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript("BEGIN;\n" + schema_sql + "\nCOMMIT;")
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        connection.close()


def test_initialize_database_applies_schema_and_keeps_wal(tmp_path, schema_path):
    """실제 초기화 경로(initialize_database)로 적용되고, 연결 쪽 foreign_keys·WAL이 스키마 적용 뒤에도 유지된다."""
    db = tmp_path / "server.sqlite3"
    initialize_database(db, schema_path)
    initialize_database(db, schema_path)   # 두 번 적용해도 오류 없음
    with database_connection(db) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM access_levels").fetchone()[0] == 3


def test_status_check_lists_exactly_the_enum_values(conn):
    """CHECK 목록이 DeviceStatus보다 넓어지지 않는다. 그럴듯한 값은 거부한다."""
    for status in ("DELETED", "REVOKED", "APPROVED"):
        with pytest.raises(sqlite3.IntegrityError):
            insert_device(conn, status=status)


def test_access_levels_accepts_only_levels_one_to_three(conn):
    """FK 대상 테이블 자체가 1~3만 받는다(device 쪽 FK 거부와 별개로 확인)."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO access_levels(level, name) VALUES (4, '극비')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO access_levels(level, name) VALUES (0, '없음')")


def test_devices_indexes(conn):
    """설계 7.2절 보강 인덱스(PR #8): 상태별·마지막 연결 시각 조회용."""
    indexes = {
        r["name"]: [c["name"] for c in conn.execute(f"PRAGMA index_info({r['name']})")]
        for r in conn.execute("PRAGMA index_list(devices)")
        if r["origin"] == "c"
    }
    assert indexes == {"idx_devices_status": ["status"], "idx_devices_last_seen": ["last_seen_at"]}
