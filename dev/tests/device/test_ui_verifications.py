"""사후 검증 결과 화면 API 시험(ui_routes, P-10·P-17·P-19, SCR-D05).

수신함(PostVerificationInbox)은 계약(unread_count·list_for_review·acknowledge, InboxEntry)만 따르는 가짜를 쓴다.
본체(UiEndpoints)는 FastAPI 없이 부르고, 라우터 연결과 화면(verifications.html)은 TestClient로 본다.
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.storage.verification_inbox_repository import InboxEntry
from ondevice_rag.device.ui import ui_routes as u
from ondevice_rag.device.ui.ui_routes import STATIC_DIR, TEMPLATES_DIR, UiEndpoints
from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
ASKED = datetime(2026, 11, 23, 23, 5, tzinfo=timezone.utc)        # 11-24 08:05 KST
VERIFIED = datetime(2026, 11, 24, 1, 30, tzinfo=timezone.utc)     # 11-24 10:30 KST

SRC_OFF = (SourceRef(1, "MEP-803A 운용교범", "2", 34, "비상 정지", "803-34"),
           SourceRef(2, "MEP-803A 운용교범", "2", 35, "비상 정지", "803-35"))
SRC_SRV = (SourceRef(1, "MEP-803A 운용교범", "3", 40, "", "803-40"),)


def entry(record_id="r1", verdict=Verdict.MISMATCH, **changes) -> InboxEntry:
    base = InboxEntry(
        record_id=record_id, verdict=verdict, notify=verdict in (Verdict.MISMATCH, Verdict.NEW_ANSWER,
                                                                 Verdict.SERVER_UNCONFIRMED),
        acknowledged=False, verified_at=VERIFIED, server_answer="서버 답 [1]", server_sources=SRC_SRV, withheld=False,
        question="비상 정지 절차는?", asked_at=ASKED, risk_level="HIGH", offline_answer="오프라인 답 [1]",
        offline_abstain_reason=None, offline_sources=SRC_OFF)
    return replace(base, **changes)


class FakeInbox:
    """PostVerificationInbox의 화면용 메서드 계약만 따른다."""

    def __init__(self, entries=()) -> None:
        self.entries = list(entries)
        self.acked: list[str] = []
        self.limits: list = []
        self.fail: str | None = None

    def unread_count(self) -> int:
        if self.fail == "unread":
            raise RuntimeError("db")
        return sum(1 for e in self.entries if e.notify and not e.acknowledged)

    def list_for_review(self, limit=None):
        if self.fail == "list":
            raise RuntimeError("db")
        self.limits.append(limit)
        return list(self.entries if limit is None else self.entries[:limit])

    def acknowledge(self, record_id: str) -> bool:
        if self.fail == "ack":
            raise RuntimeError("db")
        self.acked.append(record_id)
        for i, e in enumerate(self.entries):
            if e.record_id == record_id:
                if e.acknowledged:
                    return False
                self.entries[i] = replace(e, acknowledged=True)
                return True
        return False


class _Presenter:
    def snapshot(self):
        raise AssertionError("상태 묶음은 쓰지 않는다")


class _Worker:
    busy = False


def make(**kwargs) -> UiEndpoints:
    return UiEndpoints(worker=_Worker(), presenter=_Presenter(), connect=None, monitor=None, now=lambda: NOW, tz=KST,
                       **kwargs)


# ---------------------------------------------------------------- GET /ui/verifications

def test_list_items_have_comparison_texts():
    inbox = FakeInbox([entry()])
    r = make(verifications=inbox).get_verifications()
    assert r.status == 200
    assert r.body["unread"] == 1
    assert inbox.limits == [u.MAX_VERIFICATION_ITEMS]
    item = r.body["items"][0]
    assert item["record_id"] == "r1" and item["verdict"] == "MISMATCH" and item["verdict_text"] == "불일치"
    assert item["notify"] is True and item["acknowledged"] is False and item["high_risk"] is True
    assert item["question"] == "비상 정지 절차는?"
    assert item["asked_at_text"] == "11-24 08:05" and item["verified_at_text"] == "11-24 10:30"
    assert item["offline_answer"] == "오프라인 답 [1]" and item["offline_abstain_text"] is None
    assert [s["label"] for s in item["offline_sources"]] == ["[1] MEP-803A 운용교범 v2 p.34", "[2] 같은 문서 p.35"]
    assert item["server_answer"] == "서버 답 [1]" and item["server_note"] is None
    assert [s["label"] for s in item["server_sources"]] == ["[1] MEP-803A 운용교범 v3 p.40"]
    assert item["server_sources"][0]["sub"] == "p.40" and item["server_sources"][0]["text"] is None
    assert item["withheld"] is False and item["withheld_text"] is None


@pytest.mark.parametrize("verdict, text", [
    (Verdict.MATCH, "일치"), (Verdict.MISMATCH, "불일치"), (Verdict.NEW_ANSWER, "새 답변"),
    (Verdict.BOTH_ABSTAINED, "서버도 보류"), (Verdict.SERVER_UNCONFIRMED, "서버 미확인"),
])
def test_verdict_texts(verdict, text):
    item = make(verifications=FakeInbox()).verification_item(entry(verdict=verdict))
    assert item["verdict_text"] == text


def test_offline_abstain_shows_reason_text():
    item = make(verifications=FakeInbox()).verification_item(entry(
        verdict=Verdict.NEW_ANSWER, offline_answer=None, offline_abstain_reason="LOW_CONFIDENCE", offline_sources=()))
    assert item["offline_answer"] is None
    assert item["offline_abstain_text"] == "단말기는 답하지 않고 보류했습니다 · 답변 확신이 낮음"
    assert item["offline_sources"] == []
    unknown = make(verifications=FakeInbox()).verification_item(entry(offline_answer=None, offline_abstain_reason="???"))
    assert unknown["offline_abstain_text"] == "단말기는 답하지 않고 보류했습니다."


def test_withheld_hides_server_answer_and_sources():
    # 수신함이 값을 들고 있어도(시험용으로 넣음) 숨김이면 보내지 않는다
    item = make(verifications=FakeInbox()).verification_item(entry(withheld=True))
    assert item["withheld"] is True
    assert item["withheld_text"] == "권한 밖이거나 삭제된 근거라 서버 답변을 표시하지 않습니다"
    assert item["server_answer"] is None and item["server_sources"] == [] and item["server_note"] is None


@pytest.mark.parametrize("verdict, note", [
    (Verdict.BOTH_ABSTAINED, u.SERVER_ABSTAINED_TEXT[Verdict.BOTH_ABSTAINED]),
    (Verdict.SERVER_UNCONFIRMED, u.SERVER_ABSTAINED_TEXT[Verdict.SERVER_UNCONFIRMED]),
])
def test_server_abstained_note(verdict, note):
    item = make(verifications=FakeInbox()).verification_item(entry(verdict=verdict, server_answer=None,
                                                                   server_sources=()))
    assert item["server_answer"] is None and item["server_note"] == note and item["withheld"] is False


def test_naive_times_are_read_as_utc_and_low_risk():
    item = make(verifications=FakeInbox()).verification_item(entry(
        asked_at=ASKED.replace(tzinfo=None), verified_at=VERIFIED.replace(tzinfo=None), risk_level=None))
    assert item["asked_at_text"] == "11-24 08:05" and item["verified_at_text"] == "11-24 10:30"
    assert item["high_risk"] is False


def test_list_keeps_inbox_order_and_skips_broken_item(caplog):
    broken = entry("bad", verdict="NOPE")      # 판정 값이 깨진 항목은 문구로 바꾸지 못해 뺀다
    inbox = FakeInbox([entry("a"), broken, entry("b", Verdict.MATCH)])
    with caplog.at_level(logging.WARNING):
        r = make(verifications=inbox).get_verifications()
    assert [i["record_id"] for i in r.body["items"]] == ["a", "b"]
    assert "보이지 못했습니다" in caplog.text


def test_list_empty_and_failures():
    assert make(verifications=FakeInbox()).get_verifications().body == {"items": [], "unread": 0}
    inbox = FakeInbox([entry()])
    inbox.fail = "list"
    r = make(verifications=inbox).get_verifications()
    assert r.status == 500 and set(r.body) == {"code", "message"}
    inbox.fail = "unread"          # 건수를 읽지 못해도 목록은 보낸다
    r = make(verifications=inbox).get_verifications()
    assert r.status == 200 and r.body["unread"] is None and len(r.body["items"]) == 1


def test_unavailable_without_inbox():
    ep = make()
    for r in (ep.get_verifications(), ep.ack_verification("r1")):
        assert r.status == 503
        assert r.body == {"code": "VERIFICATIONS_UNAVAILABLE", "message": u.VERIFICATIONS_UNAVAILABLE}


# ---------------------------------------------------------------- POST /ui/verifications/{record_id}/ack

def test_ack_changes_and_updates_unread():
    inbox = FakeInbox([entry("r1"), entry("r2", Verdict.NEW_ANSWER)])
    ep = make(verifications=inbox)
    r = ep.ack_verification("r1")
    assert r.status == 200
    assert r.body == {"record_id": "r1", "acknowledged": True, "changed": True, "unread": 1}
    again = ep.ack_verification("r1")       # 이미 확인함: 200, changed False
    assert again.status == 200 and again.body["acknowledged"] is True and again.body["changed"] is False
    assert again.body["unread"] == 1


def test_ack_unknown_record_is_404():
    r = make(verifications=FakeInbox([entry("r1")])).ack_verification("nope")
    assert r.status == 404
    assert r.body == {"code": "VERIFICATION_NOT_FOUND", "message": "사후 검증 결과를 찾지 못했습니다."}


def test_ack_failure_is_500():
    inbox = FakeInbox([entry("r1")])
    inbox.fail = "ack"
    r = make(verifications=inbox).ack_verification("r1")
    assert r.status == 500 and set(r.body) == {"code", "message"}


# ---------------------------------------------------------------- 알림 건수의 우선순위

def test_unread_prefers_verifications_over_unread_count():
    inbox = FakeInbox([entry("r1"), entry("r2")])
    ep = make(verifications=inbox, unread_count=lambda: 99)
    assert ep._unread() == 2
    assert make(unread_count=lambda: 5)._unread() == 5           # 수신함이 없으면 예전 인자를 쓴다
    assert make()._unread() is None


def test_list_asks_inbox_for_at_most_200():
    inbox = FakeInbox([entry("r1")])
    make(verifications=inbox).get_verifications()
    assert u.MAX_VERIFICATION_ITEMS == 200 and inbox.limits == [200]


@pytest.mark.parametrize("bad", [True, -1, "3", 2.0])
def test_unread_rejects_non_count_values(bad):
    assert make(unread_count=lambda: bad)._unread() is None
    assert make(unread_count=lambda: 0)._unread() == 0


# ---------------------------------------------------------------- 라우터 연결과 화면

@pytest.fixture
def client_and_inbox():
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    inbox = FakeInbox([entry("r1"), entry("r2", Verdict.MATCH)])
    app = FastAPI()
    u.mount_ui(app, make(verifications=inbox))
    with TestClient(app) as client:
        yield client, inbox


def test_router_list_and_ack(client_and_inbox):
    client, inbox = client_and_inbox
    r = client.get("/ui/verifications")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert [i["record_id"] for i in r.json()["items"]] == ["r1", "r2"] and r.json()["unread"] == 1
    ack = client.post("/ui/verifications/r1/ack")
    assert ack.status_code == 200 and ack.json()["unread"] == 0
    assert client.post("/ui/verifications/none/ack").status_code == 404
    assert inbox.acked[:2] == ["r1", "none"]


def test_router_routes_in_openapi(client_and_inbox):
    client, _ = client_and_inbox
    paths = client.app.openapi()["paths"]
    routes = {(m.upper(), p) for p, item in paths.items() for m in item}
    assert {("GET", "/ui/verifications"), ("POST", "/ui/verifications/{record_id}/ack")} <= routes
    ui_routes = {r for r in routes if r[1].startswith("/ui/")}
    assert len(ui_routes) == 8      # 8.4절 단말기 화면 API 8개


def test_verifications_page_renders(client_and_inbox):
    client, _ = client_and_inbox
    page = client.get("/verifications")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    for element in ('id="verify-app"', 'id="verify-list"', 'id="verify-status"', 'id="verify-unread"',
                    'id="verify-back"', 'id="tpl-verify-item"', 'data-slot="ack"', 'data-slot="offline"',
                    'data-slot="server"', 'data-slot="offline-sources"', 'data-slot="server-sources"',
                    'data-autostart="1"'):
        assert element in page.text, element
    assert "/static/verifications.js" in page.text and "/static/style.css" in page.text
    assert client.get("/static/verifications.js").status_code == 200


def test_template_renders_without_router():
    jinja2 = pytest.importorskip("jinja2")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    html = env.get_template("verifications.html").render(url_for=lambda name, path: f"/static{path}",
                                                         autostart=False)
    assert 'data-autostart="0"' in html and html.count('id="tpl-verify-item"') == 1


def test_screen_script_uses_text_content_only():
    # 받은 문자열을 HTML로 해석하지 않는다(XSS 방지, chat.js와 같은 규칙)
    js = (STATIC_DIR / "verifications.js").read_text(encoding="utf-8")
    assert not re.search(r"\.innerHTML\s*=|insertAdjacentHTML|outerHTML\s*=", js)
    # 종 버튼은 페이지를 옮기지 않고 대화 화면 안의 패널을 연다(대화 기록이 남게, 6.7절)
    chat = (STATIC_DIR / "chat.js").read_text(encoding="utf-8")
    assert "OndeviceVerifications" in chat and "location.assign" not in chat
    # 대화 화면 스크립트도 같은 규칙이다(답변 말풍선의 검증 문구 등)
    assert not re.search(r"\.innerHTML\s*=|insertAdjacentHTML|outerHTML\s*=", chat)


def test_main_page_panel_shares_list_fragment():
    jinja2 = pytest.importorskip("jinja2")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    html = env.get_template("main.html").render(url_for=lambda name, path: f"/static{path}", autostart=False)
    assert html.count('id="verify-panel"') == 1 and html.count('id="tpl-verify-item"') == 1
    # verifications.js가 chat.js보다 먼저 읽혀야 ChatScreen이 패널을 만든다
    assert html.index("/static/verifications.js") < html.index("/static/chat.js")
    assert 'id="verify-app"' not in html          # 독립 화면의 자동 시작이 대화 화면에서 돌지 않게


# ---------------------------------------------------------------- 오래된 미확인 알림이 목록에서 밀리지 않는다 (결함 S1)

def test_old_unread_alert_stays_listed_and_can_be_acked(connect):
    from ondevice_rag.device.storage.verification_inbox_repository import VerificationInboxRepository
    from ondevice_rag.device.sync.post_verification_inbox import PostVerificationInbox

    from .post_verification_helpers import history, put_history, verdict

    count = u.MAX_VERIFICATION_ITEMS + 5
    repo = VerificationInboxRepository()
    with connect() as conn:
        put_history(conn, history("old_alert", minutes=0),
                    *(history(f"m{i:03d}", minutes=i + 1) for i in range(count)))
        repo.save(conn, verdict("old_alert", Verdict.NEW_ANSWER))
        for i in range(count):
            repo.save(conn, verdict(f"m{i:03d}", Verdict.MATCH))
    ep = make(verifications=PostVerificationInbox(connect, None))
    r = ep.get_verifications()
    ids = [item["record_id"] for item in r.body["items"]]
    assert r.body["unread"] == 1 and "old_alert" in ids and len(ids) == u.MAX_VERIFICATION_ITEMS
    assert ep.ack_verification("old_alert").body["unread"] == 0
    r = ep.get_verifications()
    assert r.body["unread"] == 0 and sum(1 for i in r.body["items"] if i["notify"] and not i["acknowledged"]) == 0


def test_all_unread_alerts_listed_even_beyond_limit(connect):
    from ondevice_rag.device.storage.verification_inbox_repository import VerificationInboxRepository
    from ondevice_rag.device.sync.post_verification_inbox import PostVerificationInbox

    from .post_verification_helpers import history, put_history, verdict

    count = u.MAX_VERIFICATION_ITEMS + 3
    repo = VerificationInboxRepository()
    with connect() as conn:
        put_history(conn, *(history(f"a{i:03d}", minutes=i) for i in range(count)))
        for i in range(count):
            repo.save(conn, verdict(f"a{i:03d}", Verdict.SERVER_UNCONFIRMED, answer=None))
    r = make(verifications=PostVerificationInbox(connect, None)).get_verifications()
    assert r.body["unread"] == count and len(r.body["items"]) == count
