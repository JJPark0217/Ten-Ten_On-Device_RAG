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

import sqlite3
from collections.abc import Callable
from typing import Protocol

from ondevice_rag.ragcore.domain.api_schemas import PostVerificationPage
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.verification_inbox_repository import InboxEntry, VerificationInboxRepository

CURSOR_KEY = "verification_cursor"


class PostVerificationsApi(Protocol):
    def fetch_verification_results(self, cursor: str | None) -> PostVerificationPage: ...


class PostVerificationInbox:
    def __init__(
        self,
        connect: Callable[[], sqlite3.Connection],
        api: PostVerificationsApi | None,
        inbox: VerificationInboxRepository | None = None,
        settings: DeviceSettingsRepository | None = None,
        *,
        max_pages: int = 100,
    ) -> None:
        """api가 None이면 pull_results는 쓸 수 없고(RuntimeError) 화면용 메서드만 쓴다."""
        raise NotImplementedError

    def pull_results(self) -> int:
        """P-09."""
        raise NotImplementedError

    def unread_count(self) -> int:
        """P-10. 알림 배지 건수."""
        raise NotImplementedError

    def list_for_review(self, limit: int | None = None) -> list[InboxEntry]:
        """P-10. VerificationInboxRepository.list_for_review 순서."""
        raise NotImplementedError

    def acknowledge(self, record_id: str) -> bool:
        """P-10. 확인 처리. 바뀌었으면 True."""
        raise NotImplementedError
