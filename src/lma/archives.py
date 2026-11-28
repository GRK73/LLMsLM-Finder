import gzip
import hashlib
import io
import json
import re
from datetime import datetime
from ipaddress import ip_address
from typing import Annotated, Literal
from urllib.parse import quote, unquote_plus, urlencode, urlsplit
from zlib import error as ZlibError

from pydantic import Field, StringConstraints
from warcio.archiveiterator import ArchiveIterator
from warcio.exceptions import ArchiveLoadFailed

from lma.errors import LmaError, missing
from lma.http import PublicHttp, Response, normal_url, publicly_routable
from lma.models import Case, Id, Model, NonEmpty, ToolResult
from lma.storage import Storage, new_id
from lma.web import public_response, safe_link

WAYBACK = "web.archive.org"
CC_INDEX = "index.commoncrawl.org"
CC_DATA = "data.commoncrawl.org"
IA = "archive.org"
YOUTUBE_FINDER = "findyoutubevideo.thetechrobo.ca"
INDEX_LIMIT = 2 * 1024**2
MAX_PAYLOAD = 32 * 1024**2
VIDEO_ID_PATTERN = r"^[a-zA-Z0-9_-]{11}$"
Timestamp = Annotated[str, StringConstraints(pattern=r"^\d{14}$")]
ItemId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
CrawlId = Annotated[str, StringConstraints(pattern=r"^CC-MAIN-\d{4}-\d{2}$")]


class IndexArgs(Model):
    url: str = Field(max_length=2048)
    limit: int = Field(default=10, ge=1, le=30)


class WaybackArgs(IndexArgs):
    match_type: Literal["exact", "prefix", "host", "domain"] = "exact"
    from_year: int | None = Field(default=None, ge=1990, le=2099)
    to_year: int | None = Field(default=None, ge=1990, le=2099)
    cursor: str | None = Field(default=None, min_length=1, max_length=1024)


class CommonCrawlArgs(IndexArgs):
    crawl_ids: list[CrawlId] = Field(default_factory=list, max_length=3)


class CaptureArgs(Model):
    capture_id: Id
    limit_bytes: int = Field(default=8 * 1024**2, ge=1, le=MAX_PAYLOAD)


class Capture(Model):
    provider: Literal["wayback", "commoncrawl"]
    url: str
    timestamp: Timestamp
    mime: str
    status: int | None
    digest: str | None = None
    crawl_id: str | None = None
    filename: str | None = None
    offset: int | None = None
    length: int | None = None


class IaSearchArgs(Model):
    query: NonEmpty = Field(max_length=512)
    limit: int = Field(default=10, ge=1, le=30)
    page: int = Field(default=1, ge=1, le=100)


class IaItemArgs(Model):
    identifier: ItemId


class IaMetadataArgs(IaItemArgs):
    offset: int = Field(default=0, ge=0, le=10000)
    limit: int = Field(default=30, ge=1, le=100)


class IaDownloadArgs(IaItemArgs):
    filename: str = Field(min_length=1, max_length=512)
    limit_bytes: int = Field(default=8 * 1024**2, ge=1, le=MAX_PAYLOAD)


class YoutubeArgs(Model):
    video_id: str = Field(pattern=VIDEO_ID_PATTERN)


def archive_response(response: Response) -> None:
    if response.status in {404, 410}:
        raise LmaError(
            "archive_missing", "아카이브에서 해당 응답을 찾지 못했습니다.", status="empty"
        )
    if 500 <= response.status <= 599:
        raise LmaError(
            "archive_http_error",
            f"아카이브가 HTTP {response.status} 오류를 반환했습니다.",
            retryable=True,
        )
    public_response(response)


def decode_json(body: bytes):
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise LmaError("archive_response", "아카이브 JSON 응답을 읽을 수 없습니다.") from exc


def best_int(value) -> int | None:
    try:
        return int(str(value))
    except (ValueError, TypeError):
        return None


def response_mime(headers: dict[str, str]) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().casefold()


