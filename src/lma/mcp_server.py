from anyio import to_thread
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from lma.models import ToolResult
from lma.service import Service


def build_server(service: Service) -> Server:
    server = Server("lost-media-agent")
    operations = {
        "lma_" + name.replace(".", "_"): (name, operation)
        for name, operation in service.operations.items()
    }

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=public_name,
                title=name,
                description=operation.description,
                inputSchema=operation.argument_schema(),
                outputSchema=ToolResult.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=operation.read_only,
                    destructiveHint=False,
                    idempotentHint=operation.read_only,
                    openWorldHint=operation.network or name == "case.step",
                ),
            )
            for public_name, (name, operation) in operations.items()
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        internal_name, _ = operations[name]
        result = await to_thread.run_sync(service.call, {**arguments, "tool": internal_name})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.model_dump_json())],
            structuredContent=result.model_dump(mode="json"),
            isError=result.status in {"error", "blocked", "unavailable", "approval_required"},
        )

    return server


async def serve_mcp(service: Service) -> None:
    server = build_server(service)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
