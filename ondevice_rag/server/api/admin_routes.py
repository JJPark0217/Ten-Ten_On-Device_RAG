"""Admin API routes (상세설계서 v3 8.3절).

The endpoints reuse shared path and request/response contracts from ragcore/domain.
Management-list response models remain in server/models.py as agreed by the team.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import (
    ChangePasswordRequest,
    DashboardResponse,
    DeleteDocumentsRequest,
    ErrorResponse,
    LoginRequest,
    SetupPasswordRequest,
    ApproveDeviceRequest,
    ChangeAccessLevelRequest,
    SuspendDeviceRequest,
    ResetCredentialRequest,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode
from ondevice_rag.server.documents.document_catalog_service import DocumentCatalogService
from ondevice_rag.server.devices.device_registry_service import (
    AdminPasswordMismatch,
    DeviceAlreadyActive,
    DeviceNotActive,
    DeviceNotRegistered,
    DeviceRegistryService,
)
from ondevice_rag.server.models import (
    DeviceListItem,
    DeviceListResponse,
    DocumentListItem,
    DocumentListResponse,
)

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))


def _error(status_code: int, code: ErrorCode, message: str) -> JSONResponse:
    body = ErrorResponse(code=code, message=message)
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def _auth_enabled(request: Request) -> bool:
    """admin.auth_enabled(main._admin_auth_enabled). false면 로그인·세션·암호 확인을 모두 건너뛴다."""
    return request.app.state.admin_auth_enabled


def _auth_disabled_error() -> JSONResponse:
    return _error(404, ErrorCode.NOT_FOUND, "관리자 로그인 기능이 꺼져 있습니다(admin.auth_enabled: false).")


def _is_admin(request: Request) -> bool:
    if not _auth_enabled(request):
        return True
    token = request.cookies.get("admin_session")
    return bool(token and request.app.state.admin_sessions.touch(token))


def _refresh_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        key="admin_session",
        value=token,
        # The 10-minute idle timeout is enforced by AdminSessionStore.touch().
        # Keep a browser-session cookie so active sessions are not cut off at 10 minutes.
        httponly=True,
        secure=request.app.state.cookie_secure,
        samesite="strict",
        path="/",
    )


@router.post(api_paths.ADMIN_SETUP_PASSWORD, status_code=204)
def setup_password(payload: SetupPasswordRequest, request: Request) -> Response:
    if not _auth_enabled(request):
        return _auth_disabled_error()
    service = request.app.state.admin_auth
    if service.is_initialized():
        return _error(409, ErrorCode.INVALID_INPUT, "관리자 암호가 이미 설정되어 있습니다.")
    connection = request.app.state.settings_connection
    try:
        service.initialize_password(payload.new_password)
        connection.commit()
    except ValueError as exc:
        connection.rollback()
        return _error(422, ErrorCode.INVALID_INPUT, str(exc))
    except Exception:
        connection.rollback()
        return _error(500, ErrorCode.INTERNAL_ERROR, "관리자 암호 설정에 실패했습니다.")
    return Response(status_code=204)


@router.post(api_paths.ADMIN_LOGIN, status_code=204)
def login(payload: LoginRequest, request: Request) -> Response:
    if not _auth_enabled(request):
        return _auth_disabled_error()
    service = request.app.state.admin_auth
    if not service.is_initialized():
        return _error(409, ErrorCode.INVALID_INPUT, "먼저 관리자 암호를 설정해야 합니다.")
    if not service.verify_password(payload.password):
        # 로그인 암호 불일치는 세션 만료가 아니므로 LOGIN_FAILED를 쓴다(401). 화면은 이 코드로 "암호 오류"와 "세션 만료"를 구분한다.
        return _error(401, ErrorCode.LOGIN_FAILED, "암호가 올바르지 않습니다.")
    token = request.app.state.admin_sessions.open_session()
    response = Response(status_code=204)
    _refresh_cookie(request, response, token)
    return response


@router.post(api_paths.ADMIN_LOGOUT, status_code=204)
def logout(request: Request) -> Response:
    token = request.cookies.get("admin_session")
    if token:
        request.app.state.admin_sessions.close(token)
    response = Response(status_code=204)
    response.delete_cookie(
        "admin_session",
        path="/",
        secure=request.app.state.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return response


@router.post(api_paths.ADMIN_PASSWORD, status_code=204)
def change_password(payload: ChangePasswordRequest, request: Request) -> Response:
    if not _auth_enabled(request):
        return _auth_disabled_error()
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    connection = request.app.state.settings_connection
    try:
        result = request.app.state.admin_auth.change_password(
            payload.current_password,
            payload.new_password,
            payload.confirm_password,
        )
        if not result.success:
            connection.rollback()
            return _error(422, ErrorCode.INVALID_INPUT, result.reason or "암호를 변경하지 못했습니다.")
        connection.commit()
    except Exception:
        connection.rollback()
        return _error(500, ErrorCode.INTERNAL_ERROR, "암호를 변경하지 못했습니다.")
    response = Response(status_code=204)
    token = request.cookies.get("admin_session")
    if token:
        _refresh_cookie(request, response, token)
    return response


@router.get(api_paths.ADMIN_DASHBOARD, response_model=DashboardResponse)
def dashboard(request: Request):
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    connection = request.app.state.db_connection()
    try:
        db_version = connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM db_versions"
        ).fetchone()[0]
        doc_count = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE status = 'REGISTERED'"
        ).fetchone()[0]
        now = datetime.now(timezone.utc).isoformat()
        connected = connection.execute(
            """
            SELECT COUNT(*) FROM devices
            WHERE status = 'ACTIVE'
              AND last_seen_at IS NOT NULL
              AND julianday(last_seen_at) >= julianday(?) - (15.0 / 86400.0)
            """,
            (now,),
        ).fetchone()[0]
        result = DashboardResponse(
            db_version=int(db_version),
            doc_count=int(doc_count),
            connected_devices=int(connected),
        )
    finally:
        connection.close()
    response = JSONResponse(content=result.model_dump(mode="json"))
    token = request.cookies.get("admin_session")
    if token:
        _refresh_cookie(request, response, token)
    return response


@router.get(api_paths.ADMIN_DOCUMENTS, response_model=DocumentListResponse)
def list_documents(
    request: Request,
    keyword: str | None = Query(default=None, max_length=200),
    access_level: int | None = Query(default=None, ge=1, le=3),
):
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    connection = request.app.state.db_connection()
    try:
        items = DocumentCatalogService(connection).list_documents(
            keyword=keyword,
            access_level=access_level,
        )
        result = DocumentListResponse(items=items, total=len(items))
    finally:
        connection.close()
    response = JSONResponse(content=result.model_dump(mode="json"))
    token = request.cookies.get("admin_session")
    if token:
        _refresh_cookie(request, response, token)
    return response


@router.get(api_paths.ADMIN_DEVICES, response_model=DeviceListResponse)
def list_devices(request: Request):
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    connection = request.app.state.db_connection()
    try:
        db_version = int(
            connection.execute("SELECT COALESCE(MAX(version), 0) FROM db_versions").fetchone()[0]
        )
        rows = connection.execute(
            """
            SELECT d.device_id, d.device_name, d.status, d.access_level,
                   d.applied_level, d.last_seen_at, d.synced_db_version,
                   d.wipe_required, d.credential_pickup_pending,
                   SUM(CASE WHEN o.verify_status IN ('QUEUED', 'RUNNING') THEN 1 ELSE 0 END)
                       AS pending_verification_count
            FROM devices AS d
            LEFT JOIN offline_records AS o ON o.device_id = d.device_id
            GROUP BY d.device_id
            ORDER BY d.registered_at DESC
            """
        ).fetchall()
        items = []
        for row in rows:
            pending = (
                row["status"] == "ACTIVE"
                and (
                    row["wipe_required"] == 1
                    or row["applied_level"] != row["access_level"]
                    or row["synced_db_version"] is None
                    or int(row["synced_db_version"]) < db_version
                )
            )
            last_seen = row["last_seen_at"]
            parsed_last_seen = datetime.fromisoformat(last_seen) if last_seen else None
            pickup_pending = row["credential_pickup_pending"] == 1
            # I-34: the server handed out the token but the device has never sent a heartbeat.
            # Known limit: after a token reset last_seen_at keeps its old value (DeviceRepository.suspend
            # relies on it, ISS-154 ①), so a lost reset response is not flagged here.
            pickup_unconfirmed = row["status"] == "ACTIVE" and not pickup_pending and not last_seen
            items.append(
                DeviceListItem(
                    device_id=row["device_id"],
                    device_name=row["device_name"],
                    status=row["status"],
                    access_level=row["access_level"],
                    sync_pending=bool(pending),
                    last_seen_at=parsed_last_seen,
                    synced_db_version=row["synced_db_version"],
                    pending_verification_count=int(row["pending_verification_count"] or 0),
                    credential_pickup_pending=pickup_pending,
                    credential_pickup_unconfirmed=pickup_unconfirmed,
                )
            )
        result = DeviceListResponse(items=items, total=len(items))
    finally:
        connection.close()
    response = JSONResponse(content=result.model_dump(mode="json"))
    token = request.cookies.get("admin_session")
    if token:
        _refresh_cookie(request, response, token)
    return response


def _parse_day(text: str | None, name: str):
    """YYYY-MM-DD 날짜 쿼리. 없으면 None, 형식이 틀리면 ValueError(문구는 화면에 그대로 보인다)."""
    import re
    from datetime import date

    if text is None or text == "":
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError(f"{name}는 YYYY-MM-DD 형식이어야 합니다.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name}가 올바른 날짜가 아닙니다.") from None


@router.get(api_paths.ADMIN_POST_VERIFICATIONS)
def post_verification_summary(
    request: Request,
    device_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """사후 검증 집계(P-16, SCR-A06). 판정별 건수·일치율·검증 실패·대기·불일치 상세.

    device_id가 없으면 전체 단말기. date_from·date_to는 서버 현지 날짜(YYYY-MM-DD, 둘 다 포함)이고 질문 시각 기준이다.
    날짜 형식 오류와 date_from > date_to는 422 INVALID_INPUT. 계산은 PostVerificationReporter.summarize가 한다.
    """
    from ondevice_rag.server.verification.post_verification_reporter import PostVerificationReporter

    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    try:
        start = _parse_day(date_from, "date_from")
        end = _parse_day(date_to, "date_to")
    except ValueError as exc:
        return _error(422, ErrorCode.INVALID_INPUT, str(exc))
    if start is not None and end is not None and start > end:
        return _error(422, ErrorCode.INVALID_INPUT, "date_from이 date_to보다 늦습니다.")
    connection = request.app.state.db_connection()
    try:
        summary = PostVerificationReporter(connection).summarize(device_id or None, start, end)
    finally:
        connection.close()
    response = JSONResponse(content=summary.to_json())
    token = request.cookies.get("admin_session")
    if token:
        _refresh_cookie(request, response, token)
    return response



# ---------------------------------------------------------------- Browser pages (SCR-A01~A07)

@router.get("/")
def admin_root():
    return RedirectResponse(url="/admin", status_code=302)


@router.get("/admin/setup")
def setup_page(request: Request):
    if not _auth_enabled(request):
        return RedirectResponse(url="/admin", status_code=302)
    if request.app.state.admin_auth.is_initialized():
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"mode": "setup", "title": "관리자 암호 설정"},
    )


@router.get("/admin/login")
def login_page(request: Request):
    if not _auth_enabled(request):
        return RedirectResponse(url="/admin", status_code=302)
    if _is_admin(request):
        return RedirectResponse(url="/admin", status_code=302)
    if not request.app.state.admin_auth.is_initialized():
        return RedirectResponse(url="/admin/setup", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"mode": "login", "title": "관리자 로그인"},
    )


@router.get("/admin")
def admin_home(request: Request):
    if _auth_enabled(request) and not request.app.state.admin_auth.is_initialized():
        return RedirectResponse(url="/admin/setup", status_code=302)
    if not _is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="main.html",
        context={"title": "관리 메인"},
    )


@router.get("/admin/documents")
def documents_page(request: Request):
    if not _is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="documents.html",
        context={"title": "업무 매뉴얼 목록"},
    )


@router.get("/admin/devices")
def devices_page(request: Request):
    if not _is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="devices.html",
        context={"title": "단말기 관리"},
    )


@router.get("/admin/post-verifications")
def post_verifications_page(request: Request):
    if not _is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="post_verifications.html",
        context={"title": "사후 검증 결과"},
    )


@router.get("/admin/password")
def password_page(request: Request):
    if not _auth_enabled(request):
        return RedirectResponse(url="/admin", status_code=302)
    if not _is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="password.html",
        context={"title": "관리자 암호 변경"},
    )


# ---------------------------------------------------------------- Device administration (I-21~I-23)

def _device_action_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, AdminPasswordMismatch):
        return _error(403, ErrorCode.ADMIN_PASSWORD_MISMATCH, "관리자 암호가 올바르지 않습니다.")
    if isinstance(exc, DeviceNotRegistered):
        return _error(404, ErrorCode.NOT_FOUND, "등록된 단말기를 찾을 수 없습니다.")
    if isinstance(exc, (DeviceNotActive, DeviceAlreadyActive, ValueError)):
        return _error(422, ErrorCode.INVALID_INPUT, str(exc))
    # Server-side/data-integrity failures are not client input errors (design §12.39).
    return _error(500, ErrorCode.INTERNAL_ERROR, "단말기 정보를 변경하지 못했습니다.")


def _run_device_admin_action(request: Request, action):
    """Use a request-scoped SQLite connection; DeviceRegistryService owns the transaction."""
    connection = request.app.state.db_connection()
    try:
        service = DeviceRegistryService(
            connection,
            admin_verifier=request.app.state.admin_auth,
            require_admin_password=_auth_enabled(request),
        )
        action(service)
        return Response(status_code=204)
    except Exception as exc:
        connection.rollback()
        return _device_action_error(exc)
    finally:
        connection.close()


@router.post("/admin/api/devices/{device_id}/approve", status_code=204)
def approve_device(device_id: str, payload: ApproveDeviceRequest, request: Request) -> Response:
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    return _run_device_admin_action(request, lambda service: service.approve(
        device_id,
        payload.device_name,
        payload.access_level,
        payload.admin_password,
    ))


@router.post("/admin/api/devices/{device_id}/access-level", status_code=204)
def change_device_access_level(
    device_id: str,
    payload: ChangeAccessLevelRequest,
    request: Request,
) -> Response:
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    return _run_device_admin_action(request, lambda service: service.change_access_level(
        device_id,
        payload.access_level,
        payload.admin_password,
    ))


@router.post("/admin/api/devices/{device_id}/suspend", status_code=204)
def suspend_device(device_id: str, payload: SuspendDeviceRequest, request: Request) -> Response:
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    return _run_device_admin_action(request, lambda service: service.suspend(
        device_id,
        payload.admin_password,
    ))


@router.post(api_paths.ADMIN_DEVICE_RESET_CREDENTIAL, status_code=204)
def reset_device_credential(
    device_id: str,
    payload: ResetCredentialRequest,
    request: Request,
) -> Response:
    """토큰 재설정(I-45, 5.5절 8번). 응답 유실로 토큰을 잃은 ACTIVE 단말기가 /credential로 새 토큰을 한 번 받게 한다.

    동기 def다(관리자 암호 PBKDF2 확인이 느려 async면 이벤트 루프가 막힌다). 오류 변환은 _device_action_error:
    암호 불일치 403, 없는 단말기 404, ACTIVE가 아니거나 형식 오류 422. 로그는 서비스가 남긴다.
    """
    if not _is_admin(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    return _run_device_admin_action(request, lambda service: service.reset_credential(
        device_id,
        payload.admin_password,
    ))
