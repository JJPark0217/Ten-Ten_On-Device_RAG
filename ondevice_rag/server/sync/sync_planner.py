"""동기화 계획 계산 (상세설계서 v4.1 5.7절, S-33). 설계: docs/S-33_plan_for_구현_설계.md.

규칙
- 인스턴스는 요청 하나가 쓰는 연결 하나에 묶인다(요청마다 새로 만든다). 연결은 ragcore.database.connect_database로
  만든 것이어야 한다(row_factory=sqlite3.Row 필요). 열린 트랜잭션이 있는 연결이면 RuntimeError.
- 쓰기가 없는 읽기 전용 호출이다. 예외: 읽기 트랜잭션을 직접 BEGIN으로 열고 rollback으로 닫는다. 이 연결 설정(DEFERRED)에서는
  BEGIN 없이는 SELECT 사이에 다른 연결의 커밋이 보여 문서 목록과 DB 버전이 어긋날 수 있다. 문서 등록은 REGISTERED 전환과
  DOC_ADDED bump를 한 커밋에서 하므로 같은 스냅샷이면 target_db_version과 목표 목록이 맞는다.
- 단말기는 device.device_id만 쓰고 레코드를 다시 읽는다(DeviceIdentity는 인증 시점 스냅샷이라 그 뒤 하향·사용 중지를 못 본다).

계획 계약(SyncPlan)
- target_db_version은 스냅샷의 서버 DB 버전, applied_level은 다시 읽은 현재 access_level이다. 어긋나면 heartbeat의
  sync_required가 꺼지지 않아 동기화가 끝없이 반복된다(S-26).
- 전체 재동기화(full_resync)면 remove는 비어 있고, 모든 add 문서의 등급은 applied_level 이하이며, add와 remove는 겹치지 않고
  각각 doc_id 중복이 없다. 단말기 commit_switch가 이를 믿으므로 반환 직전에 직접 검사한다(어기면 RuntimeError).

전체 재동기화 조건: 임베딩 모델 문자열이 정확히 같지 않음, catalog_damaged, 보유 목록 없음, 단말기 DB 버전이 서버보다 크거나
음수, 반영 등급 보고 없음. 서버 임베딩 모델 ID 설정이 없으면 SyncPlanUnavailable(없는 값과 비교하면 요청마다 전체
재동기화가 되므로).
"""
from __future__ import annotations

import logging
import sqlite3

from ondevice_rag.ragcore.domain.api_schemas import RuleRef, SyncDocEntry, SyncPlan, SyncPlanRequest
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.ragcore.domain.versions import VERSION_PATTERN, parse_rules_version
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity, DeviceSuspended
from ondevice_rag.server.documents.document_catalog_service import DocumentCatalogService
from ondevice_rag.server.storage.device_repository import DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

logger = logging.getLogger(__name__)


class SyncPlanUnavailable(Exception):
    """서버가 계획을 만들 수 없다(server_settings.embedding_model_id 없음). I-08 라우트가 503으로 바꾼다.
    단말기는 서버 5xx를 실패 횟수에 세지 않고 다음 주기에 다시 시도한다."""


def _rules_ref(settings: ServerSettingsRepository) -> RuleRef | None:
    """서버 규칙 버전(server_settings.rules_version). RuleBundleService.current_version()과 같은 parse_rules_version으로 읽는다.

    ASCII 숫자·앞자리 0 없는 1 이상의 정수만 받는다(전에는 int()라 ' 3'·'+3'·'3_0'·'007'도 읽혔다). 깨진 값은 규칙 없음(None)이며
    계획 요청마다 불리므로 warning이 아니라 debug만 남긴다(깨진 값 경고는 publish·current_version이 낸다).
    """
    raw = settings.get("rules_version")
    version = parse_rules_version(raw)
    if raw is not None and version is None:
        logger.debug("server_settings.rules_version이 규칙 버전 형식이 아니라 규칙 없음으로 본다")
    return None if version is None else RuleRef(version=version)


