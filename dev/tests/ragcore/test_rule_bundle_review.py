"""Keep published v1 immutable and deliver changed SAFE rules in v2."""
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
    assert default_rules_path().name == "v2.json"
