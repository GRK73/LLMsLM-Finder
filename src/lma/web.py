import io
import json
from typing import Literal
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from xml.etree.ElementTree import ParseError

from bs4 import BeautifulSoup
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pydantic import Field, HttpUrl, ValidationError

from lma.errors import LmaError
from lma.http import USER_AGENT, PublicHttp, Response, normal_url
from lma.models import Case, Id, Model, NonEmpty, ToolResult
from lma.storage import Storage, new_id, now

HTML_TYPES = {"text/html", "application/xhtml+xml"}
FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/xml", "text/xml"}


class SearchArgs(Model):
    query: NonEmpty = Field(max_length=512)
    locale: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9-]{2,32}$")
    time_range: Literal["day", "month", "year"] | None = None
    limit: int = Field(default=10, ge=1, le=30)


class SearchHit(Model):
    title: str = Field(max_length=512)
    url: HttpUrl
    snippet: str = Field(default="", max_length=1500)


class SearchImportArgs(SearchArgs):
    results: list[SearchHit] = Field(max_length=30)


class FetchArgs(Model):
    url: str = Field(max_length=2048)
    rendering: Literal["auto", "static", "playwright"] = "auto"
    limit_bytes: int = Field(default=2 * 1024**2, ge=1, le=5 * 1024**2)


class LinkArgs(Model):
    artifact_id: Id
    scope: Literal["all", "same_host"] = "all"
    limit: int = Field(default=50, ge=1, le=100)


class SearchHistoryArgs(Model):
    limit: int = Field(default=30, ge=1, le=100)


def safe_link(base: str, value: str) -> str | None:
    if not value or len(value) > 2048 or value.startswith("#"):
        return None
    try:
        return normal_url(urljoin(base, value.strip()))
    except LmaError:
        return None


def text_excerpt(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def public_response(response: Response) -> None:
    status = response.status
    if status in {401, 403, 429, 451}:
        raise LmaError(
            "http_blocked", f"출처가 요청을 제한했습니다(HTTP {status}).", status="blocked"
        )
    if not 200 <= status < 300:
        raise LmaError("http_error", f"출처가 HTTP {status} 상태를 반환했습니다.")


def read_page(body: bytes, mime: str, url: str) -> dict:
    if mime == "text/plain":
        return {
            "title": "",
            "text": text_excerpt(body.decode("utf-8", "replace"), 15000),
            "links": [],
        }
    if mime in FEED_TYPES:
        try:
            root = ElementTree.fromstring(body)
        except (ParseError, DefusedXmlException) as exc:
            raise LmaError("invalid_feed", "유효한 RSS 또는 Atom 응답이 아닙니다.") from exc
        channel = root.find("channel") if root.tag == "rss" else root
        if channel is None or channel.tag not in {
            "channel",
            "feed",
            "{http://www.w3.org/2005/Atom}feed",
        }:
            raise LmaError("unsupported_type", "RSS 또는 Atom 피드 형식만 처리합니다.")
        links = []
        for element in channel.findall(".//{*}link")[:100]:
            value = safe_link(url, element.get("href") or element.text or "")
            if value:
                links.append({"url": value, "label": "", "kind": "feed"})
        return {
            "title": text_excerpt(channel.findtext("{*}title", default=""), 512),
            "text": text_excerpt(" ".join(channel.itertext()), 15000),
            "links": links,
        }

    soup = BeautifulSoup(body, "html.parser")
    metadata = {}
    for tag in soup.find_all("meta", limit=300):
        key = str(tag.get("property") or tag.get("name") or "").casefold()
        if key in {
            "og:title",
            "og:description",
            "og:image",
            "og:url",
            "article:published_time",
            "description",
            "date",
            "twitter:title",
        }:
            metadata.setdefault(key, text_excerpt(str(tag.get("content", "")), 512))
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}, limit=10):
        raw = script.string
        if not raw or len(raw) > 25000:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            for key in ("headline", "datePublished", "dateModified"):
                if isinstance(data.get(key), str):
                    metadata.setdefault(key, text_excerpt(data[key], 512))
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    links = {}
    for tag in soup.find_all(["a", "img", "video", "audio", "source", "track", "link"]):
        address = safe_link(url, str(tag.get("href") or tag.get("src") or ""))
        if not address:
            continue
        label = tag.get_text(" ", strip=True) or str(tag.get("alt", ""))
        links.setdefault(
            address, {"url": address, "label": text_excerpt(label, 180), "kind": tag.name}
        )
        if len(links) == 100:
            break
    main = soup.find("article") or soup.find("main") or soup.body or soup
    return {
        "title": text_excerpt(
            metadata.get("og:title") or (soup.title.get_text() if soup.title else ""), 512
        ),
        "published_at": (
            metadata.get("datePublished")
            or metadata.get("article:published_time")
            or metadata.get("date")
        ),
        "text": text_excerpt(main.get_text(" ", strip=True), 15000),
        "metadata": metadata,
        "links": list(links.values()),
    }


