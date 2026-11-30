"""단말기 App 조립과 시작 (체크리스트 D-40·R-04·R-05·R-06, 상세설계서 1.3·2.2·2.3·3.4·7.5·7.6절).

공통 코어 조립(D-40)과 단말기 실행 단위(R-04: 자원 모니터·연결 모니터·질의 워커·동기화 워커), 시작 순서(R-06),
127.0.0.1에만 여는 로컬 웹 서버(R-05)를 한곳에서 맞춘다. 다른 모듈의 문서에 "조립(D-40)에서 이렇게 잇는다"고
적힌 약속을 여기서 지킨다(아래 '지키는 약속'). 실행: `python -m ondevice_rag.device.main`.

시작 순서 (2.3절, DeviceApp.start):
    ① 설정·저장소 열기, 식별 정보 생성
       데이터 기준 폴더(paths.data_root) 아래 db/·chroma/·rules/·logs/app/을 만들고, device.sqlite3에 스키마를 적용한 뒤
       파일 권한을 600으로 둔다(T-04, POSIX만). DeviceIdentityStore.ensure_identity()로 device_id·등록 비밀값을 만든다.
    ② 임베딩 모델·위험도 분류기·sLLM 적재와 공통 코어 조립(D-40). 분류기는 선택 부품이다(모델 파일이 없으면 키워드
       규칙만으로 판정, 4.3절)
    ③ LocalIndexSwitcher.discard_staged_changes → purge_removed → check_integrity. 셋은 따로 예외를 처리해 하나가
       실패해도 나머지를 돈다. check_integrity 결과(catalog_damaged)는 동기화 워커가 다음 계획 요청에 싣는다
    ④ 자원 모니터 시작, 연결 모니터 시작(오프라인 모드 고정으로 켰으면 연결 모니터는 시작하지 않는다)
    ⑤ 화면 API(UiEndpoints)를 만들고 동기화 워커를 시작한다(연결·고정·단말기 상태는 워커의 가드가 거른다).
       웹 서버는 run()이 127.0.0.1:device.ui_port로 연다(R-05). run()은 FastAPI·uvicorn이 있는지 시작 전에 확인한다
    어느 단계에서든 실패하면 시작한 것을 거꾸로 멈추고 DeviceStartError(단계 번호 포함)를 올린다.

지키는 약속 (각 모듈 문서·PR 설명·이슈 기록):
    - LlamaCppEngine(cancel_requested=coordinator.cancel_requested) (D-20·C-31, PR #19). 엔진이 코디네이터보다 먼저
      만들어지므로 CancelLink로 나중에 잇는다
    - LlamaCppEngine(on_generation_end=AdaptiveRuntimeController.mark_generation_finished) (D-02·C-30, PR #7·#10)
    - 엔진의 model_id는 파일 이름이 아니라 models.device_llm 값 (config.yaml 주석)
    - 질문 처리와 동기화가 같은 LocalIndexSwitcher(같은 index_lock)를 쓴다 (D-31, LocalIndexSwitcher·DeviceSyncAgent 문서)
    - 실제 앱의 LocalIndexSwitcher에는 vector_store를 넘긴다 (LocalIndexSwitcher 문서)
    - 원문 창(UiEndpoints source_text)은 같은 vector_store·index_lock으로 활성 컬렉션의 본문을 읽는다 (ISS-133,
      SourceTextLookup 문서)
    - DeviceSyncAgent settle_s = heartbeat 간격 + TIMEOUT_HEARTBEAT + 3초, ConnectionMonitor와 같은 설정값에서 계산
      (DeviceSyncAgent 문서). embedding_model_id는 단말기 임베더의 model_id
    - 연결 모니터와 신원 저장소(토큰 재저장)에는 DB 대기 시간이 짧은 연결을 넘긴다 (ConnectionMonitor 문서, ISS-075)
    - https 서버는 고정 인증서(PEM) 하나만 넣은 SSLContext로 신뢰한다 (1.4절, A-05). ServerApiClient 문서는 verify에
      경로를 넘긴다고 적었지만 httpx는 SSLContext도 받는다(경로 문자열은 httpx 0.28에서 deprecated). http는 기본으로
      거절하고 개발용 --allow-insecure-http로만 받는다
    - 모니터·ARC를 만들기 전에 DB를 먼저 열어 초기화한다 (DeviceSettingsView 문서)
    - 연결 모니터를 시작하기 전에 ensure_identity()를 부른다 (ISS-007)
    - httpx 로거는 WARNING으로 올린다 (요청마다 INFO 로그가 쌓이지 않게, ISS-076)
    - ServerApiClient(token_provider=신원 저장소의 토큰) (DeviceIdentityStore 문서). 고정 인증서는 tls.pinned_cert_path
    - 화면: QueryWorker(coordinator, snapshot=presenter.snapshot), UiEndpoints(sync=동기화 워커), 127.0.0.1 (ISS-139)
    - 답변 검증기는 answer_check.device로 고른다: NONE(기본 구현) → PassThroughAnswerChecker, RECHECK → 검증 확장
      OfflineAnswerRechecker (D-40, 3.4절)

공통 코어 연결 (D-40, 11-16 PR #31·#42 머지 뒤):
    QueryPipeline(C-20)에 임베딩·Vector DB·sLLM·답변 검증기·위험도 분류기를 넣고, 처리 주체 DEVICE·설정 원본·데이터 기준
    폴더(처리 로그 logs/query-YYYYMMDD.jsonl, C-24·D-39)를 넘긴다. 이 파이프라인을 규칙 적재 포장 RuleAwarePipeline(D-21)으로
    감싸, 데이터 폴더의 동기화 규칙(var/rules/<버전>.json) → 프로그램 폴더에 함께 설치된 가장 큰 번호의 rules/v<N>.json → 내장 기본 키워드
    순으로 쓴다. 운용 모드·전환 여부·질문 시각·진행 단계·취소·device_id는 질문마다 coordinator가 run()에 넘긴다
    (ISS-125, ISS-162).
    부품 모듈이 없거나 D-40이 가정한 생성 방법과 다르면 MissingComponent를 낸다. 기본은 그때 시작을 멈춘다. 개발·시연용으로
    allow_missing_core=True(--allow-missing-core)를 주면 빠진 부품 없이 시작한다: 단말기 답변(오프라인 처리)은 처리 실패로
    끝나고, Vector DB가 없으면 시작 정리를 건너뛰고 동기화 워커를 시작하지 않는다(동기화·전체 삭제를 할 수 없음). 내부망
    질문(서버 답변)과 화면·상태 표시는 동작한다. 빠진 부품은 시작할 때 WARNING으로 알린다. 생성 방법 가정은 ISS-141.
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import logging
import logging.handlers
import math
import numbers
import os
import signal
import sqlite3
import ssl
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml

from ondevice_rag.device.query.device_query_coordinator import SERVER_TIMEOUT_S, DeviceQueryCoordinator
from ondevice_rag.device.query.query_progress import QueryProgress
from ondevice_rag.device.verification.recheck_config import RecheckConfig, RecheckConfigError
from ondevice_rag.device.query.query_summary_log import QuerySummaryLog
from ondevice_rag.device.query.rule_aware_pipeline import RuleAwarePipeline, RulesVersionSetting
from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore
from ondevice_rag.device.remote.server_api_client import TIMEOUT_HEARTBEAT, ServerApiClient
from ondevice_rag.device.runtime.adaptive_runtime_controller import AdaptiveRuntimeController
from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
from ondevice_rag.device.runtime.psutil_system_sensor import PsutilSystemSensor
from ondevice_rag.device.runtime.resource_monitor import ResourceMonitor
from ondevice_rag.device.runtime.system_sensor import SystemSensor
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsView
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync.offline_history_uploader import OfflineHistoryUploader
from ondevice_rag.device.sync.post_verification_inbox import PostVerificationInbox
from ondevice_rag.device.sync.device_rule_store import DeviceRuleStore
from ondevice_rag.device.sync.device_sync_agent import DeviceSyncAgent
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.device.ui.device_status_presenter import DeviceStatusPresenter
from ondevice_rag.device.ui.source_text_lookup import SourceTextLookup
from ondevice_rag.device.ui.ui_routes import QueryWorker, UiEndpoints
from ondevice_rag.ragcore.config import load_config
from ondevice_rag.ragcore.database import database_connection
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX
from ondevice_rag.ragcore.domain.enums import ProcessedBy
from ondevice_rag.ragcore.domain.objects import QueryResult, ResourceSnapshot, SearchScope

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "config"
SCHEMA_PATH = Path(__file__).resolve().parent / "storage" / "schema.sql"

DB_TIMEOUT_S = 10.0             # 일반 연결의 busy_timeout(ragcore.database 기본값과 같다)
MONITOR_DB_TIMEOUT_S = 2.0      # 연결 모니터가 쓰는 연결. heartbeat 주기(5초)를 DB 대기로 넘기지 않게 짧게 둔다(ISS-075)
SETTLE_MARGIN_S = 3.0           # DeviceSyncAgent settle_s = heartbeat 간격 + TIMEOUT_HEARTBEAT + 이 여유
ANSWER_CHECK_MODES = ("NONE", "RECHECK")
UI_HOST = "127.0.0.1"           # R-05: 로컬 화면은 이 주소에만 연다


class DeviceConfigError(ValueError):
    """설정값이 없거나 형식이 틀렸다. 어떤 키인지 메시지에 담는다."""


class MissingComponent(RuntimeError):
    """조립에 필요한 부품이 아직 없거나(빈 모듈·설치 안 됨), D-40이 가정한 생성 방법과 다르다."""

    def __init__(self, component: str, detail: str) -> None:
        super().__init__(f"{component}: {detail}")
        self.component = component
        self.detail = detail


class DeviceStartError(RuntimeError):
    """시작 순서(2.3절)의 한 단계가 실패했다. step은 1~5."""

    def __init__(self, step: int, message: str) -> None:
        super().__init__(f"단말기 시작 {step}단계 실패: {message}")
        self.step = step


# ---------------------------------------------------------------- 설정

def _section(cfg: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = cfg.get(name)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise DeviceConfigError(f"{name}은(는) YAML 객체여야 합니다: {value!r}")
    return value


def _positive_number(value: object, key: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 < value < math.inf):
        raise DeviceConfigError(f"{key}는 0보다 큰 유한한 수여야 합니다: {value!r}")
    return float(value)


def _positive_int(value: object, key: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DeviceConfigError(f"{key}는 1 이상의 정수여야 합니다: {value!r}")
    return value


def _upload_batch(value: object) -> int:
    """sync.upload_batch. 서버가 한 번에 받는 최대치(OFFLINE_UPLOAD_MAX, 8.2절)를 넘으면 매 업로드가 422가 되므로 시작 때 막는다."""
    size = _positive_int(value, "sync.upload_batch", OFFLINE_UPLOAD_MAX)
    if size > OFFLINE_UPLOAD_MAX:
        raise DeviceConfigError(f"sync.upload_batch는 {OFFLINE_UPLOAD_MAX} 이하여야 합니다: {value!r}")
    return size


def _text(value: object, key: str, default: str | None = None) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise DeviceConfigError(f"{key}는 비어 있지 않은 문자열이어야 합니다: {value!r}")
    return value.strip()


def _bounds(value: object, key: str, default: tuple[float, float]) -> tuple[float, float]:
    """resource.* 경계 [보통 시작, 위험 시작]. 둘 다 수이고 앞이 뒤보다 작아야 한다."""
    if value is None:
        return default
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value)
            or not value[0] < value[1]):
        raise DeviceConfigError(f"{key}는 [보통 시작, 위험 시작] 두 수(앞이 작음)여야 합니다: {value!r}")
    return float(value[0]), float(value[1])


def _path(value: object, key: str, base: Path) -> Path | None:
    text = _text(value, key)
    if text is None:
        return None
    path = Path(text).expanduser()
    return path if path.is_absolute() else (base / path)


def single_file(path: Path, suffixes: tuple[str, ...], what: str) -> Path:
    """설정 경로가 파일이면 그 파일, 폴더면 그 안에서 suffixes로 끝나는 파일 하나(config.local.example.yaml은 폴더를 적는다).

    없으면 FileNotFoundError, 폴더에 맞는 파일이 하나가 아니면 ValueError(어느 것을 쓸지 정할 수 없다)."""
    if path.is_file():
        return path
    if not path.is_dir():
        raise FileNotFoundError(f"{what} 경로가 없습니다: {path}")
    found = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in suffixes)
    if len(found) != 1:
        raise ValueError(f"{path}에서 {what}을(를) 하나로 정할 수 없습니다({'·'.join(suffixes)} 파일 {len(found)}개)")
    return found[0]


@dataclass(frozen=True)
class DevicePaths:
    """데이터 기준 폴더(7.6절) 아래 단말기가 쓰는 경로."""

    data_root: Path

    @property
    def db(self) -> Path:
        return self.data_root / "db" / "device.sqlite3"

    @property
    def chroma(self) -> Path:
        return self.data_root / "chroma"

    @property
    def rules(self) -> Path:
        return self.data_root / "rules"

    @property
    def logs(self) -> Path:
        return self.data_root / "logs"

    def create(self) -> None:
        for folder in (self.db.parent, self.chroma, self.rules, self.logs / "app"):
            folder.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class DeviceConfig:
    """단말기가 쓰는 설정값(7.5절). from_mapping이 load_config 결과를 검사해 만든다.

    상대 경로(paths.data_root, models.*_path, tls.pinned_cert_path)는 base_dir 기준이다. 기본과 run()은 프로그램
    폴더(저장소 최상위, PROJECT_ROOT)를 쓴다. --config-dir로 설정 폴더를 옮겨도 데이터 폴더는 따라 움직이지 않는다.
    """

    server_url: str
    paths: DevicePaths
    device_llm_id: str
    embedding_id: str
    ui_port: int | None = None
    heartbeat_interval_s: float = 5.0
    server_timeout_s: float = SERVER_TIMEOUT_S
    page_size: int = 200
    upload_batch: int = OFFLINE_UPLOAD_MAX   # sync.upload_batch(7.5절). 오프라인 이력 업로드 1회 건수, 1~OFFLINE_UPLOAD_MAX
    answer_check: str = "NONE"
    recheck: RecheckConfig | None = None   # answer_check.device가 RECHECK일 때만 읽는다(V-14). NONE이면 None
    device_llm_path: Path | None = None
    embedding_path: Path | None = None
    risk_classifier_path: Path | None = None
    pinned_cert_path: Path | None = None
    cpu_bounds: tuple[float, float] = (60.0, 85.0)
    ram_bounds: tuple[float, float] = (70.0, 85.0)
    temp_bounds: tuple[float, float] = (65.0, 75.0)
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)   # 파이프라인 부품이 쓸 원본

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any], *, base_dir: Path = PROJECT_ROOT) -> DeviceConfig:
        if not isinstance(cfg, Mapping):
            raise DeviceConfigError("설정의 최상위 값은 YAML 객체여야 합니다")
        device, sync, models = _section(cfg, "device"), _section(cfg, "sync"), _section(cfg, "models")
        paths, tls, resource = _section(cfg, "paths"), _section(cfg, "tls"), _section(cfg, "resource")
        check = _section(cfg, "answer_check")

        server_url = _text(device.get("server_url"), "device.server_url")
        if server_url is None:
            raise DeviceConfigError("device.server_url이 없습니다. config/config.local.yaml에 서버 주소를 적어 주세요")
        if not server_url.startswith(("http://", "https://")):
            raise DeviceConfigError(f"device.server_url은 http:// 또는 https://로 시작해야 합니다: {server_url!r}")
        port = device.get("ui_port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
            raise DeviceConfigError(f"device.ui_port는 1~65535의 정수여야 합니다: {port!r}")
        answer_check = _text(check.get("device"), "answer_check.device", "NONE").upper()
        if answer_check not in ANSWER_CHECK_MODES:
            raise DeviceConfigError(f"answer_check.device는 {'·'.join(ANSWER_CHECK_MODES)} 중 하나여야 합니다: "
                                    f"{check.get('device')!r}")
        try:   # 틀린 recheck 설정은 모델을 읽기 전에 시작을 멈춘다. NONE이면 읽지 않는다
            recheck = RecheckConfig.from_mapping(cfg) if answer_check == "RECHECK" else None
        except RecheckConfigError as error:
            raise DeviceConfigError(str(error)) from error
        llm_id = _text(models.get("device_llm"), "models.device_llm")
        embedding_id = _text(models.get("embedding"), "models.embedding")
        if llm_id is None or embedding_id is None:
            raise DeviceConfigError("models.device_llm과 models.embedding(모델 식별자)이 있어야 합니다")
        data_root = _path(paths.get("data_root"), "paths.data_root", base_dir) or (base_dir / "var")
        return cls(
            server_url=server_url,
            paths=DevicePaths(data_root),
            device_llm_id=llm_id,
            embedding_id=embedding_id,
            ui_port=port,
            heartbeat_interval_s=_positive_number(device.get("heartbeat_interval_s"), "device.heartbeat_interval_s", 5.0),
            server_timeout_s=_positive_number(device.get("server_timeout_s"), "device.server_timeout_s",
                                              SERVER_TIMEOUT_S),
            page_size=_positive_int(sync.get("page_size"), "sync.page_size", 200),
            upload_batch=_upload_batch(sync.get("upload_batch")),
            answer_check=answer_check,
            recheck=recheck,
            device_llm_path=_path(models.get("device_llm_path"), "models.device_llm_path", base_dir),
            embedding_path=_path(models.get("embedding_path"), "models.embedding_path", base_dir),
            risk_classifier_path=_path(models.get("risk_classifier_path"), "models.risk_classifier_path", base_dir),
            pinned_cert_path=_path(tls.get("pinned_cert_path"), "tls.pinned_cert_path", base_dir),
            cpu_bounds=_bounds(resource.get("cpu_percent"), "resource.cpu_percent", (60.0, 85.0)),
            ram_bounds=_bounds(resource.get("ram_percent"), "resource.ram_percent", (70.0, 85.0)),
            temp_bounds=_bounds(resource.get("cpu_temp_c"), "resource.cpu_temp_c", (65.0, 75.0)),
            raw=dict(cfg),
        )

    @property
    def settle_s(self) -> float:
        """DeviceSyncAgent settle_s: 커밋 직전에 떠난 heartbeat의 낡은 sync_required로 한 번 더 돌지 않게 기다리는 시간."""
        return self.heartbeat_interval_s + TIMEOUT_HEARTBEAT + SETTLE_MARGIN_S


# ---------------------------------------------------------------- DB 연결

class SqliteConnector:
    """`with connector() as conn:` 모양의 연결 함수(정상 종료면 commit, 예외면 rollback하고 닫음).

    timeout은 busy_timeout(초)이다. 같은 DB에 대기 시간이 다른 연결 함수를 여럿 둘 수 있게 객체로 둔다."""

    def __init__(self, path: Path, timeout: float = DB_TIMEOUT_S) -> None:
        self.path = Path(path)
        self.timeout = timeout

    @contextmanager
    def __call__(self) -> Iterator[sqlite3.Connection]:
        with database_connection(self.path, timeout=self.timeout) as conn:
            yield conn


def open_device_database(paths: DevicePaths, *, posix: bool | None = None) -> None:
    """2.3절 1단계: 폴더를 만들고 스키마를 적용한 뒤 DB 파일 권한을 600으로 둔다(T-04, 등록 비밀값·토큰이 들어 있다).

    스키마는 CREATE … IF NOT EXISTS라 몇 번 적용해도 된다. Windows는 POSIX 권한이 없어 권한 설정을 건너뛴다.
    posix는 권한을 걸지 정하는 값이고, 주지 않으면 지금 OS(os.name)를 따른다. 시험은 os.name을 바꾸는 대신 이 값을
    넘겨 두 분기를 본다(os.name을 바꾸면 Python 3.11의 Path가 다른 OS의 경로를 만들려다 실패한다, ISS-190)."""
    if posix is None:
        posix = os.name == "posix"
    paths.create()
    initialize_database(paths.db, SCHEMA_PATH, timeout=DB_TIMEOUT_S)
    if posix:
        for suffix in ("", "-wal", "-shm"):
            target = Path(str(paths.db) + suffix)
            if target.exists():
                os.chmod(target, 0o600)
        # 스키마 이관 전 백업(<db>.bak-v<버전>, ISS-178)에도 등록 비밀값·토큰이 그대로 있다(T-04)
        for backup in Path(paths.db).parent.glob(Path(paths.db).name + ".bak-v*"):
            os.chmod(backup, 0o600)


# ---------------------------------------------------------------- 공통 코어 부품 (D-40)

class _Pipeline(Protocol):
    def run(self, question: str, scope: SearchScope, resource: ResourceSnapshot | None) -> QueryResult: ...


@dataclass(frozen=True)
class CoreParts:
    """QueryPipeline을 만들 때 넘기는 것(1.3절 원칙 1: 단말기에서 달라지는 것은 LLM·답변 검증기뿐이다).

    검색 범위(scope)와 자원 상태(resource)는 질문마다 DeviceQueryCoordinator가 run()에 넘긴다(LocalIndexSwitcher.
    current_scope, AdaptiveRuntimeController.current_resource)."""

    config: DeviceConfig
    engine: Any                 # LlmEngine
    embedder: Any               # EmbeddingModel
    vector_store: Any           # VectorStore
    answer_checker: Any         # AnswerChecker
    risk_classifier: Any = None  # RiskClassifier. 모델 파일이 없으면 None(RiskAssessment.classifier_level이 None, 4.3절)
    # 단말기 DB 연결(규칙 적재가 device_settings.rules_version을 읽는다, D-21). 없으면 동기화 규칙 없이 만든다
    connect: Callable[[], Any] | None = None
    # 첫 생성에도 쓸 생성기. 재확인(RECHECK)은 첫 답변의 토큰 로그확률이 필요해 want_logprobs=True인 생성기를 파이프라인에도
    # 넣는다(V-16). None이면 QueryPipeline이 기본 생성기를 만든다
    answer_generator: Any = None


class DeviceCore(Protocol):
    """D-40에서 만드는 공통 코어 부품. 시험은 가짜를 넣는다. 부품이 없으면 MissingComponent.

    risk_classifier는 선택 부품이다. None을 돌려주거나 MissingComponent를 내도 시작을 멈추지 않고 키워드 규칙만으로
    위험도를 판정한다(설계 4.3절: 모델 파일이 없으면 classifier_level은 None)."""

    def vector_store(self, config: DeviceConfig) -> Any: ...

    def embedder(self, config: DeviceConfig) -> Any: ...

    def risk_classifier(self, config: DeviceConfig) -> Any | None: ...

    def engine(self, config: DeviceConfig, *, cancel_requested: Callable[[], bool],
               on_generation_end: Callable[[], None]) -> Any: ...

    def answer_checker(self, config: DeviceConfig, engine: Any, *, embedder: Any = None,
                       progress: Any = None) -> Any:
        """embedder·progress는 RECHECK(검증 확장)에서 쓴다. 이 키워드를 받지 않는 코어에는 넘기지 않는다."""
        ...

    def pipeline(self, parts: CoreParts) -> _Pipeline: ...


def _accepts_keyword(cls: Any, name: str) -> bool:
    """생성자가 name 키워드(또는 **kwargs)를 받는지. 모양을 알 수 없으면 거짓(넘기지 않는 쪽이 안전하다)."""
    try:
        parameters = inspect.signature(cls).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) or p.kind is p.VAR_KEYWORD
               for p in parameters)


def _as_int(value: Any) -> int | None:
    """정수면 int, 아니면 None(bool·None·실수는 차원으로 보지 않는다). numpy 정수도 받는다."""
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        return None
    return int(value)


def _load_class(module: str, name: str, component: str) -> Any:
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as error:
        raise MissingComponent(component, f"{module}.{name}이(가) 아직 없습니다") from error


class DefaultDeviceCore:
    """실제 부품을 불러와 만든다. 팀원 부품의 생성 방법은 아래처럼 가정하며, 다르면 MissingComponent로 알린다(ISS-141).

        ChromaVectorStore(path, collection_name=None)  기본 컬렉션 없음. 단말기는 컬렉션 이름을 호출마다 넘기고
                                                  (vector_store 포트 문서), 빠뜨리면 다른 컬렉션을 조용히 쓰는 대신
                                                  ValueError가 난다(ISS-084 ①)
        SentenceTransformerEmbedder(model_path, model_id)
        SklearnRiskClassifier(model_path)         models.risk_classifier_path(파일, 또는 .joblib·.pkl 하나가 든 폴더).
                                                  생성자가 expected_embedding_model_id를 받으면 models.embedding을 넘겨
                                                  다른 임베딩 모델로 학습한 분류기를 거르게 한다(C-11). 학습 때 준
                                                  임베딩 모델 ID가 models.embedding과 철자까지 같아야 하고, ID가 없는
                                                  모델 파일은 거부될 수 있다. 거부되면 키워드 규칙만 쓴다(WARNING)
        LlamaCppEngine.from_path(model_path, model_id=models.device_llm, cancel_requested=…, on_generation_end=…)
        PassThroughAnswerChecker()                answer_check.device = NONE
        OfflineAnswerRechecker                    answer_check.device = RECHECK(검증 확장). 생성 방법은 그때 정한다
        QueryPipeline(embedder, vector_store, engine, answer_checker, classifier, processed_by=DEVICE,
                      config=설정 원본, data_root, rule_bundle)       RuleAwarePipeline(D-21)이 규칙마다 만든다
    """

    def vector_store(self, config: DeviceConfig) -> Any:
        cls = _load_class("ondevice_rag.ragcore.adapters.chroma_vector_store", "ChromaVectorStore",
                          "ChromaVectorStore(C-26~C-29)")
        return self._construct(cls, "ChromaVectorStore(C-26~C-29)", libraries=("chromadb",), path=config.paths.chroma,
                               collection_name=None)

    def embedder(self, config: DeviceConfig) -> Any:
        cls = _load_class("ondevice_rag.ragcore.adapters.sentence_transformer_embedder",
                          "SentenceTransformerEmbedder", "SentenceTransformerEmbedder")
        if config.embedding_path is None:
            raise MissingComponent("SentenceTransformerEmbedder", "models.embedding_path가 없습니다")
        return self._construct(cls, "SentenceTransformerEmbedder", libraries=("sentence_transformers",),
                               model_path=config.embedding_path, model_id=config.embedding_id)

    def risk_classifier(self, config: DeviceConfig) -> Any | None:
        if config.risk_classifier_path is None:
            return None
        try:
            model_file = single_file(config.risk_classifier_path, (".joblib", ".pkl"), "위험도 분류기 모델")
        except (FileNotFoundError, ValueError) as error:
            raise MissingComponent("SklearnRiskClassifier", str(error)) from error
        cls = _load_class("ondevice_rag.ragcore.adapters.sklearn_risk_classifier", "SklearnRiskClassifier",
                          "SklearnRiskClassifier")
        kwargs: dict[str, Any] = {"model_path": str(model_file)}
        if _accepts_keyword(cls, "expected_embedding_model_id"):   # 받지 않는 분류기에 넘기면 생성 방법이 달라 빠진다
            kwargs["expected_embedding_model_id"] = config.embedding_id
        try:
            classifier = self._construct(cls, "SklearnRiskClassifier", **kwargs)
        except MissingComponent:
            raise
        except Exception as error:   # 깨진 파일, 학습한 쪽과 다른 scikit-learn 버전, 다른 임베딩 모델로 학습 등
            raise MissingComponent("SklearnRiskClassifier", f"모델을 읽지 못했습니다: {model_file}: "
                                                            f"{type(error).__name__}: {error}") from error
        if getattr(classifier, "model", None) is None:   # 파일을 읽지 못하면 조용히 model=None으로 두는 클래스다
            raise MissingComponent("SklearnRiskClassifier", f"모델을 읽지 못했습니다: {model_file}")
        return classifier

    def engine(self, config: DeviceConfig, *, cancel_requested: Callable[[], bool],
               on_generation_end: Callable[[], None]) -> Any:
        from ondevice_rag.ragcore.adapters.llama_cpp_engine import LlamaCppEngine

        if config.device_llm_path is None:
            raise MissingComponent("LlamaCppEngine(C-30)", "models.device_llm_path가 없습니다")
        try:
            return LlamaCppEngine.from_path(config.device_llm_path, model_id=config.device_llm_id,
                                            cancel_requested=cancel_requested, on_generation_end=on_generation_end)
        except ImportError as error:
            raise MissingComponent("LlamaCppEngine(C-30)", "llama-cpp-python이 설치되지 않았습니다") from error
        except FileNotFoundError as error:   # 빈 models/llm/ 등. 경로가 없을 때와 같게 빠진 부품으로 본다
            raise MissingComponent("LlamaCppEngine(C-30)", f"모델 파일이 없습니다: {error}") from error

    def answer_checker(self, config: DeviceConfig, engine: Any, *, embedder: Any = None,
                       progress: Any = None) -> Any:
        if config.answer_check == "RECHECK":
            return self._recheck_checker(config, engine, embedder, progress)
        cls = _load_class("ondevice_rag.ragcore.verification.pass_through_answer_checker",
                          "PassThroughAnswerChecker", "PassThroughAnswerChecker")
        return self._construct(cls, "PassThroughAnswerChecker")

    @staticmethod
    def _recheck_checker(config: DeviceConfig, engine: Any, embedder: Any, progress: Any) -> Any:
        """answer_check.device = RECHECK: 오프라인 재확인기(V-10)를 조립한다(V-16).

        - 엔진이 토큰 로그확률을 낼 수 있어야 한다(supports_logprobs가 True). 못 내면 p_tok가 없어 모든 질문이
          재생성으로 가므로 시작할 때 거부한다(Pi 5에서 질문마다 재생성 2회)
        - 판정기는 규칙 묶음의 장비 사전·측정 항목·수치 한정어를 쓰고 규칙은 동기화로 바뀐다. 그래서 규칙 묶음마다
          점수기(GroundingChecker)와 판정기를 새로 만드는 make()를 재확인기에 넘겨, with_rules가 그것을 부른다
        - 첫 생성도 로그확률이 필요하다: 같은 AnswerGenerator(want_logprobs=True)를 재확인기가 재생성에 쓰고,
          CoreParts.answer_generator로 파이프라인에도 넣는다"""
        from ondevice_rag.device.verification.answer_confidence_scorer import AnswerConfidenceScorer
        from ondevice_rag.device.verification.grounding_checker import GroundingChecker
        from ondevice_rag.device.verification.offline_answer_rechecker import OfflineAnswerRechecker
        from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
        from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

        if getattr(engine, "supports_logprobs", False) is not True:
            raise MissingComponent("sLLM 토큰 로그확률(V-06)", "엔진이 토큰 로그확률을 내지 못해 RECHECK를 쓸 수 없습니다 "
                                                                "(answer_check.device를 NONE으로 두세요)")
        if embedder is None:
            raise MissingComponent("임베딩 모델", "RECHECK의 판정기에 임베딩 모델이 필요합니다")
        recheck = config.recheck or RecheckConfig()
        raw = config.raw
        mode_settings = raw.get("mode") or {}
        agreement = raw.get("agreement") or {}
        generator = AnswerGenerator(k_by_mode=mode_settings.get("k") or {},
                                    tokens_by_mode=mode_settings.get("max_tokens") or {}, want_logprobs=True)
        thresholds = {key: agreement[key] for key in ("numeric_tolerance", "step_order_min", "semantic_min")
                      if key in agreement}

        def make(bundle: Mapping[str, Any] | None) -> Any:
            rules = bundle or {}
            terms = dict(equipment_dictionary=rules.get("equipment"), measured_terms=rules.get("measured_terms"),
                         qualifier_groups=rules.get("numeric_qualifier_groups"))
            grounding = GroundingChecker(**terms)
            scorer = AnswerConfidenceScorer(recheck, grounding)
            return OfflineAnswerRechecker(
                scorer, generator, engine, recheck,
                lambda b: AnswerAgreementJudge(embedder=embedder, **thresholds, **{
                    "equipment_dictionary": (b or {}).get("equipment"), "measured_terms": (b or {}).get("measured_terms"),
                    "qualifier_groups": (b or {}).get("numeric_qualifier_groups")}),
                rule_bundle=bundle, progress=progress, contradiction_checker=grounding, rebuild=make)

        return make(None)

    def pipeline(self, parts: CoreParts) -> _Pipeline:
        """QueryPipeline(C-20)에 부품을 넣고 규칙 적재 포장(RuleAwarePipeline, D-21)으로 감싼다.

        - processed_by=DEVICE: 단말기에서 처리한 질문은 처리 로그(C-24)에 DEVICE로 남는다. 운용 모드·전환 여부는 질문마다
          coordinator가 run()에 넘긴다(처리 중 전환한 질문은 OFFLINE·switched_to_offline=true, D-39)
        - config: 설정 원본(confidence·mode 등 7.5절 키). data_root: 처리 로그를 단말기 데이터 폴더 logs/에 쓴다.
          내부망 질의 요약 줄(QuerySummaryLog, D-39)과 같은 파일이다
        - 규칙: 데이터 폴더의 동기화 규칙 var/rules/<버전>.json(device_settings.rules_version) → 프로그램 폴더에 함께
          설치된 가장 큰 번호의 rules/v<N>.json → 내장 기본 키워드 순. 규칙 파일이 깨져도 질문과 시작은 멈추지 않는다(RuleAwarePipeline
          문서). 마지막 후보(내장 기본 키워드)는 QueryPipeline이 가장 큰 번호의 rules/v<N>.json을 다시 읽지 않도록 내장 키워드로 만든
          규칙을 넘긴다(rule_bundle=None이면 QueryPipeline이 그 파일을 읽어, 그 파일이 깨졌을 때 시작이 멈춘다).
          DB 연결이 없으면(시험용 부품) 포장 없이 QueryPipeline의 기본 규칙(가장 큰 번호의 rules/v<N>.json)으로 만든다"""
        cls = _load_class("ondevice_rag.ragcore.pipeline.query_pipeline", "QueryPipeline", "QueryPipeline(C-20)")
        config = parts.config
        kwargs: dict[str, Any] = dict(
            embedder=parts.embedder, vector_store=parts.vector_store, engine=parts.engine,
            answer_checker=parts.answer_checker, classifier=parts.risk_classifier, processed_by=ProcessedBy.DEVICE,
            config=dict(config.raw), data_root=config.paths.data_root)
        if parts.answer_generator is not None:
            kwargs["answer_generator"] = parts.answer_generator
        if parts.connect is None:
            return self._construct(cls, "QueryPipeline(C-20)", **kwargs)
        # 규칙 묶음에 따라 달라지는 검사기(RECHECK의 with_rules)는 규칙 판마다 새로 만든다(V-16). 없는 검사기는 그대로
        rebind = getattr(type(parts.answer_checker), "with_rules", None)

        def build(rule_bundle: dict | None) -> Any:
            bundle = rule_bundle if rule_bundle is not None else builtin_rule_bundle()
            if callable(rebind):
                return self._construct(cls, "QueryPipeline(C-20)", **{**kwargs, "answer_checker": rebind(
                    parts.answer_checker, bundle)}, rule_bundle=bundle)
            return self._construct(cls, "QueryPipeline(C-20)", **kwargs, rule_bundle=bundle)

        return RuleAwarePipeline(build, DeviceRuleStore(config.paths.rules), RulesVersionSetting(parts.connect))

    @staticmethod
    def _construct(cls: Any, component: str, *, libraries: tuple[str, ...] = (), **kwargs: Any) -> Any:
        """생성자 모양을 먼저 맞춰 보고(다르면 MissingComponent) 만든다. 생성자 안에서 난 오류는 바꾸지 않고 올린다
        (진짜 결함을 '빠진 부품'으로 덮지 않게). 빠진 부품으로 보는 것은 둘이다: 모델 파일이 없어 난
        FileNotFoundError, 생성자 안에서 불러오는 libraries(예: chromadb)가 설치되지 않아 난 ModuleNotFoundError."""
        try:
            signature = inspect.signature(cls)
        except (TypeError, ValueError):   # 내장형 하위 클래스처럼 모양을 알 수 없으면 맞춰 보지 않고 만든다
            signature = None
        if signature is not None:
            try:
                signature.bind(**kwargs)
            except TypeError as error:
                raise MissingComponent(component, f"생성 방법이 D-40 가정({', '.join(kwargs) or '인자 없음'})과 "
                                                  f"다릅니다: {error}") from error
        try:
            return cls(**kwargs)
        except FileNotFoundError as error:
            raise MissingComponent(component, f"모델·데이터 파일이 없습니다: {error}") from error
        except ModuleNotFoundError as error:
            if (error.name or "").split(".")[0] not in libraries:
                raise
            raise MissingComponent(component, f"{error.name}이(가) 설치되지 않았습니다"
                                              "(deploy/device/requirements.txt)") from error


def builtin_rule_bundle() -> dict:
    """규칙 파일 없이 쓰는 내장 기본 규칙. 위험 키워드는 KeywordRiskRule의 기본값이고, 장비·측정 항목·동의어 사전은
    비워 둔다(QueryPipeline을 규칙 없이 만들 때의 부품과 같다)."""
    from ondevice_rag.ragcore.analysis.keyword_risk_rule import KeywordRiskRule
    return {"risk_keywords": {"HIGH": list(KeywordRiskRule.HIGH_KEYWORDS),
                              "MEDIUM": list(KeywordRiskRule.MEDIUM_KEYWORDS)}}


class UnavailablePipeline:
    """공통 코어를 조립하지 못했을 때 넣는 자리(allow_missing_core). run()은 늘 예외를 내고, DeviceQueryCoordinator가
    처리 실패(FAILED)로 바꿔 화면에 '답변을 만들지 못했습니다'로 보인다. 내부망 질문은 이것을 쓰지 않는다."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = list(missing)

    def run(self, question: str, scope: SearchScope, resource: ResourceSnapshot | None) -> QueryResult:
        raise RuntimeError(f"단말기 답변 부품이 없습니다: {', '.join(self.missing)}")


