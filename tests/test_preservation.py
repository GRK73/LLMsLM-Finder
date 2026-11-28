import hashlib
import json
from urllib.parse import urlsplit

import pytest

from lma.http import Response
from lma.service import Service

from .test_core import case_id, cli, request


def collect(service, monkeypatch, cid, sources):
    def get(url, _limit, *, before_request=None):
        if before_request:
            before_request(url)
        if urlsplit(url).path == "/robots.txt":
            return Response(url, 404, {}, b"")
        return Response(url, 200, {"content-type": "text/html"}, sources[url])

    monkeypatch.setattr(service.web.http, "get", get)
    records = [request(service, "web.fetch", cid, url=url) for url in sources]
    return [record.items[0]["evidence_id"] for record in records]


def link(service, cid, candidate_id, evidence_id, polarity="supports", **extra):
    return request(
        service,
        "candidate.link",
        cid,
        candidate_id=candidate_id,
        evidence_id=evidence_id,
        polarity=polarity,
        rationale="Observed source",
        **extra,
    )


def test_candidate_identity_requires_primary_evidence_and_keeps_conflicts(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)
    other = case_id(service)
    imported = request(
        service,
        "search.import",
        cid,
        query="demo",
        results=[{"title": "Unverified", "url": "https://search.example/"}],
    )
    lead = imported.items[0]["evidence_id"]
    initial = request(service, "candidate.create", cid, label="Demo")
    current = initial.items[0]["id"]
    link(service, cid, current, lead)
    assert (
        request(service, "candidate.verify", cid, candidate_id=current).items[0][
            "availability_status"
        ]
        == "unknown"
    )
    review = {
        "candidate_id": current,
        "identity_review": "confirmed",
        "rationale": "Matched stable ID",
    }
    assert request(
        service, "candidate.verify", cid, **review, identity_basis_ids=[lead]
    ).error.code == ("identity_basis_required")
    first, mirror, second = collect(
        service,
        monkeypatch,
        cid,
        {
            "https://publisher.example/edition": b"<html><title>Demo ID 123</title></html>",
            "https://mirror.example/edition": b"<html><title>Demo ID 123</title></html>",
            "https://community.example/edition": b"<html><title>Another sourced page</title></html>",
        },
    )
    assert link(service, other, current, first).error.code == "not_found"
    for ev in (first, mirror):
        assert link(service, cid, current, ev).status == "ok"
    verified = request(service, "candidate.verify", cid, candidate_id=current).items[0]
    assert verified["verification"]["independent_supporting_origins"] == 1
    assert verified["identity_status"] == "hypothesis"
    assert link(service, cid, current, second, same_origin_as=first).status == "ok"
    assert (
        request(service, "candidate.verify", cid, candidate_id=current).items[0]["identity_status"]
        == "hypothesis"
    )
    assert link(service, cid, current, second).status == "ok"
    assert (
        request(service, "candidate.verify", cid, candidate_id=current).items[0]["identity_status"]
        == "probable"
    )
    result = request(service, "candidate.verify", cid, **review, identity_basis_ids=[first]).items[
        0
    ]
    assert (
        result["identity_status"],
        result["availability_status"],
        result["integrity_status"],
    ) == (
        "confirmed",
        "metadata_only",
        "not_checked",
    )
    refreshed = request(service, "candidate.verify", cid, candidate_id=current).items[0]
    assert refreshed["identity_status"] == "confirmed"
    link(service, cid, current, second, "contradicts")
    assert request(
        service, "candidate.verify", cid, **review, identity_basis_ids=[first]
    ).error.code == ("unresolved_contradiction")
    export = request(service, "report.export", cid, format="json").items[0]
    report = json.loads((tmp_path / export["relative_path"]).read_text(encoding="utf-8"))
    assert report["candidates"][0]["links"][-1]["polarity"] == "contradicts"
    assert report["queries"][0]["query"] == "demo"


