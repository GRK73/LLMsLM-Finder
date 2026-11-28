import re
from collections.abc import Iterable, Iterator
from urllib.parse import parse_qs, urlsplit

from lma.archives import VIDEO_ID_PATTERN
from lma.models import Artifact, Case, Clue, ToolRequest, ToolResult
from lma.web import safe_link

MEDIA_EXTENSIONS = (".apk", ".obb", ".swf", ".mp4", ".webm", ".mp3", ".wav", ".zip")


def _request(case: Case, tool: str, **args) -> ToolRequest:
    return ToolRequest(case_id=case.id, tool=tool, args=args)


def video_id(url: str) -> str | None:
    parts = urlsplit(url)
    segments = parts.path.strip("/").split("/")
    if parts.hostname == "youtu.be":
        value = segments[0]
    elif parts.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parts.path == "/watch":
            value = parse_qs(parts.query).get("v", [""])[0]
        else:
            value = (
                segments[1]
                if len(segments) == 2 and segments[0] in {"shorts", "embed", "live"}
                else ""
            )
    else:
        value = ""
    return value if re.fullmatch(VIDEO_ID_PATTERN, value) else None


def _targets(case: Case, url: str) -> Iterator[ToolRequest]:
    if len(url) > 2048:
        return
    vid = video_id(url)
    if vid:
        yield _request(case, "specialist.youtube_lookup", video_id=vid)
        url = f"https://www.youtube.com/watch?v={vid}"
    yield _request(case, "archive.wayback_index", url=url, limit=5)
    if not vid:
        yield _request(case, "archive.commoncrawl_index", url=url, limit=3)


def archive_seeds(
    case: Case, clues: Iterable[Clue], artifacts: Iterable[Artifact]
) -> Iterator[ToolRequest]:
    for clue in clues:
        if clue.type == "url" and (url := safe_link("", clue.value)):
            yield from _targets(case, url)
        elif clue.type == "video_id" and re.fullmatch(VIDEO_ID_PATTERN, clue.value.strip()):
            yield from _targets(case, f"https://www.youtube.com/watch?v={clue.value.strip()}")
        elif clue.type == "title" and 1 <= len(clue.value.strip()) <= 250:
            value = clue.value.strip().replace("\\", "\\\\").replace('"', '\\"')
            yield _request(case, "archive.ia_search", query=f'title:"{value}"', limit=5)
    link_count = 0
    for artifact in artifacts:
        links = artifact.metadata.get("links")
        if not isinstance(links, list):
            continue
        for link in links:
            url = link.get("url") if isinstance(link, dict) else None
            normalized = safe_link("", url) if isinstance(url, str) else None
            if normalized and (
                video_id(normalized) or urlsplit(normalized).path.lower().endswith(MEDIA_EXTENSIONS)
            ):
                yield from _targets(case, normalized)
                link_count += 1
            if link_count >= 3:
                return


def archive_followups(case: Case, tool: str, result: ToolResult) -> Iterator[ToolRequest]:
    if result.status not in {"ok", "partial"}:
        return
    if tool in {"archive.wayback_index", "archive.commoncrawl_index"}:
        selected = [
            item
            for item in result.items
            if (item.get("kind") == "capture" and item.get("status") in {None, 200})
        ]
        fetch = tool.replace("_index", "_fetch")
        for capture in selected[: 2 if fetch == "archive.wayback_fetch" else 1]:
            yield _request(case, fetch, capture_id=capture["id"])
    elif tool == "specialist.youtube_lookup":
        for lead in result.items:
            vid, url = lead.get("video_id"), lead.get("url")
            if not isinstance(vid, str) or not isinstance(url, str):
                continue
            parts = urlsplit(url)
            if parts.hostname == "web.archive.org" and re.search(
                rf"/https?://wayback-fakeurl\.archive\.org/yt/{re.escape(vid)}$", parts.path
            ):
                yield _request(
                    case,
                    "archive.wayback_index",
                    url=f"http://wayback-fakeurl.archive.org/yt/{vid}",
                    limit=5,
                )
            elif (
                parts.hostname == "archive.org"
                and (
                    match := re.fullmatch(
                        r"/details/([A-Za-z0-9][A-Za-z0-9._-]{0,127})", parts.path
                    )
                )
                and vid in match[1]
            ):
                yield _request(case, "archive.ia_metadata", identifier=match[1])
