"""Write one JSONL record for each question, even on failed queries."""
from __future__ import annotations
from datetime import datetime
from enum import Enum
from pathlib import Path
from dataclasses import is_dataclass, fields
import json
import logging
import math

from ondevice_rag.ragcore.domain.objects import ConfidenceAssessment
from ondevice_rag.ragcore.verification.key_fact_extractor import is_no_answer

logger = logging.getLogger(__name__)
_STAGES = ("analyze", "embed", "risk", "retrieve_1", "confidence", "decide", "expand_retrieve_2",
           "consistency", "generate", "answer_check", "network", "total")


def _jsonable(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return {field.name: _jsonable(getattr(value, field.name)) for field in fields(value) if field.name != "embedding"}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None      # NaN·무한대는 JSON으로 쓸 수 없어(allow_nan=False) 그 질문의 로그 줄 전체가 빠진다. 값 하나만 비운다
    return value


class QueryLogWriter:
    def __init__(self, data_root=None):
        # The caller should pass paths.data_root. A deterministic repository path
        # avoids writing into an unrelated folder when started by systemd.
        base = Path(data_root) if data_root is not None else Path(__file__).resolve().parents[3] / "var"
        self.folder = base / "logs"

    def build_record(self, ctx) -> dict:
        # Without a first-pass assessment, keep the same keys as ConfidenceAssessment (all None).
        confidence = _jsonable(ctx.confidence) if ctx.confidence is not None else {
            field.name: None for field in fields(ConfidenceAssessment)
        }
        confidence["second_score"] = getattr(ctx, "second_score", None)
        risk = _jsonable(ctx.risk)
        check = _jsonable(ctx.answer_check)
        seeds = list(getattr(ctx, "recheck_seeds", None) or ()) or None
        if check is not None:
            check["seeds"] = seeds
        elif seeds is not None:
            # 재생성 중 취소·실패해 answer_check가 만들어지지 않았어도 시도한 시드는 남긴다(4.10절)
            check = {"seeds": seeds}
        def hits(result):
            if result is None:
                return None
            return [{key: getattr(item, key) for key in ("doc_name", "version", "page", "section", "access_level", "similarity")}
                    for item in result.hits]
        retrieval = {"first": hits(ctx.first), "second": hits(ctx.second),
                     "dropped_by_permission": sum(item.dropped_by_permission for item in (ctx.first, ctx.second) if item)}
        return {"query_id": ctx.query_id, "cancelled": bool(getattr(ctx, "cancelled", False)), "asked_at": _jsonable(ctx.asked_at), "question": ctx.question,
                "meta": _jsonable(ctx.meta), "device_id": ctx.device_id, "access_level": ctx.access_level,
                "db_version": ctx.db_version, "processed_by": _jsonable(getattr(ctx, "processed_by", None)),
                "operating_mode": _jsonable(ctx.operating_mode), "switched_to_offline": ctx.switched_to_offline,
                "risk": risk, "confidence": confidence, "resource": _jsonable(ctx.resource),
                "mode": {"decided_mode": _jsonable(ctx.decided_mode), "processing_mode": _jsonable(ctx.processing_mode),
                         "decision_reason": getattr(ctx, "decision_reason", None),
                         "abstain_reason": _jsonable(ctx.abstain.reason if ctx.abstain else None)},
                "retrieval": retrieval, "evidence": [{key: getattr(hit, key) for key in
                                                      ("doc_name", "version", "page", "section")} for hit in ctx.evidence],
                "answer_check": check,
                "llm_no_answer": is_no_answer(ctx.answer.text) if ctx.answer else None,
                "timing_ms": {key: ctx.timing_ms.get(key) for key in _STAGES},
                "peak_rss_mb": ctx.peak_rss_mb}

    def write(self, ctx) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            target = self.folder / f"query-{ctx.asked_at:%Y%m%d}.jsonl"
            with target.open("a", encoding="utf-8", newline="\n") as output:
                output.write(json.dumps(self.build_record(ctx), ensure_ascii=False, allow_nan=False) + "\n")
        except Exception:
            logger.exception("Could not write query log")
