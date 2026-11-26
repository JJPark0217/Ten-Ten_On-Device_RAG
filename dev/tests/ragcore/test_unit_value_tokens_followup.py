"""숫자+단위 토큰 추출 후속 시험 (ISS-201~205): 말로 쓴 구간, 한쪽 경계, covers(use_bound), 붙여 쓴 복합 시간, 규칙 비활성."""
from __future__ import annotations

import importlib
import warnings

import pytest

from ondevice_rag.ragcore.safe import numeric_fact_extractor
from ondevice_rag.ragcore.verification import unit_value_tokens as uvt
from ondevice_rag.ragcore.verification.unit_value_tokens import covers, extract_unit_tokens


def values(text):
    return [(t.unit, t.low, t.high) for t in extract_unit_tokens(text)]


def one(text):
    tokens = extract_unit_tokens(text)
    assert len(tokens) == 1, tokens
    return tokens[0]


# ---------------------------------------------------------------- 말로 쓴 구간

@pytest.mark.parametrize(("text", "expected"), [
    ("대기 시간은 30초 이상 60초 이하이다.", [("초", 30, 60)]),
    ("운전 압력은 100 kPa 이상 150 kPa 이하이다.", [("kPa", 100, 150)]),
    ("30초에서 60초 사이", [("초", 30, 60)]),
    ("30초부터 60초까지", [("초", 30, 60)]),
    ("30에서 60초 사이", [("초", 30, 60)]),
    ("30초 이상 60초 이내", [("초", 30, 60)]),
    ("30초 이상 60초 미만", [("초", 30, 60)]),
])
def test_말로_쓴_구간은_구간_토큰_하나(text, expected):
    assert values(text) == expected
    assert one(text).bound == ""


def test_구간_토큰은_둘째_토큰_뒤의_이하까지_위치에_포함한다():
    text = "대기 시간은 30초 이상 60초 이하이다."
    token = one(text)
    assert text[token.start:token.end] == "30초 이상 60초 이하"


@pytest.mark.parametrize(("text", "expected"), [
    ("단계 2에서 30초 기다린다", [("초", 30, 30)]),
    ("30초 이상 5 kPa 이하", [("초", 30, 30), ("kPa", 5, 5)]),                  # 서로 다른 단위
    ("30초 이상 그리고 나서 60초 이하", [("초", 30, 30), ("초", 60, 60)]),        # 사이에 다른 말
])
def test_합치지_않는_경우(text, expected):
    assert values(text) == expected


def test_단계_번호_뒤의_에서는_구간이_아니다():
    token = one("단계 2에서 30초 기다린다")
    assert (token.low, token.high, token.bound) == (30, 30, "")


def test_다른_항목의_경계_둘은_구간으로_합치지_않는다():
    tokens = extract_unit_tokens("흡입 압력 100 kPa 이상, 토출 압력 150 kPa 이하")
    assert [(t.low, t.high, t.bound) for t in tokens] == [(100, 100, "ge"), (150, 150, "le")]


# ---------------------------------------------------------------- 한쪽 경계

def test_최소_이상은_ge_초단위():
    token = one("최소 30분 이상")
    assert (token.bound, token.low, token.high) == ("ge", 1800, 1800)


def test_이내는_le():
    token = one("5분 이내")
    assert (token.bound, token.low, token.high) == ("le", 300, 300)


def test_최대는_le():
    token = one("최대 5분")
    assert (token.bound, token.high) == ("le", 300)


def test_이상_유무는_경계가_아니다():
    token = one("30초 이상 유무")
    assert token.bound == ""
    assert token.low == 30


def test_토큰_위치는_뒤쪽_경계_낱말을_포함한다():
    text = "최소 30분 이상"
    token = one(text)
    assert text[token.start:token.end] == "30분 이상"
    text2 = "5분 이내"
    token2 = one(text2)
    assert text2[token2.start:token2.end] == "5분 이내"


