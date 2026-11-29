"""Ollama-backed server LLM adapter (checklist C-32, design §4.2/§5.6)."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.adapters.special_tokens import neutralize_special_marks
from ondevice_rag.ragcore.domain.objects import GenerationOptions, LlmOutput


class OllamaEngine:
    """One Ollama model instance implementing the shared LlmEngine port."""

    def __init__(
        self,
        model_id: str = "qwen2.5:7b",
        *,
        base_url: str = "http://127.0.0.1:11434",
        timeout_s: float = 60.0,
        keep_alive: str | int = -1,
        tokenizer: Any | None = None,
        num_ctx: int = 4096,
        client: Any | None = None,
    ) -> None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("Ollama model_id must be a non-empty string")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.model_id = model_id.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        if isinstance(num_ctx, bool) or not isinstance(num_ctx, int) or num_ctx <= 0:
            raise ValueError("num_ctx must be a positive integer")
        self.keep_alive = keep_alive
        self.tokenizer = tokenizer
        self.num_ctx = num_ctx
        self._owns_client = client is None
        if client is None:
            try:
                import httpx
            except ImportError as exc:
                raise RuntimeError("OllamaEngine requires httpx") from exc
            client = httpx.Client(base_url=self.base_url, timeout=self.timeout_s)
        self._client = client

    def count_tokens(self, text: str) -> int:
        """Count prompt tokens with the same local tokenizer loaded by the runtime."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if self.tokenizer is None:
            raise RuntimeError("OllamaEngine requires the configured local tokenizer for token counting")
        safe_text = neutralize_special_marks(text)
        try:
            encoded = self.tokenizer.encode(safe_text, add_special_tokens=False)
        except TypeError:
            encoded = self.tokenizer.encode(safe_text)
        return len(encoded)

    def generate(
        self,
        prompt: str,
        options: GenerationOptions,
        *,
        cancel_requested: Callable[[], bool] | None = None,
        timeout_s: float | None = None,
        system_prompt: str | None = None,
    ) -> LlmOutput:
        if not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        if not isinstance(options, GenerationOptions):
            raise TypeError("options must be GenerationOptions")
        if isinstance(options.max_tokens, bool) or options.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        effective_timeout = self.timeout_s if timeout_s is None else min(self.timeout_s, float(timeout_s))
        if effective_timeout <= 0:
            raise TimeoutError("Ollama request deadline has expired")

        ollama_options: dict[str, Any] = {
            "num_predict": int(options.max_tokens),
            "temperature": float(options.temperature),
            "num_ctx": self.num_ctx,
        }
        if options.seed is not None:
            ollama_options["seed"] = int(options.seed)
        messages: list[dict[str, str]] = []
        if system_prompt is not None:
            messages.append({"role": "system", "content": neutralize_special_marks(system_prompt)})
        messages.append({"role": "user", "content": neutralize_special_marks(prompt)})
        payload = {
            "model": self.model_id,
            "messages": messages,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": ollama_options,
        }
        started = time.perf_counter()
        pieces: list[str] = []
        logprob_values: list[float] = []
        final_chunk: dict[str, Any] = {}

        # Streaming lets this request observe its own cancellation flag between
        # response chunks and close the HTTP response instead of leaving Ollama busy.
        with self._client.stream(
            "POST", "/api/chat", json=payload, timeout=effective_timeout
        ) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if cancel_requested is not None and cancel_requested():
                    raise GenerationCancelled("Query cancelled")
                if not line:
                    continue
                chunk = json.loads(line)
                if not isinstance(chunk, dict):
                    raise RuntimeError("Ollama returned an invalid streaming response")
                if chunk.get("error"):
                    raise RuntimeError(f"Ollama generation failed: {chunk['error']}")
                message = chunk.get("message")
                fragment = (
                    message.get("content", "")
                    if isinstance(message, dict)
                    else chunk.get("response", "")
                )
                if isinstance(fragment, str):
                    pieces.append(fragment)
                raw_logprobs = chunk.get("logprobs")
                if isinstance(raw_logprobs, list):
                    for item in raw_logprobs:
                        value = item.get("logprob") if isinstance(item, dict) else item
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            logprob_values.append(float(value))
                if chunk.get("done") is True:
                    final_chunk = chunk
                    break

        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        generated = "".join(pieces)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if not generated and not final_chunk:
            raise RuntimeError("Ollama response did not contain generated text")
        total_ns = final_chunk.get("total_duration")
        duration_ms = (
            float(total_ns / 1_000_000)
            if isinstance(total_ns, int) and total_ns > 0
            else elapsed_ms
        )
        return LlmOutput(
            text=generated,
            token_logprobs=logprob_values if options.want_logprobs and logprob_values else None,
            elapsed_ms=duration_ms,
            truncated=final_chunk.get("done_reason") == "length",
        )

    def ensure_ready(self) -> None:
        """Verify the configured model is installed and warm it before API startup (R-03)."""
        response = self._client.get("/api/tags")
        response.raise_for_status()
        body = response.json()
        models = body.get("models", []) if isinstance(body, dict) else []
        available = {
            item.get("name") for item in models
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if self.model_id not in available:
            raise RuntimeError(
                f"Ollama model '{self.model_id}' is not installed in the offline Ollama service"
            )
        self.generate(" ", GenerationOptions(max_tokens=1, temperature=0.0, seed=0))

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