class CancelLink:
    """엔진의 중단 콜백(C-31). 엔진이 코디네이터보다 먼저 만들어지므로 나중에 target을 잇는다(잇기 전에는 False)."""

    def __init__(self) -> None:
        self.target: DeviceQueryCoordinator | None = None

    def __call__(self) -> bool:
        target = self.target
        return target is not None and target.cancel_requested()


# ---------------------------------------------------------------- 단말기 App

class DeviceApp:
    """단말기 App의 구성 요소를 만들고 2.3절 순서로 시작·종료한다. start() 뒤에 속성으로 각 요소를 쓸 수 있다.

    core           공통 코어 부품(DeviceCore). 비우면 DefaultDeviceCore.
    allow_missing_core  부품이 없어도 시작할지(개발·시연용). 거짓이면 MissingComponent로 2단계에서 멈춘다.
    allow_insecure_http  http:// 서버 주소를 받을지(개발용). 거짓이면 1단계에서 멈춘다(설계: 내부망 HTTPS).
    sensor         자원 센서. 비우면 PsutilSystemSensor.
    transport      ServerApiClient의 httpx transport(시험용. 넘기면 httpx가 verify를 쓰지 않는다).
    """

    def __init__(
        self,
        config: DeviceConfig,
        *,
        core: DeviceCore | None = None,
        allow_missing_core: bool = False,
        allow_insecure_http: bool = False,
        sensor: SystemSensor | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self._core = core or DefaultDeviceCore()
        self._allow_missing = allow_missing_core
        self._allow_insecure_http = allow_insecure_http
        self._sensor = sensor
        self._transport = transport
        self.missing: list[str] = []          # 조립하지 못한 부품(allow_missing_core일 때)
        self.started = False
        self._stoppers: list[tuple[str, Callable[[], None]]] = []
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 시작 (2.3절)

    def start(self) -> None:
        """1~5단계를 차례로 한다. 실패하면 시작한 것을 멈추고 DeviceStartError. 두 번 부르면 RuntimeError."""
        with self._lock:
            if self.started:
                raise RuntimeError("단말기 App이 이미 시작됐습니다")
            self.missing = []
            quiet_http_logs()
            steps = (self._step1_storage, self._step2_core, self._step3_cleanup, self._step4_monitors,
                     self._step5_screen_and_sync)
            for number, step in enumerate(steps, 1):
                try:
                    step()
                except DeviceStartError:
                    self._stop_all()
                    raise
                except Exception as error:
                    self._stop_all()
                    raise DeviceStartError(number, f"{type(error).__name__}: {error}") from error
            self.started = True
            logger.info("단말기 App을 시작했습니다%s",
                        f"(빠진 부품: {', '.join(self.missing)})" if self.missing else "")

    def _step1_storage(self) -> None:
        """설정·저장소 열기, 식별 정보 생성. 모니터·ARC를 만들기 전에 DB를 먼저 연다(DeviceSettingsView 문서)."""
        paths = self.config.paths
        open_device_database(paths)
        self.connect = SqliteConnector(paths.db, DB_TIMEOUT_S)
        self.monitor_connect = SqliteConnector(paths.db, MONITOR_DB_TIMEOUT_S)
        self.settings = DeviceSettingsView(self.connect)
        self.monitor_settings = DeviceSettingsView(self.monitor_connect)

        identity_box: list[DeviceIdentityStore] = []
        self.api = ServerApiClient(self.config.server_url,
                                   token_provider=lambda: identity_box[0].token if identity_box else None,
                                   verify=self._tls_verify(), transport=self._transport)
        self._stoppers.append(("서버 API 클라이언트", self.api.close))
        # 신원 저장소는 연결 모니터 스레드가 토큰을 다시 저장할 때도 쓰므로 대기 시간이 짧은 연결을 준다(ISS-075)
        self.identity = DeviceIdentityStore(self.monitor_connect, self.api)
        identity_box.append(self.identity)
        self.identity.ensure_identity()                       # 연결 모니터 시작 전(ISS-007)

        self.resource_monitor = ResourceMonitor(
            self._sensor or PsutilSystemSensor(), cpu_bounds=self.config.cpu_bounds,
            ram_bounds=self.config.ram_bounds, temp_bounds=self.config.temp_bounds)
        self.connection_monitor = ConnectionMonitor(self.monitor_settings, self.api, self.identity,
                                                    interval_s=self.config.heartbeat_interval_s)
        self.runtime = AdaptiveRuntimeController(self.settings, self.connection_monitor, self.resource_monitor)
        self.history = OfflineHistoryRepository()
        self.index_lock = IndexLock()

    def _tls_verify(self) -> bool | ssl.SSLContext:
        """ServerApiClient의 verify. https면 고정 인증서 하나만 신뢰하는 SSLContext를 만든다(1.4절, A-05, NFR-12).

        - 설정이 폴더면 그 안의 .pem·.crt 파일 하나를 쓴다(httpx는 폴더를 OpenSSL capath로 다뤄, 해시 이름 파일이
          없으면 늘 검증에 실패한다).
        - 경로 문자열 대신 SSLContext를 넘긴다: cafile만 넣어 시스템 신뢰 저장소를 쓰지 않고, PEM이 아니면(DER .cer 등)
          시작할 때 알 수 있으며, httpx 0.28에서 verify=<문자열>이 deprecated된 것과도 상관없다.
        - http는 설계(내부망 HTTPS)와 달라 기본으로 거절한다. 개발용으로만 allow_insecure_http로 받는다."""
        url, pinned = self.config.server_url, self.config.pinned_cert_path
        if url.startswith("http://"):
            if not self._allow_insecure_http:
                raise DeviceStartError(1, f"서버 주소가 http://입니다({url}). 설계(1.4절)는 내부망 HTTPS와 고정 "
                                          "인증서를 씁니다. 개발용으로만 --allow-insecure-http로 허용합니다")
            logger.warning("서버 주소가 http://라 통신을 암호화하지 않습니다(--allow-insecure-http, 개발·시험용): %s", url)
            return True
        if pinned is None:
            raise DeviceStartError(1, "https 서버에는 고정 인증서(tls.pinned_cert_path)가 있어야 합니다")
        try:
            cert = single_file(pinned, (".pem", ".crt"), "고정 인증서")
        except (FileNotFoundError, ValueError) as error:
            raise DeviceStartError(1, f"tls.pinned_cert_path: {error}") from error
        try:
            context = ssl.create_default_context(cafile=str(cert))   # cafile을 주면 시스템 저장소는 읽지 않는다
        except (ssl.SSLError, OSError) as error:
            raise DeviceStartError(1, f"고정 인증서를 읽지 못했습니다(PEM 형식이어야 합니다): {cert}: {error}") from error
        logger.info("서버 인증서는 이 파일만 신뢰합니다: %s", cert)
        return context

    def _step2_core(self) -> None:
        """공통 코어 조립(D-40): 임베딩·Vector DB·sLLM·답변 검증기를 만들고 QueryPipeline에 넣는다."""
        core, config = self._core, self.config
        self.vector_store = self._part("Vector DB", lambda: core.vector_store(config))
        self.embedder = self._part("임베딩 모델", lambda: core.embedder(config))
        self.risk_classifier = self._optional_classifier()
        self.cancel_link = CancelLink()
        self.engine = self._part("sLLM", lambda: core.engine(
            config, cancel_requested=self.cancel_link, on_generation_end=self.runtime.mark_generation_finished))
        self.progress = QueryProgress()   # 질문마다 reset한다. RECHECK의 "다시 확인" 안내도 이 객체로 남는다
        checker_kwargs = {name: value for name, value in (("embedder", self.embedder), ("progress", self.progress))
                          if _accepts_keyword(core.answer_checker, name)}   # 받는 키워드만 넘긴다(기존 코어 호환)
        self.answer_checker = self._part("답변 검증기", lambda: core.answer_checker(config, self.engine, **checker_kwargs))
        # 같은 인스턴스(같은 index_lock)를 질문 처리(검색 범위)와 동기화가 함께 쓴다(D-31)
        self.switcher = LocalIndexSwitcher(self.connect, index_lock=self.index_lock, vector_store=self.vector_store)
        if self.missing:
            self.pipeline: _Pipeline = UnavailablePipeline(self.missing)
        else:
            parts = CoreParts(config, self.engine, self.embedder, self.vector_store, self.answer_checker,
                              self.risk_classifier, connect=self.connect,
                              answer_generator=(getattr(self.answer_checker, "regenerator", None)
                                                if config.answer_check == "RECHECK" else None))
            pipeline = self._part("질의 파이프라인", lambda: core.pipeline(parts))
            if pipeline is None and not self.missing:     # 부품을 만들었다는데 파이프라인이 없다(조립 결함)
                raise DeviceStartError(2, "질의 파이프라인을 만들지 못했습니다(pipeline()이 None을 돌려줌)")
            self.pipeline = pipeline or UnavailablePipeline(self.missing)
        embedder_id = getattr(self.embedder, "model_id", None)
        if embedder_id is not None and embedder_id != config.embedding_id:
            logger.warning("임베더 model_id(%s)가 models.embedding(%s)과 다릅니다. 동기화 계획 요청에는 임베더 값을 씁니다",
                           embedder_id, config.embedding_id)
        self.embedding_model_id = embedder_id or config.embedding_id
        self.coordinator = DeviceQueryCoordinator(
            settings=self.settings, runtime=self.runtime, server=self.api, index=self.switcher,
            pipeline=self.pipeline, history=self.history, connect=self.connect, progress=self.progress,
            server_timeout_s=config.server_timeout_s,
            summary_log=QuerySummaryLog(config.paths.logs),  # 내부망 질의 요약 줄(D-39): logs/query-YYYYMMDD.jsonl
            device_id=lambda: self.identity.device_id)       # 처리 로그의 device_id(ISS-162)
        self.cancel_link.target = self.coordinator           # LlamaCppEngine(cancel_requested=coordinator.cancel_requested)

    def _part(self, label: str, make: Callable[[], Any]) -> Any:
        try:
            return make()
        except MissingComponent as error:
            if not self._allow_missing:
                raise DeviceStartError(2, f"{label}을(를) 만들지 못했습니다 - {error}") from error
            logger.warning("%s 없이 시작합니다(개발·시연용): %s", label, error)
            self.missing.append(error.component)
            return None

    def _optional_classifier(self) -> Any | None:
        """위험도 분류기(선택 부품). 없거나 읽지 못하면 키워드 규칙만으로 판정하므로 어느 모드에서든 시작을 멈추지 않는다
        (설계 4.5절: 모델 파일이 없으면 키워드 등급만 쓴다. 깨진 파일·scikit-learn 버전 차이도 같게 다룬다).

        분류기의 입력 차원(model.n_features_in_)이 임베딩 모델 차원(embedder.dimension)과 다르면 다른 임베딩 모델로
        학습한 분류기라 질문마다 오류가 나므로, 시작할 때 '분류기 없음'으로 다룬다. 둘 중 하나라도 알 수 없으면 보지 않는다."""
        try:
            classifier = self._core.risk_classifier(self.config)
        except MissingComponent as error:
            logger.warning("위험도 분류기 없이 키워드 규칙만으로 위험도를 판정합니다: %s", error)
            return None
        except Exception:
            logger.warning("위험도 분류기를 만들지 못해 키워드 규칙만으로 위험도를 판정합니다", exc_info=True)
            return None
        if classifier is None:
            logger.warning("위험도 분류기 모델(models.risk_classifier_path)이 없어 키워드 규칙만으로 판정합니다")
            return None
        try:      # property가 지연 적재 중 오류를 내도 시작은 멈추지 않는다. 그때는 검사를 건너뛴다
            model_dim = _as_int(getattr(getattr(classifier, "model", None), "n_features_in_", None))
            embed_dim = _as_int(getattr(self.embedder, "dimension", None))
        except Exception:
            logger.debug("위험도 분류기·임베딩 모델의 차원을 읽지 못해 차원 검사를 건너뜁니다", exc_info=True)
            model_dim = embed_dim = None
        if model_dim is not None and embed_dim is not None and model_dim != embed_dim:
            logger.warning("위험도 분류기의 입력 차원(%d)이 임베딩 모델 차원(%d)과 달라(다른 임베딩 모델로 학습한 분류기) "
                           "키워드 규칙만으로 위험도를 판정합니다", model_dim, embed_dim)
            return None
        return classifier

    def _step3_cleanup(self) -> None:
        """미완료 정리·삭제 대기 정리·무결성 검사. 하나가 실패해도 나머지를 돈다(LocalIndexSwitcher 문서, ISS-109).
        check_integrity가 실패하면 catalog_damaged가 None으로 남고, 동기화가 계획 요청 전에 다시 검사한다.
        Vector DB 없이 시작했으면(allow_missing_core) 셋 다 할 수 없으므로 건너뛴다."""
        if self.vector_store is None:
            logger.warning("Vector DB 없이 시작해 시작 정리(미완료 정리·삭제 대기 정리·무결성 검사)를 건너뜁니다")
            return
        for name, call in (("미완료 정리(discard_staged_changes)", self.switcher.discard_staged_changes),
                           ("삭제 대기 정리(purge_removed)", self.switcher.purge_removed),
                           ("무결성 검사(check_integrity)", self.switcher.check_integrity)):
            try:
                result = call()
            except Exception:
                logger.exception("시작 정리 중 %s에 실패했습니다. 다음 단계로 넘어갑니다", name)
                continue
            if result is True:
                logger.warning("무결성 검사에서 손상을 찾았습니다. 다음 동기화가 전체 재동기화를 요청합니다")

    def _step4_monitors(self) -> None:
        """자원 모니터 시작, 연결 모니터 시작. 오프라인 모드 고정으로 켰으면 연결 모니터는 시작하지 않는다
        (고정을 풀 때 POST /ui/offline-lock이 start()를 부른다)."""
        self.resource_monitor.start()
        self._stoppers.append(("자원 모니터", self.resource_monitor.stop))
        self._stoppers.append(("연결 모니터", self.connection_monitor.stop))
        if self.settings.offline_locked:
            logger.info("오프라인 모드 고정 상태로 켜서 서버 연결 확인을 시작하지 않습니다")
            self.connection_monitor.pause()      # '연결 끊김'으로 둔다(고정 중에는 서버와 통신하지 않는다)
        else:
            self.connection_monitor.start()

    def _step5_screen_and_sync(self) -> None:
        """대화 화면(SCR-D01)의 API를 만들고 동기화 워커를 시작한다. 웹 서버는 run()이 연다.

        Vector DB 없이 시작했으면 동기화 워커를 만들지 않는다. 동기화·전체 삭제(NFR-12)가 매번 실패하며 30초마다 오류를
        남기기 때문이다. 화면의 '지금 동기화'는 '지금은 동기화를 할 수 없습니다'(503)로 답한다."""
        self.sync_agent: DeviceSyncAgent | None = None
        # 사후 검증(P-01·P-09): 이력 업로드(3단계)와 결과 수신(10단계). 수신함은 화면(SCR-D05·배지)도 같이 쓴다
        self.verification_inbox = PostVerificationInbox(self.connect, self.api)
        if self.vector_store is not None:
            self.sync_agent = DeviceSyncAgent(
                self.connect, self.switcher, self.api, embedding_model_id=self.embedding_model_id,
                rules_dir=self.config.paths.rules, page_size=self.config.page_size, monitor=self.connection_monitor,
                view=self.settings, settle_s=self.config.settle_s,
                link_connect=self.monitor_connect,   # 연결 알림 안의 삭제 지시 저장은 모니터와 같은 짧은 대기 연결로(ISS-173)
                uploader=OfflineHistoryUploader(self.connect, self.api, batch_size=self.config.upload_batch),
                inbox=self.verification_inbox)
        else:
            logger.warning("Vector DB가 없어 동기화 워커를 시작하지 않습니다. 이 상태에서는 동기화와 전체 삭제를 할 수 "
                           "없습니다(개발·시연용)")
        self.presenter = DeviceStatusPresenter(runtime=self.runtime, resources=self.resource_monitor,
                                               link=self.connection_monitor, connect=self.connect)
        self.worker = QueryWorker(self.coordinator, snapshot=self.presenter.snapshot)
        self.endpoints = UiEndpoints(worker=self.worker, presenter=self.presenter, connect=self.connect,
                                     monitor=self.connection_monitor, sync=self.sync_agent,
                                     source_text=self._source_text(),   # 원문 창: 활성 컬렉션의 chunk 본문(ISS-133)
                                     verifications=self.verification_inbox)   # 사후 검증 결과 패널·알림 배지(P-10·P-19)
        if self.sync_agent is not None:
            self.sync_agent.start()
            self._stoppers.append(("동기화 워커", self.sync_agent.stop))

    def _source_text(self) -> SourceTextLookup | None:
        """원문 창의 본문 조회(ISS-133). 질문 처리·동기화와 같은 index_lock으로 활성 컬렉션을 읽는다.
        Vector DB 없이 시작했으면 None이고, 화면은 출처의 원문을 '찾지 못했습니다'로 보인다."""
        if self.vector_store is None:
            return None
        return SourceTextLookup(self.vector_store, self.connect, self.index_lock)

    # ------------------------------------------------------------ 종료

    def stop(self) -> None:
        """시작한 것을 거꾸로 멈춘다. 처리 중인 질문은 취소를 요청한다(질의 워커 스레드는 데몬이라 기다리지 않는다)."""
        with self._lock:
            coordinator = getattr(self, "coordinator", None)
            if coordinator is not None:
                coordinator.cancel()
            self._stop_all()
            self.started = False

    def _stop_all(self) -> None:
        while self._stoppers:
            name, stopper = self._stoppers.pop()
            try:
                stopper()
            except Exception:
                logger.exception("%s을(를) 멈추지 못했습니다", name)


def quiet_http_logs() -> None:
    """httpx·httpcore는 요청마다 INFO 로그를 남겨 5초 heartbeat가 로그를 채운다(ISS-076). WARNING으로 올린다."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


# ---------------------------------------------------------------- 실행 (R-05)

def create_web_app(app: DeviceApp) -> Any:
    """화면과 /ui API를 담은 FastAPI 앱. app.start() 뒤에 부른다."""
    from fastapi import FastAPI

    from ondevice_rag.device.ui.ui_routes import mount_ui

    if not app.started:
        raise RuntimeError("DeviceApp.start() 뒤에 웹 앱을 만듭니다")
    web = FastAPI(title="On-Device RAG 단말기", docs_url=None, redoc_url=None, openapi_url=None)
    mount_ui(web, app.endpoints)
    return web


_LOG_HANDLER_NAMES = ("ondevice-rag-device-file", "ondevice-rag-device-console")


def configure_logging(paths: DevicePaths, level: int = logging.INFO) -> None:
    """애플리케이션 로그(7.1절 logs/app/)를 파일(5MB × 5개)과 표준 오류(journald)로 남긴다. 두 번 불러도 처리기를
    겹쳐 달지 않는다(이름으로 알아본다)."""
    root = logging.getLogger()
    root.setLevel(level)
    if any(h.get_name() in _LOG_HANDLER_NAMES for h in root.handlers):
        return
    paths.logs.joinpath("app").mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(paths.logs / "app" / "device.log", maxBytes=5_000_000,
                                                        backupCount=5, encoding="utf-8")
    console = logging.StreamHandler()
    for handler, name in zip((file_handler, console), _LOG_HANDLER_NAMES):
        handler.set_name(name)
        handler.setFormatter(formatter)
        root.addHandler(handler)


class WebServerUnavailable(RuntimeError):
    """FastAPI나 uvicorn이 설치되지 않았다(deploy/device/requirements.txt). 모델을 적재하기 전에 알린다."""


def load_web_server() -> Any:
    """화면 서버에 필요한 FastAPI·jinja2(화면 템플릿)·uvicorn을 미리 불러온다. 없으면 시작(모델 적재·스레드)을 하기
    전에 멈춘다."""
    try:
        importlib.import_module("fastapi")
        importlib.import_module("jinja2")
        return importlib.import_module("uvicorn")
    except ImportError as error:
        raise WebServerUnavailable(f"화면 서버를 열 수 없습니다(deploy/device/requirements.txt 설치 필요): {error}") \
            from error


@contextmanager
def sigterm_as_keyboard_interrupt() -> Iterator[None]:
    """이 안에서는 SIGTERM(systemctl stop·재부팅, R-13)을 SIGINT(Ctrl+C)처럼 KeyboardInterrupt로 받는다.

    uvicorn(0.29부터)은 신호를 받아 화면 서버를 정상 종료한 뒤, 받았던 신호를 원래 처리기로 되돌려 다시 낸다
    (signal.raise_signal). Python의 SIGTERM 기본 동작은 즉시 종료라서, 그대로 두면 run()의 finally(DeviceApp.stop)에
    닿지 못하고 질문 취소·동기화 워커 정지·역순 종료(R-06)가 모두 빠진다. KeyboardInterrupt는 uvicorn.run이 받아
    정상 반환하므로 이어서 App을 거꾸로 멈출 수 있다. 신호 처리기는 주 스레드에서만 바꿀 수 있으므로 다른 스레드에서는
    아무것도 하지 않는다. 나올 때 원래 처리기로 되돌린다."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def run(argv: list[str] | None = None) -> int:
    """단말기 App을 시작하고 127.0.0.1:device.ui_port에 화면을 연다(R-05). 끝나면 거꾸로 멈춘다.

    SIGINT·SIGTERM을 받으면 화면 서버를 닫고 App을 거꾸로 멈춘 뒤 0으로 끝난다(sigterm_as_keyboard_interrupt).
    모델 적재 등 시작 중(app.start)에 받은 SIGTERM은 기본 동작대로 바로 끝낸다.
    상대 경로는 프로그램 폴더(PROJECT_ROOT) 기준이다. --config-dir로 설정 폴더만 따로 둘 수 있다."""
    parser = argparse.ArgumentParser(prog="python -m ondevice_rag.device.main", description="On-Device RAG 단말기 App")
    parser.add_argument("--config-dir", type=Path, default=CONFIG_DIR, help="config.yaml이 있는 폴더")
    parser.add_argument("--allow-missing-core", action="store_true",
                        help="공통 코어 부품이 없어도 시작한다(개발·시연용, 단말기 답변은 처리 실패로 끝난다)")
    parser.add_argument("--allow-insecure-http", action="store_true",
                        help="http:// 서버 주소를 받는다(개발용. 설계는 내부망 HTTPS와 고정 인증서)")
    args = parser.parse_args(argv)

    try:
        raw = load_config(args.config_dir)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise DeviceConfigError(f"설정 파일을 읽지 못했습니다: {error}") from error
    config = DeviceConfig.from_mapping(raw, base_dir=PROJECT_ROOT)
    if config.ui_port is None:
        raise DeviceConfigError("device.ui_port가 없습니다. config/config.local.yaml에 화면 포트를 적어 주세요")
    uvicorn = load_web_server()
    configure_logging(config.paths)

    app = DeviceApp(config, allow_missing_core=args.allow_missing_core, allow_insecure_http=args.allow_insecure_http)
    app.start()
    try:
        with sigterm_as_keyboard_interrupt():
            uvicorn.run(create_web_app(app), host=UI_HOST, port=config.ui_port, log_config=None, access_log=False)
    except KeyboardInterrupt:   # 종료 신호가 uvicorn 밖(화면 서버를 열기 직전·닫은 직후)에서 온 경우
        pass
    finally:
        app.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    """실행 진입점. 설정 오류는 표준 오류에 한 줄로, 시작 실패는 원인 traceback과 함께 로그에 남기고 2로 끝난다."""
    try:
        return run(argv)
    except (DeviceConfigError, WebServerUnavailable) as error:   # 로깅을 설정하기 전에 나는 오류
        print(error, file=sys.stderr)
        return 2
    except DeviceStartError as error:                            # 로깅 설정 뒤: 파일과 표준 오류 처리기에 남는다
        logging.getLogger(__name__).error("%s", error, exc_info=error.__cause__ or error)
        return 2
    except Exception:                                            # 웹 앱 생성·서버 실행 중 예기치 못한 오류도 로그 파일에
        logging.getLogger(__name__).exception("단말기 App이 예기치 않게 멈췄습니다")
        return 1


if __name__ == "__main__":  # pragma: no cover - 실행 진입점
    sys.exit(main())
