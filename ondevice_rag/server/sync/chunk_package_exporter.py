"""chunk 페이지 내보내기 (상세설계서 v4.1 5.7절, S-34). 설계: docs/S-34_export_page_구현_설계.md.

규칙
- 인스턴스는 요청 하나가 쓰는 연결 하나에 묶인다(요청마다 새로 만든다). 연결은 ragcore.database.connect_database로 만든
  것이어야 한다(row_factory=sqlite3.Row 필요). 열린 트랜잭션이 있는 연결이면 RuntimeError. vector_store는 앱이 함께 쓴다.
- 쓰기가 없는 읽기 호출이다. SQLite 읽기는 BEGIN으로 직접 열고 rollback으로 닫으며, 느릴 수 있는 Vector DB 읽기는
  트랜잭션 밖에서 한다: ① 확인 → ② Vector DB 읽기 → ③ 같은 확인을 다시(②가 도는 사이 삭제·하향된 문서의 chunk를 보내지
  않게 한다). ③ 뒤 응답이 나가기 전의 아주 짧은 창은 어떤 설계로도 남는다.
- 권한은 그 요청에서 다시 읽은 현재 access_level로 확인한다(device.access_level·applied_level·계획 시점 등급이 아님).
  하향이 단말기에 반영되려면 이 약속이 필요하다(S-24→S-26→S-27→S-34→P-08).
- 단말기는 device.device_id만 쓴다. 없는 단말기는 DeviceNotRegistered(라우트가 401 TOKEN_INVALID), 사용 중지는
  DeviceSuspended(403). wipe_required인 ACTIVE에도 정상 응답한다.

거절 응답 코드(체크리스트 S-34의 미정 사항을 정한 것)
- 문서가 없음·PROCESSING·DELETING·단말기 등급 밖은 모두 ChunkNotAvailable이고 라우트가 404 NOT_FOUND로 답한다. 메시지도 하나다.
  단말기는 404를 세는 실패로 처리하지만 401·403처럼 주기가 멈추지 않고 다음 주기에 새 계획(하향 문서는 remove)을 받는다.
  등급이 낮은 단말기에 문서의 존재·삭제 중 여부를 알리지 않는다(NFR-12). 409는 관리자 삭제 충돌 전용이라 쓰지 않는다.
- chunk가 약속을 어기면(ChunkDataInvalid, 라우트가 500) 잘못된 chunk를 단말기에 보내지 않는다.

입력: doc_id는 1 이상 int, offset은 0 이상 int, limit은 1 이상 int(bool·float 불가). 위반은 ValueError(라우트가 422).
limit이 max_limit을 넘으면 거절하지 않고 max_limit으로 줄인다(단말기 page_size에 상한이 없고 422는 센 실패라 거절하면 모든
동기화가 영구 실패한다. 단말기는 받은 개수만큼 offset을 밀므로 짧은 페이지는 정상이다). 응답의 offset은 요청값 그대로다.
"""
from __future__ import annotations

import base64
import gzip
import logging
import sqlite3

import numpy as np

from ondevice_rag.ragcore.domain.api_schemas import ChunkItem, ChunkPage
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.ragcore.domain.versions import VERSION_PATTERN
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity, DeviceSuspended
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.document_repository import DocumentRepository, DocumentState

logger = logging.getLogger(__name__)

MAX_PAGE_LIMIT = 1000
DEFAULT_COLLECTION = "manual_chunks"        # ingestion_worker가 chunk를 넣는 서버 컬렉션
NOT_AVAILABLE_MESSAGE = "문서를 내려받을 수 없습니다."
L2_TOLERANCE = 1e-3


class ChunkNotAvailable(Exception):
    """줄 수 없는 문서(없음·PROCESSING·DELETING·단말기 등급 밖). 라우트가 404 NOT_FOUND로 바꾼다. 사유를 구분하지 않는다."""


