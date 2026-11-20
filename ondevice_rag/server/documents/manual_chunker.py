"""Tokenizer-aware paragraph chunking for manual PDFs (S-12, v3 §5.3)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class ChunkDraft:
    text: str
    page: int
    section: str
    chunk_seq: int


_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*[.)]?\s+|제\s*\d+\s*장)", re.IGNORECASE)


class ManualChunker:
    """Split extracted pages into 256-token chunks with 32-token overlap.

    The production runner injects the configured Qwen tokenizer. The whitespace
    fallback exists only for isolated unit tests and does not replace the
    configured production tokenizer.
    """

    MAX_EMBEDDING_TOKENS = 512

    def __init__(
        self,
        chunk_tokens: int = 256,
        overlap_tokens: int = 32,
        tokenizer: Any = None,
    ) -> None:
        if (
            isinstance(chunk_tokens, bool)
            or isinstance(overlap_tokens, bool)
            or not isinstance(chunk_tokens, int)
            or not isinstance(overlap_tokens, int)
            or chunk_tokens <= 0
            or overlap_tokens < 0
            or overlap_tokens >= chunk_tokens
            or chunk_tokens > self.MAX_EMBEDDING_TOKENS
        ):
            raise ValueError("chunk/overlap token 설정이 올바르지 않습니다.")
        self.chunk_tokens = chunk_tokens
        self.overlap_tokens = overlap_tokens
        self.tokenizer = tokenizer

    def _encode(self, text: str) -> list[Any]:
        if self.tokenizer is not None and hasattr(self.tokenizer, "encode"):
            try:
                return list(self.tokenizer.encode(text, add_special_tokens=False))
            except TypeError:
                return list(self.tokenizer.encode(text))
        if self.tokenizer is not None and callable(self.tokenizer):
            encoded = self.tokenizer(text)
            if isinstance(encoded, dict) and "input_ids" in encoded:
                return list(encoded["input_ids"])
            return list(encoded)
        return re.findall(r"\S+", text)

    def _decode(self, tokens: list[Any]) -> str:
        if self.tokenizer is not None and hasattr(self.tokenizer, "decode"):
            try:
                return str(self.tokenizer.decode(tokens, skip_special_tokens=True))
            except TypeError:
                return str(self.tokenizer.decode(tokens))
        return " ".join(str(token) for token in tokens)

    @staticmethod
    def _page_parts(item: Any, fallback_page: int) -> tuple[int, str]:
        if isinstance(item, str):
            return fallback_page, item
        if isinstance(item, dict):
            page = item.get("page_number", item.get("page", fallback_page))
            return int(page or fallback_page), str(item.get("text") or "")
        page = getattr(item, "page_number", getattr(item, "page", fallback_page))
        return int(page or fallback_page), str(getattr(item, "text", "") or "")

    def split_pages(self, pages: Iterable[Any]) -> list[ChunkDraft]:
        drafts: list[ChunkDraft] = []
        section = ""
        sequence = 0

        for page_index, item in enumerate(pages, start=1):
            page_number, text = self._page_parts(item, page_index)
            tokens: list[Any] = []
            token_sections: list[str] = []

            for line in text.splitlines():
                stripped = line.strip()
                if stripped and len(stripped) <= 100 and _HEADING.match(stripped):
                    section = stripped
                line_tokens = self._encode(line)
                if line_tokens:
                    tokens.extend(line_tokens)
                    token_sections.extend([section] * len(line_tokens))
                separator_tokens = self._encode("\n")
                if separator_tokens:
                    tokens.extend(separator_tokens)
                    token_sections.extend([section] * len(separator_tokens))

            # A single-line/empty-line source can have no splitlines result.
            if not tokens and text.strip():
                tokens = self._encode(text)
                token_sections = [section] * len(tokens)
            if not tokens:
                continue

            cursor = 0
            while cursor < len(tokens):
                part = tokens[cursor: cursor + self.chunk_tokens]
                decoded = self._decode(part).strip()
                if decoded:
                    start_section = token_sections[cursor] if cursor < len(token_sections) else section
                    drafts.append(ChunkDraft(
                        text=decoded,
                        page=page_number,
                        section=start_section,
                        chunk_seq=sequence,
                    ))
                    sequence += 1
                if cursor + self.chunk_tokens >= len(tokens):
                    break
                cursor += self.chunk_tokens - self.overlap_tokens

        return drafts
