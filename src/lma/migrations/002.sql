CREATE TABLE task_keys (
    run_id TEXT NOT NULL REFERENCES runs(id),
    key TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY(run_id, key)
);
INSERT INTO task_keys SELECT run_id, idem_key, id FROM tasks WHERE idem_key IS NOT NULL;
