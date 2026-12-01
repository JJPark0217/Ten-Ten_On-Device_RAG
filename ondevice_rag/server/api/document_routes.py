"""Admin document upload and deletion endpoints."""
from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import DeleteDocumentsRequest, ErrorResponse, UploadStartResponse
from ondevice_rag.ragcore.domain.enums import ErrorCode

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))


def _authenticated(request: Request) -> bool:
    if not request.app.state.admin_auth_enabled:    # admin.auth_enabled: false면 로그인 없이 허용
        return True
    token = request.cookies.get("admin_session")
    return bool(token and request.app.state.admin_sessions.touch(token))


def _error(status: int, code: ErrorCode, message: str) -> JSONResponse:
    body = ErrorResponse(code=code, message=message)
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


@router.get("/admin/upload")
def upload_page(request: Request):
    if not _authenticated(request):
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/admin/login", status_code=302)
    return templates.TemplateResponse(request=request, name="upload.html", context={"title": "문서 등록"})


@router.post(api_paths.ADMIN_UPLOADS, response_model=UploadStartResponse, status_code=202)
async def start_upload(
    request: Request,
    access_level: int = Form(...),
    files: list[UploadFile] = File(...),
):
    if not _authenticated(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    if access_level not in (1, 2, 3):
        return _error(422, ErrorCode.INVALID_INPUT, "권한 등급은 1, 2, 3 중 하나여야 합니다.")
    worker = request.app.state.ingestion_worker
    if worker.pdf_extractor is None or worker.embedder is None or worker.vector_store is None:
        return _error(
            503,
            ErrorCode.INVALID_INPUT,
            "서버의 PDF 추출기, 임베딩 모델, Vector DB 어댑터가 아직 설정되지 않았습니다.",
        )
    payload: list[tuple[str, bytes]] = []
    total_bytes = 0
    for upload in files:
        content = await upload.read()
        total_bytes += len(content)
        if total_bytes > 100 * 1024 * 1024:
            return _error(413, ErrorCode.INVALID_INPUT, "한 번에 업로드할 수 있는 파일 용량은 총 100MB입니다.")
        payload.append((upload.filename or "", content))
    try:
        batch_id = request.app.state.document_registration.accept_uploads(payload, access_level)
    except ValueError as exc:
        return _error(422, ErrorCode.INVALID_INPUT, str(exc))
    return UploadStartResponse(batch_id=batch_id)


@router.get(api_paths.ADMIN_UPLOAD_BATCH)
def get_upload_batch(batch_id: str, request: Request):
    if not _authenticated(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    batch = request.app.state.document_registration.get_batch(batch_id)
    if batch is None:
        return _error(404, ErrorCode.NOT_FOUND, "업로드 작업을 찾을 수 없습니다.")
    return JSONResponse(content=batch.model_dump(mode="json"))


@router.post(api_paths.ADMIN_DOCUMENTS_DELETE)
def delete_documents(payload: DeleteDocumentsRequest, request: Request):
    if not _authenticated(request):
        return _error(401, ErrorCode.SESSION_EXPIRED, "관리자 세션이 만료되었습니다.")
    report = request.app.state.document_deletion.delete_documents(payload.doc_ids)
    return JSONResponse(content={
        "success_count": report.success_count,
        "failure_count": report.failure_count,
        "items": [
            {"doc_id": item.doc_id, "success": item.success, "reason": item.reason}
            for item in report.items
        ],
    }, status_code=200 if report.failure_count == 0 else 207)
