"""E5(권한·동기화·전환, E-14) 통합 시험 하네스: 서버 한 대와 동기화한 단말기 여러 대.

서버: 운영과 같은 조립(create_app)에 실제 ChromaVectorStore·문서 등록 워커·질의 라우트(QueryJobBoard)가 붙고, 모델(임베딩·PDF
추출·sLLM)만 가짜다. 단말기: Device(실제 DB·ServerApiClient·ConnectionMonitor) + 실제 ChromaVectorStore + LocalIndexSwitcher +
DeviceSyncAgent(실제 동기화) + DeviceQueryCoordinator(실제 질의 경로). 가짜 임베더는 글자에서 벡터를 만들어 같은 글이면 유사도가
1이다. 그래서 어떤 chunk의 본문을 그대로 질문으로 삼으면 그 chunk가 검색 1위다(시험이 공허하지 않게 하는 데 쓴다).

    world = SyncWorld(tmp_path)
    world.upload_documents({1: 3, 2: 3, 3: 3})             # 등급별 문서 수
    gold = world.add_device("등급3", level=3); gold.sync()
    gold.ask(question)                                     # 내부망(서버가 답한다)
    gold.ask_offline(question)                             # 오프라인 고정으로 단말기 로컬 색인이 답한다(실제 조립 경로)
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

from chromadb.api.shared_system_client import SharedSystemClient

from ondevice_rag.device.sync.device_sync_agent import DeviceSyncAgent
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline

from .device_harness import Device, DeviceQueryStack, GatedEngine, ModelSide
from .e4_child import EMBED_ID, OTHER_EMBED_ID, FakeEmbedder, FakePdfExtractor, pdf, upload, wait_idle
from .real_device_server import RealDeviceServer

_CHECK = Path(__file__).resolve().parents[2] / "scripts" / "check_store_consistency.py"
_spec = importlib.util.spec_from_file_location("check_store_consistency_e5", _CHECK)
csc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = csc   # dataclass가 모듈을 sys.modules에서 찾는다
_spec.loader.exec_module(csc)

CHUNK_PATH = "/chunks"      # GET /api/v1/sync/documents/{doc_id}/chunks (I-09)


class RealModelSide(ModelSide):
    """공통 코어 한쪽: 가짜 임베더·sLLM + 실제 ChromaVectorStore + 실제 QueryPipeline + 처리 로그 폴더."""

    def __init__(self, root: Path, store: ChromaVectorStore) -> None:
        self.root = Path(root)
        self.store = store
        self.engine = GatedEngine()

    def pipeline(self, rule_bundle=None) -> QueryPipeline:
        return QueryPipeline(embedder=FakeEmbedder(), vector_store=self.store, engine=self.engine,
                             log_writer=QueryLogWriter(self.root), rule_bundle=rule_bundle)


class SyncedStack(DeviceQueryStack):
    """DeviceQueryStack(실제 질의 부품) 중 로컬 색인 시드만 뺀다. 문서는 실제 동기화가 채운다."""

    def _seed(self, documents, applied_level) -> None:
        return None


class SyncedDevice:
    """동기화하는 단말기 한 대. sync()는 DeviceSyncAgent.sync_database(6.5절 4~9단계)다."""

    def __init__(self, world: "SyncWorld", name: str, level: int) -> None:
        self.world, self.name, self.level = world, name, level
        root = world.root / name
        (root / "db").mkdir(parents=True, exist_ok=True)
        self.data_root = root
        self.device = Device(root / "db" / "device.sqlite3", world.server)
        self.store = ChromaVectorStore(root / "chroma")
        self.switcher = LocalIndexSwitcher(self.device.connect, vector_store=self.store)
        self.model = RealModelSide(root / "model", self.store)
        self.stack = SyncedStack(self.device, root, self.model, documents=(), applied_level=level)
        self.last_sync: dict | None = None

    # ------------------------------------------------------------ 승인·동기화

    def approve(self) -> None:
        """등록 → 관리자 승인 → 토큰 수령. 여러 대라서 device_id로 승인한다."""
        self.device.check()
        self.world.server.approve(device_id=self.device.identity.device_id, access_level=self.level)
        link = self.device.check()
        assert link.device_status is DeviceStatus.ACTIVE and link.reachable

    def agent(self, embedding_model_id: str = EMBED_ID) -> DeviceSyncAgent:
        return DeviceSyncAgent(self.device.connect, self.switcher, self.device.api, embedding_model_id=embedding_model_id,
                               rules_dir=self.data_root / "rules")

    def sync(self, *, full: bool = False):
        """동기화를 한 번 돌리고 비용(요청 수·전송량·시간)을 self.last_sync에 남긴다. full이면 서버가 전체 재동기화로 답하게
        다른 임베딩 모델 값을 보낸다."""
        server = self.world.server
        requests_before, sizes_before = len(server.requests), len(server.sizes)
        started = time.perf_counter()
        summary = self.agent(OTHER_EMBED_ID if full else EMBED_ID).sync_database()
        elapsed = time.perf_counter() - started
        chunk_sizes = [s for s in server.sizes[sizes_before:] if CHUNK_PATH in s[1]]
        self.last_sync = {
            "device": self.name, "full_resync": summary.full_resync, "added": summary.added, "removed": summary.removed,
            "chunk_requests": sum(1 for _, path in server.requests[requests_before:] if CHUNK_PATH in path),
            "chunk_bytes": sum(size for _, _, size, _ in chunk_sizes),
            "chunk_size_header_missing": sum(1 for *_, has_header in chunk_sizes if not has_header),
            "elapsed_s": round(elapsed, 3),
        }
        return summary

    # ------------------------------------------------------------ 질문

    def ask(self, question: str):
        """내부망: 단말기가 서버에 묻는다(연결된 상태)."""
        return self.stack.ask(question)

    def ask_offline(self, question: str):
        """오프라인 고정으로 단말기 로컬 색인이 답한다. 범위는 설정의 applied_level로 정해진다(DeviceQueryCoordinator 실제 경로)."""
        self._lock(True)
        try:
            return self.stack.ask(question)
        finally:
            self._lock(False)

    def _lock(self, locked: bool) -> None:
        with self.device.connect() as conn:
            conn.execute("INSERT INTO device_settings (key, value) VALUES ('offline_locked', ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("true" if locked else "false",))

    # ------------------------------------------------------------ 검사

    def chunk_levels(self) -> dict[int, int]:
        """단말기 Vector DB의 chunk 등급별 개수(활성 컬렉션이 아닌 것도 포함한 전수)."""
        counts: dict[int, int] = {}
        for name in self.store.list_collections():
            collection = self.store._collection(name)
            for meta in (collection.get(include=["metadatas"])["metadatas"] or []):
                level = int(meta["access_level"])
                counts[level] = counts.get(level, 0) + 1
        return counts

    def active_docs(self) -> set[str]:
        with self.device.connect() as conn:
            rows = conn.execute("SELECT doc_name FROM local_documents WHERE status = 'ACTIVE'").fetchall()
        return {row[0] for row in rows}

    def setting(self, key: str) -> str | None:
        with self.device.connect() as conn:
            row = conn.execute("SELECT value FROM device_settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def m9(self) -> int:
        """E-07 검사 스크립트(엄격)로 센 이 단말기의 저장소 불일치 수. chromadb가 같은 경로의 클라이언트를 공유하므로 앞뒤로 비운다."""
        SharedSystemClient.clear_system_cache()
        try:
            return csc.check_device(self.data_root).m9
        finally:
            SharedSystemClient.clear_system_cache()

    def last_hit_levels(self, model: ModelSide) -> list[int]:
        """가장 최근 처리 로그 한 줄의 검색 hit(1·2차) 문서 등급."""
        row = model.full_rows()[-1]
        return [hit["access_level"] for key in ("first", "second") for hit in (row["retrieval"][key] or [])]

    def retrieval_levels(self, model: ModelSide) -> list[int]:
        """이 쪽 처리 로그의 모든 검색 hit(1·2차)의 문서 등급."""
        levels: list[int] = []
        for row in model.full_rows():
            for key in ("first", "second"):
                levels += [hit["access_level"] for hit in (row["retrieval"][key] or [])]
        return levels

    def close(self) -> None:
        self.stack.coordinator.cancel()
        for thread in self.stack.threads:
            thread.join(10.0)
        self.device.close()


class SyncWorld:
    def __init__(self, tmp_path: Path) -> None:
        self.root = Path(tmp_path)
        (self.root / "server" / "db").mkdir(parents=True, exist_ok=True)
        self.server_store = ChromaVectorStore(self.root / "server" / "chroma")
        self.server_model = RealModelSide(self.root / "server_model", self.server_store)
        self.server = RealDeviceServer(
            self.root / "server" / "db" / "server.sqlite3", server_db_version=0, data_root=self.root / "server",
            vector_store=self.server_store, embedder=FakeEmbedder(), pdf_extractor=FakePdfExtractor(),
            query_pipeline=self.server_model.pipeline())
        self.devices: list[SyncedDevice] = []
        self.doc_levels: dict[str, int] = {}      # 문서 이름 → 등급(출처에는 등급이 없어 이름으로 대응시킨다)

    def upload_documents(self, counts: dict[int, int], *, pages: int = 5, prefix: str = "") -> list[str]:
        """등급별 문서 수만큼 등록한다. 문서 이름은 '<접두어>등급<등급>문서<번호>'로 유일하다. 이름 목록을 돌려준다."""
        names: list[str] = []
        for level, count in counts.items():
            files = []
            for number in range(1, count + 1):
                name = f"{prefix}등급{level}문서{number}"
                self.doc_levels[name] = level
                names.append(name)
                files.append(pdf(name, pages))
            upload(self.server.app, *files, level=level)
        wait_idle(self.server.app)
        return names

    def add_device(self, name: str, level: int) -> SyncedDevice:
        device = SyncedDevice(self, name, level)
        self.devices.append(device)
        device.approve()
        return device

    def first_chunk_text(self, name: str) -> str:
        """이 문서 첫 페이지 chunk의 본문. 질문으로 쓰면 그 chunk가 검색 1위가 된다(가짜 임베더)."""
        return pdf(name, 1)[1].decode("utf-8").split("\f")[0]

    def delete_documents(self, names: list[str]) -> None:
        import sqlite3
        conn = sqlite3.connect(self.server.db_path, timeout=10)
        try:
            ids = [row[0] for row in conn.execute(
                f"SELECT doc_id FROM documents WHERE doc_name IN ({','.join('?' * len(names))})", names)]
        finally:
            conn.close()
        assert len(ids) == len(names), (ids, names)
        self.server.app.state.document_deletion.delete_documents(ids)

    def close(self) -> None:
        self.server_model.engine.release()
        for device in self.devices:
            device.close()
        self.server.close()
        SharedSystemClient.clear_system_cache()     # Windows에서 임시 폴더의 Chroma 파일 잠금을 푼다

    def record(self, name: str, payload: dict) -> None:
        """E5_RECORD_DIR가 있으면 측정 결과를 JSON으로 남긴다(E-18 실험 기록용). 없으면 출력만 한다."""
        import os
        print(f"E5 {name}: {json.dumps(payload, ensure_ascii=False)}")
        folder = os.environ.get("E5_RECORD_DIR")
        if folder:
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
