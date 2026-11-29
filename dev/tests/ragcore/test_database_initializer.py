from __future__ import annotations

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
