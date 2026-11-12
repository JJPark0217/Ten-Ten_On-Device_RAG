"""단말기 동기화 에이전트 DeviceSyncAgent (상세설계서 6.5절, 체크리스트 D-21~23).

지금 구현된 것: DB 동기화 sync_database(D-22, 6.5절 4~9단계), 진행률 progress(D-23), 완료 보고 재전송 flush_pending_report.
연결 주기 run_connected_cycle(D-21: 워커 스레드, 트리거, 전체 삭제, 이력 업로드, 결과 수신)은 이후 항목이다. 그때 지킬 약속은
클래스 docstring의 "D-21과의 경계"에 있다.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from ondevice_rag.device.models import ServerApiError, ServerTimeout, ServerUnreachable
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

logger = logging.getLogger(__name__)

# sync_fail_count가 이 값 이상이면 다음 계획 요청에 catalog_damaged=true를 싣는다(연속 3회 실패 → 전체 재동기화)
FAIL_COUNT_FOR_FULL_RESYNC = 3

# 계획을 받은 뒤라도 세지 않는 HTTP 상태: 인증·권한(401·403), 서버가 나중에 다시 하라는 것(408·429). 5xx도 세지 않는다
_UNCOUNTED_STATUS = frozenset({401, 403, 408, 429})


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

    전제(LocalIndexSwitcher의 전제와 같다): sync_database·flush_pending_report는 동기화 워커 스레드 하나에서만 차례로
    부른다. 화면의 '지금 동기화'도 이 메서드를 직접 부르지 않고 워커에 요청한다(D-21 request(MANUAL)): 직접 부르면 오프라인
    고정·연결·단말기 상태 확인(D-21의 일)을 건너뛰고 워커와 겹친다. 겹쳐 부르면 기다리지 않고 RuntimeError(내부 잠금).
    같은 데이터 폴더를 쓰는 프로세스는 하나다. 시작 순서(2.3절)의 discard·purge·check_integrity는 워커 시작 전에 끝난다.

    D-21과의 경계(run_connected_cycle이 지킬 약속. 6.5절 1~3·10단계와 가드는 D-21, 4~9단계는 sync_database):
        - 가드: 오프라인 모드 고정이면 wipe_required일 때 2단계만, 아니면 아무것도 안 함. 연결이 끊겼으면 안 함. 단말기 상태가
          SUSPENDED면 2단계만, PENDING이면 안 함. sync_database는 이 확인을 다시 하지 않는다.
        - 2단계: switcher.wipe_all()(index_lock은 잡지 않는다. wipe_all이 직접 잡는다) → 정상 반환 뒤에만 wiped=true 완료 보고. 실패하면 보고하지 않는다.
          wipe 뒤에는 보내지 못한 완료 보고를 버린다. wipe도 이 클래스의 내부 잠금 안에서 한다.
        - 4~9단계를 도는 조건: sync_required·'지금 동기화' 트리거, heartbeat의 sync_required가 참으로 남아 있음, 시작 검사의
          손상, 프로세스 시작 뒤 첫 연결(재시작으로 사라진 완료 보고를 빈 계획으로 다시 보낸다. 실행 중의 재접속은
          flush_pending_report로 충분하다). 주기 확인은 switcher.catalog_damaged를 조건으로 보지 않는다(SyncSummary.
          integrity_damaged_after가 True인 손상을 곧바로 다시 돌면 전체 재동기화가 끝없이 반복된다).
        - SyncFailed나 integrity_damaged_after=True는 백오프(연속 n회째: n < 3이면 다음 확인 때, n ≥ 3이면 min(60·2^(n−3),
          3600)초 뒤). '지금 동기화'는 백오프를 무시한다. sync_database가 실패해도 10단계(결과 수신)는 한다.
        - 실행 중에 새 조건이 생기면 끝난 뒤 한 번 더(쌓인 트리거를 합쳐 한 번). ConnectionMonitor는 LinkStatus가 바뀔 때만
          알리므로(server_db_version 포함), DB 버전은 그대로이고 권한만 바뀐 경우를 위해 주기 확인을 둔다.
        - 10단계 판정 수신은 offline_history에 없는 record_id의 판정을 건너뛴다(PostVerificationInbox 몫).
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
    ) -> None:
        if not isinstance(page_size, int) or isinstance(page_size, bool) or page_size < 1:
            raise ValueError(f"page_size는 1 이상의 정수여야 합니다: {page_size!r}")
        if not isinstance(embedding_model_id, str) or not embedding_model_id:
            raise ValueError(f"embedding_model_id가 비어 있습니다: {embedding_model_id!r}")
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
