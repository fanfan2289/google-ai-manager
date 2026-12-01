"""Request guards for the local dashboard API (pure, offline-tested).

The backend listens on 127.0.0.1, but a web page can still reach it through DNS rebinding: an
attacker's domain is re-resolved to 127.0.0.1, so the browser sends ``Host: evil.example:8765``
together with a matching ``Origin``. Comparing Origin with Host alone therefore lets it through.

``host_allowed`` pins the Host header to the loopback names (plus an explicitly configured listen
host) on the server's own port; ``cross_origin`` refuses browser requests from any other page.
"""

from __future__ import annotations

import urllib.parse

LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "[::]"})


def _split_host(value: str) -> tuple[str, int | None] | None:
    """``"name:port"`` → (name, port); ``None`` when malformed. IPv6 stays bracketed."""
    value = (value or "").strip().lower()
    if not value or any(c in value for c in "/\\@ \t?#"):
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        name, rest = value[: end + 1], value[end + 1:]
    else:
        name, sep, port = value.partition(":")
        rest = f":{port}" if sep else ""
    if not rest:
        return name, None
    if not rest.startswith(":") or not rest[1:].isdigit():
        return None
    return name, int(rest[1:])


def allowed_names(listen_host: str | None = None) -> frozenset[str]:
    """Loopback names, plus the configured listen host when it is a concrete address."""
    extra = (listen_host or "").strip().lower()
    if ":" in extra and not extra.startswith("["):
        extra = f"[{extra}]"
    if extra in WILDCARD_HOSTS:
        return LOOPBACK_NAMES
    return LOOPBACK_NAMES | {extra}


def host_allowed(host_header: str | None, port: int, listen_host: str | None = None) -> bool:
    """True when the Host header names this server via loopback (or the configured listen host)."""
    parsed = _split_host(host_header or "")
    if parsed is None:
        return False
    name, hport = parsed
    if name not in allowed_names(listen_host):
        return False
    return (hport if hport is not None else 80) == port


def cross_origin(origin_header: str | None, host_header: str | None) -> bool:
    """Browsers attach Origin to cross-site requests; accept only our own page (or no Origin)."""
    if not origin_header:  # desktop shell / CLI clients (urllib) send no Origin
        return False
    host = (host_header or "").strip().lower()
    parsed = urllib.parse.urlparse(origin_header.strip())
    if parsed.scheme not in ("http", "https"):
        return True  # "null" (sandboxed iframe, file://) and other schemes
    return not host or parsed.netloc.lower() != host
