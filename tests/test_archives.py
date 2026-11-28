import hashlib
import io
import json
import shutil
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from lma.http import Response
from lma.service import Service

from .test_core import case_id, request

STAMP = "20140601020304"
VIDEO = "jNQXAC9IVRw"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
CC_ID = "CC-MAIN-2024-51"
WARC_NAME = f"crawl-data/{CC_ID}/segments/1234.0/warc/CC-MAIN-fixture.warc.gz"
MEDIA = b"\x00\x00\x00\x18ftypisom" + b"fixture"
THUMB = b"\x89PNG\r\n\x1a\n" + b"fixture"
HTML = b"<!doctype html><html><title>Only a title</title></html>"
HEAD = ["timestamp", "original", "mimetype", "statuscode", "digest", "length"]


def json_response(url, data):
    return Response(url, 200, {"content-type": "application/json"}, json.dumps(data).encode())


def install_mock(service, monkeypatch, responder):
    def get(url, limit, *, before_request=None, **settings):
        if before_request:
            before_request(url)
        return responder(url, limit, **settings)

    monkeypatch.setattr(service.archives.http, "get", get)


def test_archive_index_keeps_private_targets_out_of_provider_requests(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)

    def unexpected_request(*_args, **_kwargs):
        pytest.fail("private address was sent to an archive provider")

    install_mock(service, monkeypatch, unexpected_request)
    assert (
        request(service, "archive.wayback_index", cid, url="http://127.0.0.1/").status == "blocked"
    )
    assert (
        request(service, "archive.commoncrawl_index", cid, url="http://workstation.local/").status
        == "blocked"
    )


def test_wayback_replay_checks_content_and_preserves_evidence(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)
    other = case_id(service)
    base = "https://example.org/media/"
    responses = {"media.mp4": MEDIA, "thumb.png": THUMB, "error.mp4": HTML}

    def responder(url, _limit):
        parts = urlsplit(url)
        if parts.path == "/cdx/search/cdx":
            source = parse_qs(parts.query)["url"][0]
            return json_response(
                url,
                [
                    HEAD,
                    [STAMP, source, "video/mp4", "200", "DIGEST", "20"],
                    [],
                    ["org%2Cexample%29%2F+20140601020304"],
                ],
            )
        name = parts.path.rsplit("/", 1)[-1]
        if name == "shift.mp4":
            return Response(
                url.replace(STAMP, "20150601020304"), 200, {"content-type": "video/mp4"}, MEDIA
            )
        return Response(url, 200, {"content-type": "video/mp4"}, responses[name])

    install_mock(service, monkeypatch, responder)
    for name, expected in (
        ("media.mp4", "media_candidate"),
        ("thumb.png", "image_payload"),
        ("error.mp4", "metadata_only"),
        ("shift.mp4", "unverified_replay"),
    ):
        indexed = request(service, "archive.wayback_index", cid, url=base + name)
        assert indexed.next_cursor == "org,example)/ 20140601020304"
        capture = indexed.items[0]["id"]
        fetched = request(service, "archive.wayback_fetch", cid, capture_id=capture)
        assert fetched.items[0]["availability"] == expected
        assert (
            request(service, "archive.wayback_index", cid, url=base + name).items[0]["id"]
            == capture
        )
        assert request(service, "archive.wayback_fetch", other, capture_id=capture).error.code == (
            "not_found"
        )
        if fetched.artifact_ids:
            again = request(service, "archive.wayback_fetch", cid, capture_id=capture)
            assert again.artifact_ids == fetched.artifact_ids
            assert again.items[0]["archive_digest"] == "DIGEST"
        else:
            assert fetched.status == "partial"
    assert len(service.storage.list_artifacts(service.storage.get_case(cid))) == 3


def compressed_warc(url, kind="response"):
    stream = io.BytesIO()
    writer = WARCWriter(stream, gzip=True)
    headers = StatusAndHeaders("200 OK", [("Content-Type", "video/mp4")], protocol="HTTP/1.1")
    record = writer.create_warc_record(
        url,
        kind,
        payload=io.BytesIO(MEDIA if kind == "response" else b""),
        http_headers=headers if kind == "response" else None,
        warc_headers_dict={"WARC-Date": "2014-06-01T02:03:04Z"},
    )
    writer.write_record(record)
    return stream.getvalue()


