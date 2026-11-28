import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from lma.api import create_app
from lma.models import ToolRequest
from lma.service import Service


def cli(root, *args):
    process = subprocess.run(
        [sys.executable, "-m", "lma.cli", "--workspace", str(root), *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=20,
    )
    return json.loads(process.stdout)


def request(service, tool, case_id=None, **args):
    return service.call({"tool": tool, "case_id": case_id, "args": args})


def case_id(service, **kwargs):
    return request(service, "case.create", objective="오래된 게임", **kwargs).items[0]["id"]


def test_cli_rest_and_mcp_see_same_artifact(tmp_path):
    root = tmp_path / "workspace"
    source = tmp_path / "광고.png"
    source.write_bytes(b"fixture")
    case = cli(root, "case", "create", "--objective", "광고 찾기", "--media-type", "image")
    cid = case["items"][0]["id"]
    artifact = cli(root, "case", "add-file", cid, str(source))
    aid = artifact["artifact_ids"][0]
    params = {"artifact_id": aid}
    expected = cli(
        root, "tool", "call", "files.inspect", "--case", cid, "--args", json.dumps(params)
    )
    assert expected["items"][0]["computed_sha256"] == hashlib.sha256(b"fixture").hexdigest()
    assert expected["items"][0]["storage_intact"]

    async def verify_rest():
        transport = httpx.ASGITransport(app=create_app(Service(root), "test-token"))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            headers = {"Authorization": "Bearer test-token"}
            body = {"tool": "files.inspect", "case_id": cid, "args": params}
            response = await client.post("/v1/tools/call", headers=headers, json=body)
            assert response.json() == expected
            assert (await client.post("/v1/tools/call", json=body)).status_code == 401
            response = await client.post(
                "/v1/tools/call", headers={**headers, "Origin": "https://other.example"}, json=body
            )
            assert response.status_code == 403
            response = await client.post(
                "/v1/tools/call", headers=headers, json={**body, "extra": 1}
            )
            assert response.status_code == 422

    async def verify_stdio():
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "lma.cli", "--workspace", str(root), "mcp"]
        )
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = {entry.name: entry for entry in (await session.list_tools()).tools}
            described = tools["lma_files_inspect"]
            assert described.annotations.readOnlyHint is True
            assert described.outputSchema["properties"]["status"]
            result = await session.call_tool(described.name, {"case_id": cid, "args": params})
            assert not result.isError
            assert result.structuredContent == expected
            error = await session.call_tool(
                described.name,
                {
                    "case_id": cid,
                    "args": {"artifact_id": "art_missing"},
                },
            )
            assert error.isError
            assert error.structuredContent["error"]["code"] == "not_found"

    asyncio.run(verify_rest())
    asyncio.run(verify_stdio())


def test_atomic_cas_and_case_boundaries(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    source = inbox / "source.bin"
    source.write_bytes(b"shared fixture")
    service = Service(tmp_path / "workspace", import_dir=inbox)
    cases = [case_id(service), case_id(service)]
    with ThreadPoolExecutor(max_workers=2) as worker:
        results = list(worker.map(lambda cid: service.ingest_cli(cid, source), cases))
    [first, second] = [entry.items[0] for entry in results]
    assert first["sha256"] == second["sha256"]
    assert first["id"] != second["id"]
    assert len(list(service.storage.root.glob("blobs/sha256/*/*"))) == 1
    assert (
        request(service, "files.inspect", cases[0], artifact_id=second["id"]).error.code
        == "not_found"
    )
    assert (
        request(service, "files.ingest", cases[0], filename="../source.bin").error.code
        == "invalid_input"
    )
    blocked = request(service, "files.ingest", cases[0], filename=str(source))
    assert blocked.error.code == "invalid_input"
    assert request(service, "files.ingest", cases[0], filename=source.name).status == "ok"
    limited_case = case_id(service, budget={"max_input_bytes": 1})
    assert (
        request(service, "files.ingest", limited_case, filename=source.name).error.code
        == "size_limit"
    )
    assert list(service.storage.staging.iterdir()) == []
    page = request(service, "evidence.list", cases[0], limit=1)
    assert len(page.items) == 1 and page.next_cursor
    assert len(request(service, "evidence.list", cases[0], cursor=page.next_cursor).items) == 1


def test_lease_recovery_after_worker_is_killed(tmp_path):
    root = tmp_path / "workspace"
    service = Service(root)
    cid = case_id(service)
    source = tmp_path / "sample.txt"
    source.write_text("media fixture", encoding="utf-8")
    aid = service.ingest_cli(cid, source).artifact_ids[0]
    run = request(service, "case.run", cid).items[0]["id"]
    script = """
import sys, time
from pathlib import Path
from lma.service import Service
service = Service(Path(sys.argv[1]))
service.queue.lease_seconds = 0.3
case = service.storage.get_case(sys.argv[2])
run = service.queue.get_run(sys.argv[3], case.id)
claim = service.queue.claim(case, run)
print(claim.task.id, flush=True)
time.sleep(20)
"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with subprocess.Popen(
        [sys.executable, "-c", script, str(root), cid, run],
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    ) as worker:
        try:
            task_id = worker.stdout.readline().strip()
            assert task_id.startswith("task_")
        finally:
            worker.kill()
            worker.wait(timeout=5)
    deadline = time.monotonic() + 5
    while (next_task := request(service, "case.step", cid, run_id=run)).status == "empty":
        if time.monotonic() >= deadline:
            pytest.fail("expired lease could not be claimed")
        time.sleep(0.05)
    assert next_task.items[0]["id"] == task_id
    assert next_task.items[0]["attempts"] == 2
    assert next_task.items[0]["result"]["artifact_ids"] == [aid]
    assert request(service, "case.status", cid).items[0]["run"]["tasks"] == {"succeeded": 1}


def test_queue_deduplication_controls_and_budget(tmp_path):
    service = Service(tmp_path)
    cid = case_id(service, budget={"max_tasks": 1})
    run = request(service, "case.run", cid).items[0]["id"]

    def enqueue(aid, key):
        tool_request = ToolRequest(
            tool="files.inspect", args={"artifact_id": aid}, idempotency_key=key
        )
        return request(service, "case.enqueue", cid, run_id=run, request=tool_request.model_dump())

    first = enqueue("art_example", "one")
    assert first.status == "queued"
    assert enqueue("art_example", "one").task_id == first.task_id
    assert enqueue("art_example", "alias").task_id == first.task_id
    assert enqueue("art_other", "alias").error.code == "idempotency_conflict"
    assert enqueue("art_other", "one").error.code == "idempotency_conflict"
    assert enqueue("art_other", "two").error.code == "budget_exhausted"
    request(service, "case.pause", cid, run_id=run)
    assert request(service, "case.step", cid, run_id=run).status == "empty"
    assert request(service, "case.resume", cid, run_id=run).items[0]["state"] == "active"
    assert request(service, "case.cancel", cid, run_id=run).items[0]["state"] == "cancelled"
    assert (
        request(service, "case.task", cid, task_id=first.task_id).items[0]["state"] == "cancelled"
    )


def test_dry_run_does_not_create_a_case(tmp_path):
    service = Service(tmp_path)
    result = service.call(
        {
            "tool": "case.create",
            "args": {"objective": "example"},
            "dry_run": True,
        }
    )
    assert result.items[0]["dry_run"]
    assert service.storage.list_cases() == []
    assert (
        request(service, "case.create", objective="example", unknown=True).error.code
        == "invalid_input"
    )
