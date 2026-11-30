"""Find measured values, normalize their units, and classify measurement context.

The SAFE path compares *equivalent* measurements across document versions.
A normal operating value must not be compared with an alarm threshold, and
ranges with multiple endpoints must not conflict with an identical range.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import unicodedata
from collections.abc import Mapping


_NUMBER = r"[-+]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_UNIT = r"°[FC]|℃|℉|kgf/cm(?:²|2)|MPa|kPa|psi|bar|m³/h|m3/h|L/min|N·m|Nm|mm/s|rpm|Hz|sec|min|초|분|s|V|A"
# A number glued to a model code ('MEP-803A' is not 803 A) is not a measurement; '100-150 kPa' still is.
_VALUE = re.compile(rf"(?<![\w.])(?<![A-Za-z]-)({_NUMBER})\s*({_UNIT})(?![A-Za-z])", re.IGNORECASE)
# Paragraph/semicolon boundaries always reset the measurement label. A period
# permits chained continuation only when EACH following sentence explicitly
# describes an alarm/normal/shutdown threshold and has a compatible unit.
# Unrelated sentences and newly named measurement types break the chain.
_BLOCK_SECTION = re.compile(r"[;；\n!?…]+|\.{3,}")
_SENTENCE_SECTION = re.compile(r"。|(?<!\d)\.(?!\d)")
_SOFT_SECTION = re.compile(r"(?<!\d)[,，]|[,，](?!\d)")
# A bare "150 kPa" in another sentence is ambiguous, so it cannot inherit
# "압력" from the preceding sentence. A conditional predicate + safety state
# is required, including Korean post-unit constructions such as
# "150 kPa에서 경보" / "150 kPa에 도달하면 정지".
_SAFETY_STATE = r"경보|경고|알람|정상|차단|트립|정지"
_THRESHOLD_PREDICATE = (
    r"넘(?:으면|을\s*때)|초과|이상|이하|미만|"
    r"도달(?:하면|할\s*때)|되면|될\s*때"
)
_POST_UNIT_CONDITION = r"에서|에\s*도달하면|가\s*되면|이\s*되면|일\s*때|시"
# The same post-value condition as in _context ('100 kPa에서 경보', '100 kPa이면 정상').
_POST_VALUE_CONDITION = re.compile(r"\s*(?:에서|에\s*도달하면|가\s*되면|이\s*되면|이면|일\s*때|시)")
# A condition that ties the following state to the value right before it ('150 kPa 시 정지',
# '150 kPa에서 정지', '150 kPa 초과 시 정지', '150 kPa 도달 시 정지').
_BOUND_STATE_AFTER = re.compile(
    r"\s*(?:(?:초과|이상|이하|미만|도달)\s*)?(?:시(?:에는|에|는)?(?![가-힣])|(?:에서|에\s*도달하면|가\s*되면|이\s*되면|이면|일\s*때)(?:에는|에|는)?)\s*")
_THRESHOLD_FOLLOWUP = re.compile(
    rf"(?:{_THRESHOLD_PREDICATE}).{{0,35}}(?:{_SAFETY_STATE})|"
    rf"(?:{_SAFETY_STATE}).{{0,35}}(?:{_THRESHOLD_PREDICATE})|"
    rf"(?:{_UNIT})\s*(?:{_POST_UNIT_CONDITION}).{{0,35}}(?:{_SAFETY_STATE})",
    re.IGNORECASE,
)
# Industrial manuals often write just one unit at the end of a range:
# '압력 범위 100~150 kPa', where 100 must inherit kPa from 150.
_SHARED_UNIT_RANGE = re.compile(
    rf"(?<![\w.])(?P<first>{_NUMBER})\s*(?P<separator>[~∼～–—]|-)\s*"
    rf"(?P<last>{_NUMBER})\s*(?P<unit>{_UNIT})(?![A-Za-z])",
    re.IGNORECASE,
)
_DEFAULT_TERMS = (
    "압력", "온도", "전압", "전류", "진동", "회전수", "유량", "토크", "속도", "주파수", "시간"
)
_UNITS_BY_TERM = {
    "압력": {"kPa"}, "온도": {"°C"}, "전압": {"V"}, "전류": {"A"},
    "회전수": {"rpm"}, "유량": {"L/min"}, "토크": {"N·m"},
    "진동": {"mm/s", "Hz"}, "주파수": {"Hz"}, "시간": {"초"},
    "속도": {"rpm", "mm/s"},
}

# These are defaults for direct NumericFactExtractor use. The production rule
# bundle has the same groups; teams can extend a new versioned rule bundle
# changes. Keep measurement locations separate from operating/alarm states.
DEFAULT_QUALIFIER_GROUPS = {
    "운전값": ("정상", "운전", "기준", "상용"),
    "경보값": ("경보", "경고", "알람"),
    "상한": ("최대", "최고", "상한"),
    "하한": ("최소", "최저", "하한"),
    "설정값": ("설정", "목표"),
    "차단값": ("차단", "트립", "정지"),
    "흡입": ("흡입",),
    "토출": ("토출",),
    "입력": ("입력",),
    "출력": ("출력",),
    # An allowed limit is not an operating value: the allowed range normally
    # contains the operating range, so the two must not be compared (rules v3).
    "허용값": ("허용 범위", "허용"),
    "범위": ("범위",),
    # 정격값은 명판의 설계 기준이라 운전값과 다르게 적혀도 정상이다('정격 전류 5 A, 운전 전류 4 A').
    # 운전값 묶음에 넣으면 정격 5가 다른 문서의 '운전 전류 5 A'와 맞아 운전값 충돌(4 대 5)을 가린다(ISS-195 ④).
    # 규칙 묶음에 없어도 이 기본표가 합쳐지므로 규칙 v4에서도 적용된다.
    "정격값": ("정격",),
}
_LOCATION_GROUPS = frozenset(("흡입", "토출", "입력", "출력"))
# '허용 오차'·'허용 편차' name a tolerance, not an allowed limit. Rules v1/v2 put
# every '허용' in the 범위 bundle, so the tolerance stays there for any rule version.
_TOLERANCE_AFTER_ALLOWED = re.compile(r"\s*(?:오차|편차)")
_RANGE_SEPARATOR = re.compile(r"[~∼～–—-]")
# '150 kPa 초과 금지'·'150 kPa 이상에서 운전 금지'는 방향 단어가 붙어도 상한 문장이다.
_ALLOWED_LOWER_AFTER = re.compile(
    r"\s*(?:이상|초과)(?!\s*(?:에서|이면|하면|일\s*때|시|금지|불가|운전|사용|없|으로\s*운전))")
# 말로 쓴 범위(ISS-193): '100 kPa 이상 150 kPa 이하'·'100 kPa부터 150 kPa까지'·'100 kPa에서 150 kPa 사이'·
# '100 kPa와 150 kPa 사이'는 '100~150 kPa'와 같은 구간이다. (두 값 사이의 말, 두 번째 값 바로 뒤의 말)이
# 짝으로 맞을 때만 구간으로 본다. 둘 중 하나만 있으면('100 kPa 이상 150 kPa에서 경보') 예전처럼 따로 읽는다.
# '사이클'·'사이렌'의 '사이'는 닫는 말이 아니다.
# '100 kPa 이상, 150 kPa 이하'·'100 kPa 이상이고 150 kPa 이하이다'도 같은 구간이다(쉼표·'이고'·'이며'로 이어 씀).
# 예전에는 두 끝값이 따로 읽혀 '100~200 kPa' 안의 단일값 둘로 통과했다.
_SPOKEN_RANGE = (
    (re.compile(r"\s*(?:이상|초과)(?:이고|이며)?\s*[,，]?\s*"), re.compile(r"\s*(?:이하|미만)")),
    (re.compile(r"\s*(?:부터|에서)\s*"), re.compile(r"\s*(?:까지|사이(?!클|렌))")),
    (re.compile(r"\s*(?:와|과)\s*"), re.compile(r"\s*사이(?!클|렌)")),
)
# '압력을 100 kPa에서 150 kPa까지 (서서히) 올린다'·'… 높아지면'·'… 가압한다'는 범위가 아니라 값이 바뀌는
# 절차·변화 문장이다. 변화 동사는 활용형이 많아 목록으로 막기 어려우므로, 거꾸로 '까지' 뒤가 마디 끝이거나
# 정적인 말('유지'·'정상'·'이다' …)일 때만 범위로 본다. 짝을 짓지 않으면 예전 동작(따로 읽은 두 값)이다.
_STATIC_AFTER_UNTIL = re.compile(
    r"\s*까지(?:는|의|이다|입니다|이며|이고)?\s*(?:$|[(\[]|유지|운전|사용|정상|범위|허용|이내|이다|입니다|이며|이고)")
# 두 번째 값이 따로 읽어도 운전값·'범위'이거나 첫 값과 같은 상태일 때만 짝을 짓는다. '100 kPa에서 150 kPa 사이에서
# 경보'처럼 두 번째 값에만 경보·차단·상한 같은 자기 수식어가 붙으면 구간이 아니라 따로 읽은 두 값이다.
_SPOKEN_RANGE_SECOND_STATES = frozenset(("운전값", "범위"))


# A comma inside a spoken range ('100 kPa 이상, 150 kPa 이하') does not split the clause.
_SPOKEN_RANGE_OPEN_END = re.compile(
    rf"(?:{_UNIT})\s*(?:이상|초과)(?:이고|이며)?\s*$", re.IGNORECASE)
_SPOKEN_RANGE_CLOSE_START = re.compile(
    rf"\s*{_NUMBER}\s*(?:{_UNIT})\s*(?:이하|미만)", re.IGNORECASE)


# 'bare' (ISS-228 A-1) is kept narrow: a rated value is compared with it, so a value carrying any word the
# qualifier list does not know ('무부하 전류', '전원 전압', '베어링 온도', '측정 전류', '전류 6 A 이하') is not bare.
# Before the label only nothing or a device name ('모터 전류', '모터의 전류', 'MEP-803A 전류') may stand;
# between the label and the value only a particle or ':'; after the value no direction or tolerance.
_BARE_DEVICE = (r"(?:모터|펌프|전동기|압축기|송풍기|보일러|발전기|설비|장비|"
                r"[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*)(?:의)?")
_BARE_LOCATION = r"(?:흡입|토출|입력|출력)"
# Start, punctuation, a device name, then an optional measurement location ('흡입 압력', '모터 입력 전압').
_BARE_BEFORE_LABEL = re.compile(
    rf"(?:(?:^|[(\[:·,.])\s*|(?:^|[\s(\[:·,.]){_BARE_DEVICE}\s*)(?:{_BARE_LOCATION}\s*)?$|"
    rf"(?:^|[\s(\[:·,.]){_BARE_LOCATION}\s*$")
_BARE_BETWEEN = re.compile(r"\s*(?:은|는|이|가|의)?\s*[:=]?\s*")
_NOT_BARE_AFTER = re.compile(r"\s*(?:이하|미만|이상|초과|±|까지|부터|에서|정도|내외|이내)")


def _soft_clauses(sentence: str) -> list[str]:
    """Split a sentence at commas, keeping a spoken range's comma inside one clause."""
    clauses, begin = [], 0
    for comma in _SOFT_SECTION.finditer(sentence):
        if (_SPOKEN_RANGE_OPEN_END.search(sentence, begin, comma.start())
                and _SPOKEN_RANGE_CLOSE_START.match(sentence, comma.end())):
            continue
        clauses.append(sentence[begin:comma.start()])
        begin = comma.end()
    clauses.append(sentence[begin:])
    return clauses


