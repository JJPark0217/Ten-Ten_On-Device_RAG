"""텍스트에서 '숫자+단위' 토큰을 뽑는다 (수치 대조 규칙 T와 답변 일치 판정기 규칙 2-1이 함께 쓴다).

측정 항목 이름 없이 값과 단위만 본다. '30초 기다린 뒤', '500시간마다'처럼 항목 이름이 없는 수치도 뽑는다.

- 단위: 수치 추출기의 단위 전부에 시간(시간·hour·hr·h)을 더했다. 시간은 초로(×3600), 분은 초로(×60) 통일하고
  나머지 단위는 NumericFactExtractor.normalize로 통일한다(bar→kPa 등). 추출기 쪽은 건드리지 않고 호출만 한다.
- 오탐 막기: 숫자 앞은 한글 음절을 뺀 글자·숫자·밑줄과 소수점이 아니어야 하고('압력10kPa'·'1시간30분'의 뒤 조각은 잡는다),
  한글 바로 뒤 숫자에 한 글자 영문 단위가 붙은 것('펌프1A'·'모터2V'·'버전2s')은 장비·버전 이름이라 뽑지 않는다.
  영문자 바로 뒤 숫자는 전기 매뉴얼에서 흔한 'AC220V'·'DC24V'의 AC·DC 접두만 값으로 읽는다('K3A' 같은 부품 이름이 잡히지 않게).
  근거 쪽에는 `loose=True` 보조 추출이 있어 그 밖의 영문자 바로 뒤 값('PLC24V')도 읽지만, 답의 값을 뒷받침하는 데만 쓴다.
  단위 뒤 `(?![A-Za-z])`. 한글 단위는 '60 초과', '초기', '3분기', '분석', '분리',
  '분해', '5분의 1', '분사', '분진', '분당', '제2분전반'을 단위로 보지 않는다.
- 복합 표기: '1시간 30분'·'2분 10초'·'1시간 반'은 토큰 하나(5400초 등)로 합치고 부분 값은 따로 뽑지 않는다.
- 시각 제외: '3시 30분'은 시각이므로 뽑지 않는다.
- 범위: '30~60초', '30초~60초'는 구간 토큰(하한·상한)이다. 말로 쓴 구간('30초 이상 60초 이하', '30초에서 60초 사이',
  '30초부터 60초까지')도 구간 토큰 하나로 합친다. 두 토큰 사이에 연결어와 공백만 있을 때만 합치고, '에서·부터·와·과'는
  뒤에 '사이·까지'가 있어야 한다('사이' 뒤에는 조사만 온다. '사이클'·'사이즈'는 아니다)(둘째 토큰 뒤의 '이하·이내·미만·사이·까지'는 토큰에 포함한다).
- 한쪽 경계: 합쳐지지 않은 토큰 바로 뒤의 '이상·초과'는 bound "ge", '이하·이내·미만'은 "le", 바로 앞의 '최소'는 "ge",
  '최대'는 "le"다(값은 끝값 하나, 열린 끝도 포함으로 본다). '이상 유무·여부·발생·소음·징후·감지·없·있'은 고장의 뜻일
  수 있어 경계로 보지 않는다. 경계 낱말 뒤에 조건 어미가 오면('이상이면 정지', '이하가 되면 교체', '이상 지속되면',
  '미만일 때', '초과하면', '이상 시에는', '에 도달하면', '이상에서 운전하면') 동작이 바뀌는 문턱이라 경계로 보지 않고 점으로
  둔다(문턱을 넘은 값이 뒷받침되지 않게). 조건 뒤가 합격 기준('이상이면 정상', '이하이면 합격', '이상 하면 된다')이면 허용
  범위라 경계로 두되, 바로 부정하면('정상이 아니다') 문턱이다. 조건 어미가 없어도 그 절(문장 부호·쉼표·괄호·연결 어미까지)에
  정지·금지·경보·차단·고장 같은 낱말이 있으면('이상에서는 운전을 정지', '이상 경보', '이내 재기동 금지') 문턱이다(ISS-207).
  구간 토큰도 뒤가 문턱이면('100~150 kPa이면 경보') threshold 표시를 단다(구간 모양은 그대로, 뒷받침은 두 끝값만).
  경계는 covers(use_bound=True)일 때만 뜻이 있고, 기본(판정기·답 쪽)은 점으로 비교한다.
- 부호: 영문자 바로 뒤의 '-·+'는 부호가 아니다('DC-24V'·'AC-220V'·'PLC-24V'는 양수, ISS-209).
- 처리 순서: 원시 토큰 → 시간 조각 합치기 → 말로 쓴 구간 합치기 → 한쪽 경계.
- 대상 아님: 일(日)·월 단위, 단위 없는 수.
- 한 글자 영문 단위(h·s·V·A)는 대소문자를 구분하고, 영문자로 끝나는 단위 바로 뒤의 숫자('2S1P')는 단위로 보지 않는다.
- 입력은 NFC여야 한다(NFD 한글은 단위로 인식되지 않고, 위치 start/end도 호출한 문자열 기준이다).
"""
from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass, replace

