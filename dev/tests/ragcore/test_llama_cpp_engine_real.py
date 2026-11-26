"""LlamaCppEngine을 실제 llama-cpp-python과 GGUF 파일로 돌리는 시험(ISS-096).

다른 엔진 시험은 llama_cpp를 가짜로 바꿔서 돈다. 이 파일은 라이브러리 버전이 바뀌어도 엔진이 기대하는
동작(스트림 조각, 취소, 템플릿 확인, 로그 연결)이 그대로인지 확인한다.

llama-cpp-python이 설치돼 있고 환경 변수 ONDEVICE_RAG_TEST_GGUF가 GGUF 파일을 가리킬 때만 돈다. 아니면 건너뛴다.
작은 시험 모델이면 충분하다. 0.3.36에서는 ggml-org의 stories260K.gguf(약 1.1MB, 템플릿 없음)로 확인했다.
"""

from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

GGUF = os.environ.get("ONDEVICE_RAG_TEST_GGUF", "")
if not GGUF or not Path(GGUF).is_file():
    pytest.skip("ONDEVICE_RAG_TEST_GGUF가 GGUF 파일을 가리키지 않아 실제 라이브러리 시험을 건너뜁니다", allow_module_level=True)
pytest.importorskip("llama_cpp")

from ondevice_rag.ragcore.adapters import llama_cpp_engine as engine_module  # noqa: E402
from ondevice_rag.ragcore.adapters.llama_cpp_engine import LlamaCppEngine  # noqa: E402
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled  # noqa: E402
from ondevice_rag.ragcore.domain.objects import GenerationOptions  # noqa: E402

OPTIONS = GenerationOptions(max_tokens=24, temperature=0.0, seed=42)
PROMPT = "Tell me a story about a cat."
NATIVE_LOGGER = f"{engine_module.__name__}.llama_cpp"


def _load(**kwargs) -> LlamaCppEngine:
    return LlamaCppEngine.from_path(GGUF, n_ctx=512, n_threads=2, **kwargs)


def test_real_generation_is_repeatable():
    engine = _load()
    first = engine.generate(PROMPT, OPTIONS)
    second = engine.generate(PROMPT, OPTIONS)
    assert first.text
    assert first.text == second.text  # temperature 0이면 같은 입력에 같은 답(NFR-10 재현성)
    assert first.elapsed_ms > 0


def test_real_chat_template_warning_matches_library_fallback(caplog):
    # 엔진의 판단을 라이브러리의 실제 대체 동작(chat_format이 llama-2로 바뀜)에 맞춰 본다
    with caplog.at_level(logging.WARNING, logger=engine_module.__name__):
        engine = _load()
    warned = any("채팅 템플릿" in r.getMessage() for r in caplog.records)
    assert warned == (engine._llama.chat_format == "llama-2")


def test_real_load_errors_reach_stderr_handler(tmp_path):
    # caplog는 메모리 처리기라 stdout·stderr 차단을 지나친다. 실제 stderr 처리기로 별도 프로세스에서 본다
    broken = tmp_path / "broken.gguf"
    broken.write_bytes(b"XXXX" + bytes(60))  # GGUF 머리가 아니다
    script = (
        "import logging, sys\n"
        "logging.basicConfig(stream=sys.stderr, level=logging.DEBUG, format='%(levelname)s %(name)s: %(message)s')\n"
        "from ondevice_rag.ragcore.adapters.llama_cpp_engine import LlamaCppEngine\n"
        "try:\n"
        "    LlamaCppEngine.from_path(sys.argv[1], n_ctx=512, n_threads=1)\n"
        "except ValueError:\n"
        "    sys.exit(3)\n"
    )
    paths = (str(p) or os.getcwd() for p in sys.path)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths), PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", script, str(broken)], env=env, capture_output=True, timeout=120,
    )
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 3, stderr
    assert f"ERROR {NATIVE_LOGGER}:" in stderr, stderr  # 실패 원인(llama.cpp ERROR)이 stderr에 남는다


def test_real_cancel_mid_stream_then_next_generation_is_unaffected():
    checks = {"n": 0, "limit": None}
    ended = []

    def cancel_requested() -> bool:
        checks["n"] += 1
        return checks["limit"] is not None and checks["n"] > checks["limit"]

    engine = _load(cancel_requested=cancel_requested, on_generation_end=lambda: ended.append(1))
    baseline = engine.generate(PROMPT, OPTIONS).text
    checks.update(n=0, limit=3)  # 시작 전 확인 1번과 스트림 안 확인 2번은 통과하고, 네 번째에서 취소한다
    with pytest.raises(GenerationCancelled):
        engine.generate(PROMPT, OPTIONS)
    checks.update(n=0, limit=None)
    assert engine.generate(PROMPT, OPTIONS).text == baseline  # 멈춘 뒤에도 같은 객체로 같은 답
    assert ended == [1, 1, 1]  # 성공·취소·성공 모두 생성 종료를 알린다


