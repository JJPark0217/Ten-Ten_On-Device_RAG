"""Server-only response and internal models.

Public server/device contracts shared by both packages stay in ragcore/domain.
The management-screen list responses below are intentionally server-local because
the design document leaves their exact fields to the implementation team.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ConfigDict


@dataclass(frozen=True)
class PasswordChangeResult:
    success: bool
    reason: str | None = None


class ServerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DocumentListItem(ServerResponse):
    doc_id: int
    doc_name: str
    version: str
    access_level: int
    equipment: str
    status: str
    chunk_count: int
    uploaded_at: datetime
    registered_at: datetime | None = None


class DocumentListResponse(ServerResponse):
    items: list[DocumentListItem]
    total: int


class UploadFileProgress(ServerResponse):
    file_name: str
    progress_percent: float
    status: str
    result: str | None = None
    reason: str | None = None


class UploadBatchResponse(ServerResponse):
    batch_id: str
    files: list[UploadFileProgress]
    success_count: int
    duplicate_count: int
    failure_count: int
    completed: bool


class DeviceListItem(ServerResponse):
    device_id: str
    device_name: str | None = None
    status: str
    access_level: int | None = None
    sync_pending: bool
    last_seen_at: datetime | None = None
    synced_db_version: int | None = None
    pending_verification_count: int
    credential_pickup_pending: bool = False      # 토큰을 아직 내주지 않음(승인 직후·재설정 뒤)
    credential_pickup_unconfirmed: bool = False  # ACTIVE, 토큰을 내줬으나 heartbeat 기록 없음(I-34)


class DeviceListResponse(ServerResponse):
    items: list[DeviceListItem]
    total: int


# ---------------------------------------------------------------- Checklist S-41: server-side data objects

from typing import NamedTuple


class DocKey(NamedTuple):
    """Parsed document name/version from '<doc_name>_v<version>.pdf'."""
    doc_name: str
    version: str
