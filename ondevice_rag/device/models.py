"""단말기 데이터 객체·예외 (상세설계서 6.1절, 6.3절, 체크리스트 D-41).

단말기 안에서만 쓰는 것을 둔다. 서버와 주고받는 약속(ErrorCode, ErrorResponse 등)은 ragcore/domain에 있다.
"""
from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import DeviceStatus


# ---------------------------------------------------------------- 예외

class ServerUnreachable(Exception):
    """서버에 연결하지 못했을 때 ServerApiClient가 던진다 (연결 거부·DNS 실패·TLS 검증 실패 등).

    DeviceQueryCoordinator는 이 예외를 받으면 오프라인 답변으로 전환한다.
    """


class ServerTimeout(Exception):
    """연결은 됐지만 요청별 제한 시간(heartbeat 2초, 일반 10초, chunk 30초) 안에 응답이 없을 때 던진다."""


class DeviceRejected(Exception):
    """서버가 403 DEVICE_SUSPENDED로 거절했을 때 ServerApiClient가 던진다 (질문 사이에 사용 중지된 경우).

    받은 쪽이 device_status를 SUSPENDED로 바꾸고 DeviceNotActive로 이어 알린다.
    """


class DeviceNotActive(Exception):
    """단말기 상태가 ACTIVE가 아니어서 질의를 받을 수 없을 때 던진다. 화면은 status에 맞는 안내 팝업을 띄운다."""

    def __init__(self, status: DeviceStatus) -> None:
        super().__init__(f"device not active: {status}")
        self.status = status   # PENDING(승인 대기) 또는 SUSPENDED(사용 중지)


class EmptyLocalIndex(Exception):
    """오프라인 답변을 해야 하는데 단말기에 동기화된 문서가 없을 때 던진다. 화면은 '단말기에 문서가 없습니다' 팝업을 띄운다."""
