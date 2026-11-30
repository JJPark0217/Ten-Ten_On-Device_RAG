from __future__ import annotations

import logging
import sqlite3

import pytest

from ondevice_rag.ragcore.database import connect_database, get_user_version
from ondevice_rag.ragcore.database_initializer import initialize_database


def test_initialize_database_applies_declared_user_version_transactionally(tmp_path):
    schema = tmp_path / "schema.sql"
    schema.write_text(
        """
        PRAGMA user_version = 1;
        CREATE TABLE IF NOT EXISTS sample (value TEXT NOT NULL);
        """,
        encoding="utf-8",
    )
    database = tmp_path / "server.sqlite3"

    initialize_database(database, schema)

    connection = connect_database(database)
    try:
        assert get_user_version(connection) == 1
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sample'"
        ).fetchone()[0] == "sample"
    finally:
        connection.close()


def test_initialize_database_refuses_to_downgrade_newer_user_version(tmp_path):
    schema_v2 = tmp_path / "schema-v2.sql"
    schema_v2.write_text(
        "PRAGMA user_version = 2;\nCREATE TABLE sample (value TEXT);",
        encoding="utf-8",
    )
    schema_v1 = tmp_path / "schema-v1.sql"
    schema_v1.write_text(
        "PRAGMA user_version = 1;\nCREATE TABLE IF NOT EXISTS sample (value TEXT);",
        encoding="utf-8",
    )
    database = tmp_path / "server.sqlite3"
    initialize_database(database, schema_v2)

    with pytest.raises(RuntimeError, match="newer than this application supports"):
        initialize_database(database, schema_v1)

    connection = sqlite3.connect(database)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        connection.close()


def test_initialize_database_keeps_unversioned_device_schemas_supported(tmp_path):
    schema = tmp_path / "device-schema.sql"
    schema.write_text(
        "CREATE TABLE IF NOT EXISTS device_settings (key TEXT PRIMARY KEY, value TEXT);",
        encoding="utf-8",
    )
    database = tmp_path / "device.sqlite3"

    initialize_database(database, schema)

    connection = connect_database(database)
    try:
        assert get_user_version(connection) == 0
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name = 'device_settings'"
        ).fetchone()[0] == "device_settings"
    finally:
        connection.close()


# ---- ISS-178: migrations ----

V1 = """PRAGMA user_version = 1;
CREATE TABLE IF NOT EXISTS parent (id INTEGER PRIMARY KEY, name TEXT NOT NULL CHECK (name <> ''));
CREATE TABLE IF NOT EXISTS child (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL REFERENCES parent(id));
"""
V2 = """PRAGMA user_version = 2;
CREATE TABLE IF NOT EXISTS parent (id INTEGER PRIMARY KEY, name TEXT NOT NULL CHECK (name <> ''), note TEXT);
CREATE TABLE IF NOT EXISTS child (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL REFERENCES parent(id));
CREATE INDEX IF NOT EXISTS idx_parent_note ON parent(note);
"""
ADD_NOTE = "ALTER TABLE parent ADD COLUMN note TEXT;\n"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _v1_database(tmp_path, rows=True):
    database = tmp_path / "server.sqlite3"
    initialize_database(database, _write(tmp_path / "v1" / "schema.sql", V1))
    if rows:
        conn = sqlite3.connect(database)
        try:
            conn.execute("INSERT INTO parent(id, name) VALUES (1, 'p')")
            conn.execute("INSERT INTO child(id, parent_id) VALUES (10, 1)")
            conn.commit()
        finally:
            conn.close()
    return database


def _query(database, sql):
    conn = sqlite3.connect(database)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _columns(database, table):
    return [row[1] for row in _query(database, f"PRAGMA table_info({table})")]


def _version(database):
    return _query(database, "PRAGMA user_version")[0][0]


def test_migration_upgrades_existing_database_keeps_rows_and_backs_up(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / "0002_parent_note.sql", ADD_NOTE)

    initialize_database(database, schema)

    assert _version(database) == 2
    assert "note" in _columns(database, "parent")
    assert _query(database, "SELECT name FROM parent") == [("p",)]
    assert _query(database, "SELECT name FROM sqlite_master WHERE name = 'idx_parent_note'")
    backup = tmp_path / "server.sqlite3.bak-v1"
    assert _version(backup) == 1 and "note" not in _columns(backup, "parent")
    assert _query(backup, "SELECT name FROM parent") == [("p",)]

    initialize_database(database, schema)   # 다시 시작해도 이관을 또 하지 않는다
    assert _version(database) == 2


def test_fresh_database_runs_only_the_schema(tmp_path):
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / "0002_parent_note.sql", "this is not sql;")
    database = tmp_path / "new.sqlite3"

    initialize_database(database, schema)

    assert _version(database) == 2 and "note" in _columns(database, "parent")
    assert not (tmp_path / "new.sqlite3.bak-v0").exists()