def _state_without_location(context: str) -> str:
    """'흡입/범위' → '범위', '흡입' → '운전값' (위치만 있는 맥락은 그 위치의 운전값)."""
    rest = [part for part in context.split("/") if part not in _LOCATION_GROUPS]
    return "/".join(rest) or "운전값"


@dataclass(frozen=True)
class NumericFact:
    term: str
    value: float
    unit: str
    context: str = "운전값"
    # Assigned only to two endpoints visibly connected by a range separator
    # or written as a spoken range ('100 kPa 이상 150 kPa 이하', ISS-193).
    # compare=False preserves the legacy public NumericFact equality contract.
    range_id: int | None = field(default=None, compare=False, repr=False)
    # No qualifier at all ('전류 6 A', not '운전 전류 6 A'): an operating value that may also be
    # a rated value written without '정격' (ISS-228 A-1). compare=False keeps the equality contract.
    bare: bool = field(default=False, compare=False, repr=False)


@dataclass(frozen=True)
class _InheritedUnitValue:
    """A range start with no explicit unit; expose the match API used below."""

    position: int
    finish: int
    amount: str
    unit: str

    def start(self) -> int:
        return self.position

    def end(self) -> int:
        return self.finish

    def group(self, index: int) -> str:
        if index == 1:
            return self.amount
        if index == 2:
            return self.unit
        raise IndexError(index)


