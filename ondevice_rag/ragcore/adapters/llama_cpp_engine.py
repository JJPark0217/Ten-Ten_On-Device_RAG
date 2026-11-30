"""
LlamaCppEngine: LlmEngine 포트를 llama-cpp-python으로 구현한 단말기 sLLM 어댑터(C-30, C-31, 설계서 4.2절·4.8절·6.3절).

모델: Qwen2.5-1.5B-Instruct(GGUF 4bit Q4_K_M), n_ctx 4096. 모델 파일은 models.device_llm_path(models/llm/).
프롬프트는 GGUF에 들어 있는 채팅 템플릿으로 감싸 넣는다. 그래야 모델이 답을 마친 뒤 종료 토큰을 내고
멈춘다(파일럿 측정에서 종료 토큰이 듣지 않아 출력 상한까지 생성된 문제, 체크리스트 E-23).
GGUF에 템플릿이 없으면 llama-cpp-python이 기록 없이 다른 형식(llama-2)으로 바꾸므로, 적재할 때 경고를 남긴다.

llama.cpp 자체 로그(적재 정보, 경고, 디코딩 오류)는 logging의 `<이 모듈>.llama_cpp` 로거로 넘긴다.
시험한 버전은 llama-cpp-python 0.3.36이다(deploy/device/requirements.txt).

관련 클래스: 이 엔진을 부르는 AnswerGenerator(C-17), 생성 종료 시각을 받는 AdaptiveRuntimeController(D-02),
취소를 요청하는 DeviceQueryCoordinator(D-20)
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.adapters.special_tokens import neutralize_special_marks
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GenerationOptions, LlmOutput

logger = logging.getLogger(__name__)

N_CTX = 4096  # 단말기 sLLM 컨텍스트 길이(4.8절, 6.8절)
_SPLIT_PART = re.compile(r"-(\d{5})-of-\d{5}$")  # 여러 조각으로 나뉜 GGUF의 이름 끝(예: -00001-of-00002)

# 프롬프트 본문에 든 ChatML 특수 토큰 표기(<|im_end|>, <|im_start|>, <|endoftext|> 등, ISS-163).
# llama-cpp-python은 채팅 템플릿을 적용한 프롬프트를 특수 토큰을 읽는 방식(special=True)으로 토큰화하므로,
# 문서나 질문에 이 글자가 그대로 있으면 제어 토큰이 되어 대화 구조(역할·끝 표시)를 흔들 수 있다.
# 서버 OllamaEngine과 같은 공용 규칙(ragcore/adapters/special_tokens.py, ISS-169)으로 '<'와 '|' 사이에 폭 없는
# 공백(U+200B)을 넣어 일반 글자로 만든다. 템플릿이 붙이는 진짜 제어 토큰은 본문 밖에서 들어가므로 영향이 없다.
# 전제: 단말기 모델 Qwen2.5(ChatML)의 제어 토큰은 모두 '<|이름|>' 꼴이다(im_start·im_end·endoftext·vision_*·fim_* 등).
# '<tool_call>' 같은 사용자 정의 토큰은 special=False여도 한 토큰으로 읽히지만 역할·턴 구조와는 관계없어 그대로 둔다.
# 다른 형식의 모델(예: '</s>', '<start_of_turn>')로 바꾸면 이 규칙도 함께 바꿔야 한다.
# 생성은 _stream_text 한 곳에서만 하며, 시스템·사용자 메시지 모두에 건다(ISS-014).
_neutralize_special_marks = neutralize_special_marks

# llama.cpp 로그 등급(ggml.h의 ggml_log_level). llama-cpp-python 0.3.36의 _logger.py는 옛 번호표를 써서
# verbose=False일 때 경고는 stderr에 찍고 오류는 숨긴다. 그래서 이 모듈이 콜백을 바꿔 건다.
# INFO는 적재할 때 나오는 세부 정보(약 100줄)라 DEBUG로 낮춘다. 대신 적재가 끝나면 이 모듈이 INFO로 요약한다.
_GGML_LOG_LEVELS = {1: logging.DEBUG, 2: logging.DEBUG, 3: logging.WARNING, 4: logging.ERROR}
_DECODE_ABORTED = re.compile(r"llama_decode returned (-?\d+)")  # 중단 콜백이 멈추면 llama-cpp-python이 내는 RuntimeError
_GGML_LOG_CONT = 5  # 앞 메시지에 이어 붙이는 조각
_native_log_lock = threading.Lock()  # 콜백 설치를 한 번만 하도록 묶는다
_native_log_router: _NativeLogRouter | None = None  # 설치한 router. router.callback을 붙잡아 GC를 막는다


class LlamaCppEngine:
    """단말기 sLLM. 시작할 때 한 번 적재해 계속 쓴다(질의 워커 1개라 동시에 두 건을 생성하지 않는다).

    llama          llama_cpp.Llama 객체(시험에서는 같은 메서드를 가진 가짜). 보통은 from_path()로 만든다.
    model_id       모델 식별자(models.device_llm). 로그와 GeneratedAnswer.model_id에 쓴다.
    cancel_requested  C-31 중단 콜백. 토큰마다 불러 참이면 생성을 멈추고 GenerationCancelled를 던진다.
                      프롬프트 처리 중에는 llama.cpp 그래프 노드마다(디코딩 한 번에 약 105회) 불리므로
                      락·입출력 없이 즉시 반환해야 한다(Event.is_set 수준).
    on_generation_end 생성이 끝나면(성공·취소·오류 모두) 부른다. 단말기 조립(D-40)에서
                      AdaptiveRuntimeController.mark_generation_finished를 넘긴다(D-02).
    llama_cpp         ggml_abort_callback·llama_set_abort_callback을 가진 모듈. 주면 프롬프트 처리 중에도 취소를
                      듣는다(ISS-002). 보통은 from_path()가 넘기고, 없으면(가짜 시험) 첫 토큰 전 취소는 듣지 않는다.
    """

    # 토큰 로그확률(GenerationOptions.want_logprobs)을 낼 수 있다(V-06). 단말기 조립이 RECHECK를 허용할지 이 값으로 정한다
    supports_logprobs = True

    def __init__(
        self,
        llama: Any,
        model_id: str,
        cancel_requested: Callable[[], bool] | None = None,
        on_generation_end: Callable[[], None] | None = None,
        llama_cpp: Any = None,
    ) -> None:
        self._llama = llama
        self.model_id = model_id
        self._cancel_requested = cancel_requested
        self._on_generation_end = on_generation_end
        self._lock = threading.Lock()  # llama.cpp 모델 객체는 동시에 두 건을 생성할 수 없다
        self._llama_cpp = llama_cpp
        self._abort_ctx_warned = False  # llama_context를 못 찾는다는 경고를 이 엔진에서 이미 남겼는지(1회만)
        self._abort_error_logged = False  # 이번 생성에서 확인 함수 오류를 이미 경고했는지(노드마다 불려 한 번만 남긴다)
        self._abort_fired = False  # 이번 생성에서 중단 콜백이 True를 줬는지(ISS-002 ④). 생성은 잠금 안에서 하나뿐이다
        # V-07: 직전에 '끝까지 성공한' 생성의 프롬프트. KV 캐시가 이 프롬프트의 처리 결과를 담고 있다고 믿어도 되는
        # 경우에만 값이 있다. 취소·오류로 끝나면 None으로 비워 다음 생성이 반드시 reset하게 한다.
        self._cached_prompt: tuple[str | None, str] | None = None   # (시스템 메시지, 사용자 메시지)
        # ISS-002 ③: 콜백 객체를 붙잡는다. GC되면 llama.cpp가 해제된 함수를 불러 프로세스가 죽는다.
        # llama_cpp가 없으면 만들지 않는다(가짜 시험, 취소 확인 없음).
        self._abort_callback: Any = (
            llama_cpp.ggml_abort_callback(self._on_abort_check)
            if llama_cpp is not None and cancel_requested is not None
            else None
        )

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

        적재하기 전에 llama.cpp 로그를 logging으로 돌린다. 깨진 GGUF처럼 적재가 실패하면 원인이 llama.cpp
        ERROR 로그로만 나오고 예외는 "Failed to load model from file"뿐이라, 이 기록을 받아야 원인을 알 수 있다.
        llama-cpp-python은 모델 파일을 읽는 동안 표준 출력·오류를 막으므로, 적재 중의 기록은 모아 두었다가
        적재가 끝나면(실패해도) 남긴다. 그래야 콘솔·stderr(journald) 처리기에도 남는다.
        GGUF에 채팅 템플릿이 없으면 경고를 남긴다(ISS-001).
        """
        import llama_cpp  # 단말기에만 설치한다(deploy/device/requirements.txt)

        gguf = _resolve_gguf(Path(model_path))
        threads = n_threads or os.cpu_count() or 1
        router = _route_native_logs(llama_cpp)
        started = time.perf_counter()
        if router is not None:
            router.hold()
        try:  # hold() 바로 뒤에 둔다. 사이에서 중단되면 기록이 계속 쌓이기만 한다
            llama = llama_cpp.Llama(model_path=str(gguf), n_ctx=n_ctx, n_threads=threads, verbose=False)
        finally:
            if router is not None:
                router.release()
        _warn_if_no_chat_template(llama, gguf)
        logger.info(
            "sLLM을 적재했습니다: %s (n_ctx %d, 스레드 %d, 채팅 형식 %s, %.1f초)",
            gguf.name,
            n_ctx,
            threads,
            getattr(llama, "chat_format", None),
            time.perf_counter() - started,
        )
        kwargs.setdefault("llama_cpp", llama_cpp)
        return cls(llama, model_id or _SPLIT_PART.sub("", gguf.stem), **kwargs)

    def generate(
        self,
        prompt: str,
        options: GenerationOptions,
        *,
        reuse_prompt_cache: bool = False,
        system_prompt: str | None = None,
    ) -> LlmOutput:
        """프롬프트로 답변을 생성한다(C-30).

        system_prompt를 주면 시스템 메시지로, prompt를 사용자 메시지로 나눠 보낸다(ISS-014, 설계서 4.8절의
        '`[근거]` 줄 앞까지가 시스템' 규칙. AnswerGenerator가 이 인자를 보고 나눈 프롬프트를 넘긴다). 그러면 Qwen
        템플릿의 영어 기본 system 문장이 빠진다. None이면 예전처럼 사용자 메시지 하나만 보낸다.
        생성이 출력 상한에 닿아 끝나면(finish_reason == "length") LlmOutput.truncated를 True로 채운다(ISS-016).

        첫 생성은 temperature 0·고정 시드로 불린다(NFR-10). 토큰을 하나씩 받으며 취소 여부를 확인한다(C-31).
        options.want_logprobs면 생성 단계마다 '고른 토큰의 로그확률'을 모아 LlmOutput.token_logprobs로 돌려준다(V-06).

        첫 토큰 전의 프롬프트 처리(Pi에서 수십 초)는 토큰 단위 확인으로 끊을 수 없으므로, 이미 취소된 상태면
        시작하지 않고(이때는 생성 종료도 알리지 않는다), 처리 중에는 llama.cpp 중단 콜백으로 끊는다(ISS-002).
        프롬프트 본문의 '<|im_end|>' 같은 특수 토큰 표기는 제어 토큰이 되지 않게 일반 글자로 바꿔 넣는다(ISS-163).

        reuse_prompt_cache(V-07, ISS-197): llama-cpp-python은 직전 생성과 앞부분이 같은 토큰의 KV 캐시를 말없이
        재사용하므로, 직전에 무엇을 생성했느냐에 따라 같은 입력의 첫 생성이 달라진다(Pi 5 실측). 그래서 기본값
        False는 생성 전에 항상 reset해 첫 생성을 직전 이력과 무관하게(NFR-10) 만들고, 재생성만 True로 불러
        같은 프롬프트의 처리 결과를 이어 쓴다(프롬프트 처리 약 35~145초 절약, ISS-198).
        True여도 직전 생성이 '같은 프롬프트로 끝까지 성공'한 경우에만 재사용한다. 그렇지 않으면(처음, 다른 프롬프트,
        직전이 취소·오류로 끝나 캐시 상태를 믿을 수 없음) reset한다. 판단은 이 엔진이 직접 하므로 호출 쪽이
        프롬프트를 비교할 필요가 없다. 다른 프롬프트에 잘못 켜도 reset하므로 결과가 틀어지지 않는다. 다만 직전이
        같은 프롬프트였다면 재사용하므로(빨라지는 대신) 첫 생성의 재현이 직전 생성에 기대게 된다. 그래서 첫 생성에는
        켜지 않는다.
        """
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError(f"system_prompt는 str 또는 None이어야 합니다: {type(system_prompt).__name__}")
        # 캐시 재사용 판단은 실제로 보낸 메시지 전체로 한다. 사용자 메시지가 같아도 시스템 메시지가 다르면 재사용하지 않는다
        cache_key = (system_prompt, prompt)
        with self._lock:
            self._raise_if_cancelled()
            started = time.perf_counter()  # monotonic은 Windows(Python 3.12 이하)에서 15.6ms 단위라 짧은 생성이 0ms가 된다
            collector = _LogprobCollector() if options.want_logprobs else None
            self._prepare_cache(cache_key, reuse_prompt_cache)
            try:
                text, finish_reason = self._stream_text(prompt, options, collector, system_prompt=system_prompt)
                self._cached_prompt = cache_key  # 끝까지 성공했을 때만 캐시를 믿는다
            finally:
                self._notify_end()
            elapsed_ms = (time.perf_counter() - started) * 1000
        truncated = finish_reason == "length"
        if truncated:  # ISS-003: 잘림은 LlmOutput.truncated로도 알린다(ISS-016)
            logger.info("생성 토큰 상한(%d)에 닿아 답변이 잘렸을 수 있습니다", options.max_tokens)
        logprobs = collector.result() if collector is not None else None
        return LlmOutput(text=text, token_logprobs=logprobs, elapsed_ms=elapsed_ms, truncated=truncated)

    def _prepare_cache(self, prompt: tuple[str | None, str], reuse: bool) -> None:
        """재사용할 수 없으면 KV 캐시를 비운다(V-07). 잠금 안에서만 부른다.

        생성이 실패해도 다음 생성이 믿지 않도록, 시작할 때 _cached_prompt를 먼저 비우고 성공 때 다시 채운다.
        """
        reusable = reuse and self._cached_prompt is not None and self._cached_prompt == prompt
        self._cached_prompt = None
        if reusable:
            return
        reset = getattr(self._llama, "reset", None)
        if callable(reset):
            reset()

    def count_tokens(self, text: str) -> int:
        """text를 이 모델의 토크나이저로 센 토큰 수(C-30, ISS-161).

        근거 묶기(EvidencePromptBuilder·AnswerGenerator, C-16·C-17)가 n_ctx 안에 넣을 근거 chunk 수를 정할 때
        엔진에 이 메서드가 있으면 어림값 대신 쓴다. 한국어는 글자 수만으로는 토큰 수를 알 수 없기 때문이다.

        - 문장 앞 BOS 토큰은 세지 않는다(add_bos=False). 채팅 템플릿으로 만든 실제 프롬프트도 BOS를 붙이지 않는다.
        - '<|im_end|>' 같은 특수 토큰 표기는 생성 때와 똑같이 일반 글자로 바꾼 뒤 센다(special=False, ISS-163).
          그래서 본문에 그런 글자가 있어도 생성 때 실제로 넣는 토큰 수와 맞는다.
        - 채팅 템플릿이 생성 때 덧붙이는 토큰(Qwen2.5 기본 system 문장·역할 표시, 약 30토큰)은 세지 않는다.
          호출 쪽이 출력 상한과 함께 이 몫도 예비분(reserve)에 넣어야 한다. 넣지 않으면 llama-cpp-python이 출력
          상한을 말없이 줄여 답이 일찍 잘릴 수 있다(ISS-161).
        - 토크나이저는 모델의 어휘만 읽으므로 생성 잠금(_lock)을 잡지 않는다. 생성 중에도 기다리지 않는다.
        """
        if not isinstance(text, str):
            raise TypeError(f"text는 str이어야 합니다: {type(text).__name__}")
        if not text:
            return 0
        return len(self._llama.tokenize(_neutralize_special_marks(text).encode("utf-8"), add_bos=False, special=False))

    # ------------------------------------------------------------ 내부 보조

    def _stream_text(
        self,
        prompt: str,
        options: GenerationOptions,
        collector: _LogprobCollector | None = None,
        *,
        system_prompt: str | None = None,
    ) -> tuple[str, str | None]:
        """스트리밍으로 토큰을 받아 이어 붙인다. 취소되면 생성을 멈추고 GenerationCancelled.

        스트림(generator)은 이 함수 밖으로 넘기지 않고 끝에서 반드시 닫는다. 멈춰 둔 스트림을 같은 Llama로
        다른 생성을 한 뒤 다시 이어 받으면, llama.cpp가 GGML_ASSERT로 프로세스를 끝낼 수 있다
        (0.3.36에서 사이에 같은 프롬프트로 생성했을 때 재현, ISS-095).
        """
        self._abort_fired = False
        self._abort_error_logged = False
        hooked = self._install_abort_hook()  # ISS-002 ①: 프롬프트 처리 동안만 건다
        stream: Iterator[dict] | None = None
        pieces: list[str] = []
        finish_reason: str | None = None
        extra: dict[str, Any] = {}
        if collector is not None:  # 처리기는 이 호출에만 붙는다. 엔진·Llama 객체에는 남지 않는다
            extra["logits_processor"] = _logits_processor_list(self._llama_cpp, collector)
        try:
            messages = []
            if system_prompt is not None:   # ISS-014: 시스템 메시지도 특수 토큰 표기를 무력화한다(ISS-163)
                messages.append({"role": "system", "content": _neutralize_special_marks(system_prompt)})
            messages.append({"role": "user", "content": _neutralize_special_marks(prompt)})   # ISS-163
            stream = self._llama.create_chat_completion(
                messages=messages,
                max_tokens=options.max_tokens,
                temperature=options.temperature,
                seed=options.seed,
                stream=True,
                **extra,
            )
            for chunk in stream:
                if hooked:  # 첫 조각이 왔으면 프롬프트 처리가 끝났다. 생성 중에는 콜백 비용을 치르지 않는다
                    self._remove_abort_hook()
                    hooked = False
                self._raise_if_cancelled()
                choice = chunk["choices"][0]
                pieces.append(choice.get("delta", {}).get("content") or "")
                finish_reason = choice.get("finish_reason") or finish_reason
        except RuntimeError as exc:
            if self._abort_fired and _decode_status(exc) == 2:  # ISS-002 ④: 우리가 멈춘 것만 취소로 본다
                raise GenerationCancelled("사용자가 답변 생성을 취소했습니다") from exc
            raise
        finally:
            if hooked:
                self._remove_abort_hook()
            close = getattr(stream, "close", None)
            if close is not None:  # 중간에 멈췄으면 남은 생성을 바로 끝낸다
                close()
        return "".join(pieces), finish_reason

    def _abort_ctx(self) -> Any:
        """중단 콜백을 걸 llama_context 포인터. 알 수 없으면(가짜, 내부 구조 변경) None."""
        return getattr(getattr(self._llama, "_ctx", None), "ctx", None)

    def _install_abort_hook(self) -> bool:
        """프롬프트 처리 중 취소를 듣도록 llama.cpp 중단 콜백을 건다. 걸었으면 True."""
        if self._abort_callback is None:
            return False
        ctx = self._abort_ctx()
        if ctx is None:
            if self._abort_ctx_warned:
                return False
            self._abort_ctx_warned = True
            logger.warning("llama_context를 찾지 못해 프롬프트 처리 중 취소를 쓰지 않습니다(llama-cpp-python 내부 구조 변경?)")
            return False
        self._llama_cpp.llama_set_abort_callback(ctx, self._abort_callback, None)
        return True

    def _remove_abort_hook(self) -> None:
        """콜백을 푼다. 객체(self._abort_callback)는 그대로 붙잡아 둔다.

        llama-cpp-python 0.3.36의 argtypes는 두 번째 인자로 None이 아니라 CFunctionType을 받는다(None이면
        ctypes.ArgumentError). 인자 없이 만든 ggml_abort_callback()이 널 함수 포인터라 이것으로 푼다.
        """
        ctx = self._abort_ctx()
        if ctx is not None:
            self._llama_cpp.llama_set_abort_callback(ctx, self._llama_cpp.ggml_abort_callback(), None)

    def _on_abort_check(self, _user_data: Any = None) -> bool:
        """llama.cpp 중단 콜백(ISS-002 ②). 그래프 노드마다 불리므로 가볍게 Event 읽기만 하고, 예외는 밖으로 내지 않는다.

        예외가 ctypes 콜백 밖으로 나가면 llama.cpp 쪽에서 처리할 수 없으므로 False(계속)로 삼킨다.
        """
        try:
            if self._cancel_requested is not None and self._cancel_requested():
                self._abort_fired = True
                return True
        except Exception:
            if not self._abort_error_logged:
                self._abort_error_logged = True
                try:  # 로그 호출이 실패해도 콜백 밖으로 예외를 내지 않는다
                    logger.warning("중단 콜백의 취소 확인에서 오류가 나 이번 생성의 프롬프트 처리 중 취소가 듣지 않을 수 있습니다", exc_info=True)
                except Exception:
                    pass
        return False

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


