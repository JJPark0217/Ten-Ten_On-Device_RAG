"""Find equipment, document version and measurement words in a question."""
from __future__ import annotations
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from typing import NamedTuple
from ..domain.objects import QueryMeta

_VERSION = re.compile(r"(?<![\w.])(?:v\s*|버전\s*|version\s*)(\d+(?:\.\d+)*)\b", re.IGNORECASE)
_VERSION_SUFFIX = re.compile(r"(?<!\d)(\d+(?:\.\d+)*)\s*판\b")
# Alphanumeric tokens can be alarms, sensors or standards, not only models.
_EQUIPMENT_ID = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z]{2,}[ _-]?\d+[A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
# 펌프·모터 밖의 흔한 설비도 'N번 X'·'X N호기'로 부른다('2번 컨베이어', '냉각탑 2호기'). 목록에 없으면 장비 코드로
# 읽히지 않아 다른 호기 문서로 그냥 답한다(ISS-170 주변, #48 P3·ISS-194와 같은 종류).
# '팬'은 한 글자라 '2번 스팬'처럼 다른 낱말 끝에 걸려 넣지 않는다.
_DEVICE_KINDS = (r"(?:펌프|모터|압축기|밸브|컨베이어|냉각탑|송풍기|블로워|블로어|보일러|발전기|터빈|탱크|히터|"
                 r"열교환기|교반기|크레인)")
_DEVICE_UNITS = r"(?:호기|호|번)"
# Particles (and the copula) that may follow a Korean device code ('2번 펌프는', '펌프 2호기이다'). Any other
# Hangul right after it makes another thing: '2번 펌프실' is a pump room, '펌프 2호기실' a room, '펌프 2번째' an order.
# A particle counts only as a whole word: '2번 탱크로리'·'2번 펌프로터' start with '로' but are other things.
_PARTICLES_AFTER_CODE = (r"(?:은|는|이|가|을|를|의|에|와|과|도|로|으로|만|까지|부터|보다|처럼|및|랑|하고|"
                         r"마다|조차|밖에|에서|에는|에도|에서는|에서도|에게|로는|으로는|로서|으로서|로부터|으로부터|"
                         r"와는|과는|와의|과의|로의|으로의|만은|까지는|부터는|이다|이며|이고|이나|이면|이므로|이란|"
                         r"이라|이라는|이라도|이었다|였다|입니다|인)")
_NOT_CODE_AFTER = rf"(?!(?!{_PARTICLES_AFTER_CODE}(?![가-힣]))[가-힣])"
# The words before the kind ('급수펌프 2호기') are found by _device_name_words, not by this pattern.
# Number first, the name words are glued to the kind ('2호기 급수펌프'). The question side reads a code the same
# way the evidence side confirms it: '2번 펌프실'·'2번 탱크로리' are not the code '2번 펌프'·'2번 탱크'.
_KOREAN_EQUIPMENT_ID = re.compile(
    rf"(?:(?P<kind>{_DEVICE_KINDS})\s*\d+\s*{_DEVICE_UNITS}|"
    rf"\d+\s*{_DEVICE_UNITS}\s*[가-힣]{{0,20}}?{_DEVICE_KINDS}){_NOT_CODE_AFTER}"
)
# A whole number-first code with its glued name words ('2호기 급수펌프').
_NUMBER_FIRST_CODE = re.compile(
    rf"(?P<number>\d+)\s*(?P<unit>{_DEVICE_UNITS})\s*(?P<words>[가-힣]{{0,20}}?)(?P<kind>{_DEVICE_KINDS})")
# These prefixes describe voltage, ingress protection or a version, not a device ID.
_NON_EQUIPMENT_PREFIXES = {"ac", "dc", "ip", "version", "ver", "model", "type", "kpa", "mpa", "led", "step"}
# A unit written before its value with a space ('rpm 1800', 'bar 10') is a measurement (ISS-153 N4).
# A range after the unit ('rpm 1500-1800') is still a measurement. Joined or hyphenated forms
# ('RPM1800', 'BAR-01', 'PSI-200') or extra letters ('bar 10A') can be real sensor or alarm codes, so
# they stay unknown codes.
_UNIT_BEFORE_VALUE = re.compile(r"(?:rpm|k?hz|kwh?|m?bar|psig?)\s+\d+(?:-\d+)?", re.IGNORECASE)

# Korean device names (ISS-194). The words before the kind are part of the name, glued or spaced alike:
# '급수펌프 2호기' = '급수 펌프 2호기', '보조 급수 펌프 2호기' = '보조급수펌프 2호기', and '진공펌프 2호기' is
# another device. Short word lists (not a dictionary) tell which spaced words are not name words:
# - sure: adverbs, time and order words, connectives, question words, a few particles ('부터', '까지'),
#   a sentence or field start ('. ', ': ', the text start): '먼저 펌프 2호기', '점검 후 펌프 2호기'
# - unsure: pointing words ('해당 펌프', '이 펌프'), words ending in a particle or an ending
#   ('급수를 공급하는 펌프', '밸브를 닫고 펌프', but also the real name '하수도 펌프'), words with Latin
#   letters or digits ('A동'), a comma, a bracket or a line break before the kind, a Hangul bracket right
#   after the number ('펌프 2호기(급수용)'), and a bracket around the number that does not close right after.
#   An unsure word may hide another device's name.
_KOREAN_DEVICE = re.compile(
    rf"(?P<kind>{_DEVICE_KINDS})[\s._-]*(?:(?P<open>[(\[])[\s._-]*)?(?:제[\s._-]*)?(?P<number>\d+)[\s._-]*"
    rf"(?P<unit>{_DEVICE_UNITS})(?![A-Za-z0-9]){_NOT_CODE_AFTER}")
# Number first ('2호기 진공펌프'): a glued name word only.
_KOREAN_DEVICE_NUMBER_FIRST = re.compile(
    rf"(?<![0-9])(?P<number>\d+)[\s._-]*{_DEVICE_UNITS}[\s._-]*(?P<words>[A-Za-z0-9가-힣一-鿿]{{0,20}}?)"
    rf"(?P<kind>{_DEVICE_KINDS})")
_NOT_NAME_WORDS = frozenset((
    "먼저", "우선", "일단", "그다음", "이어서", "이후", "그후", "이전", "전", "후", "뒤", "중", "중인", "시", "때",
    "이때", "그때", "동안", "즉시", "바로", "곧", "다시", "또", "또는", "및", "그리고", "그러면", "그럼", "그래서",
    "그런데", "근데", "하지만", "그러나", "또한", "따라서", "그러므로", "단", "만약", "만일", "경우", "필요시",
    "혹시", "반드시", "꼭", "절대", "항상", "늘", "자주", "가끔", "계속", "자꾸", "이미", "아직", "처음", "마지막",
    "최근", "요즘", "오늘", "어제", "내일", "지금", "방금", "방금전", "아까", "이따", "현재", "오전", "오후", "아침",
    "저녁", "매일", "매번", "이번", "저번", "지난번", "갑자기", "그냥", "좀", "제발", "빨리", "함께", "같이", "모두",
    "전부", "전체", "직접", "특히", "주로", "보통", "즉", "등", "안", "못", "아니", "이상", "이하", "고장난", "멈춘",
    "꺼진", "켜진", "왜", "언제", "어디", "무슨", "어느", "어떤", "뭐", "어떻게", "얼마나", "몇", "왜케", "어케"))
_POINTING_WORDS = frozenset((
    "이", "그", "저", "해당", "본", "각", "동", "위", "아래", "상기", "하기", "다음", "이런", "그런", "저런", "이러한",
    "그러한", "같은", "다른", "모든", "각종", "각각", "나머지", "기타", "우리", "저희", "새", "옛날", "여기", "거기",
    "저기", "첫번째"))
# Glued in front only these point at a device ('해당펌프'); '본펌프'·'동펌프' may be names (main, east).
_GLUED_POINTING = frozenset(("이", "그", "저", "해당"))
# Particles after which the device is not described ('어제부터 펌프 2호기').
_NOT_NAME_SUFFIXES = ("부터", "까지", "에게", "한테", "마다")
# Particles and endings that may describe the device or end a real name: unsure, not a name word.
# '인' is left out: '메인 펌프' is a name.
_NOT_NAME_ENDINGS = (*"은는을를의에와과도로서고며면한된할던게히난진춘",
                     "으로", "에서", "처럼", "보다", "하면", "되면", "지면", "으면", "하고", "해서", "하여", "되어",
                     "하며", "하는", "되는", "있는", "없는")
# Punctuation after which a device name starts a sentence or a field. A comma (lists), a bracket or a
# line break may follow a heading or another device's name instead.
_SURE_STOPS = ".;:!?。"
_BRACKET_AFTER = re.compile(r"\s*[(\[]\s*[가-힣]")
_BRACKET_CLOSE = re.compile(r"\s*[)\]]")
_MAX_NAME_WORDS = 3
_LOOKBACK = 64


# Why a mention without name words is unsure. A heading for the kind ('■ 급수펌프 운전') may name it only
# when the reason is the layout or a pointing or ending word ('1) 펌프', '이 펌프', '밸브를 닫고 펌프'), not
# a word ending in '의' ('진공 계통의 펌프'), a word with Latin letters or digits, a bracket or the lookback.
_HEADING_MAY_NAME = frozenset(("pointing", "ending", "break", "punct"))
# Section marks at the start of a line ('■', '#', '3.2', '2.', '가.', '제3장').
_SECTION_MARK = r"(?:[■□◆◇▶▷►#]+|(?:\d+(?:\.\d+)+\.?|\d+\.|[가-하]\.|제[ \t]*\d+[ \t]*[장절])(?=[ \t]))"
_SECTION_LINE = re.compile(rf"[ \t]*{_SECTION_MARK}")
# A heading line: the kind's name bare or after a section mark ('급수펌프 정지 절차', '■ 급수펌프 운전').
_HEADING_LEAD = re.compile(rf"[ \t]*(?:{_SECTION_MARK}[ \t]*)?")
# Item marks ('1)', '(1)', '가)', '①', '-', '•'): a heading governs the line right below it and the run of item
# lines that follows it; any other line ends it ('진공 장치 정지 절차', '[진공 장치]', '※ 진공 장치').
_ITEM_LINE = re.compile(r"[ \t]*(?:\d+\)|\(\d+\)|[가-하]\)|\([가-하]\)|[①-⑳]|[-–—•·*])")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


class KoreanDeviceName(NamedTuple):
    words: str      # name words before the kind with spaces removed ('급수', '보조급수'), or ''
    sure: bool      # with no name words: whether nothing before could be another device's name
    kind: str
    number: str
    unit: str
    start: int
    end: int
    joined: str     # name words when a line break counts as a space ('보조 급수\n펌프')
    why: str        # with no name words and not sure: why ('pointing', 'ending', 'of', 'label', ...)


class _NameWords(NamedTuple):
    words: str
    sure: bool
    start: int
    why: str


def _is_name_char(ch: str) -> bool:
    return "가" <= ch <= "힣" or "一" <= ch <= "鿿" or (ch.isascii() and ch.isalnum())


def _is_word(word: str) -> bool:
    return all("가" <= ch <= "힣" or "一" <= ch <= "鿿" for ch in word)


def _stop_before(text: str, at: int) -> tuple[bool, str]:
    """Whether a name surely does not go on past the character before at, and why not if unsure."""
    if at == 0 or text[at - 1] in _SURE_STOPS:
        return True, ""
    return False, "bracket" if text[at - 1] in "([" else "punct"


def _device_name_words(text: str, kind_start: int, question: bool = False) -> _NameWords:
    """Name words right before the kind word at kind_start, whether 'no name words' is sure, and the start.

    In a question a line break is only a space; in evidence it may follow a heading, so it ends the name.
    """
    floor = max(0, kind_start - _LOOKBACK)
    start = kind_start
    while start > floor and _is_name_char(text[start - 1]):
        start -= 1
    if start == floor and floor > 0:
        return _NameWords("", False, kind_start, "window")
    parts = []
    if start < kind_start:
        glued = text[start:kind_start]
        if glued in _GLUED_POINTING:
            return _NameWords("", False, kind_start, "pointing")
        parts.append(glued)
    sure, why = True, ""
    while len(parts) < _MAX_NAME_WORDS:
        gap = start
        while gap > floor and text[gap - 1].isspace():
            gap -= 1
        if gap == floor and floor > 0:
            sure, why = False, "window"
            break
        if gap == start:
            sure, why = _stop_before(text, start)
            break
        if not question and ("\n" in text[gap:start] or "\r" in text[gap:start]):
            sure, why = False, "break"
            break
        begin = gap
        while begin > floor and _is_name_char(text[begin - 1]):
            begin -= 1
        word = text[begin:gap]
        if not word:
            sure, why = _stop_before(text, begin)
            break
        if begin == floor and floor > 0:
            sure, why = False, "window"
            break
        if not _is_word(word):
            sure, why = False, "label"
            break
        if word in _NOT_NAME_WORDS or word.endswith(_NOT_NAME_SUFFIXES):
            break
        if word in _POINTING_WORDS:
            sure, why = False, "pointing"
            break
        if word.endswith(_NOT_NAME_ENDINGS):
            sure, why = False, "of" if word.endswith("의") else "ending"
            break
        parts.append(word)
        start = begin
    return _NameWords("".join(reversed(parts)), sure, start, why)


def korean_device_names(text: str, question: bool = False) -> Iterator[KoreanDeviceName]:
    """Every name-first Korean device name in text ('급수 펌프 2호기', '펌프 제2호기')."""
    for match in _KOREAN_DEVICE.finditer(text):
        kind_start = match.start("kind")
        found = _device_name_words(text, kind_start, question)
        sure, why = found.sure, found.why
        joined = found.words if question else _device_name_words(text, kind_start, True).words
        # A bracket may name it after the number ('펌프 2호기(급수용)', '펌프 (2호기, 진공용)').
        if not found.words and (_BRACKET_AFTER.match(text, match.end())
                                or (match.group("open") and not _BRACKET_CLOSE.match(text, match.end()))):
            sure, why = False, "bracket"
        yield KoreanDeviceName(found.words, sure, match.group("kind"), match.group("number"), match.group("unit"),
                               found.start, match.end(), joined, why)


def _line_start(text: str, at: int) -> int:
    return max(text.rfind("\n", 0, at), text.rfind("\r", 0, at)) + 1


def _kind_name_words(text: str, kind: str) -> tuple[set[str], dict[int, str]]:
    """Name words given in text to this device kind anywhere, and in headings by where their line starts.

    A heading names the kind without a number at the start of a line ('■ 급수펌프 운전', '급수펌프 정지 절차');
    '■ 급수펌프실 점검' and '■ 급수펌프 2호기' are not. A text that names the kind in more than one way is
    blocked by the 'anywhere' set.
    """
    anywhere, headings = set(), {}
    for match in re.finditer(re.escape(kind), text):
        found = _device_name_words(text, match.start())
        if not found.words:
            continue
        anywhere.add(found.words)
        after = text[match.end():match.end() + 1]
        if after and ("가" <= after <= "힣" or re.match(r"[ \t._(\[-]*(?:제[ \t]*)?\d", text[match.end():])):
            continue
        line = _line_start(text, found.start)
        if not _HEADING_LEAD.fullmatch(text, line, found.start):
            continue
        # A line without a section mark is a heading only if it is not a sentence ('급수펌프 정지 절차').
        end = _LINE_BREAK.search(text, found.start)
        if not _SECTION_LINE.match(text, line) and text[line:end.start() if end else len(text)].rstrip().endswith(
                (".", "。", "!", "?", "다")):
            continue
        headings[line] = found.words
    return anywhere, headings


def _heading_above(text: str, line: int, headings: dict[int, str]) -> str | None:
    """Name words of the heading that governs the line starting at line, if any."""
    starts = [0, *(match.end() for match in _LINE_BREAK.finditer(text, 0, line))]
    if len(starts) < 2:
        return None
    if starts[-2] in headings:
        return headings[starts[-2]]
    if not _ITEM_LINE.match(text, line):
        return None
    for start in reversed(starts[:-1]):
        if start in headings:
            return headings[start]
        if not _ITEM_LINE.match(text, start):
            return None
    return None


def _number_first_names(text: str, kind: str, number: str) -> Iterator[str]:
    """Glued name words of number-first mentions ('2호기 진공펌프') of this kind and number.

    The number of a name-first mention is not one: '진공펌프 1호기 급수펌프 2호기' has no '1호기 급수펌프'.
    """
    taken = {match.start("number") for match in _KOREAN_DEVICE.finditer(text)}
    for match in _KOREAN_DEVICE_NUMBER_FIRST.finditer(text):
        if (match.group("kind") == kind and match.group("number") == number
                and match.start("number") not in taken):
            yield match.group("words")


def korean_device_in_texts(code: str, texts: Iterable[str]) -> bool | None:
    """Whether the evidence texts name the same Korean device as code; None if code is not one.

    A code without name words ('펌프 2호기') needs a mention without name words: '진공펌프 2호기' or
    '급수 펌프 2호기' may be another pump 2. A code with name words ('급수펌프 1호기') is confirmed by
    - a mention with the same name words, glued, spaced, across a line break or number first, or
    - a mention without name words in a text whose headings name the kind only so ('■ 급수펌프 운전\n1) 펌프
      1호기') and which gives the kind no other name, unless a word ending in '의', a label or a bracket
      comes with the mention, or
    - a mention surely without name words, when no mention of that kind and number (any unit, number first
      too) has other name words, unsure words, or another name for the kind in its text.
    """
    names = list(korean_device_names(code, question=True))
    if not names or names[-1].end != len(code):
        return None
    asked = names[-1]

    def unit_ok(name):
        return name.unit == asked.unit or (asked.unit == "호" and name.unit == "호기")

    found = [(text, [name for name in korean_device_names(text)
                     if name.kind == asked.kind and name.number == asked.number]) for text in texts]
    if not asked.words:
        return any(not name.words and unit_ok(name) for _, mentions in found for name in mentions)
    weak = blocked = False
    for text, mentions in found:
        anywhere, headings = _kind_name_words(text, asked.kind) if mentions else (set(), {})
        for name in mentions:
            # A heading on the line right above, or above a run of items, governs ('급수펌프 정지 후 진공 라인에서
            # 펌프 2호기' is one sentence; in '■ 급수펌프 운전 … 진공 장치 … 1) 펌프 2호기' it does not reach).
            heading = _heading_above(text, _line_start(text, name.start), headings)
            if asked.words in (name.words, name.joined):
                if unit_ok(name):
                    return True
            elif name.words or anywhere - {asked.words}:
                blocked = True
            elif heading == asked.words and (name.sure or name.why in _HEADING_MAY_NAME):
                if unit_ok(name):
                    return True
            elif not name.sure:
                blocked = True
            elif unit_ok(name):
                weak = True
        for words in _number_first_names(text, asked.kind, asked.number):
            if words == asked.words:
                return True
            if words:
                blocked = True
    return weak and not blocked


class QueryMetadataExtractor:
    MEASURED_TERMS = ("압력", "온도", "전압", "전류", "진동")

    def __init__(self, equipment: Mapping[str, object] | None = None, measured_terms=None):
        # Keys can be official names; values can be aliases or alias lists.
        self.equipment = dict(equipment or {})
        self.measured_terms = tuple(measured_terms) if measured_terms is not None else self.MEASURED_TERMS

    def _found_equipment(self, text: str):
        found = []
        for official, entry in self.equipment.items():
            aliases = entry.get("aliases", []) if isinstance(entry, dict) else entry
            if aliases is None:
                aliases = []
            if isinstance(aliases, str):
                aliases = [aliases]
            for alias in (str(official), *(str(item) for item in aliases)):
                if not alias:
                    continue
                expression = (r"(?<![A-Za-z0-9_-])" + re.escape(alias) + r"(?![A-Za-z0-9_-])"
                              if re.search(r"[A-Za-z0-9]", alias) else re.escape(alias))
                for match in re.finditer(expression, text, re.IGNORECASE):
                    found.append((match.start(), match.end(), str(official)))
        return found

    def _unknown_codes(self, text: str, known) -> tuple[str, ...]:
        candidates = [
            (match.start(), match.end(), match.group(1))
            for match in _EQUIPMENT_ID.finditer(text)
            if re.match(r"[A-Za-z]+", match.group(1)).group().casefold()
            not in _NON_EQUIPMENT_PREFIXES
            and not _UNIT_BEFORE_VALUE.fullmatch(match.group(1))
        ]
        for match in _KOREAN_EQUIPMENT_ID.finditer(text):
            start = match.start()
            if match.group("kind") is not None:
                start = _device_name_words(text, match.start("kind"), question=True)[2]
            candidates.append((start, match.end(), text[start:match.end()]))
        # A token mentioned inside a recognized official name or alias is
        # not unknown. In particular, the aliases for MEP-803A include 803A.
        return tuple(dict.fromkeys(raw for start_at, end_at, raw in candidates
                                   if not any(start <= start_at and end_at <= end
                                              for start, end, _ in known)))

    def unresolved_equipment(self, question: str) -> tuple[str, ...]:
        """Backward-compatible diagnostic for codes and multiple known models.

        This is NOT a list to pass into the vector-store equipment filter.
        """
        text = unicodedata.normalize("NFC", question)
        known = self._found_equipment(text)
        unknown = self._unknown_codes(text, known)
        if unknown:
            return unknown
        names = tuple(dict.fromkeys(official for _, _, official in known))
        return names if len(names) > 1 else ()

    def extract(self, question: str) -> QueryMeta:
        text = unicodedata.normalize("NFC", question)
        version_match = _VERSION.search(text) or _VERSION_SUFFIX.search(text)
        version = version_match.group(1) if version_match else None
        known = self._found_equipment(text)
        # Longest official alias wins when several aliases refer to one device.
        found_equipment = max(known, key=lambda item: item[1] - item[0])[2] if known else None
        unknown_codes = self._unknown_codes(text, known)
        words = tuple(term for term in self.measured_terms if unicodedata.normalize("NFC", term) in text)
        return QueryMeta(equipment=found_equipment, version=version,
                         measured_terms=tuple(dict.fromkeys(words)), unknown_codes=unknown_codes)
