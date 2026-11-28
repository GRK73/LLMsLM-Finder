import hashlib
import re
import sqlite3
from typing import Literal

from pydantic import Field

from lma.archives import payload_kind
from lma.errors import LmaError, missing
from lma.models import Artifact, Candidate, Case, Evidence, Id, Model, NonEmpty, ToolResult
from lma.storage import Storage, new_id, now

DIRECT_OBSERVATIONS = frozenset({"page_observation", "archive_payload", "ia_metadata"})
CHECKSUM_SOURCE_LIMIT = 2 * 1024**2
METADATA_KINDS = frozenset({"ia_metadata", "ia_search", "page_observation", "archive_index"})


class CandidateCreate(Model):
    label: NonEmpty = Field(max_length=256)
    edition: NonEmpty | None = Field(default=None, max_length=256)
    artifact_id: Id | None = None


class CandidateList(Model):
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10000)


class CandidateRef(Model):
    candidate_id: Id


class LinkArgs(CandidateRef):
    evidence_id: Id
    polarity: Literal["supports", "contradicts", "context"]
    rationale: NonEmpty = Field(max_length=2000)
    same_origin_as: Id | None = None


class HashReference(Model):
    evidence_id: Id
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class VerifyArgs(CandidateRef):
    identity_review: Literal["confirmed", "rejected"] | None = None
    identity_basis_ids: list[Id] = Field(default_factory=list, max_length=20)
    rationale: NonEmpty | None = Field(default=None, max_length=2000)
    checksum: HashReference | None = None
    full_media_basis: NonEmpty | None = Field(default=None, max_length=2000)


def _candidate(conn: sqlite3.Connection, case: Case, candidate_id: str) -> Candidate:
    row = conn.execute(
        "SELECT data_json FROM candidates WHERE case_id = ? AND id = ?", (case.id, candidate_id)
    ).fetchone()
    if not row:
        raise missing("후보")
    return Candidate.model_validate_json(row["data_json"])


def _evidence(conn: sqlite3.Connection, case: Case, evidence_id: str) -> Evidence:
    row = conn.execute(
        "SELECT data_json FROM evidence WHERE case_id = ? AND id = ?", (case.id, evidence_id)
    ).fetchone()
    if not row:
        raise missing("증거")
    return Evidence.model_validate_json(row["data_json"])


def _observed(evidence: Evidence) -> bool:
    return bool(
        evidence.kind in DIRECT_OBSERVATIONS
        and evidence.source_url
        and evidence.artifact_id
        and evidence.locator
        and evidence.locator.get("availability") not in {"blocked", "payload_missing", "index_only"}
    )


def _independent_groups(rows: list[tuple[sqlite3.Row, Evidence]]) -> int:
    # Each common origin or identical artifact digest joins the evidence into the same group.
    roots: dict[str, str] = {}

    def root(key: str) -> str:
        while key in roots:
            key = roots[key]
        return key

    qualifying = []
    for row, evidence in rows:
        origin = evidence.origin_group or evidence.source_url
        keys = ["ev:" + evidence.id]
        if origin:
            keys.append("origin:" + origin)
        if row["sha256"]:
            keys.append("sha256:" + row["sha256"])
        if row["same_origin_as"]:
            keys.append("ev:" + row["same_origin_as"])
        for key in keys[1:]:
            left, right = root(keys[0]), root(key)
            if left != right:
                roots[left] = right
        if row["polarity"] == "supports" and _observed(evidence):
            qualifying.append(keys[0])
    return len({root(key) for key in qualifying})


