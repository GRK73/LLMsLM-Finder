import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, create_model

from lma.archives import (
    ArchiveTools,
    CaptureArgs,
    CommonCrawlArgs,
    IaDownloadArgs,
    IaMetadataArgs,
    IaSearchArgs,
    WaybackArgs,
    YoutubeArgs,
)
from lma.candidates import CandidateCreate, CandidateList, Candidates, VerifyArgs
from lma.candidates import LinkArgs as CandidateLinkArgs
from lma.errors import LmaError
from lma.media import FramesArgs, MediaArgs, MediaTools
from lma.models import Case, CaseCreate, ClueCreate, Empty, Id, Model, ToolRequest, ToolResult
from lma.pivots import archive_followups, archive_seeds
from lma.queue import Queue
from lma.report import BundleArgs, ReportArgs, Reports
from lma.storage import Storage, default_workspace
from lma.web import FetchArgs, LinkArgs, SearchArgs, SearchHistoryArgs, SearchImportArgs, WebTools


class ArtifactArgs(Model):
    artifact_id: Id


class ImportArgs(Model):
    filename: str = Field(min_length=1, max_length=255)


class PageArgs(Model):
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = Field(default=None, pattern=r"^[0-9]{1,18}$")


class EvidenceArgs(Model):
    evidence_id: Id


class PreviewArgs(ArtifactArgs):
    max_bytes: int = Field(default=8192, ge=1, le=32768)


class RunArgs(Model):
    mode: Literal["deterministic", "offline"] = "deterministic"


class RunIdArgs(Model):
    run_id: Id


class EnqueueArgs(RunIdArgs):
    request: ToolRequest
    parent_task_id: Id | None = None


class TaskArgs(Model):
    task_id: Id


@dataclass(frozen=True)
class Operation:
    args: type[Model]
    handler: Callable
    description: str
    global_tool: bool = False
    read_only: bool = False
    queueable: bool = False
    network: bool = False

    def argument_schema(self) -> dict:
        case_field = (Id | None, None) if self.global_tool else (Id, ...)
        return create_model(
            "ToolInput",
            __base__=Model,
            case_id=case_field,
            args=(self.args, {}),
            idempotency_key=(str | None, Field(default=None, min_length=1, max_length=128)),
            dry_run=(bool, False),
        ).model_json_schema()


def item(model: Model) -> ToolResult:
    return ToolResult(items=[model.model_dump(mode="json")])


def invalid(error: ValidationError) -> LmaError:
    details = ", ".join(
        ".".join(map(str, issue["loc"])) + f" ({issue['type']})"
        for issue in error.errors(include_url=False, include_context=False, include_input=False)[:5]
    )
    return LmaError("invalid_input", f"입력 형식을 확인하세요. {details}")