class _LogprobCollector:
    """생성 한 건의 토큰 로그확률 수집기(V-06). logits_processor 하나가 이것을 부른다.

    설계 근거(llama-cpp-python 0.3.x): logits_processor(input_ids, scores)는 토큰을 '고르기 전'에, 그 단계의 로짓과
    함께 불린다. 고른 토큰은 다음 호출의 input_ids[-1]에야 나타난다. 그래서
      - 호출 i에서 로짓과 그 로그합지수를 '대기' 상태로 두고,
      - 호출 i+1에서 input_ids[-1]이 고른 토큰이므로 대기해 둔 로짓에서 그 토큰의 로그확률을 읽는다.
    logits_all=True(모든 위치의 로짓 보관, 메모리·속도 큼)를 쓰지 않고 한 번에 로짓 한 줄(어휘 크기)만 복사해 둔다.
    첫 호출의 input_ids는 프롬프트 토큰뿐이므로(마지막 원소가 생성 토큰이 아님) 처음 불린 것을 기억해 구분한다.

    마지막 토큰: 마지막으로 고른 토큰은 이어지는 호출이 없어 id를 알 수 없다. 모델이 종료 토큰으로 끝낸 경우(정상)
    그 토큰은 답변 글자에 들어가지 않으므로 로그확률도 넣지 않아, 개수가 '답변 글자를 이루는 토큰 수'와 같다.
    출력 상한(length)으로 끝난 경우에는 마지막 글자 토큰 하나의 로그확률이 빠져 개수가 1 모자란다(평균 p_tok에는
    영향이 미미하다).
    기록은 로짓 그대로(온도 1)의 분포다. temperature가 0보다 커도 온도를 적용하기 전 값이다.
    처리기 안의 오류는 생성을 망치지 않게 삼키고(경고 1회), 이 수집기를 무효로 표시해 result()가 None을 준다
    (일부만 모은 값으로 신뢰도를 계산하지 않는다).
    """

    def __init__(self) -> None:
        self._values: list[float] = []
        self._pending: Any = None  # 직전 호출의 로짓 복사본(float64)
        self._pending_lse: float = 0.0
        self._first_len: int | None = None
        self._broken = False

    def __call__(self, input_ids: Any, scores: Any) -> Any:
        """llama-cpp-python 처리기 규격. scores를 바꾸지 않고 그대로 돌려준다."""
        if not self._broken:
            try:
                self._observe(input_ids, scores)
            except Exception:
                self._broken = True
                self._pending = None
                try:  # 로그 호출이 실패해도 생성 쪽으로 예외를 내지 않는다
                    logger.warning("토큰 로그확률을 모으다 오류가 나 이번 생성의 로그확률을 버립니다", exc_info=True)
                except Exception:
                    pass
        return scores

    def _observe(self, input_ids: Any, scores: Any) -> None:
        import numpy as np

        length = len(input_ids)
        if self._first_len is None:
            self._first_len = length  # 첫 호출: 프롬프트 토큰뿐
        else:
            if length != self._first_len + len(self._values) + 1:
                raise ValueError(f"input_ids 길이가 예상과 다릅니다({length})")
            token = int(input_ids[-1])
            self._values.append(float(self._pending[token] - self._pending_lse))
        row = np.array(scores, dtype=np.float64)  # 복사. llama-cpp-python이 같은 배열을 이어 쓸 수 있다
        peak = float(np.max(row))
        self._pending_lse = peak + float(np.log(np.sum(np.exp(row - peak))))
        self._pending = row

    def result(self) -> list[float] | None:
        """모은 로그확률(생성 끝 뒤에 부른다). 무효면 None. 대기 중이던 로짓은 여기서 버린다."""
        self._pending = None
        return None if self._broken else list(self._values)


