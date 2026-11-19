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
*   rules_version, embedding_model_id, verification_cursor,
*   sync_fail_count (연속 동기화 실패 횟수. +1은 DeviceSyncAgent(D-22), 0으로 되돌리는 것은 commit_switch(D-25)),
*   registered (등록 요청을 서버에 이미 보냈는지. DeviceIdentityStore가 쓴다. '1'/'0'),
*   wipe_pending_seq (아직 끝내지 못한 서버의 전체 삭제 지시 번호. DeviceSyncAgent가 지시를 보면 쓰고, 완료 보고가 성공하면
*                     지운다. 0은 번호 없는 지시. wipe_all이 지우는 key가 아니라 삭제 뒤에도 남는다. ISS-173)
*/
