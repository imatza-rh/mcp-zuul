"""Shared helpers for Zuul MCP server."""

import asyncio
import concurrent.futures
import json
import logging
import re
import secrets
import ssl
import time as _time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, cast
from urllib.parse import quote, urlparse

import httpx
from anyio import CancelScope
from mcp.server.mcpserver import Context

from . import auth
from .auth import kerberos_auth
from .config import Config, http_origin
from .log_work import LogCapacity, log_step, read_timeout, remaining_log_time

log = logging.getLogger("zuul-mcp")

# Keep login backoff independent of the HTTP retry delay in tests.
_login_sleep = asyncio.sleep
_CLOSE_TIMEOUT = 2.0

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
    _read_retries: deque[float] = field(default_factory=deque, repr=False)
    log_capacity: LogCapacity = field(init=False, repr=False)
    _login_pending: bool = field(init=False, repr=False)
    _login_failures: int = field(default=0, init=False, repr=False)
    _last_login_timed_out: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.log_capacity = LogCapacity(self.config)
        self._login_pending = self.config.use_kerberos

    async def ensure_authenticated(self, *, challenge: int | None = None) -> None:
        """Serialize first login and refresh. Never expose an unverified session."""
        if challenge is None and not self._login_pending:
            return

        failures = self._login_failures
        deadline = asyncio.get_running_loop().time() + min(
            self.config.timeout, remaining_log_time()
        )
        async with read_timeout(deadline), self._auth_lock:
            refresh = challenge is not None and challenge == self._auth_generation
            if not refresh and not self._login_pending:
                return
            # Waiters and late challenges share the result of the same exchange.
            if failures != self._login_failures or (challenge is not None and not refresh):
                if self._last_login_timed_out:
                    raise httpx.TimeoutException("Kerberos login deadline exceeded")
                raise ValueError("Kerberos authentication failed. Retry the request.")
            if asyncio.get_running_loop().time() >= deadline:
                raise httpx.TimeoutException("Kerberos login deadline exceeded")
            if refresh:
                # Invalidate the challenged generation even if refresh is cancelled.
                self._auth_generation += 1
                self._login_pending = True
                log.info("Session expired, re-authenticating via Kerberos")
            try:
                await self._login(attempts=1 if refresh else 3)
                if asyncio.get_running_loop().time() >= deadline:
                    raise httpx.TimeoutException("Kerberos login deadline exceeded")
                self._login_pending = False
            finally:
                if self._login_pending:
                    # Discard late credentials, but distinguish expiry from rejection for waiters.
                    self._last_login_timed_out = asyncio.get_running_loop().time() >= deadline
                    self._login_failures += 1
                    self.client.cookies.clear()
                    self.client.headers.pop("authorization", None)

    async def _login(self, *, attempts: int) -> None:
        for attempt in range(attempts):
            try:
                await kerberos_auth(self.client, self.config.base_url)
                return
            except (
                auth.TransientAuthError,
                httpx.NetworkError,
                httpx.TimeoutException,
                httpx.RemoteProtocolError,
            ) as exc:
                if isinstance(exc, httpx.ConnectError) and is_ssl_error(exc):
                    raise ValueError(
                        "SSL certificate verification failed during Kerberos authentication. "
                        "Check the server certificate and trusted CA configuration."
                    ) from None
                if attempt + 1 == attempts:
                    if isinstance(exc, httpx.RemoteProtocolError):
                        raise httpx.RemoteProtocolError(
                            "Kerberos authentication unavailable"
                        ) from None
                    raise ValueError(
                        "Kerberos authentication unavailable. Retry the request."
                    ) from None
                log.warning("Temporary Kerberos failure (%s), retrying", type(exc).__name__)
                await _login_sleep(0.5 * 2**attempt)
            except Exception:
                # Authentication errors can include signed redirects, tickets or OIDC state.
                raise ValueError(
                    "Kerberos authentication failed. Check your ticket with klist or run kinit."
                ) from None

    def allow_read_retry(self, now: float) -> bool:
        """Allow one full 20-build batch of transient retries per rolling minute.

        This runs without an await on the lifespan's event loop. First attempts,
        authentication challenges and writes do not consume read retry slots.
        """
        while self._read_retries and self._read_retries[0] <= now - 60:
            self._read_retries.popleft()
        if len(self._read_retries) >= 20:
            return False
        self._read_retries.append(now)
        return True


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


