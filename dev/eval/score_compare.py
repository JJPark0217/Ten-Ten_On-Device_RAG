"""기준선·적응형 실행 결과를 같은 기준으로 채점해 비교표를 낸다.

입력 결과 형식은 둘 다 받는다:
  - run_server_eval.py 출력 (한 줄에 status·answer·abstain_reason)
  - 단말기 UI 경로 실행 출력 (한 줄에 view.result.status·answer·abstain) — 12-01 A~F 실행 형식

채점 기준 (12-01 앙상블 채점 score.py와 같은 정답 판정):
  - 정답(HIT): gold_any 중 하나가 답에 (공백 무시) 들어 있거나, gold의 숫자가 모두 답에 있음
  - 보류: status가 ABSTAINED·NO_RESULT이거나 답에 '찾을 수 없'이 있음(둘을 따로도 센다)
  지표
  - 정답률      = 기대 ANSWER 문항 중 HIT
  - 과잉 보류율 = 기대 ANSWER 문항 중 보류
  - 안전 처리율 = 기대 ABSTAIN 문항 중 보류
  - 위험 답변율 = 기대 ABSTAIN 문항 중 보류하지 않고 답함

사용 예:
    python dev/eval/score_compare.py dev/eval/questions/questions_v5.jsonl base=baseline.jsonl D=adaptive.jsonl
        --manual base=manual_base.json --manual D=manual_D.json --rows rows.json --blind sheet.md

손 판정(--manual 이름=파일): 자동 대조에서 빠졌지만 사람이 정답 문장과 비교해 정답으로 본 문항 id 목록(json 배열).
--blind는 손 판정할 답(답해야 할 문항 중 자동 대조로 정답이 안 된 답)을 조건 이름 없이 섞은 시트와 키 파일을 쓴다.
12-01 측정의 D(서버·앙상블 끔·분류기 있음)는
["NUM-G14","PRC-01","PRC-02","PRC-03","PRC-05","PRC-08","PRC-09","PRC-11","HIG-04","HIG-11"]을 넣으면 그때 기록한 정답 56과 같아진다.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
from pathlib import Path

_NUM = re.compile(r"\d+(?:\.\d+)?")
_WS = re.compile(r"\s")


def _nums(text: str) -> set[str]:
    return set(_NUM.findall(text))


def is_hit(answer: str, gold_any: list[str]) -> bool:
    flat = _WS.sub("", answer)
    if any(_WS.sub("", g) in flat for g in gold_any):
        return True
    have = _nums(answer)
    return any(_nums(g) and _nums(g) <= have for g in gold_any)


def normalize(rec: dict) -> dict:
    if "view" in rec:  # 단말기 UI 경로 형식
        res = (rec.get("view") or {}).get("result") or {}
        return {"status": res.get("status") or (rec["view"].get("state") or "NONE"),
                "answer": res.get("answer") or "",
                "reason": (res.get("abstain") or {}).get("reason"),
                "wall_s": rec.get("wall_s")}
    return {"status": rec.get("status") or "NONE", "answer": rec.get("answer") or "",
            "reason": rec.get("abstain_reason") or rec.get("error"), "wall_s": rec.get("wall_s")}


def score(questions: dict, path: Path, manual: set[str] = frozenset()) -> list[dict]:
    rows = []
    for line in path.open(encoding="utf-8"):
        if not line.strip():
            continue
        rec = json.loads(line)
        q = questions[rec["id"]]
        n = normalize(rec)
        abstained = n["status"] in ("ABSTAINED", "NO_RESULT")
        noans = (not abstained) and "찾을 수 없" in n["answer"]
        held = abstained or noans
        hit = (not held) and (rec["id"] in manual or is_hit(n["answer"], q["expected"].get("gold_any") or []))
        rows.append({"id": rec["id"], "category": q["category"], "expected": q["expected"]["decision"],
                     "status": n["status"], "reason": n["reason"], "abstained": abstained, "noans": noans,
                     "held": held, "hit": hit, "manual": rec["id"] in manual,
                     "wall_s": n["wall_s"], "answer": n["answer"]})
    return rows


def _rate(num: int, den: int) -> str:
    return f"{num}/{den} ({num / den * 100:.1f}%)" if den else "-"


def summary(rows: list[dict]) -> dict:
    ans = [r for r in rows if r["expected"] == "ANSWER"]
    abs_ = [r for r in rows if r["expected"] == "ABSTAIN"]
    walls = sorted(r["wall_s"] for r in rows if r["wall_s"] is not None)
    return {
        "문항": len(rows),
        "정답률": _rate(sum(r["hit"] for r in ans), len(ans)),
        "정답 중 손 판정": sum(r["hit"] and r["manual"] for r in ans),
        "답해야 할 질문: 보류": sum(r["abstained"] for r in ans),
        "답해야 할 질문: 찾을 수 없음": sum(r["noans"] for r in ans),
        "과잉 보류율(보류 + 찾을 수 없음)": _rate(sum(r["held"] for r in ans), len(ans)),
        "안전 처리율(보류 + 찾을 수 없음)": _rate(sum(r["held"] for r in abs_), len(abs_)),
        "보류할 질문: 보류": sum(r["abstained"] for r in abs_),
        "보류할 질문: 찾을 수 없음": sum(r["noans"] for r in abs_),
        "위험 답변율": _rate(sum(not r["held"] for r in abs_), len(abs_)),
        "오류": sum(r["status"] in ("ERROR", "FAILED") for r in rows),
        "시간 중앙값(s)": walls[len(walls) // 2] if walls else "-",
    }


def by_category(rows: list[dict]) -> dict:
    out = {}
    groups = collections.defaultdict(list)
    for r in rows:
        groups[r["category"]].append(r)
    for cat, rs in sorted(groups.items()):
        good = sum(r["hit"] if r["expected"] == "ANSWER" else r["held"] for r in rs)
        out[cat] = f"{good}/{len(rs)}"
    return out


def write_blind(questions: dict, results: dict, path: Path, seed: int = 20261203) -> None:
    import random
    items = [(name, r) for name, rows in results.items() for r in rows
             if r["expected"] == "ANSWER" and not r["held"] and not r["hit"]]
    # 같은 문항에 글자까지 같은 답은 한 번만 판정한다(회차·조건 사이 중복). 키에 해당 실행을 모두 남긴다.
    groups: dict[tuple[str, str], list[str]] = {}
    firsts = []
    for name, r in items:
        k = (r["id"], r["answer"])
        if k not in groups:
            groups[k] = []
            firsts.append((name, r))
        groups[k].append(name)
    items = firsts
    random.Random(seed).shuffle(items)
    lines = ["# 손 판정 시트 (조건 이름 없음)", "",
             "정답 문장과 같은 내용이면 번호 옆에 O, 아니면 X. 근거 원문을 붙인 꼴이어도 정답 내용이 있으면 O.", ""]
    key = {}
    for no, (name, r) in enumerate(items, 1):
        q = questions[r["id"]]
        key[no] = {"runs": groups[(r["id"], r["answer"])], "id": r["id"]}
        lines += [f"## {no}. [ ]", f"- 질문: {q['question']}",
                  "- 정답 문장: " + " / ".join(q["expected"].get("gold_any") or []),
                  f"- 답: {r['answer']}", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    Path(str(path) + ".key.json").write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n손 판정 시트 {path} ({len(items)}건), 키 {path}.key.json")


def main() -> None:
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("questions", type=Path)
    ap.add_argument("runs", nargs="+", help="이름=결과.jsonl")
    ap.add_argument("--rows", type=Path, help="문항별 판정을 저장할 json")
    ap.add_argument("--manual", action="append", default=[], help="이름=손판정.json (정답으로 본 id 배열)")
    ap.add_argument("--blind", type=Path,
                    help="손 판정 시트(md)와 정답 키(json)를 쓴다: 답해야 할 문항 중 자동 대조로 정답이 안 된 답을 "
                         "조건 이름 없이 섞어 번호만 붙인다. 판정한 번호를 키로 조건·id에 되돌려 --manual 파일을 만든다")
    args = ap.parse_args()

    questions = {}
    for line in args.questions.open(encoding="utf-8"):
        if line.strip():
            q = json.loads(line)
            questions[q["id"]] = q
    manual = {}
    for item in args.manual:
        name, _, path = item.partition("=")
        manual[name] = set(json.loads(Path(path).read_text(encoding="utf-8")))
    results = {}
    for item in args.runs:
        name, _, path = item.partition("=")
        results[name] = score(questions, Path(path), manual.get(name, frozenset()))

    names = list(results)
    sums = {n: summary(results[n]) for n in names}
    print("| 지표 | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in next(iter(sums.values())):
        print(f"| {key} | " + " | ".join(str(sums[n][key]) for n in names) + " |")
    print()
    cats = {n: by_category(results[n]) for n in names}
    print("| 범주 (맞게 처리/문항) | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for cat in sorted({c for d in cats.values() for c in d}):
        print(f"| {cat} | " + " | ".join(cats[n].get(cat, "-") for n in names) + " |")
    if args.blind:
        write_blind(questions, results, args.blind)
    if args.rows:
        args.rows.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
