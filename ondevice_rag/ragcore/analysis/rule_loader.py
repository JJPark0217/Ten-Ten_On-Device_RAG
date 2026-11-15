"""Load the team's versioned risk and equipment word lists."""
from __future__ import annotations

import json
from pathlib import Path

from .keyword_risk_rule import KeywordRiskRule
from .query_metadata_extractor import QueryMetadataExtractor
from ..safe.synonym_query_expander import SynonymQueryExpander


def load_rules(file_path: str | Path) -> dict:
    with Path(file_path).open(encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict) or "version" not in data:
        raise ValueError("Invalid rule bundle")
    risk = data.get("risk_keywords")
    if not isinstance(risk, dict) or not all(isinstance(risk.get(level), list) for level in ("HIGH", "MEDIUM")):
        raise ValueError("Risk bundle needs HIGH and MEDIUM keyword lists")
    for name in ("equipment", "synonyms"):
        if not isinstance(data.get(name, {}), dict):
            raise ValueError(f"{name} must be an object")
    if not isinstance(data.get("measured_terms", []), list):
        raise ValueError("measured_terms must be a list")
    groups = data.get("numeric_qualifier_groups", {})
    if not isinstance(groups, dict) or any(
        not isinstance(group, str) or not isinstance(words, list) or
        not all(isinstance(word, str) and word.strip() for word in words)
        for group, words in groups.items()
    ):
        raise ValueError("numeric_qualifier_groups must map group names to string lists")
    return data


def default_rules_path() -> Path:
    """Use the repository dictionary for local development."""
    return Path(__file__).resolve().parents[3] / "rules" / "v1.json"


def make_rule_components(bundle: dict):
    risk = bundle["risk_keywords"]
    return (
        KeywordRiskRule(risk["HIGH"], risk["MEDIUM"]),
        QueryMetadataExtractor(bundle.get("equipment"), bundle.get("measured_terms")),
        SynonymQueryExpander(bundle.get("synonyms")),
    )
