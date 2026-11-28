import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from lma.errors import LmaError
from lma.models import ToolResult
from lma.service import Service
from lma.skill_package import install as install_skill
from lma.skill_package import pack as pack_skill


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lma")
    parser.add_argument("--version", action="version", version=version("lost-media-agent"))
    parser.add_argument("--workspace", type=Path, help="사건 저장소 경로")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(subparsers, name: str) -> argparse.ArgumentParser:
        result = subparsers.add_parser(name)
        result.add_argument("--json", action="store_true", help="한 줄 JSON 출력")
        return result

    command(commands, "doctor")
    case = commands.add_parser("case").add_subparsers(dest="action", required=True)
    command(case, "list")
    create = command(case, "create")
    create.add_argument("--objective", required=True)
    create.add_argument("--media-type", default="unknown")
    create.add_argument("--locale", default="ko-KR")
    create.add_argument("--offline", action="store_true")
    create.add_argument("--allow-archive-download", action="store_true")
    add_file = command(case, "add-file")
    add_file.add_argument("case_id")
    add_file.add_argument("path", type=Path)
    add_clue = command(case, "add-clue")
    add_clue.add_argument("case_id")
    add_clue.add_argument("--type", required=True)
    add_clue.add_argument("--value", required=True)
    add_clue.add_argument("--provenance", default="recollection")
    command(commands, "status").add_argument("case_id")
    export = command(commands, "export")
    export.add_argument("case_id")
    export.add_argument("--format", choices=["markdown", "json", "bundle"], default="markdown")
    export.add_argument("--include-artifact", action="append", default=[], metavar="ARTIFACT_ID")
    investigate = command(commands, "investigate")
    investigate.add_argument("case_id")
    investigate.add_argument(
        "--mode", choices=["deterministic", "offline"], default="deterministic"
    )
    for action in ("pause", "resume", "cancel", "step"):
        control = command(commands, action)
        control.add_argument("case_id")
        control.add_argument("--run-id")

    tool = commands.add_parser("tool").add_subparsers(dest="action", required=True)
    call = command(tool, "call")
    call.add_argument("tool")
    call.add_argument("--case", dest="case_id")
    tool_args = call.add_mutually_exclusive_group()
    tool_args.add_argument("--args", default="{}")
    tool_args.add_argument("--args-file", type=Path, help="UTF-8 JSON 객체를 담은 파일")
    call.add_argument("--dry-run", action="store_true")
    call.add_argument("--run-id", help="등록한 실행에서 후속 처리할 작업으로 추가")
    call.add_argument("--idempotency-key")
    docs = tool.add_parser("docs")
    docs.add_argument("--output", type=Path)
    skill = commands.add_parser("skill").add_subparsers(dest="action", required=True)
    pack = command(skill, "pack")
    pack.add_argument("source", type=Path)
    pack.add_argument("archive", type=Path)
    install = command(skill, "install")
    install.add_argument("archive", type=Path)
    install.add_argument("--skills-root", type=Path)
    mcp = commands.add_parser("mcp")
    mcp.add_argument("--transport", choices=["stdio"], default="stdio")
    api = commands.add_parser("api")
    api.add_argument("--port", type=int, default=8765)
    return parser


def call(service: Service, tool: str, case_id: str | None = None, **args) -> ToolResult:
    return service.call({"tool": tool, "case_id": case_id, "args": args})


def run_for(service: Service, case_id: str, run_id: str | None):
    if run_id:
        return service.queue.get_run(run_id, case_id)
    run = service.queue.latest(service.storage.get_case(case_id))
    if run is None:
        raise LmaError("not_found", "조사 실행을 먼저 생성하세요.")
    return run


