"""통합 시험용 가짜 서버: 단말기 등록·토큰 수령·heartbeat 계약(설계 5.5절, 8.1·8.2절)대로 답한다.

서버의 등록·토큰 수령·heartbeat 라우트(I-02~I-04)가 아직 없어서, 단말기 쪽 실제 부품(SQLite·설정 View·
신원 저장소·ServerApiClient·ConnectionMonitor)을 엮어 볼 상대로 쓴다. httpx.MockTransport에 handle을 넘긴다.

    server = FakeDeviceServer()
    api = ServerApiClient("http://server.test", token_provider=..., transport=httpx.MockTransport(server.handle))

관리자 동작(approve·suspend·reset_token)과 서버 꺼짐(down)을 시험에서 직접 바꾼다. 응답 모양은
ragcore.domain.api_schemas를 그대로 쓰고, 오류 본문은 ErrorResponse({"code", "message"})다. 관리자 동작은 실제
서비스(server/devices/device_registry_service.py, server/storage/device_repository.py)의 조건을 따른다.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    CredentialResponse,
    ErrorResponse,
    HeartbeatReply,
    RegisterResponse,
)
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode


@dataclass
class FakeDevice:
    device_id: str
    reg_secret: str
    device_name: str
    status: DeviceStatus = DeviceStatus.PENDING
    token: str | None = None
    pickup_pending: bool = False      # 승인 뒤 또는 관리자 토큰 재설정 뒤, 아직 토큰을 받아 가지 않음
    access_level: int | None = None
    wipe_required: bool = False
    wipe_seq: int = 0
    heartbeats: list[dict] = field(default_factory=list)   # 받은 heartbeat 질의 값(db_version, applied_level)


class FakeDeviceServer:
    """단말기 API 세 개(register, credential, heartbeat)만 답하는 가짜 서버. 그 밖의 경로는 404."""

    def __init__(self, server_db_version: int = 7, stale_warning_days: int = 30) -> None:
        self.devices: dict[str, FakeDevice] = {}
        self.server_db_version = server_db_version
        self.stale_warning_days = stale_warning_days
        self.sync_required = False
        self.down = False                   # True면 연결 자체가 안 된다(서버 꺼짐·망 끊김)
        self.requests: list[tuple[str, str]] = []   # (메서드, 경로)

    # ------------------------------------------------------------ 관리자 동작

    def only_device(self) -> FakeDevice:
        assert len(self.devices) == 1, f"등록된 단말기가 {len(self.devices)}대입니다"
        return next(iter(self.devices.values()))

    def approve(self, device_id: str | None = None, access_level: int = 2) -> None:
        """승인: ACTIVE로 바꾸고, 아직 토큰이 없을 때만 수령 대기로 둔다(device_repository의 approve와 같음)."""
        device = self.devices[device_id] if device_id else self.only_device()
        device.status = DeviceStatus.ACTIVE
        device.access_level = access_level
        device.pickup_pending = device.token is None

    def suspend(self, device_id: str | None = None) -> None:
        """사용 중지: 토큰은 그대로 두고(heartbeat는 계속 허용) 전체 삭제를 지시한다(5.5절)."""
        device = self.devices[device_id] if device_id else self.only_device()
        if device.status is DeviceStatus.SUSPENDED:     # 이미 중지됐으면 바꾸지 않는다(멱등)
            return
        if device.status is not DeviceStatus.ACTIVE:
            raise ValueError("승인 대기 단말기는 사용 중지할 수 없습니다(DeviceNotActive)")
        device.status = DeviceStatus.SUSPENDED
        if device.token is not None:                    # 받은 토큰이 있을 때만 전체 삭제 지시(받을 수 있으므로)
            device.wipe_required = True
            device.wipe_seq += 1

    def reset_token(self, device_id: str | None = None) -> None:
        """관리자 토큰 재설정: 지금 토큰을 무효로 하고 다시 수령 대기로 둔다. ACTIVE만 허용한다."""
        device = self.devices[device_id] if device_id else self.only_device()
        if device.status is not DeviceStatus.ACTIVE:
            raise ValueError("ACTIVE 단말기만 토큰을 재설정할 수 있습니다")
        device.token = None
        device.pickup_pending = True

    # ------------------------------------------------------------ 전송

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if self.down:
            raise httpx.ConnectError("가짜 서버가 꺼져 있습니다", request=request)
        path, method = request.url.path, request.method
        if method == "POST" and path == api_paths.DEVICE_REGISTER:
            return self._register(request)
        if method == "POST" and path.startswith("/api/v1/devices/") and path.endswith("/credential"):
            return self._credential(request, path.split("/")[4])
        if method == "GET" and path == api_paths.DEVICE_HEARTBEAT:
            return self._heartbeat(request)
        # 없는 경로는 FastAPI처럼 code 없는 본문. 단말기는 code가 NOT_FOUND인 404만 '단말기 없음'으로 본다
        return httpx.Response(404, json={"detail": "Not Found"})

    def _register(self, request: httpx.Request) -> httpx.Response:
        body = httpx.Response(200, content=request.content).json()
        device = self.devices.get(body["device_id"])
        if device is None:
            device = FakeDevice(body["device_id"], body["reg_secret"], body["device_name"])
            self.devices[device.device_id] = device
        elif device.reg_secret != body["reg_secret"]:   # RegistrationSecretMismatch → 401 TOKEN_INVALID
            return _error(401, ErrorCode.TOKEN_INVALID, "등록 비밀값이 다릅니다")
        return _ok(RegisterResponse(status=device.status))     # 같은 비밀값 재요청은 현재 상태(멱등)

    def _credential(self, request: httpx.Request, device_id: str) -> httpx.Response:
        device = self.devices.get(device_id)
        if device is None:
            return _error(404, ErrorCode.NOT_FOUND, "등록되지 않은 단말기입니다")
        if httpx.Response(200, content=request.content).json().get("reg_secret") != device.reg_secret:
            return _error(401, ErrorCode.TOKEN_INVALID, "등록 비밀값이 다릅니다")
        if device.status is DeviceStatus.ACTIVE and device.pickup_pending:
            device.token = secrets.token_urlsafe(32)
            device.pickup_pending = False
            return _ok(CredentialResponse(status=device.status, device_token=device.token))
        return _ok(CredentialResponse(status=device.status))   # 승인 전이거나 이미 받아 감: 토큰 없이 상태만

    def _heartbeat(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        device = next((d for d in self.devices.values() if token and d.token == token), None)
        if device is None:
            return _error(401, ErrorCode.TOKEN_INVALID, "단말기 토큰이 없거나 무효입니다")
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        device.heartbeats.append(query)
        # 사용 중지 단말기도 heartbeat는 허용한다(전체 삭제 지시를 받아야 하므로, S-28)
        return _ok(HeartbeatReply(
            device_status=device.status, access_level=device.access_level,
            server_db_version=self.server_db_version, sync_required=self.sync_required,
            wipe_required=device.wipe_required, wipe_seq=device.wipe_seq,
            stale_warning_days=self.stale_warning_days, results_ready=False,
        ))


def _ok(model) -> httpx.Response:
    return httpx.Response(200, content=model.model_dump_json(), headers={"Content-Type": "application/json"})


def _error(status: int, code: ErrorCode, message: str) -> httpx.Response:
    return httpx.Response(status, content=ErrorResponse(code=code, message=message).model_dump_json(),
                          headers={"Content-Type": "application/json"})
