"""
AdaptiveRuntimeController(ARC): 질문마다 운용 모드를 정하고(D-01), 처리 모드 판정에 쓸
자원 스냅샷을 준다(D-02). 설계서 6.1~6.3절.

관련 클래스: ResourceMonitor(D-05), ConnectionMonitor(D-07), DeviceSettingsView(D-37),
생성 종료 시각을 알려 주는 LlamaCppEngine(C-30)
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
import math
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from ondevice_rag.ragcore.domain.enums import DeviceStatus, OperatingMode
from ondevice_rag.ragcore.domain.objects import ResourceSnapshot

if TYPE_CHECKING:
    from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor  # D-07
    from ondevice_rag.device.runtime.resource_monitor import ResourceMonitor
    from ondevice_rag.device.storage.device_settings_repository import (  # D-37
        DeviceSettingsView,
    )

logger = logging.getLogger(__name__)

# 자원 스냅샷을 판정에 쓸 수 있는 가장 오래된 나이(초). 수집 주기 1초·대기 2초보다 충분히 크다(ISS-005).
MAX_SNAPSHOT_AGE_S = 10.0


def snapshot_age_s(snapshot: ResourceSnapshot, now: datetime) -> float:
    """스냅샷을 측정한 지 몇 초 지났는가. 시계가 뒤로 뛰어 음수가 되면 0으로 본다.

    .timestamp()로 비교하므로 measured_at이 tz 있는 값이든 없는 값(로컬 시각)이든 같은 식으로 잰다.
    """
    return max(0.0, now.timestamp() - snapshot.measured_at.timestamp())


class AdaptiveRuntimeController:
    """질문마다 운용 모드를 정하고, 처리 모드 판정에 쓸 자원 스냅샷을 준다.

    운용 모드 결정(D-01)에 쓰는 것은 설계서 6.3절 코드와 같다.
    - settings.offline_locked: 오프라인 모드 고정 여부(bool, device_settings.offline_locked).
      settings는 DeviceSettingsView(D-37)로, 질문마다 DB에서 읽는다. 저장된 값이 깨졌으면 View가
      경고를 남기고 True(고정)로 준다. DB 자체를 읽지 못하면 sqlite3.Error가 그대로 올라가며,
      질문 처리(D-17)가 다룬다
    - connection_monitor.current(): LinkStatus. reachable(bool)과 device_status(DeviceStatus)를 쓴다
    """

    def __init__(
        self,
        settings: DeviceSettingsView,
        connection_monitor: ConnectionMonitor,
        resource_monitor: ResourceMonitor,
        wait_limit_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        max_snapshot_age_s: float = MAX_SNAPSHOT_AGE_S,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if (isinstance(max_snapshot_age_s, bool) or not isinstance(max_snapshot_age_s, (int, float))
                or not 0 < max_snapshot_age_s < math.inf):
            raise ValueError("max_snapshot_age_s는 0보다 크고 유한한 수여야 합니다")
        self._settings = settings
        self._connection_monitor = connection_monitor
        self._resource_monitor = resource_monitor
        self._wait_limit_s = wait_limit_s
        self._clock = clock  # ResourceMonitor와 같은 시계(time.monotonic)여야 한다
        self._max_snapshot_age_s = float(max_snapshot_age_s)
        self._now = now  # 스냅샷 나이(벽시계)를 재는 시계. clock(monotonic)과 따로 둔다
        self._last_generation_end: float | None = None  # 생성 이력이 없으면 None

    def decide_operating_mode(self) -> OperatingMode:
        """질문마다 운용 모드를 정한다(D-01).

        오프라인 모드 고정이면 서버 연결과 무관하게 OFFLINE_LOCKED, 서버에 연결돼 있고
        단말기가 ACTIVE면 INTERNAL, 그 밖(연결 끊김·승인 대기·사용 중지)에는 OFFLINE. 서버가 단말기 토큰을 거절 중이면
        (LinkStatus.token_rejected, 연결 끊김 판정 전에도) 서버 질의가 모두 401이라 OFFLINE이다. 토큰이 복구되면 INTERNAL로 돌아온다.
        승인 대기·사용 중지 단말기의 질문 거부는 DeviceQueryCoordinator(D-17)가 따로 한다.
        """
        if self._settings.offline_locked:
            return OperatingMode.OFFLINE_LOCKED
        link = self._connection_monitor.current()
        if link.reachable and link.device_status == DeviceStatus.ACTIVE and not link.token_rejected:
            return OperatingMode.INTERNAL
        return OperatingMode.OFFLINE

    def current_resource(self) -> ResourceSnapshot | None:
        """처리 모드 판정에 쓸 자원 스냅샷(D-02). 믿을 만한 값이 없으면 None.

        측정 구간 전체가 직전 sLLM 생성이 끝난 뒤인 스냅샷을 돌려준다.
        생성 중 CPU 값은 거의 항상 CRITICAL이라(설계서 10.7절), 그 값을 쓰면
        단말기 자신의 부하 때문에 다음 질문이 ECO로 내려가기 때문이다.

        수집 주기가 1초라 생성 종료 후 두 번째 스냅샷이 2초 안에 나온다.
        그 안에 나오지 않으면(수집 지연) 경고 로그를 남기고 최신 스냅샷을 쓴다.

        어느 경로든 돌려주기 전에 나이를 잰다. max_snapshot_age_s(기본 10초)를 넘은 스냅샷은
        센서 오류·수집 정지 등으로 낡은 값이라 쓰지 않고 None을 준다(ISS-005). 호출한 쪽은 None을
        '자원 상태를 모름'으로 처리한다(파이프라인은 자원 등급을 무시한다).
        """
        generation_end = self._last_generation_end
        if generation_end is None:
            return self._fresh_or_none(self._resource_monitor.latest())

        snapshot = self._resource_monitor.wait_snapshot_after(generation_end, self._wait_limit_s)
        if snapshot is not None:
            return self._fresh_or_none(snapshot)

        latest = self._resource_monitor.latest()
        age_s = snapshot_age_s(latest, self._now())
        logger.warning(
            "생성 종료 뒤에 측정한 자원 스냅샷이 %.1f초 안에 나오지 않아 %.1f초 전 값을 씁니다",
            self._wait_limit_s,
            age_s,
        )
        return self._fresh_or_none(latest)

    def _fresh_or_none(self, snapshot: ResourceSnapshot) -> ResourceSnapshot | None:
        age_s = snapshot_age_s(snapshot, self._now())
        if age_s <= self._max_snapshot_age_s:
            return snapshot
        logger.warning(
            "자원 스냅샷이 %.1f초 전 값(%s)이라 기준 %.1f초를 넘어 쓰지 않습니다. 자원 상태를 모르는 것으로 처리합니다",
            age_s,
            snapshot.level.value,
            self._max_snapshot_age_s,
        )
        return None

    def mark_generation_finished(self, at: float | None = None) -> None:
        """sLLM 생성이 끝난 시각을 기록한다. at을 주지 않으면 지금 시각.

        단말기 조립(D-40)에서 LlamaCppEngine(C-30)의 생성 종료 콜백으로 연결한다.
        취소·오류로 끝난 생성도 CPU를 썼으므로 기록한다(엔진의 finally에서 호출).
        재확인의 재생성도 같은 엔진을 쓰므로 함께 잡힌다.
        """
        self._last_generation_end = self._clock() if at is None else at
