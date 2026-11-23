"""오프라인 답변 재확인 설정 RecheckConfig (상세설계서 6.4절·7.5절, 체크리스트 V-14).

config.yaml의 recheck 섹션을 읽어 검증한다. 섹션이 없으면 설계서 초기값을 쓴다. 알 수 없는 키·틀린 값은
RecheckConfigError로 알려, 오타가 조용히 기본값이 되지 않게 한다.

    answer_confidence_min  이 값 이상이면 다시 만들지 않고 통과한다. 0 < x <= 1
    weights                답변 신뢰도 가중치 (p_tok, s1, g) 순서. 각 0 이상, 합 1
    temperature            재생성 온도. 0이면 같은 답만 나오므로 0 < x <= 2
    seeds                  재생성 시드. 0 이상의 정수, 비어 있지 않고 서로 달라야 하며, 개수가 재생성 횟수다
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_ANSWER_CONFIDENCE_MIN = 0.6
DEFAULT_WEIGHTS = (0.4, 0.2, 0.4)
DEFAULT_TEMPERATURE = 0.7
DEFAULT_SEEDS = (11, 23)
# AnswerAgreementJudge.find_majority는 답변 5개까지 받는다(첫 답변 + 재생성 4회)
MAX_REGENERATIONS = 4
_KEYS = ("answer_confidence_min", "weights", "temperature", "seeds")
_WEIGHT_SUM_TOLERANCE = 1e-6
_MAX_TEMPERATURE = 2.0


class RecheckConfigError(ValueError):
    """recheck 설정이 틀렸다. 어떤 키인지 메시지에 담는다."""


def _number(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RecheckConfigError(f"recheck.{key}는 유한한 수여야 합니다: {value!r}")
    return float(value)


@dataclass(frozen=True)
class RecheckConfig:
    answer_confidence_min: float = DEFAULT_ANSWER_CONFIDENCE_MIN
    weights: tuple[float, float, float] = DEFAULT_WEIGHTS
    temperature: float = DEFAULT_TEMPERATURE
    seeds: tuple[int, ...] = DEFAULT_SEEDS

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> RecheckConfig:
        """설정 전체 dict(config.yaml을 읽은 것)에서 recheck 섹션을 읽는다. 섹션이 없으면 기본값."""
        section = (raw or {}).get("recheck")
        if section is None:
            return cls()
        if not isinstance(section, Mapping):
            raise RecheckConfigError(f"recheck는 설정 묶음이어야 합니다: {section!r}")
        unknown = sorted(str(key) for key in section if key not in _KEYS)
        if unknown:
            raise RecheckConfigError(f"recheck에 알 수 없는 키가 있습니다: {', '.join(unknown)}")

        minimum = _number(section.get("answer_confidence_min", DEFAULT_ANSWER_CONFIDENCE_MIN),
                          "answer_confidence_min")
        if not 0 < minimum <= 1:
            raise RecheckConfigError(f"recheck.answer_confidence_min은 0 초과 1 이하여야 합니다: {minimum}")

        weights_raw = section.get("weights", DEFAULT_WEIGHTS)
        if not isinstance(weights_raw, (list, tuple)) or len(weights_raw) != 3:
            raise RecheckConfigError(f"recheck.weights는 수 3개(p_tok, s1, g)여야 합니다: {weights_raw!r}")
        weights = tuple(_number(item, "weights") for item in weights_raw)
        if any(item < 0 for item in weights):
            raise RecheckConfigError(f"recheck.weights는 0 이상이어야 합니다: {weights_raw!r}")
        if abs(sum(weights) - 1.0) > _WEIGHT_SUM_TOLERANCE:
            raise RecheckConfigError(f"recheck.weights의 합은 1이어야 합니다: {weights_raw!r}")

        temperature = _number(section.get("temperature", DEFAULT_TEMPERATURE), "temperature")
        if not 0 < temperature <= _MAX_TEMPERATURE:
            raise RecheckConfigError(f"recheck.temperature는 0 초과 {_MAX_TEMPERATURE} 이하여야 합니다: {temperature}")

        seeds_raw = section.get("seeds", DEFAULT_SEEDS)
        if not isinstance(seeds_raw, (list, tuple)) or not seeds_raw:
            raise RecheckConfigError(f"recheck.seeds는 비어 있지 않은 정수 목록이어야 합니다: {seeds_raw!r}")
        if len(seeds_raw) > MAX_REGENERATIONS:
            raise RecheckConfigError(f"recheck.seeds는 {MAX_REGENERATIONS}개 이하여야 합니다(판정기는 답변 5개까지): "
                                     f"{seeds_raw!r}")
        if any(isinstance(item, bool) or not isinstance(item, int) for item in seeds_raw):
            raise RecheckConfigError(f"recheck.seeds는 정수여야 합니다: {seeds_raw!r}")
        if any(item < 0 for item in seeds_raw):   # llama-cpp-python에서 -1은 무작위 시드라 재현이 깨진다(NFR-10)
            raise RecheckConfigError(f"recheck.seeds는 0 이상이어야 합니다: {seeds_raw!r}")
        if len(set(seeds_raw)) != len(seeds_raw):
            raise RecheckConfigError(f"recheck.seeds는 서로 달라야 합니다(같으면 같은 답이 반복됨): {seeds_raw!r}")

        return cls(answer_confidence_min=minimum, weights=weights, temperature=temperature,  # type: ignore[arg-type]
                   seeds=tuple(seeds_raw))
