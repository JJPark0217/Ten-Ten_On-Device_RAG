/*
*    단말기 SQLite 스키마 (상세설계서 7.3절)
*
*    버전 관리(ISS-178 ②): 서버 스키마와 같은 방식이다(ragcore/database_initializer.py). 스키마를 바꾸면 아래 값을
*    올리고, 이미 만든 DB를 새 모양으로 바꾸는 이관 파일 migrations/NNNN_설명.sql을 이 파일 옆에 둔다.
*    버전 표시 전에 만든 단말기 DB(user_version 0, 표 있음)는 버전 1로 본다.
*/

-- Increment this value when a device schema migration is introduced.
PRAGMA user_version = 1;

CREATE TABLE IF NOT EXISTS local_documents (
    doc_id       INTEGER NOT NULL,          -- 서버의 doc_id
    collection   TEXT NOT NULL,             -- chunk가 든 Vector DB 컬렉션
    doc_name     TEXT NOT NULL,
    version      TEXT NOT NULL,
    access_level INTEGER NOT NULL,
    equipment    TEXT NOT NULL,
    chunk_count  INTEGER NOT NULL CHECK (chunk_count >= 0),
    status       TEXT NOT NULL CHECK (status IN ('STAGED', 'ACTIVE', 'REMOVING')),
    staged_at    TEXT,                      -- STAGED에서 NULL = chunk 수신 중(미완료). 완료되면 시각이 채워진다
    activated_at TEXT,
    PRIMARY KEY (doc_id, collection)        -- 전체 재동기화 중에는 같은 문서가 두 컬렉션에 있다
);

CREATE TABLE IF NOT EXISTS offline_history (
    record_id             TEXT PRIMARY KEY,
    asked_at              TEXT NOT NULL,
    question              TEXT NOT NULL,
    risk_level            TEXT,
    processing_mode       TEXT NOT NULL,
    answer_text           TEXT,
    abstain_reason        TEXT,
    evidence_json         TEXT NOT NULL,
    answer_confidence     REAL,
    regenerations         INTEGER NOT NULL CHECK (regenerations >= 0),   -- 재생성 횟수(0이면 재생성 없음)
    switched_to_offline   INTEGER NOT NULL CHECK (switched_to_offline IN (0, 1)),
    db_version            INTEGER NOT NULL,
    access_level_at_query INTEGER NOT NULL,
    upload_status         TEXT NOT NULL CHECK (upload_status IN ('PENDING', 'UPLOADED'))
);

-- 업로드 대상(PENDING)만 오래된 순으로 찾는다. UPLOADED 행은 인덱스에 들어가지 않는다.
CREATE INDEX IF NOT EXISTS idx_offline_history_pending ON offline_history(asked_at) WHERE upload_status = 'PENDING';

CREATE TABLE IF NOT EXISTS verification_inbox (
    record_id           TEXT PRIMARY KEY REFERENCES offline_history(record_id),
    verdict             TEXT NOT NULL CHECK (
        verdict IN ('MATCH', 'MISMATCH', 'NEW_ANSWER', 'BOTH_ABSTAINED', 'SERVER_UNCONFIRMED')
    ),
    server_answer       TEXT,
    server_sources_json TEXT,
    verified_at         TEXT NOT NULL,
    notify              INTEGER NOT NULL CHECK (notify IN (0, 1)),   -- MISMATCH·NEW_ANSWER·SERVER_UNCONFIRMED이면 1
    acknowledged        INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
);

CREATE TABLE IF NOT EXISTS device_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
/* [가능한 key 목록]
*
*   device_id, reg_secret, device_token, device_status, device_name, applied_level, db_version,
*   synced_at, offline_locked, stale_warning_days, active_collection,
*   rules_version,
*   embedding_model_id (체크리스트 T-03 key. 지금 단말기 코드는 이 key를 쓰지 않는다: 임베딩 모델 ID는 임베더의
*                       model_id(없으면 설정 models.embedding)를 동기화 계획 요청에 싣는다. ISS-178 ②),
*   verification_cursor (사후 검증 결과를 어디까지 받았는지. PostVerificationInbox(P-09)가 쓴다),
*   sync_fail_count (연속 동기화 실패 횟수. +1은 DeviceSyncAgent(D-22), 0으로 되돌리는 것은 commit_switch(D-25).
*                    서버가 단말기 레코드를 모른다(404)며 다시 등록해 승인 대기가 되면 DeviceIdentityStore가 3 이상으로
*                    올려 다음 동기화를 전체 재동기화로 만든다. ISS-226),
*   registered (등록 요청을 서버에 이미 보냈는지. DeviceIdentityStore가 쓴다. '1'/'0'),
*   wipe_pending_seq (아직 끝내지 못한 서버의 전체 삭제 지시 번호. DeviceSyncAgent가 지시를 보면 쓰고, 완료 보고가 성공하면
*                     지운다. 0은 번호 없는 지시. wipe_all이 지우는 key가 아니라 삭제 뒤에도 남는다. ISS-173)
*/