def _logits_processor_list(llama_cpp: Any, processor: Any) -> Any:
    """llama-cpp-python의 LogitsProcessorList로 처리기를 감싼다. 모듈이 없으면(가짜 시험) 평범한 list.

    실제 Llama는 이 목록 자체를 함수처럼 부르므로(list 하위 클래스에 __call__이 있다) 평범한 list로는 안 된다.
    최상위에 없으면 llama_cpp.llama 안에서 찾는다.
    """
    factory = getattr(llama_cpp, "LogitsProcessorList", None) or getattr(
        getattr(llama_cpp, "llama", None), "LogitsProcessorList", None
    )
    return factory([processor]) if factory is not None else [processor]


def _decode_status(exc: BaseException) -> int | None:
    """llama-cpp-python의 'llama_decode returned N' 오류에서 N. 이 형식이 아니면 None."""
    match = _DECODE_ABORTED.search(str(exc))
    return int(match.group(1)) if match else None


def _resolve_gguf(path: Path) -> Path:
    """파일이면 그대로, 폴더면 그 안의 GGUF 하나를 고른다(확장자 대소문자 무관).

    여러 조각으로 나뉜 모델(…-00001-of-00002.gguf)이면 첫 조각을 고른다. llama.cpp는 첫 조각만 주면
    나머지 조각을 함께 읽는다. 고를 수 없으면(없음, 서로 다른 모델 여러 개) FileNotFoundError.
    """
    if path.is_file():
        return path
    candidates = sorted(p for p in path.iterdir() if p.suffix.lower() == ".gguf") if path.is_dir() else []
    if len(candidates) > 1 and all(_SPLIT_PART.search(p.stem) for p in candidates):
        candidates = [p for p in candidates if (part := _SPLIT_PART.search(p.stem)) and part.group(1) == "00001"]
    if len(candidates) != 1:
        raise FileNotFoundError(f"{path}에서 GGUF 모델 파일을 하나로 정할 수 없습니다(찾은 수: {len(candidates)})")
    return candidates[0]