def test_real_native_errors_reach_logging(caplog):
    engine = _load()
    llama = engine._llama
    with caplog.at_level(logging.DEBUG, logger=NATIVE_LOGGER):
        with pytest.raises(RuntimeError):
            llama.eval([llama.n_vocab() + 10])  # 없는 토큰: llama.cpp가 ERROR 로그를 남기고 디코딩을 거부한다
    errors = [r.getMessage() for r in caplog.records if r.name == NATIVE_LOGGER and r.levelno == logging.ERROR]
    assert any("invalid token" in message for message in errors), errors
    assert engine.generate(PROMPT, OPTIONS).text  # 오류 뒤에도 계속 쓸 수 있다


def test_real_count_tokens_matches_library_tokenizer():
    # C-30 count_tokens(ISS-161): 실제 토크나이저와 같은 수를 돌려주고, BOS를 세지 않는다
    engine = _load()
    bos = engine._llama.token_bos()
    for text in (PROMPT, "압력 100 kPa를 넘으면 경보"):
        with_bos = engine._llama.tokenize(text.encode("utf-8"), add_bos=True, special=False)
        expected = len(with_bos) - (1 if with_bos and with_bos[0] == bos else 0)   # BOS만 뺀 수
        assert engine.count_tokens(text) == expected > 0
    assert engine.count_tokens("") == 0


def test_real_logprobs_count_matches_output_tokens():
    # V-06: want_logprobs=True면 고른 토큰마다 로그확률이 하나씩 나온다. 상한에 닿은 경우만 1개 적을 수 있다.
    # 출력 토큰 수는 글을 다시 토큰화해서 센 값이라 라이브러리 버전에 따라 어긋나면 이 시험이 먼저 알려 준다.
    engine = _load()
    out = engine.generate(PROMPT, GenerationOptions(max_tokens=24, temperature=0.0, seed=42, want_logprobs=True))
    assert out.text
    assert out.token_logprobs is not None
    produced = engine.count_tokens(out.text)
    assert 0 <= produced - len(out.token_logprobs) <= 1, (produced, len(out.token_logprobs))
    assert all(math.isfinite(value) for value in out.token_logprobs)


def test_real_regeneration_with_prompt_cache_reuse_returns_text():
    # V-07(ISS-197): 같은 프롬프트로 첫 생성 뒤 reuse_prompt_cache=True로 다른 시드로 다시 만들어도 예외 없이 글이 나온다.
    # 같다/다르다는 확인하지 않는다(재생성은 일부러 시드·온도를 바꾼다)
    # ISS-211: 글이 나오는지만 보지 않고, 재사용 때 실제로 프롬프트를 다시 처리하지 않았는지(eval에 넘긴 토큰 수)와
    # 로그확률 수도 본다. reset 횟수는 라이브러리 안에서도 불러 신호로 쓰지 않는다
    engine = _load()
    evaluated = []
    real_eval = engine._llama.eval
    engine._llama.eval = lambda tokens: (evaluated.append(len(tokens)), real_eval(tokens))[1]
    first = engine.generate(PROMPT, GenerationOptions(max_tokens=24, temperature=0.0, seed=42, want_logprobs=True))
    assert first.text
    first_count, evaluated[:] = sum(evaluated), []
    again = engine.generate(PROMPT, GenerationOptions(max_tokens=24, temperature=0.7, seed=11, want_logprobs=True),
                            reuse_prompt_cache=True)
    assert again.text.strip()
    again_count, evaluated[:] = sum(evaluated), []
    prompt_tokens = engine.count_tokens(PROMPT)
    # 프롬프트를 다시 처리하지 않았다: 생성한 토큰과 마지막 프롬프트 토큰 몇 개만 eval한다(첫 생성은 프롬프트 전체)
    assert again_count <= engine.count_tokens(again.text) + 3 < first_count, (first_count, again_count)
    assert again.token_logprobs is not None
    assert 0 <= engine.count_tokens(again.text) - len(again.token_logprobs) <= 1
    assert all(math.isfinite(value) for value in again.token_logprobs)
    other = engine.generate(PROMPT + " Again.", GenerationOptions(max_tokens=8, temperature=0.0, seed=42),
                            reuse_prompt_cache=True)
    assert other.text
    assert sum(evaluated) >= prompt_tokens                    # 다른 프롬프트면 켜 둬도 비우고 처음부터 처리한다
