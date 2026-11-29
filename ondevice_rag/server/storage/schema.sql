/*
*    Management server SQLite schema (상세설계서 v3 7.2절)
*
*    DB 사용하는 코드에서 WAL 설정(설계서 7.2절 참고) 권장
*    예: conn.execute("PRAGMA journal_mode = WAL")
*/

-- Increment this value when a server schema migration is introduced.
PRAGMA user_version = 1;

PRAGMA foreign_keys = ON; -- 참고: initialize_database가 스크립트를 트랜잭션 안에서 실행하므로 이 줄은 효과가 없다. FK 검사는 연결마다 켜야 하며 connect_database가 켠다

CREATE TABLE IF NOT EXISTS access_levels (
    level INTEGER PRIMARY KEY CHECK (level BETWEEN 1 AND 3),
    name TEXT NOT NULL -- 일반, 제한, 기밀
);

-- access_levels 테이블에 3개 시드(seed) 추가
INSERT OR IGNORE INTO access_levels(level, name) VALUES
    (1, '일반'),
    (2, '제한'),
    (3, '기밀');

CREATE TABLE IF NOT EXISTS documents (
    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_name TEXT NOT NULL,
    version TEXT NOT NULL,
    access_level INTEGER NOT NULL REFERENCES access_levels(level),
    equipment TEXT NOT NULL DEFAULT '공통',
    status TEXT NOT NULL CHECK (status IN ('PROCESSING', 'REGISTERED', 'DELETING')),
    chunk_count INTEGER NOT NULL DEFAULT 0 CHECK (chunk_count >= 0), -- 음이 아닌 정수로 제한
    original_path TEXT NOT NULL,
    file_hash TEXT NOT NULL, -- SHA-256
    uploaded_at TEXT NOT NULL,
    registered_at TEXT,
    UNIQUE (doc_name, version)
);

-- documents 테이블의 인덱스. (doc_name, version)은 UNIQUE 제약이 이미 인덱스를 만들므로 따로 만들지 않는다
CREATE INDEX IF NOT EXISTS idx_documents_status_level
    ON documents(status, access_level);

CREATE TABLE IF NOT EXISTS db_versions (
    version INTEGER PRIMARY KEY, -- 현재 DB 버전 = MAX(version)
    change_type TEXT NOT NULL CHECK (
        change_type IN ('DOC_ADDED', 'DOC_REMOVED', 'RULES_UPDATED', 'EMBEDDING_CHANGED')
    ),
    doc_id INTEGER,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY, -- 단말기가 만든 UUID
    device_name TEXT,           -- 등록 요청 때 받은 이름, 승인 때 관리자가 변경 가능
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'ACTIVE', 'SUSPENDED')),
    access_level INTEGER REFERENCES access_levels(level),
    applied_level INTEGER,      -- 단말기 DB에 반영된 등급
    reg_secret_hash TEXT NOT NULL,
    device_token_hash TEXT,
    credential_pickup_pending INTEGER NOT NULL DEFAULT 0 CHECK (credential_pickup_pending IN (0, 1)),
    wipe_required INTEGER NOT NULL DEFAULT 0 CHECK (wipe_required IN (0, 1)),
    wipe_seq INTEGER NOT NULL DEFAULT 0 CHECK (wipe_seq >= 0), -- 전체 삭제 지시 번호. 사용 중지로 지시를 올릴 때마다 1 증가, 삭제 완료 보고가 이 번호를 되돌려 보내 낡은 보고를 구분
    synced_db_version INTEGER,
    synced_at TEXT,
    last_seen_at TEXT,
    registered_at TEXT NOT NULL,
    CHECK (wipe_required = 0 OR wipe_seq >= 1) -- 삭제 지시 중이면 번호는 1 이상
);
CREATE INDEX IF NOT EXISTS idx_devices_status ON devices(status);
CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen_at);

CREATE TABLE IF NOT EXISTS offline_records (
    record_id TEXT PRIMARY KEY,     -- 단말기가 만든 UUID, 중복 업로드 방지
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    asked_at TEXT NOT NULL,
    question TEXT NOT NULL,
    risk_level TEXT,
    processing_mode TEXT NOT NULL,
    answer_text TEXT,               -- 보류면 NULL
    abstain_reason TEXT,
    evidence_json TEXT NOT NULL,    -- 근거 chunk 출처 목록
    answer_confidence REAL,
    regenerations INTEGER NOT NULL DEFAULT 0 CHECK (regenerations >= 0), -- 재생성 횟수(0이면 재생성 없음). 음이 아닌 정수로 제한 + 디폴트값 0
    db_version INTEGER NOT NULL,
    access_level_at_query INTEGER NOT NULL,
    received_at TEXT NOT NULL,
    verify_status TEXT NOT NULL CHECK (verify_status IN ('QUEUED', 'RUNNING', 'DONE', 'FAILED'))
);

-- offline_records의 인덱스(출처: 설계서 7.2절)
CREATE INDEX IF NOT EXISTS idx_offline_records_queue
    ON offline_records(verify_status, received_at);
-- 설계서 7.2절에는 없지만 offline_records의 인덱스 1개를 추가: 
CREATE INDEX IF NOT EXISTS idx_offline_records_device_asked
    ON offline_records(device_id, asked_at);

CREATE TABLE IF NOT EXISTS post_verifications (
    record_id TEXT PRIMARY KEY REFERENCES offline_records(record_id),
    verdict TEXT NOT NULL CHECK (
        verdict IN ('MATCH', 'MISMATCH', 'NEW_ANSWER', 'BOTH_ABSTAINED', 'SERVER_UNCONFIRMED')
    ),
    server_answer TEXT,
    server_sources_json TEXT,
    server_processing_mode TEXT,
    ensemble_json TEXT, -- 모델별 일치 여부
    verified_at TEXT NOT NULL,
    delivered_at TEXT
);
-- post_verifications의 인덱스
CREATE INDEX IF NOT EXISTS idx_post_verifications_delivery
    ON post_verifications(delivered_at);

CREATE TABLE IF NOT EXISTS server_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
/* [server_settings에 들어가는 key 목록]
* admin_password_hash, admin_password_salt,
* embedding_model_id, rules_version, rules_sha256(배포한 규칙 묶음 내용 해시, RuleBundleService.publish가 rules_version과 함께 씀),
* stale_warning_days,
* verification_db_id(사후 검증 결과 커서의 서버 DB 식별값, PostVerificationReporter가 처음 쓸 때 만듦)
*/
