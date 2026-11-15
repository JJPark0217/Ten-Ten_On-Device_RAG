"""Summarize query JSONL logs into the metrics from design section 10.2."""
from __future__ import annotations
import argparse
import json
import math
from collections import Counter, defaultdict
from glob import glob
from pathlib import Path


def read_jsonl(path):
    files = [Path(item) for item in sorted(glob(path))] if any(char in path for char in "*?") else [Path(path)]
    rows = []
    for file in files:
        if file.is_dir():
            files += sorted(file.glob("*.jsonl"))
            continue
        if file.is_file():
            for raw in file.read_text(encoding="utf-8").splitlines():
                if raw.strip():
                    rows.append(json.loads(raw))
    return rows


def ratio(numerator, denominator):
    return round(numerator / denominator, 5) if denominator else None


def quantile(data, q):
    if not data:
        return None
    values = sorted(data)
    index = (len(values) - 1) * q
    low, high = int(index), math.ceil(index)
    return round(values[low] + (values[high] - values[low]) * (index - low), 3)


def _is_network_summary(row):
    """D-39 writes a network timing row for the same server question."""
    timing = row.get("timing_ms") or {}
    return (not row.get("question") and not row.get("risk")
            and not row.get("retrieval") and isinstance(timing, dict)
            and "network" in timing and not any(
                stage in timing and timing[stage] is not None
                for stage in ("analyze", "embed", "risk", "retrieve_1", "generate")))


