"""
LlamaCppEngine: LlmEngine 포트를 llama-cpp-python으로 구현한 단말기 sLLM 어댑터(C-30, C-31, 설계서 4.2절·4.8절·6.3절).

모델: Qwen2.5-1.5B-Instruct(GGUF 4bit Q4_K_M), n_ctx 4096. 모델 파일은 models.device_llm_path(models/llm/).
프롬프트는 GGUF에 들어 있는 채팅 템플릿으로 감싸 넣는다. 그래야 모델이 답을 마친 뒤 종료 토큰을 내고
멈춘다(파일럿 측정에서 종료 토큰이 듣지 않아 출력 상한까지 생성된 문제, 체크리스트 E-23).

관련 클래스: 이 엔진을 부르는 AnswerGenerator(C-17), 생성 종료 시각을 받는 AdaptiveRuntimeController(D-02),
취소를 요청하는 DeviceQueryCoordinator(D-20)
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GenerationOptions, LlmOutput

logger = logging.getLogger(__name__)

N_CTX = 4096  # 단말기 sLLM 컨텍스트 길이(4.8절, 6.8절)
_SPLIT_PART = re.compile(r"-(\d{5})-of-\d{5}$")  # 여러 조각으로 나뉜 GGUF의 이름 끝(예: -00001-of-00002)


class LlamaCppEngine:
    """단말기 sLLM. 시작할 때 한 번 적재해 계속 쓴다(질의 워커 1개라 동시에 두 건을 생성하지 않는다).

    llama          llama_cpp.Llama 객체(시험에서는 같은 메서드를 가진 가짜). 보통은 from_path()로 만든다.
    model_id       모델 식별자(models.device_llm). 로그와 GeneratedAnswer.model_id에 쓴다.
    cancel_requested  C-31 중단 콜백. 토큰마다 불러 참이면 생성을 멈추고 GenerationCancelled를 던진다.
    on_generation_end 생성이 끝나면(성공·취소·오류 모두) 부른다. 단말기 조립(D-40)에서
                      AdaptiveRuntimeController.mark_generation_finished를 넘긴다(D-02).
    """

    def __init__(
        self,
        llama: Any,
        model_id: str,
        cancel_requested: Callable[[], bool] | None = None,
        on_generation_end: Callable[[], None] | None = None,
    ) -> None:
        self._llama = llama
        self.model_id = model_id
        self._cancel_requested = cancel_requested
        self._on_generation_end = on_generation_end
        self._lock = threading.Lock()  # llama.cpp 모델 객체는 동시에 두 건을 생성할 수 없다

    @classmethod
    def from_path(
        cls,
        model_path: str | Path,
        model_id: str | None = None,
        n_ctx: int = N_CTX,
        n_threads: int | None = None,
        **kwargs: Any,
    ) -> LlamaCppEngine:
        """GGUF 파일(또는 GGUF가 하나 든 폴더)을 적재해 엔진을 만든다.

        llama_cpp는 여기서만 불러온다. 그래서 시험과 서버는 llama-cpp-python 없이도 이 모듈을 쓸 수 있다.
        n_threads를 주지 않으면 CPU 코어를 모두 쓴다(Pi 5는 4개). llama-cpp-python 기본값은 생성에
        코어의 절반만 써서, 4코어로 잰 파일럿 측정(6.8절)보다 느려진다.
        kwargs는 LlamaCppEngine 생성자로 넘긴다(cancel_requested, on_generation_end).
        """
        from llama_cpp import Llama  # 단말기에만 설치한다(deploy/device/requirements.txt)

        gguf = _resolve_gguf(Path(model_path))
        threads = n_threads or os.cpu_count() or 1
        llama = Llama(model_path=str(gguf), n_ctx=n_ctx, n_threads=threads, verbose=False)
        return cls(llama, model_id or _SPLIT_PART.sub("", gguf.stem), **kwargs)

    def generate(self, prompt: str, options: GenerationOptions) -> LlmOutput:
        """프롬프트로 답변을 생성한다(C-30).

        첫 생성은 temperature 0·고정 시드로 불린다(NFR-10). 토큰을 하나씩 받으며 취소 여부를 확인한다(C-31).
        토큰 로그확률(want_logprobs)은 검증 확장(V-06)에서 logits_processor로 모은다. 그 전에 요청하면
        조용히 None을 돌려주지 않고 NotImplementedError를 던진다.

        첫 토큰 전의 프롬프트 처리(Pi에서 수십 초)는 토큰 단위 확인으로 끊을 수 없으므로,
        이미 취소된 상태면 시작하지 않는다. 이때는 생성하지 않았으므로 생성 종료도 알리지 않는다.
        """
        if options.want_logprobs:
            raise NotImplementedError("토큰 로그확률(want_logprobs)은 검증 확장 V-06에서 구현합니다")
        with self._lock:
            self._raise_if_cancelled()
            started = time.monotonic()
            try:
                text, finish_reason = self._stream_text(prompt, options)
            finally:
                self._notify_end()
            elapsed_ms = (time.monotonic() - started) * 1000
        if finish_reason == "length":
            logger.debug("생성 토큰 상한(%d)에 닿아 답변이 잘렸을 수 있습니다", options.max_tokens)
        return LlmOutput(text=text, token_logprobs=None, elapsed_ms=elapsed_ms)

    # ------------------------------------------------------------ 내부 보조

    def _stream_text(self, prompt: str, options: GenerationOptions) -> tuple[str, str | None]:
        """스트리밍으로 토큰을 받아 이어 붙인다. 취소되면 생성을 멈추고 GenerationCancelled."""
        stream: Iterator[dict] = self._llama.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            max_tokens=options.max_tokens,
            temperature=options.temperature,
            seed=options.seed,
            stream=True,
        )
        pieces: list[str] = []
        finish_reason: str | None = None
        try:
            for chunk in stream:
                self._raise_if_cancelled()
                choice = chunk["choices"][0]
                pieces.append(choice.get("delta", {}).get("content") or "")
                finish_reason = choice.get("finish_reason") or finish_reason
        finally:
            close = getattr(stream, "close", None)
            if close is not None:  # 중간에 멈췄으면 남은 생성을 바로 끝낸다
                close()
        return "".join(pieces), finish_reason

    def _raise_if_cancelled(self) -> None:
        """C-31: 취소가 요청됐으면 GenerationCancelled."""
        if self._cancel_requested is not None and self._cancel_requested():
            raise GenerationCancelled("사용자가 답변 생성을 취소했습니다")

    def _notify_end(self) -> None:
        if self._on_generation_end is None:
            return
        try:
            self._on_generation_end()
        except Exception:
            logger.exception("생성 종료 알림을 처리하지 못했습니다")


def _resolve_gguf(path: Path) -> Path:
    """파일이면 그대로, 폴더면 그 안의 GGUF 하나를 고른다(확장자 대소문자 무관).

    여러 조각으로 나뉜 모델(…-00001-of-00002.gguf)이면 첫 조각을 고른다. llama.cpp는 첫 조각만 주면
    나머지 조각을 함께 읽는다. 고를 수 없으면(없음, 서로 다른 모델 여러 개) FileNotFoundError.
    """
    if path.is_file():
        return path
    candidates = sorted(p for p in path.iterdir() if p.suffix.lower() == ".gguf") if path.is_dir() else []
    if len(candidates) > 1 and all(_SPLIT_PART.search(p.stem) for p in candidates):
        candidates = [p for p in candidates if _SPLIT_PART.search(p.stem).group(1) == "00001"]
    if len(candidates) != 1:
        raise FileNotFoundError(f"{path}에서 GGUF 모델 파일을 하나로 정할 수 없습니다(찾은 수: {len(candidates)})")
    return candidates[0]
