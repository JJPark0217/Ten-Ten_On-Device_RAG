"""규칙 묶음 내려받기 API 시험 (I-10 GET /api/v1/sync/rules/{version}).

파일 DB에 실제 schema.sql을 적용하고, 라우터만 올린 앱에 실제 PerRequestDeviceTokenVerifier와 가짜 RuleBundleService를 붙여
인증·입력 검사·오류 변환·응답 조립·연결 관리를 본다. 계약·동기화 연결 시험은 실제 ServerApiClient와 실제 RuleBundleService(S-32)를 쓴다.
서비스 쪽 동작은 test_rule_bundle_service.py가 맡는다. 설계: docs/I-10_sync_rules_라우트_구현_설계.md.
"""
from __future__ import annotations

import inspect
import json
import logging
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import DeviceRejected, ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.device.sync.device_sync_agent import DeviceSyncAgent  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import RuleBundle, RuleRef  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.ragcore.domain.versions import MAX_RULES_VERSION  # noqa: E402
from ondevice_rag.server.api import device_auth, device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import PerRequestDeviceTokenVerifier  # noqa: E402
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository  # noqa: E402
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger  # noqa: E402
from ondevice_rag.server.sync.rule_bundle_service import RuleBundleService  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
SECRET = "a" * 64
MODEL = "multilingual-e5-small"
SUSPENDED_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.DEVICE_SUSPENDED]
ROUTE_LOG = "ondevice_rag.server.api.device_routes"
WORDS = ("화재", "폭발", "누수", "압력")        # 사전 내용. 로그·오류 응답에 나오면 안 된다


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


def bundle_of(version: int, **extra) -> RuleBundle:
    dictionaries = {
        "risk_keywords": {"HIGH": ["화재", "폭발"], "MEDIUM": ["누수"]},
        "synonyms": {"압력": ["PRESSURE"]},
        "equipment": {"MEP-803A": ["803A"]},
        "measured_terms": ["압력"],
        "numeric_qualifier_groups": {"경보값": ["경보"]},
    }
    dictionaries.update(extra)
    return RuleBundle(version=version, dictionaries=dictionaries)


class FakeRules:
    """RuleBundleService 포트의 bundle(version)만 가진 가짜(버전 → RuleBundle)."""

    def __init__(self, *versions: int):
        self.bundles = {v: bundle_of(v) for v in versions}
        self.calls: list = []
        self.raises: Exception | None = None
        self.override = None            # not None이면 이 값을 그대로 돌려준다(계약 위반 시험)

    def bundle(self, version):
        self.calls.append(version)
        if self.raises is not None:
            raise self.raises
        if self.override is not None:
            return self.override
        return self.bundles.get(version)