def test_앞쪽_경계_낱말_최소는_위치에_포함되지_않는다():
    # 현재 구현: 최소·최대는 bound만 정하고 start/end에는 넣지 않는다.
    text = "최대 5분"
    token = one(text)
    assert text[token.start:token.end] == "5분"


# ---------------------------------------------------------------- covers

def test_covers_기본은_경계도_점으로_본다():
    ge = one("최소 30분 이상")
    le = one("5분 이내")
    assert not covers(ge, one("1시간"), 0.01)
    assert covers(ge, one("30분"), 0.01)
    assert not covers(le, one("3분"), 0.01)
    assert covers(le, one("5분"), 0.01)


def test_covers_use_bound에서_ge는_큰_값을_덮는다():
    ge = one("최소 30분 이상")
    assert covers(ge, one("1시간"), 0.01, use_bound=True)
    assert covers(ge, one("30분"), 0.01, use_bound=True)
    assert not covers(ge, one("10분"), 0.01, use_bound=True)


def test_covers_use_bound에서_le는_작은_값을_덮는다():
    le = one("5분 이내")
    assert covers(le, one("3분"), 0.01, use_bound=True)
    assert covers(le, one("5분"), 0.01, use_bound=True)
    assert not covers(le, one("10분"), 0.01, use_bound=True)


def test_covers_구간은_use_bound와_무관하게_양끝을_본다():
    rng = one("30초 이상 60초 이하")
    for flag in (False, True):
        assert covers(rng, one("45초"), 0.01, use_bound=flag)
        assert not covers(rng, one("90초"), 0.01, use_bound=flag)


# ---------------------------------------------------------------- 붙여 쓴 복합 시간·오탐

def test_붙여_쓴_복합_시간():
    token = one("1시간30분마다")
    assert (token.low, token.high, token.compound) == (5400, 5400, True)
    token = one("2분10초")
    assert (token.low, token.compound) == (130, True)


def test_한글_뒤_숫자는_토큰이_된다():
    token = one("압력10kPa")
    assert (token.unit, token.low) == ("kPa", 10)


@pytest.mark.parametrize("text", ["3분기", "초기 설정", "1 a", "오후3시30분"])
def test_토큰이_없어야_하는_문장(text):
    assert extract_unit_tokens(text) == ()


# ---------------------------------------------------------------- ISS-205

def test_모듈을_다시_불러와도_경고가_없다():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        importlib.reload(uvt)
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert uvt._RULES_DISABLED is False


def test_단위_목록_모양_가정이_유지된다():
    unit = numeric_fact_extractor._UNIT
    assert "|초|분|" in unit
    assert unit.endswith("|s|V|A")


def test_규칙이_꺼지면_추출은_빈_결과():
    assert extract_unit_tokens("30초")                  # 정상일 때는 잡힌다
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(uvt, "_RULES_DISABLED", True)
        assert uvt.extract_unit_tokens("30초") == ()
    finally:
        mp.undo()


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (mut_x9)

@pytest.mark.parametrize("text", [
    "30초에서 60초 기다린다",                 # 사이·까지가 없으면 구간이 아니다
    "30초에서 그리고 60초 사이",              # 연결어 뒤에 다른 말이 끼면(fullmatch) 합치지 않는다
])
def test_에서_계열은_사이_까지가_있고_연결어만_있어야_합친다(text):
    assert values(text) == [("초", 30, 30), ("초", 60, 60)]


def test_와도_사이가_있으면_구간():
    assert values("30초와 60초 사이") == [("초", 30, 60)]


def test_앞_토큰이_이미_구간이면_다시_합치지_않는다():
    assert values("30~60초 이상 90초 이하") == [("초", 30, 60), ("초", 90, 90)]


def test_이상_있으면_이상_없으면_경계가_아니다():
    assert one("10 kPa 이상 있으면 점검").bound == ""
    assert one("10 kPa 이상 없음").bound == ""


def test_covers_use_bound_ge는_구간의_낮은_끝을_본다():
    ge = one("최소 30분 이상")
    assert not covers(ge, one("20~40분"), 0.01, use_bound=True)


