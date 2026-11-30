"""단말기 목록의 토큰 수령 표시 시험(I-34).

- GET /admin/api/devices가 credential_pickup_pending과 credential_pickup_unconfirmed를 준다.
- unconfirmed: ACTIVE이고 토큰을 내줬는데(credential_pickup_pending=0) heartbeat 기록(last_seen_at)이 없다.
- 화면(devices.html)은 ACTIVE 행에만 '토큰 수령 확인 안 됨'·'토큰 수령 대기'를 덧붙인다.
- 알려진 한계: 토큰 재설정 뒤에는 last_seen_at이 남아(ISS-154 ①) 새 토큰 응답이 유실돼도 표시되지 않는다.
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.server.main import create_app


@pytest.fixture
def admin(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    app = create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                     data_root=tmp_path / "var")
    with TestClient(app) as client:
        assert client.post("/admin/api/setup-password", json={"new_password": "Admin1234"}).status_code == 204
        assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204
        yield app, client


# device_id: (status, credential_pickup_pending, device_token_hash, last_seen_at)
_DEVICES = {
    "handed-out-never-seen": ("ACTIVE", 0, "t", None),
    "seen": ("ACTIVE", 0, "t", "2026-11-20T00:00:00+00:00"),
    "waiting-pickup": ("ACTIVE", 1, None, None),
    "reset-after-seen": ("ACTIVE", 1, None, "2026-11-20T00:00:00+00:00"),
    "suspended-never-seen": ("SUSPENDED", 0, "t", None),
    "pending-approval": ("PENDING", 0, None, None),
}


def _insert(app) -> None:
    conn = app.state.db_connection()
    try:
        for i, (device_id, (status, pickup, token, seen)) in enumerate(_DEVICES.items()):
            conn.execute(
                "INSERT INTO devices(device_id, device_name, status, access_level, reg_secret_hash, device_token_hash, "
                "credential_pickup_pending, last_seen_at, registered_at) VALUES (?, ?, ?, ?, 'h', ?, ?, ?, ?)",
                (device_id, device_id, status, None if status == "PENDING" else 1, token, pickup, seen,
                 f"2026-11-0{i + 1}T00:00:00+00:00"),
            )
        conn.commit()
    finally:
        conn.close()


def test_device_list_reports_pickup_pending_and_unconfirmed(admin):
    app, client = admin
    _insert(app)
    r = client.get("/admin/api/devices")
    assert r.status_code == 200
    got = {x["device_id"]: (x["credential_pickup_pending"], x["credential_pickup_unconfirmed"])
           for x in r.json()["items"]}
    assert got == {
        "handed-out-never-seen": (False, True),
        "seen": (False, False),
        "waiting-pickup": (True, False),
        "reset-after-seen": (True, False),
        "suspended-never-seen": (False, False),
        "pending-approval": (False, False),
    }


def test_devices_page_marks_only_active_rows():
    from pathlib import Path

    import ondevice_rag.server as server_pkg

    page = (Path(server_pkg.__file__).parent / "templates" / "devices.html").read_text(encoding="utf-8")
    note = re.search(r"const credentialNote=(.*?);\n", page).group(1)
    assert note.startswith('x.status!=="ACTIVE"?"":')
    assert 'x.credential_pickup_unconfirmed?" (토큰 수령 확인 안 됨)"' in note
    assert 'x.credential_pickup_pending?" (토큰 수령 대기)"' in note
    # 상태 칸에 덧붙인다
    assert "esc(x.status)+credentialNote+" in page