class _ClosingStream(httpx.AsyncByteStream):
    """Protect both HTTPX's automatic EOF close and our early close."""

    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def _close(self) -> None:
        try:
            async with asyncio.timeout(_CLOSE_TIMEOUT):
                await self._stream.aclose()
        except TimeoutError:
            raise httpx.TimeoutException("Response close timed out") from None

    async def aclose(self) -> None:
        # HTTPX marks a response closed before awaiting its stream. A second
        # response.aclose() cannot complete a cancelled first attempt.
        task = asyncio.create_task(self._close())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Only a cancelled caller needs a shield from recurring AnyIO
            # cancellation. Preserve that cancellation even if closing fails.
            with CancelScope(shield=True):
                drain = asyncio.gather(task, return_exceptions=True)
                while not drain.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(drain)
            raise


@dataclass
class _ReadRetry:
    """One transient retry shared by all attempts at a single logical GET."""

    app: AppContext
    deadline: float
    used: bool = False

    def check_deadline(self) -> None:
        # Ready transports can complete without yielding to asyncio's timers.
        remaining_log_time()
        if asyncio.get_running_loop().time() >= self.deadline:
            raise httpx.TimeoutException("Read deadline exceeded")

    def claim(self) -> bool:
        self.check_deadline()
        if self.used or not self.app.allow_read_retry(_time.monotonic()):
            return False
        self.used = True
        return True

    @asynccontextmanager
    async def open(
        self,
        client: httpx.AsyncClient,
        url: str | httpx.URL,
        *,
        params: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        follow_redirects: bool,
        retry_disconnect: bool = True,
        method: Literal["GET", "HEAD"] = "GET",
    ) -> AsyncIterator[httpx.Response]:
        """Retry only a disconnect while awaiting the original GET's headers."""
        while True:
            self.check_deadline()
            if client is self.app.client and self.app._login_pending:
                await self.app.ensure_authenticated()
                self.check_deadline()
            request = client.build_request(
                method, url, params=params, headers=headers, timeout=timeout or client.timeout
            )
            try:
                response = await client.send(
                    request,
                    stream=True,
                    follow_redirects=follow_redirects,
                )
                break
            except httpx.RemoteProtocolError as exc:
                # HTTPX exposes no dedicated exception for httpcore's pre-response EOF.
                # A redirect creates a new request. Never replay the redirect chain.
                if (
                    not retry_disconnect
                    or str(exc) != "Server disconnected without sending a response."
                    or exc.request is not request
                    or not self.claim()
                ):
                    raise
                log.info("GET disconnected before response headers, retrying once")
                await asyncio.sleep((50 + secrets.randbelow(51)) / 1000)
        if not response.is_closed and isinstance(response.stream, httpx.AsyncByteStream):
            response.stream = _ClosingStream(response.stream)
        try:
            yield response
        except asyncio.CancelledError:
            # A failed or timed-out close must not replace caller cancellation.
            with suppress(Exception):
                await response.aclose()
            raise
        finally:
            if not response.is_closed:
                await response.aclose()


async def api(ctx: Context, path: str, params: dict | None = None) -> Any:
    """Make an authenticated GET request to the Zuul API.

    Retries once on 500/503 or a disconnect before response headers and
    re-authenticates via Kerberos on 401.
    """
    a = app(ctx)
    deadline = asyncio.get_running_loop().time() + min(a.config.timeout, remaining_log_time())
    async with read_timeout(deadline):
        await a.ensure_authenticated()
        return await _read_api(a, path, params, deadline)


async def _read_api(a: AppContext, path: str, params: dict | None, deadline: float) -> Any:
    retry = _ReadRetry(a, deadline)

    # Use an absolute URL so deployments behind a sub-path (e.g. /zuul/) work.
    # A path-absolute reference like "/api/..." would strip any prefix from
    # base_url during httpx URL resolution (RFC 3986 §5.2).
    url = f"{a.config.base_url}/api{path}"

    refreshed = False
    while True:
        gen = a._auth_generation
        async with retry.open(
            a.client, url, params=params, follow_redirects=a.client.follow_redirects
        ) as resp:
            await resp.aread()
        retry.check_deadline()
        if resp.status_code == 401 and a.config.use_kerberos and not refreshed:
            await a.ensure_authenticated(challenge=gen)
            refreshed = True
            continue

        if resp.status_code not in (500, 503) or not retry.claim():
            break
        log.info("API GET returned %d, retrying in 2s", resp.status_code)
        await asyncio.sleep(2)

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
        await a.ensure_authenticated()
        gen = a._auth_generation
        resp = await _send()

        # 302/301/303 = OIDC redirect (session expired). Don't follow —
        # httpx would convert POST to GET, losing the request body.
        # 401 = direct auth challenge from the endpoint.
        # Both cases trigger Kerberos re-auth and retry.
        if resp.status_code in (301, 302, 303, 401) and a.config.use_kerberos:
            await a.ensure_authenticated(challenge=gen)
            resp = await _send()

        if resp.status_code in (500, 503) and attempt == 0:
            log.info("API %s returned %d, retrying in 2s", method, resp.status_code)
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