class Candidates:
    def __init__(self, storage: Storage):
        self.storage = storage

    def create(self, case: Case, args: CandidateCreate) -> ToolResult:
        if args.artifact_id:
            self.storage.get_artifact(case, args.artifact_id)
        candidate = Candidate(id=new_id("cand"), case_id=case.id, **args.model_dump())
        with self.storage.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO candidates VALUES (?, ?, ?)",
                (candidate.id, case.id, candidate.model_dump_json()),
            )
        return ToolResult(items=[candidate.model_dump(mode="json")])

    def list_candidates(self, case: Case, args: CandidateList) -> ToolResult:
        with self.storage.connect() as conn:
            rows = conn.execute(
                "SELECT data_json FROM candidates WHERE case_id = ? ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (case.id, args.limit + 1, args.offset),
            ).fetchall()
        return ToolResult(
            status="ok" if rows else "empty",
            items=[
                Candidate.model_validate_json(row[0]).model_dump(mode="json")
                for row in rows[: args.limit]
            ],
            next_cursor=str(args.offset + args.limit) if len(rows) > args.limit else None,
        )

    def link(self, case: Case, args: LinkArgs) -> ToolResult:
        with self.storage.connect(write=True) as conn:
            candidate = _candidate(conn, case, args.candidate_id)
            evidence = _evidence(conn, case, args.evidence_id)
            if args.same_origin_as:
                _evidence(conn, case, args.same_origin_as)
            fields = (
                case.id,
                candidate.id,
                evidence.id,
                args.polarity,
                args.rationale,
                args.same_origin_as,
            )
            conn.execute(
                "INSERT INTO candidate_evidence VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(candidate_id, evidence_id) DO UPDATE SET polarity = excluded.polarity, "
                "rationale = excluded.rationale, same_origin_as = excluded.same_origin_as",
                fields,
            )
            reset = Candidate(
                id=candidate.id,
                case_id=case.id,
                label=candidate.label,
                edition=candidate.edition,
                artifact_id=candidate.artifact_id,
                evidence_ids=list(dict.fromkeys([*candidate.evidence_ids, evidence.id])),
            )
            conn.execute(
                "UPDATE candidates SET data_json = ? WHERE id = ? AND case_id = ?",
                (reset.model_dump_json(), reset.id, case.id),
            )
        return ToolResult(items=[args.model_dump(mode="json")])

    def verify(self, case: Case, args: VerifyArgs) -> ToolResult:
        warnings = []
        with self.storage.connect(write=True) as conn:
            candidate = _candidate(conn, case, args.candidate_id)
            refresh = args.model_fields_set == {"candidate_id"} and candidate.verification.get(
                "review"
            )
            if refresh:
                args = VerifyArgs.model_validate(candidate.verification["review"])
            rows = conn.execute(
                "SELECT link.*, ev.data_json, artifacts.sha256 FROM candidate_evidence link "
                "JOIN evidence ev ON ev.id = link.evidence_id "
                "LEFT JOIN artifacts ON artifacts.id = ev.artifact_id "
                "WHERE link.case_id = ? AND link.candidate_id = ? ORDER BY link.rowid",
                (case.id, candidate.id),
            ).fetchall()
            evidence = [(row, Evidence.model_validate_json(row["data_json"])) for row in rows]
            groups = _independent_groups(evidence)
            identity, bases = self._identity(evidence, groups, args)
            artifact = self._artifact(conn, case, candidate.artifact_id)
            try:
                stored_ok, integrity, digest, reference = self._integrity(
                    conn, case, artifact, evidence, args.checksum
                )
            except LmaError as exc:
                if not refresh or exc.result.error.code not in {
                    "checksum_basis_required",
                    "file_error",
                }:
                    raise
                stored_ok, integrity, digest, reference = self._integrity(
                    conn, case, artifact, evidence, None
                )
                warnings.append("이전에 확인한 외부 해시의 원문을 다시 검증하지 못했습니다.")
            availability = self._availability(
                case, artifact if stored_ok is not False else None, evidence
            )
            if args.full_media_basis:
                if (
                    artifact
                    and integrity == "hash_verified"
                    and availability in {"partial_media", "unknown"}
                    and self._eligible_full_file(case, artifact)
                ):
                    availability = "full_media"
                elif refresh:
                    warnings.append("전체 매체 판정의 근거가 현재 파일에 적용되지 않습니다.")
                else:
                    raise LmaError(
                        "full_media_basis_required",
                        "전체 매체 판정에는 대상 파일과 그 판본의 외부 SHA-256 근거가 필요합니다.",
                    )
            details = {
                "verified_at": now().isoformat(),
                "ruleset": "local-v1",
                "identity_basis_ids": bases,
                "independent_supporting_origins": groups,
                "contradiction_ids": [
                    ev.id for link, ev in evidence if link["polarity"] == "contradicts"
                ],
                "rationale": args.rationale,
                "full_media_basis": args.full_media_basis if availability == "full_media" else None,
                "computed_sha256": digest,
                "storage_intact": stored_ok,
                "checksum_evidence_id": reference,
                "review": args.model_dump(mode="json"),
            }
            result = candidate.model_copy(
                update={
                    "identity_status": identity,
                    "availability_status": availability,
                    "integrity_status": integrity,
                    "evidence_ids": [ev.id for _, ev in evidence],
                    "verification": details,
                }
            )
            conn.execute(
                "UPDATE candidates SET data_json = ? WHERE id = ? AND case_id = ?",
                (result.model_dump_json(), result.id, case.id),
            )
        return ToolResult(items=[result.model_dump(mode="json")], warnings=warnings)

    @staticmethod
    def _identity(evidence, groups: int, args: VerifyArgs) -> tuple[str, list[str]]:
        support = {
            ev.id for link, ev in evidence if link["polarity"] == "supports" and _observed(ev)
        }
        contradictions = {ev.id for link, ev in evidence if link["polarity"] == "contradicts"}
        observed_conflicts = {
            ev.id for _, ev in evidence if ev.id in contradictions and _observed(ev)
        }
        if args.identity_review:
            bases = list(dict.fromkeys(args.identity_basis_ids))
            eligible = support if args.identity_review == "confirmed" else observed_conflicts
            if not args.rationale or not bases or not set(bases) <= eligible:
                raise LmaError(
                    "identity_basis_required",
                    "판정에는 대조 근거와 연결된 원문 증거 ID를 지정하세요.",
                )
            if args.identity_review == "confirmed" and contradictions:
                raise LmaError(
                    "unresolved_contradiction", "연결된 반증을 검토한 뒤 식별을 확정하세요."
                )
            return args.identity_review, bases
        return ("probable" if groups >= 2 and not contradictions else "hypothesis"), sorted(support)

    @staticmethod
    def _artifact(conn: sqlite3.Connection, case: Case, artifact_id: str | None) -> Artifact | None:
        if artifact_id is None:
            return None
        row = conn.execute(
            "SELECT data_json FROM artifacts WHERE case_id = ? AND id = ?", (case.id, artifact_id)
        ).fetchone()
        if not row:
            raise missing("파일")
        return Artifact.model_validate_json(row[0])

    def _integrity(self, conn, case, artifact, evidence, reference):
        if artifact is None:
            if reference:
                raise LmaError("checksum_basis_required", "비교할 후보 파일을 지정하세요.")
            return None, "not_checked", None, None
        try:
            digest, size = self.storage.inspect_blob(artifact)
        except LmaError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return False, "invalid", None, None
            raise
        if (digest, size) != (artifact.sha256, artifact.size):
            return False, "invalid", digest, None
        if reference:
            linked = next(
                (
                    ev
                    for row, ev in evidence
                    if ev.id == reference.evidence_id
                    and row["polarity"] != "contradicts"
                    and _observed(ev)
                ),
                None,
            )
            source = self._artifact(conn, case, linked.artifact_id) if linked else None
            if (
                not source
                or source.sha256 == artifact.sha256
                or source.size > CHECKSUM_SOURCE_LIMIT
            ):
                raise LmaError("checksum_basis_required", "독립된 원문에서 외부 해시를 확인하세요.")
            try:
                with self.storage.blob_path(source.sha256).open("rb") as stream:
                    body = stream.read(CHECKSUM_SOURCE_LIMIT + 1)
            except OSError as exc:
                raise LmaError("file_error", "외부 해시 근거의 원문을 읽을 수 없습니다.") from exc
            pattern = rb"(?<![a-f0-9])" + reference.sha256.encode() + rb"(?![a-f0-9])"
            if (hashlib.sha256(body).hexdigest(), len(body)) != (
                source.sha256,
                source.size,
            ) or not re.search(pattern, body, flags=re.IGNORECASE):
                raise LmaError(
                    "checksum_basis_required",
                    "보관한 원문에서 지정한 SHA-256을 확인할 수 없습니다.",
                )
            return (
                True,
                "hash_verified" if digest == reference.sha256 else "invalid",
                digest,
                linked.id,
            )
        probe = any(
            ev.kind == "media_probe"
            and ev.artifact_id == artifact.id
            and ev.locator.get("sha256") == digest
            for _, ev in evidence
        )
        return True, "valid_container" if probe else "not_checked", digest, None

    def _eligible_full_file(self, case: Case, artifact: Artifact) -> bool:
        if case.media_type not in {"video", "audio", "image"}:
            return case.media_type != "website"
        try:
            with self.storage.blob_path(artifact.sha256).open("rb") as stream:
                kind = payload_kind(stream.read(512), artifact.mime)
        except OSError:
            return False
        if case.media_type == "image":
            return kind == "image_payload"
        return kind == "media_candidate" and artifact.mime.startswith(case.media_type + "/")

    @staticmethod
    def _availability(case: Case, artifact: Artifact | None, evidence) -> str:
        if artifact:
            state = artifact.metadata.get("availability")
            if state in {"metadata_only", "blocked", "thumbnail_only"}:
                return state
            if state == "partial_payload":
                return "partial_media"
            if state == "image_payload" and case.media_type in {"video", "audio", "game"}:
                return "thumbnail_only"
            return "unknown"
        if any(ev.kind in METADATA_KINDS for _, ev in evidence):
            return "metadata_only"
        if any(
            ev.kind == "web_fetch_failure" and ev.locator.get("status") == "blocked"
            for _, ev in evidence
        ):
            return "blocked"
        return "unknown" if evidence else "not_searched"