def _warn_if_no_chat_template(llama: Any, gguf: Path) -> None:
    """ISS-001: GGUF에 채팅 템플릿이 없으면 경고한다.

    llama-cpp-python은 템플릿이 없으면 llama-2 형식으로 바꾸고 verbose=False면 아무것도 남기지 않는다.
    모델에 맞지 않는 형식이면 종료 토큰이 나오지 않거나(E-23) 답이 엉뚱해진다. Qwen2.5 GGUF에는 템플릿이 있다.
    """
    metadata = getattr(llama, "metadata", None) or {}
    if "tokenizer.chat_template" not in metadata:
        logger.warning(
            "%s에 채팅 템플릿(tokenizer.chat_template)이 없어 llama-cpp-python 기본 형식(%s)으로 프롬프트를 "
            "감쌉니다. 모델에 맞지 않는 형식이면 답이 끝나지 않거나 엉뚱해질 수 있습니다",
            gguf.name,
            getattr(llama, "chat_format", None),
        )


class _NativeLogRouter:
    """llama.cpp 로그 콜백. 조각을 줄 단위로 모아 logging으로 넘긴다(ISS-093).

    llama.cpp는 한 줄을 여러 번에 나눠 보낼 수 있다(_GGML_LOG_CONT). 이어 붙인 조각은 앞 메시지의 등급을 따른다.
    줄바꿈 없이 끝난 메시지는 다음 메시지가 오거나 release()가 불리면 남긴다. 모르는 등급은 놓치지 않도록
    WARNING으로 본다. hold()와 release() 사이의 기록은 모아 두었다가 release()에서 남긴다(겹쳐 불러도 된다).
    기록(LogRecord)은 줄이 끝난 시각과 스레드로 만들고, 남기기는 잠금 밖에서 한다. 처리기·필터가 다시
    llama.cpp 로그를 부르게 해도 같은 스레드가 멈추지 않는다. 대신 여러 스레드가 동시에 남기면 순서가
    섞일 수 있다(llama.cpp는 거의 부른 스레드에서만 로그를 낸다). 남기다 생긴 오류는 stderr에 쓰고 넘어간다.
    """

    def __init__(self, target: logging.Logger) -> None:
        self._target = target
        self._level = logging.DEBUG
        self._buffer = ""
        self._held: list[logging.LogRecord] = []
        self._hold_depth = 0
        self._lock = threading.Lock()  # 여러 스레드에서 동시에 불릴 수 있다
        self.callback: Any = None  # llama_log_set에 넘긴 ctypes 콜백. GC되면 llama.cpp가 해제된 함수를 부른다

    def __call__(self, level: int, text: bytes | None, _user_data: Any = None) -> None:
        piece = (text or b"").decode("utf-8", errors="replace")
        with self._lock:
            ready: list[logging.LogRecord] = []
            if level != _GGML_LOG_CONT:
                ready += self._take_line()
                self._level = _GGML_LOG_LEVELS.get(level, logging.WARNING)
            self._buffer += piece
            if self._buffer.endswith("\n"):
                ready += self._take_line()
            if self._hold_depth:
                self._held += ready
                ready = []
        self._emit(ready)

    def hold(self) -> None:
        """release()까지 기록을 남기지 않고 모은다."""
        with self._lock:
            self._hold_depth += 1

    def release(self) -> None:
        """hold()를 하나 푼다. 모두 풀리면 모아 둔 기록과 줄바꿈 없이 남은 조각을 남긴다."""
        with self._lock:
            self._hold_depth = max(0, self._hold_depth - 1)
            if self._hold_depth:
                return
            ready, self._held = self._held + self._take_line(), []
        self._emit(ready)

    def _take_line(self) -> list[logging.LogRecord]:
        line, self._buffer = self._buffer.rstrip("\n"), ""
        # Logger.handle()는 등급을 보지 않으므로 여기서 거른다(빠지면 INFO 설정에서도 DEBUG 수백 줄이 나온다)
        if not line.strip() or not self._target.isEnabledFor(self._level):
            return []
        try:
            record = self._target.makeRecord(
                self._target.name, self._level, "llama.cpp", 0, "%s", (line,), None, func="(llama.cpp)"
            )
        except Exception:  # 사용자 정의 기록 공장(record factory) 오류도 적재 결과를 덮지 않게 한다
            if logging.raiseExceptions:
                traceback.print_exc()
            return []
        return [record]

    def _emit(self, ready: list[logging.LogRecord]) -> None:
        for record in ready:
            try:
                self._target.handle(record)
            except Exception:  # 로거 필터 오류 등. 적재 결과나 원래 예외를 덮지 않고, 남은 기록도 계속 남긴다
                if logging.raiseExceptions:
                    traceback.print_exc()


