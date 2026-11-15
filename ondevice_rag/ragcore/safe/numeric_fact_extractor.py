"""Find measured values near their labels and normalize common units."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


_VALUE = re.compile(
    r"(?<![\w.])([-+]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+))\s*"
    r"(°[FC]|℃|℉|kPa|psi|bar|m³/h|m3/h|L/min|N·m|Nm|mm/s|rpm|Hz|sec|min|초|분|s|V|A)"
    r"(?![A-Za-z])", re.IGNORECASE,
)
_SECTION = re.compile(r"(?<!\d)[,，]|[,，](?!\d)|[;；\n。!?…]+|\.{3,}")
# Qualifiers distinguish normal operating pressure from alarm/setpoint pressure.
_QUALIFIER = re.compile(
    r"(?:경보|경고|정상|기준|최대|최소|상한|하한|설정|목표|운전|허용|차단|안전|흡입|토출|출력|입력)$"
)
_DEFAULT_TERMS = (
    "압력", "온도", "전압", "전류", "진동", "회전수", "유량", "토크", "속도", "주파수", "시간"
)
# A unit helps reject pairs that are clearly about a different quantity.
_UNITS_BY_TERM = {
    "압력": {"kPa"}, "온도": {"°C"}, "전압": {"V"}, "전류": {"A"},
    "회전수": {"rpm"}, "유량": {"L/min"}, "토크": {"N·m"},
    "진동": {"mm/s", "Hz"}, "주파수": {"Hz"}, "시간": {"초"},
    "속도": {"rpm", "mm/s"},
}


@dataclass(frozen=True)
class NumericFact:
    term: str
    value: float
    unit: str
    context: str = ""


class NumericFactExtractor:
    def __init__(self, known_terms=None):
        self.known_terms = tuple(dict.fromkeys(
            unicodedata.normalize("NFC", str(t)) for t in (known_terms or _DEFAULT_TERMS)
        ))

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

    def extract_facts(self, text: str, terms) -> list[NumericFact]:
        requested = tuple(dict.fromkeys(unicodedata.normalize("NFC", str(t)) for t in terms))
        if not requested:
            return []
        text = unicodedata.normalize("NFC", text)
        facts = []
        # Other known labels still block a value from leaking to a wrong term.
        vocabulary = tuple(dict.fromkeys((*self.known_terms, *requested)))
        for section in _SECTION.split(text):
            labels = []
            for term in vocabulary:
                for match in re.finditer(re.escape(term), section, re.IGNORECASE):
                    labels.append((match.start(), match.end(), term))
            for match in _VALUE.finditer(section):
                if not labels:
                    continue
                # Prefer the nearest label before a value; handle "30°C 온도" too.
                def proximity(label):
                    start, end, _ = label
                    if end <= match.start():
                        return (match.start() - end, 0)
                    if start >= match.end():
                        return (start - match.end(), 1)
                    return (0, 0)

                start, end, term = min(labels, key=proximity)
                distance, _ = proximity((start, end, term))
                if term not in requested or distance > 35:
                    continue
                value, unit = self.normalize(float(match.group(1).replace(",", "")), match.group(2))
                allowed = _UNITS_BY_TERM.get(term)
                if allowed is not None and unit not in allowed:
                    continue
                prefix = section[max(0, start - 18):start].strip()
                # A nearby qualifier is part of the measurement identity.
                qualifier = _QUALIFIER.search(prefix)
                context = qualifier.group() if qualifier else ""
                facts.append(NumericFact(term, value, unit, context))
        return facts
