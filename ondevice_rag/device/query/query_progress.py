"""질문 처리 진행 단계 알림 QueryProgress (상세설계서 6.3절·6.7절, 체크리스트 D-38).

답변 로딩 말풍선(SCR-D02)이 보여 줄 현재 단계와 전환 안내를 담는다. 질의 워커(DeviceQueryCoordinator)가
쓰고, 화면(ui_routes의 GET /ui/query/{job_id}, I-25)이 1초마다 읽는다.

단계 키:
    처리 로그 timing_ms의 키(4.10절)와 같다: analyze, embed, risk, retrieve_1, confidence, decide,
    expand_retrieve_2, consistency, generate, answer_check. 내부망 모드에서는 서버 작업의 stage
    (QueryJobResponse.stage)를 그대로 받으므로, 서버 QueryJobBoard(S-38)도 같은 키를 쓴다.
    단말기가 서버에 질문을 보내는 동안은 submit이다.
    화면 문구는 키를 묶어 '검색 중·검증 중·답변 생성 중·다시 확인 중'으로 보인다(6.7절). 모르는 키는 '처리 중'이다.

전환 안내(notice):
    서버 연결이 끊겨 단말기에서 답할 때 "서버 연결이 끊겨 단말기에서 답변합니다"를 남긴다(6.3절).
    다음 질문이 시작될 때(reset) 지운다.

여러 스레드가 읽고 쓰므로 잠금으로 보호하고, 읽는 쪽에는 바꿀 수 없는 스냅샷을 준다.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

STAGE_SUBMIT = "submit"

STAGE_LABELS: dict[str, str] = {
    STAGE_SUBMIT: "서버에 질문을 보내는 중",
    "analyze": "검색 중",
    "embed": "검색 중",
    "risk": "검색 중",
    "retrieve_1": "검색 중",
    "confidence": "검색 중",
    "decide": "검색 중",
    "expand_retrieve_2": "검증 중",
    "consistency": "검증 중",
    "generate": "답변 생성 중",
    "answer_check": "다시 확인 중",
}
UNKNOWN_STAGE_LABEL = "처리 중"


def stage_label(stage: str | None) -> str | None:
    """단계 키의 화면 문구. 단계가 없으면 None, 모르는 키면 '처리 중'."""
    if stage is None:
        return None
    return STAGE_LABELS.get(stage, UNKNOWN_STAGE_LABEL)


@dataclass(frozen=True)
class ProgressSnapshot:
    """화면에 줄 진행 상태 한 시점. updated_at은 time.monotonic() 값이다."""

    stage: str | None
    label: str | None
    notice: str | None
    updated_at: float


class QueryProgress:
    """질문 한 건의 진행 단계와 전환 안내. 질의 워커가 쓰고 화면이 읽는다."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._stage: str | None = None
        self._notice: str | None = None
        self._updated_at = clock()

    def reset(self) -> None:
        """새 질문을 시작할 때 단계와 전환 안내를 지운다."""
        with self._lock:
            self._stage = None
            self._notice = None
            self._updated_at = self._clock()

    def set_stage(self, stage: str | None) -> None:
        """현재 단계 키를 바꾼다. 서버가 stage를 주지 않으면(None) 이전 단계를 그대로 둔다."""
        if stage is None:
            return
        if not isinstance(stage, str):
            raise TypeError(f"단계 키는 str이어야 합니다: {stage!r}")
        with self._lock:
            self._stage = stage
            self._updated_at = self._clock()

    def notify(self, message: str, *, replace: bool = True) -> None:
        """전환 안내 같은 알림 문구를 남긴다(다음 reset까지 유지).

        replace=False면 이미 남은 안내가 있을 때 그것을 지키고 새 문구는 버린다. 오프라인 재확인의 "다시 확인"
        안내(6.4절)가 "서버 연결이 끊겨 단말기에서 답변합니다"(6.3절) 같은 전환 안내를 덮어쓰지 않게 하려는 것이다.
        재확인 중임은 단계 문구('다시 확인 중')로도 보인다."""
        if not isinstance(message, str) or not message:
            raise ValueError(f"알림 문구가 비었습니다: {message!r}")
        with self._lock:
            if not replace and self._notice is not None:
                return
            self._notice = message
            self._updated_at = self._clock()

    def snapshot(self) -> ProgressSnapshot:
        with self._lock:
            return ProgressSnapshot(
                stage=self._stage,
                label=stage_label(self._stage),
                notice=self._notice,
                updated_at=self._updated_at,
            )
