"""MCPServer instance and lifespan management."""

import concurrent.futures
import logging
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from http.cookiejar import CookieJar, DefaultCookiePolicy
from importlib.metadata import PackageNotFoundError, version
from urllib.request import Request

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import Config
from .helpers import AppContext

# Logging (stderr only — mandatory for stdio transport)
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("zuul-mcp")


class _ScopedCookieJar(CookieJar):
    """Guard expiry against unrelated hosts on Python versions affected by CVE-2026-124249."""

    def __init__(self) -> None:
        self._domains = DefaultCookiePolicy()
        super().__init__(self._domains)
        self._source = ContextVar[Request | None]("cookie_source", default=None)

    def make_cookies(self, response, request):
        # Older CookieJar parsers call clear() before consulting the cookie policy.
        token = self._source.set(request)
        try:
            return super().make_cookies(response, request)
        finally:
            self._source.reset(token)

    def clear(self, domain=None, path=None, name=None):
        request = self._source.get()
        if (
            request is not None
            and domain is not None
            and not self._domains.domain_return_ok(domain, request)
        ):
            return
        super().clear(domain, path, name)


class _BearerAuth(httpx.Auth):
    """httpx Auth that sends a Bearer token on every request.

    Cross-origin redirect protection is handled by httpx itself:
    ``_redirect_headers()`` strips the ``Authorization`` header when
    following redirects to a different origin (unless it's an
    HTTP-to-HTTPS upgrade on the same host).
    """

    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def _remove_tool(server: MCPServer, name: str) -> bool:
    """Remove a tool by name. Returns False if tool does not exist."""
    try:
        server.remove_tool(name)
        return True
    except ToolError:
        return False


async def _list_tool_names(server: MCPServer) -> list[str]:
    """List registered tool names."""
    return [t.name for t in await server.list_tools()]


@asynccontextmanager
async def lifespan(server: MCPServer):
    config = Config.from_env()
    headers = {"Accept": "application/json"}
    auth = _BearerAuth(config.auth_token) if config.auth_token else None
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    async with (
        httpx.AsyncClient(
            base_url=config.base_url,
            headers=headers,
            auth=auth,
            timeout=config.timeout,
            follow_redirects=True,
            verify=config.verify_ssl,
            cookies=_ScopedCookieJar(),
        ) as client,
        httpx.AsyncClient(
            timeout=config.timeout,
            follow_redirects=True,
            verify=config.verify_ssl,
            cookies=_ScopedCookieJar(),
        ) as log_client,
    ):
        # Remove write tools when in read-only mode (default).
        # Autohold tools stay discoverable. _api_mutate blocks both writes
        # in read-only mode before sending a request to Zuul.
        _WRITE_TOOLS = {
            "enqueue",
            "promote",
            "dequeue",
            "reenqueue_buildset",
        }
        if config.read_only:
            for name in _WRITE_TOOLS:
                _remove_tool(server, name)
            log.info("Read-only mode: write tools disabled")

        # Apply tool filtering
        if config.enabled_tools:
            all_tools = await _list_tool_names(server)
            for name in all_tools:
                if name not in config.enabled_tools:
                    _remove_tool(server, name)
            log.info("Tools enabled: %s", ", ".join(config.enabled_tools))
        elif config.disabled_tools:
            for name in config.disabled_tools:
                if not _remove_tool(server, name):
                    log.warning("Cannot disable unknown tool: %s", name)
            log.info("Tools disabled: %s", ", ".join(config.disabled_tools))

        log.info("Zuul MCP ready")
        try:
            yield AppContext(
                client=client,
                log_client=log_client,
                config=config,
                grep_executor=executor,
            )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)


def _package_version() -> str:
    try:
        return version("mcp-zuul")
    except PackageNotFoundError:
        return "0.0.0-dev"


_version = _package_version()

mcp = MCPServer(
    "zuul-ci",
    instructions="Zuul CI server providing build analysis, log search, pipeline status, and job configuration",
    version=_version,
    lifespan=lifespan,
)