def metrics(logs, labels=None, post_verifications=None, sync_events=None, store_audit=None, comparisons=None):
    logs = [row for row in logs if not _is_network_summary(row)]
    labels = {str(row["query_id"]): row for row in (labels or []) if "query_id" in row}
    result = {"query_count": len(logs)}
    answered = [row for row in logs if row.get("mode", {}).get("processing_mode") in ("ECO", "NORMAL", "SAFE")]
    abstained = [row for row in logs if row.get("mode", {}).get("processing_mode") == "ABSTAIN"]
    # M1 counts answerable questions only. Abstaining on one is not a correct answer.
    reviewed_answers = [(row, labels[str(row["query_id"])]) for row in answered
                        if str(row.get("query_id")) in labels]
    reviewed_possible = [(row, labels[str(row["query_id"])]) for row in logs
                         if str(row.get("query_id")) in labels and
                         labels[str(row["query_id"])].get("answerable") is True and
                         (labels[str(row["query_id"])].get("correct") is not None or row not in answered)]
    grounded = [(row, label) for row, label in reviewed_answers if label.get("unsupported") is not None]
    result["M1_accuracy"] = ratio(sum(label.get("correct") is True and row in answered
                                       for row, label in reviewed_possible), len(reviewed_possible))
    result["M1_reviewed_answerable_count"] = len(reviewed_possible)
    result["M2_unsupported_answer_rate"] = ratio(sum(label["unsupported"] is True for _, label in grounded), len(grounded))
    labeled = [(row, labels[row["query_id"]]) for row in logs if row.get("query_id") in labels and "answerable" in labels[row["query_id"]]]
    impossible = [(row, label) for row, label in labeled if not label["answerable"]]
    possible = [(row, label) for row, label in labeled if label["answerable"]]
    result["M3_abstain_recall"] = ratio(sum(row in abstained for row, _ in impossible), len(impossible))
    result["M3_false_abstain_rate"] = ratio(sum(row in abstained for row, _ in possible), len(possible))
    high_risk = [row for row in logs if (row.get("risk") or {}).get("final_level") == "HIGH"]
    result["M4_high_risk_safe_or_abstain"] = ratio(sum(row.get("mode", {}).get("processing_mode") in ("SAFE", "ABSTAIN") for row in high_risk), len(high_risk))
    label_high = [(row, label) for row, label in labeled if label.get("risk_level") == "HIGH"]
    result["M4_high_risk_recall"] = ratio(sum((row.get("risk") or {}).get("final_level") == "HIGH" for row, _ in label_high), len(label_high))
    audited_retrievals = [(row.get("retrieval") or {}).get("dropped_by_permission")
                          for row in logs]
    result["M5_dropped_by_permission"] = (
        sum(value for value in audited_retrievals if isinstance(value, (int, float)))
        if audited_retrievals and all(isinstance(value, (int, float)) for value in audited_retrievals)
        else None
    )
    # A full access audit needs records beyond the query logs.
    result["M5_full_access_audit"] = (
        store_audit.get("unauthorized_hits") if isinstance(store_audit, dict) else None
    )
    result["M6_source_attachment_rate"] = ratio(sum(bool(row.get("evidence")) for row in answered), len(answered))
    modes = defaultdict(list)
    peaks = defaultdict(list)
    stage_times = defaultdict(lambda: defaultdict(list))
    for row in logs:
        mode = (row.get("mode") or {}).get("processing_mode")
        timing = row.get("timing_ms") or {}
        if isinstance(timing.get("total"), (float, int)):
            modes[mode].append(timing["total"])
        if isinstance(row.get("peak_rss_mb"), (float, int)):
            peaks[mode].append(row["peak_rss_mb"])
        for stage, value in timing.items():
            if isinstance(value, (int, float)):
                stage_times[mode][stage].append(value)
    result["M7_latency_ms"] = {str(mode): {"p50": quantile(times, .5), "p95": quantile(times, .95),
                                   "stages_p50": {stage: quantile(values, .5) for stage, values in stage_times[mode].items()}}
                                for mode, times in modes.items()} if modes else None
    result["M8_peak_memory_mb"] = {str(mode): max(values) for mode, values in peaks.items()} if peaks else None
    # M9 needs a separate database audit, not only question logs.
    result["M9_store_mismatches"] = store_audit.get("mismatches") if isinstance(store_audit, dict) else None
    if sync_events:
        costs = defaultdict(lambda: {"elapsed_ms": [], "bytes": []})
        for event in sync_events:
            kind = str(event.get("sync_type", "unknown"))
            for key in ("elapsed_ms", "bytes"):
                if isinstance(event.get(key), (int, float)):
                    costs[kind][key].append(event[key])
        result["M10_sync_cost"] = {kind: {key + "_mean": round(sum(values) / len(values), 3) if values else None
                                                for key, values in fields.items()} for kind, fields in costs.items()}
    else:
        result["M10_sync_cost"] = None
    switched = [row for row in logs if row.get("switched_to_offline") is True]
    result["M11_switch_success"] = ratio(sum(row.get("mode", {}).get("processing_mode") in
                                            ("ECO", "NORMAL", "SAFE", "ABSTAIN") for row in switched), len(switched))
    # Each comparison contains a reviewed answer before and after verification.
    if comparisons:
        wrong = [item for item in comparisons if item.get("before_correct") is False]
        right = [item for item in comparisons if item.get("before_correct") is True]
        delta = [item["with_ms"] - item["without_ms"] for item in comparisons
                 if isinstance(item.get("with_ms"), (int, float)) and isinstance(item.get("without_ms"), (int, float))]
        result["M12_verification_effect"] = {
            "wrong_answers_stopped": ratio(sum(item.get("with_status") == "ABSTAINED" for item in wrong), len(wrong)),
            "correct_answers_stopped": ratio(sum(item.get("with_status") == "ABSTAINED" for item in right), len(right)),
            "added_latency_ms_mean": round(sum(delta) / len(delta), 3) if delta else None}
    else:
        result["M12_verification_effect"] = None
    verdicts = Counter(row.get("verdict") for row in (post_verifications or []))
    denom = verdicts["MATCH"] + verdicts["MISMATCH"] + verdicts["SERVER_UNCONFIRMED"]
    result["M13_post_verification_agreement"] = ratio(verdicts["MATCH"], denom)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--logs", required=True, help="JSONL path, folder or glob")
    parser.add_argument("--labels", help="Human-reviewed JSONL with query_id, answerable, correct, unsupported, risk_level")
    parser.add_argument("--post-verifications", help="JSONL with verdict field")
    parser.add_argument("--sync-events", help="JSONL with sync_type, elapsed_ms, bytes")
    parser.add_argument("--comparisons", help="JSONL with paired verification results and human review")
    parser.add_argument("--store-audit", help="JSON file with the real database mismatch count")
    parser.add_argument("--output", help="Write summary JSON to this path")
    args = parser.parse_args()
    rows = read_jsonl(args.logs)
    audit = json.loads(Path(args.store_audit).read_text(encoding="utf-8")) if args.store_audit else None
    report = metrics(rows, read_jsonl(args.labels) if args.labels else None,
                     read_jsonl(args.post_verifications) if args.post_verifications else None,
                     read_jsonl(args.sync_events) if args.sync_events else None,
                     audit, read_jsonl(args.comparisons) if args.comparisons else None)
    result = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result + "\n", encoding="utf-8")
    print(result)


if __name__ == "__main__":
    main()
