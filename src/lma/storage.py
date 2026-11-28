import hashlib
import mimetypes
import os
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from pydantic import JsonValue

from lma.errors import LmaError, missing
from lma.models import Artifact, ArtifactOrigin, Case, CaseCreate, Clue, ClueCreate, Evidence


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def now() -> datetime:
    return datetime.now(UTC)


def default_workspace() -> Path:
    if configured := os.getenv("LMA_WORKSPACE"):
        return Path(configured).expanduser()
    if sys.platform == "win32":
        data = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return data / "LostMediaAgent" / "workspace"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LostMediaAgent" / "workspace"
    data = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "lost-media-agent" / "workspace"


class Storage:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "lma.sqlite3"
        self.staging = self.root / "temp"
        self.staging.mkdir(exist_ok=True)
        self._migrate()

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db, timeout=15)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn

    def _migrate(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
        with self.connect(write=True) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            migrations = sorted(
                p for p in files("lma").joinpath("migrations").iterdir() if p.name.endswith(".sql")
            )
            if version > len(migrations):
                raise RuntimeError("이 프로그램보다 최신 버전의 사건 저장소입니다.")
            for target, migration in enumerate(migrations, start=1):
                if target <= version:
                    continue
                statement = ""
                for line in migration.read_text(encoding="utf-8").splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        conn.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError(f"Incomplete migration {migration.name}")
                conn.execute(f"PRAGMA user_version = {target:d}")

    def create_case(self, args: CaseCreate) -> Case:
        case = Case(**args.model_dump(), id=new_id("case"), created_at=now())
        with self.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO cases VALUES (?, ?, ?)",
                (case.id, case.created_at.isoformat(), case.model_dump_json()),
            )
        return case

    def get_case(self, case_id: str) -> Case:
        with self.connect() as conn:
            row = conn.execute("SELECT config_json FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise missing("사건")
        return Case.model_validate_json(row[0])

    def list_cases(self, limit: int = 50) -> list[Case]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT config_json FROM cases ORDER BY created_at DESC, id LIMIT ?", (limit,)
            ).fetchall()
        return [Case.model_validate_json(row[0]) for row in rows]

    def add_clue(self, case: Case, args: ClueCreate) -> Clue:
        clue = Clue(**args.model_dump(), id=new_id("clue"), case_id=case.id, created_at=now())
        with self.connect(write=True) as conn:
            for evidence_id in args.evidence_ids:
                if (
                    conn.execute(
                        "SELECT 1 FROM evidence WHERE case_id = ? AND id = ?",
                        (case.id, evidence_id),
                    ).fetchone()
                    is None
                ):
                    raise missing("증거")
            conn.execute(
                "INSERT INTO clues VALUES (?, ?, ?, ?)",
                (clue.id, case.id, clue.created_at.isoformat(), clue.model_dump_json()),
            )
        return clue

    def list_clues(self, case: Case) -> list[Clue]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT data_json FROM clues WHERE case_id = ? ORDER BY created_at, id", (case.id,)
            ).fetchall()
        return [Clue.model_validate_json(row[0]) for row in rows]

    def blob_path(self, sha256: str) -> Path:
        return self.root / "blobs" / "sha256" / sha256[:2] / sha256

    def inspect_blob(self, artifact: Artifact) -> tuple[str, int]:
        try:
            with self.blob_path(artifact.sha256).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                return digest, stream.tell()
        except OSError as exc:
            raise LmaError("file_error", "보관 파일을 읽을 수 없습니다.") from exc

    def stage_blob(self, stream: BinaryIO, limit: int) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.staging, suffix=".part", delete=False) as tmp:
                temp_path = Path(tmp.name)
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise LmaError("size_limit", "파일이 사건의 크기 제한을 초과했습니다.")
                    digest.update(chunk)
                    tmp.write(chunk)
                tmp.flush()
                os.fsync(tmp.fileno())
            key = digest.hexdigest()
            path = self.blob_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                try:
                    os.replace(temp_path, path)
                except PermissionError:
                    # Windows can reject a replace while another identical writer's blob is open.
                    if not path.is_file():
                        raise
            return key, size
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def register_artifact(
        self,
        conn: sqlite3.Connection,
        case: Case,
        key: str,
        size: int,
        filename: str,
        *,
        origin: ArtifactOrigin = "user_input",
        mime: str | None = None,
        parent_id: str | None = None,
        metadata: dict[str, JsonValue] | None = None,
    ) -> Artifact:
        if (
            parent_id
            and conn.execute(
                "SELECT 1 FROM artifacts WHERE case_id = ? AND id = ?", (case.id, parent_id)
            ).fetchone()
            is None
        ):
            raise missing("원본 파일")
        artifact = Artifact(
            id=new_id("art"),
            case_id=case.id,
            filename=filename,
            sha256=key,
            size=size,
            mime=mime or mimetypes.guess_type(filename)[0] or "application/octet-stream",
            origin=origin,
            parent_id=parent_id,
            metadata=metadata or {},
            created_at=now(),
        )
        conn.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (key, size))
        conn.execute(
            "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
            (
                artifact.id,
                case.id,
                key,
                artifact.created_at.isoformat(),
                artifact.model_dump_json(),
            ),
        )
        return artifact

    def ingest_file(self, case: Case, path: Path) -> Artifact:
        if not path.is_file():
            raise missing("입력 파일")
        try:
            with path.open("rb") as stream:
                key, size = self.stage_blob(stream, case.budget.max_input_bytes)
        except OSError as exc:
            raise LmaError("file_error", "입력 파일을 읽거나 보관할 수 없습니다.") from exc
        with self.connect(write=True) as conn:
            artifact = self.register_artifact(conn, case, key, size, path.name)
            self.record_evidence(
                conn,
                case,
                "input_ingest",
                "사용자가 등록한 파일",
                artifact_id=artifact.id,
                locator={"filename": path.name},
            )
        return artifact

    def get_artifact(self, case: Case, artifact_id: str) -> Artifact:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM artifacts WHERE case_id = ? AND id = ?",
                (case.id, artifact_id),
            ).fetchone()
        if row is None:
            raise missing("파일")
        return Artifact.model_validate_json(row[0])

    def list_artifacts(self, case: Case) -> list[Artifact]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT data_json FROM artifacts WHERE case_id = ? ORDER BY created_at, id",
                (case.id,),
            ).fetchall()
        return [Artifact.model_validate_json(row[0]) for row in rows]

    def record_evidence(
        self, conn: sqlite3.Connection, case: Case, kind: str, observation: str, **fields
    ) -> Evidence:
        evidence = Evidence(
            id=new_id("ev"),
            case_id=case.id,
            kind=kind,
            observation=observation,
            retrieved_at=now(),
            **fields,
        )
        conn.execute(
            "INSERT INTO evidence(id, case_id, artifact_id, retrieved_at, data_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                evidence.id,
                case.id,
                evidence.artifact_id,
                evidence.retrieved_at.isoformat(),
                evidence.model_dump_json(),
            ),
        )
        return evidence

    def list_evidence(
        self, case: Case, *, cursor: int = 0, limit: int = 25
    ) -> tuple[list[Evidence], str | None]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT seq, data_json FROM evidence WHERE case_id = ? AND seq > ? "
                "ORDER BY seq LIMIT ?",
                (case.id, cursor, limit + 1),
            ).fetchall()
        next_cursor = str(rows[limit - 1]["seq"]) if len(rows) > limit else None
        return [Evidence.model_validate_json(row["data_json"]) for row in rows[:limit]], next_cursor

    def get_evidence(self, case: Case, evidence_id: str) -> Evidence:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM evidence WHERE case_id = ? AND id = ?",
                (case.id, evidence_id),
            ).fetchone()
        if not row:
            raise missing("증거")
        return Evidence.model_validate_json(row["data_json"])
