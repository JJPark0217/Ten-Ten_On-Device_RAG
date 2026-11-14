"""Administrator password management (상세설계서 v3 5.2절)."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading

from ondevice_rag.server.models import PasswordChangeResult
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository

_PBKDF2_ITERATIONS = 200_000
_SALT_BYTES = 16
_PASSWORD_PATTERN = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z\d]{8,}$")


class AdminAuthService:
    """Set, verify, and change the single local administrator password."""

    def __init__(self, settings: ServerSettingsRepository) -> None:
        self._settings = settings
        self._lock = threading.RLock()

    @staticmethod
    def is_valid_password(password: str) -> bool:
        """The design requires at least 8 characters containing English letters and digits."""
        return bool(_PASSWORD_PATTERN.fullmatch(password))

    def is_initialized(self) -> bool:
        return (
            self._settings.get("admin_password_hash") is not None
            and self._settings.get("admin_password_salt") is not None
        )

    def initialize_password(self, new_password: str) -> None:
        with self._lock:
            self._initialize_password(new_password)

    def _initialize_password(self, new_password: str) -> None:
        if self.is_initialized():
            raise RuntimeError("관리자 암호가 이미 설정되어 있습니다.")
        if not self.is_valid_password(new_password):
            raise ValueError("암호는 영문과 숫자를 포함해 8자 이상이어야 합니다.")
        self._store_password(new_password)

    def verify_password(self, password: str) -> bool:
        with self._lock:
            return self._verify_password(password)

    def _verify_password(self, password: str) -> bool:
        stored_hash = self._settings.get("admin_password_hash")
        stored_salt = self._settings.get("admin_password_salt")
        if not stored_hash or not stored_salt:
            return False
        try:
            salt = bytes.fromhex(stored_salt)
            expected = bytes.fromhex(stored_hash)
        except ValueError:
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            _PBKDF2_ITERATIONS,
        )
        return hmac.compare_digest(actual, expected)

    def change_password(
        self,
        current_password: str,
        new_password: str,
        confirm_password: str,
    ) -> PasswordChangeResult:
        with self._lock:
            return self._change_password(current_password, new_password, confirm_password)

    def _change_password(
        self,
        current_password: str,
        new_password: str,
        confirm_password: str,
    ) -> PasswordChangeResult:
        if not self.verify_password(current_password):
            return PasswordChangeResult(False, "CURRENT_PASSWORD_MISMATCH")
        if new_password != confirm_password:
            return PasswordChangeResult(False, "PASSWORD_CONFIRMATION_MISMATCH")
        if not self.is_valid_password(new_password):
            return PasswordChangeResult(False, "PASSWORD_POLICY_VIOLATION")
        self._store_password(new_password)
        return PasswordChangeResult(True)

    def _store_password(self, password: str) -> None:
        salt = secrets.token_bytes(_SALT_BYTES)
        password_hash = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            _PBKDF2_ITERATIONS,
        )
        self._settings.set("admin_password_hash", password_hash.hex())
        self._settings.set("admin_password_salt", salt.hex())