def _valid_log_authority(target: httpx.URL, raw: str) -> bool:
    # HTTPX normalizes an empty userinfo component away.
    return bool(target.raw_host) and not target.userinfo and not re.match(r"(?i:https?:)?//@", raw)


def parse_log_url(url: str) -> httpx.URL:
    """Reject malformed targets without exposing hostnames, credentials or signed URLs."""
    try:
        target = httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Invalid log URL") from None
    if target.scheme not in ("http", "https"):
        raise ValueError("Invalid URL scheme for logs (only HTTP and HTTPS allowed)")
    if not _valid_log_authority(target, url):
        raise ValueError("Log URLs must have a host and no embedded credentials")
    return target


def pick_client(a: AppContext, url: str | httpx.URL) -> httpx.AsyncClient:
    """Use authenticated requests only for the configured API origin."""
    target = parse_log_url(url) if isinstance(url, str) else url
    origin = http_origin(target)
    allowed = a.config.log_allowed_origins
    if allowed is not None and origin not in allowed:
        raise ValueError("Log origin is not permitted by ZUUL_LOG_ALLOWED_ORIGINS")
    if http_origin(httpx.URL(a.config.base_url)) == origin:
        return a.client
    return a.log_client


async def _drain_log_redirect(response: httpx.Response, retry: _ReadRetry) -> None:
    """Finish small HTTP/1.1 responses so the pool can reuse the connection."""
    length = response.headers.get("content-length", "")
    if (
        response.is_stream_consumed
        or response.http_version != "HTTP/1.1"
        or "transfer-encoding" in response.headers
        or not re.fullmatch(r"[0-9]{1,4}", length)
        or int(length) > 4096
    ):
        return
    # Never decompress an intermediate body. Even an empty response needs
    # to reach the end of the HTTP/1.1 message before connection reuse.
    remaining = int(length)
    async for chunk in response.aiter_raw():
        retry.check_deadline()
        remaining -= len(chunk)
        if remaining < 0:
            break


@asynccontextmanager
async def _open_log(
    retry: _ReadRetry,
    client: httpx.AsyncClient,
    target: httpx.URL,
    headers: dict[str, str] | None,
    timeout: httpx.Timeout,
    *,
    method: Literal["GET", "HEAD"] = "GET",
) -> AsyncIterator[tuple[httpx.Response, bool]]:
    """Follow log redirects without carrying the API session across origins."""
    limit = client.max_redirects
    redirects = 0
    while True:
        async with retry.open(
            client,
            target,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            retry_disconnect=method == "GET" and redirects == 0,
            method=method,
        ) as response:
            if response.next_request is None:
                yield response, client is retry.app.client
                return
            if redirects >= limit:
                raise httpx.TooManyRedirects(
                    "Exceeded maximum allowed redirects.", request=response.request
                )
            # HTTPX resolved Location, but its prepared request can carry cookies
            # across ports or subdomains. Rebuild from the URL with the selected
            # client. Once the chain leaves the API, never reattach its session.
            target = response.next_request.url
            # HTTPX fills a missing host in absolute Location headers. Only true
            # relative references may inherit the previous request's authority.
            location = response.headers["location"]
            raw = httpx.URL(location)
            if (
                target.scheme not in ("http", "https")
                or not _valid_log_authority(target, location)
                or ((raw.scheme or location.startswith("//")) and not raw.raw_host)
            ):
                raise httpx.UnsupportedProtocol(
                    "Invalid log redirect URL", request=response.request
                )
            next_client = pick_client(retry.app, target)
            await _drain_log_redirect(response, retry)
            if client is retry.app.client:
                client = next_client
            redirects += 1


