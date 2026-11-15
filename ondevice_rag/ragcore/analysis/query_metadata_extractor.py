"""Find equipment, document version and measurement words in a question."""
from __future__ import annotations
import re
import unicodedata
from collections.abc import Mapping
from ..domain.objects import QueryMeta

_VERSION = re.compile(r"(?<![\w.])(?:v\s*|버전\s*|version\s*)(\d+(?:\.\d+)*)\b", re.IGNORECASE)
_VERSION_SUFFIX = re.compile(r"(?<!\d)(\d+(?:\.\d+)*)\s*판\b")
# An explicit model code should not be treated as an unspecified device.
_EQUIPMENT_ID = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z]{2,}[ _-]?\d+[A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
_KOREAN_EQUIPMENT_ID = re.compile(
    r"(?:펌프|모터|압축기|밸브)\s*\d+\s*(?:호기|호|번)|"
    r"\d+\s*(?:호기|호|번)\s*(?:펌프|모터|압축기|밸브)"
)
# These prefixes describe voltage, ingress protection or a version, not a device ID.
_NON_EQUIPMENT_PREFIXES = {"ac", "dc", "ip", "version", "ver", "model", "type"}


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

    def unresolved_equipment(self, question: str) -> tuple[str, ...]:
        """Return unknown model codes or several different named devices."""
        text = unicodedata.normalize("NFC", question)
        known = self._found_equipment(text)
        candidates = [(match.start(), match.end(), match.group(1)) for match in _EQUIPMENT_ID.finditer(text)
                      if not re.match(r"[A-Za-z]+", match.group(1)).group().casefold() in _NON_EQUIPMENT_PREFIXES]
        candidates.extend((match.start(), match.end(), match.group())
                          for match in _KOREAN_EQUIPMENT_ID.finditer(text))
        unknown = [raw for start_at, end_at, raw in candidates
                   if not any(start <= start_at and end_at <= end for start, end, _ in known)]
        if unknown:
            return tuple(dict.fromkeys(unknown))
        names = tuple(dict.fromkeys(official for _, _, official in known))
        return names if len(names) > 1 else ()

    def extract(self, question: str) -> QueryMeta:
        text = unicodedata.normalize("NFC", question)
        version_match = _VERSION.search(text) or _VERSION_SUFFIX.search(text)
        version = version_match.group(1) if version_match else None
        known = self._found_equipment(text)
        # Longest official alias wins when several aliases refer to one device.
        found_equipment = max(known, key=lambda item: item[1] - item[0])[2] if known else None
        unresolved = self.unresolved_equipment(text)
        if unresolved and not known:
            # Keep the identifier so direct retriever calls cannot use another device.
            found_equipment = unresolved[0]
        words = tuple(term for term in self.measured_terms if unicodedata.normalize("NFC", term) in text)
        return QueryMeta(equipment=found_equipment, version=version, measured_terms=tuple(dict.fromkeys(words)))
