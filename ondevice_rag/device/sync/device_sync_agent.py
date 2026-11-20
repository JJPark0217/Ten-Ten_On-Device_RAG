"""단말기 동기화 에이전트 DeviceSyncAgent (상세설계서 6.5절, 체크리스트 D-21~23).

지금 구현된 것: 연결 주기 run_connected_cycle과 동기화 워커 start·stop·request(D-21, 6.5절 1~3·10단계와 가드),
DB 동기화 sync_database(D-22, 6.5절 4~9단계), 진행률 progress(D-23), 완료 보고 재전송 flush_pending_report.
3단계(이력 업로드)와 10단계(결과 수신)는 주입한 uploader·inbox가 None이면 건너뛴다(P 영역 P-01·P-09가 들어오면 넣기만 한다).
"""
from __future__ import annotations

import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ondevice_rag.device.models import (
    DeviceRejected,
    LinkStatus,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository, LocalDocStatus
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.domain.api_schemas import (
    ChunkPage,
    SyncCompleteRequest,
    SyncDocEntry,
    SyncPlan,
    SyncPlanRequest,
)
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode

if TYPE_CHECKING:
    from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
    from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsView

logger = logging.getLogger(__name__)

# sync_fail_count가 이 값 이상이면 다음 계획 요청에 catalog_damaged=true를 싣는다(연속 3회 실패 → 전체 재동기화)
FAIL_COUNT_FOR_FULL_RESYNC = 3

# 계획을 받은 뒤라도 세지 않는 HTTP 상태: 인증·권한(401·403), 서버가 나중에 다시 하라는 것(408·429). 5xx도 세지 않는다
_UNCOUNTED_STATUS = frozenset({401, 403, 408, 429})

# 자동 동기화 백오프(D-21): 연속 실패가 이 횟수 이상이면 min(BASE·2^(n−3), MAX)초 동안 자동 시도를 쉰다
BACKOFF_FROM_FAILURES = 3
BACKOFF_BASE_S = 60.0
BACKOFF_MAX_S = 3600.0

# 전체 삭제 지시 보존(ISS-173): 지시 번호를 device_settings에 이 key로 저장하고, 완료 보고가 성공하면 지운다.
# LocalIndexSwitcher.wipe_all의 삭제 key 목록에 없으므로 삭제가 끝나도 남는다. 0은 번호 없는(또는 읽을 수 없는) 지시
WIPE_PENDING_KEY = "wipe_pending_seq"
_UNLOADED = object()   # 저장값을 아직 읽지 않았다는 표시(None은 '저장된 지시 없음')
# 연결 알림 안에서 저장값 잠금(_wipe_lock)을 기다리는 최대 시간(초). 알림은 ConnectionMonitor의 잠금을 쥔 채 불리므로 오래
# 기다리면 heartbeat·오프라인 고정(pause)이 같이 밀린다. 못 잡으면 건너뛰고 다음 주기 시작에서 저장한다. 알림 경로의 대기는
# 대개 잠금 2초 + 쓰기 2초(link_connect의 busy_timeout) 안이다. 저장값 사본이 아직 없는 첫 알림은 읽기용 연결이 하나 더 필요해
# 엄밀한 상한은 아니다(수정 전 일반 연결의 10초 이상보다는 짧다)
LINK_LOCK_WAIT_S = 2.0


class SyncStage(str, Enum):
    """동기화 진행 단계(6.5절 단계 번호). 화면이 단계 문구를 고르는 데 쓴다."""

    IDLE = "IDLE"
    CLEANUP = "CLEANUP"        # 4단계 직전 정리(discard → purge → 필요하면 무결성 검사)
    PLANNING = "PLANNING"      # 4단계 계획 요청
    STAGING = "STAGING"        # 5단계 스테이징(전체 재동기화의 새 컬렉션 이름 정하기 포함)
    RULES = "RULES"            # 6단계 규칙 저장
    SWITCHING = "SWITCHING"    # 7단계 전환
    PURGING = "PURGING"        # 8단계 정리(전체 재동기화면 무결성 재검사 포함)
    REPORTING = "REPORTING"    # 9단계 완료 보고

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class SyncSummary:
    """sync_database가 성공했을 때의 결과(전환이 커밋됨). 화면 안내와 D-21 판단에 쓴다.

    added, removed      이번 전환으로 검색 범위에 새로 들어온/빠진 문서 수(SwitchResult의 순변화. 전체 재동기화에서 같은 문서를
                        다시 받은 것은 세지 않는다)
    doc_count, db_version, applied_level  전환 뒤 값(완료 보고에 실은 값)
    previous_applied_level  이전 반영 등급(없었거나 깨졌으면 None)
    rules_version       이번에 받아 저장한 규칙 버전. 규칙이 그대로면 None
    purge_failed        전환 뒤 정리(8단계)가 실패함. 동기화는 성공이며 남은 것은 다음 정리가 지운다
    integrity_damaged_after  전체 재동기화 뒤 다시 한 무결성 검사 결과. True = 손상(검사가 예외를 낸 경우 포함), False = 정상,
                        일반 동기화면 None(검사하지 않음). True면 전체 재동기화가 고치지 못한 손상이므로 D-21은 이를 실패처럼
                        백오프한다(성공으로 보고 곧바로 다시 돌면 전체 재동기화가 끝없이 반복된다)
    reported            완료 보고(9단계)가 서버에 갔는지. False면 flush_pending_report로 다시 보낸다
    """

    full_resync: bool
    added: int
    removed: int
    doc_count: int
    db_version: int
    applied_level: int
    previous_applied_level: int | None
    rules_version: int | None
    purge_failed: bool
    integrity_damaged_after: bool | None
    reported: bool

    @property
    def level_changed(self) -> bool:
        """반영 등급이 바뀌었는지. 처음 동기화(이전 등급 없음)는 안내하지 않으므로 False."""
        return self.previous_applied_level is not None and self.previous_applied_level != self.applied_level

    def message(self) -> str:
        """완료 안내 문구(6.5절 9단계). 등급 변경 안내는 등급 이름표가 있는 화면 쪽(D-33)이 level_changed로 만든다."""
        return f"동기화 완료: 추가 {self.added}건, 삭제 {self.removed}건"


@dataclass(frozen=True)
class SyncProgress:
    """동기화 진행 상태(D-23). DeviceSyncAgent가 단계·페이지마다 새 객체로 통째 바꾸고, 화면은 progress()로 읽는다.

    received_chunks / total_chunks  이번 계획에서 받은 chunk 수 / 받을 전체 chunk 수(계획 add의 chunk_count 합)
    docs_done / docs_total          스테이징을 마친 문서 수 / 계획 add 문서 수
    last_summary                    마지막으로 성공한 동기화의 요약(아직 없으면 None)
    last_error                      마지막 동기화가 실패했으면 그 요약 문구, 성공하면 None(상태 화면 "동기화 실패").
                                    다음 동기화가 진행되는 동안에도 끝날 때까지 이전 값을 유지한다
    """

    stage: SyncStage = SyncStage.IDLE
    full_resync: bool = False
    docs_done: int = 0
    docs_total: int = 0
    received_chunks: int = 0
    total_chunks: int = 0
    last_summary: SyncSummary | None = None
    last_error: str | None = None

    @property
    def fraction(self) -> float | None:
        """진행률(받은 chunk ÷ 전체 chunk, 6.5절 5단계). 스테이징 중이 아니거나 받을 chunk가 없으면 None(화면은 단계 문구만)."""
        if self.stage is not SyncStage.STAGING or self.total_chunks <= 0:
            return None
        return min(1.0, self.received_chunks / self.total_chunks)


class SyncFailed(Exception):
    """sync_database가 전환(7단계)까지 가지 못하고 끝났다. 원래 예외는 __cause__에 있다(올리는 쪽이 raise ... from e로 넣는다).

    stage       실패한 단계(CLEANUP·PLANNING·STAGING·RULES·SWITCHING)
    counted     sync_fail_count를 올리는 실패인지(계획을 받은 뒤의 단말기·계약 문제. is_counted_failure)
    fail_count  올린 뒤의 sync_fail_count. 세지 않는 실패이거나 올리지 못했으면 None
    """

    def __init__(self, stage: SyncStage, counted: bool, fail_count: int | None, cause: BaseException) -> None:
        super().__init__(f"동기화 실패({stage}): {type(cause).__name__}: {cause}")
        self.stage = stage
        self.counted = counted
        self.fail_count = fail_count


def is_counted_failure(error: BaseException) -> bool:
    """계획을 받은 뒤의 실패 중 sync_fail_count를 올리는 것인지 판단한다.

    세지 않음: 연결 끊김(ServerUnreachable)·시간 초과(ServerTimeout), 서버 응답 401·403(DeviceRejected 포함)·408·429·5xx,
    SQLite busy/locked. 연결·인증·서버 사정이나 잠깐의 경합이라 전체 재동기화로 고쳐지지 않는다. 세면 불안정한 연결이
    chunk 내려받기를 세 번 끊는 것만으로 같은 연결 위에서 전체 재동기화가 돈다.
    셈: 그 밖의 서버 응답(404·409·422, 2xx 본문 해석 실패 = 계약 위반), ValueError(페이지·버전·규칙 계약 위반),
    SwitchError, 새 컬렉션 이름 예외, Vector DB 예외, 그 밖의 SQLite 오류 등 단말기 상태나 계획 내용 문제.
    단말기 상태·계약 문제로 보고 센다. 대부분 전체 재동기화(새 컬렉션에 처음부터 받음)가 고치지만, 디스크 가득 참·권한
    같은 OSError나 SQLite 파일 손상처럼 고치지 못하는 것도 여기에 든다(그때는 전체 재동기화도 실패해 D-21 백오프가 막는다).
    """
    if isinstance(error, (ServerUnreachable, ServerTimeout)):
        return False
    if isinstance(error, ServerApiError):
        return not (error.status in _UNCOUNTED_STATUS or error.status >= 500)
    if isinstance(error, sqlite3.OperationalError):
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        text = str(error).lower()
        return not ("locked" in text or "busy" in text)
    return True


class SyncTrigger(str, Enum):
    """연결 주기를 깨우는 까닭(D-21). 워커가 쌓인 트리거를 합쳐 한 주기로 돈다."""

    RECONNECTED = "RECONNECTED"          # 연결 끊김 → 연결됨
    SYNC_REQUIRED = "SYNC_REQUIRED"      # heartbeat sync_required 거짓 → 참, 또는 SUSPENDED → ACTIVE
    WIPE_REQUIRED = "WIPE_REQUIRED"      # heartbeat wipe_required 거짓 → 참
    RESULTS_READY = "RESULTS_READY"      # heartbeat results_ready 거짓 → 참
    MANUAL = "MANUAL"                    # 화면의 '지금 동기화'. 백오프를 무시한다
    STARTUP_DAMAGED = "STARTUP_DAMAGED"  # 시작 검사가 손상을 보고함(프로세스에서 처음 start할 때만)

    def __str__(self) -> str:
        return self.value


# 4~9단계(sync_database)를 도는 트리거. RECONNECTED만으로는 돌지 않는다(실행 중 재접속은 보고 재전송으로 충분)
_SYNC_TRIGGERS = frozenset({SyncTrigger.SYNC_REQUIRED, SyncTrigger.MANUAL, SyncTrigger.STARTUP_DAMAGED})
# 10단계(결과 수신)를 도는 트리거(link.results_ready가 참이어도 돈다)
_PULL_TRIGGERS = frozenset({SyncTrigger.RESULTS_READY, SyncTrigger.MANUAL, SyncTrigger.RECONNECTED})


class HistoryUploader(Protocol):
    """3단계 오프라인 이력 업로드(P-01 OfflineHistoryUploader의 모양). 올린 건수를 돌려준다.
    서버에 닿지 못하면 ServerUnreachable·ServerTimeout, 사용 중지면 DeviceRejected를 그대로 올린다."""

    def upload_pending(self) -> int: ...


class ResultInbox(Protocol):
    """10단계 사후 검증 결과 수신(P-09 PostVerificationInbox의 모양). 받은 건수를 돌려준다.
    offline_history에 없는 record_id의 판정은 건너뛴다. 예외 규약은 HistoryUploader와 같다."""

    def pull_results(self) -> int: ...


@dataclass(frozen=True)
class CycleResult:
    """run_connected_cycle 한 번의 결과(로그·테스트용).

    ran             시작한 단계(실패한 것 포함), 순서대로: "wipe", "upload", "flush", "sync", "pull"
    summary         sync_database가 성공했으면 그 요약
    error           sync_database가 SyncFailed로 끝났으면 그 예외
    skipped_reason  주기를 건너뛰거나 도중에 멈춘 까닭. "pending"·"offline_locked"·"unreachable"·"suspended"·
                    "token_rejected"(연결 모니터가 서버의 토큰 거절을 알림)·"token_invalid"(이 주기의 요청이 401 TOKEN_INVALID,
                    백오프를 세지 않음)·"rejected"(DeviceRejected)·"wipe_failed", 백오프로 4~9단계만 건너뛰었으면 "backoff".
                    끝까지 돌았으면 None
    """

    ran: tuple[str, ...] = ()
    summary: SyncSummary | None = None
    error: SyncFailed | None = None
    skipped_reason: str | None = None


def _is_token_invalid(error: ServerApiError) -> bool:
    """서버가 단말기 토큰을 받지 않는 응답(401 TOKEN_INVALID)인가. 본문에 code가 없는 401은 해당하지 않는다."""
    return error.status == 401 and error.code is ErrorCode.TOKEN_INVALID


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_int(text: str | None) -> tuple[int | None, bool]:
    """설정 문자열을 정수로. (값, 깨졌는지). 없으면 (None, False), 정수가 아니면 (None, True)."""
    if text is None:
        return None, False
    try:
        return int(text), False
    except ValueError:
        return None, True


class DeviceSyncAgent:
    """단말기 동기화 에이전트. 서버의 동기화 계획대로 로컬 인덱스(LocalIndexSwitcher)를 바꾸고 결과를 보고한다(6.5절).

    connect     DB 연결을 여는 함수(LocalIndexSwitcher와 같은 규약: 정상 종료면 commit, 예외면 rollback하고 닫는다).
    switcher    로컬 인덱스. 시작 조립(D-40)이 질문 처리와 같은 index_lock을 쓰는 인스턴스를 넘긴다.
    api         서버 API 클라이언트.
    embedding_model_id  단말기 임베더의 EmbeddingModel.model_id. 계획 요청에 실어 서버 모델과 다르면 전체 재동기화가 된다.
    rules_dir   규칙 묶음 사본을 둘 폴더(데이터 기준 폴더의 rules/, 7.6절 var/rules/<버전>.json). 없으면 만든다.
    page_size   chunk 페이지 크기(sync.page_size, 7.5절 200). 1 이상의 정수.
    catalog, settings  저장소. 비우면 새로 만든다.
    (아래는 D-21 연결 주기용. 모두 키워드 전용·선택이라 sync_database만 쓸 때는 넘기지 않아도 된다)
    monitor, view       ConnectionMonitor와 DeviceSettingsView. start·run_connected_cycle에 필요하다(없으면 ValueError).
    uploader, inbox     3단계 이력 업로드(HistoryUploader)·10단계 결과 수신(ResultInbox). None이면 그 단계를 건너뛴다.
    poll_interval_s     주기 확인 간격(기본 30초). 트리거가 없어도 이 간격으로 깨어나 조건을 본다.
    settle_s            동기화가 성공한 뒤 heartbeat의 sync_required를 무시하는 시간(기본 10초 = heartbeat 간격 5 +
                        TIMEOUT_HEARTBEAT 2 + 여유 3). 커밋 직전에 떠난 heartbeat의 낡은 참 값으로 한 번 더 돌지 않게 한다.
                        시작 조립(D-40)이 ConnectionMonitor의 interval_s와 같은 설정값에서 계산해 넘긴다.
    clock               백오프·settle 시각을 재는 함수(기본 time.monotonic. 테스트가 가짜 시계를 넣는다).
    link_connect        연결 알림 안에서 삭제 지시를 저장할 때 쓰는 DB 연결 함수(ISS-173). 알림은 ConnectionMonitor의 잠금을
                        쥔 채 불리므로, 시작 조립(D-40)이 연결 모니터와 같은 짧은 대기 연결(MONITOR_DB_TIMEOUT_S)을 넘겨
                        heartbeat 주기를 DB 대기로 넘기지 않게 한다. 비우면 connect를 쓴다.

    전제(LocalIndexSwitcher의 전제와 같다): sync_database·flush_pending_report·run_connected_cycle은 동기화 워커 스레드
    하나에서만 차례로 부른다. 화면의 '지금 동기화'도 이 메서드를 직접 부르지 않고 워커에 요청한다(request(MANUAL)): 직접
    부르면 오프라인 고정·연결·단말기 상태 확인(가드)을 건너뛰고 워커와 겹친다. 겹쳐 부르면 기다리지 않고 RuntimeError(내부
    잠금). 같은 데이터 폴더를 쓰는 프로세스는 하나다. 시작 순서(2.3절)의 discard·purge·check_integrity는 워커 시작 전에 끝난다.

    연결 주기(run_connected_cycle. 6.5절 1~3·10단계와 가드, 4~9단계는 sync_database):
        - 가드: PENDING이면 안 함. 저장된 삭제 지시(WIPE_PENDING_KEY)가 있으면 오프라인 모드 고정·끊김·토큰 거절이어도 2단계의
          삭제는 한다(ISS-173. 지시는 heartbeat가 알린 순간 연결 알림에서 저장한다). 그 밖에는 오프라인 모드 고정이면 아무것도
          안 함(고정 중에는 서버와 통신하지 않는다). 연결이 끊겼으면 안 함. SUSPENDED면 2단계만. sync_database는 이 확인을
          다시 하지 않는다. 단계 사이마다 고정·연결을 다시 보고 바뀌었으면 멈춘다
          (진행 중인 sync_database는 끊지 않는다).
        - 2단계: switcher.wipe_all()(index_lock은 잡지 않는다. wipe_all이 직접 잡는다) → 정상 반환 뒤에만 wiped=true 완료 보고.
          실패하면 보고하지 않는다. 보고할 수 없는 상태(고정·끊김·토큰 거절)면 지우기만 하고 보고는 미룬다. 보고가 성공해야
          저장된 지시를 지운다(서버는 재승인해도 지시를 거두지 않고 삭제 완료 보고를 받아야 거둔다). PENDING이면 저장된
          지시도 처리하지 않고, 승인된 뒤 첫 주기에 지운다. wipe 뒤에는 보내지 못한 완료 보고를 버리고 백오프를 0으로 돌리며, 주기를 끝낸다.
          wipe도 이 클래스의 내부 잠금 안에서 한다. 보고 직후 다음 heartbeat 전에 같은 삭제가 한 번 더 돌 수 있으나 지울 것이
          없어 바로 끝나고 보고는 멱등이다.
        - 보내지 못한 완료 보고가 있으면 가드를 통과한 모든 주기에서 4~9단계 앞에 flush_pending_report를 부른다.
        - 4~9단계를 도는 조건: SYNC_REQUIRED·MANUAL·STARTUP_DAMAGED 트리거, heartbeat의 sync_required가 참으로 남아 있음
          (성공 직후 settle_s 동안은 무시), 프로세스 시작 뒤 첫 연결(재시작으로 사라진 완료 보고를 빈 계획으로 다시 보낸다.
          sync_database가 성공해야 끝난다). 주기 확인은 switcher.catalog_damaged를 조건으로 보지 않는다(SyncSummary.
          integrity_damaged_after가 True인 손상을 곧바로 다시 돌면 전체 재동기화가 끝없이 반복된다). 다만 실행 중 새로 생긴
          손상(ISS-111)은 워커가 integrity_check_interval_s(기본 1시간)마다 check_integrity를 불러 '손상이 아니다가 손상이
          된' 순간에만 표지(_damage_pending)를 세우고, 표지는 계획 요청이 성공할 때까지 4~9단계 조건이 된다(백오프는 따른다).
        - SyncFailed는 원인(__cause__)으로 나눈다. DeviceRejected면 백오프를 올리지 않고 주기를 멈춘다. ServerUnreachable·
          ServerTimeout이면 실패 직후 연결이 실제로 끊겼을 때만 올리지 않고 멈추며, 아직 연결돼 있으면(heartbeat는 되는데
          계획·chunk 요청만 시간 초과) 그 밖의 원인과 같이 백오프 +1하고 10단계로 간다. integrity_damaged_after=True도 +1.
          연속 n회째: n < 3이면 다음 확인 때, n ≥ 3이면 min(60·2^(n−3), 3600)초 뒤. '지금 동기화'는 백오프를 무시한다.
        - 3·10단계 예외: ServerUnreachable·DeviceRejected면 주기를 멈춘다. ServerTimeout은 연결이 남아 있으면 그 단계만
          실패로 보고 다음 단계로 간다. 그 밖의 예외는 그 단계만 ERROR 로그.
        - 워커: 실행 중에 새 조건이 생기면 끝난 뒤 한 번 더(쌓인 트리거를 합쳐 한 번). ConnectionMonitor는 LinkStatus가 바뀔
          때만 알리므로(server_db_version 포함), DB 버전은 그대로이고 권한만 바뀐 경우를 위해 poll_interval_s마다 주기 확인을 둔다.
        - 10단계 판정 수신은 offline_history에 없는 record_id의 판정을 건너뛴다(ResultInbox 몫).
    """

    _SYNC_SETTING_KEYS = ["db_version", "applied_level", "rules_version", "sync_fail_count", "active_collection"]

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        switcher: LocalIndexSwitcher,
        api: ServerApiClient,
        *,
        embedding_model_id: str,
        rules_dir: Path | str,
        page_size: int = 200,
        catalog: LocalCatalogRepository | None = None,
        settings: DeviceSettingsRepository | None = None,
        monitor: ConnectionMonitor | None = None,
        view: DeviceSettingsView | None = None,
        uploader: HistoryUploader | None = None,
        inbox: ResultInbox | None = None,
        poll_interval_s: float = 30.0,
        settle_s: float = 10.0,
        integrity_check_interval_s: float | None = 3600.0,
        clock: Callable[[], float] = time.monotonic,
        link_connect: Callable[[], AbstractContextManager[sqlite3.Connection]] | None = None,
    ) -> None:
        if not isinstance(page_size, int) or isinstance(page_size, bool) or page_size < 1:
            raise ValueError(f"page_size는 1 이상의 정수여야 합니다: {page_size!r}")
        if not isinstance(embedding_model_id, str) or not embedding_model_id:
            raise ValueError(f"embedding_model_id가 비어 있습니다: {embedding_model_id!r}")
        if not (_is_number(poll_interval_s) and poll_interval_s > 0 and math.isfinite(poll_interval_s)):
            raise ValueError(f"poll_interval_s는 0보다 큰 유한한 수여야 합니다: {poll_interval_s!r}")
        if not (_is_number(settle_s) and settle_s >= 0 and math.isfinite(settle_s)):
            raise ValueError(f"settle_s는 0 이상의 유한한 수여야 합니다: {settle_s!r}")
        if integrity_check_interval_s is not None and not (
            _is_number(integrity_check_interval_s) and integrity_check_interval_s > 0
            and math.isfinite(integrity_check_interval_s)
        ):
            raise ValueError(
                f"integrity_check_interval_s는 None이거나 0보다 큰 유한한 수여야 합니다: {integrity_check_interval_s!r}")
        self._connect = connect
        self._switcher = switcher
        self._api = api
        self._embedding_model_id = embedding_model_id
        self._rules_dir = Path(rules_dir)
        self._page_size = page_size
        self._catalog = catalog or LocalCatalogRepository()
        self._settings = settings or DeviceSettingsRepository()
        self._busy = threading.Lock()   # 겹친 호출을 기다리지 않고 거절한다(acquire(blocking=False))
        self._progress = SyncProgress()
        self._pending_report: SyncCompleteRequest | None = None

        # D-21 연결 주기. 트리거 집합만 여러 스레드가 만지고(_trigger_lock), 나머지는 워커 스레드만 만진다
        self._monitor = monitor
        self._view = view
        self._uploader = uploader
        self._inbox = inbox
        self._poll_interval_s = float(poll_interval_s)
        self._settle_s = float(settle_s)
        # 실행 중 새로 생긴 손상 확인(ISS-111). None이면 끈다. 확인은 워커 스레드에서만 한다
        self._integrity_interval_s = None if integrity_check_interval_s is None else float(integrity_check_interval_s)
        self._next_integrity_at: float | None = None   # 이 clock() 시각 뒤에 다음 확인(start가 정한다)
        self._damage_pending = False       # 실행 중 새로 생긴 손상을 찾았고 아직 계획 요청에 싣지 못했다(트리거와 달리 가드가 건너뛰어도 남는다)
        self._clock = clock
        self._trigger_lock = threading.Lock()   # swap하는 짧은 동안만 잡는다. 안에서 monitor·api를 부르지 않는다
        self._triggers: set[SyncTrigger] = set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_once = False         # 리스너 등록·STARTUP_DAMAGED는 프로세스에서 처음 start할 때만
        self._first_sync_done = False      # 프로세스 시작 뒤 sync_database가 한 번 성공했는지
        self._consecutive_failures = 0     # 자동 동기화 연속 실패(백오프). 메모리에만 둔다
        self._next_auto_at: float | None = None   # 이 clock() 시각 전에는 자동 4~9단계를 건너뛴다
        self._settle_until: float | None = None   # 이 clock() 시각 전에는 link.sync_required를 무시한다
        # 전체 삭제 지시 보존(ISS-173). 저장값(WIPE_PENDING_KEY)은 연결 알림 스레드와 워커가 함께 만지므로 _wipe_lock으로 지킨다
        self._wipe_lock = threading.Lock()
        self._link_connect = link_connect or connect
        self._wipe_pending: object = _UNLOADED    # 저장값의 사본: int(지시 번호, 0은 번호 없음) | None | _UNLOADED
        self._wiped_seq: int | None = None        # 이 프로세스에서 wipe_all이 끝난 지시 번호(보고만 남은 지시의 재삭제를 건너뜀)

    # ------------------------------------------------------------ 진행률(D-23)

    def progress(self) -> SyncProgress:
        """현재 진행 상태. 잠그지 않고 읽는다(불변 객체를 통째로 바꿔 두므로 늘 한 시점의 값이다)."""
        return self._progress

    def _set_progress(self, **changes) -> None:
        self._progress = replace(self._progress, **changes)

    @property
    def has_pending_report(self) -> bool:
        """보내지 못한 완료 보고가 있는지(D-21 주기 확인 조건)."""
        return self._pending_report is not None

    # ------------------------------------------------------------ 완료 보고 재전송

    def flush_pending_report(self) -> bool:
        """보내지 못한 완료 보고를 다시 보낸다. 보낼 것이 없거나 보냈으면 True, 실패하면 False(WARNING만, 예외 없음).

        워커 스레드 전용. sync_database와 겹치면 RuntimeError."""
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("동기화가 이미 진행 중입니다(DeviceSyncAgent는 워커 스레드 하나에서만 부릅니다)")
        try:
            request = self._pending_report
            if request is None:
                return True
            try:
                self._api.report_sync_complete(request)
            except Exception as e:   # noqa: BLE001 - 다음 기회에 다시 보낸다
                logger.warning("동기화 완료 보고를 다시 보내지 못했습니다: %s", e)
                return False
            self._pending_report = None
            logger.info("보내지 못했던 동기화 완료 보고를 보냈습니다(DB 버전 %d).", request.db_version)
            return True
        finally:
            self._busy.release()

    # ------------------------------------------------------------ 동기화 워커(D-21)

    def request(self, trigger: SyncTrigger) -> None:
        """트리거를 쌓고 워커를 깨운다. 어느 스레드에서든 부를 수 있고 곧바로 돌아온다(연결 알림·화면의 '지금 동기화').
        워커가 멈춰 있으면 쌓아 두기만 하고 다음 start의 첫 확인이 가져간다."""
        trigger = SyncTrigger(trigger)
        with self._trigger_lock:
            self._triggers.add(trigger)
        self._wake.set()

    def start(self) -> None:
        """동기화 워커 스레드(sync-worker, daemon)를 띄운다. 부팅 때 부르고, 연결·고정·단말기 상태는 주기의 가드가 거른다.

        처음 start할 때만 monitor.on_change에 리스너를 등록하고(ConnectionMonitor에 제거 메서드가 없어 다시 등록하면 알림이
        겹친다), 시작 검사가 손상을 보고했으면 STARTUP_DAMAGED를 요청한다(stop 뒤 start가 고쳐지지 않은 손상으로 전체
        재동기화를 다시 돌리지 않게). 첫 확인은 기다리지 않고 바로 한다. 이전 워커가 아직 살아 있으면 RuntimeError."""
        monitor, _ = self._require_link()
        thread = self._thread
        if thread is not None and thread.is_alive():   # stop·wake를 건드리기 전에 본다(워커가 둘이 되지 않게)
            raise RuntimeError("동기화 워커가 이미 돌고 있거나 이전 워커가 아직 끝나지 않았습니다")
        self._stop.clear()
        self._wake.clear()
        if self._integrity_interval_s is not None:   # 시작 검사는 이미 했으므로 한 간격 뒤에 처음 확인한다
            self._next_integrity_at = self._clock() + self._integrity_interval_s
        if not self._started_once:
            self._started_once = True
            monitor.on_change(self._on_link_change)
            if self._switcher.catalog_damaged is True:
                self.request(SyncTrigger.STARTUP_DAMAGED)
        self._thread = threading.Thread(target=self._worker, name="sync-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        """워커를 끝낸다(프로그램 종료·시험). 기다리던 워커는 곧바로 깨어 끝난다.

        진행 중인 sync_database는 중간에 끊지 못한다. timeout_s 안에 끝나지 않으면 경고만 남기고 스레드를 기억해 둔다
        (그동안 start는 RuntimeError. ConnectionMonitor.stop과 같은 방식). 멈춘 동안 연결 알림은 무시한다."""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout_s)
        if thread.is_alive():
            logger.warning("동기화 워커가 %.1f초 안에 끝나지 않았습니다", timeout_s)
        else:
            self._thread = None

    def _on_link_change(self, old: LinkStatus, new: LinkStatus) -> None:
        """ConnectionMonitor 알림(확인 스레드에서 불림). 거짓 → 참 전이만 보고 request만 부른다. 알림 중에는 다음 상태
        변경이 기다리므로 다른 일은 하지 않는다."""
        if self._stop.is_set():
            return
        if new.wipe_required:   # 지시가 없는 알림(끊김·오프라인 고정 등)은 저장값 잠금을 기다리지 않는다
            try:
                # 연결이 끊기면 LinkStatus가 지시를 잊으므로, 본 지시는 여기서 바로 저장한다(ISS-173). 짧은 쓰기 한 번이다
                self._track_wipe_pending(new, in_notification=True)
            except Exception:   # noqa: BLE001 - 저장하지 못해도 알림은 계속한다. 다음 주기 시작에서 다시 시도한다
                logger.exception("전체 삭제 지시를 저장하지 못했습니다")
        if not old.reachable and new.reachable:
            self.request(SyncTrigger.RECONNECTED)
        if not old.sync_required and new.sync_required:
            self.request(SyncTrigger.SYNC_REQUIRED)
        if new.wipe_required and (not old.wipe_required or old.wipe_seq != new.wipe_seq):
            self.request(SyncTrigger.WIPE_REQUIRED)   # 지시 번호만 바뀐 재중지도 바로 반응한다
        if not old.results_ready and new.results_ready:
            self.request(SyncTrigger.RESULTS_READY)
        if old.device_status == DeviceStatus.SUSPENDED and new.device_status == DeviceStatus.ACTIVE:
            self.request(SyncTrigger.SYNC_REQUIRED)   # 재승인 뒤 동기화가 주기 확인까지 늦지 않게

    def _worker(self) -> None:
        """기다림 → 신호 지움 → 트리거 꺼냄 → 할 일이 있으면 한 주기. 첫 반복은 기다리지 않는다.

        신호를 꺼내기(swap) 전에 지운다: 뒤에 지우면 그 사이에 들어온 요청의 신호가 사라져 주기 확인까지 늦는다. 주기 중에
        들어온 트리거는 집합에 쌓였다가 끝난 뒤 한 번으로 합쳐 돈다. 어떤 Exception도 삼킨다(워커가 죽으면 동기화가 멈춘다)."""
        first = True
        while not self._stop.is_set():
            if not first:
                self._wake.wait(self._poll_interval_s)
                if self._stop.is_set():
                    break
            first = False
            self._wake.clear()
            self._maybe_check_integrity()   # 표지를 세우면 아래 같은 반복에서 곧바로 주기가 돈다
            with self._trigger_lock:
                triggers, self._triggers = self._triggers, set()
            try:
                if triggers or self._periodic_due():
                    self.run_connected_cycle(triggers)
            except Exception:   # noqa: BLE001
                logger.exception("연결 주기 중 예상하지 못한 오류가 났습니다. 다음 확인 때 다시 봅니다")

    def _maybe_check_integrity(self) -> None:
        """실행 중 새로 생긴 손상을 찾는다(ISS-111). 워커 스레드에서만 부른다(잠금을 쥐지 않은 상태, 주기 밖).

        시작 검사·계획 요청 전 검사·전체 재동기화 뒤 검사 말고는 실행 중에 다시 검사하는 곳이 없어, 서버와 버전이 같으면
        Chroma가 깨져도 재시작 전까지 동기화가 시작되지 않았다. 간격(integrity_check_interval_s)이 지나면 로컬에서만
        check_integrity를 부른다(서버와 통신하지 않으므로 연결·고정·사용 중지 상태와 무관하다. 동기화는 가드가 막는다).

        '손상이 아니었다가(False·None) 손상이 된' 순간에만 _damage_pending을 세운다. 전체 재동기화로도 고쳐지지 않는 손상은
        계속 True이므로 다시 세우지 않는다(곧바로 다시 돌면 전체 재동기화가 끝없이 반복된다). 표지는 계획 요청이 성공할
        때까지 남고(연결이 끊겨 주기를 건너뛰어도 사라지지 않는다), 백오프는 그대로 따른다. 검사 중에는 stop이 기다려야
        한다(문서 수 × Vector DB 조회).
        """
        interval = self._integrity_interval_s
        due = self._next_integrity_at
        if interval is None or due is None or self._stop.is_set() or self._clock() < due:
            return
        before = self._switcher.catalog_damaged
        try:
            damaged = self._switcher.check_integrity()
        except Exception:   # noqa: BLE001 - 워커가 죽으면 동기화가 멈춘다
            logger.exception("주기 무결성 검사에 실패했습니다. 다음 간격에 다시 봅니다")
        else:
            if damaged is True and before is not True:
                self._damage_pending = True
                logger.warning("실행 중 새로 생긴 손상을 찾았습니다. 다음 동기화 계획 요청에 catalog_damaged=true로 보냅니다.")
        self._next_integrity_at = self._clock() + interval

    def _periodic_due(self) -> bool:
        """트리거 없이 깨어났을 때 주기를 돌 조건(주기 확인). catalog_damaged는 조건이 아니다(클래스 docstring)."""
        assert self._monitor is not None
        link = self._monitor.current()
        pending = self._wipe_pending_value()
        return bool(
            (link.sync_required and not self._settling())
            or link.wipe_required
            # 실행 중 새로 생긴 손상(ISS-111). 백오프 중에는 30초마다 헛도는 주기를 만들지 않는다
            or (self._damage_pending and not self._backing_off())
            # 저장된 삭제 지시: 아직 지우지 않았거나, 지웠고 보고할 수 있는 상태일 때. 지우고 보고만 남았는데 보고할 수
            # 없으면(끊김·토큰 거절) 30초마다 깨어도 할 일이 없으므로 뺀다(고정은 주기의 가드가 본다)
            or (pending is not None and (self._wiped_seq != pending or (link.reachable and not link.token_rejected)))
            or link.results_ready
            or self.has_pending_report
            # 첫 연결 동기화는 ACTIVE에서만 할 수 있다. 승인 전·사용 중지로 시작하면 가드가 매번 건너뛰어 이 조건이
            # 30초마다 참이 되므로 뺀다(ISS-171). ACTIVE가 되면 다음 확인 때 다시 조건이 된다.
            or (not self._first_sync_done and link.device_status == DeviceStatus.ACTIVE)
        )

    # ------------------------------------------------------------ 연결 주기(D-21)

    def run_connected_cycle(self, triggers: SyncTrigger | Collection[SyncTrigger]) -> CycleResult:
        """6.5절 1~3·10단계와 가드, 조건이 맞으면 4~9단계(sync_database)를 한 번 돈다. 워커 스레드 전용(테스트는 직접 부름).

        triggers  트리거 하나 또는 합친 집합(비어 있으면 주기 확인).
        순서: 가드 → (wipe_required면) 2단계 전체 삭제 후 끝 → 3 이력 업로드 → 보내지 못한 완료 보고 재전송 →
        (조건·백오프 확인 뒤) 4~9 sync_database → 10 결과 수신. 규칙은 클래스 docstring "연결 주기".
        monitor·view가 없으면 ValueError. sync_database가 겹치면 RuntimeError를 그대로 올린다(전제 위반)."""
        monitor, view = self._require_link()
        trig = self._normalize(triggers)

        # --- 1 가드
        link = monitor.current()
        status = link.device_status
        if status == DeviceStatus.PENDING:
            return self._skip("pending")
        # --- 2 전체 삭제(ISS-173). 저장된 지시가 있으면 고정·끊김·토큰 거절과 무관하게 지운다. 서버와 통신하는 완료 보고만
        # 그런 상태가 풀릴 때까지 미룬다. 하면 주기 끝
        pending = self._track_wipe_pending(link)
        locked = view.offline_locked
        if locked:
            blocked = "offline_locked"
        elif not link.reachable:
            blocked = "unreachable"
        elif link.token_rejected:   # 서버가 토큰을 거절 중이다. 요청이 모두 401이므로 연결 모니터가 새 토큰을 받을 때까지 쉰다
            blocked = "token_rejected"
        else:
            blocked = None
        if pending is not None:
            return self._wipe(pending, blocked)
        if blocked is not None:
            return self._skip(blocked)
        if status == DeviceStatus.SUSPENDED:
            return self._skip("suspended")

        ran: list[str] = []
        summary: SyncSummary | None = None
        error: SyncFailed | None = None
        skipped: str | None = None

        def stop_here(reason: str) -> CycleResult:
            logger.info("연결 주기를 멈춥니다(%s). 실행한 단계: %s", reason, ", ".join(ran) or "없음")
            return CycleResult(tuple(ran), summary, error, reason)

        # --- 3 이력 업로드
        if self._uploader is not None:
            reason, _ = self._recheck()
            if reason is not None:
                return stop_here(reason)
            ran.append("upload")
            reason = self._outer_stage("오프라인 이력 업로드", self._uploader.upload_pending)
            if reason is not None:
                return stop_here(reason)

        # --- 보내지 못한 완료 보고(가드를 통과한 모든 주기. 실패해도 계속)
        if self.has_pending_report:
            reason, _ = self._recheck()
            if reason is not None:
                return stop_here(reason)
            ran.append("flush")
            self.flush_pending_report()

        # --- 4~9 DB 동기화
        reason, link = self._recheck()
        if reason is not None:
            return stop_here(reason)
        if self._sync_needed(trig, link):
            if SyncTrigger.MANUAL not in trig and self._backing_off():
                skipped = "backoff"
                logger.debug("자동 동기화 백오프 중이라 4~9단계를 건너뜁니다(연속 실패 %d회)", self._consecutive_failures)
            else:
                ran.append("sync")
                try:
                    summary = self.sync_database()
                except SyncFailed as e:
                    error = e
                    reason = self._after_failure(e)
                    if reason is not None:
                        return stop_here(reason)
                else:
                    self._after_success(summary)

        # --- 10 결과 수신
        if self._inbox is not None:
            reason, link = self._recheck()
            if reason is not None:
                return stop_here(reason)
            if link.results_ready or trig & _PULL_TRIGGERS:
                ran.append("pull")
                reason = self._outer_stage("사후 검증 결과 수신", self._inbox.pull_results)
                if reason is not None:
                    return stop_here(reason)

        if not ran:
            logger.debug("연결 주기: 할 일이 없었습니다(트리거 %s)", sorted(trig))
        return CycleResult(tuple(ran), summary, error, skipped)

    def _require_link(self) -> tuple[ConnectionMonitor, DeviceSettingsView]:
        if self._monitor is None or self._view is None:
            raise ValueError("연결 주기에는 monitor와 view가 필요합니다(DeviceSyncAgent 생성 때 넘깁니다)")
        return self._monitor, self._view

    @staticmethod
    def _normalize(triggers: SyncTrigger | Collection[SyncTrigger]) -> frozenset[SyncTrigger]:
        if isinstance(triggers, str):   # SyncTrigger도 str이다. 문자열을 글자 단위로 풀지 않게 먼저 본다
            return frozenset({SyncTrigger(triggers)})
        return frozenset(SyncTrigger(t) for t in triggers)

    @staticmethod
    def _skip(reason: str) -> CycleResult:
        logger.debug("연결 주기를 건너뜁니다: %s", reason)
        return CycleResult(skipped_reason=reason)

    def _recheck(self) -> tuple[str | None, LinkStatus]:
        """단계 앞에서 고정·연결을 다시 본다. 바뀌었으면 (멈출 까닭, 상태)."""
        assert self._monitor is not None and self._view is not None
        if self._view.offline_locked:
            return "offline_locked", self._monitor.current()
        link = self._monitor.current()
        if not link.reachable:
            return "unreachable", link
        return None, link

    # ------------------------------------------------------------ 전체 삭제 지시 보존(ISS-173)

    def _load_wipe_pending(self, connect: Callable[[], AbstractContextManager[sqlite3.Connection]] | None = None) -> int | None:
        """저장된 삭제 지시 번호를 읽는다(0은 번호 없음). 없으면 None. 정수가 아니거나 음수면 '번호 없는 지시'(0)로 본다:
        지울 지시가 있었는지 알 수 없으면 지우는 쪽이 안전하다. 호출 쪽이 _wipe_lock을 쥔다."""
        if self._wipe_pending is _UNLOADED:
            with (connect or self._connect)() as conn:
                text = self._settings.get(conn, WIPE_PENDING_KEY)
            value: int | None
            if text is None:
                value = None
            else:
                try:
                    value = max(int(text), 0)
                except ValueError:
                    logger.warning("device_settings[%r]=%r를 읽을 수 없어 번호 없는 삭제 지시로 봅니다", WIPE_PENDING_KEY, text)
                    value = 0
            self._wipe_pending = value
        return self._wipe_pending   # type: ignore[return-value]

    def _wipe_pending_value(self) -> int | None:
        with self._wipe_lock:
            return self._load_wipe_pending()

    def _store_wipe_pending(
        self, seq: int | None, connect: Callable[[], AbstractContextManager[sqlite3.Connection]] | None = None
    ) -> None:
        """저장값을 바꾼다(None이면 지운다). 저장에 성공한 뒤에만 사본을 바꾼다. 호출 쪽이 _wipe_lock을 쥔다."""
        with (connect or self._connect)() as conn:
            if seq is None:
                self._settings.delete_many(conn, (WIPE_PENDING_KEY,))
            else:
                self._settings.set(conn, WIPE_PENDING_KEY, seq)
        self._wipe_pending = seq

    def _track_wipe_pending(self, link: LinkStatus, *, in_notification: bool = False) -> int | None:
        """heartbeat가 알려 준 삭제 지시를 저장하고, 지금 지워야 할 지시 번호(없으면 None)를 돌려준다.

        link.wipe_required가 참이면 번호를 저장한다(번호가 같으면 쓰지 않는다. 번호가 없으면 0). 저장된 지시는 link.wipe_required가
        거짓이 돼도(연결이 끊겨 값이 사라졌거나, 낡은 link를 들고 있거나) 버리지 않는다. 지우는 것은 완료 보고가 성공했을 때
        (_finish_wipe_pending)뿐이다. 서버는 재승인해도 wipe_required를 거두지 않고(DeviceRegistryService.approve) 삭제 완료
        보고(wiped=true)를 받아야 0으로 바꾸므로, 거짓 값에서 지시가 거두어졌다고 추정할 근거가 없다.

        in_notification  연결 알림(ConnectionMonitor의 잠금을 쥔 스레드)에서 부를 때 참. link_connect(짧은 대기)로 저장하고
                         _wipe_lock도 LINK_LOCK_WAIT_S까지만 기다린다. 워커가 그 잠금을 쥔 채 긴 DB 대기를 할 수 있어서다.
                         잠금을 못 잡으면 저장하지 않고 None을 돌려준다(다음 주기 시작에서 다시 저장한다).
        """
        if in_notification:
            connect = self._link_connect
            if not self._wipe_lock.acquire(timeout=LINK_LOCK_WAIT_S):
                logger.warning("전체 삭제 지시 저장 잠금을 %.1f초 안에 얻지 못해 건너뜁니다. 다음 주기 시작에서 저장합니다", LINK_LOCK_WAIT_S)
                return None
        else:
            connect = self._connect
            self._wipe_lock.acquire()
        try:
            current = self._load_wipe_pending(connect)
            if link.wipe_required:
                seq = max(link.wipe_seq, 0)
                if current != seq:
                    self._store_wipe_pending(seq, connect)
                    logger.info("전체 삭제 지시(번호 %d)를 저장했습니다", seq)
                    current = seq
            return current
        finally:
            self._wipe_lock.release()

    def _finish_wipe_pending(self, seq: int) -> None:
        """seq 지시를 끝냈으니 저장값을 지운다. 그 사이에 더 새로운 지시(다른 번호)가 저장됐으면 건드리지 않는다."""
        with self._wipe_lock:
            if self._load_wipe_pending() == seq:
                self._store_wipe_pending(None)

    def _wipe(self, wipe_seq: int, blocked: str | None = None) -> CycleResult:
        """2단계 전체 삭제. 저장된 삭제 지시 번호 wipe_seq(0은 번호 없음)를 처리한다.

        wipe_all은 서버와 통신하지 않으므로 blocked(오프라인 고정·끊김·토큰 거절)여도 한다. 이 프로세스에서 같은 번호로 이미
        끝냈으면 다시 하지 않는다. 완료 보고는 wipe_all이 정상 반환한 뒤에만 하고, blocked면 미룬다(저장된 지시를 남기고
        건너뜀 사유를 blocked로 돌려준다). 보고에 성공했을 때만 저장된 지시를 지우므로, 보고를 못 했으면 다음 주기가
        (서버의 다음 heartbeat를 기다리지 않고) 다시 보고한다. 서버는 현재 번호와 다르거나 이미 완료된 낡은·중복 보고를
        무시한다. 번호가 없는 지시(0)는 지우기만 하고 보고하지 않는다(보고해도 거절된다)."""
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("동기화가 이미 진행 중입니다(DeviceSyncAgent는 워커 스레드 하나에서만 부릅니다)")
        try:
            ran: tuple[str, ...] = ()
            if self._wiped_seq != wipe_seq:
                logger.info("전체 삭제 지시로 단말기의 문서·이력을 모두 지웁니다")
                ran = ("wipe",)
                try:
                    self._switcher.wipe_all()
                except Exception as e:   # noqa: BLE001 - 보고하지 않으면 서버가 지시를 유지하고, 저장된 지시도 남는다
                    logger.error("전체 삭제에 실패해 보고하지 않습니다. 다음 주기에 다시 지웁니다: %s", e, exc_info=True)
                    return CycleResult(ran, skipped_reason="wipe_failed")
                self._wiped_seq = wipe_seq
                # 지운 단말기의 이전 완료 보고·실패 기록은 의미가 없다
                self._pending_report = None
                self._consecutive_failures = 0
                self._next_auto_at = None
            if wipe_seq < 1:   # 번호 없는 삭제 지시. 보고해도 거절되므로 보내지 않고 지시를 끝낸다
                logger.warning("전체 삭제 지시 번호(%s)가 올바르지 않아 완료를 보고하지 않습니다", wipe_seq)
                self._finish_wipe_pending(wipe_seq)
                self._wiped_seq = None
                return CycleResult(ran)
            if blocked is not None:
                logger.info("전체 삭제는 끝났고 완료 보고는 미룹니다(%s). 연결되면 보고합니다", blocked)
                return CycleResult(ran, skipped_reason=blocked)
            try:
                self._api.report_sync_complete(
                    SyncCompleteRequest(
                        db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=wipe_seq
                    )
                )
            except Exception as e:   # noqa: BLE001
                logger.warning("전체 삭제 완료를 보고하지 못했습니다. 다음 주기에 다시 보고합니다: %s", e)
            else:
                logger.info("전체 삭제를 마치고 서버에 보고했습니다")
                self._finish_wipe_pending(wipe_seq)
                # 보고 직후 다음 heartbeat 전까지 같은 지시가 한 번 더 올 수 있다. 그때는 다시 지운다(지울 것이 없어 바로 끝남)
                self._wiped_seq = None
            return CycleResult(("wipe",) if ran else ())
        finally:
            self._busy.release()

    def _outer_stage(self, name: str, step: Callable[[], int]) -> str | None:
        """3·10단계 하나를 돈다. 주기를 멈춰야 하면 그 까닭, 아니면 None.

        ServerUnreachable·DeviceRejected → 멈춤. 401 TOKEN_INVALID도 멈춤("token_invalid", 복구는 연결 모니터가 하고
        나머지 단계도 같은 토큰이라 401이다). ServerTimeout은 연결이 남아 있으면 이 단계만 실패(다른 단계가 굶지 않게),
        끊겼으면 멈춤. 그 밖의 예외는 이 단계만 ERROR."""
        assert self._monitor is not None
        try:
            count = step()
        except DeviceRejected as e:
            logger.warning("%s: 서버가 단말기를 거절했습니다: %s", name, e)
            return "rejected"
        except ServerApiError as e:
            if _is_token_invalid(e):
                logger.warning("%s: 서버가 단말기 토큰을 받지 않아 주기를 멈춥니다: %s", name, e)
                return "token_invalid"
            logger.error("%s에 실패했습니다. 다음 단계로 갑니다: %s", name, e, exc_info=True)
            return None
        except ServerUnreachable as e:
            logger.info("%s: 서버에 닿지 못했습니다: %s", name, e)
            return "unreachable"
        except ServerTimeout as e:
            if self._monitor.current().reachable:
                logger.warning("%s: 시간 초과로 이번에는 건너뛰고 다음 단계로 갑니다: %s", name, e)
                return None
            logger.info("%s: 시간 초과 뒤 연결이 끊겼습니다: %s", name, e)
            return "unreachable"
        except Exception as e:   # noqa: BLE001
            logger.error("%s에 실패했습니다. 다음 단계로 갑니다: %s", name, e, exc_info=True)
            return None
        if count:
            logger.info("%s: %d건", name, count)
        return None

    def _sync_needed(self, trig: frozenset[SyncTrigger], link: LinkStatus) -> bool:
        return bool(
            trig & _SYNC_TRIGGERS
            or (link.sync_required and not self._settling())
            or not self._first_sync_done
            or self._damage_pending
        )

    def _settling(self) -> bool:
        return self._settle_until is not None and self._clock() < self._settle_until

    def _backing_off(self) -> bool:
        return self._next_auto_at is not None and self._clock() < self._next_auto_at

    def _after_success(self, summary: SyncSummary) -> None:
        """전환이 커밋됨. 첫 연결 동기화 끝, 그 전에 쌓인 SYNC_REQUIRED는 버리고 settle_s 동안 낡은 sync_required를 무시한다.
        전체 재동기화 뒤에도 손상이면 실패처럼 센다(곧바로 다시 돌면 전체 재동기화가 반복된다)."""
        self._first_sync_done = True
        self._settle_until = self._clock() + self._settle_s
        with self._trigger_lock:
            self._triggers.discard(SyncTrigger.SYNC_REQUIRED)
        if summary.integrity_damaged_after is True:
            self._count_failure()
        else:
            self._consecutive_failures = 0
            self._next_auto_at = None

    def _after_failure(self, error: SyncFailed) -> str | None:
        """SyncFailed를 원인으로 나눈다. 주기를 멈춰야 하면 그 까닭(백오프는 그대로), 아니면 백오프 +1하고 None.

        DeviceRejected → 멈춤(다음 heartbeat가 SUSPENDED와 삭제 지시를 준다). 401 TOKEN_INVALID → 세지 않고 멈춤
        ("token_invalid": 토큰 복구는 연결 모니터가 하고, 센다면 3번 연속 뒤 최대 1시간 백오프가 복구 뒤에도 남는다).
        ServerUnreachable·ServerTimeout은 실패 직후
        연결이 실제로 끊겼을 때만 멈춘다. 아직 연결돼 있으면(heartbeat는 되는데 계획·chunk 요청만 시간 초과) 세지 않으면
        주기 확인마다 큰 내려받기가 반복되므로 센다."""
        assert self._monitor is not None
        cause = error.__cause__
        if isinstance(cause, DeviceRejected):
            return "rejected"
        if isinstance(cause, ServerApiError) and _is_token_invalid(cause):
            return "token_invalid"
        if isinstance(cause, (ServerUnreachable, ServerTimeout)) and not self._monitor.current().reachable:
            return "unreachable"
        self._count_failure()
        return None

    def _count_failure(self) -> None:
        self._consecutive_failures += 1
        n = self._consecutive_failures
        if n < BACKOFF_FROM_FAILURES:
            self._next_auto_at = None   # 다음 확인 때 다시
            return
        delay = min(BACKOFF_BASE_S * 2 ** min(n - BACKOFF_FROM_FAILURES, 16), BACKOFF_MAX_S)
        self._next_auto_at = self._clock() + delay
        logger.warning("자동 동기화가 연속 %d회 실패해 %.0f초 동안 자동 시도를 쉽니다", n, delay)

    # ------------------------------------------------------------ DB 동기화(D-22)

    def sync_database(self) -> SyncSummary:
        """서버의 동기화 계획을 받아 로컬 인덱스에 반영하고 완료를 보고한다(6.5절 4~9단계).

        순서:
            정리(4단계 직전)  discard_staged_changes → purge_removed → (catalog_damaged가 None이면) check_integrity.
                    discard가 실패하면 SyncFailed(CLEANUP, 세지 않음)로 끝난다(STAGED 잔여가 전환을 막는다).
                    purge·check_integrity가 실패하면 로그만 남기고 계속한다(멈추면 계획을 받기 전이라 실패 횟수도 손상
                    보고도 없어 빠져나올 길이 없다).
            4 계획 요청  설정과 활성 컬렉션의 ACTIVE doc_id를 한 읽기 트랜잭션에서 읽어 보낸다(활성 컬렉션이 없으면 doc_ids는
                    빈 목록). catalog_damaged = 무결성 검사가 손상 or sync_fail_count ≥ 3 or 동기화 설정(db_version·
                    applied_level)이 깨짐. 여기까지의 실패는 세지 않는다.
            5 스테이징  전체 재동기화면 new_collection_name(target_db_version)을 한 번 불러 같은 이름을 모든 stage_document와
                    commit_switch에 넘긴다. 문서마다 chunk 페이지를 받는 대로 넘기며(지연 생성기), 하나라도 실패하면 멈춘다.
            6 규칙 저장  plan.rules가 있으면 묶음을 받아 rules_dir/<버전>.json에 원자적으로 쓴다. 전환보다 먼저다(설정의
                    rules_version이 파일보다 앞서지 않게).
            7 전환     commit_switch. 빈 계획도 부른다(동기화 시각 갱신, 실패 횟수 0, 완료 보고로 이어짐).
            8 정리     purge_removed(index_lock 밖). 실패해도 동기화는 성공(purge_failed). 전체 재동기화면 이어서
                    check_integrity를 다시 부른다(integrity_damaged_after).
            9 완료 보고  실패하면 성공으로 끝내고 보고만 미룬다(reported=False, flush_pending_report).

        5~7단계 실패: discard_staged_changes로 정리하고(실패해도 로그만), is_counted_failure이면 sync_fail_count +1(실패해도
        로그만) 한 뒤 SyncFailed를 올린다. 원래 예외는 __cause__로 남는다. 세지 않는 실패는 카운터를 그대로 둔다(0으로
        돌리지 않는다). 성공한 전환이 카운터를 0으로 돌린다(commit_switch). Exception만 처리하며, KeyboardInterrupt 등은
        정리 없이 그대로 올라간다(다음 시작의 discard가 정리한다). 어느 경우든 내부 잠금은 풀리고 진행률은 IDLE로 돌아간다.

        전제·잠금: 클래스 docstring. index_lock은 직접 잡지 않는다(정리·검사 메서드가 필요할 때 잡는다).
        """
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("동기화가 이미 진행 중입니다(DeviceSyncAgent는 워커 스레드 하나에서만 부릅니다)")
        summary: SyncSummary | None = None
        error: str | None = None
        try:
            self._progress = SyncProgress(
                stage=SyncStage.CLEANUP,
                last_summary=self._progress.last_summary,
                last_error=self._progress.last_error,
            )
            summary = self._run()
            return summary
        except SyncFailed as e:
            error = str(e)
            raise
        except BaseException as e:
            error = f"동기화 중단: {type(e).__name__}: {e}"
            raise
        finally:
            last = self._progress
            self._progress = SyncProgress(
                last_summary=summary if summary is not None else last.last_summary,
                last_error=error,
            )
            self._busy.release()

    def _run(self) -> SyncSummary:
        switcher = self._switcher

        # --- 정리(4단계 직전). 세지 않는다
        try:
            switcher.discard_staged_changes()
        except Exception as e:
            logger.error("동기화 전 미완료 정리(discard)에 실패해 이번 동기화를 건너뜁니다: %s", e, exc_info=True)
            raise SyncFailed(SyncStage.CLEANUP, False, None, e) from e
        try:
            switcher.purge_removed()
        except Exception as e:   # noqa: BLE001 - D-26 결정 (가): 로그만 남기고 진행
            logger.warning("동기화 전 정리(purge)에 실패했지만 계속합니다: %s", e, exc_info=True)
        if switcher.catalog_damaged is None:
            try:
                switcher.check_integrity()
            except Exception as e:   # noqa: BLE001 - 멈추면 빠져나올 길이 없다
                logger.error("동기화 전 무결성 검사에 실패했지만 계속합니다: %s", e, exc_info=True)

        # --- 4 계획 요청. 세지 않는다
        self._set_progress(stage=SyncStage.PLANNING)
        try:
            request = self._plan_request()
            plan = self._api.request_sync_plan(request)
        except Exception as e:
            logger.warning("동기화 계획을 받지 못했습니다: %s", e)
            raise SyncFailed(SyncStage.PLANNING, False, None, e) from e
        self._damage_pending = False   # 서버가 손상 보고를 받았다(요청이 실패하면 표지가 남아 다음 주기에 다시 보낸다, ISS-111)

        # --- 5~7. 여기부터 실패는 정리 뒤 분류해 센다
        stage = SyncStage.STAGING
        try:
            self._set_progress(
                stage=SyncStage.STAGING,
                full_resync=plan.full_resync,
                docs_total=len(plan.add),
                total_chunks=sum(d.chunk_count for d in plan.add),
            )
            new_collection = switcher.new_collection_name(plan.target_db_version) if plan.full_resync else None
            for doc in plan.add:
                switcher.stage_document(doc, self._pages(doc), collection=new_collection)
                self._set_progress(docs_done=self._progress.docs_done + 1)

            stage = SyncStage.RULES
            self._set_progress(stage=SyncStage.RULES)
            rules_version = self._save_rules(plan) if plan.rules is not None else None

            stage = SyncStage.SWITCHING
            self._set_progress(stage=SyncStage.SWITCHING)
            result = switcher.commit_switch(plan, new_collection=new_collection)
        except Exception as e:
            raise self._fail(stage, e) from e
        # 전환이 커밋됐으므로 보낼 보고를 곧바로 이번 값으로 바꿔 둔다. 이후 정리·보고 사이에 KeyboardInterrupt 등으로 끊겨도
        # 이전에 못 보낸 낡은 보고(이전 db_version·applied_level)가 남지 않는다(서버에는 마지막 값만 의미 있다).
        self._pending_report = SyncCompleteRequest(
            db_version=result.db_version, applied_level=result.applied_level, doc_count=result.doc_count,
        )

        # --- 8 정리. 실패해도 동기화는 성공
        self._set_progress(stage=SyncStage.PURGING)
        purge_failed = False
        try:
            switcher.purge_removed()
        except Exception as e:   # noqa: BLE001
            purge_failed = True
            logger.warning("전환 뒤 정리(purge)에 실패했습니다. 다음 정리 때 다시 지웁니다: %s", e, exc_info=True)
        damaged_after: bool | None = None
        if result.full_resync:
            try:
                damaged_after = switcher.check_integrity()
            except Exception as e:   # noqa: BLE001
                damaged_after = True
                logger.error("전체 재동기화 뒤 무결성 검사에 실패했습니다: %s", e, exc_info=True)
            if damaged_after:
                logger.warning("전체 재동기화 뒤에도 무결성 검사가 손상을 보고했습니다(고쳐지지 않은 손상).")

        # --- 9 완료 보고. 실패하면 미룬다
        self._set_progress(stage=SyncStage.REPORTING)
        reported = self._report()

        summary = SyncSummary(
            full_resync=result.full_resync,
            added=len(result.added_doc_ids),
            removed=len(result.removed_doc_ids),
            doc_count=result.doc_count,
            db_version=result.db_version,
            applied_level=result.applied_level,
            previous_applied_level=result.previous_applied_level,
            rules_version=rules_version,
            purge_failed=purge_failed,
            integrity_damaged_after=damaged_after,
            reported=reported,
        )
        logger.info(
            "%s(DB 버전 %d, 등급 %d, 문서 %d개%s)",
            summary.message(), result.db_version, result.applied_level, result.doc_count,
            ", 전체 재동기화" if result.full_resync else "",
        )
        return summary

    # ------------------------------------------------------------ 단계별 보조

    def _plan_request(self) -> SyncPlanRequest:
        """계획 요청을 만든다. 설정과 활성 컬렉션의 ACTIVE doc_id를 한 연결·한 읽기 트랜잭션에서 읽는다(같은 시점)."""
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            raw = self._settings.get_many(conn, self._SYNC_SETTING_KEYS)
            active = raw.get("active_collection") or ""
            # 활성 컬렉션이 없으면 빈 목록. list_docs에 None을 넘기면 컬렉션 조건이 빠져 다른 컬렉션의 ACTIVE까지 보고한다
            doc_ids = (
                [d.doc_id for d in self._catalog.list_docs(conn, active, LocalDocStatus.ACTIVE)] if active else []
            )
        db_version, db_bad = _parse_int(raw.get("db_version"))
        applied_level, level_bad = _parse_int(raw.get("applied_level"))
        rules_version, rules_bad = _parse_int(raw.get("rules_version"))
        fail_count, fail_bad = _parse_int(raw.get("sync_fail_count"))
        for key, bad in (("db_version", db_bad), ("applied_level", level_bad),
                         ("rules_version", rules_bad), ("sync_fail_count", fail_bad)):
            if bad:
                logger.warning("device_settings[%r]=%r는 정수가 아닙니다. 없는 값으로 봅니다.", key, raw.get(key))
        damaged = (
            self._switcher.catalog_damaged is True
            or (fail_count or 0) >= FAIL_COUNT_FOR_FULL_RESYNC
            or db_bad
            or level_bad
        )
        return SyncPlanRequest(
            db_version=db_version if db_version is not None else 0,
            doc_ids=doc_ids,
            applied_level=applied_level,
            rules_version=rules_version,
            embedding_model_id=self._embedding_model_id,
            catalog_damaged=damaged,
        )

    def _pages(self, doc: SyncDocEntry) -> Iterator[ChunkPage]:
        """문서 하나의 chunk 페이지를 받는 대로 내준다(지연 생성기, stage_document가 소비).

        offset 0부터 page_size씩, 받은 수만큼 offset을 밀고 offset >= total이면 끝. chunk 0개 문서는 offset 0 요청 한 번
        (total 0). 끝나기 전에 빈 페이지가 오면 ValueError(stage_document도 막지만 여기서도 무한히 돌지 않게 한다).
        페이지를 받을 때마다 진행률의 received_chunks를 올린다."""
        offset = 0
        while True:
            page = self._api.download_chunk_page(doc.doc_id, offset, self._page_size)
            n = len(page.items)
            if n == 0 and offset < page.total:
                raise ValueError(
                    f"문서 {doc.doc_id}의 chunk 페이지가 끝나기 전에 비었습니다(offset {offset}, total {page.total})"
                )
            self._set_progress(received_chunks=self._progress.received_chunks + n)
            yield page
            offset += n
            if offset >= page.total:
                return

    def _save_rules(self, plan: SyncPlan) -> int:
        """규칙 묶음을 받아 rules_dir/<버전>.json에 원자적으로 쓴다(같은 폴더 임시 파일 → fsync → os.replace).

        받은 묶음의 버전이 계획과 다르면 ValueError. 같은 버전 파일이 있으면 덮어쓴다(멱등). 옛 버전 파일은 지우지 않는다
        (규칙 로더는 설정의 rules_version으로 파일을 고른다). 실패하면 임시 파일을 지우고 예외를 그대로 올린다.
        쓰다가 프로세스가 죽어 남은 임시 파일(.*.tmp)은 다음 저장을 시작할 때 지운다(지우지 못하면 로그만)."""
        assert plan.rules is not None
        version = plan.rules.version
        bundle = self._api.download_rule_bundle(version)
        if bundle.version != version:
            raise ValueError(f"규칙 묶음 버전 {bundle.version}이 계획의 버전 {version}과 다릅니다")
        self._rules_dir.mkdir(parents=True, exist_ok=True)
        for leftover in self._rules_dir.glob(".*.tmp"):
            try:
                leftover.unlink()
            except OSError as e:
                logger.warning("남은 규칙 임시 파일 %s을(를) 지우지 못했습니다: %s", leftover, e)
        target = self._rules_dir / f"{version}.json"
        fd, tmp = tempfile.mkstemp(dir=self._rules_dir, prefix=f".{version}.", suffix=".tmp")
        try:
            try:
                f = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with f:
                f.write(bundle.model_dump_json().encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return version

    def _report(self) -> bool:
        """9단계 완료 보고. 보낼 요청은 전환 직후 _pending_report에 이미 두었다. 실패하면 그대로 남겨 두고 False
        (성공한 동기화를 실패로 만들지 않는다)."""
        request = self._pending_report
        assert request is not None
        try:
            self._api.report_sync_complete(request)
        except Exception as e:   # noqa: BLE001
            logger.warning("동기화 완료 보고를 보내지 못했습니다. 다음 기회에 다시 보냅니다: %s", e)
            return False
        self._pending_report = None
        return True

    def _fail(self, stage: SyncStage, error: Exception) -> SyncFailed:
        """5~7단계 실패 처리: 정리 → (세는 실패면) 카운터 +1 → SyncFailed. 정리·카운터 실패는 로그만(원래 예외를 가리지 않음)."""
        try:
            self._switcher.discard_staged_changes()
        except Exception as e:   # noqa: BLE001
            logger.error("동기화 실패 뒤 미완료 정리(discard)에도 실패했습니다: %s", e, exc_info=True)
        counted = is_counted_failure(error)
        fail_count: int | None = None
        if counted:
            try:
                fail_count = self._increment_fail_count()
            except Exception as e:   # noqa: BLE001
                logger.error("sync_fail_count를 올리지 못했습니다: %s", e, exc_info=True)
        logger.warning(
            "동기화 실패(%s): %s: %s%s", stage, type(error).__name__, error,
            f" (연속 실패 {fail_count}회)" if fail_count is not None else ("" if counted else " (실패 횟수에 세지 않음)"),
        )
        return SyncFailed(stage, counted, fail_count, error)

    def _increment_fail_count(self) -> int:
        """sync_fail_count +1을 한 트랜잭션(BEGIN IMMEDIATE)에서 읽고 쓴다. 없거나 깨졌으면 0으로 보고 1을 쓴다."""
        with self._connect() as conn:
            if conn.in_transaction:
                raise RuntimeError("이미 트랜잭션이 열린 연결입니다")
            conn.execute("BEGIN IMMEDIATE")
            current, bad = _parse_int(self._settings.get(conn, "sync_fail_count"))
            if bad:
                logger.warning("sync_fail_count가 정수가 아니어서 0으로 보고 올립니다.")
            new = (current or 0) + 1
            self._settings.set(conn, "sync_fail_count", new)
        return new
