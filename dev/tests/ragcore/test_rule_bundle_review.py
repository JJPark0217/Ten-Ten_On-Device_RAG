"""Keep published rule versions immutable and deliver changed SAFE rules in a new version."""
import hashlib
from pathlib import Path

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules


RULES = Path(__file__).resolve().parents[3] / "rules"
# Published v1 snapshot from PR #31 before PR #48 edited the same version.
V1_SHA256 = "05302d4a8f5c311cad82daa733afecc737f4ee9d476afbda2e2034ce0b84bda6"


def test_published_rule_v1_has_unchanged_bytes():
    # core.autocrlf=true checkouts (Windows) turn the committed LF into CRLF.
    published = (RULES / "v1.json").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(published).hexdigest() == V1_SHA256


def test_rule_v2_bumps_version_without_republishing_v1_payload():
    old, latest = load_rules(RULES / "v1.json"), load_rules(RULES / "v2.json")
    assert old["version"] == 1
    assert latest["version"] == 2
    assert "안전" in old["numeric_qualifier_groups"]["차단값"]
    assert "안전" not in latest["numeric_qualifier_groups"]["차단값"]


# Published v2 snapshot (PR #48). A changed 허용 grouping ships as v3, never as an edit of v2.
V2_SHA256 = "3d3d9f7e2a3e4a92602331a52526738dc59a0cf064b1cc5a4da27fff9142ee01"


def test_published_rule_v2_has_unchanged_bytes():
    published = (RULES / "v2.json").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(published).hexdigest() == V2_SHA256


def test_rule_v3_splits_allowed_limit_from_the_range_word():
    v2, v3 = load_rules(RULES / "v2.json"), load_rules(RULES / "v3.json")
    assert v3["version"] == 3
    groups = v3["numeric_qualifier_groups"]
    assert groups["허용값"] == ["허용 범위", "허용"]
    assert groups["범위"] == ["범위"]
    assert {k: w for k, w in groups.items() if k not in ("허용값", "범위")} == \
        {k: w for k, w in v2["numeric_qualifier_groups"].items() if k != "범위"}
    assert {k: v for k, v in v3.items() if k not in ("version", "numeric_qualifier_groups")} == \
        {k: v for k, v in v2.items() if k not in ("version", "numeric_qualifier_groups")}
    assert default_rules_path().name != "v1.json"   # 기본 경로는 최신 판이다(test_rule_v4.py가 고정한다)