def _check_contract(plan: SyncPlan) -> None:
    add_ids = [d.doc_id for d in plan.add]
    if plan.full_resync and plan.remove:
        raise RuntimeError("전체 재동기화 계획의 remove는 비어 있어야 합니다")
    if len(set(add_ids)) != len(add_ids) or len(set(plan.remove)) != len(plan.remove):
        raise RuntimeError("계획의 add 또는 remove에 doc_id가 중복됩니다")
    if set(add_ids) & set(plan.remove):
        raise RuntimeError("계획의 add와 remove에 같은 doc_id가 있습니다")
    too_high = [d.doc_id for d in plan.add if d.access_level > plan.applied_level]
    if too_high:
        raise RuntimeError(f"등급이 applied_level {plan.applied_level}보다 높은 문서가 add에 있습니다: {too_high}")


class SyncPlanner:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._devices = DeviceRepository(connection)
        self._settings = ServerSettingsRepository(connection)
        self._catalog = DocumentCatalogService(connection)

    def plan_for(self, device: DeviceIdentity, report: SyncPlanRequest) -> SyncPlan:
        """단말기가 보유한 문서 목록과 서버의 목표 목록을 대조해 계획을 만든다(POST /sync/plan).

        없는 단말기는 DeviceNotRegistered(라우트는 heartbeat처럼 401 TOKEN_INVALID), 사용 중지는 DeviceSuspended(403),
        서버 임베딩 모델 ID 설정 없음은 SyncPlanUnavailable(503). wipe_required인 ACTIVE에도 정상 계획을 준다(읽기 전용).
        add는 doc_id 오름차순, remove도 오름차순이다. version 형식이 어긋난 문서는 단말기가 동기화 전체를 거절하므로
        목표에서 빼고 error 로그를 남긴다.
        """
        device_id = device.device_id
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("device_id는 비어 있지 않은 문자열이어야 합니다.")
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")
        try:
            self._connection.execute("BEGIN")
            record = self._devices.get(device_id)
            if record is None:
                raise DeviceNotRegistered(f"device_id {device_id}는 등록되어 있지 않습니다.")
            status = DeviceStatus(record.status)
            if status is DeviceStatus.SUSPENDED:
                raise DeviceSuspended("사용 중지된 단말기는 이 API를 사용할 수 없습니다.")
            if status is not DeviceStatus.ACTIVE:
                raise DeviceNotRegistered(f"device_id {device_id}는 사용 중인 단말기가 아닙니다.")
            level = record.access_level
            model = self._settings.get("embedding_model_id")
            rules = _rules_ref(self._settings)
            docs = self._catalog.registered_docs_up_to(level)   # 문서를 먼저, 버전을 나중에 읽는다(같은 스냅샷)
            version = DbVersionLedger.current_version(self._connection)
        finally:
            self._connection.rollback()
        if model is None or not model.strip():
            raise SyncPlanUnavailable("server_settings.embedding_model_id가 없어 동기화 계획을 만들 수 없습니다.")

        target: dict[int, SyncDocEntry] = {}
        for d in docs:
            if not VERSION_PATTERN.fullmatch(d.version):
                logger.error("version 형식이 어긋난 문서를 동기화 목표에서 뺍니다 doc_id=%s version=%r", d.doc_id, d.version)
                continue
            target[d.doc_id] = SyncDocEntry(doc_id=d.doc_id, doc_name=d.doc_name, version=d.version,
                                            access_level=d.access_level, chunk_count=d.chunk_count)
        held = set(report.doc_ids)
        full = (
            report.embedding_model_id != model
            or report.catalog_damaged
            or not held
            or report.db_version > version
            or report.db_version < 0
            or report.applied_level is None
        )
        if full:
            add = [target[d] for d in sorted(target)]
            remove: list[int] = []
        else:
            add = [target[d] for d in sorted(target.keys() - held)]
            remove = sorted(held - target.keys())
        rules_out = rules if rules is not None and report.rules_version != rules.version else None
        plan = SyncPlan(target_db_version=version, full_resync=full, applied_level=level,
                        add=add, remove=remove, rules=rules_out)
        _check_contract(plan)
        return plan
