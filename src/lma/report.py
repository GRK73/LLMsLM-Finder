import hashlib
import json
import os
import re
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Literal

from pydantic import Field

from lma.errors import LmaError, missing
from lma.models import Artifact, Case, Id, Model, ToolResult
from lma.storage import Storage, new_id, now

BUNDLE_CORE = frozenset({"manifest.json", "evidence.jsonl", "queries.jsonl", "report.md"})
BUNDLE_FILES = 100
BUNDLE_BYTES = 1024**3


class ReportArgs(Model):
    format: Literal["markdown", "json", "bundle"] = "markdown"
    include_artifacts: list[Id] = Field(default_factory=list, max_length=BUNDLE_FILES)


class BundleArgs(Model):
    bundle_id: str = Field(pattern=r"^bundle_[a-f0-9]{32}$")


def _escape(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>])", r"\\\1", " ".join(value.split()))


def _json(data, *, indent: int | None = None) -> str:
    return json.dumps(data, ensure_ascii=False, indent=indent, allow_nan=False)


def _markdown(report: dict) -> str:
    case = report["case"]
    lines = [
        "# 로스트미디어 조사 기록",
        "",
        f"- 사건 ID `{case['id']}`",
        f"- 조사 목표 {_escape(case['objective'])}",
        f"- 기록 생성 {report['generated_at']}",
        "",
        "## 후보 판정",
        "",
    ]
    for candidate in report["candidates"]:
        verification = candidate.get("verification") or {}
        lines.append(
            f"- `{candidate['id']}` · {_escape(candidate['label'])} · "
            f"식별 `{candidate['identity_status']}` · 확보 `{candidate['availability_status']}` · "
            f"무결성 `{candidate['integrity_status']}`"
        )
        if candidate.get("edition"):
            lines.append(f"  - 판본 {_escape(candidate['edition'])}")
        for key, label in (("rationale", "식별 검토"), ("full_media_basis", "전체 매체 근거")):
            if verification.get(key):
                lines.append(f"  - {label} {_escape(verification[key])}")
        if verification.get("checksum_evidence_id"):
            lines.append(f"  - 외부 체크섬 근거 `{verification['checksum_evidence_id']}`")
        for link in candidate["links"]:
            lines.append(
                f"  - `{link['polarity']}` `{link['evidence_id']}` · {_escape(link['rationale'])}"
            )
    if not report["candidates"]:
        lines.append("- 등록된 후보 없음")
    lines.extend(["", "## 검색과 실행", ""])
    for entry in report["queries"]:
        lines.append(
            f"- `{entry['provider']}` · `{entry['state']}` · {_escape(entry['query'])} · "
            f"결과 {entry['result_count']}건 · {entry['searched_at']}"
        )
    for run in report["runs"]:
        lines.append(f"- 실행 `{run['id']}` · `{run['state']}` · {run['created_at']}")
    for task in report["tasks"]:
        detail = f" · `{task['error']['code']}`" if task["error"] else ""
        lines.append(f"- `{task['tool']}` · `{task['state']}` · `{task['id']}`{detail}")
    if not (report["queries"] or report["runs"]):
        lines.append("- 등록된 검색이나 실행 없음")
    lines.extend(["", "## 출처와 증거", ""])
    for ev in report["evidence"]:
        source = f" · {_escape(ev['source_url'])}" if ev["source_url"] else ""
        lines.append(
            f"- `{ev['id']}` · `{ev['kind']}` · {_escape(ev['observation'])} · "
            f"{ev['retrieved_at']}{source}"
        )
        if ev["locator"].get("capture_timestamp"):
            lines.append(f"  - 캡처 시점 `{ev['locator']['capture_timestamp']}`")
        if ev["artifact_id"]:
            lines.append(f"  - 근거 파일 `{ev['artifact_id']}`")
    lines.extend(["", "## 보관 파일", ""])
    for art in report["artifacts"]:
        availability = art["metadata"].get("availability", "unknown")
        lines.append(
            f"- `{art['id']}` · {_escape(art['filename'])} · `{availability}` · "
            f"{art['size']} bytes · SHA-256 `{art['sha256']}`"
        )
    lines.append("")
    return "\n".join(lines)


def _write_text(path: Path, content: str) -> None:
    path.write_bytes(content.encode("utf-8"))


def _digest_copy(
    source: Path,
    destination: Path | None = None,
    *,
    limit: int = BUNDLE_BYTES,
) -> tuple[str, int]:
    with source.open("rb") as stream:
        if destination is None:
            result = hashlib.file_digest(stream, "sha256").hexdigest()
            return result, stream.tell()
        digest = hashlib.sha256()
        size = 0
        with destination.open("xb") as target:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise LmaError("file_integrity", "보관 파일이 기록한 크기를 초과했습니다.")
                digest.update(chunk)
                target.write(chunk)
        return digest.hexdigest(), size


