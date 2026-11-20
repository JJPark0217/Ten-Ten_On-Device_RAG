"""Add a few search aliases without changing the original question."""
from __future__ import annotations
from dataclasses import dataclass
import unicodedata
import re


@dataclass(frozen=True)
class ExpandedQuery:
    text: str
    added_terms: tuple[str, ...] = ()

    def __str__(self) -> str:
        return self.text


class SynonymQueryExpander:
    def __init__(self, synonyms: dict | None = None):
        self.synonyms = synonyms or {}

    def expand(self, question: str) -> ExpandedQuery:
        question = unicodedata.normalize("NFC", question)
        words = question.split()
        # Strip punctuation, then allow common Korean particles after a term.
        particles = ("은", "는", "이", "가", "을", "를", "의", "에", "에서", "으로", "로",
                     "과", "와", "도", "만")
        existing = {re.sub(r"^\W+|\W+$", "", word).casefold() for word in words}
        added = []
        keys = sorted(self.synonyms, key=len, reverse=True)
        for word in words:
            token = re.sub(r"^\W+|\W+$", "", word).casefold()
            for key in keys:
                suffix = token[len(key):] if token.startswith(key.casefold()) else None
                if suffix not in ("", *particles):
                    continue
                matches = self.synonyms[key]
                if isinstance(matches, str):
                    matches = (matches,)
                for alias in matches:
                    if alias.casefold() not in existing:
                        added.append(alias)
                        existing.add(alias.casefold())
                break
        return ExpandedQuery(" ".join([question, *added]).strip(), tuple(added))
