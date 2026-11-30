"""단말기 App 조립·시작 시험(device/main.py, D-40·R-04·R-05·R-06).

실제 SQLite 파일 DB, 실제 모니터·코디네이터·동기화 워커·화면 API를 쓰고, 아직 없는 공통 코어 부품(Vector DB·임베더·
sLLM·답변 검증기·QueryPipeline)은 가짜를 넣는다. 서버는 httpx.MockTransport로 '연결 안 됨'을 흉내 낸다.
다른 모듈 문서에 적힌 조립 약속(main.py 머리말 '지키는 약속')을 하나씩 확인한다.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from ondevice_rag.device import main as m
from ondevice_rag.device.main import (
    CancelLink,
    CoreParts,
    DefaultDeviceCore,
    DeviceApp,
    DeviceConfig,
    DeviceConfigError,
    DeviceStartError,
    MissingComponent,
    UnavailablePipeline,
)
from ondevice_rag.device.models import ServerApiError
from ondevice_rag.device.sync.offline_history_uploader import OfflineHistoryUploader
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.device.ui.source_text_lookup import SourceTextLookup
from ondevice_rag.device.ui.ui_routes import JobState
from ondevice_rag.ragcore.domain.enums import FinalProcessingMode, OperatingMode, ProcessedBy, QueryStatus
from ondevice_rag.ragcore.domain.objects import QueryResult

from .fake_vector_store import FakeVectorStore


# ---------------------------------------------------------------- 가짜 부품

class FakeSensor:
    def read_cpu_percent(self) -> float:
        return 10.0

    def read_ram_percent(self) -> float:
        return 20.0

    def read_cpu_temp_c(self) -> float | None:
        return 40.0


class FakeEmbedder:
    model_id = "multilingual-e5-small"
    dimension = 4

    def embed_texts(self, texts):
        raise AssertionError("이 시험에서는 임베딩하지 않는다")


class FakeEngine:
    def __init__(self, cancel_requested, on_generation_end) -> None:
        self.cancel_requested = cancel_requested
        self.on_generation_end = on_generation_end


class FakePipeline:
    def __init__(self, parts: CoreParts) -> None:
        self.parts = parts
        self.calls: list[tuple] = []

    def run(self, question, scope, resource) -> QueryResult:
        self.calls.append((question, scope, resource))
        return QueryResult(query_id="dev-1", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.NORMAL,
                           processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL,
                           db_version=scope.db_version, answer="주 차단기를 내린다 [1]")


class FakeCore:
    """DeviceCore. missing에 든 부품은 MissingComponent를 낸다. events에 부른 순서를 남긴다."""

    def __init__(self, missing: set[str] = frozenset(), store: FakeVectorStore | None = None) -> None:
        self.missing = set(missing)
        self.store = store if store is not None else FakeVectorStore()
        self.events: list[str] = []
        self.engine_obj: FakeEngine | None = None
        self.pipeline_obj: FakePipeline | None = None
        self.checker_engine = "unset"

    def _check(self, name: str) -> None:
        self.events.append(name)
        if name in self.missing:
            raise MissingComponent(name, "시험에서 뺀 부품")

    def vector_store(self, config):
        self._check("vector_store")
        return self.store

    def embedder(self, config):
        self._check("embedder")
        return FakeEmbedder()

    def risk_classifier(self, config):
        self._check("risk_classifier")
        return "classifier"

    def engine(self, config, *, cancel_requested, on_generation_end):
        self._check("engine")
        self.engine_obj = FakeEngine(cancel_requested, on_generation_end)
        return self.engine_obj

    def answer_checker(self, config, engine):
        self._check("answer_checker")
        self.checker_engine = engine
        return object()

    def pipeline(self, parts):
        self._check("pipeline")
        self.pipeline_obj = FakePipeline(parts)
        return self.pipeline_obj


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("서버 없음", request=request)


def config_for(tmp_path: Path, **device) -> DeviceConfig:
    # 각 부품의 기본값과 다른 값을 쓴다. 조립이 설정값을 넘기지 않으면 기본값이 들어가 시험이 잡는다
    cfg = {
        "device": {"server_url": "http://server.test", "heartbeat_interval_s": 4, "server_timeout_s": 25, **device},
        "models": {"device_llm": "qwen2.5-1.5b-instruct-q4_k_m", "embedding": "multilingual-e5-small"},
        "sync": {"page_size": 150, "upload_batch": 30},
        "paths": {"data_root": "var"},
        "resource": {"cpu_percent": [55, 80], "ram_percent": [65, 90], "cpu_temp_c": [60, 70]},
    }
    return DeviceConfig.from_mapping(cfg, base_dir=tmp_path)


@pytest.fixture
def app_factory(tmp_path):
    apps: list[DeviceApp] = []

    def build(core: FakeCore | None = None, app_cls=DeviceApp, sensor=None, **kwargs) -> DeviceApp:
        kwargs.setdefault('allow_insecure_http', True)      # 시험 서버 주소는 http://server.test
        app = app_cls(config_for(tmp_path), core=core or FakeCore(), sensor=sensor or FakeSensor(),
                      transport=httpx.MockTransport(unreachable), **kwargs)
        apps.append(app)
        return app

    yield build
    for app in apps:
        app.stop()


def settings_of(db: Path) -> dict[str, str]:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT key, value FROM device_settings").fetchall())
    finally:
        conn.close()


def write_settings(app_or_db, values: dict) -> None:
    db = app_or_db if isinstance(app_or_db, Path) else app_or_db.config.paths.db
    conn = sqlite3.connect(db)
    try:
        DeviceSettingsRepository().set_many(conn, values)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 설정

def test_config_reads_device_keys_and_resolves_paths(tmp_path):
    cfg = DeviceConfig.from_mapping({
        "device": {"server_url": "https://10.0.0.5:8443", "ui_port": 8080, "heartbeat_interval_s": 4,
                   "server_timeout_s": 25.5},
        "models": {"device_llm": "qwen", "embedding": "e5", "device_llm_path": "models/llm/",
                   "embedding_path": str(tmp_path.parent / "shared_embedding")},
        "sync": {"page_size": 100},
        "paths": {"data_root": "var/"},
        "tls": {"pinned_cert_path": "certs/pinned/server.pem"},
        "answer_check": {"device": "recheck"},
        "resource": {"cpu_percent": [50, 80]},
    }, base_dir=tmp_path)
    assert (cfg.server_url, cfg.ui_port, cfg.heartbeat_interval_s, cfg.server_timeout_s, cfg.page_size) == \
        ("https://10.0.0.5:8443", 8080, 4.0, 25.5, 100)
    assert (cfg.device_llm_id, cfg.embedding_id, cfg.answer_check) == ("qwen", "e5", "RECHECK")
    assert cfg.paths.data_root == tmp_path / "var"
    assert cfg.paths.db == tmp_path / "var" / "db" / "device.sqlite3"
    assert cfg.device_llm_path == tmp_path / "models" / "llm"
    assert cfg.embedding_path == tmp_path.parent / "shared_embedding"      # 절대 경로는 그대로
    assert cfg.pinned_cert_path == tmp_path / "certs" / "pinned" / "server.pem"
    assert (cfg.cpu_bounds, cfg.ram_bounds, cfg.temp_bounds) == ((50.0, 80.0), (70.0, 85.0), (65.0, 75.0))
    assert cfg.settle_s == 4 + 2 + 3      # heartbeat 간격 + TIMEOUT_HEARTBEAT + 여유(DeviceSyncAgent 문서)


def test_config_defaults(tmp_path):
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "a", "embedding": "b"}}, base_dir=tmp_path)
    assert (cfg.ui_port, cfg.answer_check, cfg.device_llm_path, cfg.pinned_cert_path) == (None, "NONE", None, None)
    assert (cfg.heartbeat_interval_s, cfg.server_timeout_s, cfg.page_size) == (5.0, 30.0, 200)   # 7.5절 초기값
    assert cfg.upload_batch == 50          # 7.5절 초기값(sync.upload_batch)
    assert (cfg.cpu_bounds, cfg.ram_bounds, cfg.temp_bounds) == ((60.0, 85.0), (70.0, 85.0), (65.0, 75.0))
    assert cfg.settle_s == 10.0           # DeviceSyncAgent의 기본값과 같다(5 + 2 + 3)
    assert cfg.paths.data_root == tmp_path / "var"
    assert config_for(tmp_path).settle_s == 9.0      # 4 + 2 + 3


@pytest.mark.parametrize("change, key", [
    ({"device": {}}, "device.server_url"),
    ({"device": {"server_url": "server.test"}}, "http://"),
    ({"device": {"server_url": "http://s", "ui_port": 0}}, "device.ui_port"),
    ({"device": {"server_url": "http://s", "ui_port": "8080"}}, "device.ui_port"),
    ({"device": {"server_url": "http://s", "heartbeat_interval_s": 0}}, "heartbeat_interval_s"),
    ({"device": {"server_url": "http://s", "heartbeat_interval_s": True}}, "heartbeat_interval_s"),
    ({"device": {"server_url": "http://s", "server_timeout_s": float("nan")}}, "server_timeout_s"),
    ({"sync": {"page_size": 0}}, "sync.page_size"),
    ({"sync": {"upload_batch": 0}}, "sync.upload_batch"),
    ({"sync": {"upload_batch": 51}}, "sync.upload_batch"),
    ({"sync": {"upload_batch": "50"}}, "sync.upload_batch"),
    ({"answer_check": {"device": "ENSEMBLE"}}, "answer_check.device"),
    ({"resource": {"ram_percent": [85, 70]}}, "resource.ram_percent"),
    ({"resource": {"cpu_temp_c": [65]}}, "resource.cpu_temp_c"),
    ({"models": {"device_llm": "a"}}, "models.embedding"),
    ({"paths": {"data_root": ""}}, "paths.data_root"),
    ({"device": "http://s"}, "device"),
])
def test_config_errors_name_the_key(tmp_path, change, key):
    cfg = {"device": {"server_url": "http://s"}, "models": {"device_llm": "a", "embedding": "b"}}
    cfg.update(change)
    with pytest.raises(DeviceConfigError, match=key.replace(".", r"\.")):
        DeviceConfig.from_mapping(cfg, base_dir=tmp_path)


# ---------------------------------------------------------------- 시작과 조립 약속

def test_start_wires_components_as_promised(app_factory):
    core = FakeCore()
    app = app_factory(core)
    logging.getLogger("httpx").setLevel(logging.DEBUG)         # 다른 시험이 올려 둔 값에 기대지 않게
    app.start()
    assert app.started and app.missing == []

    # 1단계: DB와 식별 정보(연결 모니터 시작 전, ISS-007)
    assert app.config.paths.db.exists() and app.identity.device_id
    assert settings_of(app.config.paths.db)["device_id"] == app.identity.device_id
    for folder in ("chroma", "rules", "logs/app"):
        assert (app.config.paths.data_root / folder).is_dir()

    # 엔진 콜백(PR #7·#10·#19): 생성 종료 → ARC, 취소 → 코디네이터
    engine = core.engine_obj
    assert engine.on_generation_end == app.runtime.mark_generation_finished
    assert engine.cancel_requested() is False
    app.coordinator.cancel()
    assert engine.cancel_requested() is True

    # 같은 LocalIndexSwitcher·index_lock, Vector DB를 넘김
    assert app.coordinator.index is app.switcher and app.sync_agent._switcher is app.switcher
    assert app.switcher.index_lock is app.index_lock
    assert app.switcher._vector_store is core.store

    # 동기화 워커: settle_s·임베더 model_id·연결 모니터·View
    assert app.sync_agent._settle_s == 9.0           # heartbeat 4초 + 2 + 3
    assert app.sync_agent._embedding_model_id == "multilingual-e5-small"
    assert app.sync_agent._monitor is app.connection_monitor and app.sync_agent._view is app.settings
    assert app.sync_agent._page_size == 150 and app.sync_agent._rules_dir == app.config.paths.rules
    assert app.sync_agent._uploader._batch_size == 30                # sync.upload_batch(P-01)
    assert app.connection_monitor._interval_s == 4.0                 # 같은 설정값(device.heartbeat_interval_s)
    assert (app.resource_monitor._cpu_bounds, app.resource_monitor._ram_bounds,
            app.resource_monitor._temp_bounds) == ((55.0, 80.0), (65.0, 90.0), (60.0, 70.0))

    # 연결 모니터는 DB 대기 시간이 짧은 View를 쓴다(ISS-075)
    assert app.connection_monitor._settings is app.monitor_settings
    assert (app.monitor_connect.timeout, app.connect.timeout) == (m.MONITOR_DB_TIMEOUT_S, m.DB_TIMEOUT_S)
    assert app.sync_agent._link_connect is app.monitor_connect   # 연결 알림 안의 삭제 지시 저장은 짧은 대기 연결로(ISS-173)
    assert app.monitor_connect.timeout < app.config.heartbeat_interval_s

    # 공통 코어(D-40): 파이프라인이 엔진·임베더·Vector DB·답변 검증기를 받는다
    parts = core.pipeline_obj.parts
    assert (parts.engine, parts.vector_store, parts.config) == (engine, core.store, app.config)
    assert isinstance(parts.embedder, FakeEmbedder) and parts.answer_checker is not None
    assert parts.risk_classifier == "classifier"
    assert core.checker_engine is engine
    assert app.coordinator.pipeline is core.pipeline_obj
    assert app.coordinator.server_timeout_s == 25.0
    assert app.coordinator.summary_log.log_dir == app.config.paths.logs   # D-39 요약 줄은 logs/query-YYYYMMDD.jsonl

    # 화면 API(ISS-139)
    assert app.worker._coordinator is app.coordinator and app.endpoints._sync is app.sync_agent
    # 사후 검증(P-01·P-09·P-10): 업로더·수신함이 동기화 3·10단계에 들어가고, 화면은 같은 수신함을 쓴다
    assert isinstance(app.sync_agent._uploader, OfflineHistoryUploader) and app.sync_agent._uploader._api is app.api
    assert app.sync_agent._inbox is app.verification_inbox and app.verification_inbox._api is app.api
    assert app.endpoints._verifications is app.verification_inbox
    # 원문 창(ISS-133): 같은 Vector DB·index_lock으로 활성 컬렉션의 본문을 읽는다
    lookup = app.endpoints._source_text
    assert isinstance(lookup, SourceTextLookup)
    assert lookup._store is core.store and lookup._index_lock is app.index_lock and lookup._connect is app.connect
    status = app.endpoints.get_status()
    assert status.status == 200 and status.body["sync"]["available"] is True

    # 스레드(R-04): 자원 모니터·연결 모니터·동기화 워커
    assert app.resource_monitor._thread.is_alive()
    assert app.connection_monitor._thread.is_alive()
    assert app.sync_agent._thread.is_alive()
    assert logging.getLogger("httpx").level == logging.WARNING      # ISS-076

    threads = [app.resource_monitor._thread, app.connection_monitor._thread, app.sync_agent._thread]
    app.stop()
    assert not app.started
    assert all(not t.is_alive() for t in threads)


def test_core_parts_are_made_in_order_after_storage(app_factory):
    core = FakeCore()
    seen: dict[str, object] = {}

    class Recording(DeviceApp):
        def _step2_core(self):
            seen["identity_before_core"] = settings_of(self.config.paths.db).get("device_id")
            super()._step2_core()

        def _step3_cleanup(self):
            seen["monitors_at_cleanup"] = (self.resource_monitor._thread, self.connection_monitor._thread)
            super()._step3_cleanup()

        def _step5_screen_and_sync(self):
            seen["monitors_before_sync"] = (self.resource_monitor._thread is not None,
                                            self.connection_monitor._thread is not None)
            super()._step5_screen_and_sync()

    app = app_factory(core, app_cls=Recording)
    app.start()
    assert seen["identity_before_core"]                         # 1단계가 2단계보다 먼저
    assert core.events == ["vector_store", "embedder", "risk_classifier", "engine", "answer_checker", "pipeline"]
    assert seen["monitors_at_cleanup"] == (None, None)          # 3단계 정리는 모니터 시작 전
    assert seen["monitors_before_sync"] == (True, True)         # 동기화 워커는 모니터 다음


def test_cleanup_steps_fail_independently(app_factory, monkeypatch, caplog):
    calls: list[str] = []

    def failing(name):
        def call(self):
            calls.append(name)
            raise sqlite3.OperationalError(f"{name} 실패")
        return call

    for name in ("discard_staged_changes", "purge_removed", "check_integrity"):
        monkeypatch.setattr(LocalIndexSwitcher, name, failing(name))
    app = app_factory()
    caplog.set_level(logging.ERROR, logger="ondevice_rag.device.main")
    app.start()
    assert calls == ["discard_staged_changes", "purge_removed", "check_integrity"]
    assert sum("시작 정리 중" in r.message for r in caplog.records) == 3
    assert app.started


def test_integrity_damage_is_reported(app_factory, monkeypatch, caplog):
    monkeypatch.setattr(LocalIndexSwitcher, "check_integrity", lambda self: True)
    app = app_factory()
    app.start()
    assert any("손상" in r.message for r in caplog.records)


def test_offline_locked_boot_does_not_start_connection_monitor(app_factory, tmp_path):
    cfg = config_for(tmp_path)
    m.open_device_database(cfg.paths)
    write_settings(cfg.paths.db, {"offline_locked": True})
    app = app_factory()
    app.start()
    assert app.connection_monitor._thread is None
    assert app.connection_monitor.current().reachable is False
    assert app.resource_monitor._thread.is_alive() and app.sync_agent._thread.is_alive()
    # 화면에서 고정을 풀면 연결 확인을 시작한다(POST /ui/offline-lock)
    reply = app.endpoints.post_offline_lock({"locked": False})
    assert reply.status == 200
    assert app.connection_monitor._thread is not None and app.connection_monitor._thread.is_alive()


def test_offline_question_runs_through_real_switcher_and_records_history(app_factory):
    # 활성 컬렉션에 문서 하나가 있는 단말기. 서버는 닿지 않으므로 오프라인으로 답한다(D-19 경로 전체)
    core = FakeCore()
    app = app_factory(core)
    m.open_device_database(app.config.paths)
    write_settings(app, {"device_status": "ACTIVE", "applied_level": 2, "db_version": 57,
                         "active_collection": "chunks_57_x"})
    conn = sqlite3.connect(app.config.paths.db)
    conn.execute("INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
                 "chunk_count, status, staged_at, activated_at) VALUES (7, 'chunks_57_x', '운용교범', '2', 1, "
                 "'MEP-803A', 0, 'ACTIVE', '2026-11-13T00:00:00+00:00', '2026-11-13T00:00:00+00:00')")
    conn.commit()
    conn.close()
    app.start()
    job_id = app.endpoints.post_query({"question": "비상 정지 절차는?"}).body["job_id"]
    deadline = time.monotonic() + 10
    while app.worker.view(job_id).state is JobState.RUNNING and time.monotonic() < deadline:
        time.sleep(0.02)
    view = app.worker.view(job_id)
    assert view.state is JobState.DONE, view
    assert view.result.processed_by is ProcessedBy.DEVICE and view.result.operating_mode is OperatingMode.OFFLINE
    # 질의 워커가 답한 직후의 상태 묶음을 남긴다(QueryWorker(snapshot=presenter.snapshot), 답변 말풍선의 동기화 시각)
    assert view.status_at_answer is not None and view.status_at_answer.db_version == 57
    assert app.endpoints.get_query(job_id).body["result"]["meta_text"].startswith("DB v57")
    (question, scope, resource), = core.pipeline_obj.calls
    assert question == "비상 정지 절차는?"
    assert scope.doc_ids == frozenset({7}) and scope.collection == "chunks_57_x" and scope.db_version == 57
    assert resource is not None and resource.cpu_percent == 10.0     # ARC.current_resource() 스냅샷
    conn = sqlite3.connect(app.config.paths.db)
    rows = conn.execute("SELECT question, upload_status, access_level_at_query FROM offline_history").fetchall()
    conn.close()
    assert rows == [("비상 정지 절차는?", "PENDING", 2)]


def test_offline_answer_shows_source_text_and_records_risk(app_factory):
    # ISS-133: 출처의 원문 창은 활성 컬렉션의 chunk 본문을 보인다(실제 조립: SourceTextLookup → Vector DB get_texts).
    # ISS-124: 파이프라인이 담은 위험도가 이력에 남는다
    import numpy as np
    from ondevice_rag.ragcore.domain.enums import RiskLevel
    from ondevice_rag.ragcore.domain.objects import ChunkRecord, SourceRef

    store = FakeVectorStore()
    text = "주 차단기를 내린 뒤 연료 밸브를 잠근다."
    store.add_chunks([ChunkRecord(chunk_id="7-00000", doc_id=7, doc_name="운용교범", version="2", page=4,
                                  section="비상 정지", access_level=1, equipment="MEP-803A", text=text, chunk_seq=0)],
                     np.eye(1, 4, dtype=np.float32), "chunks_57_x")

    class SourcesPipeline(FakePipeline):
        def run(self, question, scope, resource) -> QueryResult:
            self.calls.append((question, scope, resource))
            return QueryResult(query_id="dev-1", status=QueryStatus.ANSWERED,
                               processing_mode=FinalProcessingMode.NORMAL, processed_by=ProcessedBy.DEVICE,
                               operating_mode=OperatingMode.OFFLINE, db_version=scope.db_version,
                               answer="주 차단기를 내린다 [1][2]", risk_level=RiskLevel.HIGH,
                               sources=(SourceRef(1, "운용교범", "2", 4, "비상 정지", "7-00000"),
                                        SourceRef(2, "운용교범", "2", 5, "점검", "7-00099")))   # 없는 chunk

    class Core(FakeCore):
        def pipeline(self, parts):
            self._check("pipeline")
            self.pipeline_obj = SourcesPipeline(parts)
            return self.pipeline_obj

    app = app_factory(Core(store=store))
    m.open_device_database(app.config.paths)
    write_settings(app, {"device_status": "ACTIVE", "applied_level": 2, "db_version": 57,
                         "active_collection": "chunks_57_x"})
    conn = sqlite3.connect(app.config.paths.db)
    conn.execute("INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
                 "chunk_count, status, staged_at, activated_at) VALUES (7, 'chunks_57_x', '운용교범', '2', 1, "
                 "'MEP-803A', 1, 'ACTIVE', '2026-11-13T00:00:00+00:00', '2026-11-13T00:00:00+00:00')")
    conn.commit()
    conn.close()
    app.start()
    job_id = app.endpoints.post_query({"question": "비상 정지 절차는?"}).body["job_id"]
    deadline = time.monotonic() + 10
    while app.worker.view(job_id).state is JobState.RUNNING and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.worker.view(job_id).state is JobState.DONE
    sources = app.endpoints.get_query(job_id).body["result"]["sources"]
    assert [s["text"] for s in sources] == [text, None]      # 활성 컬렉션의 본문, 없는 chunk는 None
    conn = sqlite3.connect(app.config.paths.db)
    assert conn.execute("SELECT risk_level FROM offline_history").fetchall() == [("HIGH",)]
    conn.close()


def test_missing_core_stops_start_by_default(app_factory):
    app = app_factory(FakeCore(missing={"pipeline"}))
    with pytest.raises(DeviceStartError) as raised:
        app.start()
    assert raised.value.step == 2 and "질의 파이프라인" in str(raised.value)
    assert not app.started and app._stoppers == []


def test_missing_core_allowed_for_development(app_factory, caplog):
    core = FakeCore(missing={"vector_store", "engine"})
    app = app_factory(core, allow_missing_core=True)
    caplog.set_level(logging.WARNING)
    app.start()
    assert app.missing == ["vector_store", "engine"]
    assert isinstance(app.coordinator.pipeline, UnavailablePipeline)
    assert "pipeline" not in core.events                       # 빠진 부품이 있으면 파이프라인을 만들지 않는다
    with pytest.raises(RuntimeError, match="vector_store"):
        app.coordinator.pipeline.run("q", None, None)
    assert sum("없이 시작합니다" in r.message for r in caplog.records) == 2
    # Vector DB가 없으면 시작 정리를 건너뛰고 동기화 워커를 시작하지 않는다(전체 삭제가 30초마다 실패하지 않게)
    assert app.sync_agent is None and app.endpoints._sync is None
    assert app.endpoints._source_text is None                  # 원문 창은 '찾지 못했습니다'(ISS-133)
    assert app.endpoints.post_sync().status == 503
    assert any("동기화 워커를 시작하지 않습니다" in r.message for r in caplog.records)
    assert any("시작 정리" in r.message and r.levelno == logging.WARNING for r in caplog.records)
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    assert app.endpoints.get_status().status == 200           # 화면·상태는 동작한다


def test_missing_embedder_uses_configured_model_id(app_factory):
    app = app_factory(FakeCore(missing={"embedder"}), allow_missing_core=True)
    app.start()
    assert app.sync_agent._embedding_model_id == "multilingual-e5-small"


def test_embedder_model_id_mismatch_is_warned(app_factory, caplog):
    class OtherEmbedder(FakeEmbedder):
        model_id = "multilingual-e5-base"

    core = FakeCore()
    core.embedder = lambda config: OtherEmbedder()
    app = app_factory(core)
    app.start()
    assert app.sync_agent._embedding_model_id == "multilingual-e5-base"
    assert any("다릅니다" in r.message for r in caplog.records)


def test_failure_in_late_step_stops_started_parts(app_factory, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("rules 폴더에 쓸 수 없음")

    monkeypatch.setattr(m, "DeviceSyncAgent", broken)
    app = app_factory()
    with pytest.raises(DeviceStartError) as raised:
        app.start()
    assert raised.value.step == 5 and "OSError" in str(raised.value)
    assert app.resource_monitor._thread is None and app.connection_monitor._thread is None
    assert app.api._http.is_closed


def test_start_twice_and_stop_twice(app_factory):
    app = app_factory()
    app.start()
    with pytest.raises(RuntimeError):
        app.start()
    app.stop()
    app.stop()


def test_pinned_certificate_must_exist_for_https(tmp_path):
    cfg = DeviceConfig.from_mapping({
        "device": {"server_url": "https://server.test"},
        "models": {"device_llm": "a", "embedding": "b"},
        "paths": {"data_root": "var"},
        "tls": {"pinned_cert_path": "certs/pinned/missing.pem"},
    }, base_dir=tmp_path)
    app = DeviceApp(cfg, core=FakeCore(), sensor=FakeSensor(), transport=httpx.MockTransport(unreachable))
    with pytest.raises(DeviceStartError) as raised:
        app.start()
    assert raised.value.step == 1 and "pinned_cert_path" in str(raised.value)


@pytest.mark.skipif(os.name != "posix", reason="POSIX 파일 권한(600)만 확인한다")
def test_database_file_is_private(tmp_path):
    cfg = config_for(tmp_path)
    m.open_device_database(cfg.paths)
    assert (cfg.paths.db.stat().st_mode & 0o777) == 0o600


def test_open_database_is_idempotent(tmp_path):
    cfg = config_for(tmp_path)
    m.open_device_database(cfg.paths)
    write_settings(cfg.paths.db, {"db_version": 3})
    m.open_device_database(cfg.paths)                         # 다시 열어도 값이 남는다(CREATE … IF NOT EXISTS)
    assert settings_of(cfg.paths.db)["db_version"] == "3"


# ---------------------------------------------------------------- 실제 부품 불러오기(DefaultDeviceCore)

def test_default_core_reports_missing_modules(tmp_path, monkeypatch):
    def absent(module):
        raise ImportError(f"No module named {module}")

    monkeypatch.setattr(m.importlib, "import_module", absent)
    core, cfg = DefaultDeviceCore(), config_for(tmp_path)
    with pytest.raises(MissingComponent, match="C-26"):
        core.vector_store(cfg)
    with pytest.raises(MissingComponent, match="PassThroughAnswerChecker"):
        core.answer_checker(cfg, engine=None)
    with pytest.raises(MissingComponent, match="C-20"):
        core.pipeline(CoreParts(cfg, None, None, None, None))


def test_default_core_checks_constructor_assumption(tmp_path, monkeypatch):
    class OtherStore:
        def __init__(self, persist_dir):     # D-40은 path로 넘긴다(ChromaVectorStore(path, collection_name, client))
            self.persist_dir = persist_dir

    class Module:
        ChromaVectorStore = OtherStore

    monkeypatch.setattr(m.importlib, "import_module", lambda name: Module)
    with pytest.raises(MissingComponent, match="path"):
        DefaultDeviceCore().vector_store(config_for(tmp_path))


def test_default_core_builds_store_with_path(tmp_path, monkeypatch):
    class Store:
        def __init__(self, path, collection_name="manual_chunks", client=None):
            self.path = path
            self.collection_name = collection_name

    class Module:
        ChromaVectorStore = Store

    monkeypatch.setattr(m.importlib, "import_module", lambda name: Module)
    cfg = config_for(tmp_path)
    store = DefaultDeviceCore().vector_store(cfg)
    assert store.path == cfg.paths.chroma
    assert store.collection_name is None      # 기본 컬렉션 없음: 컬렉션을 빠뜨린 호출은 오류가 된다(ISS-084 ①)


def test_default_core_vector_store_matches_real_chroma_constructor():
    """실제 ChromaVectorStore(C-26~C-29)의 생성자가 D-40이 넘기는 인자를 받는다(chromadb 없이 서명만 본다)."""
    import inspect
    from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
    inspect.signature(ChromaVectorStore).bind(path="var/chroma", collection_name=None)


def test_device_store_without_default_collection_refuses_calls_without_collection():
    """ISS-084 ①: 단말기 조립과 같이 collection_name=None으로 만든 실제 ChromaVectorStore는 컬렉션을 빠뜨린 호출을
    기본 컬렉션(manual_chunks)으로 조용히 처리하지 않고 ValueError를 낸다(chromadb 없이 가짜 client로 본다)."""
    import numpy as np
    from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore

    class Client:                                       # 부르면 안 된다: 컬렉션 이름을 고르기 전에 막혀야 한다
        def __getattr__(self, name):
            raise AssertionError(f"client.{name}을 부르면 안 됩니다")

    store = ChromaVectorStore("var/chroma", collection_name=None, client=Client())
    with pytest.raises(ValueError):
        store.search_similar(np.zeros(4, dtype=np.float32), 3, {})
    with pytest.raises(ValueError):
        store.get_texts(["c1"])
    with pytest.raises(ValueError):
        store.count_chunks_of_document(1)


# ---------------------------------------------------------------- 공통 코어 연결 (D-40 pipeline, 실제 QueryPipeline)

class _CoreEmbedder:
    model_id = "test-embedder"
    dimension = 2

    def embed_texts(self, texts):
        import numpy as np
        return np.array([[1.0, 0.0] for _ in texts], dtype=np.float32)


class _CoreStore:
    """정해 둔 chunk 하나를 돌려주고, 검색한 컬렉션 이름을 남긴다."""

    def __init__(self):
        self.collections: list = []

    def search_similar(self, vector, k, where, collection=None):
        import numpy as np
        from ondevice_rag.ragcore.domain.objects import RetrievedChunk
        self.collections.append(collection)
        return [RetrievedChunk("1-00001", 1, "매뉴얼1", "1", 5, "점검", 1, "공통", "펌프 점검 안내", 0.9,
                               np.array([1.0, 0.0], dtype=np.float32))][:k]


class _CoreEngine:
    model_id = "test-llm"

    def generate(self, prompt, options):
        from ondevice_rag.ragcore.domain.objects import LlmOutput
        return LlmOutput("문서에서 찾았습니다 [1]", None, 0.1)


DEVICE_UUID = "6f1c2d3e-4b5a-4c7d-9e8f-0a1b2c3d4e5f"


class _CoreChecker:
    def check(self, ctx, answer):
        raise AssertionError("시험에서는 부르지 않는다")


class _CoreClassifier:
    def predict_level(self, query_vector):
        raise AssertionError("시험에서는 부르지 않는다")


def _core_parts(cfg, *, connect=None, store=None, classifier=None, checker=None):
    return CoreParts(cfg, _CoreEngine(), _CoreEmbedder(), store or _CoreStore(), checker, classifier, connect=connect)


def _log_rows(cfg) -> list[dict]:
    import json
    return [json.loads(line) for path in sorted(cfg.paths.logs.glob("query-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _device_db(cfg):
    m.open_device_database(cfg.paths)
    return m.SqliteConnector(cfg.paths.db)


def test_default_core_pipeline_builds_query_pipeline_for_device(tmp_path):
    """D-40: 실제 QueryPipeline에 부품(검증기·분류기 포함)·처리 주체 DEVICE·설정 원본·데이터 기준 폴더를 넘긴다."""
    import dataclasses
    from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
    base = config_for(tmp_path)
    cfg = dataclasses.replace(base, raw={**base.raw, "mode": {"k": {"NORMAL": 3}}})
    parts = _core_parts(cfg, classifier=_CoreClassifier(), checker=_CoreChecker())
    pipeline = DefaultDeviceCore().pipeline(parts)      # DB 연결이 없으면 규칙 적재 포장 없이 만든다
    assert isinstance(pipeline, QueryPipeline)
    assert pipeline.processed_by is ProcessedBy.DEVICE
    assert pipeline.engine is parts.engine and pipeline.embedder is parts.embedder
    assert pipeline.retriever.store is parts.vector_store
    assert pipeline.answer_checker is parts.answer_checker
    assert pipeline.risk_assessor.classifier is parts.risk_classifier   # 분류기를 빠뜨리면 위험도 판정이 약해진다
    assert pipeline.log_writer.folder == cfg.paths.logs            # 내부망 질의 요약 줄(D-39)과 같은 폴더
    assert pipeline.answer_generator.k_by_mode["NORMAL"] == 3      # 설정 원본(mode.k)이 들어간다


@pytest.mark.parametrize("method, library", [
    ("vector_store", "chromadb"),
    ("embedder", "sentence_transformers"),
])
def test_default_core_reports_missing_library_as_missing_part(tmp_path, monkeypatch, method, library):
    """생성자 안에서 불러오는 라이브러리가 없으면 빠진 부품이다(--allow-missing-core로 시작할 수 있게). 다른 모듈이
    없어서 난 오류는 진짜 결함이라 그대로 올린다."""
    import dataclasses
    for name, expected in ((library, MissingComponent), ("other_module", ModuleNotFoundError)):
        class NeedsLibrary:
            def __init__(self, **kw):
                raise ModuleNotFoundError(f"No module named '{name}'", name=name)

        module = type("Module", (), {"ChromaVectorStore": NeedsLibrary, "SentenceTransformerEmbedder": NeedsLibrary})
        monkeypatch.setattr(m.importlib, "import_module", lambda n, module=module: module)
        cfg = config_for(tmp_path)
        if method == "embedder":
            cfg = dataclasses.replace(cfg, embedding_path=tmp_path / "e5")
        with pytest.raises(expected) as raised:
            getattr(DefaultDeviceCore(), method)(cfg)
        if expected is MissingComponent:
            assert library in str(raised.value)


def test_default_core_pipeline_reports_constructor_mismatch(tmp_path, monkeypatch):
    class OldPipeline:
        def __init__(self, *, embedder, vector_store, engine):      # D-40이 넘기는 인자를 받지 않는 모양
            pass

    monkeypatch.setattr(m.importlib, "import_module", lambda name: type("Module", (), {"QueryPipeline": OldPipeline}))
    with pytest.raises(MissingComponent, match="C-20"):
        DefaultDeviceCore().pipeline(_core_parts(config_for(tmp_path)))


def test_default_core_pipeline_answers_offline_with_synced_rules(tmp_path):
    """규칙 적재 포장(D-21)으로 감싼 실제 파이프라인이 동기화로 받은 규칙을 쓰고, 단말기 컬렉션에서 검색하며,
    처리 중 전환한 질문을 단말기 처리 로그에 전체 형식으로 남긴다(D-39, ISS-162)."""
    import json
    from datetime import datetime, timezone
    from ondevice_rag.device.query.rule_aware_pipeline import RuleAwarePipeline
    from ondevice_rag.ragcore.domain.objects import SearchScope

    cfg = config_for(tmp_path)
    connect = _device_db(cfg)
    flat = json.loads((m.PROJECT_ROOT / "rules" / "v1.json").read_text(encoding="utf-8"))
    dictionaries = {key: value for key, value in flat.items() if key != "version"}
    # 동기화 규칙에만 있는 HIGH 키워드: 이 규칙이 실제로 쓰였는지 위험도로 확인한다
    dictionaries["risk_keywords"] = {**dictionaries["risk_keywords"],
                                     "HIGH": [*dictionaries["risk_keywords"]["HIGH"], "시험전용위험어"]}
    bundle = {"version": 7, "dictionaries": dictionaries}
    (cfg.paths.rules / "7.json").write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    with connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('rules_version', '7')")

    store = _CoreStore()
    pipeline = DefaultDeviceCore().pipeline(_core_parts(cfg, connect=connect, store=store))
    assert isinstance(pipeline, RuleAwarePipeline)
    assert (pipeline.current_source, pipeline.current_version) == ("synced", 7)

    scope = SearchScope(2, frozenset({1}), frozenset({1}), "chunks_7_test", 7, doc_versions={1: "1"})
    asked_at = datetime(2026, 11, 16, 9, 30, tzinfo=timezone.utc)
    result = pipeline.run("펌프 점검 방법은?", scope, None, operating_mode=OperatingMode.OFFLINE,
                          switched_to_offline=True, asked_at=asked_at, device_id=DEVICE_UUID)
    assert result.status is QueryStatus.ANSWERED and result.processed_by is ProcessedBy.DEVICE
    assert store.collections and set(store.collections) == {"chunks_7_test"}

    rows = _log_rows(cfg)
    assert len(rows) == 1
    row = rows[0]
    assert row["query_id"].startswith("dev-")
    assert (row["processed_by"], row["operating_mode"], row["switched_to_offline"], row["device_id"]) == \
           ("DEVICE", "OFFLINE", True, DEVICE_UUID)

    pipeline.run("시험전용위험어 조치 방법은?", scope, None, operating_mode=OperatingMode.OFFLINE, asked_at=asked_at)
    assert _log_rows(cfg)[-1]["risk"]["keyword_level"] == "HIGH"


def test_default_core_pipeline_starts_with_builtin_rules_when_packaged_file_is_broken(tmp_path, monkeypatch):
    """함께 설치된 기본 규칙 파일(가장 큰 번호의 rules/v<N>.json)이 깨졌고 동기화 규칙도 없으면(첫 부팅) 내장 기본 키워드로 시작한다. QueryPipeline이 그
    파일을 다시 읽어 시작이 멈추면 안 된다."""
    from ondevice_rag.device.sync import device_rule_store
    from ondevice_rag.ragcore.pipeline import query_pipeline
    broken = tmp_path / "broken_v1.json"
    broken.write_text("{깨진 JSON", encoding="utf-8")
    monkeypatch.setattr(device_rule_store, "default_rules_path", lambda: broken)
    monkeypatch.setattr(query_pipeline, "default_rules_path", lambda: broken)

    cfg = config_for(tmp_path)
    pipeline = DefaultDeviceCore().pipeline(_core_parts(cfg, connect=_device_db(cfg)))
    assert pipeline.current_source == "builtin"
    from ondevice_rag.ragcore.domain.objects import SearchScope
    scope = SearchScope(2, frozenset({1}), frozenset({1}), "chunks_1_test", 1, doc_versions={1: "1"})
    assert pipeline.run("펌프 점검 방법은?", scope, None).status is QueryStatus.ANSWERED
    from ondevice_rag.ragcore.analysis.keyword_risk_rule import KeywordRiskRule
    keywords = m.builtin_rule_bundle()["risk_keywords"]                  # QueryPipeline의 규칙 없는 기본값과 같다
    assert (tuple(keywords["HIGH"]), tuple(keywords["MEDIUM"])) == \
           (KeywordRiskRule.HIGH_KEYWORDS, KeywordRiskRule.MEDIUM_KEYWORDS)


class _CoreStoreWithIndex(_CoreStore):
    """시작 정리(LocalIndexSwitcher)가 부르는 메서드도 갖춘 가짜 Vector DB."""

    def list_collections(self):
        return ["chunks_1_test"]

    def delete_chunks_of_document(self, doc_id, collection=None):
        return 0


class _FakeModelsCore(DefaultDeviceCore):
    """모델과 Vector DB만 가짜이고, 질의 파이프라인 조립(pipeline())은 실제 D-40 코드를 쓴다."""

    def vector_store(self, config):
        return _CoreStoreWithIndex()

    def embedder(self, config):
        return _CoreEmbedder()

    def risk_classifier(self, config):
        return None

    def engine(self, config, *, cancel_requested, on_generation_end):
        return _CoreEngine()


def test_app_query_logs_end_to_end(app_factory):
    """D-39 끝까지: 조립한 App에서 coordinator → 규칙 적재 포장 → 실제 QueryPipeline → 처리 로그.
    처리 중 전환한 질문은 전체 형식 줄 하나(OFFLINE·전환 true·DEVICE·dev-·신원 저장소의 device_id),
    서버가 답한 질문은 요약 줄 하나, 처음부터 오프라인인 질문은 전체 형식 줄 하나(전환 false)."""
    from ondevice_rag.device.models import ServerUnreachable
    from ondevice_rag.ragcore.domain.api_schemas import QueryJobResponse, QueryResultBody, QuerySubmitResponse
    from ondevice_rag.ragcore.domain.enums import QueryJobStatus

    app = app_factory(_FakeModelsCore())
    app.start()
    app.connection_monitor.stop()
    cfg = app.config
    with app.connect() as conn:
        for key, value in (("device_status", "ACTIVE"), ("active_collection", "chunks_1_test"),
                           ("applied_level", "2"), ("db_version", "7")):
            conn.execute("INSERT INTO device_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        conn.execute("INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
                     "chunk_count, status, activated_at) VALUES (1, 'chunks_1_test', '매뉴얼1', '1', 1, '공통', 1, "
                     "'ACTIVE', '2026-11-16T00:00:00+00:00')")
    mode = {"value": OperatingMode.INTERNAL}
    app.runtime.decide_operating_mode = lambda: mode["value"]

    def unreachable(question, client_query_id):
        raise ServerUnreachable("서버 꺼짐")

    app.api.submit_query = unreachable

    # 1) 처리 중 전환(서버 연결 실패)
    result = app.coordinator.ask("펌프 점검 방법은?")
    assert result.status is QueryStatus.ANSWERED and result.processed_by is ProcessedBy.DEVICE
    rows = _log_rows(cfg)
    assert len(rows) == 1 and "retrieval" in rows[0]                    # 전체 형식 줄
    row = rows[0]
    assert row["query_id"].startswith("dev-") and row["query_id"] == result.query_id
    assert (row["processed_by"], row["operating_mode"], row["switched_to_offline"]) == ("DEVICE", "OFFLINE", True)
    assert row["device_id"] == app.identity.device_id and row["device_id"]

    # 2) 서버가 답함(DONE): 요약 줄만
    body = QueryResultBody(query_id="srv-20261116-abc", status=QueryStatus.ANSWERED, processed_by=ProcessedBy.SERVER,
                           operating_mode=OperatingMode.INTERNAL, db_version=7,
                           processing_mode=FinalProcessingMode.NORMAL, answer="서버 답")
    app.api.submit_query = lambda question, client_query_id: QuerySubmitResponse(job_id="j1")
    app.api.poll_query = lambda job_id, **_: QueryJobResponse(status=QueryJobStatus.DONE, stage="answer_check", result=body)
    assert app.coordinator.ask("두 번째 질문").processed_by is ProcessedBy.SERVER
    new = _log_rows(cfg)[1:]
    assert len(new) == 1 and "retrieval" not in new[0] and new[0]["query_id"] == "srv-20261116-abc"

    # 3) 처음부터 오프라인
    mode["value"] = OperatingMode.OFFLINE
    assert app.coordinator.ask("세 번째 질문").processed_by is ProcessedBy.DEVICE
    new = _log_rows(cfg)[2:]
    assert len(new) == 1 and "retrieval" in new[0]
    assert (new[0]["operating_mode"], new[0]["switched_to_offline"], new[0]["device_id"]) == \
           ("OFFLINE", False, app.identity.device_id)


def test_app_wires_db_connection_and_device_id(app_factory):
    """조립: 규칙 적재가 쓸 DB 연결을 넘기고, coordinator는 신원 저장소의 device_id를 처리 로그에 넘긴다(ISS-162)."""
    core = FakeCore()
    app = app_factory(core)
    app.start()
    assert core.pipeline_obj.parts.connect is app.connect
    assert app.identity.device_id and app.coordinator._current_device_id() == app.identity.device_id


def test_default_core_engine_passes_model_id_and_callbacks(tmp_path, monkeypatch):
    from ondevice_rag.ragcore.adapters import llama_cpp_engine

    captured = {}

    def from_path(model_path, model_id=None, **kwargs):
        captured.update(model_path=model_path, model_id=model_id, **kwargs)
        return "engine"

    monkeypatch.setattr(llama_cpp_engine.LlamaCppEngine, "from_path", staticmethod(from_path))
    cfg = DeviceConfig.from_mapping({
        "device": {"server_url": "http://s"},
        "models": {"device_llm": "qwen2.5-1.5b-instruct-q4_k_m", "embedding": "e5", "device_llm_path": "models/llm"},
    }, base_dir=tmp_path)
    cancel, end = (lambda: False), (lambda: None)
    assert DefaultDeviceCore().engine(cfg, cancel_requested=cancel, on_generation_end=end) == "engine"
    # model_id는 파일 이름이 아니라 models.device_llm(config.yaml 주석)
    assert captured == {"model_path": tmp_path / "models" / "llm", "model_id": "qwen2.5-1.5b-instruct-q4_k_m",
                        "cancel_requested": cancel, "on_generation_end": end}


def test_default_core_engine_missing_library_or_path(tmp_path, monkeypatch):
    from ondevice_rag.ragcore.adapters import llama_cpp_engine

    def no_library(*args, **kwargs):
        raise ImportError("No module named 'llama_cpp'")

    monkeypatch.setattr(llama_cpp_engine.LlamaCppEngine, "from_path", staticmethod(no_library))
    with_path = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                           "models": {"device_llm": "q", "embedding": "e", "device_llm_path": "m"}},
                                          base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="llama-cpp-python"):
        DefaultDeviceCore().engine(with_path, cancel_requested=lambda: False, on_generation_end=lambda: None)
    with pytest.raises(MissingComponent, match="device_llm_path"):
        DefaultDeviceCore().engine(config_for(tmp_path), cancel_requested=lambda: False,
                                   on_generation_end=lambda: None)


def test_default_core_embedder(tmp_path, monkeypatch):
    class Embedder:
        def __init__(self, model_path, model_id):
            self.model_path, self.model_id = model_path, model_id

    class Module:
        SentenceTransformerEmbedder = Embedder

    monkeypatch.setattr(m.importlib, "import_module", lambda name: Module)
    with pytest.raises(MissingComponent, match="embedding_path"):
        DefaultDeviceCore().embedder(config_for(tmp_path))
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e5", "embedding_path": "models/emb"}},
                                    base_dir=tmp_path)
    made = DefaultDeviceCore().embedder(cfg)
    assert (made.model_path, made.model_id) == (tmp_path / "models" / "emb", "e5")


def test_default_core_recheck_needs_logprob_engine(tmp_path):
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"}, "models": {"device_llm": "q", "embedding": "e"},
                                     "answer_check": {"device": "RECHECK"}}, base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="로그확률"):
        DefaultDeviceCore().answer_checker(cfg, engine=None)
    assert DefaultDeviceCore().answer_checker(config_for(tmp_path), engine=None) is not None   # NONE → PassThrough


def test_cancel_link_before_and_after_target():
    link = CancelLink()
    assert link() is False

    class Coordinator:
        flag = False

        def cancel_requested(self):
            return self.flag

    target = Coordinator()
    link.target = target
    assert link() is False
    target.flag = True
    assert link() is True


# ---------------------------------------------------------------- 실행(R-05)

def test_run_requires_ui_port(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "device:\n  server_url: http://server.test\nmodels:\n  device_llm: q\n  embedding: e\n", encoding="utf-8")
    with pytest.raises(DeviceConfigError, match="device.ui_port"):
        m.run(["--config-dir", str(config_dir)])


def test_web_app_needs_started_app_and_mounts_ui(app_factory):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    app = app_factory()
    with pytest.raises(RuntimeError):
        m.create_web_app(app)
    app.start()
    with TestClient(m.create_web_app(app)) as client:
        assert client.get("/ui/status").status_code == 200
        assert 'id="chat-app"' in client.get("/").text
        assert client.get("/static/chat.js").status_code == 200


def test_quiet_http_logs():
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    m.quiet_http_logs()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_no_threads_left_after_stop(app_factory):
    # 이 앱이 띄운 스레드 객체로 본다(이름으로 보면 앞 시험이 남긴 같은 이름의 스레드에 가려진다)
    app = app_factory()
    app.start()
    threads = [app.resource_monitor._thread, app.connection_monitor._thread, app.sync_agent._thread]
    assert all(t is not None and t.is_alive() for t in threads)
    app.stop()
    assert all(not t.is_alive() for t in threads)


# ---------------------------------------------------------------- 검토 반영(11-13)

class RecordingApiClient:
    """ServerApiClient를 감싸 생성 인자를 기록한다."""

    made: list[dict] = []

    def __new__(cls, base_url, token_provider=None, *, verify=True, transport=None):
        from ondevice_rag.device.remote.server_api_client import ServerApiClient

        cls.made.append({"base_url": base_url, "verify": verify, "token_provider": token_provider})
        return ServerApiClient(base_url, token_provider, verify=verify, transport=transport)


def tls_config(tmp_path, url: str, pinned: str | None) -> DeviceConfig:
    cfg = {"device": {"server_url": url}, "models": {"device_llm": "q", "embedding": "e"},
           "paths": {"data_root": "var"}}
    if pinned is not None:
        cfg["tls"] = {"pinned_cert_path": pinned}
    return DeviceConfig.from_mapping(cfg, base_dir=tmp_path)


@pytest.fixture
def recording_api(monkeypatch):
    RecordingApiClient.made = []
    monkeypatch.setattr(m, "ServerApiClient", RecordingApiClient)
    return RecordingApiClient.made


def start_with(config: DeviceConfig, **kwargs) -> DeviceApp:
    app = DeviceApp(config, core=FakeCore(), sensor=FakeSensor(), transport=httpx.MockTransport(unreachable), **kwargs)
    try:
        app.start()
    finally:
        app.stop()
    return app


def make_cert(folder: Path, name: str):
    """127.0.0.1용 자체 서명 인증서(PEM)와 키. 고정 인증서 시험에 쓴다."""
    pytest.importorskip("cryptography")
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    folder.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = folder / f"{name}.pem", folder / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    return cert_path, key_path, cert


def test_https_trusts_only_the_pinned_certificate(tmp_path, recording_api, caplog):
    import ssl

    folder = tmp_path / "certs" / "pinned"
    cert_path, _, _ = make_cert(folder, "server")
    (folder / "README.txt").write_text("설명", encoding="utf-8")
    caplog.set_level(logging.INFO, logger="ondevice_rag.device.main")
    for pinned in ("certs/pinned/", "certs/pinned/server.pem"):      # 예시 설정처럼 폴더, 또는 파일
        start_with(tls_config(tmp_path, "https://server.test", pinned))
        context = recording_api[-1]["verify"]
        assert isinstance(context, ssl.SSLContext)
        trusted = context.get_ca_certs()
        assert len(trusted) == 1 and dict(x[0] for x in trusted[0]["subject"])["commonName"] == "server"
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert any(str(cert_path) in r.getMessage() and "이 파일만 신뢰" in r.getMessage() for r in caplog.records)


def test_pinned_certificate_is_used_in_a_real_tls_handshake(tmp_path):
    # 127.0.0.1에 HTTPS 서버를 띄우고, 고정한 인증서면 연결되고 다른 인증서면 끊기는지 실제로 본다
    import http.server
    import ssl

    server_cert, server_key, _ = make_cert(tmp_path / "server", "server")
    other_cert, _, _ = make_cert(tmp_path / "other", "other")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(server_cert, server_key)
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        def verify_for(pinned: Path):
            app = DeviceApp(tls_config(tmp_path, f"https://127.0.0.1:{port}", str(pinned)), core=FakeCore())
            return app._tls_verify()

        assert httpx.get(f"https://127.0.0.1:{port}/", verify=verify_for(server_cert), timeout=5).text == "ok"
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            httpx.get(f"https://127.0.0.1:{port}/", verify=verify_for(other_cert), timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize("pinned, files, message", [
    (None, [], "pinned_cert_path"),
    ("certs/pinned/", [], "0개"),
    ("certs/pinned/", ["a.pem", "b.crt"], "2개"),
    ("certs/pinned/", ["server.cer"], "0개"),           # .cer(대개 DER)는 고르지 않는다
    ("certs/none.pem", [], "없습니다"),
    ("certs/pinned/bad.pem", ["bad.pem"], "PEM 형식"),   # PEM이 아닌 내용
])
def test_https_without_usable_pinned_certificate_stops(tmp_path, recording_api, pinned, files, message):
    folder = tmp_path / "certs" / "pinned"
    folder.mkdir(parents=True)
    for name in files:
        (folder / name).write_bytes(b"\x30\x82\x01\x0a not a pem")
    app = DeviceApp(tls_config(tmp_path, "https://server.test", pinned), core=FakeCore(), sensor=FakeSensor(),
                    transport=httpx.MockTransport(unreachable))
    with pytest.raises(DeviceStartError) as raised:
        app.start()
    assert raised.value.step == 1 and message in str(raised.value)
    assert recording_api == []                                                     # 클라이언트를 만들기 전에 멈춘다


def test_http_needs_explicit_permission(tmp_path, recording_api, caplog):
    config = tls_config(tmp_path, "http://server.test", "certs/none.pem")
    app = DeviceApp(config, core=FakeCore(), sensor=FakeSensor(), transport=httpx.MockTransport(unreachable))
    with pytest.raises(DeviceStartError, match="allow-insecure-http") as raised:
        app.start()
    assert raised.value.step == 1 and recording_api == []
    caplog.set_level(logging.WARNING, logger="ondevice_rag.device.main")
    start_with(config, allow_insecure_http=True)
    assert recording_api[-1]["verify"] is True
    assert any("암호화하지 않습니다" in r.getMessage() for r in caplog.records)


def test_token_provider_reads_identity_token_and_identity_uses_short_connection(app_factory):
    app = app_factory()
    app.start()
    assert app.identity._connect is app.monitor_connect                           # 토큰 재저장도 짧은 대기(ISS-075)
    with pytest.raises(ServerApiError, match="TOKEN_INVALID"):
        app.api._auth_headers()                                                   # 토큰을 받기 전
    app.identity._token = "tok-1"
    assert app.api._auth_headers() == {"Authorization": "Bearer tok-1"}


def test_startup_damage_reaches_the_next_plan_request(app_factory):
    # ACTIVE 문서의 chunk_count(3)와 Vector DB의 chunk 수(0)가 다르다 → 시작 검사가 손상 → 다음 계획 요청에 catalog_damaged
    app = app_factory()
    m.open_device_database(app.config.paths)
    write_settings(app, {"applied_level": 1, "db_version": 5, "active_collection": "chunks_5_x"})
    conn = sqlite3.connect(app.config.paths.db)
    conn.execute("INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, "
                 "chunk_count, status, staged_at, activated_at) VALUES (1, 'chunks_5_x', '교범', '1', 1, '공통', 3, "
                 "'ACTIVE', '2026-11-13T00:00:00+00:00', '2026-11-13T00:00:00+00:00')")
    conn.commit()
    conn.close()
    app.start()
    assert app.switcher.catalog_damaged is True
    assert app.sync_agent._plan_request().catalog_damaged is True


def test_pipeline_returning_none(app_factory):
    core = FakeCore()
    core.pipeline = lambda parts: None
    app = app_factory(core)
    with pytest.raises(DeviceStartError, match="None"):
        app.start()


def test_restart_does_not_pile_up_missing_parts(app_factory):
    app = app_factory(FakeCore(missing={"engine"}), allow_missing_core=True)
    app.start()
    app.stop()
    app.start()
    assert app.missing == ["engine"]


def test_missing_classifier_never_stops_start(app_factory, caplog):
    caplog.set_level(logging.WARNING, logger="ondevice_rag.device.main")
    for core in (FakeCore(missing={"risk_classifier"}), FakeCore()):
        if not core.missing:
            core.risk_classifier = lambda config: None
        app = app_factory(core)
        app.start()
        assert app.missing == [] and core.pipeline_obj.parts.risk_classifier is None
        app.stop()
    assert sum("키워드 규칙만으로" in r.message for r in caplog.records) == 2


def test_broken_sensor_stops_at_step_4(app_factory):
    class BrokenSensor(FakeSensor):
        def read_cpu_percent(self) -> float:
            raise OSError("센서 고장")

    app = app_factory(sensor=BrokenSensor())
    with pytest.raises(DeviceStartError) as raised:
        app.start()
    assert raised.value.step == 4
    assert app.resource_monitor._thread is None and app.connection_monitor._thread is None
    assert app.api._http.is_closed


def test_construct_keeps_real_errors_inside_constructor(tmp_path, monkeypatch):
    class Buggy:
        def __init__(self, path, collection_name=None):
            len(None)                           # 생성자 안의 진짜 결함

    class Missing:
        def __init__(self, path, collection_name=None):
            raise FileNotFoundError("chroma.sqlite3")

    for cls, expected in ((Buggy, TypeError), (Missing, MissingComponent)):
        module = type("Module", (), {"ChromaVectorStore": cls})
        monkeypatch.setattr(m.importlib, "import_module", lambda name, module=module: module)
        with pytest.raises(expected):
            DefaultDeviceCore().vector_store(config_for(tmp_path))


def test_default_core_engine_with_empty_model_folder(tmp_path, monkeypatch):
    from ondevice_rag.ragcore.adapters import llama_cpp_engine

    def empty_folder(*args, **kwargs):
        raise FileNotFoundError("models/llm에서 GGUF 모델 파일을 하나로 정할 수 없습니다(찾은 수: 0)")

    monkeypatch.setattr(llama_cpp_engine.LlamaCppEngine, "from_path", staticmethod(empty_folder))
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e", "device_llm_path": "models/llm"}},
                                    base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="모델 파일이 없습니다"):
        DefaultDeviceCore().engine(cfg, cancel_requested=lambda: False, on_generation_end=lambda: None)


def test_default_core_risk_classifier(tmp_path):
    joblib = pytest.importorskip("joblib")
    core = DefaultDeviceCore()
    assert core.risk_classifier(config_for(tmp_path)) is None                     # 경로를 적지 않음
    folder = tmp_path / "models" / "risk_classifier"
    folder.mkdir(parents=True)
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e",
                                                "risk_classifier_path": "models/risk_classifier/"}},
                                    base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="0개"):
        core.risk_classifier(cfg)                                                  # 빈 폴더
    # 학습 스크립트(E-04)가 남기는 모양 {"model", "embedding_model_id"}. 모델은 predict·classes_·n_features_in_이 있는
    # 실제 scikit-learn 분류기여야 모델을 검사하는 분류기(C-11)에서도 읽힌다. 이 시험은 '읽혀서 분류기가 만들어지는지'만
    # 본다(지금 main의 분류기는 읽은 값을 그대로 두므로 예측까지 되는지는 C-11 분류기에서 확인한다)
    linear_model = pytest.importorskip("sklearn.linear_model")
    model = linear_model.LogisticRegression().fit([[0, 0, 0, 0], [1, 1, 1, 1], [2, 2, 2, 2]], ["LOW", "MEDIUM", "HIGH"])
    joblib.dump({"model": model, "embedding_model_id": "e"}, folder / "risk.joblib")
    classifier = core.risk_classifier(cfg)
    assert classifier is not None and classifier.model is not None


def test_default_core_risk_classifier_that_could_not_load(tmp_path, monkeypatch):
    # SklearnRiskClassifier는 파일을 읽지 못하면 조용히 model=None으로 두고 질문할 때에야 오류를 낸다. 시작할 때 드러낸다
    (tmp_path / "risk.joblib").write_bytes(b"x")

    class Unloaded:
        def __init__(self, model_path):
            self.model = None

    monkeypatch.setattr(m.importlib, "import_module",
                        lambda name: type("Module", (), {"SklearnRiskClassifier": Unloaded}))
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e",
                                                "risk_classifier_path": str(tmp_path / "risk.joblib")}},
                                    base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="모델을 읽지 못했습니다"):
        DefaultDeviceCore().risk_classifier(cfg)


def _classifier_module(cls):
    return lambda name: type("Module", (), {"SklearnRiskClassifier": cls})


def test_default_core_passes_embedding_model_id_only_when_supported(tmp_path, monkeypatch):
    # 다른 임베딩 모델로 학습한 분류기를 거르게 models.embedding을 넘긴다. 받지 않는 생성자에는 넘기지 않는다
    # (넘기면 생성 방법이 달라 분류기가 빠진다)
    (tmp_path / "risk.joblib").write_bytes(b"x")
    seen: dict[str, object] = {}

    class WithId:
        def __init__(self, model_path, expected_dimension=None, expected_embedding_model_id=None):
            seen["with"] = (expected_dimension, expected_embedding_model_id)
            self.model = object()

    class WithoutId:
        def __init__(self, model_path):
            seen["without"] = model_path
            self.model = object()

    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "multilingual-e5-small",
                                                "risk_classifier_path": str(tmp_path / "risk.joblib")}},
                                    base_dir=tmp_path)
    for cls in (WithId, WithoutId):
        monkeypatch.setattr(m.importlib, "import_module", _classifier_module(cls))
        assert DefaultDeviceCore().risk_classifier(cfg).model is not None
    assert seen == {"with": (None, "multilingual-e5-small"), "without": str(tmp_path / "risk.joblib")}


def test_default_core_classifier_from_other_embedding_model_is_missing(tmp_path, monkeypatch):
    # 분류기가 학습한 임베딩 모델이 다르다고 거부하면 '분류기 없음'(앱은 키워드 규칙만으로 판정, 설계 4.5절)
    (tmp_path / "risk.joblib").write_bytes(b"x")

    class Mismatched:
        def __init__(self, model_path, expected_embedding_model_id=None):
            raise ValueError("Risk model was trained with a different embedding model")

    monkeypatch.setattr(m.importlib, "import_module", _classifier_module(Mismatched))
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e",
                                                "risk_classifier_path": str(tmp_path / "risk.joblib")}},
                                    base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="different embedding model"):
        DefaultDeviceCore().risk_classifier(cfg)


@pytest.mark.parametrize("model_dim, embed_dim, kept", [
    (4, 4, True),            # FakeEmbedder.dimension = 4
    (8, 4, False),           # 다른 임베딩 모델로 학습한 분류기
    (None, 4, True),         # 분류기 차원을 알 수 없으면 보지 않는다
    (8, None, True),         # 임베딩 차원을 알 수 없으면 보지 않는다
    ("numpy8", 4, False),    # numpy 정수도 차원으로 본다
])
def test_classifier_with_other_dimension_falls_back_to_keywords(app_factory, caplog, model_dim, embed_dim, kept):
    if model_dim == "numpy8":
        model_dim = pytest.importorskip("numpy").int64(8)

    class Model:
        pass

    class Classifier:
        def __init__(self):
            self.model = Model()
            if model_dim is not None:
                self.model.n_features_in_ = model_dim

    core = FakeCore()
    core.risk_classifier = lambda config: Classifier()
    if embed_dim is None:
        core.embedder = lambda config: type("NoDim", (), {"model_id": "multilingual-e5-small"})()
    app = app_factory(core)
    caplog.set_level(logging.WARNING, logger="ondevice_rag.device.main")
    app.start()                                                    # 어느 경우든 시작은 멈추지 않는다
    assert (app.risk_classifier is not None) is kept
    assert (core.pipeline_obj.parts.risk_classifier is not None) is kept
    warned = any("입력 차원" in r.getMessage() and "키워드 규칙만으로" in r.getMessage() for r in caplog.records)
    assert warned is (not kept)


def test_single_file_rules(tmp_path):
    (tmp_path / "a.PEM").write_text("x", encoding="utf-8")
    assert m.single_file(tmp_path / "a.PEM", (".pem",), "인증서") == tmp_path / "a.PEM"
    assert m.single_file(tmp_path, (".pem",), "인증서") == tmp_path / "a.PEM"   # 확장자 대소문자 무시
    with pytest.raises(FileNotFoundError):
        m.single_file(tmp_path / "없음", (".pem",), "인증서")


# ---------------------------------------------------------------- 실행 진입점

def write_config_dir(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "device:\n  server_url: http://server.test\n  ui_port: 8765\n"
        "models:\n  device_llm: q\n  embedding: e\n", encoding="utf-8")
    return config_dir


def test_run_checks_web_server_before_starting(tmp_path, monkeypatch):
    built = []

    def never_build(*args, **kwargs):
        built.append(args)
        raise AssertionError("만들면 안 된다")

    def no_web():
        raise m.WebServerUnavailable("fastapi 없음")

    monkeypatch.setattr(m, "DeviceApp", never_build)
    monkeypatch.setattr(m, "load_web_server", no_web)
    with pytest.raises(m.WebServerUnavailable):
        m.run(["--config-dir", str(write_config_dir(tmp_path)), "--allow-missing-core"])
    assert built == []                                                             # 모델 적재·스레드 전에 멈춘다


def test_run_binds_localhost_and_stops_after_server(tmp_path, monkeypatch):
    events: list = []

    class FakeUvicorn:
        @staticmethod
        def run(web, **kwargs):
            events.append(("serve", web, kwargs))

    class FakeApp:
        def __init__(self, config, *, allow_missing_core, allow_insecure_http):
            events.append(("build", config.paths.data_root, allow_missing_core, allow_insecure_http))
            self.started = False

        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(m, "load_web_server", lambda: FakeUvicorn)
    monkeypatch.setattr(m, "DeviceApp", FakeApp)
    monkeypatch.setattr(m, "create_web_app", lambda app: "web-app")
    monkeypatch.setattr(m, "configure_logging", lambda paths: events.append("logging"))
    assert m.run(["--config-dir", str(write_config_dir(tmp_path)), "--allow-missing-core",
                  "--allow-insecure-http"]) == 0
    # 상대 경로(data_root 기본 var)는 설정 폴더가 아니라 프로그램 폴더 기준
    assert events == ["logging", ("build", m.PROJECT_ROOT / "var", True, True), "start",
                      ("serve", "web-app", {"host": "127.0.0.1", "port": 8765, "log_config": None,
                                            "access_log": False}), "stop"]


def _patch_run(monkeypatch, uvicorn_run, events):
    class FakeApp:
        def __init__(self, config, *, allow_missing_core, allow_insecure_http):
            pass

        def start(self):
            events.append("start")

        def stop(self):
            events.append(("stop", signal.getsignal(signal.SIGTERM)))

    monkeypatch.setattr(m, "load_web_server", lambda: type("FakeUvicorn", (), {"run": staticmethod(uvicorn_run)}))
    monkeypatch.setattr(m, "DeviceApp", FakeApp)
    monkeypatch.setattr(m, "create_web_app", lambda app: "web-app")
    monkeypatch.setattr(m, "configure_logging", lambda paths: None)


def test_run_stops_app_when_uvicorn_re_raises_sigterm(tmp_path, monkeypatch):
    """systemctl stop·재부팅(R-13): uvicorn은 정상 종료 뒤 받은 SIGTERM을 원래 처리기로 되돌려 다시 낸다.
    그 처리기가 KeyboardInterrupt를 내야 uvicorn.run이 정상 반환하고 App.stop이 돈다(기본 동작이면 즉시 종료)."""
    events: list = []
    original = signal.getsignal(signal.SIGTERM)

    def uvicorn_run(web, **kwargs):
        handler = signal.getsignal(signal.SIGTERM)
        events.append(("serve", handler is signal.default_int_handler))
        if handler is not signal.default_int_handler:   # 고쳐지지 않았으면 신호를 내지 않는다(시험 프로세스가 죽지 않게)
            return
        try:                                            # uvicorn.main.run: server.run() 안에서 raise_signal, 밖에서 KeyboardInterrupt
            signal.raise_signal(signal.SIGTERM)
        except KeyboardInterrupt:
            events.append("interrupted")

    _patch_run(monkeypatch, uvicorn_run, events)
    assert m.run(["--config-dir", str(write_config_dir(tmp_path))]) == 0
    assert events == ["start", ("serve", True), "interrupted", ("stop", original)]
    assert signal.getsignal(signal.SIGTERM) == original   # 나온 뒤 원래 처리기로 되돌림


def test_run_stops_app_when_signal_arrives_outside_uvicorn(tmp_path, monkeypatch):
    """화면 서버를 열기 직전·닫은 직후에 온 종료 신호(KeyboardInterrupt)도 App을 멈추고 0으로 끝난다."""
    events: list = []

    def uvicorn_run(web, **kwargs):
        events.append("serve")
        raise KeyboardInterrupt

    _patch_run(monkeypatch, uvicorn_run, events)
    try:
        code = m.run(["--config-dir", str(write_config_dir(tmp_path))])
    except KeyboardInterrupt:   # 밖으로 새면 pytest 전체가 멈추므로 실패로 바꾼다
        pytest.fail("KeyboardInterrupt가 run() 밖으로 나왔습니다")
    assert code == 0
    assert events[:2] == ["start", "serve"] and events[2][0] == "stop"


def test_sigterm_handler_is_left_alone_off_main_thread():
    """신호 처리기는 주 스레드에서만 바꿀 수 있다. 다른 스레드에서는 바꾸지 않고 오류도 내지 않는다."""
    original = signal.getsignal(signal.SIGTERM)
    seen: list = []

    def worker():
        with m.sigterm_as_keyboard_interrupt():
            seen.append(signal.getsignal(signal.SIGTERM))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert seen == [original]
    assert signal.getsignal(signal.SIGTERM) == original


def test_main_reports_errors(tmp_path, monkeypatch, capsys, caplog):
    assert m.main(["--config-dir", str(tmp_path / "없는 폴더")]) == 2               # 설정을 읽지 못함
    assert "설정 파일을 읽지 못했습니다" in capsys.readouterr().err

    def failing_run(argv):
        try:
            raise OSError("디스크 가득 참")
        except OSError as cause:
            raise DeviceStartError(1, "OSError: 디스크 가득 참") from cause

    monkeypatch.setattr(m, "run", failing_run)
    caplog.set_level(logging.ERROR, logger="ondevice_rag.device.main")
    assert m.main([]) == 2
    (record,) = [r for r in caplog.records if "단말기 시작 1단계 실패" in r.message]
    assert record.exc_info and record.exc_info[0] is OSError                      # 원인 traceback을 남긴다


def test_configure_logging_twice_adds_handlers_once(tmp_path):
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    paths = m.DevicePaths(tmp_path / "var")
    try:
        m.configure_logging(paths)
        m.configure_logging(paths)
        added = [h for h in root.handlers if h not in before]
        assert sorted(h.get_name() for h in added) == sorted(m._LOG_HANDLER_NAMES)
        assert (paths.logs / "app" / "device.log").exists()
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level)


def test_broken_classifier_file_never_stops_start(tmp_path, app_factory, caplog):
    # 깨진 joblib(또는 학습한 쪽과 다른 scikit-learn)도 '분류기 없음'으로 다룬다(설계 4.5절)
    pytest.importorskip("joblib")
    folder = tmp_path / "models" / "risk_classifier"
    folder.mkdir(parents=True)
    (folder / "risk.joblib").write_bytes(b"not a pickle")
    cfg = DeviceConfig.from_mapping({"device": {"server_url": "http://s"},
                                     "models": {"device_llm": "q", "embedding": "e",
                                                "risk_classifier_path": "models/risk_classifier/"}},
                                    base_dir=tmp_path)
    with pytest.raises(MissingComponent, match="모델을 읽지 못했습니다"):
        DefaultDeviceCore().risk_classifier(cfg)

    core = FakeCore()

    def unexpected(config):
        raise AttributeError("Can't get attribute '_RemovedInSklearn' on <module 'sklearn'>")

    core.risk_classifier = unexpected
    app = app_factory(core)
    caplog.set_level(logging.WARNING, logger="ondevice_rag.device.main")
    app.start()                                                    # 엄격 모드에서도 멈추지 않는다
    assert app.risk_classifier is None and core.pipeline_obj.parts.risk_classifier is None
    assert any("키워드 규칙만으로" in r.getMessage() and r.exc_info for r in caplog.records)


def test_construct_builds_classes_without_signature(tmp_path, monkeypatch):
    class FromDict(dict):                    # 내장형 하위 클래스: inspect.signature가 ValueError를 낸다
        pass

    monkeypatch.setattr(m.importlib, "import_module", lambda name: type("Module", (), {"ChromaVectorStore": FromDict}))
    made = DefaultDeviceCore().vector_store(config_for(tmp_path))
    assert isinstance(made, FromDict) and made["path"] == config_for(tmp_path).paths.chroma


def test_load_web_server_checks_jinja2(monkeypatch):
    real = m.importlib.import_module

    def without_jinja2(name):
        if name == "jinja2":
            raise ImportError("No module named 'jinja2'")
        return real(name) if name != "fastapi" else object()

    monkeypatch.setattr(m.importlib, "import_module", without_jinja2)
    with pytest.raises(m.WebServerUnavailable, match="jinja2"):
        m.load_web_server()


def test_main_logs_unexpected_errors(monkeypatch, caplog):
    def broken_run(argv):
        raise RuntimeError("uvicorn이 포트를 열지 못함")

    monkeypatch.setattr(m, "run", broken_run)
    caplog.set_level(logging.ERROR, logger="ondevice_rag.device.main")
    assert m.main([]) == 1
    (record,) = [r for r in caplog.records if "예기치 않게 멈췄습니다" in r.getMessage()]
    assert record.exc_info[0] is RuntimeError


# ---- single_file (고정 인증서 폴더에서 파일 고르기. 변이 시험 보강)


def test_single_file_ignores_subdirectories_named_like_certificates(tmp_path):
    (tmp_path / "dir.pem").mkdir()
    only = tmp_path / "server.pem"
    only.write_text("x", encoding="utf-8")
    assert m.single_file(tmp_path, (".pem", ".crt"), "고정 인증서") == only
    only.unlink()
    with pytest.raises(ValueError, match="0개"):          # 하위 폴더만 있으면 인증서가 없는 것이다
        m.single_file(tmp_path, (".pem", ".crt"), "고정 인증서")


def test_single_file_matches_suffix_case_insensitively(tmp_path):
    upper = tmp_path / "SERVER.PEM"
    upper.write_text("x", encoding="utf-8")
    assert m.single_file(tmp_path, (".pem", ".crt"), "고정 인증서") == upper


def test_single_file_missing_path_message(tmp_path):
    with pytest.raises(FileNotFoundError, match="경로가 없습니다"):
        m.single_file(tmp_path / "none", (".pem",), "고정 인증서")


# 아래 세 시험은 os.name을 바꾸지 않는다. Pi(Python 3.11)에서 os.name을 "nt"로 바꾸자 pytest가 WindowsPath 오류로
# 통째로 멈췄다(ISS-190). 3.11의 Path는 os.name대로 다른 OS의 경로를 만들려다 실패한다. 분기는 posix 값으로 고른다.

def test_database_permission_branch_sets_600_on_db_and_sidecar_files(tmp_path, monkeypatch):
    # POSIX가 아닌 PC에서도 권한을 거는 분기를 본다(실제 권한은 위 test_database_file_is_private가 POSIX에서 확인한다)
    cfg = config_for(tmp_path)
    m.open_device_database(cfg.paths)
    db = cfg.paths.db
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).write_bytes(b"")
    calls = []
    monkeypatch.setattr(m, "initialize_database", lambda *args, **kwargs: None)   # 스키마 적용은 위에서 끝났다
    monkeypatch.setattr(m.os, "chmod", lambda path, mode: calls.append((str(path), mode)))
    m.open_device_database(cfg.paths, posix=True)
    assert sorted(calls) == sorted([(str(db), 0o600), (str(db) + "-wal", 0o600), (str(db) + "-shm", 0o600)])


def test_database_permission_branch_also_covers_migration_backups(tmp_path, monkeypatch):
    # ISS-178: 이관 전 백업(<db>.bak-v<버전>)에도 등록 비밀값·토큰이 그대로 있어 600이어야 한다(T-04)
    cfg = config_for(tmp_path)
    m.open_device_database(cfg.paths)
    db = cfg.paths.db
    Path(str(db) + ".bak-v1").write_bytes(b"")
    Path(str(db) + ".bak-v2").write_bytes(b"")
    Path(str(db) + "x.bak-v1").write_bytes(b"")          # 다른 파일의 백업은 대상이 아니다
    calls = []
    monkeypatch.setattr(m, "initialize_database", lambda *args, **kwargs: None)
    monkeypatch.setattr(m.os, "chmod", lambda path, mode: calls.append((str(path), mode)))
    m.open_device_database(cfg.paths, posix=True)
    assert (str(db) + ".bak-v1", 0o600) in calls and (str(db) + ".bak-v2", 0o600) in calls
    assert all("x.bak-v1" not in path for path, _ in calls)


def test_database_permission_branch_is_skipped_off_posix(tmp_path, monkeypatch):
    cfg = config_for(tmp_path)
    calls = []
    monkeypatch.setattr(m.os, "chmod", lambda path, mode: calls.append(path))
    m.open_device_database(cfg.paths, posix=False)
    assert calls == [] and cfg.paths.db.exists()


def test_database_permission_default_follows_os(tmp_path, monkeypatch):
    # posix를 주지 않으면(단말기 App 시작 경로) 지금 OS를 따른다: POSIX면 권한을 걸고 Windows면 건너뛴다
    cfg = config_for(tmp_path)
    calls = []
    monkeypatch.setattr(m.os, "chmod", lambda path, mode: calls.append((str(path), mode)))
    m.open_device_database(cfg.paths)
    db = str(cfg.paths.db)
    if os.name == "posix":   # -wal·-shm은 연결을 닫을 때 지워질 수 있어 DB 파일만 꼭 있어야 한다
        assert (db, 0o600) in calls and all(path in (db, db + "-wal", db + "-shm") and mode == 0o600 for path, mode in calls)
    else:
        assert calls == []


def test_dimension_that_cannot_be_read_skips_the_check(app_factory):
    # 차원 property가 오류를 내도 시작은 멈추지 않고 분류기를 그대로 쓴다(검사만 건너뜀)
    class Model:
        @property
        def n_features_in_(self):
            raise RuntimeError("지연 적재 실패")

    class Classifier:
        model = Model()

    core = FakeCore()
    core.risk_classifier = lambda config: Classifier()
    app = app_factory(core)
    app.start()
    assert app.risk_classifier is not None