class ChunkDataInvalid(Exception):
    """저장된 chunk가 전송 약속을 어긴다(데이터 이상). 라우트가 500으로 바꾼다. 단말기에는 아무것도 보내지 않는다."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def encode_page_gzip(page: ChunkPage) -> bytes:
    """ChunkPage를 gzip JSON 본문으로 만든다. 라우트(I-09)는 Content-Encoding: gzip, Content-Type: application/json으로 보낸다.
    단말기는 그 헤더가 있을 때만 읽는다(ISS-021). mtime=0이라 같은 입력이면 같은 바이트다."""
    return gzip.compress(page.model_dump_json().encode("utf-8"), compresslevel=6, mtime=0)


class ChunkPackageExporter:
    def __init__(
        self,
        connection: sqlite3.Connection,
        vector_store,
        *,
        collection: str = DEFAULT_COLLECTION,
        max_limit: int = MAX_PAGE_LIMIT,
    ) -> None:
        self._connection = connection
        self._vector_store = vector_store
        self._collection = collection
        self._max_limit = max_limit
        self._devices = DeviceRepository(connection)
        self._documents = DocumentRepository(connection)

    def export_page(self, device: DeviceIdentity, doc_id: int, offset: int, limit: int) -> ChunkPage:
        """문서 하나의 chunk를 offset번째부터 최대 limit개(chunk_seq 순) 내보낸다(GET /sync/documents/{doc_id}/chunks)."""
        device_id = device.device_id
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("device_id는 비어 있지 않은 문자열이어야 합니다.")
        if not _is_int(doc_id) or doc_id < 1:
            raise ValueError("doc_id는 1 이상의 정수여야 합니다.")
        if not _is_int(offset) or offset < 0:
            raise ValueError("offset은 0 이상의 정수여야 합니다.")
        if not _is_int(limit) or limit < 1:
            raise ValueError("limit은 1 이상의 정수여야 합니다.")
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")
        limit = min(limit, self._max_limit)

        doc = self._check(device_id, doc_id)
        total = doc.chunk_count
        if offset >= total:
            return ChunkPage(doc_id=doc_id, offset=offset, total=total, items=[])
        if not VERSION_PATTERN.fullmatch(doc.version):
            self._invalid(doc_id, None, f"version 형식이 어긋남 {doc.version!r}")

        rows = self._vector_store.export_chunks_of_document(doc_id, offset, limit, self._collection)
        doc = self._check(device_id, doc_id)         # 재확인: 거절이면 읽은 chunk를 버린다
        expected = min(limit, total - offset)
        if len(rows) != expected:
            self._invalid(doc_id, None, f"chunk 수가 맞지 않음 expected={expected} actual={len(rows)} offset={offset}")
        items = self._to_items(doc, offset, rows)
        return ChunkPage(doc_id=doc_id, offset=offset, total=total, items=items)

    # ------------------------------------------------------------------ 내부

    def _check(self, device_id: str, doc_id: int) -> DocumentState:
        """단말기·문서를 한 스냅샷에서 읽고 줄 수 있는지 판단한다."""
        try:
            self._connection.execute("BEGIN")
            record = self._devices.get(device_id)
            doc = self._documents.get(doc_id)
        finally:
            self._connection.rollback()
        if record is None:
            raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
        status = DeviceStatus(record.status)
        if status is DeviceStatus.SUSPENDED:
            raise DeviceSuspended("사용 중지된 단말기는 이 API를 사용할 수 없습니다.")
        if status is not DeviceStatus.ACTIVE:
            raise DeviceNotRegistered(f"device_id {device_id}는 사용 중인 단말기가 아닙니다.")
        if (
            doc is None
            or doc.status != "REGISTERED"
            or record.access_level is None
            or doc.access_level > record.access_level
        ):
            raise ChunkNotAvailable(NOT_AVAILABLE_MESSAGE)
        return doc

    @staticmethod
    def _invalid(doc_id: int, chunk_id: str | None, reason: str) -> None:
        logger.error("chunk 전송 약속 위반 doc_id=%s chunk_id=%s: %s", doc_id, chunk_id, reason)
        raise ChunkDataInvalid(f"문서 {doc_id}의 chunk가 전송 약속을 어깁니다: {reason}")

    def _to_items(self, doc: DocumentState, offset: int, rows: list) -> list[ChunkItem]:
        items: list[ChunkItem] = []
        dim: int | None = None
        for i, r in enumerate(rows):
            cid = getattr(r, "chunk_id", None)
            if r.doc_id != doc.doc_id:
                self._invalid(doc.doc_id, cid, f"doc_id 불일치 {r.doc_id}")
            if (r.doc_name, r.version, r.access_level) != (doc.doc_name, doc.version, doc.access_level):
                self._invalid(doc.doc_id, cid, "doc_name·version·access_level이 문서 행과 다름")
            if r.chunk_seq != offset + i:
                self._invalid(doc.doc_id, cid, f"chunk_seq {r.chunk_seq}, 기대 {offset + i}")
            try:
                vec = np.asarray(r.embedding, dtype=np.float64)
            except (TypeError, ValueError):
                self._invalid(doc.doc_id, cid, "embedding을 숫자 배열로 읽을 수 없음")
            if vec.ndim != 1 or vec.size == 0:
                self._invalid(doc.doc_id, cid, f"embedding 모양이 잘못됨 {vec.shape}")
            if not np.all(np.isfinite(vec)):
                self._invalid(doc.doc_id, cid, "embedding에 nan·inf가 있음")
            if abs(float(np.linalg.norm(vec)) - 1.0) > L2_TOLERANCE:
                self._invalid(doc.doc_id, cid, "embedding이 L2 정규화되어 있지 않음")
            if dim is None:
                dim = vec.size
            elif vec.size != dim:
                self._invalid(doc.doc_id, cid, f"embedding 차원 불일치 {vec.size} != {dim}")
            encoded = base64.b64encode(vec.astype("<f4").tobytes()).decode("ascii")
            try:
                items.append(ChunkItem(
                    chunk_id=r.chunk_id, text=r.text, doc_id=r.doc_id, doc_name=r.doc_name, version=r.version,
                    page=r.page, section=r.section, access_level=r.access_level, equipment=r.equipment,
                    chunk_seq=r.chunk_seq, embedding=encoded,
                ))
            except ValueError as e:
                self._invalid(doc.doc_id, cid, f"항목 형식 오류: {e}")
        return items
