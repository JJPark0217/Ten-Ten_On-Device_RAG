"""대화 화면 템플릿 시험(SCR-D01~D04, I-36~I-40·I-43).

main.html이 공통 틀(base.html)을 쓰고, 말풍선 템플릿 셋(loading·answer·abstain)을 <template>으로 넣으며, chat.js가 찾는
요소가 모두 있는지 본다. 화면 동작은 test_chat_screen_js.py(헤드리스 브라우저)가 본다.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from ondevice_rag.device.ui.ui_routes import MAX_QUESTION_CHARS, STATIC_DIR, TEMPLATES_DIR

jinja2 = pytest.importorskip("jinja2")

# chat.js가 #chat-app 안에서 찾는 요소(ChatScreen 생성자)
REQUIRED_IDS = (
    "chat-app", "mode-chip", "res-chip", "meta", "btn-bell", "btn-sync", "btn-lock", "btn-new", "sync-prog",
    "stale-banner", "link-banner", "chat", "chat-log", "sync-toast", "device-notice", "ask-form", "ask-input", "ask-send",
    "source-sheet", "sheet-title", "sheet-sub", "sheet-text", "sheet-close", "dialog", "dialog-title",
    "dialog-text", "dialog-acts", "tpl-loading", "tpl-answer", "tpl-abstain",
    # 사후 검증 패널(SCR-D05). 목록 조각은 verifications.js가 채운다
    "verify-panel", "verify-close", "verify-unread", "verify-status", "verify-list", "tpl-verify-item",
)
# 화면 안에 둔 아이콘. 쓰는 곳(템플릿·chat.js)의 #ic-… 가 모두 정의돼 있어야 한다
ICON_USE = re.compile(r'#(ic-[a-z]+)')


def render(**context) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    return env.get_template("main.html").render(url_for=lambda name, path: f"/{name}{path}", **context)


def test_main_extends_base_and_loads_chat_script():
    page = render()
    assert page.lstrip().lower().startswith("<!doctype html>")
    assert "<title>대화 · On-Device RAG</title>" in page
    assert page.index('href="/static/style.css"') < page.index("</head>")
    app = page.index('id="chat-app"')
    script = page.index('<script src="/static/chat.js"></script>')
    assert app < script < page.index("</body>")


def test_main_has_every_element_chat_js_uses():
    page = render()
    for element_id in REQUIRED_IDS:
        assert page.count(f'id="{element_id}"') == 1, element_id


def test_bubble_templates_are_included_once():
    page = render()
    for template_id, role in (("tpl-loading", "loading"), ("tpl-answer", "answer"), ("tpl-abstain", "abstain")):
        start = page.index(f'<template id="{template_id}">')
        end = page.index("</template>", start)
        body = page[start:end]
        assert body.count('data-role="') == 1 and f'data-role="{role}"' in body, template_id
    assert page.count("<template") == 4      # 말풍선 셋 + 사후 검증 카드(tpl-verify-item)


def test_bubble_templates_have_slots_chat_js_fills():
    page = render()
    for name in ("notice", "notice-text", "label", "steps", "cancel-text",                      # SCR-D02
                 "place", "meta", "text", "sources", "offline-note", "stale", "stale-text",       # SCR-D03
                 "warn-icon", "message", "detail", "next", "candidates", "values"):               # SCR-D04
        assert f'data-slot="{name}"' in page, name
    assert 'data-action="cancel"' in page


def test_slots_toggled_with_hidden_are_html_elements():
    # SVG 요소에는 hidden 속성(IDL)이 없어 chat.js의 .hidden = false가 듣지 않는다. hidden을 붙인 칸은 HTML 요소여야 한다
    page = render()
    assert not re.search(r"<svg\b[^>]*\shidden\b", page)        # aria-hidden은 상관없다
    assert 'data-slot="warn-icon" hidden' in page                # 경고 아이콘은 span으로 감쌌다


def test_loading_steps_match_api_step_names():
    from ondevice_rag.device.ui.ui_routes import STEP_NAMES

    page = render()
    start = page.index('data-slot="steps"')
    steps = re.findall(r"<span>([^<]+)</span>", page[start:page.index("</div>", start)])
    assert tuple(steps) == STEP_NAMES


def test_autostart_flag():
    assert 'data-autostart="1"' in render()
    assert 'data-autostart="1"' in render(autostart=True)
    assert 'data-autostart="0"' in render(autostart=False)


def test_input_limit_matches_api_limit():
    assert f'maxlength="{MAX_QUESTION_CHARS}"' in render()


def test_jinja_comments_are_not_rendered():
    page = render()
    for marker in ("I-36", "I-37", "I-38", "I-39", "chat.js가 복사해"):
        assert marker not in page


def test_every_icon_used_is_defined():
    page = render()
    script = (STATIC_DIR / "chat.js").read_text(encoding="utf-8")
    defined = set(re.findall(r'<symbol id="(ic-[a-z]+)"', page))
    used = set(ICON_USE.findall(page)) | set(re.findall(r'"(ic-[a-z]+)"', script))
    assert used and used <= defined, used - defined


def test_static_files_exist():
    for name in ("style.css", "chat.js"):
        assert (STATIC_DIR / name).stat().st_size > 0


def test_style_keeps_touch_targets_at_least_48px():
    # I-40: 버튼·입력창 크기를 정하는 CSS 값이 48px 아래로 내려가지 않았는지(실제 렌더링 크기는 브라우저 시험이 잰다)
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    for selector in (".ib", ".src", ".btn", ".field", ".send"):
        rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
        assert rule, selector
        sizes = [int(v) for v in re.findall(r"(?:^|;|\s)(?:min-)?height:\s*(\d+)px", rule.group(1))]
        assert sizes and min(sizes) >= 48, (selector, sizes)
        # 폭: 고정 폭이거나, 글자 수에 따라 줄어드는 버튼(장비 후보 'A' 같은 한 글자)은 최소 폭을 둔다
        widths = [int(v) for v in re.findall(r"(?:^|;|\s)(?:min-)?width:\s*(\d+)px", rule.group(1))]
        if selector != ".field":                  # 입력창은 flex: 1로 남은 폭을 다 쓴다
            assert widths and min(widths) >= 48, (selector, widths)


def test_templates_dir_is_package_dir():
    assert TEMPLATES_DIR == Path(__file__).resolve().parents[3] / "ondevice_rag" / "device" / "ui" / "templates"
