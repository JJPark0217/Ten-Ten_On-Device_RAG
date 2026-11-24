"""관리 화면의 사후 검증 표시 시험(P-18·P-20).

- 단말기 목록(GET /admin/api/devices)의 사후 검증 대기 건수: offline_records 중 QUEUED·RUNNING만 단말기별로 센다
  (DONE·FAILED는 빼고, 이력이 없는 단말기는 0).
- 단말기 관리 화면(devices.html)이 그 값을 '사후 검증 대기' 열에 보인다.
- 사후 검증 결과 화면(post_verifications.html)이 렌더되고 필요한 요소와 API 호출을 갖는다.
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.server.main import create_app


def _app(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                      data_root=tmp_path / "var")


@pytest.fixture
def admin(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/admin/api/setup-password", json={"new_password": "Admin1234"}).status_code == 204
        assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204
        yield app, client


def _insert(app, devices: dict[str, list[str]]) -> None:
    """devices: 단말기 ID → offline_records의 verify_status 목록."""
    conn = app.state.db_connection()
    try:
        for i, (device_id, statuses) in enumerate(devices.items()):
            conn.execute(
                "INSERT INTO devices(device_id, device_name, status, access_level, applied_level, reg_secret_hash, "
                "synced_db_version, registered_at) VALUES (?, ?, 'ACTIVE', 1, 1, 'h', 0, ?)",
                (device_id, f"단말기-{device_id}", f"2026-11-0{i + 1}T00:00:00+00:00"),
            )
            for j, status in enumerate(statuses):
                conn.execute(
                    "INSERT INTO offline_records(record_id, device_id, asked_at, question, risk_level, processing_mode, "
                    "answer_text, abstain_reason, evidence_json, answer_confidence, regenerations, db_version, "
                    "access_level_at_query, received_at, verify_status) "
                    "VALUES (?, ?, '2026-11-20T00:00:00+00:00', '질문', 'LOW', 'NORMAL', '답', NULL, '[]', 0.9, 0, 0, 1, "
                    "'2026-11-20T01:00:00+00:00', ?)",
                    (f"{device_id}-{j}", device_id, status),
                )
        conn.commit()
    finally:
        conn.close()


def test_pending_verification_count_counts_only_queued_and_running_per_device(admin):
    app, client = admin
    _insert(app, {
        "a": ["QUEUED", "RUNNING", "DONE", "FAILED", "QUEUED"],
        "b": ["DONE", "FAILED"],
        "c": [],
        "d": ["RUNNING"],
    })
    r = client.get("/admin/api/devices")
    assert r.status_code == 200
    counts = {x["device_id"]: x["pending_verification_count"] for x in r.json()["items"]}
    assert counts == {"a": 3, "b": 0, "c": 0, "d": 1}
    assert r.json()["total"] == 4      # LEFT JOIN으로 단말기 행이 늘거나 빠지지 않는다


def test_devices_page_shows_pending_verification_column(admin):
    _, client = admin
    page = client.get("/admin/devices")
    assert page.status_code == 200
    headers = re.findall(r"<th>(.*?)</th>", page.text)
    assert headers[6] == "사후 검증 대기"
    # 행을 만드는 스크립트가 일곱째 칸에 pending_verification_count를 숫자로 넣는다(없으면 0)
    row = re.search(r"return '<tr><td>'(.*?)</tr>';", page.text, flags=re.S).group(1)
    cells = row.split("</td><td>")
    assert len(cells) == 8 and "pending_verification_count" in cells[6]
    assert "Number(x.pending_verification_count||0)" in cells[6]


def test_post_verifications_page_renders_controls(admin):
    _, client = admin
    page = client.get("/admin/post-verifications")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    for element in ("pv-filter", "pv-device", "pv-from", "pv-to", "pv-search", "pv-rate", "pv-failed", "pv-pending",
                    "pv-counts", "pv-mismatch-rows", "pv-mismatch-limit", "message"):
        assert f'id="{element}"' in page.text, element
    assert 'type="date"' in page.text
    assert "/admin/api/post-verifications" in page.text and "/admin/api/devices" in page.text
    for key in ("device_id", "date_from", "date_to", "agreement_rate", "mismatches", "pending", "failed"):
        assert key in page.text, key
    for verdict in ("MATCH", "MISMATCH", "NEW_ANSWER", "BOTH_ABSTAINED", "SERVER_UNCONFIRMED"):
        assert verdict in page.text
    assert "시작 날짜가 끝 날짜보다 늦습니다" in page.text and "from&&to&&from>to" in page.text   # 날짜 역전 안내
    assert "mismatches_total" in page.text and "최근" in page.text and "textContent" in page.text
    assert "esc(x.question)" in page.text           # 받은 글은 이스케이프해서 넣는다(다른 관리 화면과 같은 방식)


def test_post_verifications_page_requires_login(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        r = client.get("/admin/post-verifications", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/admin/login"
