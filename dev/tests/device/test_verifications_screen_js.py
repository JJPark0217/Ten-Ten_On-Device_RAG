"""사후 검증 결과 화면 스크립트(verifications.js) 시험(SCR-D05, P-19).

실제 verifications.html·style.css·verifications.js로 만든 화면을 헤드리스 Chromium 계열 브라우저로 연다. 가짜 api가
돌려주는 목록은 실제 UiEndpoints가 가짜 수신함에서 만든 본문이다. 브라우저를 찾지 못하면 건너뛴다.
"""
from __future__ import annotations

import json

import pytest

from ondevice_rag.device.ui.ui_routes import STATIC_DIR, TEMPLATES_DIR
from ondevice_rag.ragcore.domain.enums import Verdict

from .browser_tools import BROWSER_ENV, find_browser, run_page
from .test_ui_verifications import FakeInbox, entry, make

jinja2 = pytest.importorskip("jinja2")

# 결과는 browser_tools.run_page가 읽는 <pre id="vk-test-result">에 남긴다
TEST_JS = r"""
(async function () {
  "use strict";
  const out = document.createElement("pre");
  out.id = "vk-test-result";
  out.textContent = "running";
  document.body.appendChild(out);
  const results = { cases: 0, failed: [] };
  const check = (ok, message) => { results.cases += 1; if (!ok) results.failed.push(message); };
  const eq = (a, b, m) => check(JSON.stringify(a) === JSON.stringify(b), m + " — got " + JSON.stringify(a) + ", want " + JSON.stringify(b));
  const root = document.getElementById("verify-app");
  const $ = (sel) => root.querySelector(sel);
  const $$ = (sel) => Array.from(root.querySelectorAll(sel));
  const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
  const slotOf = (card, name) => card.querySelector('[data-slot="' + name + '"]');
  const reply = (status, data) => ({ ok: status >= 200 && status < 300, status, data: data || {} });
  try {
    const acks = [];
    const api = {
      list: async () => reply(200, JSON.parse(JSON.stringify(window.LIST))),
      ack: async (id) => { acks.push(id); return id === "gone" ? reply(404, { code: "VERIFICATION_NOT_FOUND", message: "사후 검증 결과를 찾지 못했습니다." })
                                                            : reply(200, { record_id: id, acknowledged: true, changed: true, unread: 1 }); },
    };
    const screen = new OndeviceVerifications.VerificationScreen(root, { api });
    await screen.start();
    const cards = $$("#verify-list .vcard");
    eq(cards.map((c) => c.dataset.recordId), ["r1", "r2", "r3", "gone"], "목록 순서는 API 그대로");
    check(!visible($("#verify-status")), "목록이 있으면 상태 줄 숨김");
    eq($("#verify-unread").textContent, "확인할 결과 3건", "위쪽 건수");

    const c1 = cards[0];
    eq(slotOf(c1, "verdict").textContent, "불일치", "판정 문구");
    check(slotOf(c1, "verdict").classList.contains("bad"), "불일치 색");
    check(visible(slotOf(c1, "risk")), "고위험 표시");
    eq(slotOf(c1, "question").textContent, "<b>비상</b> 정지 절차는?", "질문은 글자 그대로(HTML로 해석하지 않음)");
    check(!c1.querySelector(".vq b"), "질문 속 태그가 요소가 되지 않는다");
    eq(slotOf(c1, "asked").textContent, "질문 11-24 08:05", "질문 시각");
    eq(slotOf(c1, "offline").textContent, "오프라인 답 [1]", "오프라인 답변");
    eq(slotOf(c1, "server").textContent, "서버 답 [1]", "서버 답변");
    eq(Array.from(slotOf(c1, "offline-sources").children).map((s) => s.textContent),
       ["[1] MEP-803A 운용교범 v2 p.34", "[2] 같은 문서 p.35"], "오프라인 출처");
    eq(Array.from(slotOf(c1, "server-sources").children).map((s) => s.textContent),
       ["[1] MEP-803A 운용교범 v3 p.40"], "서버 출처");
    const ack = slotOf(c1, "ack");
    check(visible(ack), "확인 버튼 보임");
    const box = ack.getBoundingClientRect();
    check(box.height >= 48 && box.width >= 48, "확인 버튼 48px 이상: " + box.width + "x" + box.height);
    check($("#verify-back").getBoundingClientRect().height >= 48, "돌아가기 48px 이상");
    check(document.documentElement.scrollWidth <= 600, "세로 600px 안에 들어간다");

    const c2 = cards[1];    // 숨김 + 오프라인 보류
    eq(slotOf(c2, "server").textContent, "권한 밖이거나 삭제된 근거라 서버 답변을 표시하지 않습니다", "숨김 안내");
    eq(slotOf(c2, "server-sources").children.length, 0, "숨김이면 서버 출처 없음");
    eq(slotOf(c2, "offline").textContent, "단말기는 답하지 않고 보류했습니다 · 답변 확신이 낮음", "보류 사유");

    const c3 = cards[2];    // MATCH: 알림 대상이 아니라 확인 버튼 없음
    check(!visible(slotOf(c3, "ack")), "일치는 확인 버튼 없음");
    check(!visible(slotOf(c3, "risk")), "고위험 아님");

    check(c1.classList.contains("unread"), "확인 전 카드는 unread");
    ack.click();
    await new Promise((r) => setTimeout(r, 20));
    eq(acks, ["r1"], "확인 요청");
    check(!c1.classList.contains("unread"), "확인 뒤 카드의 unread 표시를 뗀다");
    check(!visible(ack), "확인 뒤 버튼 숨김");
    eq(slotOf(c1, "ack-msg").textContent, "확인함", "확인함 표시");
    eq($("#verify-unread").textContent, "확인할 결과 1건", "건수 갱신");

    slotOf(cards[3], "ack").click();
    await new Promise((r) => setTimeout(r, 20));
    eq(slotOf(cards[3], "ack-msg").textContent, "사후 검증 결과를 찾지 못했습니다.", "실패 문구");
    check(visible(slotOf(cards[3], "ack")) && !slotOf(cards[3], "ack").disabled, "실패하면 다시 누를 수 있다");

    window.LIST = { items: [], unread: 0 };
    await screen.load();
    eq($("#verify-status").textContent, "아직 받은 사후 검증 결과가 없습니다.", "빈 목록");
    check(!visible($("#verify-unread")), "0건이면 건수 숨김");
    screen.render({ items: [], unread: 99 });
    eq($("#verify-unread").textContent, "확인할 결과 99건", "99건은 그대로");
    screen.render({ items: [], unread: 100 });
    eq($("#verify-unread").textContent, "확인할 결과 99+건", "100건부터 99+");

    screen.api = { list: async () => reply(503, { code: "VERIFICATIONS_UNAVAILABLE", message: "지금은 사후 검증 결과를 볼 수 없습니다." }) };
    await screen.load();
    eq($("#verify-status").textContent, "지금은 사후 검증 결과를 볼 수 없습니다.", "503 문구");
  } catch (e) {
    results.failed.push("threw " + ((e && e.stack) || e));
  }
  out.textContent = JSON.stringify(results);
})();
"""