@pytest.mark.parametrize("mode", ["response", "revisit", "wrong_range", "wrong_target"])
def test_commoncrawl_checks_range_and_warc_record(tmp_path, monkeypatch, mode):
    service = Service(tmp_path)
    cid = case_id(service)
    address = "https://example.org/video.mp4"
    data = compressed_warc(
        "https://other.example/" if mode == "wrong_target" else address,
        "revisit" if mode == "revisit" else "response",
    )
    offset = 200
    end = offset + len(data) - 1
    ranges = []

    def responder(url, limit, *, byte_range=None):
        if urlsplit(url).hostname == "index.commoncrawl.org":
            row = {
                "url": address,
                "timestamp": STAMP,
                "mime": "video/mp4",
                "status": "200",
                "digest": "SOURCE",
                "filename": WARC_NAME,
                "offset": str(offset),
                "length": str(len(data)),
            }
            return Response(url, 200, {}, (json.dumps(row) + "\n").encode())
        ranges.append(byte_range)
        assert limit == len(data)
        saved_end = end + (mode == "wrong_range")
        return Response(url, 206, {"content-range": f"bytes {offset}-{saved_end}/100000"}, data)

    install_mock(service, monkeypatch, responder)
    found = request(service, "archive.commoncrawl_index", cid, url=address, crawl_ids=[CC_ID])
    fetched = request(service, "archive.commoncrawl_fetch", cid, capture_id=found.items[0]["id"])
    assert ranges == [(offset, end)]
    if mode == "wrong_range":
        assert fetched.error.code == "range_mismatch"
    elif mode == "wrong_target":
        assert fetched.error.code == "warc_mismatch"
    elif mode == "revisit":
        assert (
            fetched.status == "partial" and fetched.items[-1]["availability"] == "payload_missing"
        )
        assert len(fetched.artifact_ids) == 1
    else:
        assert fetched.items[0]["availability"] == "media_candidate"
        assert len(fetched.artifact_ids) == 2
        normalized = service.storage.get_artifact(
            service.storage.get_case(cid), fetched.artifact_ids[0]
        )
        assert normalized.parent_id == fetched.artifact_ids[1]
        assert normalized.sha256 == hashlib.sha256(MEDIA).hexdigest()


@pytest.mark.parametrize("latest_status", [502, 429])
def test_commoncrawl_fallback_respects_rate_limit(tmp_path, monkeypatch, latest_status):
    service = Service(tmp_path)
    cid = case_id(service)
    calls = []

    def responder(url, _limit):
        path = urlsplit(url).path
        calls.append(path)
        if path == "/collinfo.json":
            return json_response(url, [{"id": "CC-MAIN-2025-01"}, {"id": CC_ID}])
        if path == "/CC-MAIN-2025-01-index":
            return Response(url, latest_status, {}, b"")
        return Response(url, 404, {}, b"")

    install_mock(service, monkeypatch, responder)
    result = request(service, "archive.commoncrawl_index", cid, url="https://example.org/")
    if latest_status == 429:
        assert result.status == "blocked"
        assert len(calls) == 2
    else:
        assert result.status == "partial"
        assert result.coverage["searched"] == [CC_ID]
        assert len(calls) == 3


