"""Ollama-backed server LLM adapter (checklist C-32, design §4.2/§5.6)."""
from __future__ import annotations

import time
from typing import Any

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
        client: Any | None = None,
    ) -> None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("Ollama model_id must be a non-empty string")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.model_id = model_id.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self.keep_alive = keep_alive
        self._owns_client = client is None
        if client is None:
            try:
                import httpx
            except ImportError as exc:
                raise RuntimeError("OllamaEngine requires httpx") from exc
            client = httpx.Client(base_url=self.base_url, timeout=self.timeout_s)
        self._client = client

    def generate(self, prompt: str, options: GenerationOptions) -> LlmOutput:
        if not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if not isinstance(options, GenerationOptions):
            raise TypeError("options must be GenerationOptions")
        if isinstance(options.max_tokens, bool) or options.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        ollama_options: dict[str, Any] = {
            "num_predict": int(options.max_tokens),
            "temperature": float(options.temperature),
        }
        if options.seed is not None:
            ollama_options["seed"] = int(options.seed)
        payload = {
            "model": self.model_id,
            "prompt": prompt,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": ollama_options,
        }
        started = time.perf_counter()
        response = self._client.post("/api/generate", json=payload)
        response.raise_for_status()
        body = response.json()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        generated = body.get("response")
        if not isinstance(generated, str):
            raise RuntimeError("Ollama response did not contain text")
        raw_logprobs = body.get("logprobs")
        token_logprobs: list[float] | None = None
        if isinstance(raw_logprobs, list):
            values: list[float] = []
            for item in raw_logprobs:
                value = item.get("logprob") if isinstance(item, dict) else item
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    values.append(float(value))
                else:
                    values = []
                    break
            if values:
                token_logprobs = values
        total_ns = body.get("total_duration")
        duration_ms = float(total_ns / 1_000_000) if isinstance(total_ns, int) and total_ns > 0 else elapsed_ms
        return LlmOutput(
            text=generated,
            token_logprobs=token_logprobs if options.want_logprobs else None,
            elapsed_ms=duration_ms,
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