class WebTools:
    def __init__(self, storage: Storage, searxng_url: str | None):
        self.storage = storage
        self.searxng_url = searxng_url
        self.http = PublicHttp()

    def search(self, case: Case, args: SearchArgs) -> ToolResult:
        try:
            if not self.searxng_url:
                raise LmaError(
                    "provider_unconfigured", "SEARXNG_URL을 설정하세요.", status="unavailable"
                )
            endpoint = urlsplit(normal_url(self.searxng_url))
            if endpoint.query:
                raise LmaError("provider_config", "SEARXNG_URL에는 기본 URL만 설정하세요.")
            path = endpoint.path.rstrip("/")
            if not path.endswith("/search"):
                path += "/search"
            params = {"q": args.query, "format": "json", "language": args.locale or case.locale}
            if args.time_range:
                params["time_range"] = args.time_range
            url = urlunsplit((endpoint.scheme, endpoint.netloc, path, urlencode(params), ""))
            response = self.http.get(
                url, min(2 * 1024**2, case.budget.max_input_bytes), local_provider=True
            )
            public_response(response)
            try:
                payload = json.loads(response.body)
                results = payload["results"]
                if not isinstance(results, list):
                    raise TypeError
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                raise LmaError("invalid_response", "SearXNG JSON 결과를 읽을 수 없습니다.") from exc
            hits = []
            for entry in results[:300]:
                if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                    continue
                address = safe_link("", entry["url"])
                if not address:
                    continue
                try:
                    hits.append(
                        SearchHit(
                            title=text_excerpt(str(entry.get("title") or ""), 512),
                            url=address,
                            snippet=text_excerpt(str(entry.get("content") or ""), 1500),
                        )
                    )
                except ValidationError:
                    continue
                if len(hits) == args.limit:
                    break
        except LmaError as exc:
            self._save_search(case, args, "searxng", [], exc.result.status)
            return exc.result.model_copy(update={"provider": "searxng"})
        return self._save_search(
            case,
            args,
            "searxng",
            hits,
            "ok" if hits else "empty",
            response=response,
        )

    def import_search(self, case: Case, args: SearchImportArgs) -> ToolResult:
        hits = [hit for hit in args.results[: args.limit] if safe_link("", str(hit.url))]
        return self._save_search(case, args, "host", hits, "ok" if hits else "empty")

    def history(self, case: Case, args: SearchHistoryArgs) -> ToolResult:
        with self.storage.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM search_ledger WHERE case_id = ? "
                "ORDER BY searched_at DESC, id LIMIT ?",
                (case.id, args.limit),
            ).fetchall()
        return ToolResult(status="ok" if rows else "empty", items=[dict(row) for row in rows])

    def _save_search(
        self,
        case: Case,
        args: SearchArgs,
        provider: str,
        hits: list[SearchHit],
        state: str,
        *,
        response: Response | None = None,
    ) -> ToolResult:
        search_id = new_id("search")
        blob = (
            self.storage.stage_blob(io.BytesIO(response.body), 2 * 1024**2)
            if response is not None
            else None
        )
        items = []
        with self.storage.connect(write=True) as conn:
            raw = (
                self.storage.register_artifact(
                    conn,
                    case,
                    *blob,
                    "search.json",
                    origin="unknown",
                    mime="application/json",
                    metadata={"provider": provider, "search_id": search_id},
                )
                if blob
                else None
            )
            conn.execute(
                "INSERT INTO search_ledger VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    search_id,
                    case.id,
                    provider,
                    args.query,
                    args.locale or case.locale,
                    args.time_range,
                    args.limit,
                    state,
                    len(hits),
                    now().isoformat(),
                    raw.id if raw else None,
                ),
            )
            for rank, hit in enumerate(hits, 1):
                original = str(hit.url)
                record = self.storage.record_evidence(
                    conn,
                    case,
                    "search_lead",
                    hit.title or hit.snippet,
                    source_url=original,
                    artifact_id=raw.id if raw else None,
                    locator={"search_id": search_id, "rank": rank, "provider": provider},
                )
                items.append(
                    {**hit.model_dump(mode="json"), "rank": rank, "evidence_id": record.id}
                )
        return ToolResult(
            status=state,
            provider=provider,
            items=items,
            artifact_ids=[raw.id] if raw else [],
            coverage={
                "search_id": search_id,
                "returned": len(hits),
                "limit": args.limit,
                "untrusted": True,
            },
            metrics={"bytes_received": len(response.body), "requests": response.requests}
            if response
            else {},
        )

    def _robots(self, url: str) -> Response:
        parts = urlsplit(url)
        address = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
        result = self.http.get(address, 128 * 1024)
        if result.status in {404, 410}:
            return result
        public_response(result)
        parser = RobotFileParser()
        parser.parse(result.body.decode("utf-8", "replace").splitlines())
        if not parser.can_fetch(USER_AGENT.split("/")[0], url):
            raise LmaError(
                "robots_disallowed", "robots.txt가 이 경로의 수집을 제한합니다.", status="blocked"
            )
        return result

    def fetch(self, case: Case, args: FetchArgs) -> ToolResult:
        if args.rendering == "playwright":
            raise LmaError(
                "renderer_unavailable",
                "브라우저 렌더링은 아직 연결되지 않았습니다.",
                status="unavailable",
            )
        url = normal_url(args.url)
        limit = min(args.limit_bytes, case.budget.max_input_bytes)
        robots = []
        try:
            response = self.http.get(
                url, limit, before_request=lambda target: robots.append(self._robots(target))
            )
            public_response(response)
        except LmaError as exc:
            with self.storage.connect(write=True) as conn:
                evidence = self.storage.record_evidence(
                    conn,
                    case,
                    "web_fetch_failure",
                    exc.result.error.message,
                    source_url=url,
                    locator={"code": exc.result.error.code, "status": exc.result.status},
                )
            return exc.result.model_copy(
                update={
                    "provider": "http",
                    "items": [{"requested_url": url, "evidence_id": evidence.id}],
                }
            )
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
        if mime not in HTML_TYPES | FEED_TYPES | {"text/plain"}:
            raise LmaError("unsupported_type", "이 도구는 공개 페이지와 피드 본문을 처리합니다.")
        page = read_page(response.body, mime, response.url)
        headers = {
            name: response.headers[name]
            for name in ("content-type", "content-length", "etag", "last-modified")
            if name in response.headers
        }
        key, size = self.storage.stage_blob(io.BytesIO(response.body), limit)
        with self.storage.connect(write=True) as conn:
            artifact = self.storage.register_artifact(
                conn,
                case,
                key,
                size,
                "public-page",
                origin="published_copy",
                mime=mime,
                metadata={
                    "requested_url": url,
                    "final_url": response.url,
                    "status": response.status,
                    "headers": headers,
                    "method": "http",
                    "links": page["links"],
                },
            )
            evidence = self.storage.record_evidence(
                conn,
                case,
                "page_observation",
                page["title"] or page["text"][:300],
                source_url=response.url,
                artifact_id=artifact.id,
                locator={"selector": "main/article/body"},
            )
        return ToolResult(
            provider="http",
            items=[
                {
                    **page,
                    "links": page["links"][:20],
                    "link_count": len(page["links"]),
                    "requested_url": url,
                    "final_url": response.url,
                    "status": response.status,
                    "artifact_id": artifact.id,
                    "evidence_id": evidence.id,
                    "method": "http",
                    "retrieved_at": evidence.retrieved_at.isoformat(),
                    "untrusted": True,
                }
            ],
            artifact_ids=[artifact.id],
            metrics={
                "bytes_received": size + sum(len(robot.body) for robot in robots),
                "requests": response.requests + sum(robot.requests for robot in robots),
            },
        )

    def links(self, case: Case, args: LinkArgs) -> ToolResult:
        artifact = self.storage.get_artifact(case, args.artifact_id)
        links = artifact.metadata.get("links")
        if not isinstance(links, list):
            raise LmaError("no_link_data", "이 자료에는 원문 수집 링크가 없습니다.")
        if args.scope == "same_host":
            host = urlsplit(str(artifact.metadata["final_url"])).hostname
            links = [link for link in links if urlsplit(link["url"]).hostname == host]
        return ToolResult(
            status="ok" if links else "empty",
            items=links[: args.limit],
            coverage={
                "returned": min(args.limit, len(links)),
                "truncated": args.limit < len(links),
                "untrusted": True,
            },
        )