def _route_native_logs(llama_cpp: Any) -> _NativeLogRouter | None:
    """llama.cpp 로그 콜백을 _NativeLogRouter로 바꿔 건다. 프로세스에 한 번만 걸고, 건 router를 돌려준다.

    콜백은 프로세스 전체에 하나라서, 이 엔진이 적재된 뒤에는 llama.cpp가 stderr에 직접 내던 출력이 모두
    logging으로 간다. llama-cpp-python이 verbose=True일 때 print로 내는 안내는 그대로 stderr에 나온다.
    로그 API가 없는 모듈(시험용 가짜 등)이면 건너뛰고 None을 돌려준다.
    """
    global _native_log_router
    with _native_log_lock:  # 동시에 적재해도 콜백을 두 번 걸지 않는다(먼저 건 콜백이 GC되면 프로세스가 죽는다)
        if _native_log_router is not None:
            return _native_log_router
        callback_type = getattr(llama_cpp, "llama_log_callback", None)
        log_set = getattr(llama_cpp, "llama_log_set", None)
        if callback_type is None or log_set is None:
            return None
        router = _NativeLogRouter(logging.getLogger(f"{__name__}.llama_cpp"))
        router.callback = callback_type(router)
        log_set(router.callback, None)
        _native_log_router = router
        return router
