"""Create a Korean prompt with numbered sources."""


class EvidencePromptBuilder:
    HEADER = ("[시스템] 너는 장비 매뉴얼 안내 도우미다. 아래 [근거]에 있는 내용만으로 한국어로 답하라.\n"
              "근거에 없으면 '제공된 문서에서 찾을 수 없습니다'라고 답하라.\n"
              "수치와 단위는 근거대로 쓰고, 절차는 순서대로 번호를 붙여라. 각 문장 끝에 근거 번호 [n]을 붙여라.\n[근거]\n")

    def __init__(self, token_counter=None, n_ctx: int = 4096, reserve_tokens: int = 512,
                 require_tokenizer: bool = False):
        if require_tokenizer and token_counter is None:
            raise ValueError("A real tokenizer is needed for production token budgets")
        self.token_counter = token_counter
        self.n_ctx = n_ctx
        self.reserve_tokens = reserve_tokens

    def _count(self, value: str) -> int:
        if self.token_counter is not None:
            return int(self.token_counter(value))
        # Rough estimate for local tests, not a guarantee for production.
        return len(value.encode("utf-8")) // 2 + 1

    def build(self, question: str, evidence, reserve_tokens: int | None = None) -> str:
        reserve = self.reserve_tokens if reserve_tokens is None else reserve_tokens
        parts = [self.HEADER]
        for i, hit in enumerate(evidence, 1):
            part = f"[{i}] {hit.doc_name} v{hit.version} p.{hit.page} §{hit.section}\n{hit.text}\n"
            if self._count("".join(parts) + part + "[질문] " + question) + reserve > self.n_ctx:
                raise ValueError("Evidence does not fit the token budget")
            parts.append(part)
        parts.append("[질문] " + question)
        if self._count("".join(parts)) + reserve > self.n_ctx:
            raise ValueError("Question exceeds the token budget")
        return "".join(parts)
