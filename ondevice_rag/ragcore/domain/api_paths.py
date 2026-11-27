"""서버·단말기 API 경로 (상세설계서 8.2절, 8.3절, 8.4절).

서버 라우터와 단말기 ServerApiClient가 같은 문자열을 쓰도록 한곳에 둔다.
{device_id}, {job_id} 등은 str.format으로 채운다.
제한 시간(heartbeat 2초, 일반 10초, chunk 페이지 30초)은 ServerApiClient의 책임이므로(8.1절) 여기에 두지 않는다.
"""
from __future__ import annotations

# 단말기용 (토큰 인증)
DEVICE_API_PREFIX = "/api/v1"

DEVICE_REGISTER = "/api/v1/devices/register"
DEVICE_CREDENTIAL = "/api/v1/devices/{device_id}/credential"
DEVICE_HEARTBEAT = "/api/v1/devices/me/heartbeat"
QUERIES = "/api/v1/queries"
QUERY_JOB = "/api/v1/queries/{job_id}"                  # GET 조회, DELETE 취소
SYNC_PLAN = "/api/v1/sync/plan"
SYNC_CHUNKS = "/api/v1/sync/documents/{doc_id}/chunks"
SYNC_RULES = "/api/v1/sync/rules/{version}"
SYNC_COMPLETE = "/api/v1/sync/complete"
OFFLINE_RECORDS = "/api/v1/offline-records"
POST_VERIFICATIONS = "/api/v1/post-verifications"

# 관리 화면용 (세션 쿠키 인증)
ADMIN_API_PREFIX = "/admin/api"

ADMIN_SETUP_PASSWORD = "/admin/api/setup-password"
ADMIN_LOGIN = "/admin/api/login"
ADMIN_LOGOUT = "/admin/api/logout"
ADMIN_PASSWORD = "/admin/api/password"
ADMIN_DASHBOARD = "/admin/api/dashboard"
ADMIN_UPLOADS = "/admin/api/uploads"
ADMIN_UPLOAD_BATCH = "/admin/api/uploads/{batch_id}"
ADMIN_DOCUMENTS = "/admin/api/documents"
ADMIN_DOCUMENTS_DELETE = "/admin/api/documents/delete"
ADMIN_DEVICES = "/admin/api/devices"
ADMIN_DEVICE_APPROVE = "/admin/api/devices/{device_id}/approve"
ADMIN_DEVICE_ACCESS_LEVEL = "/admin/api/devices/{device_id}/access-level"
ADMIN_DEVICE_SUSPEND = "/admin/api/devices/{device_id}/suspend"
ADMIN_DEVICE_RESET_CREDENTIAL = "/admin/api/devices/{device_id}/reset-credential"
ADMIN_POST_VERIFICATIONS = "/admin/api/post-verifications"

# 단말기 내부 화면용 (127.0.0.1 전용, 8.4절)
UI_QUERY = "/ui/query"
UI_QUERY_JOB = "/ui/query/{job_id}"
UI_QUERY_CANCEL = "/ui/query/{job_id}/cancel"
UI_STATUS = "/ui/status"
UI_OFFLINE_LOCK = "/ui/offline-lock"
UI_SYNC = "/ui/sync"
UI_VERIFICATIONS = "/ui/verifications"
UI_VERIFICATION_ACK = "/ui/verifications/{record_id}/ack"