def payload_kind(body: bytes, mime: str) -> str:
    header = body[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if not body:
        return "payload_missing"
    if mime in {"text/html", "application/xhtml+xml"} or header.startswith(
        (b"<!doctype html", b"<html", b"<head", b"<title", b"<script")
    ):
        return "metadata_only"
    if body.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or (
        body.startswith(b"RIFF") and body[8:12] == b"WEBP"
    ):
        return "image_payload"
    if (
        body[4:8] == b"ftyp"
        or body.startswith((b"\x1aE\xdf\xa3", b"ID3", b"fLaC", b"OggS"))
        or (body.startswith(b"RIFF") and body[8:12] in {b"WAVE", b"AVI "})
    ):
        return "media_candidate"
    return "file_payload"


def keys_match_capture(actual: str, expected: str) -> bool:
    # Captures retain the original scheme, authority, path, and query.
    return normal_url(actual) == normal_url(expected)


def archive_target(value: str) -> str:
    url = normal_url(value)
    host = urlsplit(url).hostname or ""
    try:
        ip_address(host)
    except ValueError:
        allowed = (
            "." in host
            and not host.endswith((".local", ".localhost", ".internal", ".home.arpa"))
            and not re.fullmatch(r"[0-9.]+", host)
        )
    else:
        allowed = publicly_routable(host)
    if not allowed:
        raise LmaError("archive_scope", "공개 주소만 아카이브 검색에 전달합니다.", status="blocked")
    return url


class ArchiveTools:
    def __init__(self, storage: Storage, http: PublicHttp):
        self.storage = storage
        self.http = http

    @staticmethod
    def _guard(host: str, *, subdomains: bool = False):
        def guard(url: str) -> None:
            parts = urlsplit(url)
            target = parts.hostname or ""
            if (
                parts.scheme != "https"
                or parts.port not in {None, 443}
                or not (target == host or subdomains and target.endswith("." + host))
            ):
                raise LmaError(
                    "archive_scope", "아카이브 공급자 외부로 이동할 수 없습니다.", status="blocked"
                )

        return guard

    def _get(self, host: str, path: str, params=(), *, limit=INDEX_LIMIT, **kwargs) -> Response:
        query = urlencode(params, doseq=True)
        url = f"https://{host}{path}" + (f"?{query}" if query else "")
        return self.http.get(
            url, limit, before_request=self._guard(host, subdomains=host == IA), **kwargs
        )

    def _persist_captures(self, case: Case, captures: list[Capture]) -> list[dict]:
        items = []
        seen = set()
        with self.storage.connect(write=True) as conn:
            for capture in captures:
                serialized = capture.model_dump_json()
                fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                existing = conn.execute(
                    "SELECT data_json FROM captures WHERE case_id = ? AND provider = ? "
                    "AND fingerprint = ?",
                    (case.id, capture.provider, fingerprint),
                ).fetchone()
                if existing:
                    items.append(json.loads(existing["data_json"]))
                    continue
                capture_id = new_id("cap")
                evidence = self.storage.record_evidence(
                    conn,
                    case,
                    "archive_index",
                    f"{capture.provider} 캡처 {capture.timestamp}",
                    source_url=capture.url,
                    origin_group=capture.url,
                    locator={
                        "capture_id": capture_id,
                        "provider": capture.provider,
                        "timestamp": capture.timestamp,
                        "archive_digest": capture.digest,
                    },
                )
                item = {
                    **capture.model_dump(mode="json"),
                    "id": capture_id,
                    "kind": "capture",
                    "evidence_ids": [evidence.id],
                    "availability": "index_only",
                }
                conn.execute(
                    "INSERT INTO captures VALUES (?, ?, ?, ?, ?)",
                    (
                        capture_id,
                        case.id,
                        capture.provider,
                        fingerprint,
                        json.dumps(item),
                    ),
                )
                items.append(item)
        return items

    def _capture(self, case: Case, capture_id: str, provider: str) -> Capture:
        with self.storage.connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM captures WHERE case_id = ? AND id = ? AND provider = ?",
                (case.id, capture_id, provider),
            ).fetchone()
        if not row:
            raise missing("캡처")
        record = json.loads(row["data_json"])
        return Capture.model_validate({field: record[field] for field in Capture.model_fields})

    def _save_payload(
        self,
        case: Case,
        provider: str,
        locator: str,
        response: Response,
        *,
        source_url: str,
        filename: str,
        state: str,
        role: str = "archive_payload",
        metadata: dict | None = None,
        parent_id: str | None = None,
    ) -> dict:
        key, size = self.storage.stage_blob(
            io.BytesIO(response.body), min(case.budget.max_input_bytes, MAX_PAYLOAD)
        )
        with self.storage.connect(write=True) as conn:
            existing = conn.execute(
                "SELECT data_json FROM archive_payloads WHERE case_id = ? AND provider = ? "
                "AND locator = ? AND sha256 = ?",
                (case.id, provider, locator, key),
            ).fetchone()
            if existing:
                return json.loads(existing["data_json"])
            details = {
                "provider": provider,
                "retrieved_from": response.url,
                "availability": state,
                **(metadata or {}),
            }
            artifact = self.storage.register_artifact(
                conn,
                case,
                key,
                size,
                filename,
                mime=response_mime(response.headers) or None,
                origin=(
                    "derived_analysis"
                    if parent_id
                    else "published_copy"
                    if provider == "internet_archive"
                    else "unknown"
                ),
                metadata=details,
                parent_id=parent_id,
            )
            evidence = self.storage.record_evidence(
                conn,
                case,
                role,
                f"{provider} · {state}",
                source_url=source_url,
                artifact_id=artifact.id,
                locator=details,
                origin_group=source_url,
            )
            item = {
                "kind": role,
                "availability": state,
                "source_url": source_url,
                "artifact_id": artifact.id,
                "evidence_ids": [evidence.id],
                "sha256": key,
                "bytes": size,
                "mime": artifact.mime,
                **(metadata or {}),
            }
            conn.execute(
                "INSERT INTO archive_payloads VALUES (?, ?, ?, ?, ?)",
                (case.id, provider, locator, key, json.dumps(item)),
            )
            return item

    def wayback_index(self, case: Case, args: WaybackArgs) -> ToolResult:
        url = archive_target(args.url)
        if args.from_year and args.to_year and args.from_year > args.to_year:
            raise LmaError("invalid_input", "시작 연도가 종료 연도보다 늦습니다.")
        params = {
            "url": url,
            "matchType": args.match_type,
            "limit": args.limit,
            "output": "json",
            "fl": "timestamp,original,mimetype,statuscode,digest,length",
            "showResumeKey": "true",
        }
        for key, value in (
            ("from", args.from_year),
            ("to", args.to_year),
            ("resumeKey", args.cursor),
        ):
            if value is not None:
                params[key] = value
        response = self._get(WAYBACK, "/cdx/search/cdx", params)
        if response.status not in {404, 410}:
            archive_response(response)
        rows = decode_json(response.body) if response.body.strip() else []
        if not isinstance(rows, list):
            raise LmaError("archive_response", "Wayback CDX 표 형식을 확인할 수 없습니다.")
        return self._wayback_rows(case, rows, response, args.limit)

    def _wayback_rows(self, case: Case, rows: list, response: Response, limit: int) -> ToolResult:
        captures = []
        header = rows[0] if rows else []
        cursor = None
        if rows and (
            not isinstance(header, list)
            or not all(isinstance(field, str) for field in header)
            or not {"original", "timestamp"} <= set(header)
        ):
            raise LmaError("archive_response", "Wayback CDX 열 이름을 확인할 수 없습니다.")
        for index, row in enumerate(rows[1:], 1):
            if row == [] and index + 1 < len(rows):
                next_row = rows[index + 1]
                if (
                    isinstance(next_row, list)
                    and len(next_row) == 1
                    and isinstance(next_row[0], str)
                ):
                    cursor = unquote_plus(next_row[0])
                break
            if not isinstance(row, list) or len(row) != len(header):
                continue
            fields = dict(zip(header, row, strict=True))
            original = safe_link("", str(fields["original"]))
            timestamp = str(fields["timestamp"])
            if original and re.fullmatch(r"\d{14}", timestamp):
                captures.append(
                    Capture(
                        provider="wayback",
                        url=original,
                        timestamp=timestamp,
                        mime=str(fields.get("mimetype", "-")),
                        status=best_int(fields.get("statuscode")),
                        digest=str(fields.get("digest", "-")),
                        length=best_int(fields.get("length")),
                    )
                )
            if len(captures) > limit:
                break
        items = self._persist_captures(case, captures[:limit])
        return ToolResult(
            status="ok" if items else "empty",
            provider="wayback",
            items=items,
            next_cursor=cursor,
            coverage={"returned": len(items), "truncated": bool(cursor) or len(captures) > limit},
            metrics={"requests": response.requests, "bytes_received": len(response.body)},
        )

    def wayback_fetch(self, case: Case, args: CaptureArgs) -> ToolResult:
        capture = self._capture(case, args.capture_id, "wayback")
        if capture.status is not None and capture.status != 200:
            return ToolResult(
                status="partial",
                provider="wayback",
                items=[
                    {
                        "capture_id": args.capture_id,
                        "availability": "index_only",
                        "capture_http_status": capture.status,
                    },
                ],
            )
        path = f"/web/{capture.timestamp}id_/{capture.url}"
        response = self._get(
            WAYBACK, path, limit=min(args.limit_bytes, case.budget.max_input_bytes)
        )
        archive_response(response)
        match = re.match(r"^/web/(\d{14})[a-z_]*?/(https?://.*)$", urlsplit(response.url).path)
        if not match:
            return self._unconfirmed_replay(args)
        original = match[2]
        if urlsplit(response.url).query:
            original += "?" + urlsplit(response.url).query
        if match[1] != capture.timestamp or not keys_match_capture(original, capture.url):
            return self._unconfirmed_replay(args)
        mime = response_mime(response.headers)
        state = "partial_payload" if response.status == 206 else payload_kind(response.body, mime)
        item = self._save_payload(
            case,
            "wayback",
            args.capture_id,
            response,
            source_url=capture.url,
            filename="wayback-payload",
            state=state,
            metadata={
                "capture_id": args.capture_id,
                "capture_timestamp": capture.timestamp,
                "archive_digest": capture.digest,
                "capture_mime": capture.mime,
                "replay_http_status": response.status,
            },
        )
        return self._payload_result("wayback", item, response)

    @staticmethod
    def _unconfirmed_replay(args: CaptureArgs) -> ToolResult:
        return ToolResult(
            status="partial",
            provider="wayback",
            items=[
                {"capture_id": args.capture_id, "availability": "unverified_replay"},
            ],
            warnings=["재생 응답의 캡처 시점 또는 원본 주소가 요청한 값과 다릅니다."],
        )

    @staticmethod
    def _payload_result(provider: str, item: dict, response: Response) -> ToolResult:
        return ToolResult(
            provider=provider,
            items=[item],
            artifact_ids=[item["artifact_id"]],
            metrics={"requests": response.requests, "bytes_received": len(response.body)},
        )

    def commoncrawl_index(self, case: Case, args: CommonCrawlArgs) -> ToolResult:
        url = archive_target(args.url)
        crawl_ids = list(dict.fromkeys(args.crawl_ids))
        requests = received = 0
        if not crawl_ids:
            catalog = self._get(CC_INDEX, "/collinfo.json")
            archive_response(catalog)
            requests, received = catalog.requests, len(catalog.body)
            available = decode_json(catalog.body)
            if not isinstance(available, list):
                raise LmaError("archive_response", "Common Crawl 인덱스 목록을 읽을 수 없습니다.")
            crawl_ids = [
                row["id"]
                for row in available
                if isinstance(row, dict)
                and re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", str(row.get("id")))
            ][:2]
            if not crawl_ids:
                raise LmaError("archive_response", "사용할 수 있는 Common Crawl 인덱스가 없습니다.")
        captures = []
        searched = []
        warnings = []
        last_error = None
        for crawl in crawl_ids:
            try:
                reply = self._get(
                    CC_INDEX,
                    f"/{crawl}-index",
                    {
                        "url": url,
                        "output": "json",
                        "limit": args.limit,
                    },
                )
                requests += reply.requests
                received += len(reply.body)
                if reply.status not in {404, 410}:
                    archive_response(reply)
                    captures.extend(self._cc_rows(reply.body, crawl, args.limit))
                searched.append(crawl)
            except LmaError as exc:
                if len(crawl_ids) == 1:
                    raise
                last_error = exc
                warnings.append(f"{crawl}: {exc.result.error.code}")
                if exc.result.status == "blocked":
                    break
            if len(captures) >= args.limit:
                break
        items = self._persist_captures(case, captures[: args.limit])
        if not searched and last_error:
            return last_error.result.model_copy(
                update={
                    "provider": "commoncrawl",
                    "warnings": warnings,
                    "metrics": {"requests": requests, "bytes_received": received},
                }
            )
        return ToolResult(
            status="partial" if warnings else "ok" if items else "empty",
            provider="commoncrawl",
            items=items,
            warnings=warnings,
            coverage={
                "searched": searched,
                "returned": len(items),
                "truncated": len(captures) >= args.limit,
            },
            metrics={"requests": requests, "bytes_received": received},
        )

    @staticmethod
    def _cc_rows(body: bytes, crawl: str, limit: int) -> list[Capture]:
        captures = []
        for line in body.splitlines():
            if not line.strip():
                continue
            row = decode_json(line)
            if not isinstance(row, dict):
                raise LmaError("archive_response", "Common Crawl의 CDXJ 행을 읽을 수 없습니다.")
            url = safe_link("", str(row.get("url", "")))
            stamp, filename = str(row.get("timestamp", "")), str(row.get("filename", ""))
            offset, length = best_int(row.get("offset")), best_int(row.get("length"))
            path_pattern = rf"crawl-data/{crawl}/segments/[0-9.]+/warc/[A-Za-z0-9._-]+\.warc\.gz"
            if (
                not url
                or not re.fullmatch(r"\d{14}", stamp)
                or not re.fullmatch(path_pattern, filename)
                or offset is None
                or not 0 <= offset < 2**60
                or length is None
                or not 0 < length < 2**60
            ):
                continue
            captures.append(
                Capture(
                    provider="commoncrawl",
                    url=url,
                    timestamp=stamp,
                    mime=str(row.get("mime", "-")),
                    status=best_int(row.get("status")),
                    digest=str(row.get("digest", "-")),
                    crawl_id=crawl,
                    filename=filename,
                    offset=offset,
                    length=length,
                )
            )
            if len(captures) >= limit:
                break
        return captures

    def commoncrawl_fetch(self, case: Case, args: CaptureArgs) -> ToolResult:
        capture = self._capture(case, args.capture_id, "commoncrawl")
        limit = min(args.limit_bytes, case.budget.max_input_bytes)
        if not capture.length or capture.length > limit:
            raise LmaError("size_limit", "WARC 레코드가 설정한 크기 제한을 초과했습니다.")
        begin, end = capture.offset, capture.offset + capture.length - 1
        raw = self._get(
            CC_DATA, "/" + capture.filename, limit=capture.length, byte_range=(begin, end)
        )
        archive_response(raw)
        span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", raw.headers.get("content-range", ""))
        if (
            raw.status != 206
            or not span
            or (int(span[1]), int(span[2])) != (begin, end)
            or len(raw.body) != capture.length
            or (span[3] != "*" and int(span[3]) <= end)
        ):
            raise LmaError(
                "range_mismatch", "WARC 응답의 바이트 범위 또는 길이가 일치하지 않습니다."
            )
        record_type, headers, payload = self._read_warc(capture, raw.body, limit)
        compressed = Response(
            raw.url, raw.status, {"content-type": "application/warc+gzip"}, raw.body
        )
        fields = {
            "capture_id": args.capture_id,
            "capture_timestamp": capture.timestamp,
            "archive_digest": capture.digest,
            "warc_type": record_type,
            "warc_filename": capture.filename,
            "range": [begin, end],
        }
        record = self._save_payload(
            case,
            "commoncrawl",
            args.capture_id + ":warc",
            compressed,
            source_url=capture.url,
            filename="capture.warc.gz",
            state="archive_record",
            role="warc_record",
            metadata=fields,
        )
        if record_type != "response" or not payload:
            return ToolResult(
                status="partial",
                provider="commoncrawl",
                items=[record, {"capture_id": args.capture_id, "availability": "payload_missing"}],
                artifact_ids=[record["artifact_id"]],
                metrics={"requests": raw.requests, "bytes_received": len(raw.body)},
            )
        parsed = Response(raw.url, raw.status, headers, payload)
        state = payload_kind(payload, response_mime(headers))
        item = self._save_payload(
            case,
            "commoncrawl",
            args.capture_id + ":payload",
            parsed,
            source_url=capture.url,
            filename="warc-payload",
            state=state,
            metadata=fields,
            parent_id=record["artifact_id"],
        )
        return ToolResult(
            provider="commoncrawl",
            items=[item, record],
            artifact_ids=[item["artifact_id"], record["artifact_id"]],
            metrics={"requests": raw.requests, "bytes_received": len(raw.body)},
        )

    @staticmethod
    def _read_warc(capture: Capture, body: bytes, limit: int) -> tuple[str, dict, bytes]:
        try:
            max_record = limit + 128 * 1024
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                decoded = stream.read(max_record + 1)
            if len(decoded) > max_record:
                raise LmaError("size_limit", "WARC 압축 해제 결과가 제한을 초과했습니다.")
            iterator = iter(ArchiveIterator(io.BytesIO(decoded)))
            record = next(iterator)
            target = record.rec_headers.get_header("WARC-Target-URI")
            date = record.rec_headers.get_header("WARC-Date")
            if not target or not keys_match_capture(target, capture.url):
                raise LmaError("warc_mismatch", "WARC 원본 주소가 캡처 정보와 일치하지 않습니다.")
            if (
                date
                and datetime.fromisoformat(date.replace("Z", "+00:00")).strftime("%Y%m%d%H%M%S")
                != capture.timestamp
            ):
                raise LmaError("warc_mismatch", "WARC 저장 시각이 캡처 정보와 일치하지 않습니다.")
            kind = record.rec_type
            headers, payload = {}, b""
            if kind == "response" and record.http_headers:
                source_status = best_int(record.http_headers.get_statuscode())
                if capture.status and capture.status != source_status:
                    raise LmaError(
                        "warc_mismatch", "WARC HTTP 상태가 캡처 정보와 일치하지 않습니다."
                    )
                if source_status == 200:
                    headers = {
                        name.casefold(): value for name, value in record.http_headers.headers
                    }
                    payload = record.content_stream().read(limit + 1)
                    if len(payload) > limit:
                        raise LmaError("size_limit", "WARC의 실제 본문이 제한을 초과했습니다.")
            if next(iterator, None) is not None:
                raise LmaError("warc_mismatch", "한 캡처에 여러 WARC 레코드가 포함되어 있습니다.")
        except (ArchiveLoadFailed, EOFError, OSError, StopIteration, ValueError, ZlibError) as exc:
            raise LmaError("invalid_warc", "유효한 WARC 레코드를 읽을 수 없습니다.") from exc
        return kind, headers, payload

    def ia_search(self, case: Case, args: IaSearchArgs) -> ToolResult:
        response = self._get(
            IA,
            "/advancedsearch.php",
            {
                "q": args.query,
                "fl[]": ["identifier", "title", "mediatype", "date", "licenseurl"],
                "rows": args.limit,
                "page": args.page,
                "output": "json",
            },
        )
        archive_response(response)
        value = decode_json(response.body)
        result = value.get("response") if isinstance(value, dict) else None
        docs = result.get("docs") if isinstance(result, dict) else None
        if not isinstance(docs, list):
            raise LmaError("archive_response", "Internet Archive 검색 결과를 읽을 수 없습니다.")
        rows = []
        for row in docs[: args.limit]:
            if not isinstance(row, dict):
                continue
            identifier = row.get("identifier")
            if not isinstance(identifier, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier
            ):
                continue
            rows.append(
                {
                    "kind": "ia_item",
                    "identifier": identifier,
                    "url": f"https://{IA}/details/{identifier}",
                    "availability": "metadata_only",
                    **{
                        field: val
                        for field in ("title", "mediatype", "date", "licenseurl")
                        if isinstance(val := row.get(field), str) and len(val) <= 2048
                    },
                }
            )
        total = best_int(result.get("numFound"))
        item = self._save_payload(
            case,
            "internet_archive",
            f"search:{args.query}:{args.page}:{args.limit}",
            response,
            source_url=response.url,
            filename="ia-search.json",
            state="metadata_only",
            role="ia_search",
        )
        for row in rows:
            row["evidence_ids"] = item["evidence_ids"]
        return ToolResult(
            provider="internet_archive",
            status="ok" if rows else "empty",
            items=rows,
            artifact_ids=[item["artifact_id"]],
            coverage={"page": args.page, "returned": len(rows), "total": total},
            next_cursor=str(args.page + 1) if total and args.page * args.limit < total else None,
            metrics={"requests": response.requests, "bytes_received": len(response.body)},
        )

    def _ia_document(self, identifier: str) -> tuple[dict, dict, list, Response]:
        response = self._get(IA, f"/metadata/{identifier}")
        archive_response(response)
        data = decode_json(response.body)
        if data == {}:
            raise LmaError(
                "archive_missing", "Internet Archive 아이템을 찾지 못했습니다.", status="empty"
            )
        metadata = data.get("metadata") if isinstance(data, dict) else None
        entries = data.get("files", []) if isinstance(data, dict) else None
        if (
            not isinstance(metadata, dict)
            or metadata.get("identifier") != identifier
            or not isinstance(entries, list)
        ):
            raise LmaError(
                "archive_response", "Internet Archive 아이템 메타데이터를 확인할 수 없습니다."
            )
        return data, metadata, entries, response

    @staticmethod
    def _ia_restricted(data: dict, metadata: dict) -> bool:
        collections = metadata.get("collection", [])
        values = collections if isinstance(collections, list) else [collections]
        return any(
            str(value).casefold() in {"inlibrary", "printdisabled", "stream_only", "lendinglibrary"}
            for value in values
        ) or any(
            str(mapping.get(key, "")).casefold() in {"1", "true", "yes"}
            for mapping in (data, metadata)
            for key in ("is_dark", "access-restricted-item", "private")
        )

    @staticmethod
    def _ia_file(entry: dict) -> dict:
        return {
            key: value
            for key in ("name", "size", "format", "source", "original", "md5", "sha1", "private")
            if isinstance(value := entry.get(key), (str, int))
        }

    def ia_metadata(self, case: Case, args: IaMetadataArgs) -> ToolResult:
        data, metadata, entries, response = self._ia_document(args.identifier)
        source_url = f"https://{IA}/details/{args.identifier}"
        state = "blocked" if self._ia_restricted(data, metadata) else "metadata_only"
        raw = self._save_payload(
            case,
            "internet_archive",
            f"metadata:{args.identifier}",
            response,
            source_url=source_url,
            filename="ia-metadata.json",
            state=state,
            role="ia_metadata",
        )
        files = [
            self._ia_file(entry)
            for entry in entries[args.offset : args.offset + args.limit]
            if isinstance(entry, dict)
        ]
        summary = {
            **raw,
            "identifier": args.identifier,
            "files": files,
            **{
                field: val
                for field in ("title", "mediatype", "date", "licenseurl")
                if isinstance(val := metadata.get(field), str) and len(val) <= 2048
            },
        }
        next_offset = args.offset + args.limit
        return ToolResult(
            provider="internet_archive",
            items=[summary],
            artifact_ids=[raw["artifact_id"]],
            next_cursor=str(next_offset) if next_offset < len(entries) else None,
            coverage={"offset": args.offset, "returned": len(files), "total": len(entries)},
            metrics={"requests": response.requests, "bytes_received": len(response.body)},
        )

    def ia_download(self, case: Case, args: IaDownloadArgs) -> ToolResult:
        if not case.scope.allow_archive_download:
            raise LmaError(
                "download_scope",
                "이 사건에서 공개 파일 다운로드를 허용해야 합니다.",
                status="approval_required",
            )
        parts = args.filename.split("/")
        if any(part in {"", ".", ".."} or re.search(r"[\\%\x00-\x1f\x7f]", part) for part in parts):
            raise LmaError("invalid_input", "Internet Archive 메타데이터의 파일 이름을 지정하세요.")
        document, metadata, entries, meta_response = self._ia_document(args.identifier)
        if self._ia_restricted(document, metadata):
            raise LmaError("archive_restricted", "접근이 제한된 아이템입니다.", status="blocked")
        item = next(
            (
                value
                for value in entries
                if isinstance(value, dict) and value.get("name") == args.filename
            ),
            None,
        )
        if item is None:
            raise missing("Internet Archive 파일")
        if str(item.get("private", "")).casefold() in {"1", "true", "yes"}:
            raise LmaError("archive_restricted", "비공개 파일입니다.", status="blocked")
        limit = min(args.limit_bytes, case.budget.max_input_bytes)
        expected_size = best_int(item.get("size"))
        if expected_size is not None and expected_size > limit:
            raise LmaError("size_limit", "파일이 설정한 크기 제한을 초과했습니다.")
        path = f"/download/{args.identifier}/" + "/".join(quote(part, safe="") for part in parts)
        response = self._get(IA, path, limit=limit)
        archive_response(response)
        if response.status != 200:
            raise LmaError("download_partial", "공개 파일 전체 응답을 확인할 수 없습니다.")
        state = payload_kind(response.body, response_mime(response.headers))
        recorded = self._check_ia_file(item, response, state)
        stored = self._save_payload(
            case,
            "internet_archive",
            f"file:{args.identifier}:{args.filename}",
            response,
            source_url=f"https://{IA}{path}",
            filename=parts[-1],
            state=state,
            metadata={
                "identifier": args.identifier,
                "filename": args.filename,
                "ia_source": str(item.get("source", "unknown")),
                "checked_checksums": recorded,
            },
        )
        result = self._payload_result("internet_archive", stored, response)
        result.metrics["requests"] += meta_response.requests
        result.metrics["bytes_received"] += len(meta_response.body)
        return result

    @staticmethod
    def _check_ia_file(item: dict, response: Response, state: str) -> dict[str, str]:
        provided = {}
        if state == "metadata_only" and not str(item.get("name", "")).lower().endswith(
            (".htm", ".html", ".xhtml")
        ):
            raise LmaError("download_html", "파일 대신 HTML 페이지가 반환되었습니다.")
        size = best_int(item.get("size"))
        if size is not None and len(response.body) != size:
            raise LmaError("size_mismatch", "공급자가 기록한 파일 크기와 일치하지 않습니다.")
        for algorithm, length in (("md5", 32), ("sha1", 40)):
            expected = str(item.get(algorithm, "")).casefold()
            if not re.fullmatch(f"[0-9a-f]{{{length}}}", expected):
                continue
            actual = hashlib.new(algorithm, response.body, usedforsecurity=False).hexdigest()
            if actual != expected:
                raise LmaError("checksum_mismatch", "공급자 파일 체크섬과 일치하지 않습니다.")
            provided[algorithm] = expected
        return provided

    def youtube_lookup(self, case: Case, args: YoutubeArgs) -> ToolResult:
        response = self._get(YOUTUBE_FINDER, f"/api/v5/{args.video_id}")
        archive_response(response)
        value = decode_json(response.body)
        if (
            not isinstance(value, dict)
            or value.get("id") != args.video_id
            or str(value.get("api_version")) != "5"
            or not isinstance(value.get("keys"), list)
        ):
            raise LmaError(
                "archive_response", "YouTube Video Finder 응답의 ID나 버전이 일치하지 않습니다."
            )
        source_url = f"https://www.youtube.com/watch?v={args.video_id}"
        record = self._save_payload(
            case,
            "youtubevideofinder",
            args.video_id,
            response,
            source_url=source_url,
            filename="youtube-archives.json",
            state="index_only",
            role="specialist_lookup",
            metadata={"video_id": args.video_id},
        )
        items = []
        errors = []
        seen = set()
        for service in value["keys"][:40]:
            if not isinstance(service, dict):
                continue
            provider = str(service.get("classname") or service.get("name") or "unknown")[:80]
            if service.get("error"):
                errors.append(provider)
            links = service.get("available")
            if not isinstance(links, list) or service.get("maybe_paywalled"):
                continue
            for link in links[:30]:
                if not isinstance(link, dict):
                    continue
                url = safe_link("", str(link.get("url", "")))
                if not url or url in seen:
                    continue
                seen.add(url)
                flags = link.get("contains")
                flags = flags if isinstance(flags, dict) else {}
                hint = (
                    "media_candidate"
                    if flags.get("video") is True
                    else "thumbnail_only"
                    if flags.get("thumbnail") is True or flags.get("thumbs") is True
                    else "metadata_only"
                )
                items.append(
                    {
                        "kind": "youtube_archive_lead",
                        "provider": provider,
                        "url": url,
                        "video_id": args.video_id,
                        "availability": hint,
                        "verified": False,
                        "evidence_ids": record["evidence_ids"],
                    }
                )
                if len(items) == 30:
                    break
            if len(items) == 30:
                break
        return ToolResult(
            provider="youtubevideofinder",
            status="partial" if errors else "ok" if items else "empty",
            items=items,
            artifact_ids=[record["artifact_id"]],
            coverage={"returned": len(items), "untrusted": True, "failed_services": errors},
            metrics={"requests": response.requests, "bytes_received": len(response.body)},
        )
