-- Management server SQLite schema (상세설계서 v3 7.2절)
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS access_levels (
    level INTEGER PRIMARY KEY CHECK (level BETWEEN 1 AND 3),
    name TEXT NOT NULL
);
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
    chunk_count INTEGER NOT NULL DEFAULT 0 CHECK (chunk_count >= 0),
    original_path TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    registered_at TEXT,
    UNIQUE (doc_name, version)
);
CREATE INDEX IF NOT EXISTS idx_documents_status_level
    ON documents(status, access_level);
CREATE INDEX IF NOT EXISTS idx_documents_name_version
    ON documents(doc_name, version);

CREATE TABLE IF NOT EXISTS db_versions (
    version INTEGER PRIMARY KEY,
    change_type TEXT NOT NULL CHECK (
        change_type IN ('DOC_ADDED', 'DOC_REMOVED', 'RULES_UPDATED', 'EMBEDDING_CHANGED')
    ),
    doc_id INTEGER,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    device_name TEXT,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'ACTIVE', 'SUSPENDED')),
    access_level INTEGER REFERENCES access_levels(level),
    applied_level INTEGER,
    reg_secret_hash TEXT NOT NULL,
    device_token_hash TEXT,
    credential_pickup_pending INTEGER NOT NULL DEFAULT 0 CHECK (credential_pickup_pending IN (0, 1)),
    wipe_required INTEGER NOT NULL DEFAULT 0 CHECK (wipe_required IN (0, 1)),
    synced_db_version INTEGER,
    synced_at TEXT,
    last_seen_at TEXT,
    registered_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_devices_status ON devices(status);
CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen_at);

CREATE TABLE IF NOT EXISTS offline_records (
    record_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    asked_at TEXT NOT NULL,
    question TEXT NOT NULL,
    risk_level TEXT,
    processing_mode TEXT NOT NULL,
    answer_text TEXT,
    abstain_reason TEXT,
    evidence_json TEXT NOT NULL,
    answer_confidence REAL,
    regenerations INTEGER NOT NULL DEFAULT 0 CHECK (regenerations >= 0),
    db_version INTEGER NOT NULL,
    access_level_at_query INTEGER NOT NULL,
    received_at TEXT NOT NULL,
    verify_status TEXT NOT NULL CHECK (verify_status IN ('QUEUED', 'RUNNING', 'DONE', 'FAILED'))
);
CREATE INDEX IF NOT EXISTS idx_offline_records_queue
    ON offline_records(verify_status, received_at);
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
    ensemble_json TEXT,
    verified_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_post_verifications_delivery
    ON post_verifications(delivered_at);

CREATE TABLE IF NOT EXISTS server_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