def test_ia_requires_scope_and_preserves_checksum(tmp_path, monkeypatch):
    service = Service(tmp_path)
    limited = case_id(service)
    allowed = case_id(service, scope={"allow_archive_download": True})
    identifier = "game-archive-fixture"
    filename = "video/game clip.mp4"
    restriction = False
    html = False
    calls = []

    def responder(url, _limit):
        calls.append(url)
        path = urlsplit(url).path
        if path.startswith("/advancedsearch.php"):
            return json_response(
                url,
                {
                    "response": {
                        "numFound": 1,
                        "docs": [
                            {
                                "identifier": identifier,
                                "title": "Fixture Game",
                                "mediatype": "movies",
                            },
                        ],
                    }
                },
            )
        if path.startswith("/metadata/"):
            return json_response(
                url,
                {
                    "metadata": {"identifier": identifier, "access-restricted-item": restriction},
                    "files": [
                        {
                            "name": filename,
                            "size": str(len(MEDIA)),
                            "sha1": hashlib.sha1(MEDIA, usedforsecurity=False).hexdigest(),
                            "source": "original",
                        }
                    ],
                },
            )
        assert path.endswith("video/game%20clip.mp4")
        return Response(url, 200, {"content-type": "video/mp4"}, HTML if html else MEDIA)

    install_mock(service, monkeypatch, responder)
    result = request(
        service, "archive.ia_download", limited, identifier=identifier, filename=filename
    )
    assert result.status == "approval_required" and not calls
    assert (
        request(service, "archive.ia_search", allowed, query="Fixture Game").items[0]["identifier"]
        == identifier
    )
    assert (
        request(service, "archive.ia_metadata", allowed, identifier=identifier).items[0]["files"][
            0
        ]["name"]
        == filename
    )
    download = request(
        service, "archive.ia_download", allowed, identifier=identifier, filename=filename
    )
    assert download.items[0]["checked_checksums"]["sha1"]
    assert download.items[0]["availability"] == "media_candidate"
    html = True
    assert (
        request(
            service, "archive.ia_download", allowed, identifier=identifier, filename=filename
        ).error.code
        == "download_html"
    )
    restriction = True
    assert (
        request(
            service, "archive.ia_download", allowed, identifier=identifier, filename=filename
        ).status
        == "blocked"
    )


def test_youtube_case_queues_replay_and_exports_evidence(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)

    def responder(url, _limit):
        parts = urlsplit(url)
        if parts.hostname == "findyoutubevideo.thetechrobo.ca":
            return json_response(
                url,
                {
                    "api_version": 5,
                    "id": VIDEO,
                    "keys": [
                        {
                            "classname": "ia_wayback",
                            "available": [
                                {
                                    "url": f"https://web.archive.org/web/{STAMP}/{WATCH}",
                                    "contains": {"video": True},
                                }
                            ],
                        }
                    ],
                },
            )
        if parts.path == "/cdx/search/cdx":
            source = parse_qs(parts.query)["url"][0]
            assert source == WATCH
            return json_response(url, [HEAD, [STAMP, WATCH, "text/html", "200", "DIGEST", "80"]])
        return Response(url, 200, {"content-type": "text/html"}, HTML)

    install_mock(service, monkeypatch, responder)
    clue = request(service, "case.add_clue", cid, type="video_id", value=VIDEO)
    assert clue.status == "ok"
    run = request(service, "case.run", cid).items[0]["id"]
    results = {}
    for _ in range(4):
        step = request(service, "case.step", cid, run_id=run)
        if step.status == "empty":
            break
        results[step.items[0]["request"]["tool"]] = step.items[0]["result"]["items"][0]
    assert results["specialist.youtube_lookup"]["availability"] == "media_candidate"
    assert results["specialist.youtube_lookup"]["verified"] is False
    assert results["archive.wayback_fetch"]["availability"] == "metadata_only"
    assert request(service, "case.status", cid).items[0]["run"]["state"] == "complete"
    report = request(service, "report.export", cid).items[0]["relative_path"]
    output = (service.storage.root / report).read_text(encoding="utf-8")
    assert "metadata_only" in output and "archive.wayback_fetch" in output and "SHA-256" in output


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg tools needed"
)
def test_local_media_metadata_and_frames_keep_parent_and_pts(tmp_path):
    service = Service(tmp_path / "workspace")
    cid = case_id(service)
    source = tmp_path / "sample.mp4"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=64x64:r=5:d=3",
            "-c:v",
            "mpeg4",
            "-movflags",
            "+faststart",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    ingested = service.ingest_cli(cid, source).artifact_ids[0]
    meta = request(service, "media.metadata", cid, artifact_id=ingested)
    assert meta.items[0]["streams"][0]["codec_type"] == "video"
    frames = request(
        service, "vision.frames", cid, artifact_id=ingested, interval_seconds=1, max_frames=2
    )
    assert frames.status == "ok", frames.model_dump()
    assert [item["pts_seconds"] for item in frames.items] == [0.0, 1.0]
    derived = service.storage.get_artifact(service.storage.get_case(cid), frames.artifact_ids[0])
    assert derived.parent_id == ingested
    assert derived.origin == "derived_analysis"
