"""Shared helpers for Zuul MCP server."""

import asyncio
import concurrent.futures
import json
import logging
import re
import ssl
import time as _time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, urlparse

import httpx
from mcp.server.mcpserver import Context

from .auth import kerberos_auth
from .config import Config

log = logging.getLogger("zuul-mcp")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


@dataclass
class AppContext:
    """Shared application state injected via MCPServer lifespan."""

    client: httpx.AsyncClient
    log_client: httpx.AsyncClient
    config: Config
    _auth_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _auth_generation: int = field(default=0, repr=False)
    grep_executor: concurrent.futures.ThreadPoolExecutor | None = field(default=None, repr=False)


def require_context(ctx: Context | None) -> Context:
    """Validate the context injected by MCP before resolving a prompt or resource."""
    if ctx is None:
        raise ValueError("MCP request context is required")
    return ctx


def app(ctx: Context) -> AppContext:
    """Extract AppContext from the MCP request context."""
    return cast("AppContext", ctx.request_context.lifespan_context)


def tenant(ctx: Context, t: str) -> str:
    """Resolve tenant name, falling back to default."""
    resolved = t or app(ctx).config.default_tenant
    if not resolved:
        raise ValueError("tenant is required (no ZUUL_DEFAULT_TENANT set)")
    return resolved


def safepath(value: str) -> str:
    """Sanitize a user-supplied value for use in a URL path.

    Preserves slashes (needed for Zuul project names like org/repo)
    but rejects path traversal attempts.
    """
    if ".." in value.split("/"):
        raise ValueError(f"Invalid path segment: {value!r}")
    return quote(value, safe="/")


async def api(ctx: Context, path: str, params: dict | None = None) -> Any:
    """Make an authenticated GET request to the Zuul API.

    Retries once on 500/503 (transient server errors, LB hiccups) and
    re-authenticates via Kerberos on 401.
    """
    a = app(ctx)
    # Use an absolute URL so deployments behind a sub-path (e.g. /zuul/) work.
    # A path-absolute reference like "/api/..." would strip any prefix from
    # base_url during httpx URL resolution (RFC 3986 §5.2).
    url = f"{a.config.base_url}/api{path}"

    for attempt in range(2):
        resp = await a.client.get(url, params=params)

        # Re-authenticate if the session expired (Kerberos only).
        # Note: 302 is never seen here because client uses follow_redirects=True;
        # httpx follows the OIDC redirect chain and we see the final 401.
        if resp.status_code == 401 and a.config.use_kerberos:
            gen = a._auth_generation
            async with a._auth_lock:
                if a._auth_generation == gen:
                    log.info("Session expired, re-authenticating via Kerberos")
                    await kerberos_auth(a.client, a.config.base_url)
                    a._auth_generation += 1
            resp = await a.client.get(url, params=params)

        # Retry once on 500/503 (transient server errors, LB hiccups).
        if resp.status_code in (500, 503) and attempt == 0:
            log.info("API returned %d for %s, retrying in 2s", resp.status_code, path)
            await asyncio.sleep(2)
            continue

        break

    resp.raise_for_status()
    try:
        return resp.json()
    except json.JSONDecodeError as exc:
        ct = resp.headers.get("content-type", "")
        raise ValueError(f"API returned non-JSON response (content-type: {ct})") from exc


async def _api_mutate(ctx: Context, method: str, path: str, body: dict | None = None) -> Any:
    """Shared logic for POST/DELETE with Kerberos re-auth and 500/503 retry.

    All write tools declare idempotent_hint=True, so transient 503 from
    load balancers can safely be retried (same pattern as api() for GET).

    Uses follow_redirects=False to prevent POST→GET conversion on 302
    redirects (HTTP spec converts POST to GET on 301/302/303). An OIDC
    redirect on a write request means the session expired — we trigger
    re-auth and retry the original method with body intact.
    """
    a = app(ctx)
    if a.config.read_only:
        raise ValueError("Write operations disabled (ZUUL_READ_ONLY=true)")
    url = f"{a.config.base_url}/api{path}"

    async def _send():
        if method == "POST":
            return await a.client.post(url, json=body, follow_redirects=False)
        return await a.client.delete(url, follow_redirects=False)

    for attempt in range(2):
        resp = await _send()

        # 302/301/303 = OIDC redirect (session expired). Don't follow —
        # httpx would convert POST to GET, losing the request body.
        # 401 = direct auth challenge from the endpoint.
        # Both cases trigger Kerberos re-auth and retry.
        if resp.status_code in (301, 302, 303, 401) and a.config.use_kerberos:
            gen = a._auth_generation
            async with a._auth_lock:
                if a._auth_generation == gen:
                    log.info("Session expired, re-authenticating via Kerberos")
                    await kerberos_auth(a.client, a.config.base_url)
                    a._auth_generation += 1
            resp = await _send()

        if resp.status_code in (500, 503) and attempt == 0:
            log.info("API returned %d for %s %s, retrying in 2s", resp.status_code, method, path)
            await asyncio.sleep(2)
            continue
        break

    resp.raise_for_status()
    if not resp.text:
        return {}
    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        ct = resp.headers.get("content-type", "")
        raise ValueError(f"API returned non-JSON response (content-type: {ct})") from exc
    # Zuul write endpoints may return a bare boolean or integer.
    # Normalize to dict so callers can safely use **result.
    if not isinstance(data, dict):
        return {"raw_response": data}
    return data


