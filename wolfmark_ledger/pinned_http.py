from __future__ import annotations

from http.client import IncompleteRead
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .deadline_http import urlopen as _deadline_urlopen


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(str(url))
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL must have an HTTP or HTTPS origin")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL must not include credentials")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL has an invalid port") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parts.hostname.lower(), port


class _NoReadResponse:
    def __init__(self, response):
        self.response = response

    def read(self, *args, **kwargs):
        return b""

    def close(self):
        return self.response.close()

    def __getattr__(self, name):
        return getattr(self.response, name)


class _OriginBoundRedirectHandler(HTTPRedirectHandler):
    def __init__(self, registered_origin: tuple[str, str, int]):
        super().__init__()
        self.registered_origin = registered_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target_origin = _origin(newurl)
        except ValueError:
            target_origin = None
        if target_origin != self.registered_origin:
            error = HTTPError(
                req.full_url, code, "redirect left the registered origin", headers,
                BytesIO())
            error.close()
            raise error
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        try:
            return super().http_error_302(req, _NoReadResponse(fp), code, msg, headers)
        finally:
            fp.close()

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def open_pinned(request_or_url: Request | str, *, timeout: float,
                total_timeout: bool = False):
    request = request_or_url if isinstance(request_or_url, Request) else Request(str(request_or_url))
    registered_origin = _origin(request.full_url)
    handlers = (_OriginBoundRedirectHandler(registered_origin),)
    if total_timeout:
        return _deadline_urlopen(request, timeout=timeout, handlers=handlers)
    return build_opener(*handlers).open(request, timeout=timeout)


def read_limited(response, max_bytes: int) -> bytes:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("response size limit must be a non-negative integer")
    data = bytearray()
    while len(data) <= max_bytes:
        remaining = max_bytes + 1 - len(data)
        chunk = response.read(min(64 * 1024, remaining))
        if not chunk:
            headers = getattr(response, "headers", None)
            content_length = headers.get("Content-Length") if headers is not None else None
            if content_length is not None:
                try:
                    declared = int(content_length)
                except (TypeError, ValueError) as exc:
                    raise ValueError("response has an invalid Content-Length") from exc
                if declared < 0:
                    raise ValueError("response has an invalid Content-Length")
                if len(data) < declared:
                    raise IncompleteRead(bytes(data), declared - len(data))
            return bytes(data)
        data.extend(chunk)
    raise ValueError(f"response exceeds the size cap ({max_bytes} bytes)")
