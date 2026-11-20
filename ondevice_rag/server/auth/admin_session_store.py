"""In-memory administrator sessions that expire after an idle timeout (default 10 minutes)."""
from __future__ import annotations

import secrets
import threading
import time


class AdminSessionStore:
    """Issue opaque session tokens and expire them after the idle timeout.

    main.create_app passes config.yaml admin.session_idle_min (T-17) converted to seconds.
    """

    def __init__(self, idle_timeout_seconds: int = 600) -> None:
        if idle_timeout_seconds <= 0:
            raise ValueError("세션 만료 시간은 양수여야 합니다.")
        self._idle_timeout = idle_timeout_seconds
        self._sessions: dict[str, float] = {}
        self._lock = threading.Lock()

    def open_session(self) -> str:
        token = secrets.token_urlsafe(32)
        expires_at = time.monotonic() + self._idle_timeout
        with self._lock:
            self._sessions[token] = expires_at
        return token

    def touch(self, token: str) -> bool:
        now = time.monotonic()
        with self._lock:
            expires_at = self._sessions.get(token)
            if expires_at is None:
                return False
            if expires_at <= now:
                self._sessions.pop(token, None)
                return False
            self._sessions[token] = now + self._idle_timeout
            return True

    def close(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
