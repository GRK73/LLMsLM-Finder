CREATE TABLE captures (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    provider TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    data_json TEXT NOT NULL,
    UNIQUE(case_id, provider, fingerprint)
);
CREATE INDEX captures_case ON captures(case_id);

CREATE TABLE archive_payloads (
    case_id TEXT NOT NULL REFERENCES cases(id),
    provider TEXT NOT NULL,
    locator TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES blobs(sha256),
    data_json TEXT NOT NULL,
    PRIMARY KEY(case_id, provider, locator, sha256)
);