async def api_post(ctx: Context, path: str, body: dict) -> Any:
    """Make an authenticated POST request to the Zuul API."""
    return await _api_mutate(ctx, "POST", path, body)


async def api_delete(ctx: Context, path: str) -> Any:
    """Make an authenticated DELETE request to the Zuul API."""
    return await _api_mutate(ctx, "DELETE", path)


_MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_FETCH_BYTES = 20 * 1024 * 1024  # 20 MB (for JSON log files)
_STREAM_DEADLINE_SECS = 300  # 5 minutes total streaming deadline


def pick_client(a: AppContext, url: str) -> httpx.AsyncClient:
    """Pick the right HTTP client based on log host vs API host."""
    api_host = urlparse(a.config.base_url).hostname
    log_host = urlparse(url).hostname
    return a.client if log_host == api_host else a.log_client


async def _stream_response(
    a: AppContext,
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
) -> tuple[httpx.Response, bool]:
    """Core streaming function with size limit and Kerberos re-auth.

    Single implementation backing both ``fetch_log_url`` (returns Response)
    and ``stream_log`` (returns bytes + truncated flag).

    Returns:
        Tuple of (response, truncated). Does not raise on 404 — callers
        should check ``response.status_code``.
    """
    scheme = urlparse(url).scheme
    if scheme not in ("http", "https"):
        raise ValueError(f"Invalid URL scheme: {scheme!r}")
    http = pick_client(a, url)

    async def _fetch() -> tuple[httpx.Response, bool]:
        chunks: list[bytes] = []
        size = 0
        truncated = False
        deadline = _time.monotonic() + _STREAM_DEADLINE_SECS
        # Use a longer read timeout for streaming — the client-level timeout
        # (default 30s) is too short for large logs.  The deadline timer above
        # caps total transfer time independently.
        stream_timeout = httpx.Timeout(
            connect=30.0, read=_STREAM_DEADLINE_SECS, write=30.0, pool=30.0
        )
        async with http.stream(
            "GET", url, follow_redirects=True, headers=headers, timeout=stream_timeout
        ) as resp:
            status = resp.status_code
            hdrs = resp.headers
            req = resp.request
            if status != 404:
                async for chunk in resp.aiter_bytes():
                    if _time.monotonic() > deadline:
                        truncated = True
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        overshoot = size - max_bytes
                        chunks.append(chunk[: len(chunk) - overshoot])
                        truncated = True
                        break
                    chunks.append(chunk)
        # aiter_bytes() already applies Content-Encoding. Rebuild the decoded
        # representation and let HTTPX recalculate the bounded content length.
        decoded_headers = [
            (key, value)
            for key, value in hdrs.multi_items()
            if key.lower() not in ("content-encoding", "content-length")
        ]
        return httpx.Response(
            status_code=status, headers=decoded_headers, content=b"".join(chunks), request=req
        ), truncated

    resp, truncated = await _fetch()

    # Re-authenticate on 401 (Kerberos only, API client only)
    if resp.status_code == 401 and a.config.use_kerberos and http is a.client:
        gen = a._auth_generation
        async with a._auth_lock:
            if a._auth_generation == gen:
                log.info("Session expired, re-authenticating via Kerberos")
                await kerberos_auth(a.client, a.config.base_url)
                a._auth_generation += 1
        resp, truncated = await _fetch()

    return resp, truncated


async def fetch_log_url(
    a: AppContext, url: str, *, max_bytes: int = _MAX_FETCH_BYTES
) -> httpx.Response:
    """Fetch a log URL with streaming size limit and Kerberos re-auth.

    Downloads up to max_bytes (default 20 MB) via streaming to prevent
    unbounded memory consumption from large log files. A byte or time limit
    sets response.extensions["truncated"] even if the prefix looks complete.
    """
    try:
        resp, truncated = await _stream_response(a, url, max_bytes=max_bytes)
    except httpx.DecodingError:
        # Corrupted gzip — retry without compression so the server
        # sends raw bytes instead of a broken Content-Encoding: gzip.
        log.info("DecodingError fetching %s, retrying without compression", url)
        try:
            resp, truncated = await _stream_response(
                a, url, max_bytes=max_bytes, headers={"Accept-Encoding": "identity"}
            )
        except httpx.DecodingError:
            # Server ignored Accept-Encoding: identity and sent corrupt
            # Content-Encoding: gzip again.  Re-raise so callers can
            # fall back to text-based diagnosis.
            log.warning("DecodingError persists after identity retry for %s", url)
            raise
    if truncated:
        resp.extensions["truncated"] = True
    return resp