class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.opened: list = []
        self.rules = FakeRules(3, 4)
        real = device_routes.connect_database

        def route_connect(*args, **kwargs):          # 이 라우트가 DB 연결을 열면 기록한다(인증기는 자기 연결을 쓴다)
            self.opened.append((args, kwargs))
            return real(*args, **kwargs)

        monkeypatch.setattr(device_routes, "connect_database", route_connect)
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.database_path = db_path
        self.app.state.rule_bundle_service = self.rules
        self.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(self._raw_connect)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def _raw_connect(self):
        return connect_database(self.db_path, timeout=10.0, check_same_thread=False)

    def run(self, action):
        conn = self._raw_connect()
        try:
            result = action(conn)
            conn.commit()
            return result
        finally:
            conn.close()

    def service(self, action):
        return self.run(lambda conn: action(DeviceRegistryService(conn, admin_verifier=OkVerifier())))

    def active(self, device_id=DEVICE_ID, level=2, secret=SECRET):
        def build(service):
            service.request_registration(device_id, "단말", secret)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, secret).device_token

        return self.service(build)

    def doc(self, level=1, chunks=3):
        def insert(conn):
            n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            cur = conn.execute(
                """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash,
                   uploaded_at) VALUES (?, '1', ?, 'REGISTERED', ?, 'p', 'h', '2026-01-01T00:00:00')""",
                (f"문서{n}", level, chunks),
            )
            DbVersionLedger.bump(conn, "DOC_ADDED", doc_id=cur.lastrowid)
            return cur.lastrowid

        return self.run(insert)

    def snapshot(self):
        conn = self._raw_connect()
        try:
            return {
                t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()]
                for t in ("devices", "documents", "db_versions", "server_settings")
            }
        finally:
            conn.close()

    def rules_of(self, token, version, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return self.client.get(f"/api/v1/sync/rules/{version}", headers=headers, **kwargs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    return Env(db_path, monkeypatch)


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _assert_detail_503(response):
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["detail"] and "code" not in body
    return body["detail"]


# ---------------------------------------------------------------- 정상 응답

def test_returns_the_bundle_as_json_with_headers(env):
    token = env.active()
    response = env.rules_of(token, 3)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert "content-encoding" not in response.headers
    assert response.json() == env.rules.bundles[3].model_dump(mode="json")
    assert RuleBundle.model_validate_json(response.content) == env.rules.bundles[3]
    assert "화재" in response.text                       # \uXXXX로 이스케이프하지 않는다
    assert response.json()["dictionaries"]["risk_keywords"]["HIGH"] == ["화재", "폭발"]


def test_every_kept_version_is_served_and_a_missing_one_is_404(env):
    token = env.active()
    assert env.rules_of(token, 3).json()["version"] == 3          # 옛 버전도 준다
    assert env.rules_of(token, 4).json()["version"] == 4
    message = _assert_error(env.rules_of(token, 5), 404, ErrorCode.NOT_FOUND)
    assert "규칙" in message
    assert env.rules.calls == [3, 4, 5]                           # 요청당 서비스 한 번


def test_upper_bound_version_passes_the_format_check(env):
    token = env.active()
    _assert_error(env.rules_of(token, MAX_RULES_VERSION), 404, ErrorCode.NOT_FOUND)
    assert env.rules.calls == [MAX_RULES_VERSION]


def test_query_string_is_ignored(env):
    token = env.active()
    assert env.rules_of(token, 3, params={"x": "1", "offset": "abc"}).status_code == 200


def test_same_request_twice_is_stateless_and_read_only(env):
    token = env.active()
    before = env.snapshot()
    first, second = env.rules_of(token, 3), env.rules_of(token, 3)
    assert first.content == second.content and env.rules.calls == [3, 3]      # 응답을 캐시하지 않는다
    assert env.snapshot() == before


def test_does_not_open_a_database_connection_and_ignores_database_path(env, tmp_path):
    token = env.active()
    env.app.state.database_path = tmp_path / "없는" / "경로.db"
    assert env.rules_of(token, 3).status_code == 200
    assert env.opened == []
    assert not (tmp_path / "없는").exists()


# ---------------------------------------------------------------- 입력 검사

@pytest.mark.parametrize("version", [
    "0", "00", "007", "-1", "abc", "１２", "%20%2012", "+5", "1_000", "1.5", "1e3", "0x10", "٣", "²",
    str(2**63), "9" * 20, "1" * 5000, "0" * 5000, "0" * 19 + "7", "0" * 20 + "7",
])
def test_bad_version_is_422_without_calling_the_service(env, version):
    token = env.active()
    _assert_error(env.rules_of(token, version), 422, ErrorCode.INVALID_INPUT)
    assert env.rules.calls == [] and env.opened == []


def test_a_slash_in_the_path_does_not_match_the_route(env):
    token = env.active()
    response = env.client.get("/api/v1/sync/rules/3/4", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 404 and "detail" in response.json() and env.rules.calls == []


# ---------------------------------------------------------------- 인증

@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer", "Bearer wrong-token"])
def test_missing_and_wrong_tokens_get_401_and_authentication_comes_first(env, header):
    env.active()
    before = env.snapshot()
    headers = {"Authorization": header} if header else {}
    for version in ("3", "abc", "0"):                              # 형식이 틀려도 인증이 먼저(401)
        _assert_error(env.client.get(f"/api/v1/sync/rules/{version}", headers=headers), 401, ErrorCode.TOKEN_INVALID)
    assert env.snapshot() == before and env.rules.calls == []


def test_pending_device_has_no_token_so_401(env):
    env.service(lambda s: s.request_registration(DEVICE_ID, "단말", SECRET))
    _assert_error(env.rules_of("anything", 3), 401, ErrorCode.TOKEN_INVALID)
    assert env.rules.calls == []


def test_suspended_token_gets_403_with_code(env):
    token = env.active()
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    assert _assert_error(env.rules_of(token, 3), 403, ErrorCode.DEVICE_SUSPENDED) == SUSPENDED_MESSAGE
    _assert_error(env.rules_of(token, "abc"), 403, ErrorCode.DEVICE_SUSPENDED)      # 인증이 입력 검사보다 먼저
    assert env.rules.calls == []


def test_authentication_uses_the_sync_endpoint(env, monkeypatch):
    token = env.active()
    seen = []
    verifier = env.app.state.device_token_verifier
    real = verifier.authenticate
    monkeypatch.setattr(verifier, "authenticate", lambda t, endpoint: seen.append(endpoint) or real(t, endpoint))
    assert env.rules_of(token, 3).status_code == 200
    assert [e.name for e in seen] == ["SYNC"]


def test_missing_verifier_is_503_detail(env):
    token = env.active()
    env.app.state.device_token_verifier = None
    _assert_detail_503(env.rules_of(token, 3))
    assert env.rules.calls == []


# ---------------------------------------------------------------- 서비스 없음

@pytest.mark.parametrize("how", ["none", "absent"])
def test_missing_service_is_503_detail_after_authentication(env, caplog, how):
    token = env.active()
    if how == "none":
        env.app.state.rule_bundle_service = None
    else:
        del env.app.state.rule_bundle_service
    with caplog.at_level(logging.WARNING, logger=ROUTE_LOG):
        _assert_detail_503(env.rules_of(token, 3))
    assert any("rule_bundle_service" in r.getMessage() for r in caplog.records)
    _assert_error(env.rules_of(None, 3), 401, ErrorCode.TOKEN_INVALID)      # 인증이 서비스 확인보다 먼저
    _assert_detail_503(env.rules_of(token, "abc"))                          # 서비스 확인이 입력 검사보다 먼저
    assert env.opened == []


# ---------------------------------------------------------------- 서버 오류는 500

@pytest.mark.parametrize("error", [
    OSError("읽기 실패 5.json"), PermissionError("권한 없음 5.json"), ValueError("규칙 묶음 파일 형식이 맞지 않습니다: 5.json"),
    RuntimeError("규칙 묶음 파일 5.json의 version이 파일 이름과 다릅니다"),
])
def test_service_errors_are_500_with_an_error_log(env, caplog, error):
    token = env.active()
    env.rules.raises = error
    with caplog.at_level(logging.WARNING, logger=ROUTE_LOG):
        response = env.rules_of(token, 3)
    assert response.status_code == 500
    assert not any(word in response.text for word in WORDS)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and DEVICE_ID in errors[0].getMessage() and "3" in errors[0].getMessage()
    assert "5.json" in errors[0].getMessage()                               # 파일 이름은 운영자에게 필요하다
    assert not any(word in r.getMessage() for r in caplog.records for word in WORDS)
    assert env.rules.calls == [3]


@pytest.mark.parametrize("returned", [{"version": 3, "dictionaries": {}}, "문자열", 3, [bundle_of(3)]])
def test_service_returning_a_non_bundle_is_500(env, caplog, returned):
    token = env.active()
    env.rules.override = returned
    with caplog.at_level(logging.WARNING, logger=ROUTE_LOG):
        assert env.rules_of(token, 3).status_code == 500
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


@pytest.mark.parametrize("wrong", [2, 4, 1000])
def test_service_returning_another_version_is_500_not_404_or_200(env, wrong):
    token = env.active()
    env.rules.override = bundle_of(wrong)
    assert env.rules_of(token, 3).status_code == 500                        # 서비스 계약 위반을 숨기지 않는다


def test_unexpected_exception_types_are_not_swallowed_into_a_known_status(env):
    token = env.active()
    env.rules.raises = TypeError("버그")
    assert env.rules_of(token, 3).status_code == 500


@pytest.mark.parametrize("override", ["mismatch", "non_bundle"])
def test_contract_violation_log_has_no_dictionary_content(env, caplog, override):
    token = env.active()
    secret = bundle_of(9, marker={"SECRET-WORD": ["SECRET-WORD"]})
    env.rules.override = secret if override == "mismatch" else {"version": 3, "dictionaries": {"SECRET-WORD": 1}}
    with caplog.at_level(logging.DEBUG, logger=ROUTE_LOG):
        response = env.rules_of(token, 3)
    assert response.status_code == 500 and "SECRET-WORD" not in response.text
    assert "SECRET-WORD" not in caplog.text and "dictionaries" not in caplog.text
    assert DEVICE_ID in caplog.text and "3" in caplog.text


def test_download_rules_is_a_sync_def():
    # 파일 읽기가 블로킹이라 스레드풀에서 돌아야 한다(async def면 이벤트 루프를 막는다)
    assert not inspect.iscoroutinefunction(device_routes.download_rules)


@pytest.mark.parametrize("error", [OSError("읽기 실패"), PermissionError("권한"), ValueError("형식"), RuntimeError("버전")])
def test_service_exception_is_reraised_unchanged(env, error):
    token = env.active()
    env.rules.raises = error
    strict = TestClient(env.app)                      # raise_server_exceptions=True: 라우트가 올린 예외가 그대로 보인다
    with pytest.raises(type(error)) as info:
        strict.get("/api/v1/sync/rules/3", headers={"Authorization": f"Bearer {token}"})
    assert info.value is error


# ---------------------------------------------------------------- 로그

def test_success_logs_nothing_and_404_logs_one_warning(env, caplog):
    token = env.active()
    with caplog.at_level(logging.DEBUG, logger=ROUTE_LOG):
        assert env.rules_of(token, 3).status_code == 200
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=ROUTE_LOG):
        env.rules_of(token, 9)
    records = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert DEVICE_ID in records[0].getMessage() and "9" in records[0].getMessage()
    assert token not in "\n".join(r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약

def _device_client(env, token):
    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-encoding")}
        return httpx.Response(response.status_code, headers=headers, content=response.content)

    return ServerApiClient("https://server.test", lambda: token, transport=httpx.MockTransport(forward))


def test_server_api_client_parses_the_bundle_and_maps_errors(env):
    token = env.active()
    with _device_client(env, token) as api:
        assert api.download_rule_bundle(3) == env.rules.bundles[3]
        assert api.download_rule_bundle(4).version == 4
        with pytest.raises(ServerApiError) as missing:
            api.download_rule_bundle(5)
        assert (missing.value.status, missing.value.code) == (404, ErrorCode.NOT_FOUND)
        env.rules.raises = RuntimeError("x")
        with pytest.raises(ServerApiError) as broken:
            api.download_rule_bundle(3)
        assert broken.value.status == 500
        env.rules.raises = None
        env.app.state.rule_bundle_service = None
        with pytest.raises(ServerApiError) as unavailable:
            api.download_rule_bundle(3)
        assert (unavailable.value.status, unavailable.value.code) == (503, None)
    with _device_client(env, "wrong-token") as api:
        with pytest.raises(ServerApiError) as rejected:
            api.download_rule_bundle(3)
        assert (rejected.value.status, rejected.value.code) == (401, ErrorCode.TOKEN_INVALID)
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    with _device_client(env, token) as api:
        with pytest.raises(DeviceRejected):
            api.download_rule_bundle(3)


# ---------------------------------------------------------------- 동기화 연결(실제 RuleBundleService)

def _flat(version: int, **extra) -> dict:
    data = {
        "version": version,
        "risk_keywords": {"HIGH": ["화재", "폭발"], "MEDIUM": ["누수"]},
        "synonyms": {"압력": ["PRESSURE"]},
        "equipment": {"MEP-803A": ["803A"]},
        "measured_terms": ["압력"],
        "numeric_qualifier_groups": {"경보값": ["경보"]},
    }
    data.update(extra)
    return data


def _publish(service, tmp_path, version: int, **extra) -> None:
    path = tmp_path / f"v{version}.json"
    path.write_text(json.dumps(_flat(version, **extra), ensure_ascii=False), encoding="utf-8")
    service.publish(path)


def _plan(env, token, rules_version):
    return env.client.post(api_paths.SYNC_PLAN, headers={"Authorization": f"Bearer {token}"}, json={
        "db_version": 0, "doc_ids": [], "applied_level": 2, "rules_version": rules_version, "embedding_model_id": MODEL,
    })


def test_plan_version_is_served_and_passes_the_device_version_check(env, tmp_path):
    service = RuleBundleService(env.db_path, tmp_path / "data")
    env.app.state.rule_bundle_service = service
    token = env.active()
    env.run(lambda c: ServerSettingsRepository(c).set("embedding_model_id", MODEL))
    env.doc(level=1)
    _publish(service, tmp_path, 3)

    plan = _plan(env, token, None)
    assert plan.status_code == 200 and plan.json()["rules"] == {"version": 3}
    assert _plan(env, token, 3).json()["rules"] is None                 # 단말기가 같은 버전이면 이 API를 부르지 않는다

    rules_dir = tmp_path / "device_rules"
    agent = SimpleNamespace(_api=None, _rules_dir=rules_dir)
    with _device_client(env, token) as api:
        agent._api = api
        saved = DeviceSyncAgent._save_rules(agent, SimpleNamespace(rules=RuleRef(version=plan.json()["rules"]["version"])))
        assert saved == 3
        stored = RuleBundle.model_validate_json((rules_dir / "3.json").read_bytes())
        assert stored.version == 3 and stored == service.bundle(3)
        assert stored.dictionaries["risk_keywords"]["HIGH"] == ["화재", "폭발"]

        # 계획을 받은 뒤 새 규칙이 배포돼도 계획이 가리킨 옛 버전은 그대로 200이다(경쟁 404가 없다)
        _publish(service, tmp_path, 4, measured_terms=["온도"])
        assert api.download_rule_bundle(3).version == 3
        assert api.download_rule_bundle(4).dictionaries["measured_terms"] == ["온도"]
        assert _plan(env, token, 3).json()["rules"] == {"version": 4}


def test_a_version_never_published_is_404_through_the_real_service(env, tmp_path):
    env.app.state.rule_bundle_service = RuleBundleService(env.db_path, tmp_path / "data")
    token = env.active()
    _assert_error(env.rules_of(token, 1), 404, ErrorCode.NOT_FOUND)


def test_a_broken_deployed_file_is_500_through_the_real_service(env, tmp_path):
    service = RuleBundleService(env.db_path, tmp_path / "data")
    env.app.state.rule_bundle_service = service
    token = env.active()
    _publish(service, tmp_path, 3)
    (tmp_path / "data" / "rules" / "3.json").write_text('{"version":3,"dictionaries":{"화재":[', encoding="utf-8")
    response = env.rules_of(token, 3)
    assert response.status_code == 500 and not any(word in response.text for word in WORDS)


# ---------------------------------------------------------------- 라우트 등록·조립

def test_route_is_registered_as_get_only_on_the_authenticated_router():
    routes = [r for r in router.routes if getattr(r, "path", None) == api_paths.SYNC_RULES]
    assert len(routes) == 1 and routes[0].methods == {"GET"}
    assert type(routes[0]).__name__ == "APIRoute"                       # 본문 상한(_BoundedBodyRoute)을 달지 않는다
    assert not [r for r in device_routes._open_router.routes if getattr(r, "path", None) == api_paths.SYNC_RULES]


def _has_multipart() -> bool:
    try:
        import python_multipart  # noqa: F401
    except ImportError:
        try:
            from multipart.multipart import parse_options_header  # noqa: F401
        except ImportError:
            return False
    return True


@pytest.mark.skipif(not _has_multipart(), reason="python-multipart 미설치(server.main import 불가)")
def test_create_app_serves_rules(tmp_path):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "var" / "db" / "server.sqlite3"
    verifier = PerRequestDeviceTokenVerifier(lambda: connect_database(db_path, timeout=10.0, check_same_thread=False))
    app = create_app(config_dir=cfg, database_path=db_path, data_root=tmp_path / "var", device_token_verifier=verifier)
    with TestClient(app) as client:
        body = {"device_id": DEVICE_ID, "device_name": "단말", "reg_secret": SECRET}
        assert client.post(api_paths.DEVICE_REGISTER, json=body).status_code == 200
        conn = connect_database(db_path)
        DeviceRepository(conn).approve(DEVICE_ID, "승인", 2)
        conn.commit()
        conn.close()
        token = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID),
                            json={"reg_secret": SECRET}).json()["device_token"]
        url = "/api/v1/sync/rules/3"
        # create_app은 아직 rule_bundle_service를 조립하지 않는다(T-01/S-40). 그동안은 모든 요청이 503이다
        assert client.get(url, headers={"Authorization": f"Bearer {token}"}).status_code == 503
        client.app.state.rule_bundle_service = FakeRules(3)
        assert client.get(url, headers={"Authorization": f"Bearer {token}"}).json()["version"] == 3
        assert client.get(url).status_code == 401
