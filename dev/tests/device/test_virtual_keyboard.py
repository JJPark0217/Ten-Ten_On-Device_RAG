"""단말기 가상 키보드 시험(ISS-101).

키보드는 JavaScript(hangul.js·keyboard.js)라서, 헤드리스 Chromium 계열 브라우저로 dev/tests/device/js/의
시험 페이지를 열어 결과(JSON)를 읽는다(browser_tools.py). 브라우저를 찾지 못하면 건너뛴다.
손가락 터치 순서는 test_virtual_keyboard_touch.py가 본다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from .browser_tools import BROWSER_ENV, find_browser, run_page

ROOT = Path(__file__).resolve().parents[3]
JS_DIR = ROOT / "dev" / "tests" / "device" / "js"
TEMPLATES = ROOT / "ondevice_rag" / "device" / "ui" / "templates"
STATIC = ROOT / "ondevice_rag" / "device" / "ui" / "static"


@pytest.fixture(scope="module")
def browser() -> str:
    found = find_browser()
    if found is None:
        pytest.skip(f"헤드리스 시험에 쓸 Chromium 계열 브라우저가 없습니다({BROWSER_ENV}로 지정)")
    return found


@pytest.fixture(scope="module")
def js_results(browser, tmp_path_factory) -> dict:
    return run_page(browser, JS_DIR / "virtual_keyboard_tests.html", tmp_path_factory.mktemp("profile-main"))


def test_keyboard_js_cases_all_pass(js_results):
    assert js_results["failed"] == []


def test_keyboard_js_ran_every_section(js_results):
    # 시험 묶음이 통째로 빠지거나 중간에 멈추면 잡는다. 11-11 기준 조합 87개(사례 66 + 겹받침 11 + 겹모음 7 + 3),
    # 편집 77개(사례 66 + 11), 화면 56개. 시험을 더하면 이 값도 올린다
    sections = js_results["sections"]
    assert sections.get("compose", 0) >= 87
    assert sections.get("composer", 0) >= 77
    assert sections.get("dom", 0) >= 56


def _render_with_base(template: str, url_for, extra_dir: Path | None = None) -> str:
    jinja2 = pytest.importorskip("jinja2")
    dirs = [str(extra_dir)] if extra_dir else []
    env = jinja2.Environment(loader=jinja2.FileSystemLoader([*dirs, str(TEMPLATES)]), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    return env.get_template(template).render(url_for=url_for)


def test_keyboard_is_ready_for_page_scripts_in_base_layout(browser, tmp_path):
    # 실제 base.html로 만든 화면에서, 키보드가 스크립트를 읽자마자 만들어져 {% block scripts %}에서 쓸 수 있고,
    # 화면 내용이 .vk-page 안에 있으며, 나중에 body에 붙는 요소도 키보드 위에 놓인다
    page = _render_with_base("virtual_keyboard_sync_init.html",
                             url_for=lambda name, path: (STATIC / path.lstrip("/")).as_uri(), extra_dir=JS_DIR)
    page_file = tmp_path / "sync_init.html"
    page_file.write_text(page, encoding="utf-8")
    result = run_page(browser, page_file, tmp_path / "profile-sync")
    assert result == {"instanceDuringParse": True, "panelInBody": True, "wrappedOnce": True,
                      "contentInPage": True, "lateAbovePanel": True}


def test_base_template_loads_keyboard_on_every_screen():
    jinja2 = pytest.importorskip("jinja2")
    env = jinja2.Environment(
        loader=jinja2.ChoiceLoader([
            jinja2.DictLoader({"child.html": (
                '{% extends "base.html" %}'
                '{% block head %}<meta name="screen-head">{% endblock %}'
                '{% block content %}<main id="screen"></main>{% endblock %}'
                '{% block scripts %}<script src="/static/screen.js"></script>{% endblock %}')}),
            jinja2.FileSystemLoader(str(TEMPLATES)),
        ]),
        autoescape=True, undefined=jinja2.StrictUndefined)
    page = env.get_template("child.html").render(url_for=lambda name, path: f"/{name}{path}")
    assert page.lstrip().lower().startswith("<!doctype html>")
    assert '<html lang="ko" class="vk-host">' in page  # 스크립트가 실패해도 스크롤되게
    assert '<body class="vk-host">' in page
    # 머리: 화면이 키보드 CSS를 덮어쓸 수 있게 keyboard.css는 head 블록보다 앞
    assert (page.index("/static/style.css") < page.index("/static/keyboard.css")
            < page.index('<meta name="screen-head">') < page.index("</head>"))
    # 몸통: 화면 내용은 .vk-page 안, 그 뒤에 hangul.js → keyboard.js(즉시 생성) → 화면 스크립트
    vk_open = page.index('<div class="vk-page">')
    content = page.index('<main id="screen">')
    vk_close = page.index("</div>", content)
    assert (vk_open < content < vk_close < page.index("/static/hangul.js") < page.index("/static/keyboard.js")
            < page.index("/static/screen.js") < page.index("</body>"))
    assert page.count('<div class="vk-page">') == 1


def test_static_files_exist_for_template():
    for name in ("keyboard.css", "hangul.js", "keyboard.js"):
        assert (STATIC / name).stat().st_size > 0
