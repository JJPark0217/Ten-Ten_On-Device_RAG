"""E-13(E4 무결성) 강제 종료 시험의 자식 프로세스. test_crash_recovery_e4.py가 실행한다.

    python dev/tests/integration/e4_child.py <crash|restart|resync> <시점 ID> <데이터 폴더> [--variant N]

crash    준비(문서 등록·첫 동기화)를 마친 뒤 훅을 켜고 대상 작업(등록·삭제·동기화)을 한다. 훅이 정해진 지점에 닿으면
         stdout에 "E4_CRASH_POINT <지점>"을 내고 그 자리에서 멈춘다. 부모가 이 줄을 받고 프로세스를 죽인다(외부 kill).
restart  같은 데이터 폴더로 운영과 같은 시작 정리만 하고 끝난다.
         서버: create_app의 lifespan(문서 복구 → 등록 워커 시작, 2.3절) 뒤 다시 등록할 문서가 모두 끝날 때까지 기다린다.
         단말기: DeviceApp._step3_cleanup(discard_staged_changes → purge_removed → check_integrity, 운영 코드 그대로).
resync   (단말기 시점만) 같은 서버·단말기로 동기화를 한 번 더 돌린다(6.5절 "다시 받음", "빈 계획으로 완료 보고").
restart·resync는 마지막 줄에 "E4_RESULT <JSON>"으로 상태를 낸다. M9 검사는 부모가 이 프로세스가 끝난 뒤 디스크에서 한다.

모델만 가짜다(임베딩·PDF 추출). 서버 앱·라우트·서비스·DB, 단말기 DeviceSyncAgent·LocalIndexSwitcher·ServerApiClient,
Vector DB(ChromaVectorStore)는 실제 부품이다. 제품 코드는 고치지 않고 이 프로세스 안에서만 메서드를 감싸 지점을 잡는다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from dev.tests.integration.device_harness import Device, approved  # noqa: E402
from dev.tests.integration.real_device_server import RealDeviceServer  # noqa: E402
from ondevice_rag.device.main import DeviceApp, SqliteConnector  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.device.sync.device_sync_agent import DeviceSyncAgent  # noqa: E402
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher  # noqa: E402
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore  # noqa: E402
from ondevice_rag.server.documents.ingestion_worker import IngestionWorker  # noqa: E402
from ondevice_rag.server.documents.original_file_store import OriginalFileStore  # noqa: E402
from ondevice_rag.server.main import create_app  # noqa: E402

CRASH_MARK = "E4_CRASH_POINT"
RESULT_MARK = "E4_RESULT"
NO_CRASH_EXIT = 3          # 훅이 지점에 닿지 않고 대상 작업이 끝났다(시험 실패)
SERVER_COLLECTION = "manual_chunks"
EMBED_ID = "e4-embedder"
OTHER_EMBED_ID = "e4-embedder-other"   # 단말기가 이 값을 보내면 서버가 전체 재동기화로 답한다(임베딩 모델 다름)
DEVICE_PAGE_SIZE = 2                   # 문서(5 chunk)마다 chunk 페이지가 3개 나오게 작게 둔다
FAIL_MARK = "FAILMARK"


# ---------------------------------------------------------------- 가짜 모델

class FakeEmbedder:
    """글자에서 정해지는 8차원 단위 벡터. FAILMARK가 든 묶음에서는 예외(앞 묶음의 chunk가 이미 저장된 뒤 실패, S3)."""

    dimension = 8

    def __init__(self, model_id: str = EMBED_ID) -> None:
        self.model_id = model_id

    def embed_texts(self, texts):
        if any(FAIL_MARK in text for text in texts):
            raise RuntimeError("E4 시험용 임베딩 실패(FAILMARK)")
        rows = []
        for text in texts:
            raw = np.frombuffer(hashlib.sha256(text.encode("utf-8")).digest()[:8], dtype=np.uint8)
            vector = raw.astype(np.float32) + 1.0
            rows.append(vector / np.linalg.norm(vector))
        return np.vstack(rows)


class FakePdfExtractor:
    """'PDF' 파일은 UTF-8 글자이고 페이지는 \\f로 나눈다. 페이지가 256단어 이하라 페이지마다 chunk가 하나다."""

    def extract_pages(self, path):
        return Path(path).read_text(encoding="utf-8").split("\f")


def pdf(name: str, pages: int, *, fail: bool = False) -> tuple[str, bytes]:
    texts = []
    for page in range(1, pages + 1):
        words = " ".join(f"{name}-{page}-점검항목{n}" for n in range(12))
        if fail and page == pages:
            words += f" {FAIL_MARK}"
        texts.append(words)
    return f"{name}_v1.pdf", "\f".join(texts).encode("utf-8")


# ---------------------------------------------------------------- 지점 훅

class Hooks:
    def __init__(self) -> None:
        self.armed = False
        self.in_rollback = False
        self.hit: str | None = None

    def stop_here(self, label: str) -> None:
        """지점에 닿았다고 알리고 멈춘다. 부모가 이 프로세스를 죽인다. 다른 스레드도 그 자리에서 함께 끊긴다."""
        self.hit = label
        print(f"E4_PID {os.getpid()}", flush=True)   # 부모가 죽인 뒤 실제 파이썬 프로세스가 사라졌는지 확인한다
        print(f"{CRASH_MARK} {label}", flush=True)
        threading.Event().wait()


HOOKS = Hooks()


def _collection_arg(args, kwargs, index: int):
    if "collection" in kwargs:
        return kwargs["collection"]
    return args[index] if len(args) > index else None


def hook(cls, attr: str, *, when: str, nth: int = 1, predicate=lambda *a, **k: True) -> None:
    """cls.attr을 감싼다. 훅이 켜진 뒤 predicate가 참인 nth번째 호출의 직전(before) 또는 반환 직후(after)에 멈춘다."""
    original = getattr(cls, attr)
    label = f"{when} {cls.__name__}.{attr} #{nth}"
    seen = {"n": 0}

    def wrapper(self, *args, **kwargs):
        if not (HOOKS.armed and predicate(self, *args, **kwargs)):
            return original(self, *args, **kwargs)
        seen["n"] += 1
        if when == "before" and seen["n"] == nth:
            HOOKS.stop_here(label)
        result = original(self, *args, **kwargs)
        if when == "after" and seen["n"] == nth:
            HOOKS.stop_here(label)
        return result

    setattr(cls, attr, wrapper)


def track_rollback() -> None:
    """실패 정리(_rollback_failed) 안에서 부른 것만 S3 지점으로 센다(처리 시작의 부분 chunk 삭제와 구별)."""
    original = IngestionWorker._rollback_failed

    def wrapper(self, *args, **kwargs):
        HOOKS.in_rollback = True
        try:
            return original(self, *args, **kwargs)
        finally:
            HOOKS.in_rollback = False

    IngestionWorker._rollback_failed = wrapper


def server_add(_self, *args, **kwargs):
    return _collection_arg(args, kwargs, 2) in (None, SERVER_COLLECTION)


ACTIVE_AT_ARM: dict[str, str | None] = {"collection": None}   # 훅을 켤 때의 단말기 활성 컬렉션


def device_add_active(_self, *args, **kwargs):
    """일반 동기화: 활성 컬렉션에 받는 호출."""
    return _collection_arg(args, kwargs, 2) == ACTIVE_AT_ARM["collection"]


def device_add_new(_self, *args, **kwargs):
    """전체 재동기화: 활성이 아닌 새 컬렉션(chunks_ 접두어)에 받는 호출."""
    name = str(_collection_arg(args, kwargs, 2) or "")
    return name.startswith("chunks_") and name != ACTIVE_AT_ARM["collection"]


def in_rollback(*_args, **_kwargs):
    return HOOKS.in_rollback


# S2 변형: 0=첫 묶음 직전(부분 삭제만), 1=첫 묶음 뒤, 2=둘째 묶음 뒤, 3=모든 묶음 뒤·REGISTERED 커밋 전
S2_VARIANTS = (("before", 1), ("after", 1), ("after", 2), ("after", 3))
D1_ADDS = 6     # D·E 두 문서 × 3페이지
F1_ADDS = 12    # A·C·D·E 네 문서 × 3페이지


def arm(point: str, variant: int) -> None:
    if point == "S1":
        hook(OriginalFileStore, "save_original", when="after")
    elif point == "S2":
        when, nth = S2_VARIANTS[variant]
        hook(ChromaVectorStore, "add_chunks", when=when, nth=nth, predicate=server_add)
    elif point == "S3a":
        hook(ChromaVectorStore, "delete_chunks_of_document", when="after", predicate=in_rollback)
    elif point == "S3b":
        hook(OriginalFileStore, "remove_original", when="before", predicate=in_rollback)
    elif point == "S4a":
        hook(ChromaVectorStore, "delete_chunks_of_document", when="before")
    elif point == "S4b":
        hook(OriginalFileStore, "remove_original", when="before")
    elif point == "S4c":
        hook(OriginalFileStore, "remove_original", when="after")
    elif point in ("D1", "F1"):
        adds, predicate = (D1_ADDS, device_add_active) if point == "D1" else (F1_ADDS, device_add_new)
        if variant < adds:      # 수신 중 행만 있음 → 일부 chunk → 한 문서 완료·다음 문서 수신 중 …
            hook(ChromaVectorStore, "add_chunks", when="before", nth=variant + 1, predicate=predicate)
        else:                   # 모든 chunk를 받은 뒤 전환 직전(6단계 규칙 저장 자리)
            hook(LocalIndexSwitcher, "commit_switch", when="before")
    elif point in ("D2", "F2"):
        hook(LocalIndexSwitcher, "commit_switch", when="after")
    elif point == "D3":
        hook(ServerApiClient, "report_sync_complete", when="before")
    else:
        raise SystemExit(f"알 수 없는 시점: {point}")
    track_rollback()


# ---------------------------------------------------------------- 서버

def write_config(root: Path) -> Path:
    config_dir = root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8")
    return config_dir


def open_server(root: Path):
    """운영과 같은 조립(create_app)에 실제 ChromaVectorStore와 가짜 모델을 넣고 lifespan(복구 → 워커 시작)에 들어간다."""
    (root / "db").mkdir(parents=True, exist_ok=True)
    app = create_app(config_dir=write_config(root), database_path=root / "db" / "server.sqlite3", data_root=root,
                     vector_store=ChromaVectorStore(root / "chroma"), embedder=FakeEmbedder(),
                     pdf_extractor=FakePdfExtractor())
    client = TestClient(app)
    client.__enter__()
    return app, client


def _server_db(app) -> sqlite3.Connection:
    conn = sqlite3.connect(app.state.database_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def wait_idle(app, timeout_s: float = 60.0) -> None:
    """등록 큐가 비고 PROCESSING 문서가 없을 때까지 기다린다(복구가 다시 넣은 문서 포함)."""
    worker = app.state.ingestion_worker
    deadline = time.monotonic() + timeout_s
    while True:
        conn = _server_db(app)
        try:
            processing = conn.execute("SELECT COUNT(*) FROM documents WHERE status = 'PROCESSING'").fetchone()[0]
        finally:
            conn.close()
        if processing == 0 and worker._jobs.unfinished_tasks == 0:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"등록이 끝나지 않았습니다(PROCESSING {processing}건)")
        time.sleep(0.05)


def upload(app, *files: tuple[str, bytes], level: int = 1) -> None:
    app.state.document_registration.accept_uploads(list(files), level)


def doc_id_of(app, name: str) -> int:
    conn = _server_db(app)
    try:
        return int(conn.execute("SELECT doc_id FROM documents WHERE doc_name = ?", (name,)).fetchone()[0])
    finally:
        conn.close()


def server_state(app, root: Path) -> dict:
    conn = _server_db(app)
    try:
        documents = [dict(r) for r in conn.execute(
            "SELECT doc_id, doc_name, status, chunk_count FROM documents ORDER BY doc_id")]
        changes = [dict(r) for r in conn.execute("SELECT change_type, doc_id FROM db_versions ORDER BY version")]
        version = conn.execute("SELECT COALESCE(MAX(version), 0) FROM db_versions").fetchone()[0]
    finally:
        conn.close()
    originals = sorted(p.relative_to(root / "originals").as_posix() for p in (root / "originals").rglob("*.pdf"))
    report = getattr(app.state, "recovery_report", None)
    return {"documents": documents, "changes": changes, "db_version": version, "originals": originals,
            "recovery": vars(report) if report is not None else None}


def wait_for_crash(timeout_s: float = 60.0) -> None:
    """훅이 다른 스레드(등록 워커)에서 멈추면 부모가 죽일 때까지 여기서 기다린다. 끝내 닿지 않으면 실패로 끝낸다."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"훅이 지점에 닿지 않았습니다({timeout_s}초)", file=sys.stderr, flush=True)
    sys.exit(NO_CRASH_EXIT)


