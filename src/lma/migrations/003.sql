CREATE TABLE search_ledger (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    provider TEXT NOT NULL,
    query TEXT NOT NULL,
    locale TEXT NOT NULL,
    time_range TEXT,
    result_limit INTEGER NOT NULL,
    state TEXT NOT NULL,
    result_count INTEGER NOT NULL,
    searched_at TEXT NOT NULL,
    artifact_id TEXT,
    FOREIGN KEY(case_id, artifact_id) REFERENCES artifacts(case_id, id)
);
CREATE INDEX search_ledger_case ON search_ledger(case_id, searched_at, id);
