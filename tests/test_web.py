import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from lma.errors import LmaError
from lma.http import PublicHttp, Response, publicly_routable
from lma.service import Service

from .test_core import case_id, request


@contextmanager
def search_fixture():
    class SearchHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            args = parse_qs(parsed.query)
            q = args.get("q", [""])[0]
            if parsed.path != "/search" or args.get("format") != ["json"]:
                self.send_error(400)
                return
            if q in {"limited", "denied"}:
                self.send_error(429 if q == "limited" else 403)
                return
            body = json.dumps(
                {
                    "results": (
                        [
                            {
                                "url": "https://example.org/release",
                                "title": "Game",
                                "content": args["language"][0],
                            }
                        ]
                        if q
                        else []
                    )
                }
            ).encode()
            if q == "empty":
                body = b'{"results":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), SearchHandler) as origin:
        worker = threading.Thread(target=origin.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{origin.server_port}"
        finally:
            origin.shutdown()
            worker.join(timeout=5)


def test_search_uses_real_http_and_records_coverage(tmp_path):
    with search_fixture() as origin:
        service = Service(tmp_path, searxng_url=origin)
        cid = case_id(service, locale="ko-KR")
        result = request(service, "search.web", cid, query="유실 게임", time_range="year")
        assert result.status == "ok"
        assert result.items[0]["snippet"] == "ko-KR"
        assert result.items[0]["url"] == "https://example.org/release"
        assert result.artifact_ids
        assert request(service, "search.web", cid, query="empty").status == "empty"
        assert request(service, "search.web", cid, query="limited").status == "blocked"
        assert request(service, "search.web", cid, query="denied").status == "blocked"
        history = request(service, "search.history", cid).items
        assert [row["state"] for row in history] == ["blocked", "blocked", "empty", "ok"]
        assert history[-1]["time_range"] == "year"
        assert request(service, "evidence.list", cid).items[0]["kind"] == "search_lead"


def test_web_fetch_saves_raw_page_and_evidence(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)
    body = b"""<html><head><meta property="og:title" content="Official archive">
    <script type="application/ld+json">{"datePublished":"2010-03-05"}</script></head>
    <body><article>Old release <a href="/files/game.apk">Installer</a>
    <img src="https://other.example/art.png"><a href="/signed?token=private">Secret</a>
    </article></body></html>"""
    calls = []

    def get(url, _limit, *, before_request=None):
        if before_request:
            before_request(url)
        calls.append(url)
        if url.endswith("/robots.txt"):
            return Response(url, 404, {}, b"")
        return Response(url, 200, {"content-type": "text/html"}, body)

    monkeypatch.setattr(service.web.http, "get", get)
    result = request(service, "web.fetch", cid, url="https://example.org/release")
    assert result.status == "ok"
    assert calls == ["https://example.org/robots.txt", "https://example.org/release"]
    assert result.items[0]["published_at"] == "2010-03-05"
    assert result.items[0]["untrusted"]
    assert result.items[0]["link_count"] == 2
    aid = result.artifact_ids[0]
    art = service.storage.get_artifact(service.storage.get_case(cid), aid)
    assert service.storage.blob_path(art.sha256).read_bytes() == body
    assert request(service, "evidence.list", cid).items[0]["id"] == result.items[0]["evidence_id"]
    links = request(service, "web.extract_links", cid, artifact_id=aid, scope="same_host")
    assert [item["url"] for item in links.items] == ["https://example.org/files/game.apk"]


def test_offline_and_unavailable_search(tmp_path):
    service = Service(tmp_path)
    cid = case_id(service, scope={"allow_network": False})
    assert request(service, "search.web", cid, query="old game").error.code == "network_scope"
    imported = request(
        service,
        "search.import",
        cid,
        query="old game",
        results=[{"title": "Another result", "url": "https://example.org/"}],
    )
    assert imported.status == "ok"
    other = case_id(service)
    assert request(service, "search.web", other, query="old game").status == "unavailable"
    assert request(service, "search.history", other).items[0]["state"] == "unavailable"
    assert (
        request(
            service, "web.fetch", other, url="https://example.org/", rendering="playwright"
        ).status
        == "unavailable"
    )


def test_failed_web_paths_are_visible(tmp_path, monkeypatch):
    service = Service(tmp_path)
    cid = case_id(service)

    def get(url, _limit, *, before_request=None):
        if before_request:
            before_request(url)
        return Response(url, 200, {}, b"User-agent: *\nDisallow: /private")

    monkeypatch.setattr(service.web.http, "get", get)
    assert request(service, "web.fetch", cid, url="https://example.org/private").error.code == (
        "robots_disallowed"
    )
    assert request(service, "evidence.list", cid).items[0]["kind"] == "web_fetch_failure"


def test_public_transport_refuses_nonpublic_address():
    assert publicly_routable("8.8.8.8")
    assert not publicly_routable("127.0.0.1")
    assert not publicly_routable("::ffff:127.0.0.1")
    assert not publicly_routable("ff02::1")
    with pytest.raises(LmaError, match="공개 인터넷 주소"):
        PublicHttp().get("http://127.0.0.1/", 100)
    with pytest.raises(LmaError, match="자격 증명"):
        PublicHttp().get("https://example.org/?token=private", 100)
