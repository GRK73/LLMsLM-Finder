import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass

from lma.errors import LmaError, missing
from lma.models import Case, Run, Task, ToolRequest, ToolResult
from lma.storage import Storage, new_id, now


@dataclass(frozen=True)
class Claim:
    task: Task
    token: str


def task_from_row(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        run_id=row["run_id"],
        case_id=row["case_id"],
        state=row["state"],
        request=ToolRequest.model_validate_json(row["request_json"]),
        attempts=row["attempts"],
        depth=row["depth"],
        parent_task_id=row["parent_task_id"],
        result=ToolResult.model_validate_json(row["result_json"]) if row["result_json"] else None,
    )


def event(conn: sqlite3.Connection, run: Run, kind: str, **data) -> None:
    conn.execute(
        "INSERT INTO events(case_id, run_id, type, timestamp, data_json) VALUES (?, ?, ?, ?, ?)",
        (run.case_id, run.id, kind, now().isoformat(), json.dumps(data)),
    )


class Queue:
    def __init__(self, storage: Storage, *, lease_seconds: float = 90):
        self.storage = storage
        self.lease_seconds = lease_seconds

    def start(self, case: Case, mode: str, requests: Iterable[ToolRequest] = ()) -> Run:
        run = Run(id=new_id("run"), case_id=case.id, mode=mode, state="active", created_at=now())
        with self.storage.connect(write=True) as conn:
            if conn.execute(
                "SELECT 1 FROM runs WHERE case_id = ? AND state IN ('active', 'paused')", (case.id,)
            ).fetchone():
                raise LmaError(
                    "run_conflict", "열린 실행이 있습니다. 기존 실행을 재개하거나 취소하세요."
                )
            conn.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
                (run.id, run.case_id, run.mode, run.state, run.created_at.isoformat()),
            )
            event(conn, run, "run.started")
            for request in requests:
                self._enqueue(conn, case, run, request)
        return run

    def get_run(self, run_id: str, case_id: str | None = None) -> Run:
        with self.storage.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None or (case_id is not None and row["case_id"] != case_id):
            raise missing("실행")
        return Run.model_validate(dict(row))

    def snapshot(self, run: Run) -> dict:
        with self.storage.connect() as conn:
            current = conn.execute("SELECT * FROM runs WHERE id = ?", (run.id,)).fetchone()
            counts = conn.execute(
                "SELECT state, COUNT(*) AS total FROM tasks WHERE run_id = ? GROUP BY state",
                (run.id,),
            ).fetchall()
        return {
            **Run.model_validate(dict(current)).model_dump(mode="json"),
            "tasks": {row["state"]: row["total"] for row in counts},
        }

    def latest(self, case: Case) -> Run | None:
        with self.storage.connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE case_id = ? ORDER BY created_at DESC LIMIT 1", (case.id,)
            ).fetchone()
        return Run.model_validate(dict(row)) if row else None

    def enqueue(
        self, case: Case, run: Run, request: ToolRequest, *, parent_task_id: str | None = None
    ) -> Task:
        with self.storage.connect(write=True) as conn:
            current = conn.execute(
                "SELECT * FROM runs WHERE id = ? AND case_id = ?", (run.id, case.id)
            ).fetchone()
            if current is None:
                raise missing("실행")
            return self._enqueue(
                conn, case, Run.model_validate(dict(current)), request, parent_task_id
            )

    def _enqueue(
        self,
        conn: sqlite3.Connection,
        case: Case,
        run: Run,
        request: ToolRequest,
        parent_task_id: str | None = None,
    ) -> Task:
        fingerprint = hashlib.sha256(
            json.dumps([request.tool, request.args], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if request.idempotency_key:
            keyed = conn.execute(
                "SELECT tasks.* FROM task_keys JOIN tasks ON tasks.id = task_keys.task_id "
                "WHERE task_keys.run_id = ? AND task_keys.key = ?",
                (run.id, request.idempotency_key),
            ).fetchone()
            if keyed:
                if keyed["fingerprint"] != fingerprint:
                    raise LmaError("idempotency_conflict", "중복 키가 이미 다른 작업을 가리킵니다.")
                return task_from_row(keyed)
        existing = conn.execute(
            "SELECT * FROM tasks WHERE run_id = ? AND fingerprint = ?", (run.id, fingerprint)
        ).fetchone()
        if existing:
            task = task_from_row(existing)
        else:
            if run.state not in {"active", "paused"}:
                raise LmaError("run_conflict", "작업을 등록할 수 있는 실행이 아닙니다.")
            task = self._new_task(conn, case, run, request, fingerprint, parent_task_id)
        if request.idempotency_key:
            conn.execute(
                "INSERT INTO task_keys VALUES (?, ?, ?)", (run.id, request.idempotency_key, task.id)
            )
        return task

    def _new_task(
        self,
        conn: sqlite3.Connection,
        case: Case,
        run: Run,
        request: ToolRequest,
        fingerprint: str,
        parent_task_id: str | None,
    ) -> Task:
        depth = 0
        if parent_task_id:
            parent = conn.execute(
                "SELECT depth FROM tasks WHERE id = ? AND run_id = ?", (parent_task_id, run.id)
            ).fetchone()
            if parent is None:
                raise missing("상위 작업")
            depth = parent["depth"] + 1
        total = conn.execute("SELECT COUNT(*) FROM tasks WHERE run_id = ?", (run.id,)).fetchone()[0]
        if depth > case.budget.max_depth or total >= case.budget.max_tasks:
            raise LmaError("budget_exhausted", "작업 수 또는 후속 탐색 깊이 한도에 도달했습니다.")
        task = Task(
            id=new_id("task"),
            run_id=run.id,
            case_id=case.id,
            state="queued",
            request=request,
            attempts=0,
            depth=depth,
            parent_task_id=parent_task_id,
        )
        conn.execute(
            "INSERT INTO tasks(id, case_id, run_id, fingerprint, request_json, state, "
            "depth, ready_at, parent_task_id) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (
                task.id,
                case.id,
                run.id,
                fingerprint,
                request.model_dump_json(),
                depth,
                time.time(),
                parent_task_id,
            ),
        )
        event(conn, run, "task.queued", task_id=task.id, tool=request.tool)
        return task

    def get_task(self, case: Case, task_id: str) -> Task:
        with self.storage.connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND case_id = ?", (task_id, case.id)
            ).fetchone()
        if row is None:
            raise missing("작업")
        return task_from_row(row)

    def claim(self, case: Case, run: Run) -> Claim | None:
        with self.storage.connect(write=True) as conn:
            current = conn.execute("SELECT state FROM runs WHERE id = ?", (run.id,)).fetchone()
            if current["state"] != "active":
                return None
            timestamp = time.time()
            expired = LmaError(
                "lease_expired", "작업 실행권이 만료되고 재시도 한도에 도달했습니다."
            )
            conn.execute(
                "UPDATE tasks SET state = 'failed', lease_token = NULL, lease_until = NULL, "
                "result_json = ? WHERE run_id = ? AND state = 'running' AND lease_until <= ? "
                "AND attempts >= ?",
                (expired.result.model_dump_json(), run.id, timestamp, case.budget.max_attempts),
            )
            row = conn.execute(
                "SELECT id FROM tasks WHERE run_id = ? AND "
                "((state IN ('queued','retry_wait') AND ready_at <= ?) "
                "OR (state = 'running' AND lease_until <= ?)) "
                "ORDER BY ready_at, id LIMIT 1",
                (run.id, timestamp, timestamp),
            ).fetchone()
            if row is None:
                self._settle(conn, run)
                return None
            token = new_id("lease")
            claimed = conn.execute(
                "UPDATE tasks SET state = 'running', attempts = attempts + 1, lease_token = ?, "
                "lease_until = ? WHERE id = ? RETURNING *",
                (token, timestamp + self.lease_seconds, row["id"]),
            ).fetchone()
            event(conn, run, "task.started", task_id=row["id"], attempt=claimed["attempts"])
        return Claim(task_from_row(claimed), token)

    def finish(
        self,
        case: Case,
        run: Run,
        claim: Claim,
        result: ToolResult,
        followups: Iterable[ToolRequest] = (),
    ) -> bool:
        task = claim.task
        result = result.model_copy(update={"task_id": task.id})
        states = {
            "ok": "succeeded",
            "partial": "succeeded",
            "empty": "empty",
            "blocked": "blocked",
            "approval_required": "blocked",
        }
        state = states.get(result.status, "failed")
        ready_at = time.time()
        if result.error and result.error.retryable and task.attempts < case.budget.max_attempts:
            state = "retry_wait"
            ready_at += min(2**task.attempts, 30)
        with self.storage.connect(write=True) as conn:
            cursor = conn.execute(
                "UPDATE tasks SET state = ?, ready_at = ?, lease_until = NULL, lease_token = NULL, "
                "result_json = ? WHERE id = ? AND state = 'running' AND lease_token = ? "
                "AND lease_until > ?",
                (state, ready_at, result.model_dump_json(), task.id, claim.token, time.time()),
            )
            if not cursor.rowcount:
                return False
            for request in followups:
                try:
                    self._enqueue(conn, case, run, request, task.id)
                except LmaError as exc:
                    if exc.result.error.code not in {"budget_exhausted", "run_conflict"}:
                        raise
                    result = result.model_copy(
                        update={
                            "status": "partial",
                            "warnings": [*result.warnings, exc.result.error.message],
                        }
                    )
                    conn.execute(
                        "UPDATE tasks SET result_json = ? WHERE id = ?",
                        (result.model_dump_json(), task.id),
                    )
                    break
            event(conn, run, "task.finished", task_id=task.id, state=state)
            self._settle(conn, run)
        return True

    def _settle(self, conn: sqlite3.Connection, run: Run) -> None:
        counts = dict(
            conn.execute(
                "SELECT state, COUNT(*) FROM tasks WHERE run_id = ? GROUP BY state", (run.id,)
            ).fetchall()
        )
        if not counts or counts.keys() & {"queued", "running", "retry_wait"}:
            return
        has_partial = conn.execute(
            "SELECT 1 FROM tasks WHERE run_id = ? AND json_extract(result_json, '$.status') = "
            "'partial' LIMIT 1",
            (run.id,),
        ).fetchone()
        terminal = "partial" if counts.keys() & {"blocked", "failed"} or has_partial else "complete"
        changed = conn.execute(
            "UPDATE runs SET state = ? WHERE id = ? AND state = 'active'", (terminal, run.id)
        )
        if changed.rowcount:
            event(conn, run, "run.finished", state=terminal)

    def change(self, run: Run, action: str) -> Run:
        states = {
            "pause": ("active", "paused"),
            "resume": ("paused", "active"),
            "cancel": (None, "cancelled"),
        }
        before, after = states[action]
        with self.storage.connect(write=True) as conn:
            state = conn.execute("SELECT state FROM runs WHERE id = ?", (run.id,)).fetchone()[0]
            if state == after:
                return run.model_copy(update={"state": after})
            if (before and state != before) or state not in {"active", "paused"}:
                raise LmaError(
                    "run_conflict", f"{state} 상태에서 {action} 작업을 수행할 수 없습니다."
                )
            conn.execute("UPDATE runs SET state = ? WHERE id = ?", (after, run.id))
            if action == "cancel":
                conn.execute(
                    "UPDATE tasks SET state = 'cancelled', lease_until = NULL, lease_token = NULL "
                    "WHERE run_id = ? AND state IN ('queued','retry_wait','running')",
                    (run.id,),
                )
            event(conn, run, f"run.{action}")
        return self.get_run(run.id, run.case_id)

    def events(self, run: Run, after: int = 0, limit: int = 100) -> list[dict]:
        with self.storage.connect() as conn:
            rows = conn.execute(
                "SELECT seq, type, timestamp, data_json FROM events WHERE run_id = ? AND seq > ? "
                "ORDER BY seq LIMIT ?",
                (run.id, after, limit),
            ).fetchall()
        return [
            {
                "seq": row["seq"],
                "type": row["type"],
                "timestamp": row["timestamp"],
                "data": json.loads(row["data_json"]),
            }
            for row in rows
        ]
