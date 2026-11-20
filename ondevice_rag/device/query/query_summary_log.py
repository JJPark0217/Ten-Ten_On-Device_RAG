"""내부망 질의 요약 로그 QuerySummaryLog (상세설계서 4.10절, 체크리스트 D-39, FR-18·NFR-09).

내부망 모드로 서버가 답한 질문은 서버가 전체 형식의 처리 로그를 남기고, 단말기는 자기 로그에 서버의 query_id,
operating_mode, 통신을 포함한 전체 시간(timing_ms.network)만 담은 한 줄을 남긴다. 통신 시간은 단말기에서만 잴 수
있기 때문이다. 한 줄의 모양:

    {"query_id": "srv-…", "operating_mode": "INTERNAL", "timing_ms": {"network": 1834}}

파일은 단말기 데이터 기준 폴더의 logs/query-YYYYMMDD.jsonl(단말기 현지 날짜)이다. 공통 코어의 QueryLogWriter(C-24)가
같은 파일에 전체 형식 줄을 덧붙이므로, 두 쪽 모두 한 줄에 JSON 하나를 append로 쓴다. 처리 중 오프라인으로 전환한
질문의 전체 형식 줄(switched_to_offline=true)은 QueryLogWriter가 남긴다(ISS-125. 단말기 조립 D-40이 처리 주체 DEVICE와
데이터 기준 폴더를 넘기고, coordinator가 운용 모드·전환 여부를 run()에 넘긴다).

남기는 때: 서버가 처리를 마친 질문(작업 DONE)만. 서버가 FAILED로 끝낸 작업, 결과 없는 응답, 단말기로 넘긴 질문,
취소한 질문은 남기지 않는다(DeviceQueryCoordinator).

network 값은 제출 직전부터 결과를 받을 때까지다. 서버 total(파이프라인 처리 시간)에 더해 1초 조회 간격의 대기,
서버 질의 풀에서 차례를 기다린 시간, 제출·조회 왕복이 들어간다. 풀이 바쁘면 차이가 수십 초까지 커질 수 있으므로
'network − 서버 total'을 순수 통신 시간으로 쓰면 안 된다.

로그 기록 실패는 답변을 막지 않는다(FR-18): 예외를 밖으로 던지지 않고 앱 로그에 남긴다.
"""
from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class QuerySummaryLog:
    """내부망 질의 한 건에 요약 한 줄을 덧붙인다."""

    def __init__(self, log_dir: str | Path,
                 today: Callable[[], date] = lambda: datetime.now().astimezone().date()) -> None:
        self.log_dir = Path(log_dir)
        self._today = today
        self._failing = False                # 기록이 계속 실패하면 한 번만 크게 남긴다

    def path_for(self, day: date) -> Path:
        return self.log_dir / f"query-{day:%Y%m%d}.jsonl"

    def write(self, query_id: str, operating_mode: str, network_ms: float) -> bool:
        """한 줄을 덧붙인다. 성공하면 True, 실패해도 예외 없이 False."""
        try:
            if not isinstance(query_id, str) or not query_id:
                raise ValueError(f"query_id가 비었습니다: {query_id!r}")
            if isinstance(network_ms, bool) or not isinstance(network_ms, (int, float)) \
                    or not math.isfinite(network_ms) or network_ms < 0:
                raise ValueError(f"통신 시간이 올바르지 않습니다: {network_ms!r}")
            line = json.dumps({"query_id": query_id, "operating_mode": str(operating_mode),
                               "timing_ms": {"network": int(round(network_ms))}}, ensure_ascii=False)
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with open(self.path_for(self._today()), "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
        except Exception:
            if self._failing:
                logger.debug("내부망 질의 요약 로그를 남기지 못했습니다: %s", query_id, exc_info=True)
            else:
                logger.exception("내부망 질의 요약 로그를 남기지 못했습니다: %s", query_id)
            self._failing = True
            return False
        self._failing = False
        return True