def server_crash(point: str, variant: int, root: Path) -> None:
    app, _client = open_server(root)
    upload(app, pdf("기준매뉴얼", 5))              # 시점과 상관없는 문서: 끝까지 그대로 있어야 한다
    if point.startswith("S4"):
        upload(app, pdf("삭제매뉴얼", 6))
    wait_idle(app)
    arm(point, variant)
    HOOKS.armed = True
    if point == "S1":
        upload(app, pdf("새매뉴얼", 5))             # 원본 저장은 접수 스레드(여기)에서 한다
    elif point == "S2":
        upload(app, pdf("긴매뉴얼", 40))            # 16개씩 3묶음
    elif point in ("S3a", "S3b"):
        upload(app, pdf("실패매뉴얼", 40, fail=True))   # 앞 두 묶음(32개)을 저장한 뒤 셋째 묶음에서 실패
    else:
        app.state.document_deletion.delete_documents([doc_id_of(app, "삭제매뉴얼")])
    wait_for_crash()


def server_restart(root: Path) -> dict:
    app, client = open_server(root)
    wait_idle(app)
    state = server_state(app, root)
    client.__exit__(None, None, None)
    return state


# ---------------------------------------------------------------- 단말기

def open_world(root: Path, *, embedding_model_id: str):
    server_root, device_root = root / "server", root / "device"
    (server_root / "db").mkdir(parents=True, exist_ok=True)
    (device_root / "db").mkdir(parents=True, exist_ok=True)
    server = RealDeviceServer(server_root / "db" / "server.sqlite3", server_db_version=0, data_root=server_root,
                              vector_store=ChromaVectorStore(server_root / "chroma"), embedder=FakeEmbedder(),
                              pdf_extractor=FakePdfExtractor())
    device = Device(device_root / "db" / "device.sqlite3", server)
    switcher = LocalIndexSwitcher(device.connect, vector_store=ChromaVectorStore(device_root / "chroma"))
    agent = DeviceSyncAgent(device.connect, switcher, device.api, embedding_model_id=embedding_model_id,
                            rules_dir=device_root / "rules", page_size=DEVICE_PAGE_SIZE)
    return server, device, agent


