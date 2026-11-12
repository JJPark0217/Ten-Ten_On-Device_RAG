"""단말기 화면 공통 틀 base.html 시험(I-43).

각 화면 템플릿이 {% extends "base.html" %}로 블록을 채웠을 때, 공통 머리(문자 집합·뷰포트·style.css)와
블록 순서가 맞게 나오는지 본다. html·body 태그에 class가 붙어도(가상 키보드 등) 같은 시험이 통과하게 태그는
속성과 상관없이 찾는다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

jinja2 = pytest.importorskip("jinja2")

TEMPLATES = Path(__file__).resolve().parents[3] / "ondevice_rag" / "device" / "ui" / "templates"
HTML_TAG = re.compile(r"<html\b[^>]*>")
BODY_OPEN = re.compile(r"<body\b[^>]*>")


def _url_for(name: str, path: str) -> str:
    # Starlette의 url_for(name, path=...)와 같은 모양으로 부른다. 실제 마운트는 ui_routes가 한다
    return f"/{name}{path}"


def _render(child_source: str | None = None) -> str:
    loaders = [jinja2.FileSystemLoader(str(TEMPLATES))]
    if child_source is not None:
        loaders.insert(0, jinja2.DictLoader({"child.html": child_source}))
    env = jinja2.Environment(loader=jinja2.ChoiceLoader(loaders), autoescape=True,
                             undefined=jinja2.StrictUndefined)
    name = "child.html" if child_source is not None else "base.html"
    return env.get_template(name).render(url_for=_url_for)


def _body_start(page: str) -> int:
    found = BODY_OPEN.search(page)
    assert found is not None, "body 태그가 없다"
    return found.start()


def test_base_renders_common_head():
    page = _render()
    assert page.lstrip().lower().startswith("<!doctype html>")
    html_tag = HTML_TAG.search(page)
    assert html_tag is not None and 'lang="ko"' in html_tag.group(0)
    head_end = page.index("</head>")
    for tag in ('<meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                '<link rel="stylesheet" href="/static/style.css">',
                "<title>On-Device RAG</title>"):
        assert -1 < page.find(tag) < head_end, tag
    assert head_end < _body_start(page) < page.index("</body>") < page.index("</html>")


def test_base_comment_is_not_rendered():
    # Jinja 주석({# #})이라 화면 소스에 설명이 새지 않는다
    page = _render()
    assert "I-43" not in page
    assert "<!--" not in page


def test_child_screen_fills_blocks_in_order():
    page = _render(
        '{% extends "base.html" %}'
        "{% block title %}대화{% endblock %}"
        '{% block head %}<meta name="screen" content="SCR-D01">{% endblock %}'
        '{% block content %}<main id="chat"></main>{% endblock %}'
        '{% block scripts %}<script src="/static/chat.js"></script>{% endblock %}'
    )
    assert "<title>대화</title>" in page
    assert "On-Device RAG" not in page  # 기본 제목은 덮어써진다
    head_end = page.index("</head>")
    assert page.index("/static/style.css") < page.index('<meta name="screen"') < head_end
    assert (head_end < _body_start(page) < page.index('<main id="chat">')
            < page.index("/static/chat.js") < page.index("</body>"))


def test_child_without_blocks_is_same_as_base():
    # 블록을 채우지 않은 화면은 공통 틀 그대로다(기본 제목 포함)
    assert _render('{% extends "base.html" %}') == _render()