async def stream_log(a: AppContext, url: str) -> tuple[bytes, bool]:
    """Stream a log file with Kerberos re-auth, size-limited to 10 MB.

    On corrupted gzip (DecodingError), retries with Accept-Encoding: identity
    so the server sends raw bytes instead of broken Content-Encoding: gzip.

    Returns:
        Tuple of (content_bytes, truncated_bool).

    Raises:
        httpx.HTTPStatusError: on non-404 HTTP errors
        FileNotFoundError: when the log file returns 404
    """
    try:
        resp, truncated = await _stream_response(a, url, max_bytes=_MAX_LOG_BYTES)
    except httpx.DecodingError:
        log.info("DecodingError streaming %s, retrying without compression", url)
        try:
            resp, truncated = await _stream_response(
                a, url, max_bytes=_MAX_LOG_BYTES, headers={"Accept-Encoding": "identity"}
            )
        except httpx.DecodingError:
            log.warning("DecodingError persists after identity retry for %s", url)
            raise
    if resp.status_code == 404:
        raise FileNotFoundError(url)
    if resp.status_code >= 400:
        resp.raise_for_status()
    return resp.content, truncated


def error(msg: str) -> str:
    """Return a JSON-encoded error message."""
    return json.dumps({"error": msg})


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    if "\x1b" not in text:
        return text
    return _ANSI_RE.sub("", text)


_ZUUL_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? \| \S+ \| ")


def strip_zuul_timestamp(line: str, *, limit: int | None = None) -> str:
    """Remove the leading Zuul timestamp and host without copying a discarded suffix."""
    match = _ZUUL_TS_RE.match(line)
    start = match.end() if match else 0
    return line[start:] if limit is None else line[start : start + limit]


_ZUUL_URL_RE = re.compile(r"/t/([^/]+)/(build|buildset)/([^/?#]+)")
_ZUUL_CHANGE_URL_RE = re.compile(r"/t/([^/]+)/status/change/([^/?#]+)")
# Single-tenant URLs without /t/<tenant>/ prefix
_ZUUL_SINGLE_TENANT_RE = re.compile(r"/(build|buildset)/([^/?#]+)")


def parse_zuul_url(url: str) -> tuple[str, str, str] | None:
    """Parse a Zuul web URL into (tenant, resource_type, id).

    Supports build, buildset, and change status URLs, including
    single-tenant deployments without the ``/t/<tenant>/`` prefix
    (returns empty tenant, resolved via ZUUL_DEFAULT_TENANT).

    Examples::

        parse_zuul_url("https://zuul.example.com/t/tenant/build/abc123")
        # -> ("tenant", "build", "abc123")

        parse_zuul_url("https://zuul.example.com/zuul/t/t1/buildset/def456")
        # -> ("t1", "buildset", "def456")

        parse_zuul_url("https://zuul.example.com/t/t1/status/change/12345,abc")
        # -> ("t1", "change", "12345,abc")

        parse_zuul_url("https://zuul.example.com/build/abc123")
        # -> ("", "build", "abc123")  # tenant resolved from ZUUL_DEFAULT_TENANT
    """
    m = _ZUUL_URL_RE.search(url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = _ZUUL_CHANGE_URL_RE.search(url)
    if m:
        return m.group(1), "change", m.group(2)
    # Single-tenant URLs (no /t/ prefix)
    m = _ZUUL_SINGLE_TENANT_RE.search(url)
    if m:
        return "", m.group(1), m.group(2)
    return None


def is_ssl_error(exc: httpx.ConnectError) -> bool:
    """Check if a ConnectError was caused by an SSL/TLS failure.

    Inspects the exception cause chain instead of string-matching the
    message, which avoids false positives (e.g. hostnames containing
    "ssl") and is stable across httpx/httpcore versions.

    The chain is: httpx.ConnectError -> httpcore.ConnectError -> ssl.SSLError.
    """
    cause = exc.__cause__
    if cause is None:
        return False
    inner = getattr(cause, "__context__", None) or getattr(cause, "__cause__", None)
    return isinstance(inner, ssl.SSLError)


def _sanitize_url(url: str) -> str:
    """Strip userinfo (credentials) from a URL for safe display."""
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        safe = parsed._replace(netloc=parsed.hostname or "")
        if parsed.port:
            safe = safe._replace(netloc=f"{parsed.hostname}:{parsed.port}")
        return safe.geturl()
    return url


def clean(d: dict) -> dict:
    """Remove None, empty string, and empty list values to save tokens."""
    return {k: v for k, v in d.items() if v is not None and v != "" and v != []}


def parse_iso_timestamp(ts_str: str) -> datetime | None:
    """Parse ISO 8601 timestamp string to timezone-aware datetime.

    Handles formats like:
        - "2026-04-18T00:00:00Z"
        - "2026-04-18T00:00:00+00:00"
        - "2026-04-18T14:30:00"

    Returns None if parsing fails.
    """
    if not ts_str:
        return None
    try:
        # Replace 'Z' with '+00:00' for fromisoformat compatibility
        normalized = ts_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        # If no timezone info, assume UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, AttributeError):
        return None