class NumericFactExtractor:
    def __init__(self, known_terms=None, qualifier_groups: Mapping[str, object] | None = None):
        self.known_terms = tuple(dict.fromkeys(
            unicodedata.normalize("NFC", str(t)) for t in (known_terms or _DEFAULT_TERMS)
        ))
        if qualifier_groups is not None and not isinstance(qualifier_groups, Mapping):
            raise ValueError("numeric_qualifier_groups must be an object")
        # A partial rule update must not silently discard measurement-location
        # distinctions (e.g. suction vs discharge).  Explicit overrides for a
        # particular group still take precedence over the built-in synonyms.
        source = dict(DEFAULT_QUALIFIER_GROUPS)
        if qualifier_groups is not None:
            source.update(qualifier_groups)
        groups = {}
        for group, synonyms in source.items():
            if not isinstance(group, str) or not isinstance(synonyms, (tuple, list)) or not all(
                isinstance(word, str) and word.strip() for word in synonyms
            ):
                raise ValueError("numeric qualifier groups need nonempty string lists")
            groups[group] = tuple(unicodedata.normalize("NFC", word) for word in synonyms)
        self.qualifier_groups = groups

    def normalize(self, value: float, unit: str) -> tuple[float, str]:
        val = float(value)
        key = unit.casefold()
        if key in ("분", "min"):
            return val * 60, "초"
        if key in ("s", "sec", "초"):
            return val, "초"
        if key in ("°f", "℉"):
            return (val - 32) * 5 / 9, "°C"
        if key in ("°c", "℃"):
            return val, "°C"
        if key == "mpa":
            return val * 1000, "kPa"
        if key in ("kgf/cm²", "kgf/cm2"):
            return val * 98.0665, "kPa"
        if key == "psi":
            return val * 6.894757293, "kPa"
        if key == "bar":
            return val * 100, "kPa"
        if key == "kpa":
            return val, "kPa"
        if key in ("m³/h", "m3/h"):
            return val * (1000 / 60), "L/min"
        if key == "l/min":
            return val, "L/min"
        if key in ("nm", "n·m"):
            return val, "N·m"
        if key == "mm/s":
            return val, "mm/s"
        if key == "rpm":
            return val, "rpm"
        if key == "hz":
            return val, "Hz"
        if key == "v":
            return val, "V"
        if key == "a":
            return val, "A"
        return val, unit

    def _context(self, section: str, start: int, end: int, number_start: int,
                 number_end: int, *, suffix_end: int, is_range: bool = False,
                 clause_start: int = 0, tolerance_follows: bool = False,
                 bare_out: list | None = None) -> str:
        # Qualifiers belong to the *current* measurement, never the previous
        # value. Post-value qualifiers are bounded by the next measurement.
        prefix_start = max(clause_start, start - 18)
        before = section[prefix_start:start]
        between = section[end:number_start] if end <= number_start else ""
        after = section[number_end:suffix_end]
        matches = []
        # 규칙 v4의 새 그룹(ISS-189): 규칙에 없으면 무영향. 알 수 없는 그룹의 기본값은 2(운전값과 같다)라 코드가 규칙보다 늦게
        # 배포돼도 예전 동작으로 돌아갈 뿐이다. 시험값·기동값·설계값은 가까운 운전 단어('시험 운전 압력')에 지도록 2로 둔다.
        priorities = {"경보값": 0, "차단값": 0, "상한": 0, "하한": 0, "효율점": 0,
                      "설정값": 1, "허용값": 1, "변화량": 1, "계기범위": 1, "정격값": 1,
                      "운전값": 2, "시험값": 2, "기동값": 2, "설계값": 2, "범위": 3}
        for group, words in self.qualifier_groups.items():
            for word in words:
                for part, offset in ((before, prefix_start), (between, end),
                                     (after, number_end)):
                    for found in re.finditer(re.escape(word), part, re.IGNORECASE):
                        absolute_start = offset + found.start()
                        absolute_end = offset + found.end()
                        distance = (number_start - absolute_end if absolute_end <= number_start
                                    else absolute_start - number_end if absolute_start >= number_end
                                    else 0)
                        matched_group = group
                        # '허용 오차'·'허용 편차' 자체, 또는 그 바로 뒤의 '범위'('허용 오차 범위')만 허용 오차다.
                        # 앞 값에 붙은 '허용 오차'가 뒤 값의 '범위'를 허용 오차로 만들지 않게 단어 단위로 본다.
                        tolerance = (
                            (group == "허용값" and
                             _TOLERANCE_AFTER_ALLOWED.match(section, absolute_end) is not None) or
                            (group == "범위" and
                             re.search(r"허용\s*(?:오차|편차)(?:\s*의|\s*\()?\s*$", section[:absolute_start])
                             is not None))
                        if tolerance:
                            matched_group = "범위"
                        matches.append((distance, -len(word), matched_group, tolerance))
        # In "150 kPa에서 경보하고 100 kPa에서 운전", the post-value
        # predicate is tied to that value; it outranks preceding states.
        post_states = []
        if re.match(r"\s*(?:에서|에\s*도달하면|가\s*되면|이\s*되면|이면|일\s*때|시)", after):
            for group, words in self.qualifier_groups.items():
                if group in _LOCATION_GROUPS or group in ("범위", "허용값"):
                    continue
                for word in words:
                    found = re.search(re.escape(word), after, re.IGNORECASE)
                    if found:
                        post_states.append((found.start(), group))
        locations = [m for m in matches if m[2] in _LOCATION_GROUPS]
        modifiers = [m for m in matches if m[2] not in _LOCATION_GROUPS]
        location = min(locations)[2] if locations else None
        # A strong qualifier in the same noun phrase overrides generic words
        # such as 기준 or 설정, but not a qualifier belonging to a previous value.
        chosen = min(modifiers, key=lambda m: (priorities.get(m[2], 2), m[0], m[1])) if modifiers else None
        state = chosen[2] if chosen else "운전값"
        # 이긴 '범위'가 허용 오차에서 왔는지(아래에서 구간을 운전값으로 합치지 않는다)
        tolerance_state = bool(chosen) and chosen[2] == "범위" and chosen[3]
        if post_states:
            # A clause can mention a *later* threshold after the current one:
            # '100 kPa이면 정상이며 경보는 150 kPa'.  The first post-value state
            # belongs to 100, regardless of later alarm-priority keywords.
            state = min(post_states, key=lambda item: item[0])[1]
            tolerance_state = False
        if state == "허용값" and not is_range:
            # A single allowed value is read as an upper limit. An explicit
            # direction or tolerance changes that (ISS-186): '허용 압력 50 kPa 이상'
            # is a lower limit; '허용 전압 220 V ±10%' (± anywhere around the value)
            # is a nominal value with tolerance, not a limit, and is kept apart
            # from both limits and tolerance sizes.
            if tolerance_follows or "±" in before or "±" in between or "±" in after:
                state = "공칭값"
            elif _ALLOWED_LOWER_AFTER.match(after):
                state = "하한"
        if is_range and state == "범위":
            # '압력 범위 100~150' and '압력 100~150' describe the same state.
            # The explicit separator or a spoken range ('100 kPa 이상 150 kPa 이하',
            # ISS-193), not the word 범위, marks an interval.
            # '허용' limits are the separate 허용값 bundle, never merged here.
            # A tolerance interval ('허용 오차 -5~+5 kPa', '허용 오차 -5 kPa 이상 +5 kPa 이하')
            # is a size, not an operating range: keep it apart from operating values.
            state = "허용오차" if tolerance_state else "운전값"
        if is_range and state != "범위":
            state += "/범위"
        if bare_out is not None:
            bare_out.append(chosen is None and not post_states and not is_range)
        return location if location and state == "운전값" else (f"{location}/{state}" if location else state)

    def _state_words(self):
        return [(group, word) for group, words in self.qualifier_groups.items()
                if group not in _LOCATION_GROUPS and group not in ("범위", "허용값")
                for word in words]

    def _has_state_word(self, section: str) -> bool:
        return any(word in section for _, word in self._state_words())

    def _header_state(self, sentence: str) -> str | None:
        """The state a sentence opens with for a list ('정지 값은 …', '경보 시 …', '정지 조건: …')."""
        for group, word in sorted(self._state_words(), key=lambda item: -len(item[1])):
            if re.match(r"\s*" + re.escape(word) + r"\s*(?:값|조건|시)\s*(?:은|는|에는|:)?\s",
                        sentence):
                return group
        return None

    @staticmethod
    def _values(section: str):
        """Explicit number+unit matches plus the first endpoint of a shared-unit range.

        Keep the extra token's span limited to the *number*, not the separator:
        this preserves the existing range-pair and qualifier algorithms.
        """
        values = list(_VALUE.finditer(section))
        for span in _SHARED_UNIT_RANGE.finditer(section):
            first_start, first_end = span.span('first')
            # Never infer a unit where the first endpoint already has one.
            if any(v.start() <= first_start < v.end() for v in values):
                continue
            values.append(_InheritedUnitValue(first_start, first_end,
                                              span.group('first'), span.group('unit')))
        return sorted(values, key=lambda value: value.start())

    @staticmethod
    def _labels(section: str, vocabulary):
        labels = []
        for term in vocabulary:
            for match in re.finditer(re.escape(term), section, re.IGNORECASE):
                labels.append((match.start(), match.end(), term))
        labels.sort(key=lambda item: item[0])
        return labels

    def discover_evidence_terms(self, texts) -> tuple[str, ...]:
        """Expose measured labels in evidence to SAFE and verification callers.

        Retain this API for KeyFactExtractor (introduced by server PR #47).
        It does not infer a label from numbers or units alone.
        """
        # Accept both a single document string and an iterable of strings.
        # Iterating directly over a str would produce one-character fragments
        # and silently report no evidence terms to downstream verification.
        if isinstance(texts, str):
            texts = (texts,)
        evidence = tuple(unicodedata.normalize("NFC", text).casefold() for text in texts)
        return tuple(term for term in self.known_terms
                     if any(term.casefold() in text for text in evidence))

    def extract_facts(self, text: str, terms) -> list[NumericFact]:
        requested = tuple(dict.fromkeys(unicodedata.normalize("NFC", str(t)) for t in terms))
        if not requested:
            return []
        text = unicodedata.normalize("NFC", text)
        facts = []
        next_range_id = 0
        vocabulary = tuple(dict.fromkeys((*self.known_terms, *requested)))

        for block in _BLOCK_SECTION.split(text):
            active_label = None
            for sentence in _SENTENCE_SECTION.split(block):
                clauses = _soft_clauses(sentence)
                sentence_labels = [label for section in clauses
                                   for label in self._labels(section, vocabulary)]
                # The previous sentence must establish ONE measurement label.
                # Each continuation sentence must independently state an
                # explicit threshold condition; chaining is never unconditional.
                from_prior_sentence = (
                    active_label
                    if not sentence_labels and active_label and
                    _THRESHOLD_FOLLOWUP.search(sentence)
                    else None
                )
                inherited_label = from_prior_sentence
                active_label = None
                has_explicit_fact = False
                has_inherited_fact = False
                header_state = self._header_state(sentence)
                for clause_index, section in enumerate(clauses):
                    labels = self._labels(section, vocabulary)
                    values = self._values(section)

                    def proximity(label, match):
                        start, end, _ = label
                        if end <= match.start():
                            return (match.start() - end, 0)
                        if start >= match.end():
                            return (start - match.end(), 1)
                        return (0, 0)

                    def unit_fits(label, match):
                        allowed = _UNITS_BY_TERM.get(label[2])
                        return allowed is None or self.normalize(1, match.group(2))[1] in allowed

                    if labels:
                        # '압력 100 kPa 경보 150 kPa 정지 온도 80 °C': 150 is nearer to '온도' but kPa is not a
                        # temperature unit, so it belongs to '압력' (it used to be dropped, ISS-153 N6 note).
                        # A label whose unit fits wins; with none fitting, the nearest label (dropped below).
                        nearest = [min(labels, key=lambda item: (not unit_fits(item, match),
                                                                 proximity(item, match)))
                                   for match in values]
                        # Range endpoints share a measurement label even if
                        # another label follows the first endpoint.
                        for j in range(1, len(values)):
                            if re.fullmatch(r"\s*[~∼～–—-]\s*", section[values[j - 1].end():values[j].start()]):
                                nearest[j] = nearest[j - 1]
                        inherited_label = labels[-1][2]
                    elif inherited_label:
                        # Comma clauses can omit the label. The beginning of
                        # this clause is a virtual position for qualifier search.
                        nearest = [(0, 0, inherited_label) for _ in values]
                    else:
                        continue

                    # Build range pairs from the *source separator* (or a spoken
                    # range, ISS-193), not from adjacency in the final facts list.
                    # Independently written scalars (even ones labelled 범위) are
                    # never joined across sentences, punctuation or missing/filtered values.
                    def pre_value_style(i, match):
                        """Is values[i]'s run of one measurement written state-before-value?

                        '압력 100 kPa 경보 150 kPa' can mean (100 normal, 150 alarm) or, read
                        state-after-value, (100 alarm, 150 …). Only the end of the run tells:
                        a state word after its last value ('… 150 kPa 정지', '… 정지됨') is the
                        state-after-value form, so states stay with the value before them.
                        Nothing there ('… 150 kPa', '… 150 kPa이다', or a state word that
                        belongs to the next label: '… 150 kPa 정지 온도 80 °C') is the
                        state-before-value form. A value followed by a condition
                        ('100 kPa에서 경보', '100 kPa이면') keeps its post-value state.
                        """
                        if _POST_VALUE_CONDITION.match(section, match.end()):
                            return False
                        run = [k for k in range(len(values)) if nearest[k] == nearest[i]]
                        last = values[max(run)]
                        if max(run) == i:
                            return False
                        end = last.end()
                        label_after = min((ls for ls, _, _ in labels if ls >= end), default=len(section))
                        value_after = (values[max(run) + 1].start() if max(run) + 1 < len(values)
                                       else len(section))
                        tail = section[end:min(label_after, value_after)]
                        if label_after < value_after:
                            # A state word right before the next label belongs to that label.
                            for words in self.qualifier_groups.values():
                                for word in words:
                                    found = re.search(r"(?:^|\s)(" + re.escape(word) + r")\s*$", tail)
                                    if found:
                                        tail = tail[:found.start(1)]
                        # '… 150 kPa 시 정지'·'… 150 kPa에서 정지'·'… 150 kPa 초과 시 정지': a state tied to the
                        # last value by a condition is that value's own state, not the state-after-value
                        # form for the whole run (ISS-228 B-1: it read 100 as 경보값, a false conflict with
                        # '… 150 kPa' and a miss against '정상 압력 120 kPa').
                        bound = _BOUND_STATE_AFTER.match(tail)
                        if bound:
                            tail = tail[bound.end():]
                            for _, word in sorted(self._state_words(), key=lambda item: -len(item[1])):
                                if tail.startswith(word):
                                    tail = tail[len(word):]
                                    break
                        return not any(word in tail
                                       for group, words in self.qualifier_groups.items()
                                       if group not in _LOCATION_GROUPS
                                       for word in words)

                    def value_context(i, match, is_range, bare_out=None):
                        """The context of values[i] read on its own (is_range: as a range's first endpoint)."""
                        start, end, _term = nearest[i]
                        next_label = min((label_start for label_start, _, _ in labels
                                          if label_start >= match.end()), default=len(section))
                        next_value = values[i + 1].start() if i + 1 < len(values) else len(section)
                        # If a range follows, allow its second endpoint
                        # but stop at the next *label* and measurement.
                        suffix_end = min(next_label, next_value)
                        if next_label < len(section):
                            # A qualifier immediately preceding the next
                            # measurement label belongs to that label.
                            tail = section[match.end():next_label]
                            for words in self.qualifier_groups.values():
                                for word in words:
                                    found = re.search(r"(?:^|\s)(" + re.escape(word) + r")\s*$", tail)
                                    if found:
                                        suffix_end = min(suffix_end, match.end() + found.start(1))
                        if i + 1 < len(values) and next_value < next_label:
                            # '하한 50 kPa 상한 150 kPa': a 상한/하한 word right before the next
                            # value belongs to that value, not to this one. Other state words
                            # ('압력 100 kPa 경보 150 kPa') do so too when the run is written
                            # state-before-value (ISS-153 N6, see pre_value_style).
                            tail = section[match.end():next_value]
                            moved = (self.qualifier_groups if pre_value_style(i, match)
                                     else ("상한", "하한"))
                            for g in moved:
                                if g in _LOCATION_GROUPS:
                                    continue
                                for word in self.qualifier_groups.get(g, ()):
                                    found = re.search(r"(?:^|\s)(" + re.escape(word) + r")\s*$", tail)
                                    if found:
                                        suffix_end = min(suffix_end, match.end() + found.start(1))
                        # The previous measurement is a hard left boundary.
                        prior_end = values[i - 1].end() if i else 0
                        prior_label_end = max((le for ls, le, _ in labels
                                               if ls < start and le <= start), default=0)
                        clause_start = max(prior_end, prior_label_end if prior_end else 0)
                        # '220 V, ±10%': the tolerance sits in the next clause.
                        tolerance_follows = (
                            i + 1 == len(values) and clause_index + 1 < len(clauses) and
                            re.match(r"\s*±", clauses[clause_index + 1]) is not None)
                        return self._context(section, start, end, match.start(), match.end(),
                                             suffix_end=suffix_end, is_range=is_range,
                                             clause_start=clause_start,
                                             tolerance_follows=tolerance_follows,
                                             bare_out=bare_out)

                    def spoken_range(i, first, second):
                        """values[i]·values[i+1] written as '100 kPa 이상 150 kPa 이하' and the like (ISS-193)."""
                        between = section[first.end():second.start()]
                        if not any(link.fullmatch(between) and closing.match(section, second.end())
                                   for link, closing in _SPOKEN_RANGE):
                            return False
                        if (re.match(r"\s*까지", section[second.end():]) and
                                not _STATIC_AFTER_UNTIL.match(section, second.end())):
                            return False
                        # Both endpoints must pass the label-distance filter below. Otherwise
                        # one endpoint would be left alone with a range_id ('incomplete').
                        if labels and any(proximity(nearest[k], v)[0] > 35
                                          for k, v in ((i, first), (i + 1, second))):
                            return False
                        second_state = _state_without_location(value_context(i + 1, second, False))
                        first_state = _state_without_location(value_context(i, first, False))
                        # 상한·하한끼리는 짝을 짓지 않는다: '최소 100 kPa 이상 200 kPa 이하'를 하한 구간으로
                        # 묶으면 한계 검사(ISS-186)를 받지 못한다(상한·하한 구간의 한계 검사는 아직 없음).
                        return second_state in _SPOKEN_RANGE_SECOND_STATES or (
                            second_state == first_state and first_state not in ("상한", "하한"))

                    range_ids = {}
                    pair_index = 0
                    while pair_index + 1 < len(values):
                        first, second = values[pair_index:pair_index + 2]
                        first_unit = self.normalize(1, first.group(2))[1]
                        second_unit = self.normalize(1, second.group(2))[1]
                        same = nearest[pair_index] == nearest[pair_index + 1] and first_unit == second_unit
                        joined = same and (
                            re.fullmatch(r"\s*[~∼～–—-]\s*", section[first.end():second.start()])
                            or spoken_range(pair_index, first, second))
                        if joined:
                            next_range_id += 1
                            range_ids[pair_index] = next_range_id
                            range_ids[pair_index + 1] = next_range_id
                            pair_index += 2
                        else:
                            pair_index += 1

                    for i, match in enumerate(values):
                        start, end, term = nearest[i]
                        distance, _ = proximity((start, end, term), match)
                        if term not in requested or (labels and distance > 35):
                            continue
                        value, unit = self.normalize(float(match.group(1).replace(",", "")),
                                                     match.group(2))
                        allowed = _UNITS_BY_TERM.get(term)
                        if allowed is not None and unit not in allowed:
                            continue
                        range_pair = i in range_ids
                        # A range's right endpoint shares the first endpoint's
                        # measurement context, regardless of the next label.
                        previous_is_range = (
                            i > 0 and i in range_ids and
                            range_ids.get(i - 1) == range_ids[i]
                        )
                        bare_out = []
                        if previous_is_range:
                            # Read this range's own first endpoint, never facts[-1]: that may be
                            # another measurement when the first endpoint was dropped above.
                            context = value_context(i - 1, values[i - 1], True)
                        else:
                            context = value_context(i, match, range_pair, bare_out)
                        if (header_state and clause_index > 0 and context == "운전값"
                                and labels and not section[:labels[0][0]].strip()
                                and not self._has_state_word(section)):
                            # '정지 값은 온도 90 ℃, 진동 11.2 mm/s이다': the heading state covers the
                            # later comma items that name no state of their own (ISS-153 N6 note).
                            # An item opening with any other word ('평상시 온도 80 °C') may name its own
                            # state in words outside the list, so it keeps its reading.
                            context = header_state
                        label_start, label_end, _ = nearest[i]
                        bare = ((context == "운전값" or context in _LOCATION_GROUPS) and bool(bare_out) and bare_out[0]
                                and label_end <= match.start()
                                and _BARE_BEFORE_LABEL.search(section[:label_start]) is not None
                                and _BARE_BETWEEN.fullmatch(section[label_end:match.start()]) is not None
                                and not _NOT_BARE_AFTER.match(section, match.end()))
                        facts.append(NumericFact(term, value, unit, context, range_ids.get(i), bare))
                        if labels:
                            has_explicit_fact = True
                        elif from_prior_sentence and term == from_prior_sentence:
                            has_inherited_fact = True
                # Preserve the anchor across a chain ONLY if every sentence
                # qualified above and actually yielded a compatible numeric
                # fact. A missing/unrelated sentence or new type breaks it.
                distinct = {label[2] for label in sentence_labels}
                if has_explicit_fact and len(distinct) == 1:
                    active_label = next(iter(distinct))
                elif has_inherited_fact and not distinct:
                    active_label = from_prior_sentence
        return facts


