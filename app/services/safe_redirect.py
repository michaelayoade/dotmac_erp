"""Single place that validates return addresses.

A return address (``next``, ``return_to``, a referer) is accepted only as a
same-site path: one leading ``/``, no backslash, no control characters and no
surrounding whitespace. An absolute address on the current origin is reduced to
its path, query and fragment, and the result must pass the same check.
Percent-encoded input is returned as received.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

DEFAULT_RETURN_PATH = "/"
MAX_RETURN_LENGTH = 2048
_DEFAULT_PORTS = {80, 443}


def _has_forbidden_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_same_site_path(value: str) -> bool:
    if not value.startswith("/") or value.startswith("//"):
        return False
    if "\\" in value or _has_forbidden_chars(value) or value != value.strip():
        return False
    if len(value) > MAX_RETURN_LENGTH:
        return False
    # One decoding pass over the path part only, to refuse encoded prefixes.
    path_part = value.split("?", 1)[0].split("#", 1)[0]
    decoded = unquote(path_part)
    return not (
        decoded.startswith("//") or "\\" in decoded or _has_forbidden_chars(decoded)
    )


def _normalised_port(port: int | None) -> int | None:
    return None if port in _DEFAULT_PORTS else port


def _same_origin(
    scheme: str,
    hostname: str | None,
    port: int | None,
    host: str | None,
    host_port: int | None,
) -> bool:
    if scheme not in ("http", "https") or not hostname or not host:
        return False
    if hostname.lower() != host.lower():
        return False
    # A default port (80/443) is treated as unspecified so that a public
    # https address matches a request seen behind a proxy as plain http.
    return _normalised_port(port) == _normalised_port(host_port)


def safe_return_path(
    value: str | None,
    default: str = DEFAULT_RETURN_PATH,
    *,
    host: str | None = None,
    port: int | None = None,
) -> str:
    """Return ``value`` if it is a safe same-site path, otherwise ``default``.

    ``host`` and ``port`` describe the current request URL and are only needed
    to recognise an absolute address on the current origin; without ``host``,
    absolute addresses are refused.
    """
    if not value or _has_forbidden_chars(value) or value != value.strip():
        return default
    if value.startswith("/"):
        return value if _is_same_site_path(value) else default
    if not host or "\\" in value:
        return default
    try:
        parts = urlsplit(value)
        value_port = parts.port
    except ValueError:
        return default
    if not _same_origin(parts.scheme.lower(), parts.hostname, value_port, host, port):
        return default
    reduced = parts.path or "/"
    if parts.query:
        reduced = f"{reduced}?{parts.query}"
    if parts.fragment:
        reduced = f"{reduced}#{parts.fragment}"
    return reduced if _is_same_site_path(reduced) else default
