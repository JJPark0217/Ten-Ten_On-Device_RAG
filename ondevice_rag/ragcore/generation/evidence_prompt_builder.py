"""Compose a numbered Korean evidence prompt within the model context budget."""
from __future__ import annotations
import math
import re


class EvidencePromptBuilder:
    SYSTEM_PROMPT = ("너는 장비 매뉴얼 안내 도우미다. 아래 [근거]에 있는 내용만으로 한국어로 답하라.\n"
                     "근거에 없으면 '제공된 문서에서 찾을 수 없습니다'라고 답하라.\n"
                     "수치와 단위는 근거대로 쓰고, 절차는 순서대로 번호를 붙여라. 각 문장 끝에 근거 번호 [n]을 붙여라.")
    USER_HEADER = "[근거]\n"
    HEADER = ("[시스템] " + SYSTEM_PROMPT + "\n" + USER_HEADER)

    @staticmethod
    def join_system_prompt(system_prompt: str, user_prompt: str) -> str:
        """Put separated system instructions back into one prompt, in the same shape as HEADER.

        For an engine that cannot take a separate system message. With the same selected
        evidence the result has the shape of build_with_evidence(); the evidence itself was
        chosen by build_chat_with_evidence(), whose budget does not count the '[시스템] ' prefix,
        so at the budget edge it may hold one more chunk.
        """
        return "[시스템] " + system_prompt + "\n" + user_prompt

    def __init__(self, token_counter=None, n_ctx: int = 4096, reserve_tokens: int = 512,
                 require_tokenizer: bool = False):
        if require_tokenizer and token_counter is None:
            raise ValueError("A real tokenizer is needed for production token budgets")
        if n_ctx <= 0 or reserve_tokens < 0:
            raise ValueError("Context size and output reserve must be valid")
        self.token_counter = token_counter
        self.n_ctx = n_ctx
        self.reserve_tokens = reserve_tokens
        self.require_tokenizer = require_tokenizer

    def _count(self, text: str, token_counter=None) -> int:
        counter = token_counter or self.token_counter
        if counter is not None:
            return int(counter(text))
        if self.require_tokenizer:
            raise ValueError("A real tokenizer is needed for production token budgets")
        # A development-only estimate: Hangul syllables often occupy ~1 token,
        # rather than three UTF-8 bytes/2. Always pass a real tokenizer in production.
        tokens = 0
        for item in re.findall(r"[가-힣]|[一-鿿]|[A-Za-z0-9_]+|[^\s]", text):
            tokens += math.ceil(len(item) / 4) if item.isascii() and item.isalnum() else 1
        return tokens

    def build_with_evidence(self, question: str, evidence, reserve_tokens: int | None = None,
                            token_counter=None):
        """Return (prompt, actual_hits); discard lower-ranked overflow hits."""
        reserve = self.reserve_tokens if reserve_tokens is None else int(reserve_tokens)
        if reserve < 0:
            raise ValueError("Token reserve cannot be negative")
        end = "[질문] " + question
        parts = [self.HEADER]
        selected = []
        if self._count(self.HEADER + end, token_counter) + reserve > self.n_ctx:
            raise ValueError("Question exceeds the token budget")
        for hit in evidence:
            i = len(selected) + 1
            part = f"[{i}] {hit.doc_name} v{hit.version} p.{hit.page} §{hit.section}\n{hit.text}\n"
            if self._count("".join(parts) + part + end, token_counter) + reserve > self.n_ctx:
                # Retrieval is ranked; stop at the highest-ranked fitting prefix.
                break
            parts.append(part)
            selected.append(hit)
        if evidence and not selected:
            raise ValueError("No single evidence chunk fits the token budget")
        parts.append(end)
        return "".join(parts), tuple(selected)

    def build_chat_with_evidence(self, question: str, evidence, reserve_tokens: int | None = None,
                                 token_counter=None):
        """Return separate system/user messages and the evidence that fits the chat context."""
        reserve = self.reserve_tokens if reserve_tokens is None else int(reserve_tokens)
        if reserve < 0:
            raise ValueError("Token reserve cannot be negative")
        end = "[질문] " + question
        parts = [self.USER_HEADER]
        selected = []

        def combined_text():
            return self.SYSTEM_PROMPT + "\n" + "".join(parts) + end

        if self._count(combined_text(), token_counter) + reserve > self.n_ctx:
            raise ValueError("Question exceeds the token budget")
        for hit in evidence:
            i = len(selected) + 1
            part = f"[{i}] {hit.doc_name} v{hit.version} p.{hit.page} §{hit.section}\n{hit.text}\n"
            if self._count(combined_text() + part, token_counter) + reserve > self.n_ctx:
                break
            parts.append(part)
            selected.append(hit)
        if evidence and not selected:
            raise ValueError("No single evidence chunk fits the token budget")
        parts.append(end)
        return self.SYSTEM_PROMPT, "".join(parts), tuple(selected)

    def build(self, question: str, evidence, reserve_tokens: int | None = None) -> str:
        prompt, _selected = self.build_with_evidence(question, evidence, reserve_tokens)
        return prompt
