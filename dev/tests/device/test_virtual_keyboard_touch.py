"""가상 키보드 손가락 터치 시험(ISS-101).

합성 이벤트로는 손가락 터치의 순서(손을 뗄 때 포커스와 click이 오는 GestureTap)를 만들 수 없다. 그래서
헤드리스 브라우저의 터치 에뮬레이션에 DevTools 프로토콜로 입력을 보내 실제 터치처럼 처리하게 한다.
화면은 대화 화면처럼 입력창이 맨 아래에 있다(virtual_keyboard_touch_page.html).

실제 시간으로 돈다. 결과는 고정 시간 대신 조건이 맞을 때까지(최대 3초) 기다려 확인한다. 브라우저나
websocket-client(dev/requirements.txt)가 없으면 건너뛴다. DevTools 터치 에뮬레이션은 Pi의 실제 터치 인식과
같지 않으므로(길게 누르기 기준 시간 등) 실물 확인은 따로 한다(ISS-102).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("websocket")

from .browser_tools import BROWSER_ENV, CdpPage, find_browser  # noqa: E402

PAGE = Path(__file__).resolve().parent / "js" / "virtual_keyboard_touch_page.html"
OPEN = "OndeviceKeyboard.instance.isOpen && document.activeElement.id === 'q'"
CLOSED = "!OndeviceKeyboard.instance.isOpen"


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    browser = find_browser()
    if browser is None:
        pytest.skip(f"헤드리스 시험에 쓸 Chromium 계열 브라우저가 없습니다({BROWSER_ENV}로 지정)")
    with CdpPage(browser, tmp_path_factory.mktemp("touch-profile")) as cdp:
        cdp.goto(PAGE)
        cdp.emulate_touch()
        yield cdp


@pytest.fixture(autouse=True)
def fresh(page):
    page.js("RESET()")
    page.emulate_touch()  # Input.dispatchTouchEvent(두 손가락 시험)를 쓰면 마우스→터치 바꾸기가 꺼진다
    time.sleep(0.2)


def state(page) -> dict:
    return page.js("STATE()")


def key(value: str) -> str:
    # CSS 선택자에는 \uXXXX 표기가 없으므로 글자를 그대로 넣는다(JS 문자열로 옮길 때 center()가 다시 감싼다)
    return f".vk-key[data-value={json.dumps(value, ensure_ascii=False)}]"


def value_is(text: str) -> str:
    return f"document.getElementById('q').value === {json.dumps(text, ensure_ascii=False)}"


def wait_open_settled(page) -> None:
    # 부하가 걸리면(시험을 동시에 여러 개 돌릴 때) 3초 안에 안 열린 적이 있다(ISS-214). 실패할 때만 오래 기다린다
    assert page.wait_for(OPEN, timeout=10.0), f"키보드가 열리지 않았다: {state(page)}"
    # 키 좌표를 읽기 전에 올라오는 전환(0.22초)이 끝나기를 기다린다
    assert page.wait_for("OndeviceKeyboard.instance.panel.getBoundingClientRect().height >= 260")


def open_by_touch(page) -> None:
    page.touch(*page.center("#q"))
    wait_open_settled(page)


def type_keys(page, chars: str, expected: str) -> None:
    for ch in chars:
        page.touch(*page.center(key(ch)))
        time.sleep(0.1)
    assert page.wait_for(value_is(expected)), state(page)


@pytest.mark.parametrize("hold", [0.03, 0.12, 0.3])
def test_touching_bottom_input_opens_and_focuses_without_typing(page, hold):
    # 누르는 순간 키보드를 열면 손을 뗄 때 그 자리에 올라온 키가 눌리고 포커스도 가지 않았다
    page.touch(*page.center("#q"), hold=hold)
    wait_open_settled(page)
    time.sleep(0.2)
    assert state(page) == {"open": True, "active": "q", "value": ""}


def test_first_long_press_on_input_opens_after_release(page):
    # 새로 연 페이지에서 입력창을 처음 길게 누르면 누르는 동안 포커스가 들어온다. 그때 열면 키보드가 손가락
    # 밑으로 올라와 열렸다가 바로 닫혔다
    page.goto(PAGE)
    assert page.js("navigator.maxTouchPoints") >= 1, "새 페이지에서 터치 에뮬레이션이 풀렸다"
    page.touch(*page.center("#q"), hold=0.8)
    wait_open_settled(page)
    time.sleep(0.3)
    assert state(page) == {"open": True, "active": "q", "value": ""}
    type_keys(page, "ㄱ", "ㄱ")


@pytest.mark.parametrize("gap", [0.08, 0.15, 0.25])
def test_double_tap_on_input_types_nothing(page, gap):
    # 두 번째 누르기가 이미 올라온 키 위에 떨어져 자모·띄어쓰기·배열 전환이 들어갔다
    x, y = page.center("#q")
    page.touch(x, y)
    time.sleep(gap)
    page.touch(x, y)
    wait_open_settled(page)
    time.sleep(0.3)
    assert state(page) == {"open": True, "active": "q", "value": ""}
    assert page.js("OndeviceKeyboard.instance.mode") == "ko", "두 번째 누르기가 배열을 바꿨다"


def test_fast_swipe_on_keyboard_does_not_leave_the_page(page):
    # 키보드 위를 빠르게 쓸면 브라우저가 '뒤로 가기'를 해서 화면을 벗어났다(키오스크에서는 앱을 벗어남)
    open_by_touch(page)
    gx, gy = page.center(key("ㄱ"))
    ax, ay = page.center(key("ㅏ"))
    page.touch(gx, gy, hold=0.02, move_to=(ax, ay))
    time.sleep(0.6)
    assert page.js("location.href").endswith("virtual_keyboard_touch_page.html")
    assert state(page)["value"] == "", "쓸기로 키가 입력됐다"


def test_keys_type_hangul_and_keep_focus(page):
    open_by_touch(page)
    type_keys(page, "ㄴㅐㅇㄱㅏㄱ", "냉각")
    assert state(page) == {"open": True, "active": "q", "value": "냉각"}


def test_two_fingers_overlapping_both_type(page):
    # 두 손가락으로 겹쳐 누르면(ㄱ 누름, ㅏ 누름, ㄱ 뗌, ㅏ 뗌) 하나만 기억해서 키가 빠졌다
    open_by_touch(page)
    gx, gy = page.center(key("ㄱ"))
    ax, ay = page.center(key("ㅏ"))
    page.touch_points("touchStart", [(1, gx, gy)])
    page.touch_points("touchStart", [(1, gx, gy), (2, ax, ay)])
    page.touch_points("touchEnd", [(1, gx, gy)])  # ㄱ을 먼저 뗀다
    page.touch_points("touchEnd", [(2, ax, ay)])  # 빈 목록으로 떼면 손가락이 남아 다음 시험의 스크롤이 두 손가락 동작이 된다
    assert page.wait_for(value_is("가")), state(page)


def test_long_press_types_the_key_and_blocks_browser_menu(page):
    # 길게 누르면 click 대신 contextmenu가 와서 키를 놓치고, 키오스크에 브라우저 메뉴가 뜰 수 있었다
    open_by_touch(page)
    page.touch(*page.center(key("ㅎ")), hold=0.9)
    assert page.wait_for(value_is("ㅎ")), state(page)
    menus = [entry for entry in page.js("window.LOG") if entry["type"] == "contextmenu"]
    assert all(entry["prevented"] for entry in menus), menus


def test_send_button_submits_then_keyboard_goes_down(page):
    open_by_touch(page)
    type_keys(page, "ㄱㅏ", "가")
    page.touch(*page.center("#send"))
    assert page.wait_for(CLOSED), state(page)
    assert {"type": "submit", "value": "가"} in page.js("window.LOG")


def test_tapping_disabled_button_still_closes(page):
    # 비활성 버튼에는 click이 오지 않는다. 손을 뗀 뒤 잠시 기다렸다가 내린다
    open_by_touch(page)
    page.touch(*page.center("#dis"))
    assert page.wait_for(CLOSED), state(page)


def test_tapping_blank_area_closes(page):
    open_by_touch(page)
    page.touch(*page.center("#title"))
    assert page.wait_for(CLOSED), state(page)


def test_scrolling_chat_keeps_keyboard_open(page):
    # 키보드를 띄운 채 앞 대화를 보려고 끌어서 스크롤하면 내려가지 않는다
    open_by_touch(page)
    x, y = page.center("#chat")
    page.touch(x, y - 60, hold=0.05, move_to=(x, y + 60))
    time.sleep(0.8)  # 내려가지 않는 것을 보려면 예비 닫기(0.3초)보다 넉넉히 기다려야 한다
    assert state(page)["open"] is True