def test_covers_use_bound_le는_구간의_높은_끝을_본다():
    le = one("5분 이내")
    assert not covers(le, one("3~7분"), 0.01, use_bound=True)


def test_단위_목록에서_초_분_항목을_못_찾으면_경고하고_규칙을_끈다():
    original = numeric_fact_extractor._UNIT
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(numeric_fact_extractor, "_UNIT", original.replace("|초|분|", "|"))
        with pytest.warns(RuntimeWarning):
            importlib.reload(uvt)
        assert uvt._RULES_DISABLED is True
        assert uvt.extract_unit_tokens("30초") == ()
    finally:
        mp.undo()
        importlib.reload(uvt)
    assert uvt._RULES_DISABLED is False
    assert uvt.extract_unit_tokens("30초")


# ---------------------------------------------------------------- 한글 바로 뒤 숫자 + 한 글자 영문 단위는 이름이다(#92 검토)

@pytest.mark.parametrize("text", ["펌프1A가 정지하면", "모터2V 점검", "버전2s로 갱신", "펌프1A~2A 계열", "2호기3h 운전"])
def test_한글_바로_뒤_숫자에_한_글자_영문_단위가_붙으면_뽑지_않는다(text):
    assert extract_unit_tokens(text) == ()


@pytest.mark.parametrize(("text", "unit", "value"), [
    ("압력10kPa", "kPa", 10.0),        # 여러 글자 단위는 한글 뒤에서도 잡는다
    ("1시간30분마다", "초", 5400.0),    # ISS-203: 붙여 쓴 복합 시간
    ("대기10분", "초", 600.0),         # 한글 단위
    ("펌프 1A 전류", "A", 1.0),        # 띄어 쓰면 전과 같이 단위다
])
def test_한글_뒤에서도_여러_글자_단위와_한글_단위는_잡는다(text, unit, value):
    tokens = extract_unit_tokens(text)
    assert [(t.unit, t.low) for t in tokens] == [(unit, value)]


# ---------------------------------------------------------------- AC·DC 접두와 근거 쪽 loose 추출(#92 검토 2차)

@pytest.mark.parametrize("text", ["AC220V", "DC24V", "정격 ac220V", "(AC24V)"])
def test_AC_DC_접두가_붙은_전압은_값으로_뽑는다(text):
    assert [t.unit for t in extract_unit_tokens(text)] == ["V"]


@pytest.mark.parametrize("text", ["K3A 차단기", "PLC24V", "ABAC3s", "XDC5V", "2S1P 배터리"])
def test_그_밖의_영문자_바로_뒤_숫자는_엄격_추출에서_뽑지_않는다(text):
    assert extract_unit_tokens(text) == ()


def test_loose_추출은_영문자_바로_뒤_값도_읽되_배터리_규격은_읽지_않는다():
    assert [(t.unit, t.low) for t in extract_unit_tokens("PLC24V", loose=True)] == [("V", 24.0)]
    assert [(t.unit, t.low) for t in extract_unit_tokens("K3A 차단기", loose=True)] == [("A", 3.0)]
    assert extract_unit_tokens("2S1P 배터리", loose=True) == ()


@pytest.mark.parametrize("text", [
    "300 kPa 이상이면 정지", "10 V 이하가 되면 교체", "30분 이상 지속되면", "200 V 미만일 때", "90 ℃ 초과하면",
    "80 ℃ 이상 시 경보", "5분 이내면", "60 ℃ 이상인 경우", "20 ℃ 이하로 떨어지면", "10분 이상 경과되면",
    "80 ℃ 이상일 시", "300 kPa 이상이 되는 경우", "80 ℃ 이상으로 상승 시", "80 ℃ 이상 상승 시", "20 ℃ 이하로 떨어질 경우",
    "300 kPa 이상이라면", "80 ℃ 이상 도달 시", "30분 이상 유지되면", "30분 이상 지속 시", "60 ℃ 이하이면 안 된다",
])
def test_조건_어미가_붙은_경계_낱말은_경계가_아니다(text):
    token = one(text)
    assert token.bound == ""
    assert not token.is_range