class Reports:
    def __init__(self, storage: Storage):
        self.storage = storage

    def _snapshot(self, case: Case) -> dict:
        def read_json(conn, sql):
            return [json.loads(row[0]) for row in conn.execute(sql, (case.id,))]

        with self.storage.connect() as conn:
            conn.execute("BEGIN")
            evidence = read_json(
                conn, "SELECT data_json FROM evidence WHERE case_id = ? ORDER BY seq"
            )
            artifacts = read_json(
                conn, "SELECT data_json FROM artifacts WHERE case_id = ? ORDER BY created_at, id"
            )
            candidates = read_json(
                conn, "SELECT data_json FROM candidates WHERE case_id = ? ORDER BY rowid"
            )
            links = {}
            for row in conn.execute(
                "SELECT * FROM candidate_evidence WHERE case_id = ? ORDER BY rowid", (case.id,)
            ):
                links.setdefault(row["candidate_id"], []).append(dict(row))
            for candidate in candidates:
                candidate["links"] = links.get(candidate["id"], [])
            runs = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM runs WHERE case_id = ? ORDER BY created_at, id", (case.id,)
                )
            ]
            queries = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM search_ledger WHERE case_id = ? ORDER BY searched_at, id",
                    (case.id,),
                )
            ]
            tasks = []
            for row in conn.execute(
                "SELECT id, run_id, parent_task_id, attempts, state, request_json, result_json "
                "FROM tasks WHERE case_id = ? ORDER BY ready_at, id",
                (case.id,),
            ):
                result = json.loads(row["result_json"]) if row["result_json"] else {}
                details = dict(row)
                details.pop("result_json")
                request = json.loads(details.pop("request_json"))
                tasks.append(
                    {
                        **details,
                        "tool": request["tool"],
                        "args": request["args"],
                        "status": result.get("status"),
                        "provider": result.get("provider"),
                        "error": result.get("error"),
                        "metrics": result.get("metrics", {}),
                    }
                )
        case_data = case.model_dump(mode="json")
        return {
            "schema_version": 1,
            "case": case_data,
            "generated_at": now().isoformat(),
            "program_version": version("lost-media-agent"),
            "case_config_sha256": hashlib.sha256(
                json.dumps(case_data, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest(),
            "run": runs[-1] if runs else None,
            "runs": runs,
            "tasks": tasks,
            "evidence": evidence,
            "artifacts": artifacts,
            "candidates": candidates,
            "queries": queries,
        }

    def render(self, case: Case, args: ReportArgs) -> ToolResult:
        if args.include_artifacts and args.format != "bundle":
            raise LmaError("invalid_input", "파일을 포함하려면 bundle 형식을 사용하세요.")
        report = self._snapshot(case)
        if args.format == "bundle":
            return self._bundle(case, args, report)
        report_id = new_id("report")
        suffix = "json" if args.format == "json" else "md"
        relative = Path("cases") / case.id / "reports" / f"{report_id}.{suffix}"
        target = self.storage.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent:
            raise LmaError(
                "export_scope", "사건 폴더 아래에만 보고서를 저장합니다.", status="blocked"
            )
        text = _json(report, indent=2) if suffix == "json" else _markdown(report)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(text.encode("utf-8"))
            os.replace(temporary, target)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
        return ToolResult(
            items=[
                {
                    "id": report_id,
                    "format": args.format,
                    "relative_path": relative.as_posix(),
                    "evidence_count": len(report["evidence"]),
                    "artifact_count": len(report["artifacts"]),
                }
            ]
        )

    def _bundle(self, case: Case, args: ReportArgs, report: dict) -> ToolResult:
        known = {record["id"]: Artifact.model_validate(record) for record in report["artifacts"]}
        requested = list(dict.fromkeys(args.include_artifacts))
        if any(artifact_id not in known for artifact_id in requested):
            raise missing("보존 패키지 파일")
        selected = [known[artifact_id] for artifact_id in requested]
        if sum(item.size for item in selected) > BUNDLE_BYTES:
            raise LmaError("size_limit", "패키지에 넣을 파일의 합이 1 GiB 제한을 초과했습니다.")
        bundle_id = new_id("bundle")
        relative = Path("cases") / case.id / "exports" / bundle_id
        target = self.storage.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent:
            raise LmaError(
                "export_scope", "사건 폴더 아래에만 패키지를 저장합니다.", status="blocked"
            )
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".pending-") as scratch:
            stage = Path(scratch) / "bundle"
            stage.mkdir()
            files = self._copy_artifacts(stage, selected)
            manifest = {
                key: value for key, value in report.items() if key not in {"evidence", "queries"}
            }
            manifest.update({"bundle_id": bundle_id, "files": files})
            _write_text(stage / "manifest.json", _json(manifest, indent=2) + "\n")
            _write_text(
                stage / "evidence.jsonl", "".join(_json(row) + "\n" for row in report["evidence"])
            )
            _write_text(
                stage / "queries.jsonl",
                "".join(_json(row) + "\n" for row in report["queries"] + report["tasks"]),
            )
            _write_text(stage / "report.md", _markdown(report))
            checksums = {path: _digest_copy(stage / path)[0] for path in BUNDLE_CORE}
            checksums.update({file["path"]: file["sha256"] for file in files})
            _write_text(
                stage / "SHA256SUMS",
                "".join(f"{digest}  {path}\n" for path, digest in sorted(checksums.items())),
            )
            os.replace(stage, target)
        return ToolResult(
            items=[
                {
                    "id": bundle_id,
                    "format": "bundle",
                    "relative_path": relative.as_posix(),
                    "included_artifacts": requested,
                    "evidence_count": len(report["evidence"]),
                }
            ],
            artifact_ids=requested,
        )

    def _copy_artifacts(self, stage: Path, selected: list[Artifact]) -> list[dict]:
        files = []
        if selected:
            (stage / "files").mkdir()
        for artifact in selected:
            name = f"files/{artifact.id}"
            try:
                actual = _digest_copy(
                    self.storage.blob_path(artifact.sha256),
                    stage / name,
                    limit=artifact.size,
                )
            except OSError as exc:
                raise LmaError("file_error", "보존 패키지에 넣을 원본을 읽을 수 없습니다.") from exc
            if actual != (artifact.sha256, artifact.size):
                raise LmaError(
                    "file_integrity", "패키지 파일이 보관 기록의 SHA-256 또는 크기와 다릅니다."
                )
            files.append(
                {
                    "artifact_id": artifact.id,
                    "original_filename": artifact.filename,
                    "path": name,
                    "sha256": artifact.sha256,
                    "size": artifact.size,
                    "rights": artifact.metadata.get("rights", "unknown"),
                }
            )
        return files

    def verify_bundle(self, case: Case, args: BundleArgs) -> ToolResult:
        bundle = self.storage.root / "cases" / case.id / "exports" / args.bundle_id
        if not bundle.is_dir() or bundle.resolve() != bundle:
            raise missing("보존 패키지")
        try:
            verified = self._verify(bundle, case.id, args.bundle_id)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LmaError(
                "bundle_invalid", "보존 패키지의 파일 목록 또는 체크섬이 일치하지 않습니다."
            ) from exc
        return ToolResult(
            items=[
                {
                    "id": args.bundle_id,
                    "verified": True,
                    "files_checked": verified,
                }
            ]
        )

    @staticmethod
    def _verify(bundle: Path, case_id: str, bundle_id: str) -> int:
        checksums = {}
        sums = bundle / "SHA256SUMS"
        if sums.is_symlink() or sums.stat().st_size > 32768:
            raise ValueError("Invalid checksum file")
        for line in sums.read_text(encoding="utf-8").splitlines():
            digest, separator, name = line.partition("  ")
            if (
                not separator
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or name in checksums
                or (
                    name not in BUNDLE_CORE
                    and not re.fullmatch(r"files/art_[a-zA-Z0-9_-]{1,64}", name)
                )
            ):
                raise ValueError("Invalid checksum entry")
            checksums[name] = digest
        if not BUNDLE_CORE <= checksums.keys() or len(checksums) > len(BUNDLE_CORE) + BUNDLE_FILES:
            raise ValueError("Invalid required entries")
        for name, expected in checksums.items():
            target = bundle / name
            if (
                target.resolve() != target
                or not target.is_file()
                or _digest_copy(target)[0] != expected
            ):
                raise ValueError("Checksum mismatch")
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        if manifest["case"]["id"] != case_id or manifest["bundle_id"] != bundle_id:
            raise ValueError("Invalid bundle identity")
        files = manifest["files"]
        embedded = {record["path"] for record in files}
        if len(embedded) != len(files) or embedded != checksums.keys() - BUNDLE_CORE:
            raise ValueError("Invalid manifest file list")
        for item in files:
            path = item["path"]
            if (
                path != f"files/{item['artifact_id']}"
                or item["sha256"] != checksums[path]
                or (bundle / path).stat().st_size != item["size"]
            ):
                raise ValueError("Invalid recorded file")
        expected_names = set(BUNDLE_CORE) | {"SHA256SUMS"}
        if embedded:
            expected_names.add("files")
            if {f"files/{path.name}" for path in (bundle / "files").iterdir()} != embedded:
                raise ValueError("Unexpected bundled file")
        if {path.name for path in bundle.iterdir()} != expected_names:
            raise ValueError("Unexpected bundle entry")
        return len(checksums)