def device_state(db_path: Path) -> dict:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT doc_id, doc_name, collection, status, chunk_count FROM local_documents ORDER BY doc_name, collection")]
        settings = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM device_settings")}
    finally:
        conn.close()
    return {"rows": rows, "active_collection": settings.get("active_collection"),
            "db_version": settings.get("db_version")}


def device_crash(point: str, variant: int, root: Path) -> None:
    server, device, agent = open_world(root, embedding_model_id=EMBED_ID)
    upload(server.app, pdf("A매뉴얼", 5), pdf("B매뉴얼", 5), pdf("C매뉴얼", 5))
    wait_idle(server.app)
    approved(device, access_level=2)
    agent.sync_database()                             # 첫 동기화(전체 재동기화): ACTIVE = A·B·C
    server.app.state.document_deletion.delete_documents([doc_id_of(server.app, "B매뉴얼")])
    upload(server.app, pdf("D매뉴얼", 5), pdf("E매뉴얼", 5))
    wait_idle(server.app)
    if point.startswith("F"):                         # 다른 임베딩 모델 → 서버가 전체 재동기화로 답한다
        _, _, agent = open_world_agent(device, root, OTHER_EMBED_ID)
    ACTIVE_AT_ARM["collection"] = device_state(root / "device" / "db" / "device.sqlite3")["active_collection"]
    arm(point, variant)
    HOOKS.armed = True
    agent.sync_database()
    print(f"훅이 지점에 닿지 않고 동기화가 끝났습니다: {point}", file=sys.stderr, flush=True)
    sys.exit(NO_CRASH_EXIT)