@log_step
async def log_exists(a: AppContext, url: str) -> bool:
    """Probe a log without downloading its body or following unchecked redirects."""
    target = parse_log_url(url)
    client = pick_client(a, target)
    retry = _ReadRetry(a, asyncio.get_running_loop().time() + remaining_log_time())
    async with _open_log(retry, client, target, None, client.timeout, method="HEAD") as (resp, _):
        return resp.status_code == 200


@dataclass(slots=True, repr=False)
class _LogRead:
    """Bounded decoded data without retaining the original response stream."""

    status_code: int
    headers: httpx.Headers
    request: httpx.Request
    content: bytes
    truncated: bool
    api_origin: bool

    def as_response(self) -> httpx.Response:
        # aiter_bytes() decoded the content. Preserve duplicate headers and
        # let HTTPX recalculate the length only for consumers of a Response.
        headers = [
            (key, value)
            for key, value in self.headers.multi_items()
            if key.lower() not in ("content-encoding", "content-length")
        ]
        return httpx.Response(
            self.status_code, headers=headers, content=self.content, request=self.request
        )


async def _stream_response(
    a: AppContext,
    url: str,
    *,
    max_bytes: int,
) -> _LogRead:
    """Read a bounded log with shared retries, auth refresh and decoding fallback."""
    # Use exactly the URL checked for origin when building every fresh GET.
    target = parse_log_url(url)

    http = pick_client(a, target)
    if http is a.client:
        await a.ensure_authenticated()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(_STREAM_DEADLINE_SECS, remaining_log_time())
    retry = _ReadRetry(a, deadline)
    headers = None

    async def _fetch() -> _LogRead:
        chunks: list[bytes] = []
        size = 0
        truncated = False
        # Use a longer read timeout for streaming — the client-level timeout
        # (default 30s) is too short for large logs.  The deadline timer above
        # caps total transfer time independently.
        stream_timeout = httpx.Timeout(
            connect=30.0, read=_STREAM_DEADLINE_SECS, write=30.0, pool=30.0
        )
        started = _time.perf_counter()
        async with _open_log(retry, http, target, headers, stream_timeout) as (resp, api_origin):
            received = _time.perf_counter()
            status = resp.status_code
            hdrs = resp.headers
            req = resp.request
            if status != 404:
                async for chunk in resp.aiter_bytes():
                    if loop.time() > deadline:
                        truncated = True
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        overshoot = size - max_bytes
                        chunks.append(chunk[: len(chunk) - overshoot])
                        truncated = True
                        break
                    chunks.append(chunk)
        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                "Log response status=%d headers_ms=%.1f body_ms=%.1f bytes_bucket=%s truncated=%s",
                status,
                (received - started) * 1000,
                (_time.perf_counter() - received) * 1000,
                "small" if size < 65536 else "medium" if size < 1048576 else "large",
                truncated,
            )
        return _LogRead(status, hdrs, req, b"".join(chunks), truncated, api_origin)

    # Permit one auth refresh and one identity fallback across all attempts.
    refreshed = False
    while True:
        gen = a._auth_generation
        try:
            result = await _fetch()
        except httpx.DecodingError:
            if headers is not None:
                raise
            log.info("Log decoding failed, retrying without compression")
            headers = {"Accept-Encoding": "identity"}
            continue

        if (
            result.status_code != 401
            or not a.config.use_kerberos
            or not result.api_origin
            or refreshed
        ):
            return result
        retry.check_deadline()
        await a.ensure_authenticated(challenge=gen)
        refreshed = True


@log_step
async def fetch_log_url(
    a: AppContext, url: str, *, max_bytes: int = _MAX_FETCH_BYTES
) -> httpx.Response:
    """Fetch a log URL with streaming size limit and Kerberos re-auth.

    Downloads up to max_bytes (default 20 MB) via streaming to prevent
    unbounded memory consumption from large log files. A byte or time limit
    sets response.extensions["truncated"] even if the prefix looks complete.
    """
    result = await _stream_response(a, url, max_bytes=max_bytes)
    resp = result.as_response()
    if result.truncated:
        resp.extensions["truncated"] = True
    return resp


@log_step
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
    result = await _stream_response(a, url, max_bytes=_MAX_LOG_BYTES)
    if result.status_code == 404:
        raise FileNotFoundError(url)
    if result.status_code >= 400:
        result.as_response().raise_for_status()
    return result.content, result.truncated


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
    if isinstance(cause, ssl.SSLError):
        return True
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
