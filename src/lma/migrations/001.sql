CREATE TABLE cases (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    config_json TEXT NOT NULL
);

CREATE TABLE blobs (
    sha256 TEXT PRIMARY KEY,
    size INTEGER NOT NULL
);

CREATE TABLE artifacts (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    sha256 TEXT NOT NULL REFERENCES blobs(sha256),
    created_at TEXT NOT NULL,
    data_json TEXT NOT NULL,
    UNIQUE(case_id, id)
);
CREATE INDEX artifacts_case ON artifacts(case_id, created_at, id);

CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    mode TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(case_id, id)
);
CREATE UNIQUE INDEX runs_open_case ON runs(case_id) WHERE state IN ('active', 'paused');

CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    idem_key TEXT,
    request_json TEXT NOT NULL,
    state TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    ready_at REAL NOT NULL,
    lease_until REAL,
    lease_token TEXT,
    parent_task_id TEXT REFERENCES tasks(id),
    result_json TEXT,
    UNIQUE(run_id, fingerprint),
    UNIQUE(run_id, idem_key),
    FOREIGN KEY(case_id, run_id) REFERENCES runs(case_id, id)
);
CREATE INDEX tasks_ready ON tasks(run_id, state, ready_at);

CREATE TABLE clues (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    created_at TEXT NOT NULL,
    data_json TEXT NOT NULL
);
CREATE INDEX clues_case ON clues(case_id, created_at, id);

CREATE TABLE evidence (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL REFERENCES cases(id),
    artifact_id TEXT,
    retrieved_at TEXT NOT NULL,
    data_json TEXT NOT NULL,
    FOREIGN KEY(case_id, artifact_id) REFERENCES artifacts(case_id, id)
);
CREATE INDEX evidence_case ON evidence(case_id, seq);

CREATE TABLE candidates (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    data_json TEXT NOT NULL
);
CREATE INDEX candidates_case ON candidates(case_id);

CREATE TABLE events (
    seq INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    data_json TEXT NOT NULL,
    FOREIGN KEY(case_id, run_id) REFERENCES runs(case_id, id)
);
CREATE INDEX events_run ON events(run_id, seq);
