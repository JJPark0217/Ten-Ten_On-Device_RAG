"""통합 시험용 단말기 하네스: 단말기 부품을 D-40처럼 엮는다.

Device           연결 확인 부품(DB·설정 View·신원 저장소·ServerApiClient·ConnectionMonitor). 상대는 RealDeviceServer다.
DeviceQueryStack Device에 질의 부품(자원 제어기·로컬 색인·RuleAwarePipeline→QueryPipeline·오프라인 이력·요약 로그·
                 DeviceQueryCoordinator)을 더한다. 모델과 Vector DB만 가짜(FakeEmbedder·FakeStore·GatedEngine)다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import httpx
import numpy as np

from ondevice_rag.device.main import SCHEMA_PATH, SqliteConnector
from ondevice_rag.device.query.device_query_coordinator import DeviceQueryCoordinator
from ondevice_rag.device.query.query_progress import QueryProgress
from ondevice_rag.device.query.query_summary_log import QuerySummaryLog
from ondevice_rag.device.query.rule_aware_pipeline import RuleAwarePipeline, RulesVersionSetting
from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.runtime.adaptive_runtime_controller import AdaptiveRuntimeController
from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
from ondevice_rag.device.runtime.resource_monitor import ResourceMonitor
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository, DeviceSettingsView
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync.device_rule_store import DeviceRuleStore
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.ragcore.domain.objects import LlmOutput, RetrievedChunk
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline

from .real_device_server import RealDeviceServer

GATE_TIMEOUT_S = 15.0       # 막힌 가짜 sLLM이 영원히 기다리지 않게 하는 안전 제한(시험이 풀어 주지 못한 경우)


class Device:
    """D-40처럼 엮은 단말기 한 대. restart()는 같은 DB로 부품을 새로 만든다(재부팅)."""

    def __init__(self, db_path, server: RealDeviceServer) -> None:
        self.db_path = db_path
        self.server = server
        initialize_database(db_path, SCHEMA_PATH)
        self.connect = SqliteConnector(db_path)
        self._build()

    def _build(self) -> None:
        holder: dict[str, DeviceIdentityStore] = {}
        # sleep을 없앤다: 질의 제출 재시도(1초·2초 대기)를 기다리지 않는다. 재시도 횟수는 시험이 세지 않는다
        self.api = ServerApiClient("http://server.test", token_provider=lambda: holder["identity"].token,
                                   transport=httpx.MockTransport(self.server.handle), sleep=lambda seconds: None)
        self.identity = holder["identity"] = DeviceIdentityStore(self.connect, self.api, device_name="단말기-시험")
        self.settings = DeviceSettingsView(self.connect)
        self.identity.ensure_identity()
        self.monitor = ConnectionMonitor(self.settings, self.api, self.identity, interval_s=60.0)

    def restart(self) -> None:
        self.api.close()
        self._build()

    def check(self, times: int = 1):
        for _ in range(times):
            self.monitor._check_once()
        return self.monitor.current()

    def saved_token(self) -> str | None:
        """DB(device_settings)에 저장된 토큰. 토큰 판단은 identity.token(메모리)으로 하고, 이것은 저장 확인용이다(ISS-083)."""
        with self.connect() as conn:
            return DeviceSettingsRepository().get(conn, "device_token") or None

    def close(self) -> None:
        self.api.close()


def approved(device: Device, access_level: int = 2) -> None:
    """등록 → 관리자 승인 → 토큰 수령까지 마친다(마지막 heartbeat가 성공했으니 연결된 상태다)."""
    device.check()
    device.server.approve(access_level=access_level)
    link = device.check()
    assert link.device_status is DeviceStatus.ACTIVE and link.reachable


# ---------------------------------------------------------------- 가짜 모델·Vector DB

class FakeEmbedder:
    model_id = "test-embedder"
    dimension = 2

    def embed_texts(self, texts):
        return np.array([[1.0, 0.0] for _ in texts], dtype=np.float32)


class FakeStore:
    """질문과 상관없이 정해 둔 chunk를 돌려주는 Vector DB. where(권한 필터)는 일부러 무시한다 → 걸러내는 것은 검색기 몫이다."""

    def __init__(self, items: list[RetrievedChunk]) -> None:
        self.items = items

    def search_similar(self, vector, k, where, collection=None):
        return self.items[:k]


class GatedEngine:
    """가짜 sLLM. block()하면 generate가 release()까지 멈춘다. entered는 generate에 들어왔음을 알린다."""

    model_id = "test-llm"

    def __init__(self, answer: str = "문서에서 찾았습니다 [1]") -> None:
        self.answer = answer
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.calls = 0

    def block(self) -> None:
        self.gate.clear()

    def release(self) -> None:
        self.gate.set()

    def generate(self, prompt, options):
        self.calls += 1
        self.entered.set()
        if not self.gate.wait(GATE_TIMEOUT_S):
            raise TimeoutError("가짜 sLLM이 풀리지 않았습니다")
        return LlmOutput(self.answer, None, 0.1)


def chunk(doc_id: int, access_level: int, *, text: str = "펌프 점검 안내", version: str = "1",
          similarity: float = 0.9) -> RetrievedChunk:
    return RetrievedChunk(f"{doc_id}-00001", doc_id, f"매뉴얼{doc_id}", version, 5, "점검", access_level, "공통", text,
                          similarity, np.array([1.0, 0.0], dtype=np.float32))


class ModelSide:
    """서버 또는 단말기 한쪽의 공통 코어: 가짜 모델 + 실제 QueryPipeline + 처리 로그 폴더."""

    def __init__(self, root: Path, chunks: list[RetrievedChunk], engine: GatedEngine | None = None) -> None:
        self.root = Path(root)
        self.store = FakeStore(chunks)
        self.engine = engine or GatedEngine()

    def pipeline(self, rule_bundle=None) -> QueryPipeline:
        return QueryPipeline(embedder=FakeEmbedder(), vector_store=self.store, engine=self.engine,
                             log_writer=QueryLogWriter(self.root), rule_bundle=rule_bundle)

    def log_rows(self) -> list[dict]:
        """처리 로그(query-*.jsonl)의 모든 줄. 단말기 쪽은 내부망 요약 줄도 같은 파일에 들어 있다."""
        rows: list[dict] = []
        for path in sorted((self.root / "logs").glob("query-*.jsonl")):
            rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return rows

    def full_rows(self) -> list[dict]:
        """전체 형식 줄만(요약 줄은 risk 등이 없다)."""
        return [row for row in self.log_rows() if "retrieval" in row]


# ---------------------------------------------------------------- 단말기 질의 부품

class DeviceQueryStack:
    """Device + 질의 부품. coordinator.ask(question)이 진입점이다.

    documents   단말기 로컬 색인에 ACTIVE로 둘 문서 [(doc_id, access_level), …]. 비우면 '문서 없음'(EmptyLocalIndex)
    """

    COLLECTION = "chunks_1_test"

    def __init__(self, device: Device, tmp_path: Path, model: ModelSide, *, documents=((1, 1),),
                 server_timeout_s: float = 30.0, applied_level: int = 2) -> None:
        self.device, self.model = device, model
        self.threads: list[AskThread] = []
        self.rules_dir = Path(tmp_path) / "device_rules"
        self.rules_dir.mkdir(exist_ok=True)
        self._seed(documents, applied_level)
        self.resource_monitor = ResourceMonitor(object())          # start()하지 않는다: 스냅샷 없음 → 파이프라인은 자원을 모른다
        self.runtime = AdaptiveRuntimeController(device.settings, device.monitor, self.resource_monitor)
        self.switcher = LocalIndexSwitcher(device.connect)
        self.history = OfflineHistoryRepository()
        self.progress = QueryProgress()
        self.pipeline = RuleAwarePipeline(
            lambda bundle: model.pipeline(bundle), DeviceRuleStore(self.rules_dir),
            RulesVersionSetting(device.connect, DeviceSettingsRepository()))
        self.summary_log = QuerySummaryLog(model.root / "logs")
        self.coordinator = DeviceQueryCoordinator(
            settings=device.settings, runtime=self.runtime, server=device.api, index=self.switcher,
            pipeline=self.pipeline, history=self.history, connect=device.connect, progress=self.progress,
            server_timeout_s=server_timeout_s, poll_interval_s=0.01, summary_log=self.summary_log)

    def _seed(self, documents, applied_level: int) -> None:
        with self.device.connect() as conn:
            for key, value in (("active_collection", self.COLLECTION), ("applied_level", applied_level), ("db_version", 7)):
                conn.execute("INSERT INTO device_settings (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
            for doc_id, level in documents:
                conn.execute(
                    "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, chunk_count,"
                    " status, activated_at) VALUES (?, ?, ?, '1', ?, '공통', 1, 'ACTIVE', '2026-11-16T00:00:00+00:00')",
                    (doc_id, self.COLLECTION, f"매뉴얼{doc_id}", level))

    def ask(self, question: str):
        return self.coordinator.ask(question)

    def ask_in_thread(self, question: str) -> "AskThread":
        """ask()를 별도 스레드에서 돌린다(서버 처리 중 취소·단계 관찰용)."""
        thread = AskThread(self, question)
        self.threads.append(thread)
        thread.start()
        return thread

    def history_rows(self) -> list[sqlite3.Row]:
        with self.device.connect() as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM offline_history ORDER BY asked_at").fetchall()


class AskThread(threading.Thread):
    """ask()를 돌리는 스레드. 끝나면 result 또는 error에 값이 있다."""

    def __init__(self, stack: DeviceQueryStack, question: str) -> None:
        super().__init__(daemon=True)
        self._stack, self._question = stack, question
        self.result = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self._stack.ask(self._question)
        except BaseException as error:      # noqa: BLE001 - 시험이 예외 종류를 확인한다
            self.error = error

    def finish(self, timeout: float = 10.0):
        self.join(timeout)
        assert not self.is_alive(), "ask()가 끝나지 않았습니다"
        return self


def wait_until(condition, timeout: float = 10.0, what: str = "조건") -> None:
    """조건이 참이 될 때까지 짧게 다시 본다. 시간에 기대는 대기가 아니라 관찰이 끝나기를 기다리는 것이다."""
    import time
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"{what}이(가) 되지 않았습니다"
        time.sleep(0.01)


class World:
    """서버(실제 create_app + 가짜 모델) 한 대와 단말기(실제 질의 부품 + 가짜 모델) 한 대.

    server_docs·device_docs   [(doc_id, access_level), …]. 서버는 documents에, 단말기는 local_documents에 넣는다
    with_server_pipeline      False면 서버에 질의 파이프라인을 조립하지 않는다(질의 라우트가 실제로 503)
    approve                   False면 승인 전(PENDING) 단말기
    """

    def __init__(self, tmp_path: Path, *, server_chunks=(), server_docs=(), device_chunks=(), device_docs=((1, 1),),
                 with_server_pipeline: bool = True, approve: bool = True, access_level: int = 2,
                 server_timeout_s: float = 30.0, register: list | None = None) -> None:
        """register 리스트가 있으면 부품을 만드는 대로 바로 거기에 넣는다(만드는 중 예외가 나도 fixture가 닫을 수 있게)."""
        if register is not None:
            register.append(self)
        self.server = self.device = None
        tmp = Path(tmp_path)
        tmp.mkdir(parents=True, exist_ok=True)
        self.server_model = ModelSide(tmp / "server_model", list(server_chunks))
        self.device_model = ModelSide(tmp / "device_model", list(device_chunks))
        self.server = RealDeviceServer(
            tmp / "server" / "server.sqlite3",
            query_pipeline=self.server_model.pipeline() if with_server_pipeline else None)
        for doc_id, level in server_docs:
            self.server.add_document(doc_id, level)
        self.device = Device(tmp / "device.db", self.server)
        if approve:
            approved(self.device, access_level)
        else:
            self.device.check()
        self.stack = DeviceQueryStack(self.device, tmp, self.device_model, documents=device_docs,
                                      server_timeout_s=server_timeout_s, applied_level=access_level)

    def close(self) -> None:
        """막힌 가짜 sLLM을 모두 풀고(풀지 않으면 작업판 스레드가 남아 pytest가 끝나지 않는다) 단말기·서버 순으로 끈다."""
        for model in (getattr(self, "server_model", None), getattr(self, "device_model", None)):
            if model is not None:
                model.engine.release()
        stack = getattr(self, "stack", None)
        if stack is not None:
            # 단언에서 실패한 시험이 ask() 스레드를 남겨 두면 서버를 닫은 뒤에도 조회를 계속해 프로세스가 끝나지 않는다.
            # 취소로 끝내고 기다린 뒤에 단말기·서버를 닫는다
            stack.coordinator.cancel()
            for thread in stack.threads:
                thread.join(10.0)
        if self.device is not None:
            self.device.close()
        if self.server is not None:
            self.server.close()
