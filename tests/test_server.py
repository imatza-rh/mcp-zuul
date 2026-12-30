"""Tests for server.py: BearerAuth, tool removal, tool listing, lifespan."""

import os
import re
import ssl
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import httpx
import pytest

from mcp_zuul.server import _BearerAuth, _list_tool_names, _remove_tool

# ---------------------------------------------------------------------------
# _BearerAuth
# ---------------------------------------------------------------------------


class TestBearerAuth:
    def test_adds_bearer_header(self):
        """Auth flow adds Authorization: Bearer header to request."""
        auth = _BearerAuth("my-token-123")
        req = httpx.Request("GET", "https://zuul.example.com/api/tenants")
        flow = auth.auth_flow(req)
        modified_req = next(flow)
        assert modified_req.headers["Authorization"] == "Bearer my-token-123"

    def test_different_tokens(self):
        """Each _BearerAuth instance uses its own token."""
        auth1 = _BearerAuth("token-a")
        auth2 = _BearerAuth("token-b")
        req1 = httpx.Request("GET", "https://example.com/a")
        req2 = httpx.Request("GET", "https://example.com/b")
        assert next(auth1.auth_flow(req1)).headers["Authorization"] == "Bearer token-a"
        assert next(auth2.auth_flow(req2)).headers["Authorization"] == "Bearer token-b"


# ---------------------------------------------------------------------------
# _remove_tool
# ---------------------------------------------------------------------------


class TestRemoveTool:
    def test_removes_existing_tool(self):
        """Successfully removes a registered tool."""
        server = MagicMock()
        server.remove_tool = MagicMock()
        assert _remove_tool(server, "get_build") is True
        server.remove_tool.assert_called_once_with("get_build")

    def test_returns_false_on_unknown_tool(self):
        """Returns False when tool doesn't exist."""
        from mcp.server.mcpserver.exceptions import ToolError

        server = MagicMock()
        server.remove_tool.side_effect = ToolError("Unknown tool: get_build")
        assert _remove_tool(server, "get_build") is False


# ---------------------------------------------------------------------------
# _list_tool_names
# ---------------------------------------------------------------------------


class TestListToolNames:
    async def test_lists_registered_tools(self):
        """Returns list of tool names via public list_tools() API."""
        from unittest.mock import AsyncMock

        server = MagicMock()
        tool_a, tool_b, tool_c = MagicMock(), MagicMock(), MagicMock()
        tool_a.name = "get_build"
        tool_b.name = "list_builds"
        tool_c.name = "get_job"
        server.list_tools = AsyncMock(return_value=[tool_a, tool_b, tool_c])
        result = await _list_tool_names(server)
        assert sorted(result) == ["get_build", "get_job", "list_builds"]


# ---------------------------------------------------------------------------
# lifespan: read-only mode, tool filtering
# ---------------------------------------------------------------------------


class TestLifespanReadOnly:
    """Test that lifespan correctly removes write tools in read-only mode."""

    @pytest.fixture
    def _env(self):
        """Minimal env for lifespan."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "true",
        }
        with patch.dict(os.environ, env, clear=False):
            yield

    async def test_read_only_removes_write_tools(self, _env):
        """ZUUL_READ_ONLY=true (default) removes pipeline-affecting tools."""
        from mcp_zuul.server import lifespan, mcp

        removed = []

        def tracking_remove(server, name):
            removed.append(name)
            # Don't actually remove from real mcp (tools may not be registered)
            return True

        with patch("mcp_zuul.server._remove_tool", side_effect=tracking_remove):
            async with lifespan(mcp):
                pass

        assert set(removed) >= {
            "enqueue",
            "dequeue",
            "reenqueue_buildset",
        }
        # autohold_create/delete are management ops, NOT pipeline-affecting
        assert "autohold_create" not in removed
        assert "autohold_delete" not in removed

    async def test_write_enabled_keeps_write_tools(self):
        """ZUUL_READ_ONLY=false does NOT remove write tools."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
        }
        from mcp_zuul.server import lifespan, mcp

        removed = []

        def tracking_remove(server, name):
            removed.append(name)
            return True

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", side_effect=tracking_remove),
        ):
            async with lifespan(mcp):
                pass

        write_tools = {
            "enqueue",
            "dequeue",
            "reenqueue_buildset",
        }
        assert write_tools.isdisjoint(set(removed))


