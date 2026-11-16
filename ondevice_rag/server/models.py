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


class DeviceListResponse(ServerResponse):
    items: list[DeviceListItem]
    total: int


class VerdictCount(ServerResponse):
    verdict: str
    count: int


class PostVerificationSummary(ServerResponse):
    counts: list[VerdictCount]
    match_rate: float
    mismatch_items: list[dict]


# ---------------------------------------------------------------- Checklist S-41: server-side data objects

from typing import NamedTuple


class DocKey(NamedTuple):
    """Parsed document name/version from '<doc_name>_v<version>.pdf'."""
    doc_name: str
    version: str


@dataclass(frozen=True)
class DocSummary:
    doc_id: int
    doc_name: str
    version: str
    access_level: int
    chunk_count: int


@dataclass
class UploadBatch:
    batch_id: str
    files: list[UploadFileProgress]
    created_at: datetime


@dataclass(frozen=True)
class PageText:
    """One-based PDF page number, extracted text and distinct font sizes in points."""
    page_number: int
    text: str
    font_sizes: tuple[float, ...] = ()


@dataclass(frozen=True)
class DeviceSyncReport:
    db_version: int
    doc_ids: tuple[int, ...]
    applied_level: int | None
    rules_version: int | None
    embedding_model_id: str
    catalog_damaged: bool = False


@dataclass(frozen=True)
class ReceiveReceipt:
    accepted: tuple[str, ...] = ()
    duplicates: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgreementSummary:
    device_id: str | None
    date_from: datetime | None
    date_to: datetime | None
    total: int
    match_count: int
    mismatch_count: int
    match_rate: float
    counts: tuple[tuple[str, int], ...] = ()