def test_external_sha256_requires_raw_reference_and_detects_tampering(tmp_path, monkeypatch):
    service = Service(tmp_path / "workspace")
    cid = case_id(service, media_type="file")
    fixture = tmp_path / "game.data"
    contents = b"fixture contents"
    fixture.write_bytes(contents)
    aid = service.ingest_cli(cid, fixture).artifact_ids[0]
    cid2 = case_id(service)
    assert (
        request(service, "candidate.create", cid2, label="Wrong case", artifact_id=aid).error.code
        == "not_found"
    )
    candidate = request(service, "candidate.create", cid, label="Demo", artifact_id=aid).items[0][
        "id"
    ]
    basic = request(service, "candidate.verify", cid, candidate_id=candidate).items[0]
    assert basic["integrity_status"] == "not_checked" and basic["verification"]["storage_intact"]
    expected = hashlib.sha256(contents).hexdigest()
    expected_other = hashlib.sha256(b"other release").hexdigest()
    first, second = collect(
        service,
        monkeypatch,
        cid,
        {
            "https://publisher.example/hash": f"<html>SHA-256 {expected}</html>".encode(),
            "https://publisher.example/other-hash": f"<html>SHA-256 {expected_other}</html>".encode(),
        },
    )
    assert link(service, cid, candidate, first).status == "ok"
    assert link(service, cid, candidate, second).status == "ok"
    args = {"candidate_id": candidate, "checksum": {"evidence_id": first, "sha256": expected}}
    assert (
        request(service, "candidate.verify", cid, **args).items[0]["integrity_status"]
        == "hash_verified"
    )
    assert (
        request(
            service, "candidate.verify", cid, **args, full_media_basis="Exact published file"
        ).items[0]["availability_status"]
        == "full_media"
    )
    fake = request(
        service,
        "candidate.verify",
        cid,
        candidate_id=candidate,
        checksum={"evidence_id": second, "sha256": expected},
    )
    assert fake.error.code == "checksum_basis_required"
    mismatch = request(
        service,
        "candidate.verify",
        cid,
        candidate_id=candidate,
        checksum={"evidence_id": second, "sha256": expected_other},
    )
    assert mismatch.items[0]["integrity_status"] == "invalid"
    assert (
        request(
            service, "candidate.verify", cid, **args, full_media_basis="Exact published file"
        ).items[0]["availability_status"]
        == "full_media"
    )
    service.storage.blob_path(expected).write_bytes(b"changed")
    bad = request(service, "candidate.verify", cid, candidate_id=candidate)
    assert bad.items[0]["integrity_status"] == "invalid"
    assert bad.items[0]["availability_status"] == "metadata_only"
    assert bad.items[0]["verification"]["storage_intact"] is False
    assert bad.warnings


def test_bundle_selects_files_and_rehashes_exported_copy(tmp_path):
    service = Service(tmp_path / "workspace")
    cid = case_id(service)
    other = case_id(service)
    source = tmp_path / "사용자 자료.txt"
    source.write_bytes(b"private fixture")
    artifact_id = service.ingest_cli(cid, source).artifact_ids[0]
    default = request(service, "report.export", cid, format="bundle").items[0]
    path = service.storage.root / default["relative_path"]
    assert {file.name for file in path.iterdir()} == {
        "manifest.json",
        "report.md",
        "evidence.jsonl",
        "queries.jsonl",
        "SHA256SUMS",
    }
    assert (
        request(
            service, "report.export", other, format="bundle", include_artifacts=[artifact_id]
        ).error.code
        == "not_found"
    )
    exported = request(
        service, "report.export", cid, format="bundle", include_artifacts=[artifact_id, artifact_id]
    ).items[0]
    root = service.storage.root / exported["relative_path"]
    assert (
        json.loads((root / "manifest.json").read_bytes())["files"][0]["original_filename"]
        == source.name
    )
    payload = root / "files" / artifact_id
    assert payload.read_bytes() == source.read_bytes()
    args = {"bundle_id": exported["id"]}
    assert request(service, "report.verify_bundle", cid, **args).items[0]["files_checked"] == 5
    assert request(service, "report.verify_bundle", other, **args).error.code == "not_found"
    payload.write_bytes(b"changed")
    assert request(service, "report.verify_bundle", cid, **args).error.code == "bundle_invalid"
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
    service.storage.blob_path(expected).write_bytes(b"changed")
    assert (
        request(
            service, "report.export", cid, format="bundle", include_artifacts=[artifact_id]
        ).error.code
        == "file_integrity"
    )
    assert not list(root.parent.glob(".pending-*"))


def test_text_preview_is_inert_and_cli_accepts_args_file(tmp_path):
    root = tmp_path / "workspace"
    service = Service(root)
    cid = case_id(service)
    path = tmp_path / "fixture.html"
    path.write_text("<script>This is collected data.</script>", encoding="utf-8")
    aid = service.ingest_cli(cid, path).artifact_ids[0]
    parameters = tmp_path / "preview-input.json"
    parameters.write_text(json.dumps({"artifact_id": aid, "max_bytes": 8}), encoding="utf-8-sig")
    output = cli(
        root, "tool", "call", "files.preview_text", "--case", cid, "--args-file", str(parameters)
    )
    assert output["items"][0]["untrusted"] is True
    assert output["items"][0]["text"] == "<script>"
    assert output["items"][0]["truncated"]
    resolution = request(service, "report.verify_bundle", cid, bundle_id="../elsewhere")
    assert resolution.error.code == "invalid_input"
    assert len(cli(root, "case", "list")["items"]) == 1


@pytest.mark.parametrize("extra", ["report_extra.txt", "files"])
def test_bundle_rejects_unlisted_entries(tmp_path, extra):
    service = Service(tmp_path)
    cid = case_id(service)
    package = request(service, "report.export", cid, format="bundle").items[0]
    path = tmp_path / package["relative_path"] / extra
    path.write_bytes(b"extra")
    result = request(service, "report.verify_bundle", cid, bundle_id=package["id"])
    assert result.error.code == "bundle_invalid"
