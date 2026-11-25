"""숫자+단위 토큰 추출 시험 (규칙 T·판정기 규칙 2-1의 바탕)."""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.verification.unit_value_tokens import (
    bare_numbers, close, covers, extract_unit_tokens)


def values(text):
    return [(t.unit, t.low, t.high) for t in extract_unit_tokens(text)]


@pytest.mark.parametrize(("text", "expected"), [
    ("30초 기다린 뒤", [("초", 30, 30)]),
    ("5분 후 확인", [("초", 300, 300)]),
    ("500시간마다 교체", [("초", 1_800_000, 1_800_000)]),
    ("500 h마다 교체", [("초", 1_800_000, 1_800_000)]),
    ("2 hours 이내", [("초", 7200, 7200)]),
    ("10 min", [("초", 600, 600)]),
    ("3 bar", [("kPa", 300, 300)]),
    ("380 V", [("V", 380, 380)]),
    ("1,000 rpm", [("rpm", 1000, 1000)]),
])
def test_단위와_통일_값(text, expected):
    assert values(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("1시간 30분마다", 5400),
    ("2분 10초", 130),
    ("1시간 30분 15초", 5415),
    ("1시간 반마다 점검", 5400),
    ("2시간반", 9000),
])
def test_복합_표기는_토큰_하나로_합친다(text, expected):
    tokens = extract_unit_tokens(text)
    assert [(t.unit, t.low) for t in tokens] == [("초", expected)]
    assert tokens[0].compound


def test_합치지_않는_경우는_따로_뽑는다():
    # 순서가 거꾸로이거나 글이 끼면 별개의 값이다
    assert [t.low for t in extract_unit_tokens("30분 1시간")] == [1800, 3600]
    assert [t.low for t in extract_unit_tokens("1시간 뒤 30분 더")] == [3600, 1800]
    assert [t.low for t in extract_unit_tokens("1시간 반드시 확인")] == [3600]


@pytest.mark.parametrize("text", ["3시 30분에 시작", "오전 9시 5분 15초", "14시 20분"])
def test_시각은_뽑지_않는다(text):
    assert extract_unit_tokens(text) == ()


@pytest.mark.parametrize("text", ["3분기 점검", "60 초과 시 정지", "초기 설정", "분석 결과", "분리 후 세척",
                                   "분해 점검", "5분의 1로 줄인다"])
def test_한글_오탐은_뽑지_않는다(text):
    assert extract_unit_tokens(text) == ()


@pytest.mark.parametrize("text", ["3일 이내", "6개월마다", "2024년 5월", "단계 3", "12쪽 참조", "3번 밸브", "model-30"])
def test_일_월_단위_없는_수는_대상이_아니다(text):
    assert extract_unit_tokens(text) == ()


def test_숫자_앞뒤_경계():
    assert extract_unit_tokens("ABC30초") == ()          # 글자에 붙은 숫자
    assert extract_unit_tokens("v1.30초") == ()          # 소수점 뒤 숫자
    assert extract_unit_tokens("30 secondary") == ()      # 단위 뒤 영문자


@pytest.mark.parametrize(("text", "low", "high"), [
    ("30~60초 대기", 30, 60),
    ("30초~60초 대기", 30, 60),
    ("1~2시간 소요", 3600, 7200),
    ("5-10 min", 300, 600),
    ("1분~90초", 60, 90),
])
def test_범위는_구간_토큰(text, low, high):
    tokens = extract_unit_tokens(text)
    assert len(tokens) == 1 and tokens[0].is_range
    assert (tokens[0].low, tokens[0].high) == (low, high)


def test_단위가_다른_짝은_구간이_아니다():
    tokens = extract_unit_tokens("1분~30 V")
    assert [(t.unit, t.low) for t in tokens] == [("초", 60), ("V", 30)]


def test_원래_숫자와_위치를_가진다():
    text = "대기 90분마다"
    token = extract_unit_tokens(text)[0]
    assert token.numbers == (90.0,)
    assert text[token.start:token.end] == "90분"


def test_단위_없는_수는_따로_센다():
    text = "교체 주기(시간) | 500\n1. 점검 2024-05 30초 대기 500시간 12.5 mm 7개"
    tokens = extract_unit_tokens(text)
    assert 500.0 in bare_numbers(text, tokens)
    # 단위 토큰 안의 숫자, 목록 번호, 글자·한글에 붙은 숫자, 영문 단위가 붙은 숫자는 센 것이 아니다
    only = bare_numbers("500시간 30초 12.5 mm 7개 1. 점검", extract_unit_tokens("500시간 30초 12.5 mm 7개 1. 점검"))
    assert only == ()


def test_허용_오차와_포함():
    a, b = extract_unit_tokens("100초")[0], extract_unit_tokens("100.5초")[0]
    assert close(a.low, b.low, 0.01) and not close(a.low, 103, 0.01)
    wide = extract_unit_tokens("30~60초")[0]
    assert covers(wide, extract_unit_tokens("45초")[0], 0.01)
    assert not covers(wide, extract_unit_tokens("70초")[0], 0.01)
    assert covers(wide, extract_unit_tokens("40~50초")[0], 0.01)
    assert not covers(extract_unit_tokens("40~50초")[0], wide, 0.01)


def test_같은_크기의_조각은_합치지_않는다():
    assert [t.low for t in extract_unit_tokens("30분 30분")] == [1800, 1800]
    assert [t.low for t in extract_unit_tokens("10초 20초")] == [10, 20]


def test_구간_토큰_안의_숫자는_단위_없는_숫자로_세지_않는다():
    text = "30~60초 대기"
    assert bare_numbers(text, extract_unit_tokens(text)) == ()


@pytest.mark.parametrize("text", ["4분할 처리", "2분류 체계", "1분위 값", "2분면 구조", "3H 연필", "3S 모델",
                                   "2분산 처리", "3분포 곡선", "2분배 방식", "4분할", "2S1P 배터리", "3s1p 구성", "1 a 번째", "배터리 2S1P"])
def test_비단위_말은_토큰이_아니다(text):
    assert extract_unit_tokens(text) == ()


@pytest.mark.parametrize(("text", "expected"), [
    ("500 h마다", [("초", 1_800_000, 1_800_000)]),
    ("5 s 후", [("초", 5, 5)]),
    ("전류 3A", [("A", 3, 3)]),
    ("300 KPA", [("kPa", 300, 300)]),
    ("50 hz", [("Hz", 50, 50)]),
    ("5 SEC", [("초", 5, 5)]),
    ("10 MIN", [("초", 600, 600)]),
])
def test_한글자_영문_단위는_대소문자를_가리고_여러글자는_가리지_않는다(text, expected):
    assert values(text) == expected

