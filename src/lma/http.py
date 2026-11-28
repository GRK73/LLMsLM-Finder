import http.client
import ipaddress
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit

import certifi

from lma.errors import LmaError

REDIRECTS = {301, 302, 303, 307, 308}
USER_AGENT = "LostMediaAgent/0.1 (+local public-media investigation)"
SENSITIVE_QUERY_NAMES = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "client_secret",
        "key",
        "password",
        "refresh_token",
        "session",
        "signature",
        "sig",
        "token",
        "x-amz-credential",
        "x-amz-security-token",
        "x-amz-signature",
    }
)


def normal_url(url: str) -> str:
    if len(url) > 24000 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise LmaError("invalid_input", "URL 길이 또는 문자를 확인하세요.")
    try:
        parts = urlsplit(url)
        port = parts.port
        if not parts.hostname or parts.scheme not in {"https", "http"}:
            raise ValueError
        if parts.username is not None or parts.password is not None:
            raise ValueError
        host = parts.hostname.rstrip(".")
        if "%" in host or not host:
            raise ValueError
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host).compressed}]"
        else:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                raise ValueError
        if any(
            key.casefold() in SENSITIVE_QUERY_NAMES
            for key, _ in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=300)
        ):
            raise LmaError(
                "url_credentials",
                "자격 증명이 들어간 URL은 공개 수집에 사용할 수 없습니다.",
                status="blocked",
            )
    except (ValueError, UnicodeError) as exc:
        raise LmaError("invalid_input", "유효한 공개 HTTP(S) URL을 입력하세요.") from exc
    if port is not None:
        host = f"{host}:{port}"
    path = quote(parts.path or "/", safe="/:@-._~!$&'()*+,;=%")
    query = quote(parts.query, safe="/?:@-._~!$&'()*+,;=%")
    return urlunsplit((parts.scheme, host, path, query, ""))


def publicly_routable(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False)
    )


@dataclass(frozen=True)
class Response:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    requests: int = 1


class PublicHttp:
    def __init__(self, timeout: float = 15, redirects: int = 4):
        self.timeout = timeout
        self.redirects = redirects

    def get(
        self,
        url: str,
        limit: int,
        *,
        local_provider: bool = False,
        before_request: Callable[[str], None] | None = None,
        byte_range: tuple[int, int] | None = None,
    ) -> Response:
        target = normal_url(url)
        deadline = time.monotonic() + self.timeout
        for index in range((0 if local_provider else self.redirects) + 1):
            if before_request is not None:
                before_request(target)
            result = self._one(
                target, limit, deadline, allow_local=local_provider, byte_range=byte_range
            )
            if result.status not in REDIRECTS:
                return Response(target, result.status, result.headers, result.body, index + 1)
            location = result.headers.get("location")
            if not location or local_provider:
                break
            target = normal_url(urljoin(target, location))
        raise LmaError("redirect_limit", "리다이렉트 제한에 걸렸습니다.", status="blocked")

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _one(
        self,
        url: str,
        limit: int,
        deadline: float,
        *,
        allow_local: bool,
        byte_range: tuple[int, int] | None,
    ) -> Response:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if not allow_local and parts.port not in {None, 80, 443}:
            raise LmaError(
                "network_scope", "공개 페이지 수집은 기본 웹 포트만 허용합니다.", status="blocked"
            )
        conn = http.client.HTTPConnection(host, port)
        stream = None
        try:
            resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not resolved or (
                not allow_local and any(not publicly_routable(entry[4][0]) for entry in resolved)
            ):
                raise LmaError(
                    "network_scope", "공개 인터넷 주소만 조회할 수 있습니다.", status="blocked"
                )
            last_error = None
            for address in dict.fromkeys(info[4][0] for info in resolved):
                try:
                    # Connect to the exact inspected address. TLS still verifies the original host.
                    conn.sock = socket.create_connection((address, port), self._remaining(deadline))
                    break
                except OSError as exc:
                    last_error = exc
            if conn.sock is None:
                raise last_error or OSError("No address available")
            if parts.scheme == "https":
                conn.sock.settimeout(self._remaining(deadline))
                context = ssl.create_default_context()
                context.load_verify_locations(cafile=certifi.where())
                conn.sock = context.wrap_socket(conn.sock, server_hostname=host)
            route = urlunsplit(("", "", parts.path, parts.query, ""))
            conn.sock.settimeout(self._remaining(deadline))
            request_headers = {
                "Host": parts.netloc,
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if byte_range:
                request_headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
            conn.request("GET", route, headers=request_headers)
            stream = http.client.HTTPResponse(conn.sock)
            stream.begin()
            headers = {key.casefold(): value for key, value in stream.headers.items()}
            if not 200 <= stream.status < 300:
                return Response(url, stream.status, headers, b"")
            if byte_range and stream.status != 206:
                raise LmaError(
                    "range_ignored", "공급자가 요청한 바이트 범위를 반환하지 않았습니다."
                )
            encoding = headers.get("content-encoding", "identity").casefold()
            if encoding != "identity" and not (
                byte_range and stream.status == 206 and encoding == "gzip"
            ):
                raise LmaError("encoding_unsupported", "압축 응답 형식을 읽을 수 없습니다.")
            length = headers.get("content-length", "")
            if length.isdecimal() and int(length) > limit:
                raise LmaError("size_limit", "응답이 설정한 크기 제한을 초과했습니다.")
            body = bytearray()
            while len(body) <= limit:
                conn.sock.settimeout(self._remaining(deadline))
                chunk = stream.read1(min(65536, limit + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) > limit:
                raise LmaError("size_limit", "응답이 설정한 크기 제한을 초과했습니다.")
            if length.isdecimal() and int(length) != len(body):
                raise LmaError("truncated_response", "응답 본문 길이가 일치하지 않습니다.")
            return Response(url, stream.status, headers, bytes(body))
        except ssl.SSLCertVerificationError as exc:
            raise LmaError(
                "tls_verify_failed", "출처의 TLS 인증서를 검증할 수 없습니다.", status="blocked"
            ) from exc
        except TimeoutError as exc:
            raise LmaError(
                "timeout", "공개 출처 응답 시간이 초과되었습니다.", retryable=True
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise LmaError("network_error", "출처에 연결하거나 응답을 읽을 수 없습니다.") from exc
        finally:
            if stream is not None:
                stream.close()
            conn.close()
