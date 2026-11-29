"""관리 화면 템플릿 렌더링 시험(I-43: 설정·로그인·메인·암호 변경·문서 목록·문서 등록).

단말기 관리(devices.html)·사후 검증 결과(post_verifications.html)는 test_admin_post_verification_views.py가 본다.
여기서는 나머지 화면이
- 공통 틀(base.html)과 함께 렌더되고 로그인 전에는 로그인(또는 최초 암호 설정) 화면으로 보내지는지,
- 화면 스크립트가 쓰는 요소 id와 부르는 API가 있는지,
- 스크립트가 읽고 보내는 칸 이름이 서버 응답·요청 스키마와 맞는지
를 본다. 칸 이름이 어긋나면 화면에는 빈칸이나 'undefined'가 보일 뿐 서버 시험은 통과하므로 여기서 잡는다.
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.ragcore.domain.api_schemas import (ChangePasswordRequest, DashboardResponse, DeleteDocumentsRequest,
                                                     LoginRequest, SetupPasswordRequest, UploadStartResponse)
from ondevice_rag.ragcore.domain.enums import PdfFailReason
from ondevice_rag.server.documents.ingestion_worker import _FAILURE_MESSAGES, IngestionFailureReason
from ondevice_rag.server.main import create_app
from ondevice_rag.server.models import DocumentListItem, DocumentListResponse, UploadBatchResponse, UploadFileProgress

PASSWORD = "Admin1234"
NAV = ("/admin", "/admin/upload", "/admin/documents", "/admin/devices", "/admin/post-verifications", "/admin/password")
PAGES = [("/admin", "관리 메인"), ("/admin/documents", "업무 매뉴얼 목록"), ("/admin/password", "관리자 암호 변경"),
         ("/admin/upload", "문서 등록")]


def _app(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                      data_root=tmp_path / "var")


@pytest.fixture
def fresh(tmp_path):
    """관리자 암호를 아직 정하지 않은 서버."""
    with TestClient(_app(tmp_path)) as client:
        yield client


@pytest.fixture
def initialized(fresh):
    """암호는 정했지만 로그인하지 않은 상태."""
    assert fresh.post("/admin/api/setup-password", json={"new_password": PASSWORD}).status_code == 204
    return fresh


@pytest.fixture
def admin(initialized):
    assert initialized.post("/admin/api/login", json={"password": PASSWORD}).status_code == 204
    return initialized


def _page(client, path: str, title: str) -> str:
    page = client.get(path)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert f"<title>{title}</title>" in page.text
    return page.text


def _redirect(client, path: str) -> str:
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 302, path
    return response.headers["location"]


def _ids(text: str, *ids: str) -> None:
    for element in ids:
        assert f'id="{element}"' in text, element


# ---------------------------------------------------------------- 최초 설정·로그인(SCR-A01)

def test_setup_page_before_first_password(fresh):
    assert _redirect(fresh, "/") == "/admin"
    assert _redirect(fresh, "/admin") == "/admin/setup"
    assert _redirect(fresh, "/admin/login") == "/admin/setup"
    text = _page(fresh, "/admin/setup", "관리자 암호 설정")
    assert 'const mode="setup";' in text                      # 스크립트가 고를 엔드포인트
    assert "최초 실행입니다" in text and ">암호 설정</button>" in text
    _ids(text, "auth-form", "password", "message")
    assert 'id="password" type="password"' in text
    assert '"/admin/api/setup-password"' in text and "{new_password:password}" in text
    assert set(SetupPasswordRequest.model_fields) == {"new_password"}


def test_login_page_after_setup_and_redirect_once_logged_in(initialized):
    assert _redirect(initialized, "/admin/setup") == "/admin/login"
    text = _page(initialized, "/admin/login", "관리자 로그인")
    assert 'const mode="login";' in text
    assert "관리자 계정으로 로그인해 주세요" in text and ">로그인</button>" in text
    assert '"/admin/api/login"' in text and "{password:password}" in text
    assert set(LoginRequest.model_fields) == {"password"}
    assert initialized.post("/admin/api/login", json={"password": PASSWORD}).status_code == 204
    assert _redirect(initialized, "/admin/login") == "/admin"


@pytest.mark.parametrize("path", [path for path, _ in PAGES] + ["/admin/devices", "/admin/post-verifications"])
def test_admin_pages_send_to_login_before_login(initialized, path):
    assert _redirect(initialized, path) == "/admin/login"


# ---------------------------------------------------------------- 공통 틀(base.html)

@pytest.mark.parametrize("path,title", PAGES)
def test_pages_render_with_common_layout(admin, path, title):
    text = _page(admin, path, title)
    assert f"<h1>{title}</h1>" in text
    for href in NAV:
        assert f'<a href="{href}">' in text, href
    _ids(text, "logout")
    assert '"/admin/api/logout"' in text


# ---------------------------------------------------------------- 메인(SCR-A02)

def test_main_page_reads_dashboard_fields(admin):
    text = _page(admin, "/admin", "관리 메인")
    _ids(text, "db-version", "doc-count", "device-count", "notice")
    assert 'fetch("/admin/api/dashboard")' in text
    shown = set(re.findall(r"\.textContent=d\.(\w+)", text))
    assert set(DashboardResponse.model_fields) <= shown, set(DashboardResponse.model_fields) - shown   # 세 값을 모두 보인다
    dashboard = admin.get("/admin/api/dashboard")
    assert dashboard.status_code == 200 and set(dashboard.json()) == set(DashboardResponse.model_fields)
    assert '<a class="button primary" href="/admin/upload">' in text and '<a class="button" href="/admin/documents">' in text


# ---------------------------------------------------------------- 문서 목록(SCR-A04)

def test_documents_page_reads_list_fields_and_escapes_text(admin):
    text = _page(admin, "/admin/documents", "업무 매뉴얼 목록")
    _ids(text, "filter-form", "keyword", "level", "document-rows", "delete-selected", "message")
    assert re.findall(r'<option value="(\d*)">', text) == ["", "1", "2", "3"]
    assert re.findall(r"<th>(.*?)</th>", text) == ["", "문서명", "버전", "권한", "장비", "상태", "Chunk", "등록 일시"]
    assert 'fetch("/admin/api/documents?"+p)' in text and "d.items" in text
    row = re.search(r"rows\.map\(x=>(.*?)\)\.join", text, flags=re.S).group(1)
    shown = set(re.findall(r"\bx\.(\w+)", row))
    assert shown <= set(DocumentListItem.model_fields), shown - set(DocumentListItem.model_fields)
    assert shown >= {"doc_id", "doc_name", "version", "access_level", "equipment", "status", "chunk_count"}
    for field in ("doc_name", "version", "equipment", "status"):
        assert f"esc(x.{field})" in row, field                 # 받은 글은 이스케이프해서 넣는다
    assert "esc(x.registered_at||x.uploaded_at" in row
    assert '"/admin/api/documents/delete"' in text and "{doc_ids:ids}" in text
    assert set(DeleteDocumentsRequest.model_fields) == {"doc_ids"}
    listing = admin.get("/admin/api/documents")
    assert listing.status_code == 200 and set(listing.json()) == set(DocumentListResponse.model_fields)


def test_documents_page_reads_delete_result_fields(admin):
    """삭제 결과는 응답 모델 없이 dict로 돌려주므로(document_routes.py), 없는 문서를 지워 실제 응답 칸과 맞춰 본다."""
    text = _page(admin, "/admin/documents", "업무 매뉴얼 목록")
    handler = text.split('getElementById("delete-selected")', 1)[1].split("</script>", 1)[0]
    result = admin.post("/admin/api/documents/delete", json={"doc_ids": [999999]})
    assert result.status_code in (200, 207)
    body = result.json()
    assert set(re.findall(r"\bd\.(\w+)", handler)) == set(body)          # success_count·failure_count·items
    assert body["items"], body
    item_fields = set(re.findall(r"\bx\.(\w+)", handler)) - {"value"}    # x.value는 선택 상자 값이다
    assert item_fields == set(body["items"][0])                         # doc_id·success·reason


# ---------------------------------------------------------------- 암호 변경(SCR-A07)

def test_password_page_posts_change_request_fields(admin):
    text = _page(admin, "/admin/password", "관리자 암호 변경")
    _ids(text, "password-form", "current-password", "new-password", "confirm-password", "message")
    assert 'fetch("/admin/api/password"' in text
    assert set(re.findall(r"(\w+):byId\(", text)) == set(ChangePasswordRequest.model_fields)


# ---------------------------------------------------------------- 문서 등록(SCR-A03)

def test_upload_page_controls_and_progress_fields(admin):
    text = _page(admin, "/admin/upload", "문서 등록")
    _ids(text, "upload-form", "drop-zone", "upload-files", "selected-files", "upload-message", "progress-wrap",
         "upload-summary", "progress-list")
    assert '<input id="upload-files" type="file" name="files" accept="application/pdf,.pdf" multiple required>' in text
    assert '<select name="access_level" required>' in text
    assert re.findall(r'<option value="(\d)">', text) == ["1", "2", "3"]
    assert 'fetch("/admin/api/uploads",{method:"POST",body:new FormData(form)})' in text
    assert '"/admin/api/uploads/"+encodeURIComponent(id)' in text
    assert "d.batch_id" in text and set(UploadStartResponse.model_fields) == {"batch_id"}
    # 진행 상황 갱신이 읽는 칸은 응답 모델의 칸과 같다(batch_id는 요청 주소에 쓴다)
    assert set(re.findall(r"\bb\.(\w+)", text)) == set(UploadBatchResponse.model_fields) - {"batch_id"}
    assert set(re.findall(r"\bfile\.(\w+)", text)) == set(UploadFileProgress.model_fields)


def test_upload_page_has_a_message_for_every_failure_reason(admin):
    """서버가 남기는 등록 실패 사유 코드마다 화면 문구가 있고, 서버 문구와 같다(5.3절 사유 코드 표).

    DUPLICATE는 5.3절의 실패 사유가 아니고, 서버가 상황에 따라 다른 result 문구를 보내므로(이미 등록됨·등록 처리 중)
    여기서 요구하지 않는다. 화면이 사유 문구와 result 중 무엇을 먼저 보이는지도 정하지 않는다(ISS-168).
    """
    text = _page(admin, "/admin/upload", "문서 등록")
    block = re.search(r"const failureMessages=\{(.*?)\};", text, flags=re.S).group(1)
    messages = dict(re.findall(r'(\w+):"([^"]*)"', block))
    server_codes = (set(_FAILURE_MESSAGES) | {reason.value for reason in PdfFailReason}
                    | {reason.value for reason in IngestionFailureReason})
    assert server_codes <= set(messages), server_codes - set(messages)
    for code, message in _FAILURE_MESSAGES.items():
        assert messages[code] == message, code


def test_devices_page_exposes_token_reset_action_for_active_devices(admin):
    text = _page(admin, "/admin/devices", "단말기 관리")
    assert 'data-action="reset-credential"' in text
    assert 'endpoint+="/reset-credential"' in text
    assert 'action==="reset-credential"' in text
    assert "requestAdminPassword()" in text


def test_upload_page_prefers_server_result_over_reason_code_message(admin):
    # 서버의 result는 늘 사용자용 한국어 문구다. 사유 코드 문구를 먼저 쓰면 처리 중인 중복
    # ('이미 등록 처리 중인 문서입니다.')도 '이미 등록된 문서입니다.'로 보인다(ISS-168).
    text = _page(admin, "/admin/upload", "문서 등록")
    assert 'file.result||failureMessages[file.reason]||""' in text
    assert 'failureMessages[file.reason]||file.result' not in text
