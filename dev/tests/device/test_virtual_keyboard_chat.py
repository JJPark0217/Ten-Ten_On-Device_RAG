"""가상 키보드를 대화 화면에서 손가락으로 쓰는 시험(ISS-101·ISS-185·ISS-187).

실제 main.html(키보드가 붙은 base.html을 이어받는다)을 열고 가짜 api로 대화 화면(chat.js)을 띄운 뒤, DevTools 터치
에뮬레이션으로 입력창과 화면 키보드의 키를 눌러 본다. 대화 화면만의 시험은 test_chat_screen_js.py, 키보드만의 시험은
test_virtual_keyboard.py·test_virtual_keyboard_touch.py에 있다.

실제 시간으로 돈다(키보드가 0.22초 동안 올라오는 것과 ResizeObserver 알림을 그대로 쓴다). 결과는 조건이 맞을 때까지
기다려 확인하고, 키를 누르기 전에는 키보드가 다 올라오기를 기다린다. 브라우저나 websocket-client가 없으면 건너뛴다.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("websocket")
jinja2 = pytest.importorskip("jinja2")

from ondevice_rag.device.ui.ui_routes import STATIC_DIR, TEMPLATES_DIR  # noqa: E402

from .browser_tools import BROWSER_ENV, CdpPage, find_browser  # noqa: E402
from .test_chat_screen_js import build_fixtures  # noqa: E402

KB = "OndeviceKeyboard.instance"
OPEN = f"{KB}.isOpen && {KB}.panel.getBoundingClientRect().height >= 260"
CLOSED = f"!{KB}.isOpen && {KB}.panel.getBoundingClientRect().height === 0"
READY = "!document.getElementById('ask-input').disabled"

# 가짜 api: 질문마다 job id를 붙이고, ANSWERS에 넣은 답변을 돌려준다(없으면 기본 답변)
SETUP = """<script>
window.CALLS = [];
window.ANSWERS = [];
const reply = (s, d) => ({ ok: s >= 200 && s < 300, status: s, data: d || {} });
const clone = (v) => JSON.parse(JSON.stringify(v));
const api = {
  status: async () => reply(200, clone(window.FX.status_normal)),
  ask: async (q, e) => { window.CALLS.push(["ask", q, e]); return reply(202, { job_id: "j" + window.CALLS.length, question: q }); },
  job: async (id) => {
    const n = Number(id.slice(1)) - 1, j = clone(window.FX.job_server_answer);
    j.question = window.CALLS[n][1];
    if (window.ANSWERS[n]) j.result.answer = window.ANSWERS[n];
    return reply(200, j);
  },
  cancel: async () => reply(200, {}),
  lock: async (l) => reply(200, { offline_locked: l, message: "" }),
  sync: async () => reply(202, { accepted: true }),
};
window.SCREEN = new OndeviceChat.ChatScreen(document.getElementById("chat-app"), { api, statusPollMs: 100000, jobPollMs: 50 });
window.SCREEN.start();
</script>"""

# 대화 영역(#chat)과 마지막 답변 말풍선의 위치
GEOMETRY = """(() => {
  const c = document.getElementById('chat'), answers = c.querySelectorAll('[data-role=answer]');
  const last = answers.length ? answers[answers.length - 1].getBoundingClientRect() : null, r = c.getBoundingClientRect();
  return { gap: c.scrollHeight - c.scrollTop - c.clientHeight, scrollTop: c.scrollTop, chatTop: r.top, chatBottom: r.bottom,
           lastTop: last && last.top, lastBottom: last && last.bottom,
           formBottom: document.getElementById('ask-form').getBoundingClientRect().bottom,
           keyboardTop: document.querySelector('.vk-panel').getBoundingClientRect().top };
})()"""


@pytest.fixture(scope="module")
def chat_page(tmp_path_factory):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    page = env.get_template("main.html").render(
        url_for=lambda name, path: (STATIC_DIR / path.lstrip("/")).as_uri(), autostart=False)
    fixtures = json.dumps(build_fixtures(), ensure_ascii=False).replace("</", "<\\/")
    assert page.count("</body>") == 1
    work = tmp_path_factory.mktemp("vk-chat")
    page_file = work / "chat_with_keyboard.html"
    page_file.write_text(page.replace("</body>", f"<script>window.FX = {fixtures};</script>{SETUP}</body>"),
                         encoding="utf-8")
    return page_file


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    found = find_browser()
    if found is None:
        pytest.skip(f"헤드리스 시험에 쓸 Chromium 계열 브라우저가 없습니다({BROWSER_ENV}로 지정)")
    with CdpPage(found, tmp_path_factory.mktemp("vk-chat-profile")) as cdp:
        yield cdp


@pytest.fixture
def page(browser, chat_page):
    browser.goto(chat_page)  # 시험마다 새로 연다(대화 기록·키보드 상태를 남기지 않는다)
    browser.emulate_touch()
    assert browser.wait_for(f"{KB} && window.SCREEN && {READY}"), "대화 화면이 준비되지 않았다"
    return browser


def tap_input(page) -> None:
    assert page.wait_for(CLOSED), "키보드가 아직 내려가는 중이다"  # 내려가는 중에 누르면 위치가 바뀌어 엉뚱한 곳을 누른다
    page.touch(*page.center("#ask-input"))
    assert page.wait_for(OPEN), f"키보드가 다 올라오지 않았다: {page.js(f'{KB}.isOpen')}"


def tap_key(page, action: str, value: str | None = None) -> None:
    selector = f'.vk-panel [data-action="{action}"]'
    if value is not None:
        selector += f"[data-value={json.dumps(value, ensure_ascii=False)}]"
    assert page.js(f"!!document.querySelector({json.dumps(selector, ensure_ascii=False)})"), selector
    page.touch(*page.center(selector))


def type_jamo(page, text: str) -> None:
    for ch in text:
        tap_key(page, "space") if ch == " " else tap_key(page, "char", ch)


def calls(page) -> list:
    return page.js("window.CALLS")


def build_history(page, answers: list[str]) -> None:
    """키보드 없이(스크립트로) 질문을 보내 대화를 쌓는다. 마지막 답변까지 끝나면 돌아온다."""
    page.js(f"window.ANSWERS = {json.dumps(answers, ensure_ascii=False)}")
    for i in range(len(answers)):
        page.js(f"document.getElementById('ask-input').value = '질문 {i + 1}'; document.getElementById('ask-form').requestSubmit()")
        assert page.wait_for(f"{READY} && document.querySelectorAll('[data-role=answer]').length === {i + 1}", 5), \
            f"{i + 1}번째 답변이 오지 않았다"


def test_confirm_key_sends_typed_hangul(page):
    tap_input(page)
    geo = page.js(GEOMETRY)
    assert geo["formBottom"] <= geo["keyboardTop"] + 1, f"입력줄이 키보드에 가렸다: {geo}"
    type_jamo(page, "ㅂㅣㅅㅏㅇ ㅈㅓㅇㅈㅣ")
    # 터치는 응답을 기다리지 않고 보내므로(browser_tools.touch) 마지막 자모가 처리될 때까지 기다린다(ISS-214:
    # 부하가 걸리면 'ㅣ'를 넣기 전 값 '비상 정ㅈ'을 읽어 간헐 실패했다)
    assert page.wait_for("document.getElementById('ask-input').value === '비상 정지'"),         page.js("document.getElementById('ask-input').value")
    tap_key(page, "enter")
    assert page.wait_for("window.CALLS.length === 1"), "질문이 보내지지 않았다"
    assert calls(page) == [["ask", "비상 정지", None]]  # 조합 중이던 '지'까지 보낸다
    assert page.wait_for(CLOSED), "보낸 뒤 키보드가 닫히지 않았다"


def test_send_button_sends_composing_syllable(page):
    tap_input(page)
    type_jamo(page, "ㄷㅏㅂ")
    page.touch(*page.center("#ask-send"))
    assert page.wait_for("window.CALLS.length === 1"), "질문이 보내지지 않았다"
    assert calls(page) == [["ask", "답", None]]
    assert page.wait_for(CLOSED), "보내기 버튼 뒤 키보드가 닫히지 않았다"


@pytest.mark.parametrize("last_answer", [
    "1. 연료 필터를 점검한다 [1]\n2. 공기 필터 막힘을 확인한다 [1]",
    "1. 연료 필터를 점검한다 [1]\n2. 공기 필터 막힘을 확인한다 [1]\n3. 배기관이 막혔는지 본다 [2]\n4. 정비 담당에게 알린다 [2]",
], ids=["2줄", "4줄"])
def test_keyboard_keeps_latest_answer_visible(page, last_answer):
    # ISS-187: 맨 아래를 보던 중에 키보드가 올라오면 마지막 답변이 키보드 뒤로 숨던 문제
    build_history(page, ["1. 앞 답변 [1]\n2. 앞 답변 [2]"] * 4 + [last_answer])
    before = page.js(GEOMETRY)
    assert before["gap"] <= 1, f"처음부터 맨 아래가 아니다: {before}"
    tap_input(page)
    assert page.wait_for(f"(() => {{ const c = document.getElementById('chat'); return c.scrollHeight - c.scrollTop - c.clientHeight <= 1; }})()"), \
        f"키보드가 올라온 뒤 맨 아래가 아니다: {page.js(GEOMETRY)}"
    after = page.js(GEOMETRY)
    assert after["chatBottom"] < before["chatBottom"] - 250, f"대화 영역이 줄지 않았다: {before} → {after}"
    assert after["lastTop"] >= after["chatTop"] and after["lastBottom"] <= after["chatBottom"] + 1, \
        f"마지막 답변이 다 보이지 않는다: {after}"


def test_keyboard_keeps_older_messages_in_place(page):
    # 위로 올려 예전 대화를 읽던 중이면 키보드가 올라와도 그 자리를 둔다
    build_history(page, ["1. 앞 답변 [1]\n2. 앞 답변 [2]"] * 5)
    page.js("document.getElementById('chat').scrollTop = 0")
    assert page.wait_for("document.getElementById('chat').scrollTop === 0")
    tap_input(page)
    assert page.js(GEOMETRY)["scrollTop"] == 0