from ondevice_rag.ragcore.safe.numeric_fact_extractor import _UNIT, NumericFactExtractor

_NORMALIZER = NumericFactExtractor()

# 부호는 영문자 바로 뒤가 아닐 때만 받는다('DC-24V'·'AC-220V'·'PLC-24V'의 하이픈은 접두와 값을 잇는 표기라 음수가 아니다)
_NUMBER = r"(?:(?<![A-Za-z])[-+])?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_UNSIGNED = r"(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_HOUR = r"시간|hours?|hrs?|(?-i:h)"
_SEC_KO = r"초(?!과|기)"
# '분' 뒤가 이런 글자면 단위가 아니다('3분기', '분석', '분사', '분진', '분당', '제2분전반' 등, ISS-210 ③)
_MIN_KO = r"분(?!기|의\s*\d|해|리|석|할|류|위|면|배|산|포|사|진|당|전반)"
_UNIT_BODY = _UNIT.replace("|초|분|", f"|{_SEC_KO}|{_MIN_KO}|")
# 추출기 단위 목록의 모양이 바뀌어 아래 치환이 안 되면, 서버가 못 뜨게 하지 않고(ISS-205) 경고를 내며 이 모듈의 값 대조를
# 끈다(추출이 빈 결과. GroundingChecker는 rules_enabled()를 보고 모순 검사 전체를 빈 결과로 낸다, 보수 방향). 오탐을 조용히 늘리지 않으려는 것이다. 모양은 시험이 지킨다.
_RULES_DISABLED = False
_DISABLED_REASON = ""
if _UNIT_BODY == _UNIT:
    _RULES_DISABLED = True
    _DISABLED_REASON = "수치 추출기 단위 목록에서 초·분 항목을 찾지 못해 숫자+단위 값 대조(규칙 T·2-1)를 끈다"
    warnings.warn(_DISABLED_REASON, RuntimeWarning, stacklevel=2)
# 한 글자 영문 단위는 대소문자를 구분한다(s·h는 소문자만, V·A는 대문자만: '3H' 연필, '1 a' 관사 제외).
_UNIT_BODY = re.sub(r"\|s\|V\|A$", "|(?-i:s)|(?-i:V)|(?-i:A)", _UNIT_BODY)
if "(?-i:s)" not in _UNIT_BODY:
    _RULES_DISABLED = True
    _DISABLED_REASON = "수치 추출기 단위 목록 끝이 s|V|A가 아니라 숫자+단위 값 대조(규칙 T·2-1)를 끈다"
    warnings.warn(_DISABLED_REASON, RuntimeWarning, stacklevel=2)
# 영문자로 끝나는 단위 바로 뒤에 숫자가 오면 단위가 아니다('2S1P', '3s1p').
_ALL_UNIT = rf"(?:{_UNIT_BODY}|{_HOUR})(?![A-Za-z]|(?<=[A-Za-z])\d)"

# 구간 뒤의 '사이·까지'. '사이' 뒤에는 조사만 받는다('사이클'·'사이즈'는 아니다, ISS-210 ③)
_BETWEEN = r"(?:사이(?:[에의로는가를도]|(?![가-힣A-Za-z]))|까지)"
_PRIMITIVE_BODY = (
    rf"(?:"
    rf"(?P<a1>{_NUMBER})\s*(?P<au1>{_ALL_UNIT})\s*[~∼～–—-]\s*(?P<a2>{_UNSIGNED})\s*(?P<au2>{_ALL_UNIT})"
    rf"|(?P<b1>{_NUMBER})\s*[~∼～–—-]\s*(?P<b2>{_UNSIGNED})\s*(?P<bu>{_ALL_UNIT})"
    rf"|(?P<d1>{_NUMBER})\s*(?:에서|부터)\s*(?P<d2>{_UNSIGNED})\s*(?P<du>{_ALL_UNIT})(?=\s*{_BETWEEN})"
    rf"|(?P<c1>{_NUMBER})\s*(?P<cu>{_ALL_UNIT})"
    rf")"
)
# 숫자 앞: 한글 음절을 뺀 글자·숫자·밑줄이 아니어야 한다. 단 전기 매뉴얼에서 흔한 'AC220V'·'DC24V'의 AC·DC 접두는 허용한다
# (영문자 일반을 허용하면 'K3A' 같은 부품 이름이 값으로 잡힌다)
_PRIMITIVE = re.compile(rf"(?:(?<![^\W가-힣])|(?<=(?<![A-Za-z])[AD]C))(?<!\.){_PRIMITIVE_BODY}", re.IGNORECASE)
# 근거 쪽 보조 추출(loose): 영문자 바로 뒤의 숫자('AC220V', 'DC24V')도 읽는다. 값을 새로 만드는 데는 쓰지 않고 근거 값으로
# 답의 값을 뒷받침하는 데만 쓰므로, 느슨해져도 놓치는 쪽으로만 달라진다(모순 오탐을 줄인다).
_PRIMITIVE_LOOSE = re.compile(rf"(?<![\d.]){_PRIMITIVE_BODY}", re.IGNORECASE)
_CLOCK = re.compile(r"\d{1,2}시\s*\d{1,2}분(?:\s*\d{1,2}초)?")
_HALF = re.compile(r"\s*반(?![가-힣])|\s*반(?=마다|에|이|을|를|은|는|의|으로|정도|가)")
_HOUR_UNIT = re.compile(rf"^(?:{_HOUR})$", re.IGNORECASE)
_MIN_UNIT = re.compile(r"^(?:분|min)$", re.IGNORECASE)
_SEC_UNIT = re.compile(r"^(?:초|sec|s)$", re.IGNORECASE)
_BARE_NUMBER = re.compile(rf"(?<![\w.])({_NUMBER})(?!\w|\.\d|[.)]\s|\s*[A-Za-z°℃℉%])")
_RANK = {"h": 3, "m": 2, "s": 1}
_SPOKEN_LOW = re.compile(r"\s*(?:이상|초과)\s*(?:[,，]|이고|이며|이면서)?\s*(?:[~∼～-]\s*)?")
_SPOKEN_LOW_TAIL = re.compile(r"\s*(?:이하|이내|미만)")
_SPOKEN_FROM = re.compile(r"\s*(?:에서|부터|와|과)\s*")
_SPOKEN_FROM_TAIL = re.compile(rf"\s*{_BETWEEN}")
_BOUND_GE = re.compile(r"\s*(?:이상|초과)(?!\s*(?:유무|여부|발생|소음|징후|감지|없|있))")
_BOUND_LE = re.compile(r"\s*(?:이하|이내|미만)")
_PREFIX_BOUND = re.compile(r"(최소|최대)\s*$")
# 경계 낱말 뒤의 조건 어미('300 kPa 이상이면 정지', '10 V 이하가 되면 교체', '30분 이상 지속되면'). 이런 근거의 값은 허용 범위가
# 아니라 동작이 바뀌는 문턱이라, 경계로 보면 문턱을 넘은 값('운전 압력 350 kPa')이 뒷받침된다. 경계로 보지 않고 점으로 대조한다
# 조건 꼴은 조사 하나와 한두 어절 뒤의 '…면'·'…ㄹ/는 때·경우'·'…시(에는)'로 본다(ISS-207: '에 도달하면', '이 감지되면',
# '으로 상승하는 경우', '이상 시에는', '이상에서 운전하면', '이상 운전 시'처럼 낱낱이 적은 목록이 놓치던 꼴). '시'는 '시험·시작'과
# 헷갈리지 않게 띄어 쓴 어절 뒤나 정해 둔 낱말 뒤에만 받는다. 앞 어절이 연결 어미(…고·며·나·서·만)로 끝나면 다른 절이라 넘지 않는다
_CONDITION_AFTER = re.compile(
    r"\s*(?:(?:이|가|에서|에|으로|로)\s*)?(?:[가-힣]{1,5}(?<![고며나서만])\s+)?(?:"
    r"[가-힣]{0,5}?(?:면|\s*(?:때|경우)(?:에(?:는|도)?|는|도)?)"
    r"|(?:(?:지속|계속|경과|유지|도달|상승|하강|강하|감지|검출|발생|일|인|할|될)\s*)?시(?:에(?:는|도)?)?"
    r")(?![가-힣])")
# 조건 꼴이어도 뒤가 합격 기준이면('12 V 이상이면 정상이다', '0.5 MPa 이하이면 합격', '10분 이상 하면 된다') 허용 범위라 경계로 둔다.
# 바로 뒤에서 부정하면('12 V 이하이면 정상이 아니다', '충분하지 않다') 합격 기준이 아니다
_ACCEPT_AFTER = re.compile(
    r"\s*,?\s*(?:(?:정상|양호|합격|충분|적합)(?![가-힣\s]{0,5}?(?:아니|아닌|아님|않|못|불가|안\s*(?:되|됩|돼)))|된다|됩니다|문제\s*(?:가\s*)?없"
    r"|사용(?:할\s*수\s*있|\s*가능))")
# 조건 어미 없이 문턱을 말하는 꼴('80 ℃ 이상에서는 운전을 정지한다', '300 kPa 이상 경보', '5분 이내 재기동 금지'). 경계 낱말 뒤부터
# 그 절이 끝나는 곳(문장 부호·쉼표·괄호·'하고/하여/되며' 같은 연결 어미) 안에 아래 낱말이 있으면 문턱으로 보고 점으로 대조한다.
# 절 안의 다른 값은 건너뛰고 본다('50 ℃ 이상이 3초 이상 지속되면 정지'). '경보 없이'처럼 바로 뒤에서 없다고 하면 문턱 낱말이 아니다
_THRESHOLD_WORDS = re.compile(
    r"(?:정지|중지|멈추|멈춤|금지|경보|경고|알람|차단|트립|비상|불가|고장|손상|파손|위험|하지\s*(?:마|말)|안\s*(?:되|됩|돼|된)"
    r"|shutdown|alarm|trip)(?!\s*(?:없이|없는|없음))",
    re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.!?。;\n,，(（]|(?:(?:하|되|이|있|없)(?:고|며|지만|으나|는데)|하여|해서|해야)(?=\s)")


def _threshold_after(text: str, pos: int) -> bool:
    """pos(경계 낱말·구간 뒤)부터 이어지는 말이 허용 범위가 아니라 동작이 바뀌는 문턱인가(모듈 머리말 '한쪽 경계')."""
    condition = _CONDITION_AFTER.match(text, pos)
    if condition:
        return not _ACCEPT_AFTER.match(text, condition.end())
    end = _CLAUSE_END.search(text, pos)
    return bool(_THRESHOLD_WORDS.search(text, pos, end.start() if end else len(text)))


@dataclass(frozen=True)
class UnitToken:
    """숫자+단위 토큰 하나. 값은 통일 단위로 환산한 것이고, 구간이면 low != high다."""

    unit: str                      # 통일 단위('초', 'kPa' …)
    low: float
    high: float
    start: int                     # 원문에서 토큰이 차지하는 구간
    end: int
    numbers: tuple[float, ...]     # 원문에 적힌 숫자들(환산 전)
    compound: bool = False         # '1시간 30분'처럼 여러 조각을 합친 토큰
    bound: str = ""                # 한쪽 경계: "ge"(이상·초과·최소) | "le"(이하·이내·미만·최대) | ""(점·구간). 값은 끝값 하나
    threshold: bool = False        # 구간이 조건의 문턱('100~150 kPa이면 경고')이라 허용 범위가 아니다(뒷받침은 두 끝값만)

    @property
    def is_range(self) -> bool:
        return self.low != self.high

    @property
    def value(self) -> float:
        return self.low


def _to_float(raw: str) -> float:
    return float(raw.replace(",", ""))


def _kind(unit: str) -> str:
    if _HOUR_UNIT.match(unit):
        return "h"
    if _MIN_UNIT.match(unit):
        return "m"
    if _SEC_UNIT.match(unit):
        return "s"
    return ""


def _unify(value: float, unit: str) -> tuple[float, str]:
    kind = _kind(unit)
    if kind == "h":
        return value * 3600, "초"
    if kind in ("m", "s"):
        return _NORMALIZER.normalize(value, "분" if kind == "m" else "초")
    return _NORMALIZER.normalize(value, unit)


def _named_code(text: str, start: int, m: re.Match) -> bool:
    """한글 바로 뒤의 숫자에 한 글자 영문 단위(s·h·V·A)가 붙은 것('펌프1A', '모터2V', '버전2s')은 장비·버전 이름이다.

    ISS-203으로 한글 바로 뒤의 숫자도 받게 되면서('1시간30분'의 뒤 조각, '압력10kPa') 이런 이름까지 단위값으로 잡혀
    맞는 답이 모순이 됐다. 한 글자 영문 단위만 빼므로 한글 단위('30분')와 여러 글자 단위('10kPa')는 그대로 잡는다."""
    if start == 0 or not "가" <= text[start - 1] <= "힣":
        return False
    unit = next(u for u in (m.group("au1"), m.group("bu"), m.group("du"), m.group("cu")) if u is not None)
    return len(unit) == 1 and unit.isascii() and unit.isalpha()


def _primitives(text: str, loose: bool = False) -> list[tuple[UnitToken, str]]:
    clocks = [m.span() for m in _CLOCK.finditer(text)]
    found: list[tuple[UnitToken, str]] = []
    pos = 0
    pattern = _PRIMITIVE_LOOSE if loose else _PRIMITIVE
    while True:
        m = pattern.search(text, pos)
        if m is None:
            break
        start = m.start()
        if any(lo <= start < hi for lo, hi in clocks):
            pos = max(m.end(), start + 1)
            continue
        if not loose and _named_code(text, start, m):
            pos = m.end()
            continue
        if m.group("a1") is not None:
            n1, u1, n2, u2 = m.group("a1"), m.group("au1"), m.group("a2"), m.group("au2")
            low, unit1 = _unify(_to_float(n1), u1)
            high, unit2 = _unify(_to_float(n2), u2)
            if unit1 == unit2:
                lo, hi = sorted((low, high))
                found.append((UnitToken(unit1, lo, hi, start, m.end(), (_to_float(n1), _to_float(n2))), ""))
                pos = m.end()
                continue
            # 단위가 다른 짝('1분~30V')은 구간이 아니다. 앞 조각만 따로 본다
            value, unit = low, unit1
            end = m.start("au1") + len(u1)
            found.append((UnitToken(unit, value, value, start, end, (_to_float(n1),)), _kind(u1)))
            pos = end
            continue
        if m.group("b1") is not None:
            n1, n2, unit_raw = m.group("b1"), m.group("b2"), m.group("bu")
            low, unit = _unify(_to_float(n1), unit_raw)
            high, _ = _unify(_to_float(n2), unit_raw)
            lo, hi = sorted((low, high))
            found.append((UnitToken(unit, lo, hi, start, m.end(), (_to_float(n1), _to_float(n2))), ""))
            pos = m.end()
            continue
        if m.group("d1") is not None:
            # '30에서 60초 사이': 첫 수에는 단위가 없고 뒤에 '사이·까지'가 있어야 구간이다
            n1, n2, unit_raw = m.group("d1"), m.group("d2"), m.group("du")
            low, unit = _unify(_to_float(n1), unit_raw)
            high, _ = _unify(_to_float(n2), unit_raw)
            lo, hi = sorted((low, high))
            found.append((UnitToken(unit, lo, hi, start, m.end(), (_to_float(n1), _to_float(n2))), ""))
            pos = m.end()
            continue
        number, unit_raw = m.group("c1"), m.group("cu")
        value, unit = _unify(_to_float(number), unit_raw)
        found.append((UnitToken(unit, value, value, start, m.end(), (_to_float(number),)), _kind(unit_raw)))
        pos = m.end()
    return found


_disabled_logged = False


def rules_enabled() -> bool:
    """숫자+단위 값 대조(규칙 T·2-1)가 켜져 있는가. 꺼져 있으면 처음 물을 때 한 번 App 로그에 오류로 남긴다.

    import 때의 RuntimeWarning은 stderr(journald)에만 가고, 그때는 App 로그 설정 전일 수 있어(ISS-210 ④) 쓰는 때에 남긴다."""
    global _disabled_logged
    if _RULES_DISABLED and not _disabled_logged:
        _disabled_logged = True
        logging.getLogger(__name__).error(_DISABLED_REASON)
    return not _RULES_DISABLED


def extract_unit_tokens(text: str, *, loose: bool = False) -> tuple[UnitToken, ...]:
    """텍스트의 숫자+단위 토큰을 나온 순서대로 돌려준다. 시간 조각을 합치고, 말로 쓴 구간을 합친 뒤, 한쪽 경계를 단다.

    loose가 참이면 영문자 바로 뒤의 숫자('AC220V')도 읽는다. 근거 값으로 답의 값을 뒷받침할 때만 쓴다(답 쪽에는 쓰지 않는다)."""
    if _RULES_DISABLED:
        return ()
    text = text or ""
    return _bounds(text, _spoken_ranges(text, _merge_time(text, loose)))


def _spoken_ranges(text: str, tokens: tuple[UnitToken, ...]) -> tuple[UnitToken, ...]:
    """'30초 이상 60초 이하'·'30초에서 60초 사이'처럼 말로 쓴 구간을 구간 토큰 하나로 합친다(같은 통일 단위만)."""
    out: list[UnitToken] = []
    i = 0
    while i < len(tokens):
        first = tokens[i]
        second = tokens[i + 1] if i + 1 < len(tokens) else None
        merged_end = None
        if second is not None and first.unit == second.unit and not first.is_range and not second.is_range:
            gap = text[first.end:second.start]
            low_gap = _SPOKEN_LOW.fullmatch(gap)
            tail = (_SPOKEN_LOW_TAIL if low_gap else _SPOKEN_FROM_TAIL if _SPOKEN_FROM.fullmatch(gap) else None)
            tail_match = tail.match(text, second.end) if tail is not None else None
            if tail_match is not None:
                merged_end = tail_match.end()
        if merged_end is not None:
            lo, hi = sorted((first.low, second.low))
            out.append(UnitToken(first.unit, lo, hi, first.start, merged_end, first.numbers + second.numbers))
            i += 2
        else:
            out.append(first)
            i += 1
    return tuple(out)


def _bounds(text: str, tokens: tuple[UnitToken, ...]) -> tuple[UnitToken, ...]:
    """합쳐지지 않은 점 토큰에 '이상·이하·이내·미만·초과·최소·최대'가 붙으면 한쪽 경계로 바꾼다."""
    out: list[UnitToken] = []
    for token in tokens:
        if token.is_range:
            # 구간 뒤가 문턱이면('100 kPa 이상 150 kPa 이하이면 경고') 허용 범위가 아니다. 판정기가 구간으로 비교하도록
            # 구간 모양은 두고 표시만 단다
            out.append(replace(token, threshold=True) if _threshold_after(text, token.end) else token)
            continue
        bound = ""
        end = token.end
        ge = _BOUND_GE.match(text, token.end)
        le = _BOUND_LE.match(text, token.end)
        if (ge or le) and _threshold_after(text, (ge or le).end()):
            pass                              # 문턱('이상이면 정지', '이상에서는 정지')은 경계가 아니라 점이다
        elif ge:
            bound, end = "ge", ge.end()
        elif le:
            bound, end = "le", le.end()
        else:
            prefix = _PREFIX_BOUND.search(text[:token.start])
            if prefix and not _threshold_after(text, token.end):
                bound = "ge" if prefix.group(1) == "최소" else "le"
        out.append(UnitToken(token.unit, token.low, token.high, token.start, end, token.numbers,
                             compound=token.compound, bound=bound) if bound else token)
    return tuple(out)


def _merge_time(text: str, loose: bool = False) -> tuple[UnitToken, ...]:
    """원시 토큰을 뽑고 시간 조각(시간·분·초)을 한 토큰으로 합친다."""
    prims = _primitives(text, loose)
    merged: list[UnitToken] = []
    i = 0
    while i < len(prims):
        token, kind = prims[i]
        if kind in _RANK and not token.is_range:
            total, end, numbers, rank = token.low, token.end, list(token.numbers), _RANK[kind]
            parts = 1
            if kind == "h":
                half = _HALF.match(text, end)
                if half:
                    total, end, parts = total + 1800, half.end(), parts + 1
            j = i + 1
            while j < len(prims):
                nxt, nkind = prims[j]
                if (nkind in _RANK and not nxt.is_range and _RANK[nkind] < rank
                        and not text[end:nxt.start].strip()):
                    total, end, rank = total + nxt.low, nxt.end, _RANK[nkind]
                    numbers.extend(nxt.numbers)
                    parts += 1
                    j += 1
                else:
                    break
            token = UnitToken("초", total, total, token.start, end, tuple(numbers), compound=parts > 1)
            i = j
        else:
            i += 1
        merged.append(token)
    return tuple(merged)


def bare_numbers(text: str, tokens: tuple[UnitToken, ...] = ()) -> tuple[float, ...]:
    """단위 없이 적힌 숫자(표 칸 값 등). 단위 토큰 안의 숫자와 글자·한글에 바로 붙은 숫자는 뺀다."""
    out: list[float] = []
    for m in _BARE_NUMBER.finditer(text or ""):
        if any(t.start <= m.start() < t.end for t in tokens):
            continue
        out.append(_to_float(m.group(1)))
    return tuple(out)


def close(a: float, b: float, tol: float) -> bool:
    """상대 허용 오차 안에서 같은 값인가."""
    return abs(a - b) <= tol * max(abs(a), abs(b)) + 1e-9


def covers(outer: UnitToken, inner: UnitToken, tol: float, use_bound: bool = False) -> bool:
    """inner(값 또는 구간)가 outer(값 또는 구간) 안에 허용 오차까지 포함되는가.

    use_bound가 참이면 outer의 한쪽 경계("ge": 끝값 이상이면 됨, "le": 끝값 이하면 됨)를 뜻대로 쓴다. 기본은 거짓이라
    경계 토큰도 점으로 비교한다(판정기는 항상 이 기본값)."""
    if use_bound and outer.bound == "ge":
        return inner.low >= outer.low - abs(outer.low) * tol - 1e-9
    if use_bound and outer.bound == "le":
        return inner.high <= outer.high + abs(outer.high) * tol + 1e-9
    return (inner.low >= outer.low - abs(outer.low) * tol - 1e-9
            and inner.high <= outer.high + abs(outer.high) * tol + 1e-9)
