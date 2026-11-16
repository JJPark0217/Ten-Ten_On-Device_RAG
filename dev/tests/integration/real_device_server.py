"""통합 시험용 실제 서버: 단말기 등록·토큰 수령·heartbeat 라우트(I-02~I-04)를 실제 서버 DB에 붙여 답한다.

서버 쪽은 모두 실제 부품이다: 운영과 같은 조립(server.main.create_app)이 만든 앱, 서버 schema.sql로 만든 파일 DB,
device_routes(I-02~I-04), PerRequestDeviceTokenVerifier(S-28), DeviceRegistryService(S-21~S-27), DbVersionLedger.
S-40이 채울 질의 파이프라인·chunk 저장소 등은 넣지 않는다(단말기 등록·수령·heartbeat에는 필요 없다).
단말기의 ServerApiClient는 httpx.MockTransport(server.handle)로 이 앱에 닿는다(소켓을 쓰지 않는다).

    server = RealDeviceServer(tmp_path / "server.sqlite3")
    api = ServerApiClient("http://server.test", token_provider=..., transport=httpx.MockTransport(server.handle))

관리자 동작(approve·suspend·reset_token)은 관리 API가 아직 없어 DeviceRegistryService를 직접 부른다(관리자 암호 확인은
항상 통과). 서버 꺼짐(down)과 받은 요청 기록(requests·heartbeats·responses)은 전달 계층이 맡는다.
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
    def __init__(self, db_path: Path, server_db_version: int = 7, stale_warning_days: int = 30) -> None:
        self.db_path = Path(db_path)
        root = self.db_path.parent
        config_dir = root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_text = "\n".join(["paths:", "  data_root: var/", "server:", "  cookie_secure: false",
                                 "ingest:", "  min_chars_per_page: 20", ""])
        (config_dir / "config.yaml").write_text(config_text, encoding="utf-8")
        self.app = create_app(config_dir=config_dir, database_path=self.db_path, data_root=root / "var",
                              device_token_verifier=PerRequestDeviceTokenVerifier(self._connect))
        self._client = TestClient(self.app, raise_server_exceptions=False)
        self._client.__enter__()        # lifespan(시작 복구·워커)을 돌린다
        self.down = False                                   # True면 연결 자체가 안 된다(서버 꺼짐·망 끊김)
        self.requests: list[tuple[str, str]] = []           # (메서드, 경로)
        self.heartbeats: list[dict[str, str]] = []          # 받은 heartbeat 질의 값
        self.responses: list[tuple[str, str, int]] = []     # (메서드, 경로, 상태 코드)
        with self._db() as conn:
            for _ in range(server_db_version):
                DbVersionLedger.bump(conn, "DOC_ADDED")
        self.stale_warning_days = stale_warning_days

    def close(self) -> None:
        self._client.__exit__(None, None, None)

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
        if method == "GET" and path == api_paths.DEVICE_HEARTBEAT:
            self.heartbeats.append({k: v[0] for k, v in parse_qs(request.url.query.decode()).items()})
        response = self._client.request(
            method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        self.responses.append((method, path, response.status_code))
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)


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