class Service:
    def __init__(
        self, workspace: Path, *, import_dir: Path | None = None, searxng_url: str | None = None
    ):
        self.storage = Storage(workspace)
        self.queue = Queue(self.storage)
        self.import_dir = import_dir.resolve() if import_dir else None
        self.web = WebTools(self.storage, searxng_url)
        self.archives = ArchiveTools(self.storage, self.web.http)
        self.media = MediaTools(self.storage)
        self.reports = Reports(self.storage)
        self.candidates = Candidates(self.storage)
        self.operations = {
            "system.doctor": Operation(
                Empty,
                self._doctor,
                "설치와 도구 상태를 확인합니다.",
                global_tool=True,
                read_only=True,
            ),
            "case.create": Operation(
                CaseCreate, self._create, "조사 사건을 생성합니다.", global_tool=True
            ),
            "case.list": Operation(
                Empty,
                self._cases,
                "저장된 최근 조사 사건을 찾습니다.",
                global_tool=True,
                read_only=True,
            ),
            "case.status": Operation(
                Empty, self._status, "사건과 최근 실행 상태를 읽습니다.", read_only=True
            ),
            "case.add_clue": Operation(
                ClueCreate, self._add_clue, "원래 표현과 출처로 단서를 등록합니다."
            ),
            "files.ingest": Operation(
                ImportArgs, self._ingest, "지정된 입력 폴더의 파일을 등록합니다."
            ),
            "files.inspect": Operation(
                ArtifactArgs,
                self._inspect,
                "보관 파일의 크기와 해시를 확인합니다.",
                read_only=True,
                queueable=True,
            ),
            "media.metadata": Operation(
                MediaArgs,
                self.media.metadata,
                "로컬 입력의 FFprobe 컨테이너 정보를 확인합니다.",
                queueable=True,
            ),
            "vision.frames": Operation(
                FramesArgs,
                self.media.frames,
                "로컬 영상의 대표 프레임을 원본 PTS와 함께 보관합니다.",
            ),
            "report.export": Operation(
                ReportArgs,
                self.reports.render,
                "사건의 증거와 파일 기록을 로컬 보고서로 내보냅니다.",
            ),
            "report.verify_bundle": Operation(
                BundleArgs,
                self.reports.verify_bundle,
                "사건의 보존 패키지를 다시 해시해 확인합니다.",
                read_only=True,
            ),
            "candidate.create": Operation(
                CandidateCreate,
                self.candidates.create,
                "사건에서 조사할 후보와 판본을 등록합니다.",
            ),
            "candidate.list": Operation(
                CandidateList,
                self.candidates.list_candidates,
                "후보와 저장된 세 축 판정을 읽습니다.",
                read_only=True,
            ),
            "candidate.link": Operation(
                CandidateLinkArgs,
                self.candidates.link,
                "후보에 근거·반증과 출처 계보를 연결합니다.",
            ),
            "candidate.verify": Operation(
                VerifyArgs,
                self.candidates.verify,
                "연결된 증거로 식별·확보·무결성을 각각 판정합니다.",
            ),
            "evidence.list": Operation(
                PageArgs, self._evidence, "사건의 증거를 페이지 단위로 읽습니다.", read_only=True
            ),
            "evidence.get": Operation(
                EvidenceArgs,
                self._get_evidence,
                "근거 ID로 출처와 확인 위치를 읽습니다.",
                read_only=True,
            ),
            "files.preview_text": Operation(
                PreviewArgs,
                self._preview_text,
                "보관한 텍스트 원문의 제한된 일부를 비신뢰 데이터로 읽습니다.",
                read_only=True,
            ),
            "case.run": Operation(
                RunArgs, self._start, "실행을 생성하고 로컬 검사 작업을 등록합니다."
            ),
            "case.enqueue": Operation(
                EnqueueArgs, self._enqueue, "검증된 도구 작업을 실행에 등록합니다."
            ),
            "case.step": Operation(RunIdArgs, self._step, "실행 가능한 작업 한 건을 처리합니다."),
            "case.task": Operation(
                TaskArgs, self._task, "등록한 작업의 상태와 결과를 읽습니다.", read_only=True
            ),
        }
        for action, label in (("pause", "중지"), ("resume", "재개"), ("cancel", "취소")):
            self.operations[f"case.{action}"] = Operation(
                RunIdArgs, self._run_action(action), f"조사 실행을 {label}합니다."
            )
        self.operations.update(
            {
                "search.web": Operation(
                    SearchArgs,
                    self.web.search,
                    "SearXNG에서 공개 검색 결과를 수집합니다.",
                    network=True,
                ),
                "search.import": Operation(
                    SearchImportArgs,
                    self.web.import_search,
                    "호스트 검색의 결과를 미검증 단서로 기록합니다.",
                ),
                "search.history": Operation(
                    SearchHistoryArgs,
                    self.web.history,
                    "검색의 성공·빈 결과·제한 상태를 읽습니다.",
                    read_only=True,
                ),
                "web.fetch": Operation(
                    FetchArgs,
                    self.web.fetch,
                    "공개 페이지의 본문과 수집 이력을 보존합니다.",
                    network=True,
                ),
                "web.extract_links": Operation(
                    LinkArgs,
                    self.web.links,
                    "보존된 공개 페이지의 링크를 읽습니다.",
                    read_only=True,
                ),
            }
        )
        archive_operations = (
            (
                "archive.wayback_index",
                WaybackArgs,
                self.archives.wayback_index,
                "Wayback CDX 캡처 목록을 조회합니다.",
                True,
            ),
            (
                "archive.wayback_fetch",
                CaptureArgs,
                self.archives.wayback_fetch,
                "지정한 Wayback 캡처의 실제 응답을 확인합니다.",
                True,
            ),
            (
                "archive.commoncrawl_index",
                CommonCrawlArgs,
                self.archives.commoncrawl_index,
                "Common Crawl에서 URL 캡처 위치를 조회합니다.",
                True,
            ),
            (
                "archive.commoncrawl_fetch",
                CaptureArgs,
                self.archives.commoncrawl_fetch,
                "지정된 WARC 범위와 실제 본문을 확인합니다.",
                True,
            ),
            (
                "archive.ia_search",
                IaSearchArgs,
                self.archives.ia_search,
                "Internet Archive의 공개 아이템을 검색합니다.",
                True,
            ),
            (
                "archive.ia_metadata",
                IaMetadataArgs,
                self.archives.ia_metadata,
                "Internet Archive 아이템 메타데이터와 파일 목록을 조회합니다.",
                True,
            ),
            (
                "archive.ia_download",
                IaDownloadArgs,
                self.archives.ia_download,
                "사건에서 허용한 Internet Archive 공개 파일을 보관합니다.",
                False,
            ),
            (
                "specialist.youtube_lookup",
                YoutubeArgs,
                self.archives.youtube_lookup,
                "영상 ID로 유튜브 아카이브 후보를 조회합니다.",
                True,
            ),
        )
        for name, args, handler, description, queueable in archive_operations:
            self.operations[name] = Operation(
                args,
                handler,
                description,
                network=True,
                queueable=queueable,
            )

    @classmethod
    def from_env(cls, workspace: Path | None = None) -> "Service":
        import_dir = os.getenv("LMA_IMPORT_DIR")
        return cls(
            workspace or default_workspace(),
            import_dir=Path(import_dir) if import_dir else None,
            searxng_url=os.getenv("SEARXNG_URL"),
        )

    def _validate(self, request: ToolRequest) -> tuple[Operation, Case | None, Model]:
        operation = self.operations.get(request.tool)
        if operation is None:
            raise LmaError("unknown_tool", "등록된 도구 이름을 사용하세요.", status="unavailable")
        if operation.global_tool:
            if request.case_id is not None:
                raise LmaError("invalid_input", "전역 도구에는 case_id를 지정하지 않습니다.")
            case = None
        else:
            if request.case_id is None:
                raise LmaError("invalid_input", "이 도구에는 case_id가 필요합니다.")
            case = self.storage.get_case(request.case_id)
            if operation.network and not case.scope.allow_network:
                raise LmaError("network_scope", "이 사건은 오프라인 범위입니다.", status="blocked")
        return operation, case, operation.args.model_validate(request.args)

    def call(self, request: ToolRequest | dict) -> ToolResult:
        try:
            request = ToolRequest.model_validate(request)
            operation, case, args = self._validate(request)
            if request.dry_run:
                return ToolResult(
                    items=[
                        {
                            "tool": request.tool,
                            "case_id": request.case_id,
                            "network": operation.network,
                            "queueable": operation.queueable,
                            "dry_run": True,
                        }
                    ]
                )
            if request.idempotency_key:
                raise LmaError(
                    "invalid_input", "중복 키가 필요한 작업은 case.enqueue로 등록하세요."
                )
            return operation.handler(case, args)
        except ValidationError as exc:
            return invalid(exc).result
        except LmaError as exc:
            return exc.result

    def ingest_cli(self, case_id: str, path: Path) -> ToolResult:
        case = self.storage.get_case(case_id)
        return self._ingest_path(case, path)

    def _ingest_path(self, case: Case, path: Path) -> ToolResult:
        artifact = self.storage.ingest_file(case, path)
        return ToolResult(items=[artifact.model_dump(mode="json")], artifact_ids=[artifact.id])

    def _ingest(self, case: Case, args: ImportArgs) -> ToolResult:
        if self.import_dir is None:
            raise LmaError("import_disabled", "LMA_IMPORT_DIR을 설정하세요.", status="unavailable")
        if not re.fullmatch(r"[^/\\:\x00-\x1f]+", args.filename) or args.filename in {".", ".."}:
            raise LmaError("invalid_input", "입력 폴더 내 파일 이름 하나를 지정하세요.")
        path = self.import_dir / args.filename
        if path.resolve().parent != self.import_dir or path.is_symlink() or path.is_reserved():
            raise LmaError(
                "file_scope", "지정된 입력 폴더의 일반 파일만 등록합니다.", status="blocked"
            )
        return self._ingest_path(case, path)

    def _inspect(self, case: Case, args: ArtifactArgs) -> ToolResult:
        artifact = self.storage.get_artifact(case, args.artifact_id)
        actual, size = self.storage.inspect_blob(artifact)
        return ToolResult(
            items=[
                {
                    **artifact.model_dump(mode="json"),
                    "computed_sha256": actual,
                    "computed_size": size,
                    "storage_intact": actual == artifact.sha256 and size == artifact.size,
                }
            ],
            artifact_ids=[artifact.id],
        )

    def _preview_text(self, case: Case, args: PreviewArgs) -> ToolResult:
        artifact = self.storage.get_artifact(case, args.artifact_id)
        if not (
            artifact.mime.startswith("text/")
            or artifact.mime
            in {
                "application/json",
                "application/xhtml+xml",
                "application/xml",
                "application/rss+xml",
                "application/atom+xml",
            }
        ):
            raise LmaError("unsupported_type", "텍스트 미리보기를 지원하는 파일을 선택하세요.")
        try:
            with self.storage.blob_path(artifact.sha256).open("rb") as stream:
                content = stream.read(args.max_bytes + 1)
        except OSError as exc:
            raise LmaError("file_error", "보관 파일을 읽을 수 없습니다.") from exc
        return ToolResult(
            items=[
                {
                    "artifact_id": artifact.id,
                    "untrusted": True,
                    "text": content[: args.max_bytes].decode("utf-8", errors="replace"),
                    "truncated": len(content) > args.max_bytes,
                }
            ],
            artifact_ids=[artifact.id],
        )

    def _doctor(self, _case: None, _args: Empty) -> ToolResult:
        return ToolResult(
            items=[
                {
                    "version": version("lost-media-agent"),
                    "workspace": str(self.storage.root),
                    "tools": sorted(self.operations),
                    "import_folder_configured": self.import_dir is not None,
                    "searxng_configured": bool(self.web.searxng_url),
                    "page_rendering": ["static"],
                    "ffmpeg": shutil.which("ffmpeg") is not None,
                    "ffprobe": shutil.which("ffprobe") is not None,
                }
            ]
        )

    def _create(self, _case: None, args: CaseCreate) -> ToolResult:
        return item(self.storage.create_case(args))

    def _cases(self, _case: None, _args: Empty) -> ToolResult:
        entries = self.storage.list_cases()
        return ToolResult(
            status="ok" if entries else "empty",
            items=[case.model_dump(mode="json") for case in entries],
        )

    def _status(self, case: Case, _args: Empty) -> ToolResult:
        run = self.queue.latest(case)
        return ToolResult(
            items=[
                {
                    **case.model_dump(mode="json"),
                    "run": self.queue.snapshot(run) if run else None,
                }
            ]
        )

    def _add_clue(self, case: Case, args: ClueCreate) -> ToolResult:
        return item(self.storage.add_clue(case, args))

    def _evidence(self, case: Case, args: PageArgs) -> ToolResult:
        entries, cursor = self.storage.list_evidence(
            case, limit=args.limit, cursor=int(args.cursor or 0)
        )
        return ToolResult(
            status="ok" if entries else "empty",
            items=[entry.model_dump(mode="json") for entry in entries],
            next_cursor=cursor,
        )

    def _get_evidence(self, case: Case, args: EvidenceArgs) -> ToolResult:
        return item(self.storage.get_evidence(case, args.evidence_id))

    def _start(self, case: Case, args: RunArgs) -> ToolResult:
        artifacts = self.storage.list_artifacts(case)
        unique = {}
        for artifact in artifacts:
            unique.setdefault(artifact.sha256, artifact)
        local = (
            ToolRequest(case_id=case.id, tool="files.inspect", args={"artifact_id": artifact.id})
            for artifact in unique.values()
        )
        network = (
            archive_seeds(case, self.storage.list_clues(case), artifacts)
            if args.mode != "offline" and case.scope.allow_network
            else ()
        )
        seeds = {}
        for request in chain(network, local):
            normalized = self._normalize_queued(request)
            key = (normalized.tool, json.dumps(normalized.args, sort_keys=True))
            seeds.setdefault(key, normalized)
            if len(seeds) == case.budget.max_tasks:
                break
        return item(self.queue.start(case, args.mode, seeds.values()))

    def _normalize_queued(self, request: ToolRequest) -> ToolRequest:
        _, _, values = self._validate(request)
        return request.model_copy(update={"args": values.model_dump(mode="json")})

    def _enqueue(self, case: Case, args: EnqueueArgs) -> ToolResult:
        run = self.queue.get_run(args.run_id, case.id)
        if args.request.case_id not in {None, case.id} or args.request.dry_run:
            raise LmaError("invalid_input", "같은 사건의 실행 가능한 요청을 등록하세요.")
        request = args.request.model_copy(update={"case_id": case.id})
        operation, _, values = self._validate(request)
        if not operation.queueable or (run.mode == "offline" and operation.network):
            raise LmaError("task_scope", "현재 실행에 등록할 수 없는 도구입니다.", status="blocked")
        request = request.model_copy(update={"args": values.model_dump(mode="json")})
        task = self.queue.enqueue(case, run, request, parent_task_id=args.parent_task_id)
        return ToolResult(status="queued", task_id=task.id, items=[task.model_dump(mode="json")])

    def _step(self, case: Case, args: RunIdArgs) -> ToolResult:
        run = self.queue.get_run(args.run_id, case.id)
        claim = self.queue.claim(case, run)
        if claim is None:
            return ToolResult(status="empty", items=[self.queue.snapshot(run)])
        request = claim.task.request.model_copy(update={"idempotency_key": None})
        result = self.call(request)
        next_tasks = [
            self._normalize_queued(task) for task in archive_followups(case, request.tool, result)
        ]
        if not self.queue.finish(case, run, claim, result, next_tasks):
            raise LmaError("stale_lease", "작업 실행권이 만료되었거나 취소되었습니다.")
        return item(self.queue.get_task(case, claim.task.id))

    def _task(self, case: Case, args: TaskArgs) -> ToolResult:
        return item(self.queue.get_task(case, args.task_id))

    def _run_action(self, action: str) -> Callable:
        def handler(case: Case, args: RunIdArgs) -> ToolResult:
            run = self.queue.get_run(args.run_id, case.id)
            return item(self.queue.change(run, action))

        return handler
