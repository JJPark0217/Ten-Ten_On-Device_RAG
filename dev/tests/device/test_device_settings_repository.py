"""DeviceSettingsRepository(D-37) 테스트. 실제 schema.sql을 적용한 메모리 DB로 확인한다."""
from __future__ import annotations

import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository, parse_bool


@pytest.fixture
def repo() -> DeviceSettingsRepository:
    return DeviceSettingsRepository()


def test_없는_key는_None(conn, repo):
    assert repo.get(conn, "db_version") is None
    assert repo.get_int(conn, "db_version") is None
    assert repo.get_bool(conn, "offline_locked") is None


def test_쓴_값을_읽는다(conn, repo):
    repo.set(conn, "active_collection", "chunks_3_20261108")
    assert repo.get(conn, "active_collection") == "chunks_3_20261108"


def test_이미_있는_key는_값을_바꾼다(conn, repo):
    repo.set(conn, "device_status", "PENDING")
    repo.set(conn, "device_status", "ACTIVE")
    assert repo.get(conn, "device_status") == "ACTIVE"
    assert conn.execute("SELECT COUNT(*) FROM device_settings").fetchone()[0] == 1


def test_정수는_문자열로_저장되고_get_int로_되돌아온다(conn, repo):
    repo.set(conn, "db_version", 12)
    assert repo.get(conn, "db_version") == "12"
    assert repo.get_int(conn, "db_version") == 12


def test_bool은_1과_0으로_저장된다(conn, repo):
    repo.set(conn, "offline_locked", True)
    assert repo.get(conn, "offline_locked") == "1"
    assert repo.get_bool(conn, "offline_locked") is True
    repo.set(conn, "offline_locked", False)
    assert repo.get(conn, "offline_locked") == "0"
    assert repo.get_bool(conn, "offline_locked") is False


@pytest.mark.parametrize("text, expected", [("1", True), ("true", True), ("TRUE", True), ("0", False), ("false", False)])
def test_get_bool은_여러_표기를_받아들인다(conn, repo, text, expected):
    conn.execute("INSERT INTO device_settings VALUES ('offline_locked', ?)", (text,))
    assert repo.get_bool(conn, "offline_locked") is expected


def test_정수나_bool이_아닌_값은_조용히_넘기지_않고_오류(conn, repo):
    repo.set(conn, "db_version", "abc")
    with pytest.raises(ValueError):
        repo.get_int(conn, "db_version")
    with pytest.raises(ValueError):
        repo.get_bool(conn, "db_version")


def test_set_many와_get_many(conn, repo):
    repo.set_many(conn, {"db_version": 7, "applied_level": 2, "offline_locked": False})
    assert repo.get_many(conn, ["db_version", "applied_level", "없는key"]) == {"db_version": "7", "applied_level": "2"}
    assert repo.get_many(conn, []) == {}


def test_commit은_호출_쪽이_하므로_rollback하면_원상복구된다(conn, repo):
    repo.set(conn, "db_version", 1)
    conn.commit()
    repo.set_many(conn, {"db_version": 2, "applied_level": 3})
    conn.rollback()
    assert repo.get_int(conn, "db_version") == 1
    assert repo.get(conn, "applied_level") is None


@pytest.mark.parametrize("value", [None, 1.5, b"x", [1]])
def test_str_int_bool이_아닌_값은_저장하지_않고_TypeError(conn, repo, value):
    """None이 'None' 문자열로 저장돼 나중에 get_int에서 터지던 문제(실제 DB 조건 확인 이슈 4)."""
    with pytest.raises(TypeError):
        repo.set(conn, "applied_level", value)
    assert repo.get(conn, "applied_level") is None


def test_set_many도_잘못된_값이면_TypeError(conn, repo):
    with pytest.raises(TypeError):
        repo.set_many(conn, {"db_version": 1, "applied_level": None})


def test_set_if_absent는_없는_key만_쓰고_있는_key는_그대로_둔다(conn, repo):
    repo.set(conn, "device_id", "first")
    repo.set_if_absent(conn, {"device_id": "second", "reg_secret": "s", "registered": False})
    assert repo.get_many(conn, ["device_id", "reg_secret", "registered"]) == {
        "device_id": "first", "reg_secret": "s", "registered": "0",
    }


def test_set_if_absent도_잘못된_값이면_TypeError(conn, repo):
    with pytest.raises(TypeError):
        repo.set_if_absent(conn, {"device_token": None})


@pytest.mark.parametrize("text, expected", [("1", True), ("TRUE", True), ("0", False), ("False", False)])
def test_parse_bool은_get_bool과_같은_규칙(text, expected):
    assert parse_bool(text) is expected


@pytest.mark.parametrize("text", ["yes", "", " 1", "2"])
def test_parse_bool은_그_밖의_값을_거부한다(text):
    with pytest.raises(ValueError):
        parse_bool(text)