def execute(service: Service, args: argparse.Namespace) -> ToolResult:
    if args.command == "doctor":
        return call(service, "system.doctor")
    if args.command == "status":
        return call(service, "case.status", args.case_id)
    if args.command == "export":
        return call(
            service,
            "report.export",
            args.case_id,
            format=args.format,
            include_artifacts=args.include_artifact,
        )
    if args.command == "case":
        if args.action == "list":
            return call(service, "case.list")
        if args.action == "create":
            return call(
                service,
                "case.create",
                objective=args.objective,
                media_type=args.media_type,
                locale=args.locale,
                scope={
                    "allow_network": not args.offline,
                    "allow_archive_download": args.allow_archive_download,
                },
            )
        if args.action == "add-file":
            return service.ingest_cli(args.case_id, args.path)
        return call(
            service,
            "case.add_clue",
            args.case_id,
            type=args.type,
            value=args.value,
            provenance=args.provenance,
        )
    if args.command == "tool":
        try:
            raw = args.args
            if args.args_file:
                with args.args_file.open("rb") as stream:
                    content = stream.read(1024 * 1024 + 1)
                if len(content) > 1024 * 1024:
                    raise LmaError("size_limit", "도구 인자 파일이 1 MiB를 초과했습니다.")
                raw = content.decode("utf-8-sig")
            values = json.loads(raw)
        except (ValueError, OSError, RecursionError) as exc:
            raise LmaError("invalid_input", "도구 인자를 UTF-8 JSON 객체로 전달하세요.") from exc
        request = {
            "tool": args.tool,
            "case_id": args.case_id,
            "args": values,
            "dry_run": args.dry_run,
            "idempotency_key": args.idempotency_key,
        }
        if args.run_id:
            return call(service, "case.enqueue", args.case_id, run_id=args.run_id, request=request)
        return service.call(request)
    if args.command == "investigate":
        result = call(service, "case.run", args.case_id, mode=args.mode)
        if result.status != "ok":
            return result
        run_id = str(result.items[0]["id"])
        tasks = []
        while (step := call(service, "case.step", args.case_id, run_id=run_id)).status == "ok":
            tasks.extend(step.items)
        if step.status != "empty":
            return step
        return ToolResult(items=[{"run": step.items[0], "processed": len(tasks)}])
    run = run_for(service, args.case_id, args.run_id)
    return call(service, f"case.{args.command}", args.case_id, run_id=run.id)


def tool_docs(service: Service) -> str:
    lines = [
        "# LostMediaAgent tool reference",
        "",
        "Generated by `lma tool docs`. Run `lma doctor --json` to see available integrations.",
        "",
        "| Tool | Case ID | Arguments | Purpose |",
        "| --- | --- | --- | --- |",
    ]
    for name, operation in sorted(service.operations.items()):
        schema = operation.args.model_json_schema()
        required = set(schema.get("required", []))
        fields = ", ".join(
            f"`{field}`" + (" (required)" if field in required else "")
            for field in schema["properties"]
        )
        lines.append(
            f"| `{name}` | {'—' if operation.global_tool else 'Required'} | "
            f"{fields or '—'} | {operation.description} |"
        )
    lines.extend(
        [
            "",
            "Call a tool with `lma tool call <name> --case <id> --args '<JSON object>' --json`.",
            "Use `--args-file <path>` for UTF-8 JSON without shell quoting.",
            "MCP names use the `lma_` prefix and underscores. The server lists typed input and output schemas.",
            "Use `case.enqueue` for deduplicated tasks and `case.step` to execute pending tasks.",
            "Use `lma case add-file` for a user-specified local path.",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "skill":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            target = (
                pack_skill(args.source, args.archive)
                if args.action == "pack"
                else install_skill(args.archive, args.skills_root)
            )
            result = ToolResult(items=[{"path": str(target)}])
        except LmaError as exc:
            result = exc.result
        print(result.model_dump_json(indent=None if args.json else 2))
        return 0 if result.status == "ok" else 2
    service = Service.from_env(args.workspace)
    if args.command == "mcp":
        from lma.mcp_server import serve_mcp

        asyncio.run(serve_mcp(service))
        return 0
    if args.command == "api":
        import uvicorn

        from lma.api import create_app

        token = os.getenv("LMA_API_TOKEN")
        if not token:
            parser.error("LMA_API_TOKEN을 설정하세요.")
        uvicorn.run(
            create_app(service, token), host="127.0.0.1", port=args.port, proxy_headers=False
        )
        return 0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.command == "tool" and args.action == "docs":
        docs = tool_docs(service)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(docs, encoding="utf-8")
        else:
            print(docs, end="")
        return 0
    try:
        result = execute(service, args)
    except LmaError as exc:
        result = exc.result
    print(result.model_dump_json(indent=None if args.json else 2))
    if result.error and result.error.code in {"invalid_input", "not_found"}:
        return 2
    return {"blocked": 3, "unavailable": 3, "approval_required": 4, "error": 5}.get(
        result.status, 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
