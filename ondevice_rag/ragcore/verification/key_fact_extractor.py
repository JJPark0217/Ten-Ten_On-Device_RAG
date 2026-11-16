"""Extract numeric values and numbered procedure steps from model answers."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class KeyFacts:
    numeric_facts: tuple[str, ...]
    step_numbers: tuple[str, ...]


_NUMBER_WITH_UNIT = re.compile(
    r"(?<![A-Za-z0-9])[-+]?\d+(?:[.,]\d+)?\s*(?:%|°\s?[CF]|℃|℉|"
    r"kPa|MPa|Pa|psi|bar|V|kV|A|mA|W|kW|rpm|mm|cm|m|kg|g|s|sec|min|분|초)?",
    re.IGNORECASE,
)
_STEP_NUMBER = re.compile(r"(?m)^\s*(\d{1,2})[.)、]\s+")


class KeyFactExtractor:
    """Extract stable facts used to avoid agreeing answers with conflicting values."""

    def extract(self, answer_text: str) -> KeyFacts:
        if not isinstance(answer_text, str):
            raise TypeError("answer_text must be a string")
        numeric = tuple(sorted({
            re.sub(r"\s+", "", item).replace(",", ".").lower()
            for item in _NUMBER_WITH_UNIT.findall(answer_text)
            if item.strip()
        }))
        steps = tuple(_STEP_NUMBER.findall(answer_text))
        return KeyFacts(numeric_facts=numeric, step_numbers=steps)
