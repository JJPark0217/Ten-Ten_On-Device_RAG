"""Load the team's versioned risk and equipment word lists."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .keyword_risk_rule import KeywordRiskRule
from .query_metadata_extractor import QueryMetadataExtractor
from ..safe.synonym_query_expander import SynonymQueryExpander


def load_rules(file_path: str | Path) -> dict:
    """Read a flat rule file (top-level ``version`` plus the word lists) and validate it with ``validate_rules``."""
    with Path(file_path).open(encoding="utf-8") as source:
        data = json.load(source)
    return validate_rules(data)


def _words(label: str, value: object) -> None:
    """A list whose items are all non-blank strings. A blank keyword matches almost every question."""
    if not isinstance(value, list) or not all(isinstance(word, str) and word.strip() for word in value):
        raise ValueError(f"{label} must be a list of non-empty strings")


def _alias_items(label: str, value: object) -> None:
    """Aliases the consumers accept: a non-empty string or a list of non-empty strings."""
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{label} must not be an empty string")
        return
    _words(label, value)


def validate_rules(data: object) -> dict:
    """Check the structure and the word lists of a flat rule bundle and return it unchanged.

    The same checks run for a file (``load_rules``) and for a dict built elsewhere (the server's publish, the
    device's synced rules). ``QueryPipeline(rule_bundle=...)`` does not validate, so callers pass a bundle through
    this function first. Messages never contain the words themselves.
    """
    if not isinstance(data, dict) or "version" not in data:
        raise ValueError("Invalid rule bundle")
    risk = data.get("risk_keywords")
    if not isinstance(risk, dict) or not all(isinstance(risk.get(level), list) for level in ("HIGH", "MEDIUM")):
        raise ValueError("Risk bundle needs HIGH and MEDIUM keyword lists")
    for level in ("HIGH", "MEDIUM"):
        _words(f"risk_keywords.{level}", risk[level])
    for name in ("equipment", "synonyms"):
        if not isinstance(data.get(name, {}), dict):
            raise ValueError(f"{name} must be an object")
    if not isinstance(data.get("measured_terms", []), list):
        raise ValueError("measured_terms must be a list")
    _words("measured_terms", data.get("measured_terms", []))
    for key, aliases in data.get("synonyms", {}).items():
        if not key.strip():
            raise ValueError("synonyms keys must not be empty")
        _alias_items("synonyms values", aliases)
    for key, entry in data.get("equipment", {}).items():
        if not key.strip():
            raise ValueError("equipment keys must not be empty")
        if isinstance(entry, dict):
            if entry.get("aliases") is not None:
                _alias_items("equipment aliases", entry["aliases"])
        elif entry is not None:
            _alias_items("equipment aliases", entry)
    groups = data.get("numeric_qualifier_groups", {})
    if not isinstance(groups, dict) or any(
        not isinstance(group, str) or not isinstance(words, list) or
        not all(isinstance(word, str) and word.strip() for word in words)
        for group, words in groups.items()
    ):
        raise ValueError("numeric_qualifier_groups must map group names to string lists")
    return data


def latest_rules_path(rules_dir: str | Path) -> Path:
    """rules_dir 안의 v<판>.json 중 판 번호(숫자)가 가장 큰 파일. v10이 v9보다 높다. 하나도 없으면 FileNotFoundError.

    서버가 시작할 때 게시하는 판(server/run.py)과 단말기 첫 부팅·QueryPipeline의 기본 규칙(default_rules_path)이
    같은 판을 고르게 이 함수 하나로 모은다(ISS-189)."""
    candidates = []
    for path in Path(rules_dir).glob("v*.json"):
        match = re.fullmatch(r"v(\d+)\.json", path.name)
        if match:
            candidates.append((int(match.group(1)), path))
    if not candidates:
        raise FileNotFoundError(f"No versioned rule source found under {Path(rules_dir)}/v<version>.json")
    return max(candidates, key=lambda item: item[0])[1]


def default_rules_path() -> Path:
    """The repository's latest versioned dictionary (rules/v<N>.json)."""
    return latest_rules_path(Path(__file__).resolve().parents[3] / "rules")


def make_rule_components(bundle: dict):
    risk = bundle["risk_keywords"]
    return (
        KeywordRiskRule(risk["HIGH"], risk["MEDIUM"]),
        QueryMetadataExtractor(bundle.get("equipment"), bundle.get("measured_terms")),
        SynonymQueryExpander(bundle.get("synonyms")),
    )