def build_list() -> dict:
    inbox = FakeInbox([
        entry("r1", question="<b>비상</b> 정지 절차는?"),
        entry("r2", Verdict.NEW_ANSWER, withheld=True, offline_answer=None, offline_abstain_reason="LOW_CONFIDENCE",
              offline_sources=()),
        entry("r3", Verdict.MATCH, risk_level="LOW"),
        entry("gone", Verdict.SERVER_UNCONFIRMED, server_answer=None, server_sources=()),
    ])
    return make(verifications=inbox).get_verifications().body


@pytest.fixture(scope="module")
def browser() -> str:
    found = find_browser()
    if found is None:
        pytest.skip(f"헤드리스 시험에 쓸 Chromium 계열 브라우저가 없습니다({BROWSER_ENV}로 지정)")
    return found


def test_verifications_screen(browser, tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    page = env.get_template("verifications.html").render(
        url_for=lambda name, path: (STATIC_DIR / path.lstrip("/")).as_uri(), autostart=False)
    data = json.dumps(build_list(), ensure_ascii=False).replace("</", "<\\/")
    inject = f"<script>window.LIST = {data};</script><script>{TEST_JS}</script>"
    assert page.count("</body>") == 1
    page_file = tmp_path / "verifications_tests.html"
    page_file.write_text(page.replace("</body>", inject + "</body>"), encoding="utf-8")
    results = run_page(browser, page_file, tmp_path / "profile")
    assert results["failed"] == []
    assert results["cases"] >= 30
