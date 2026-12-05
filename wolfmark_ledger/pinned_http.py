"""HTTP(S) GET that only follows redirects within the requested URL's origin.

The default opener follows a redirect to any http, https or ftp address, so
whoever controls a registered page's response could point the fetch at another
host and have that body parsed and published. Here the origin (scheme, host,
port) of the first request is recorded once, and every redirect is compared
with it before the next request is built; a mismatch ends the fetch without
contacting the new address. Only the http and https handlers are installed.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(request: urllib.request.Request) -> Optional[tuple[str, str, int]]:
    """(scheme, host, port) the opener would connect to, or None if unusable.

    Read from the ``Request`` itself, so the comparison uses the same host
    string urllib hands to ``http.client``.
    """
    scheme = (request.type or "").lower()
    host = request.host or ""
    if scheme not in _DEFAULT_PORTS or not host or "@" in host:
        return None
    try:
        parts = urllib.parse.urlsplit("//" + host)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    return scheme, parts.hostname.lower(), port or _DEFAULT_PORTS[scheme]


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, origin: tuple[str, str, int]):
        self._origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(new) != self._origin:
            fp.close()
            # The refused location is attacker-chosen; keep it out of the error.
            raise urllib.error.HTTPError(req.full_url, code,
                                         "redirect leaves the registered origin",
                                         headers, None)
        return new


def urlopen(request: urllib.request.Request | str, *, timeout: float):
    """Open ``request`` following only redirects that keep its origin."""
    if not isinstance(request, urllib.request.Request):
        request = urllib.request.Request(request)
    origin = _origin(request)
    if origin is None:
        raise urllib.error.URLError("only an http(s) URL with a plain host can be fetched")
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
                    urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), _SameOriginRedirects(origin),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    response = opener.open(request, timeout=timeout)
    if _origin(urllib.request.Request(response.geturl())) != origin:
        response.close()
        raise urllib.error.URLError("response came from outside the registered origin")
    return response
