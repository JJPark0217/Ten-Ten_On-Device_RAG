"""통합 시험용 실제 서버: 단말기 등록·토큰 수령·heartbeat 라우트(I-02~I-04)를 실제 서버 DB에 붙여 답한다.

서버 쪽은 모두 실제 부품이다: 운영과 같은 조립(server.main.create_app)이 만든 앱, 서버 schema.sql로 만든 파일 DB,
device_routes(I-02~I-04), PerRequestDeviceTokenVerifier(S-28), DeviceRegistryService(S-21~S-27), DbVersionLedger.
S-40이 채울 질의 파이프라인·chunk 저장소 등은 넣지 않는다(단말기 등록·수령·heartbeat에는 필요 없다).
단말기의 ServerApiClient는 httpx.MockTransport(server.handle)로 이 앱에 닿는다(소켓을 쓰지 않는다).

    server = RealDeviceServer(tmp_path / "server.sqlite3")
    api = ServerApiClient("http://server.test", token_provider=..., transport=httpx.MockTransport(server.handle))

관리자 동작(approve·suspend·reset_token)은 이 앱이 단말기 라우터만 올리므로(관리자 세션 없음) 관리 API 대신
DeviceRegistryService를 직접 부른다(관리자 암호 확인은 항상 통과). 서버 꺼짐(down)과 받은 요청 기록(requests·heartbeats·responses)은 전달 계층이 맡는다.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.main import create_app
from ondevice_rag.server.devices.device_token_verifier import PerRequestDeviceTokenVerifier
from ondevice_rag.server.storage.device_repository import DeviceRecord, DeviceRepository
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

ADMIN_PASSWORD = "integration-admin"


class _AdminAlwaysOk:
    def verify_password(self, password: str) -> bool:
        return True


class RealDeviceServer:
    def __init__(self, db_path: Path, server_db_version: int = 7, stale_warning_days: int = 30,
                 query_pipeline=None, *, data_root: Path | None = None, vector_store=None, embedder=None,
                 pdf_extractor=None) -> None:
        """query_pipeline은 공통 코어(QueryPipeline)다. 없으면 질의 라우트가 실제로 503을 낸다(내부망 질의 미조립).

        data_root·vector_store·embedder·pdf_extractor는 문서 등록과 동기화(I-08·I-09)를 실제로 돌리는 시험(E-13)이 넘긴다.
        data_root를 비우면 db_path 옆의 var/다. embedder가 있으면 server_settings.embedding_model_id를 그 model_id로 채운다
        (서버 시작 조립 S-40이 할 일을 시험이 대신한다. 12장 36번). 같은 폴더로 다시 열 때(재시작)는 server_db_version=0으로
        준다(값만큼 DB 버전을 올리므로)."""
        self.db_path = Path(db_path)
        self.allow_5xx = False              # 서버의 5xx를 일부러 보는 시험만 켠다(아니면 close()가 삼켜진 오류로 본다)
        self._faults: list[dict] = []
        root = self.db_path.parent
        config_dir = root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_text = "\n".join(["paths:", "  data_root: var/", "server:", "  cookie_secure: false",
                                 "ingest:", "  min_chars_per_page: 20", ""])
        (config_dir / "config.yaml").write_text(config_text, encoding="utf-8")
        self.app = create_app(config_dir=config_dir, database_path=self.db_path,
                              data_root=Path(data_root) if data_root is not None else root / "var",
                              vector_store=vector_store, embedder=embedder, pdf_extractor=pdf_extractor,
                              query_pipeline=query_pipeline,
                              device_token_verifier=PerRequestDeviceTokenVerifier(self._connect))
        if embedder is not None:
            with self._db() as conn:
                ServerSettingsRepository(conn).set("embedding_model_id", embedder.model_id)
        self._client = TestClient(self.app, raise_server_exceptions=False)
        self._client.__enter__()        # lifespan(시작 복구·워커)을 돌린다
        self.down = False                                   # True면 연결 자체가 안 된다(서버 꺼짐·망 끊김)
        self.requests: list[tuple[str, str]] = []           # (메서드, 경로)
        self.heartbeats: list[dict[str, str]] = []          # 받은 heartbeat 질의 값
        self.responses: list[tuple[str, str, int]] = []     # (메서드, 경로, 상태 코드)
        self.sizes: list[tuple[str, str, int, bool]] = []   # (메서드, 경로, 전송 바이트, 길이 헤더가 있었는지). M10 전송량
        with self._db() as conn:
            for _ in range(server_db_version):
                DbVersionLedger.bump(conn, "DOC_ADDED")
        self.stale_warning_days = stale_warning_days

    def close(self) -> None:
        """서버를 끈다. 서버가 5xx로 답한 적이 있으면(allow_5xx가 아니면) 예외가 응답으로 삼켜진 것으로 보고 실패시킨다."""
        self._client.__exit__(None, None, None)
        errors = [r for r in self.responses if r[2] >= 500]
        assert self.allow_5xx or not errors, f"서버가 5xx로 답했습니다(예외가 응답으로 삼켜졌을 수 있음): {errors}"

    # ------------------------------------------------------------ 질의 (I-05~I-07)

    @property
    def query_jobs(self):
        """작업판(QueryJobBoard). 없으면 None(질의 파이프라인을 넣지 않은 서버). 작업 목록 API는 없고 active_count()만 있다."""
        return self.app.state.query_jobs

    def add_document(self, doc_id: int, access_level: int, *, version: str = "1", name: str | None = None) -> None:
        """서버 documents에 REGISTERED 문서를 직접 넣는다(질의 범위 계산용). version은 숫자 형식이어야 최신 판정에 든다."""
        with self._db() as conn:
            conn.execute(
                "INSERT INTO documents (doc_id, doc_name, version, access_level, status, chunk_count, original_path,"
                " file_hash, uploaded_at, registered_at) VALUES (?, ?, ?, ?, 'REGISTERED', 1, ?, ?, ?, ?)",
                (doc_id, name or f"매뉴얼{doc_id}", version, access_level, f"originals/{doc_id}.pdf", "0" * 64,
                 "2026-11-16T00:00:00+00:00", "2026-11-16T00:00:00+00:00"))

    def fault(self, method: str, path_prefix: str, status: int, *, times: int = 1) -> None:
        """이 메서드·경로로 오는 다음 요청 times건에 서버가 상태 코드 status(본문 {"detail": …})로 답하게 한다.
        실제 서버가 만들 수 없는 사건(429, 조회 중 404, 4xx)에만 쓴다. 나머지는 실제 동작으로 만든다."""
        self._faults.append({"method": method, "prefix": path_prefix, "status": status, "times": times})

    # ------------------------------------------------------------ DB

    def _connect(self):
        return connect_database(self.db_path, timeout=10.0, check_same_thread=False)

    def _db(self):
        return _Committing(self._connect())

    def _admin(self, action):
        with self._db() as conn:
            return action(DeviceRegistryService(conn, admin_verifier=_AdminAlwaysOk()))

    # ------------------------------------------------------------ 서버 상태

    @property
    def server_db_version(self) -> int:
        with self._db() as conn:
            return DbVersionLedger.current_version(conn)

    @property
    def stale_warning_days(self) -> int | None:
        with self._db() as conn:
            raw = ServerSettingsRepository(conn).get("stale_warning_days")
        return None if raw is None else int(raw)

    @stale_warning_days.setter
    def stale_warning_days(self, days: int) -> None:
        with self._db() as conn:
            ServerSettingsRepository(conn).set("stale_warning_days", str(days))

    def devices(self) -> list[DeviceRecord]:
        with self._db() as conn:
            return DeviceRepository(conn).list_all()

    def only_device(self) -> DeviceRecord:
        devices = self.devices()
        assert len(devices) == 1, f"등록된 단말기가 {len(devices)}대입니다"
        return devices[0]

    def forget_devices(self) -> None:
        """서버 DB가 초기화돼 단말기를 잊은 상황."""
        with self._db() as conn:
            conn.execute("DELETE FROM devices")

    # ------------------------------------------------------------ 관리자 동작

    def approve(self, device_id: str | None = None, access_level: int = 2) -> None:
        device = self._pick(device_id)
        self._admin(lambda s: s.approve(device.device_id, device.device_name or "단말기", access_level, ADMIN_PASSWORD))

    def suspend(self, device_id: str | None = None) -> None:
        device = self._pick(device_id)
        self._admin(lambda s: s.suspend(device.device_id, ADMIN_PASSWORD))

    def reset_token(self, device_id: str | None = None) -> None:
        device = self._pick(device_id)
        self._admin(lambda s: s.reset_credential(device.device_id, ADMIN_PASSWORD))

    def change_access_level(self, access_level: int, device_id: str | None = None) -> None:
        device = self._pick(device_id)
        self._admin(lambda s: s.change_access_level(device.device_id, access_level, ADMIN_PASSWORD))

    def register_other_device(self, device_id: str, secret: str, access_level: int = 2) -> str:
        """다른 단말기를 등록·승인하고 토큰을 돌려준다(단말기 소유 확인 시험용)."""
        self._admin(lambda s: s.request_registration(device_id, "다른 단말기", secret))
        self._admin(lambda s: s.approve(device_id, "다른 단말기", access_level, ADMIN_PASSWORD))
        return self._admin(lambda s: s.issue_credential(device_id, secret)).device_token

    def _pick(self, device_id: str | None) -> DeviceRecord:
        if device_id is None:
            return self.only_device()
        return next(d for d in self.devices() if d.device_id == device_id)

    # ------------------------------------------------------------ 전송

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        if self.down:
            raise httpx.ConnectError("서버가 꺼져 있습니다", request=request)
        for fault in self._faults:
            if fault["times"] > 0 and fault["method"] == method and path.startswith(fault["prefix"]):
                fault["times"] -= 1
                self.responses.append((method, path, fault["status"]))
                return httpx.Response(fault["status"], json={"detail": "주입한 오류"})
        if method == "GET" and path == api_paths.DEVICE_HEARTBEAT:
            self.heartbeats.append({k: v[0] for k, v in parse_qs(request.url.query.decode()).items()})
        response = self._client.request(
            method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        self.responses.append((method, path, response.status_code))
        # 전송량(M10): content-length는 서버가 보낸 바이트 길이다(chunk 페이지는 gzip이라 압축된 크기). httpx는 본문을 풀어도
        # 이 헤더를 고치지 않는다. 헤더가 없으면 풀린 본문 길이로 대신하되 has_header=False로 남겨, 시험이 이를 가려낼 수 있게 한다
        wire = response.headers.get("content-length")
        self.sizes.append((method, path, int(wire) if wire is not None else len(response.content), wire is not None))
        # response.content는 TestClient(httpx)가 이미 푼 본문이다. 압축 머리글을 그대로 넘기면 단말기 httpx가 한 번 더 풀려다
        # 실패한다(chunk 페이지는 gzip, I-09). 길이도 풀린 본문 기준으로 다시 정해지게 뺀다.
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-encoding", "content-length")}
        return httpx.Response(response.status_code, headers=headers, content=response.content)


class _Committing:
    """with 블록을 정상으로 나가면 commit, 예외면 rollback하고 항상 닫는다."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()