class TestLifespanToolFiltering:
    """Test tool filtering via ZUUL_ENABLED_TOOLS / ZUUL_DISABLED_TOOLS."""

    async def test_enabled_tools_removes_others(self):
        """ZUUL_ENABLED_TOOLS keeps only listed tools, removes everything else."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
            "ZUUL_ENABLED_TOOLS": "get_build,list_builds",
        }
        from mcp_zuul.server import lifespan, mcp

        removed = []

        def tracking_remove(server, name):
            removed.append(name)
            return True

        all_tools = ["get_build", "list_builds", "get_job", "list_tenants", "get_status"]

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", side_effect=tracking_remove),
            patch("mcp_zuul.server._list_tool_names", return_value=all_tools),
        ):
            async with lifespan(mcp):
                pass

        # get_job, list_tenants, get_status should be removed; get_build, list_builds kept
        assert "get_build" not in removed
        assert "list_builds" not in removed
        assert "get_job" in removed
        assert "list_tenants" in removed
        assert "get_status" in removed

    async def test_disabled_tools_removes_listed(self):
        """ZUUL_DISABLED_TOOLS removes only listed tools."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
            "ZUUL_DISABLED_TOOLS": "list_tenants,get_status",
        }
        from mcp_zuul.server import lifespan, mcp

        removed = []

        def tracking_remove(server, name):
            removed.append(name)
            return True

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", side_effect=tracking_remove),
        ):
            async with lifespan(mcp):
                pass

        assert "list_tenants" in removed
        assert "get_status" in removed

    async def test_disabled_unknown_tool_logs_warning(self):
        """Disabling a non-existent tool logs a warning."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
            "ZUUL_DISABLED_TOOLS": "nonexistent_tool",
        }
        from mcp_zuul.server import lifespan, mcp

        def failing_remove(server, name):
            return False  # Tool not found

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", side_effect=failing_remove),
            patch("mcp_zuul.server.log") as mock_log,
        ):
            async with lifespan(mcp):
                pass

        mock_log.warning.assert_any_call("Cannot disable unknown tool: %s", "nonexistent_tool")


class TestToolCountConsistency:
    """Verify tool count is consistent across all files that mention it."""

    def test_tool_counts_match(self):
        root = Path(__file__).parent.parent
        init_py = (root / "src/mcp_zuul/tools/__init__.py").read_text()
        claude_md = (root / "CLAUDE.md").read_text()
        readme_md = (root / "README.md").read_text()

        # Extract the number from __init__.py docstring
        m = re.search(r"(\d+) tools", init_py.split("\n")[0])
        assert m, "Could not find tool count in __init__.py docstring"
        init_count = int(m.group(1))

        # Count actual @mcp.tool registrations across all tool modules
        tools_dir = root / "src/mcp_zuul/tools"
        actual = 0
        for f in tools_dir.glob("_*.py"):
            actual += f.read_text().count("@mcp.tool(")

        assert actual == init_count, (
            f"__init__.py says {init_count} tools but found {actual} @mcp.tool decorators"
        )

        # Check CLAUDE.md mentions the same count
        assert f"{init_count} tools" in claude_md, (
            f"CLAUDE.md does not mention '{init_count} tools' (found in __init__.py)"
        )

        # Check README.md mentions the same count
        assert f"{init_count} tools" in readme_md, (
            f"README.md does not mention '{init_count} tools' (found in __init__.py)"
        )


class TestVersionFallback:
    """Test version resolution from importlib.metadata."""

    def test_version_resolves_when_installed(self):
        """Installed package returns correct version."""
        import tomllib
        from pathlib import Path

        from mcp_zuul.server import _version

        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        expected = tomllib.loads(pyproject.read_text())["project"]["version"]
        assert _version == expected

    def test_version_fallback_on_missing_package(self):
        """PackageNotFoundError falls back to 0.0.0-dev."""
        from importlib.metadata import PackageNotFoundError

        from mcp_zuul.server import _package_version

        # Reloading the module would replace the server that owns registered tools.
        with patch("mcp_zuul.server.version", side_effect=PackageNotFoundError) as lookup:
            assert _package_version() == "0.0.0-dev"
        lookup.assert_called_once_with("mcp-zuul")


class TestLifespanContext:
    """Test that lifespan yields a properly configured AppContext."""

    async def test_yields_app_context_with_clients(self):
        """Lifespan yields AppContext with both httpx clients."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
        }
        from mcp_zuul.helpers import AppContext
        from mcp_zuul.server import lifespan, mcp

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", return_value=True),
        ):
            async with lifespan(mcp) as ctx:
                assert isinstance(ctx, AppContext)
                assert ctx.client is not None
                assert ctx.log_client is not None
                assert ctx.config.base_url == "https://zuul.example.com"
                assert ctx.grep_executor is not None

    @pytest.mark.parametrize("client_name", ["client", "log_client"])
    async def test_cookie_expiry_respects_domain_across_redirects(self, client_name):
        from mcp_zuul.server import lifespan, mcp

        issuer = "https://zuul.example.test"
        expiry = "session=; Domain=example.test; Path=/; Max-Age=0"

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/redirect":
                return httpx.Response(302, headers={"Location": "https://logs.other.test/expiry"})
            if request.url.host == "logs.other.test":
                assert "cookie" not in request.headers
                return httpx.Response(
                    200, headers=[("Set-Cookie", expiry), ("Set-Cookie", "log=ok; Path=/")]
                )
            if request.url.path == "/expiry":
                return httpx.Response(200, headers={"Set-Cookie": expiry})
            cookie = f"session={request.url.path[1:]}; Domain=example.test; Path=/"
            return httpx.Response(200, headers={"Set-Cookie": cookie})

        offline = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
        with (
            patch.dict(os.environ, {"ZUUL_URL": issuer, "ZUUL_READ_ONLY": "false"}, clear=True),
            patch("mcp_zuul.server.httpx.AsyncClient", offline),
        ):
            async with lifespan(mcp) as ctx:
                assert ctx.client.cookies.jar is not ctx.log_client.cookies.jar
                client = getattr(ctx, client_name)
                await client.get(f"{issuer}/first")
                await client.get(f"{issuer}/redirect")
                assert client.cookies["session"] == "first"
                assert client.cookies["log"] == "ok"

                await client.get(f"{issuer}/renewed")
                assert client.cookies["session"] == "renewed"
                await client.get("https://sso.example.test/expiry")
                assert "session" not in client.cookies

                client.cookies.delete("log", domain="logs.other.test", path="/")
                assert not client.cookies
                await client.get(f"{issuer}/last")
                client.cookies.clear()
                assert not client.cookies

    async def test_bearer_auth_configured(self):
        """When ZUUL_AUTH_TOKEN is set, client uses _BearerAuth."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_AUTH_TOKEN": "my-secret-token",
            "ZUUL_READ_ONLY": "false",
        }
        from mcp_zuul.server import lifespan, mcp

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", return_value=True),
        ):
            async with lifespan(mcp) as ctx:
                assert ctx.client._transport is not None
                # Verify auth is set (BearerAuth)
                assert ctx.config.auth_token == "my-secret-token"

    async def test_executor_shutdown_on_exit(self):
        """ThreadPoolExecutor is shut down when lifespan exits."""
        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_READ_ONLY": "false",
        }
        from mcp_zuul.server import lifespan, mcp

        with (
            patch.dict(os.environ, env, clear=False),
            patch("mcp_zuul.server._remove_tool", return_value=True),
        ):
            async with lifespan(mcp) as ctx:
                executor = ctx.grep_executor

            # After exiting, executor should be shut down
            assert executor._shutdown


class TestKerberosRetry:
    """Test initial Kerberos auth with bounded backoff on first use."""

    @pytest.fixture
    def _kerb_env(self):
        """Env for Kerberos tests — patches gssapi import for CI without krb5-devel."""
        import types

        env = {
            "ZUUL_URL": "https://zuul.example.com",
            "ZUUL_DEFAULT_TENANT": "test",
            "ZUUL_USE_KERBEROS": "true",
        }
        fake_gssapi = types.ModuleType("gssapi")
        with (
            patch.dict(os.environ, env, clear=False),
            patch.dict("sys.modules", {"gssapi": fake_gssapi}),
        ):
            yield

    async def test_retries_on_connect_error(self, _kerb_env):
        """ConnectError on first attempt retries, succeeds on second."""
        from mcp_zuul.server import lifespan, mcp

        call_count = 0

        async def mock_kerberos(client, base_url):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.ConnectError("Connection refused")

        with (
            patch("mcp_zuul.helpers.kerberos_auth", side_effect=mock_kerberos),
            patch("mcp_zuul.server._remove_tool", return_value=True),
            patch("mcp_zuul.helpers._login_sleep", return_value=None) as mock_sleep,
        ):
            async with lifespan(mcp) as app:
                await app.ensure_authenticated()

        assert call_count == 2
        mock_sleep.assert_awaited_once_with(0.5)

    async def test_retries_on_temporary_bad_gateway(self, _kerb_env):
        """A gateway failure can recover from a fresh sign-in."""
        from mcp_zuul.server import lifespan, mcp

        call_count = 0

        async def mock_kerberos(client, base_url):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                from mcp_zuul.auth import TransientAuthError

                raise TransientAuthError("Kerberos auth: expected 401, got 502")

        with (
            patch("mcp_zuul.helpers.kerberos_auth", side_effect=mock_kerberos),
            patch("mcp_zuul.server._remove_tool", return_value=True),
            patch("mcp_zuul.helpers._login_sleep", return_value=None) as mock_sleep,
        ):
            async with lifespan(mcp) as app:
                await app.ensure_authenticated()

        assert call_count == 2
        mock_sleep.assert_awaited_once_with(0.5)

    async def test_raises_after_max_retries(self, _kerb_env):
        """Raises after 3 consecutive failures."""
        from mcp_zuul.server import lifespan, mcp

        async def always_fail(client, base_url):
            raise httpx.ConnectError("Connection refused at callback?code=private")

        with (
            patch("mcp_zuul.helpers.kerberos_auth", side_effect=always_fail) as auth,
            patch("mcp_zuul.server._remove_tool", return_value=True),
            patch("mcp_zuul.helpers._login_sleep", return_value=None) as mock_sleep,
            pytest.raises(ValueError, match="Kerberos authentication unavailable") as caught,
        ):
            async with lifespan(mcp) as app:
                await app.ensure_authenticated()

        assert "private" not in str(caught.value)
        # Three attempts share the first request deadline.
        assert auth.await_count == 3
        assert mock_sleep.await_args_list == [call(0.5), call(1.0)]

    async def test_ssl_error_not_retried(self, _kerb_env):
        """SSL errors are not retried — they raise immediately."""
        from mcp_zuul.server import lifespan, mcp

        ssl_err = ssl.SSLError("certificate verify failed")
        inner = Exception()
        inner.__context__ = ssl_err
        connect_err = httpx.ConnectError("SSL failed")
        connect_err.__cause__ = inner

        with (
            patch("mcp_zuul.helpers.kerberos_auth", side_effect=connect_err) as auth,
            patch("mcp_zuul.helpers._login_sleep") as mock_sleep,
            patch("mcp_zuul.server._remove_tool", return_value=True),
            pytest.raises(ValueError, match="SSL certificate"),
        ):
            async with lifespan(mcp) as app:
                await app.ensure_authenticated()
        auth.assert_awaited_once()
        mock_sleep.assert_not_awaited()
