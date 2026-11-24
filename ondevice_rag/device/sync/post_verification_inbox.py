"""사후 검증 수신함 PostVerificationInbox (상세설계서 6.6절, 9.2절 7번, 체크리스트 P-09·P-10).

동기화 에이전트의 10단계가 pull_results()를 부른다(ResultInbox 프로토콜). 화면(ui_routes)은 unread_count·
list_for_review·acknowledge를 쓴다.

pull_results:
    device_settings의 verification_cursor(없으면 None)로 GET /api/v1/post-verifications를 부르고, 받은 판정을
    verification_inbox에 저장한 뒤 next_cursor를 같은 트랜잭션에서 저장한다. 빈 페이지가 오거나 next_cursor가 그대로면
    멈춘다(서버는 마지막 요청을 받고 앞의 것을 전달됨으로 찍는다). 한 번에 최대 max_pages 페이지.
    offline_history에 없는 record_id는 건너뛴다(전체 삭제 뒤 정지 중에 나온 판정 등. 커서는 재승인 때도 남기므로
    수신 쪽이 막는다). 저장한 건수의 합(새로 넣은 것만)을 돌려준다.
    예외: ServerUnreachable·ServerTimeout·DeviceRejected 등은 그대로 올린다(앞 페이지는 이미 커밋되어 있다).
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from ondevice_rag.ragcore.domain.api_schemas import PostVerificationPage
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.verification_inbox_repository import InboxEntry, VerificationInboxRepository

logger = logging.getLogger(__name__)

CURSOR_KEY = "verification_cursor"


class PostVerificationsApi(Protocol):
    def fetch_verification_results(self, cursor: str | None) -> PostVerificationPage: ...


class PostVerificationInbox:
    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        api: PostVerificationsApi | None,
        inbox: VerificationInboxRepository | None = None,
        settings: DeviceSettingsRepository | None = None,
        *,
        max_pages: int = 100,
    ) -> None:
        """api가 None이면 pull_results는 쓸 수 없고(RuntimeError) 화면용 메서드만 쓴다.

        connect는 OfflineHistoryUploader와 같은 `with connect() as conn:` 모양의 함수(부를 때마다 새 연결, 정상 종료면
        commit). max_pages는 1 이상 정수(아니면 ValueError)."""
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise ValueError(f"max_pages는 1 이상 정수여야 합니다: {max_pages!r}")
        self._connect = connect
        self._api = api
        self._inbox = inbox if inbox is not None else VerificationInboxRepository()
        self._settings = settings if settings is not None else DeviceSettingsRepository()
        self._max_pages = max_pages

    def pull_results(self) -> int:
        """P-09."""
        if self._api is None:
            raise RuntimeError("api 없이 만든 수신함은 결과를 받을 수 없습니다(화면용)")
        with self._connect() as conn:
            cursor = self._settings.get(conn, CURSOR_KEY)
        saved = 0
        for _ in range(self._max_pages):
            # 요청 중에는 연결을 쥐지 않는다
            page = self._api.fetch_verification_results(cursor)
            next_cursor = page.next_cursor
            # 한 페이지의 판정 저장과 커서 저장은 한 트랜잭션이다(중간에 실패하면 둘 다 남지 않아 다음에 같은 페이지를 다시 받는다)
            with self._connect() as conn:
                for result in page.results:
                    if not self._inbox.has_history(conn, result.record_id):
                        logger.info("offline_history에 없는 판정을 건너뜁니다: record_id=%r", result.record_id)
                        continue
                    if self._inbox.save(conn, result):
                        saved += 1
                if next_cursor is not None and next_cursor != cursor:
                    self._settings.set(conn, CURSOR_KEY, next_cursor)
                conn.commit()
            if not page.results or next_cursor is None or next_cursor == cursor:
                break
            cursor = next_cursor
        else:
            logger.info("사후 검증 결과를 %d페이지 받고 멈춥니다(나머지는 다음 주기에)", self._max_pages)
        return saved

    def unread_count(self) -> int:
        """P-10. 알림 배지 건수."""
        with self._connect() as conn:
            return self._inbox.unread_count(conn)

    def list_for_review(self, limit: int | None = None) -> list[InboxEntry]:
        """P-10. VerificationInboxRepository.list_for_review 순서와 limit 규칙 그대로(limit을 그대로 넘긴다)."""
        with self._connect() as conn:
            return self._inbox.list_for_review(conn, limit)

    def acknowledge(self, record_id: str) -> bool:
        """P-10. 확인 처리. 바뀌었으면 True."""
        with self._connect() as conn:
            changed = self._inbox.acknowledge(conn, record_id)
            conn.commit()
            return changed