def test_unversioned_database_with_tables_is_taken_as_version_1(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(database)
    conn.executescript(V1.replace("PRAGMA user_version = 1;", ""))
    conn.close()
    assert _version(database) == 0
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / "0002_parent_note.sql", ADD_NOTE)

    initialize_database(database, schema)

    assert _version(database) == 2 and "note" in _columns(database, "parent")


def test_failed_migration_rolls_back_everything(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v3" / "schema.sql", V2.replace("user_version = 2", "user_version = 3"))
    _write(tmp_path / "v3" / "migrations" / "0002_parent_note.sql", ADD_NOTE)
    _write(tmp_path / "v3" / "migrations" / "0003_broken.sql", "ALTER TABLE missing_table ADD COLUMN x TEXT;\n")

    with pytest.raises(sqlite3.OperationalError):
        initialize_database(database, schema)

    assert _version(database) == 1 and "note" not in _columns(database, "parent")


def test_missing_migration_changes_nothing(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v3" / "schema.sql", V2.replace("user_version = 2", "user_version = 3"))
    _write(tmp_path / "v3" / "migrations" / "0003_later.sql", "SELECT 1;\n")

    with pytest.raises(RuntimeError, match=r"\[2\]"):
        initialize_database(database, schema)

    assert _version(database) == 1 and "note" not in _columns(database, "parent")
    assert not (tmp_path / "server.sqlite3.bak-v1").exists()


def test_table_rebuild_works_with_foreign_keys(tmp_path):
    """CHECK를 바꾸려고 참조되는 표를 다시 만드는 이관: 외래 키를 켠 채로는 DROP이 실패한다."""
    database = _v1_database(tmp_path)
    v2 = V2.replace("CHECK (name <> '')", "CHECK (length(name) >= 1)")
    schema = _write(tmp_path / "v2" / "schema.sql", v2)
    _write(tmp_path / "v2" / "migrations" / "0002_rebuild_parent.sql", (
        "CREATE TABLE parent_new (id INTEGER PRIMARY KEY, name TEXT NOT NULL CHECK (length(name) >= 1), note TEXT);\n"
        "INSERT INTO parent_new(id, name) SELECT id, name FROM parent;\n"
        "DROP TABLE parent;\n"
        "ALTER TABLE parent_new RENAME TO parent;\n"))

    initialize_database(database, schema)

    assert _version(database) == 2 and "note" in _columns(database, "parent")
    assert _query(database, "SELECT parent_id FROM child") == [(1,)]


def test_migration_leaving_foreign_key_violations_is_refused(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / "0002_bad.sql", ADD_NOTE + "DELETE FROM parent;\n")

    with pytest.raises(RuntimeError, match="외래 키"):
        initialize_database(database, schema)

    assert _version(database) == 1
    assert _query(database, "SELECT COUNT(*) FROM parent") == [(1,)]


@pytest.mark.parametrize("name, body, message", [
    ("0002_x.sql", "BEGIN;\nALTER TABLE parent ADD COLUMN note TEXT;\nCOMMIT;\n", "쓸 수 없는"),
    ("0002_x.sql", "ALTER TABLE parent ADD COLUMN note TEXT;\ncommit;\n", "쓸 수 없는"),
    ("0002_x.sql", "BEGIN IMMEDIATE TRANSACTION;\n", "쓸 수 없는"),
    ("0002_x.sql", "ROLLBACK;\n", "쓸 수 없는"),
    ("0002_x.sql", "PRAGMA user_version = 2;\n", "쓸 수 없는"),
    ("0002_x.sql", "PRAGMA foreign_keys = OFF;\n", "쓸 수 없는"),
    ("0002_x.sql", "END TRANSACTION;\n", "쓸 수 없는"),
    ("0002_x.sql", "   \n", "비어"),
    ("0001_x.sql", "SELECT 1;\n", "2 이상"),
    ("2_x.sql", "SELECT 1;\n", "이름"),
    ("0003_x.sql", "SELECT 1;\n", "스키마 버전"),
])
def test_invalid_migration_files_are_refused_before_touching_the_database(tmp_path, name, body, message):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / name, body)

    with pytest.raises(ValueError, match=message):
        initialize_database(database, schema)
    assert _version(database) == 1


def test_duplicate_migration_numbers_are_refused(tmp_path):
    folder = tmp_path / "migrations"
    _write(folder / "0002_a.sql", ADD_NOTE)
    _write(folder / "0002_b.sql", ADD_NOTE)
    database = _v1_database(tmp_path)

    with pytest.raises(ValueError, match="겹칩니다"):
        initialize_database(database, _write(tmp_path / "v2.sql", V2), migrations_dir=folder)


def test_trigger_body_is_allowed_in_migration(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v2" / "schema.sql", V2)
    _write(tmp_path / "v2" / "migrations" / "0002_trigger.sql", ADD_NOTE + (
        "CREATE TRIGGER parent_note_default AFTER INSERT ON parent\n"
        "BEGIN\n"
        "    UPDATE parent SET note = 'new' WHERE id = NEW.id AND note IS NULL;\n"
        "END;\n"))

    initialize_database(database, schema)
    assert _version(database) == 2


def test_unversioned_schema_ignores_migrations(tmp_path):
    schema = _write(tmp_path / "device" / "schema.sql", "CREATE TABLE IF NOT EXISTS s (v TEXT);")
    _write(tmp_path / "device" / "migrations" / "not-a-migration.sql", "BEGIN;\n")   # 읽으면 이름 규칙 오류
    database = tmp_path / "device.sqlite3"

    initialize_database(database, schema)
    assert _version(database) == 0


def test_server_schema_matches_its_migration_folder():
    """저장소의 서버 스키마와 이관 폴더가 맞는지(이관 번호가 2부터 스키마 버전까지 빠짐없이 이어짐)."""
    from pathlib import Path

    import ondevice_rag.server as server_pkg
    from ondevice_rag.ragcore.database_initializer import _load_migrations, _schema_version

    storage = Path(server_pkg.__file__).parent / "storage"
    target = _schema_version((storage / "schema.sql").read_text(encoding="utf-8"))
    migrations = _load_migrations(storage / "migrations")
    assert sorted(migrations) == list(range(2, target + 1))


V3 = V2.replace("user_version = 2", "user_version = 3")


def test_migrations_run_in_version_order(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "v3" / "schema.sql", V3)
    _write(tmp_path / "v3" / "migrations" / "0002_add_note.sql", ADD_NOTE)
    _write(tmp_path / "v3" / "migrations" / "0003_fill_note.sql", "UPDATE parent SET note = 'x';\n")

    initialize_database(database, schema)

    assert _version(database) == 3
    assert _query(database, "SELECT note FROM parent") == [("x",)]


def test_declared_version_not_applied_is_refused_and_rolled_back(tmp_path):
    """스키마의 버전 줄이 주석 안에 있어 실행되지 않으면 커밋하지 않는다."""
    schema = _write(tmp_path / "schema.sql",
                    "/*\nPRAGMA user_version = 2;\n*/\nCREATE TABLE IF NOT EXISTS t (v TEXT);\n")
    database = tmp_path / "s.sqlite3"

    with pytest.raises(RuntimeError, match="did not apply"):
        initialize_database(database, schema)
    assert _query(database, "SELECT name FROM sqlite_master WHERE name = 't'") == []


def test_database_with_only_sqlite_internal_tables_is_fresh(tmp_path):
    database = tmp_path / "s.sqlite3"
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE tmp (v)")
    conn.execute("CREATE INDEX tmp_v ON tmp(v)")
    conn.execute("INSERT INTO tmp VALUES (1)")
    conn.execute("ANALYZE")
    conn.execute("DROP TABLE tmp")
    conn.commit()
    conn.close()
    assert _query(database, "SELECT name FROM sqlite_master WHERE type = 'table'") == [("sqlite_stat1",)]

    initialize_database(database, _write(tmp_path / "v3" / "schema.sql", V3))   # 이관 폴더 없음: 새 DB로 본다
    assert _version(database) == 3


def test_database_already_at_the_schema_version_does_not_take_the_write_lock(tmp_path):
    """ISS-178 ② 리뷰: 버전이 같으면 시작할 때마다 쓰기 잠금을 잡지 않는다(다른 연결이 쥐고 있어도 바로 끝난다)."""
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "again" / "schema.sql", V1)
    holder = sqlite3.connect(database, timeout=0.1)
    holder.execute("BEGIN IMMEDIATE")
    try:
        initialize_database(database, schema, timeout=0.2)
    finally:
        holder.rollback()
        holder.close()
    assert _version(database) == 1


def test_database_at_the_schema_version_still_gets_new_tables_from_the_schema(tmp_path):
    database = _v1_database(tmp_path)
    schema = _write(tmp_path / "again" / "schema.sql", V1 + "\nCREATE TABLE IF NOT EXISTS extra (id INTEGER);\n")
    initialize_database(database, schema)
    conn = sqlite3.connect(database)
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'extra'").fetchone() is not None
    finally:
        conn.close()
    assert _version(database) == 1


def test_unversioned_database_marked_as_version_1_does_not_claim_a_migration(tmp_path, caplog):
    database = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(database)
    conn.executescript(V1.replace("PRAGMA user_version = 1;", ""))
    conn.close()
    schema = _write(tmp_path / "v1" / "schema.sql", V1)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.ragcore.database_initializer"):
        initialize_database(database, schema)
    assert _version(database) == 1
    assert "이관 없음" in caplog.text and "이관합니다" not in caplog.text
    assert not list(tmp_path.glob("*.bak-v*"))
