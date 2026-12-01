"""공통 코어 시험 도우미.

저장소의 기본 규칙(default_rules_path)은 가장 큰 번호의 rules/v<N>.json이라 판이 오를 때마다 바뀐다.
v5부터 장비 사전이 시연용 매뉴얼(PU-300·GN-150·CP-220)로 바뀌었으므로, MEP-803A·PUMP-01 장비를 전제로 쓴
시험은 이 fixture로 v4 규칙에 고정한다(pytestmark = pytest.mark.usefixtures("rules_v4")).
"""
from __future__ import annotations

from pathlib import Path

import pytest

RULES_V4 = Path(__file__).resolve().parents[3] / "rules" / "v4.json"


@pytest.fixture
def rules_v4(request, monkeypatch):
    """기본 규칙 경로를 rules/v4.json으로 고정한다. 기본 규칙을 읽는 모듈과 시험 모듈의 이름을 모두 바꾼다."""
    import dev.eval.baseline_rag as baseline_rag
    import ondevice_rag.device.sync.device_rule_store as device_rule_store
    import ondevice_rag.ragcore.analysis.rule_loader as rule_loader
    import ondevice_rag.ragcore.pipeline.query_pipeline as query_pipeline

    for module in (rule_loader, query_pipeline, baseline_rag, device_rule_store, request.module):
        if hasattr(module, "default_rules_path"):
            monkeypatch.setattr(module, "default_rules_path", lambda: RULES_V4)
    return RULES_V4
