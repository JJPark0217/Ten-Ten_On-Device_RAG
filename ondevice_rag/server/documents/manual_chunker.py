"""Deterministic paragraph-aware chunking for manuals (v3 §5.3)."""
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


class ManualChunker:
    def __init__(self, chunk_tokens: int = 256, overlap_tokens: int = 32, tokenizer: Any = None) -> None:
        if chunk_tokens <= 0 or overlap_tokens < 0 or overlap_tokens >= chunk_tokens:
            raise ValueError("chunk/overlap token 설정이 올바르지 않습니다.")
        self.chunk_tokens = chunk_tokens
        self.overlap_tokens = overlap_tokens
        self.tokenizer = tokenizer

    def _encode(self, text: str) -> list[Any]:
        if self.tokenizer is not None:
            if hasattr(self.tokenizer, "encode"):
                return list(self.tokenizer.encode(text))
            if callable(self.tokenizer):
                return list(self.tokenizer(text))
        return re.findall(r"\S+", text)

    def _decode(self, tokens: list[Any]) -> str:
        if self.tokenizer is not None and hasattr(self.tokenizer, "decode"):
            return str(self.tokenizer.decode(tokens))
        return " ".join(str(token) for token in tokens)

    @staticmethod
    def _page_parts(item: Any, fallback_page: int) -> tuple[int, str]:
        if isinstance(item, str):
            return fallback_page, item
        text = getattr(item, "text", None)
        if text is None and isinstance(item, dict):
            text = item.get("text", "")
        page = getattr(item, "page_number", getattr(item, "page", fallback_page))
        if isinstance(item, dict):
            page = item.get("page_number", item.get("page", fallback_page))
        return int(page or fallback_page), str(text or "")

    def split_pages(self, pages: Iterable[Any]) -> list[ChunkDraft]:
        drafts: list[ChunkDraft] = []
        section = ""
        seq = 0
        for index, item in enumerate(pages, start=1):
            page_no, text = self._page_parts(item, index)
            tokens = self._encode(text)
            if not tokens:
                continue
            cursor = 0
            while cursor < len(tokens):
                part = tokens[cursor: cursor + self.chunk_tokens]
                decoded = self._decode(part).strip()
                if decoded:
                    # Section label follows an explicit heading in the source text when present.
                    heading = next(
                        (line.strip() for line in text.splitlines()
                         if line.strip() and len(line.strip()) <= 100
                         and re.match(r"^(?:\d+(?:\.\d+)*[.)]?\s+|제\s*\d+\s*장)", line.strip())),
                        None,
                    )
                    if heading:
                        section = heading
                    drafts.append(ChunkDraft(decoded, page_no, section, seq))
                    seq += 1
                if cursor + self.chunk_tokens >= len(tokens):
                    break
                cursor += self.chunk_tokens - self.overlap_tokens
        return drafts
