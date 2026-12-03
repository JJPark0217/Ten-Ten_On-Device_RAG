"""E4(E-13) 기록(e4_results.jsonl)을 시점별 표로 묶는다.

    python dev/eval/summarize_e4.py dev/eval/runs/E4/raw/e4_results.jsonl
"""
from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

ORDER = ["S1", "S2", "S3a", "S3b", "S4a", "S4b", "S4c", "D1", "D2", "D3", "F1", "F2"]
ROW = {"S1": "서버 5.4 ① 원본 저장 후·레코드 생성 전", "S2": "서버 5.4 ② chunk 저장 도중",
       "S3a": "서버 5.4 ③ 실패 정리 도중(chunk 삭제 후)", "S3b": "서버 5.4 ③ 실패 정리 도중(원본 삭제 전)",
       "S4a": "서버 5.4 ④ 삭제 도중(chunk 삭제 전)", "S4b": "서버 5.4 ④ 삭제 도중(원본 삭제 전)",
       "S4c": "서버 5.4 ④ 삭제 도중(레코드 삭제 전)",
       "D1": "단말기 6.5 ① 커밋 전(일반 동기화)", "D2": "단말기 6.5 ② 커밋 후·정리 전(일반)",
       "D3": "단말기 6.5 ③ 완료 보고 전(일반)", "F1": "단말기 6.5 ① 커밋 전(전체 재동기화)",
       "F2": "단말기 6.5 ② 커밋 후·정리 전(전체)"}


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    rows = [json.loads(line) for line in Path(sys.argv[1]).open(encoding="utf-8") if line.strip()]
    by = collections.defaultdict(lambda: collections.defaultdict(list))
    for r in rows:
        by[r["case"].split("-")[0]][r["case"]].append(r)
    print("| 시점 | 복구 표 위치 | 실행 | 통과 | 강제 종료 확인 | M9 불일치 합 | 검사 종료 코드(0/1/2) | 변형 수 | 평균 초 |")
    print("|---|---|---|---|---|---|---|---|---|")
    total = collections.Counter()
    for point in ORDER:
        cases = by.get(point, {})
        runs = len(cases)
        passed = sum(any(e["stage"] == "passed" for e in es) for es in cases.values())
        killed = sum(any(e["stage"] == "kill" and e["child_alive_after_kill"] is False for e in es)
                     for es in cases.values())
        checks = [e for es in cases.values() for e in es if "m9" in e]
        m9 = sum(e["m9"] for e in checks)
        codes = collections.Counter(e.get("cli_exit") for e in checks)
        variants = len({c.split("-")[1] for c in cases})
        secs = [e["seconds"] for es in cases.values() for e in es if e["stage"] == "passed"]
        avg = f"{sum(secs) / len(secs):.1f}" if secs else "-"
        print(f"| {point} | {ROW[point]} | {runs} | {passed} | {killed} | {m9} | "
              f"{codes.get(0, 0)}/{codes.get(1, 0)}/{codes.get(2, 0)} | {variants} | {avg} |")
        total.update(runs=runs, passed=passed, killed=killed, m9=m9, checks=len(checks),
                     c0=codes.get(0, 0), c1=codes.get(1, 0), c2=codes.get(2, 0))
    print(f"| 합계 | | {total['runs']} | {total['passed']} | {total['killed']} | {total['m9']} | "
          f"{total['c0']}/{total['c1']}/{total['c2']} | | |")
    print(f"\n검사 횟수(M9) {total['checks']}회")


if __name__ == "__main__":
    main()