def open_world_agent(device: Device, root: Path, embedding_model_id: str):
    switcher = LocalIndexSwitcher(device.connect, vector_store=ChromaVectorStore(root / "device" / "chroma"))
    agent = DeviceSyncAgent(device.connect, switcher, device.api, embedding_model_id=embedding_model_id,
                            rules_dir=root / "device" / "rules", page_size=DEVICE_PAGE_SIZE)
    return device, switcher, agent


def device_restart(root: Path) -> dict:
    db_path = root / "device" / "db" / "device.sqlite3"
    store = ChromaVectorStore(root / "device" / "chroma")
    switcher = LocalIndexSwitcher(SqliteConnector(db_path), vector_store=store)
    DeviceApp._step3_cleanup(SimpleNamespace(vector_store=store, switcher=switcher))   # 운영 시작 순서 ③ 그대로
    return {"device": device_state(db_path), "catalog_damaged": switcher.catalog_damaged,
            "collections": store.list_collections()}


def device_resync(point: str, root: Path) -> dict:
    embedding = OTHER_EMBED_ID if point.startswith("F") else EMBED_ID
    server, device, agent = open_world(root, embedding_model_id=embedding)
    summary = agent.sync_database()
    record = server.only_device()
    result = {
        "device": device_state(root / "device" / "db" / "device.sqlite3"),
        "server_db_version": server.server_db_version,
        "synced_db_version": record.synced_db_version,
        "applied_level": record.applied_level,
        "collections": ChromaVectorStore(root / "device" / "chroma").list_collections(),
        "summary": {"full_resync": summary.full_resync, "added": summary.added, "removed": summary.removed,
                    "reported": summary.reported},
    }
    device.close()
    server.close()
    return result


# ---------------------------------------------------------------- 진입점

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("crash", "restart", "resync"))
    parser.add_argument("point")
    parser.add_argument("root", type=Path)
    parser.add_argument("--variant", type=int, default=0)
    args = parser.parse_args(argv)
    server_point = args.point.startswith("S")
    if args.phase == "crash":
        (server_crash if server_point else device_crash)(args.point, args.variant, args.root)
        return NO_CRASH_EXIT
    if args.phase == "restart":
        result = server_restart(args.root) if server_point else device_restart(args.root)
    else:
        if server_point:
            raise SystemExit("resync는 단말기 시점만 있습니다")
        result = device_resync(args.point, args.root)
    print(f"{RESULT_MARK} {json.dumps(result, ensure_ascii=False, default=str)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
