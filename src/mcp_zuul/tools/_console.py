"""Live console streaming from running builds (optional, requires websockets)."""

import asyncio
import codecs
import collections
import json
import re
import ssl
from collections.abc import AsyncIterable, AsyncIterator
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
from mcp.server.mcpserver import Context

from ..errors import handle_errors
from ..helpers import AppContext, app, error, safepath, strip_ansi
from ..server import mcp
from ._common import _READ_ONLY, _resolve

_MAX_CONSOLE_LINE = 4096
_INCOMPLETE_ANSI = re.compile(r"\x1b(?:\[[0-9;]*)?\Z")


def _import_websockets():
    """Lazy import of websockets library."""
    import websockets

    return websockets


def _cookie_header(a: AppContext, upgrade_url: httpx.URL) -> dict[str, str]:
    """Select cookies for this HTTP upgrade without changing the shared jar."""
    # The default Netscape policy also sends host-only cookies to subdomains.
    # Enforce exact host matching and let the jar handle Secure, expiry, path
    # boundaries and ordering of duplicate names.
    policy = DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
    jar = CookieJar(policy)
    for cookie in a.client.cookies.jar:
        jar.set_cookie(cookie)
    request = httpx.Request("GET", upgrade_url)
    httpx.Cookies(jar).set_cookie_header(request)
    value = request.headers.get("cookie")
    return {"Cookie": value} if value else {}