@pytest.mark.parametrize(("text", "bound"), [
    ("300 kPa 이하로 유지", "le"), ("최소 30분 이상 건조", "ge"), ("5분 이내에 재시작", "le"),
    ("30분 이상이면서 조용해야 한다", "ge"), ("10분 이상 시작 전 대기", "ge"), ("100 V 이상 시험 전압", "ge"),
    ("12 V 이상이면 정상이다", "ge"), ("0.5 MPa 이하이면 합격", "le"), ("30초 이내이면 정상", "le"),
    ("10분 이상 하면 된다", "ge"), ("12 V 이상이면 충분하다", "ge"), ("5 V 이상이면 문제없다", "ge"),
])
def test_조건이_아닌_경계_낱말은_경계로_남는다(text, bound):
    assert extract_unit_tokens(text)[0].bound == bound


# ---------------------------------------------------------------- ISS-207 문턱·금지 표현

@pytest.mark.parametrize("text", [
    "온도가 80 ℃ 이상에서는 운전을 정지한다.", "온도 80 ℃ 이상 시에는 정지한다.", "정지 후 5분 이내 재기동 금지.",
    "토출 압력 300 kPa 이상 경보.", "80 ℃ 이상에 도달하면 정지", "300 kPa 이상이 감지되면 차단",
    "80 ℃ 이상으로 상승하는 경우", "80 ℃ 이상 시에도", "80 ℃ 이상에서 운전하면 고장난다", "80 ℃ 이상 운전 시 수명이 단축된다",
    "50 ℃ 이상이 3초 이상 지속되면 정지", "12 V 이하이면 정상이 아니다", "12 V 이하이면 정상 작동이 불가능하다",
    "12 V 이상이면 정상이 아님", "12 V 이하이면 충분하지 않다", "최대 300 kPa에서 경보",
])
def test_문턱과_금지_표현의_경계_낱말은_경계가_아니다(text):
    assert extract_unit_tokens(text)[0].bound == ""


@pytest.mark.parametrize(("text", "bound"), [
    ("300 kPa 이하로 유지(초과 시 경보 발생)", "le"), ("300 kPa 이하로 유지하여 과열 경보를 막는다", "le"),
    ("60 ℃ 이하에서 사용하고 초과하면 정지한다", "le"), ("300 kPa 이하에서 운전하면 된다", "le"),
    ("최소 30분 이상 건조한다", "ge"), ("100~150 kPa 범위에서 경보 없이 운전", ""),
])
def test_문턱_낱말이_다른_절에_있거나_없다고_하면_경계로_남는다(text, bound):
    token = extract_unit_tokens(text)[0]
    assert token.bound == bound
    assert not token.threshold


def test_알려진_한계_조건_뒤_합격_기준이_바로_오지_않으면_점이다():
    # '경보 없이 정상 운전'처럼 합격 낱말이 조건 바로 뒤에 오지 않으면 문턱(점)으로 본다(#92 이전과 같은 보수 방향)
    assert extract_unit_tokens("300 kPa 이상이면 경보 없이 정상 운전")[0].bound == ""


@pytest.mark.parametrize("text", [
    "100 kPa 이상 150 kPa 이하이면 경고를 낸다.", "압력 100~150 kPa이면 경보를 낸다.", "30초에서 60초 사이에는 재기동 금지",
])
def test_뒤가_문턱인_구간은_threshold_표시를_단다(text):
    token = one(text)
    assert token.is_range and token.threshold


@pytest.mark.parametrize("text", [
    "100 kPa 이상 150 kPa 이하이면 정상이다.", "운전 압력은 100~150 kPa이다.", "30초 이상 60초 이하로 유지한다.",
])
def test_허용_범위_구간은_threshold가_아니다(text):
    token = one(text)
    assert token.is_range and not token.threshold


