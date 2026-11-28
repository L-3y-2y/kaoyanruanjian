"""Origin / Referer guard for state-changing requests (CSRF defence in depth).

`SameSite=Lax` already blocks the classic cross-site form POST, so this layer
is NOT the only thing standing between an attacker page and `/api/answer`. It
exists because SameSite has two blind spots that do not depend on the browser
being well behaved:

  1. **Same-site subdomains** — Lax treats `blog.example.com` as the same site
     as `app.example.com`, so any XSS or user content on a sibling subdomain
     can POST to the app with cookies attached. An Origin whitelist keyed on
     the exact host stops that.
  2. **Old / non-conforming clients** — anything that ignores SameSite still
     gets checked here.

Policy (only browsers send these headers, and only they carry ambient cookies,
so an absent header is not a bypass in practice):

  GET / HEAD / OPTIONS           -> always pass (no state change).
  Origin present                 -> its host:port must be allowed.
  Origin absent, Referer present -> Referer's host:port must be allowed
                                    (Safari omits Origin on some same-origin
                                    POSTs, so this fallback is required).
  Both absent                    -> pass. curl, the self-check script and any
                                    server-to-server call never send them and
                                    have no cookies to abuse.

Allowed host:port = the request's own `Host`, `ALLOWED_ORIGINS` (default: the
Vite dev servers), plus any loopback origin when the request itself arrived
over loopback (so a dev server that falls back to :5174 keeps working).
`X-Forwarded-Host` is only honoured when `TRUST_FORWARDED_HOST=1`: a client can
set that header itself, so trusting it by default would let anyone widen the
whitelist. Behind a proxy that passes `Host` through (the normal setup) it is
not needed at all.

The comparison is on host:port, not on scheme: an `http://example.com` page
posting to `https://example.com` is the same origin for CSRF purposes, and
`localhost` vs `127.0.0.1` are deliberately NOT unified (they are different
hosts for cookies too).
"""

import json
import os
from urllib.parse import urlsplit

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_ALLOWED = "http://localhost:5173,http://127.0.0.1:5173"
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

_REJECT_BODY = json.dumps({"detail": "跨站请求被拒绝"}, ensure_ascii=False).encode("utf-8")
# Upper bound on how much of a rejected request body we are willing to read.
_MAX_DRAIN = 1 << 20


def norm_netloc(value):
    """`http://Example.com:443/a/b` -> `example.com`. None means "not usable".

    Default ports are dropped so that `Host: example.com:443` (set by some
    proxies) still matches an `Origin: https://example.com` that omits it.
    """
    if not value:
        return None
    value = value.strip()
    # Origin: null  = sandboxed iframe / file:// — no host to trust.
    if not value or value == "null":
        return None
    if "://" not in value and not value.startswith("//"):
        value = "//" + value
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:  # malformed port, unbalanced brackets, ...
        return None
    if not host:
        return None
    host = host.rstrip(".").lower()
    if ":" in host:  # IPv6 literal, keep it bracketed so the port stays unambiguous
        host = f"[{host}]"
    if port in (None, 80, 443):
        return host
    return f"{host}:{port}"


def host_of(netloc):
    """`example.com:8080` -> `example.com`; `[::1]:8000` -> `::1`."""
    if not netloc:
        return ""
    if netloc.startswith("["):
        return netloc[1:netloc.find("]")] if "]" in netloc else netloc[1:]
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


def env_origins():
    raw = os.getenv("ALLOWED_ORIGINS", DEFAULT_ALLOWED)
    return {n for n in (norm_netloc(part) for part in raw.split(",")) if n}


def allowed_netlocs(host_header, forwarded_host=None, extra=()):
    """Everything this particular request may legitimately come from."""
    allowed = set(env_origins())
    for value in extra:
        norm = norm_netloc(value)
        if norm:
            allowed.add(norm)
    if host_header:
        norm = norm_netloc(host_header)
        if norm:
            allowed.add(norm)
    if forwarded_host:
        # Proxies append rather than replace; the last hop is the trusted one.
        norm = norm_netloc(forwarded_host.split(",")[-1])
        if norm:
            allowed.add(norm)
    return allowed


def source_allowed(source, allowed, request_host=""):
    netloc = norm_netloc(source)
    if not netloc:
        return False
    if netloc in allowed:
        return True
    # Local development only: any loopback origin is fine when the request
    # itself arrived on loopback. Nothing routable can live on 127.0.0.1.
    return request_host in LOOPBACK and host_of(netloc) in LOOPBACK


class OriginGuard:
    """Pure-ASGI middleware — no body buffering, no per-request task group."""

    def __init__(self, app, extra_origins=(), trust_forwarded=None):
        self.app = app
        self.extra = tuple(extra_origins or ())
        if trust_forwarded is None:
            trust_forwarded = os.getenv("TRUST_FORWARDED_HOST", "0") == "1"
        self.trust_forwarded = bool(trust_forwarded)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = {}
            for key, value in scope.get("headers", ()):
                headers[key.decode("latin-1").lower()] = value.decode("latin-1")
            source = headers.get("origin") or headers.get("referer")
            if source:
                host = headers.get("host", "")
                forwarded = headers.get("x-forwarded-host") if self.trust_forwarded else None
                allowed = allowed_netlocs(host, forwarded, self.extra)
                if not source_allowed(source, allowed, host_of(norm_netloc(host))):
                    await self._reject(receive, send)
                    return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(receive, send):
        """Drain the body, then refuse, then close.

        Answering a POST without reading its body leaves unread bytes in the
        socket; the server's RST can then discard the 403 and the client reports
        a connection abort (WinError 10053) instead of the rejection. Observed
        exactly that in the end-to-end check, so drain first and ask for a close.
        """
        drained = 0
        while drained < _MAX_DRAIN:
            message = await receive()
            if message.get("type") != "http.request" or not message.get("more_body"):
                break
            drained += len(message.get("body", b""))
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(_REJECT_BODY)).encode("latin-1")),
                (b"x-blocked-by", b"origin-guard"),
                (b"connection", b"close"),
            ],
        })
        await send({"type": "http.response.body", "body": _REJECT_BODY})