async def _console_chunks(ws: AsyncIterable[str | bytes], timeout: int) -> AsyncIterator[str]:
    """Decode successive binary messages and terminate the last line on close or timeout."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            # Buffered messages can complete immediately. Let timeout and
            # cancellation callbacks run even under a continuous burst.
            frames = size = 0
            async for message in ws:
                frames += 1
                size += len(message)
                if frames >= 64 or size >= 256 * 1024:
                    await asyncio.sleep(0)
                    frames = size = 0
                if isinstance(message, str):
                    # Text messages cannot complete a partial binary character.
                    yield decoder.decode(b"", final=True) + message
                else:
                    yield decoder.decode(message)
    except TimeoutError:
        # Only the requested sampling deadline may turn partial output into success.
        if not deadline.expired():
            raise
    yield decoder.decode(b"", final=True) + "\n"


async def _ws_stream(
    websockets,
    ws_url: str,
    ssl_ctx: ssl.SSLContext | bool | None,
    additional_headers: dict[str, str] | None,
    init_msg: dict,
    lines: int,
    timeout: int,
) -> tuple[collections.deque[str], int, int]:
    """Connect to WebSocket, send init message, and buffer console lines.

    Returns (buffer, total_lines, truncated_lines).
    Raises websockets exceptions on connection/protocol errors.
    """
    connection = websockets.connect(
        ws_url,
        ssl=ssl_ctx,
        additional_headers=additional_headers or None,
        open_timeout=10,
        close_timeout=5,
    )
    # Never replay a Cookie header or the first message (possibly containing
    # a JWT) to a redirect target. Override only this connection's hook.
    if not hasattr(connection, "process_redirect"):
        raise ValueError("WebSocket client cannot disable redirects")
    connection.process_redirect = lambda exc: exc
    async with connection as ws:
        await ws.send(json.dumps(init_msg))

        buffer: collections.deque[str] = collections.deque(maxlen=lines)
        total_lines = truncated_lines = 0
        pending = ""
        clipped = False
        async for text in _console_chunks(ws, timeout):
            # Split small complete frames in C. Keep the streaming path for
            # fragments and large frames to bound allocations and preserve clipping.
            if not pending and len(text) <= _MAX_CONSOLE_LINE and text.endswith("\n"):
                for line in text.split("\n"):
                    if line:
                        buffer.append(strip_ansi(line))
                        total_lines += 1
                continue
            # A line may span any number of messages. After reaching the limit,
            # skip to the next newline without copying the remainder.
            start = 0
            while start < len(text):
                end = text.find("\n", start)
                stop = len(text) if end < 0 else end
                room = _MAX_CONSOLE_LINE - len(pending)
                pending += text[start : min(stop, start + room)]
                clipped = clipped or stop - start > room
                if end < 0:
                    break
                if pending:
                    if clipped:
                        # strip_ansi only recognizes complete escape sequences.
                        pending = _INCOMPLETE_ANSI.sub("", pending)
                        truncated_lines += 1
                    buffer.append(strip_ansi(pending))
                    total_lines += 1
                pending = ""
                clipped = False
                start = end + 1

    return buffer, total_lines, truncated_lines


@mcp.tool(title="Stream Build Console", annotations=_READ_ONLY)
@handle_errors
async def stream_build_console(
    ctx: Context,
    uuid: str = "",
    tenant: str = "",
    url: str = "",
    lines: int = 100,
    timeout: int = 10,
) -> str:
    """Stream a running build via WebSocket. Use tail_build_log for completed builds.
    Requires mcp-zuul[console]. truncated_lines counts clipped lines across the stream.

    Args:
        uuid: Build UUID (from get_change_status)
        tenant: Tenant (default from env)
        url: Zuul build URL (alternative to uuid + tenant)
        lines: Lines from end (default 100, max 500, up to 4096 characters each)
        timeout: Seconds to buffer (default 10, max 30)
    """
    build_uuid, t = _resolve(ctx, uuid, tenant, url, "build")
    lines = min(max(lines, 1), 500)
    timeout = min(max(timeout, 3), 30)

    try:
        websockets = _import_websockets()
    except ImportError:
        return error(
            "websockets library not installed. Install with: pip install mcp-zuul[console]"
        )

    a = app(ctx)

    if t == "." or "/" in t or "\\" in t:
        return error("Invalid tenant path segment")
    try:
        upgrade_url = httpx.URL(f"{a.config.base_url}/api/tenant/{safepath(t)}/console-stream")
    except httpx.InvalidURL:
        return error("Cannot build WebSocket URL from configured base")
    if (
        upgrade_url.scheme not in ("http", "https")
        or not upgrade_url.host
        or upgrade_url.userinfo
        or upgrade_url.query
        or upgrade_url.fragment
    ):
        return error("Cannot build WebSocket URL from configured base")
    ws_url = str(upgrade_url.copy_with(scheme="wss" if upgrade_url.scheme == "https" else "ws"))

    # SSL context for wss:// connections.
    ssl_ctx: ssl.SSLContext | bool | None = None
    if ws_url.startswith("wss://"):
        if a.config.verify_ssl:
            ssl_ctx = True
        else:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

    # First message: uuid + logfile (required by Zuul) + optional JWT token
    init_msg: dict = {"uuid": build_uuid, "logfile": "console.log"}
    if a.config.auth_token:
        init_msg["token"] = a.config.auth_token

    await a.ensure_authenticated()
    for _attempt in range(2):
        gen = a._auth_generation
        ws_headers = _cookie_header(a, upgrade_url)
        try:
            buffer, total_lines, truncated_lines = await _ws_stream(
                websockets, ws_url, ssl_ctx, ws_headers, init_msg, lines, timeout
            )
            break
        except websockets.InvalidStatus as e:
            code = getattr(getattr(e, "response", None), "status_code", 0)

            # Re-authenticate on 401 when using Kerberos (session expired)
            if code == 401 and a.config.use_kerberos and _attempt == 0:
                await a.ensure_authenticated(challenge=gen)
                continue

            if code == 401:
                if _attempt > 0:
                    return error(
                        f"WebSocket auth failed after Kerberos re-auth: HTTP {code}. "
                        "Check Kerberos ticket (kinit) and tenant auth configuration."
                    )
                return error(
                    "WebSocket auth failed (401). "
                    "For Kerberos: set ZUUL_USE_KERBEROS=true and run kinit. "
                    "For JWT: set ZUUL_AUTH_TOKEN."
                )
            elif code == 403:
                return error(
                    "WebSocket auth failed (403). "
                    "Check auth token (ZUUL_AUTH_TOKEN) or tenant auth configuration."
                )
            elif code == 404:
                return error(
                    f"Console stream not available for build {build_uuid}. "
                    "Build may have completed — use tail_build_log instead."
                )
            else:
                return error(f"WebSocket connection failed: HTTP {code}")
        except websockets.ConnectionClosedError as e:
            rcvd = getattr(e, "rcvd", None)
            code = getattr(rcvd, "code", 0)
            reason = getattr(rcvd, "reason", "")
            if code == 4000:
                return error(f"Console stream rejected (4000): {reason}")
            if code == 4011:
                return error(f"Console stream error (4011): {reason}")
            return error(f"Console stream connection closed: code={code} {reason}".strip())
        except TimeoutError:
            return error("Console stream connection timed out")
        except (ConnectionRefusedError, OSError) as e:
            return error(f"Cannot connect to console stream: {e}")
    else:
        return error("Console authentication retry limit reached")

    if not buffer:
        return error(
            f"No console output received for build {build_uuid}. "
            "The build may have completed or the executor is unreachable."
        )

    return json.dumps(
        {
            "build_uuid": build_uuid,
            "tenant": t,
            "total_lines_received": total_lines,
            "lines_returned": len(buffer),
            **({"truncated_lines": truncated_lines} if truncated_lines else {}),
            "tail": total_lines > len(buffer),
            "timeout_seconds": timeout,
            "console": "\n".join(buffer),
        }
    )