# ---------------------------------------------------------------- ISS-209 AC·DC 접두 뒤 하이픈

@pytest.mark.parametrize(("text", "value"), [("DC-24V", 24.0), ("AC-220V", 220.0), ("dc-24V", 24.0)])
def test_AC_DC_접두_뒤_하이픈은_부호가_아니다(text, value):
    assert values(text) == [("V", value, value)]
    assert [(t.unit, t.low) for t in extract_unit_tokens(text, loose=True)] == [("V", value)]


def test_loose_추출도_영문자_뒤_하이픈을_부호로_읽지_않는다():
    assert [(t.unit, t.low) for t in extract_unit_tokens("PLC-24V", loose=True)] == [("V", 24.0)]


@pytest.mark.parametrize("text", ["-10 ℃", "온도 -10 ℃", "온도는 -10 ℃이다", "(-10 ℃)"])
def test_영문자_뒤가_아닌_음수는_그대로(text):
    assert values(text) == [("°C", -10.0, -10.0)]


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (ISS-207~209)

@pytest.mark.parametrize(("text", "bound"), [
    ("80 ℃ 이상에서 운전하면 수명이 줄어든다.", ""),        # 조사 '에서' 뒤 어절의 조건
    ("압력은 100 kPa 이상이지만 필요하면 높인다.", "ge"),     # '…만'으로 끝난 앞 어절은 다른 절
    ("온도가 80 ℃ 이하로 감지시 히터를 켠다.", ""),           # 붙여 쓴 '감지시'
    ("온도는 80 ℃ 이상은 안 됩니다.", ""),
    ("온도는 80 ℃ 이상은 안 된다.", ""),
    ("압력 300 kPa 이상 ALARM 발생.", ""),                    # 영문 문턱 낱말은 대소문자 무시
    ("운전 온도는 50 ℃ 이상, 과열 경보는 별도로 둔다.", "ge"),  # 쉼표에서 절이 끊긴다
])
def test_문턱_판단_경계_사례(text, bound):
    assert extract_unit_tokens(text)[0].bound == bound


# ---------------------------------------------------------------- ISS-210 ③: '사이클'·'분전반' 등

@pytest.mark.parametrize(("text", "expected"), [
    ("10초에서 20초 사이클로 반복", [("초", 10, 10), ("초", 20, 20)]),
    ("30에서 60초 사이즈", [("초", 60, 60)]),
    ("30초에서 60초 사이에", [("초", 30, 60)]),
    ("30초에서 60초 사이로", [("초", 30, 60)]),
    ("제2분전반 점검", []),
    ("2분사 노즐", []),
    ("분진 3분진 측정", []),
    ("5분 전에 확인", [("초", 300, 300)]),
])
def test_사이와_분_뒤_글자를_본다(text, expected):
    assert values(text) == expected


# ---------------------------------------------------------------- ISS-211 M23: 단위 목록 끝 모양이 바뀐 경로

def test_단위_목록_끝이_s_V_A가_아니면_경고하고_규칙을_끈다():
    original = numeric_fact_extractor._UNIT
    assert original.endswith("|s|V|A")
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(numeric_fact_extractor, "_UNIT", original[: -len("|s|V|A")] + "|V|A|s")
        with pytest.warns(RuntimeWarning, match=r"s\|V\|A"):
            importlib.reload(uvt)
        assert uvt._RULES_DISABLED is True
        assert uvt.rules_enabled() is False
        assert uvt.extract_unit_tokens("30초") == ()
    finally:
        mp.undo()
        importlib.reload(uvt)
    assert uvt.rules_enabled() is True


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (ISS-210 ③)

@pytest.mark.parametrize(("text", "expected"), [
    ("1분당 3회 점검한다", []),
    ("시작 10분전에 예열한다", [("초", 600, 600)]),
    ("10초에서 20초 사이size", [("초", 10, 10), ("초", 20, 20)]),
])
def test_분당_분전_사이_뒤_영문(text, expected):
    assert values(text) == expected
