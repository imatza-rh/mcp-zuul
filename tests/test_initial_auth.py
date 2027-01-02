"""Kerberos sign-in must leave MCP usable for another request after an outage."""

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import respx

from mcp_zuul import helpers, server
from mcp_zuul.tools import _console

BASE = "https://zuul.example.com"


@pytest.fixture
async def kerberos(monkeypatch):
    monkeypatch.setenv("ZUUL_URL", BASE)
    monkeypatch.setenv("ZUUL_USE_KERBEROS", "true")
    monkeypatch.setitem(sys.modules, "gssapi", Mock())
    monkeypatch.setattr(server, "_remove_tool", Mock())
    async with server.lifespan(server.mcp) as app:
        yield SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))


async def test_discovery_needs_no_sso(monkeypatch):
    monkeypatch.setenv("ZUUL_URL", BASE)
    monkeypatch.setenv("ZUUL_USE_KERBEROS", "true")
    monkeypatch.setitem(sys.modules, "gssapi", Mock())
    probe = server.MCPServer("probe")

    @probe.tool()
    def ping() -> str:
        return "ready"

    with patch.object(httpx.AsyncClient, "get") as get:
        get.return_value = httpx.Response(200, json=[])
        async with server.lifespan(probe):
            assert "ping" in await server._list_tool_names(probe)
            get.assert_not_awaited()


@respx.mock
async def test_concurrent_first_calls_sign_in_once(kerberos, monkeypatch):
    route = respx.get(BASE + "/api/tenants").respond(json=[])
    started, done = asyncio.Event(), asyncio.Event()

    async def login(client, base_url):
        started.set()
        await done.wait()

    auth = AsyncMock(side_effect=login)
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    calls = [asyncio.create_task(helpers.api(kerberos, "/tenants")) for _ in range(5)]
    await asyncio.wait_for(started.wait(), 2)
    assert not route.called
    done.set()
    assert await asyncio.gather(*calls) == [[]] * 5
    auth.assert_awaited_once()
    assert route.call_count == 5


@respx.mock
async def test_failed_login_is_shared_and_recoverable(kerberos, monkeypatch, caplog):
    route = respx.get(BASE + "/api/tenants").respond(json=[])
    started, done = asyncio.Event(), asyncio.Event()

    async def reject(client, base_url):
        client.cookies.set("partial", "secret")
        client.headers["Authorization"] = "secret"
        started.set()
        await done.wait()
        raise RuntimeError("secret")

    auth = AsyncMock(side_effect=reject)
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    tasks = [asyncio.create_task(helpers.api(kerberos, "/tenants")) for _ in range(5)]
    await asyncio.wait_for(started.wait(), 2)
    done.set()
    errors = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(e, ValueError) and "secret" not in str(e) for e in errors)
    assert "secret" not in caplog.text
    assert not route.called
    auth.assert_awaited_once()
    app = helpers.app(kerberos)
    assert not app.client.cookies and "Authorization" not in app.client.headers
    auth.side_effect = None
    assert await helpers.api(kerberos, "/tenants") == []
    assert auth.await_count == 2


@pytest.mark.parametrize(
    ("exception", "category"),
    [
        (RuntimeError, "RuntimeError"),
        (httpx.InvalidURL, "InvalidURL"),
        (type("PrivateTicket", (Exception,), {}), "unexpected"),
    ],
)
async def test_login_debug_never_records_auth_state(
    kerberos, monkeypatch, caplog, exception, category
):
    failure = exception("private state in a signed redirect")
    auth = AsyncMock(side_effect=failure)
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    with (
        caplog.at_level(logging.DEBUG, logger=helpers.log.name),
        pytest.raises(ValueError, match="Kerberos authentication failed") as raised,
    ):
        await helpers.app(kerberos).ensure_authenticated()
    auth.assert_awaited_once()
    assert raised.value.__suppress_context__
    assert "private state" not in str(raised.value)
    assert "private state" not in caplog.text and "PrivateTicket" not in caplog.text
    records = [
        r for r in caplog.records if r.name == helpers.log.name and r.levelno == logging.DEBUG
    ]
    assert any(r.getMessage() == f"Kerberos authentication failed ({category})" for r in records)
    assert all(r.exc_info is None and failure not in (r.args or ()) for r in records)


@respx.mock
async def test_direct_reads_and_mutations_wait_for_login(kerberos, monkeypatch):
    app = helpers.app(kerberos)
    auth = AsyncMock(side_effect=RuntimeError("ticket expired"))
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    respx.get("https://logs.example.com/log").respond(text="external")
    assert (await helpers.fetch_log_url(app, "https://logs.example.com/log")).text == "external"
    with pytest.raises(ValueError, match="disabled"):
        await helpers.api_delete(kerberos, "/example")
    auth.assert_not_awaited()
    app.config.read_only = False
    with pytest.raises(ValueError, match="Kerberos"):
        await helpers.api_post(kerberos, "/example", {})
    with pytest.raises(ValueError, match="Kerberos"):
        await helpers.fetch_log_url(app, BASE + "/log")
    assert auth.await_count == 2


async def test_console_waits_for_login(kerberos, monkeypatch):
    auth = AsyncMock(side_effect=RuntimeError("ticket expired"))
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    monkeypatch.setattr(_console, "_import_websockets", Mock())
    ws = AsyncMock()
    monkeypatch.setattr(_console, "_ws_stream", ws)
    result = await _console.stream_build_console(kerberos, uuid="a" * 32, tenant="example")
    assert "Kerberos" in result
    ws.assert_not_awaited()


@pytest.mark.parametrize("cancel", [True, False])
async def test_login_stops_and_next_request_can_retry(kerberos, monkeypatch, cancel):
    app = helpers.app(kerberos)
    started = asyncio.Event()

    async def stall(client, base_url):
        client.cookies.set("partial", "example")
        started.set()
        await asyncio.Event().wait()

    auth = AsyncMock(side_effect=stall)
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    if not cancel:
        app.config.timeout = 0.05
    task = asyncio.create_task(app.ensure_authenticated())
    await asyncio.wait_for(started.wait(), 2)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else httpx.TimeoutException):
        await task
    assert not app.client.cookies
    auth.side_effect = None
    await app.ensure_authenticated()
    assert auth.await_count == 2


@pytest.mark.parametrize("kind", ["api", "write", "log"])
@respx.mock
async def test_failed_refresh_discards_partial_session(mock_ctx, monkeypatch, kind):
    app = helpers.app(mock_ctx)
    app.config.use_kerberos = True
    app.config.read_only = False
    route = respx.route(method="POST" if kind == "write" else "GET", url=BASE + "/api/x")
    route.respond(401)

    async def reject(client, _base):
        client.cookies.set("partial", "private")
        client.headers["Authorization"] = "private"
        raise RuntimeError("callback?code=private")

    login = AsyncMock(side_effect=reject)
    monkeypatch.setattr(helpers, "kerberos_auth", login)
    with pytest.raises(ValueError, match="Kerberos") as exc:
        if kind == "api":
            await helpers.api(mock_ctx, "/x")
        elif kind == "write":
            await helpers.api_post(mock_ctx, "/x", {})
        else:
            await helpers.stream_log(app, BASE + "/api/x")
    assert "private" not in str(exc.value)
    assert not app.client.cookies and "authorization" not in app.client.headers
    assert route.call_count == 1

    login.side_effect = None
    respx.get(BASE + "/api/recovered").respond(json=[])
    assert await helpers.api(mock_ctx, "/recovered") == []
    assert login.await_count == 2


@respx.mock
async def test_write_cannot_use_unverified_refresh(mock_ctx, monkeypatch):
    app = helpers.app(mock_ctx)
    app.config.use_kerberos = True
    app.config.read_only = False
    started, finish = asyncio.Event(), asyncio.Event()

    async def refresh(client, _base):
        client.headers["Authorization"] = "partial"
        started.set()
        await finish.wait()
        client.headers["Authorization"] = "verified"

    monkeypatch.setattr(helpers, "kerberos_auth", refresh)
    respx.get(BASE + "/api/x").mock(side_effect=[httpx.Response(401), httpx.Response(200, json=[])])
    write = respx.post(BASE + "/api/change").respond(json={})
    read = asyncio.create_task(helpers.api(mock_ctx, "/x"))
    await asyncio.wait_for(started.wait(), 2)
    post = asyncio.create_task(helpers.api_post(mock_ctx, "/change", {}))
    await asyncio.sleep(0)
    finish.set()
    await asyncio.gather(read, post)
    assert write.call_count == 1
    assert write.calls[0].request.headers["Authorization"] == "verified"


@respx.mock
async def test_cancelled_refresh_clears_partial_credentials(mock_ctx, monkeypatch):
    app = helpers.app(mock_ctx)
    app.config.use_kerberos = True
    started = asyncio.Event()

    async def refresh(client, _base):
        client.cookies.set("partial", "private")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(helpers, "kerberos_auth", refresh)
    respx.get(BASE + "/api/x").respond(401)
    request = asyncio.create_task(helpers.api(mock_ctx, "/x"))
    await asyncio.wait_for(started.wait(), 2)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not app.client.cookies and app._login_pending


@respx.mock
async def test_relative_redirect_stays_on_sso_host(kerberos, monkeypatch):
    monkeypatch.setattr(
        sys.modules["gssapi"].SecurityContext.return_value.step, "return_value", b"sample"
    )
    tenants = respx.get(BASE + "/api/tenants")
    tenants.side_effect = [
        httpx.Response(302, headers={"location": "https://sso.example.org/auth/start"}),
        httpx.Response(200, json=[]),
    ]
    respx.get("https://sso.example.org/auth/start").respond(302, headers={"location": "step"})
    check = respx.get("https://sso.example.org/auth/step")
    check.side_effect = [
        httpx.Response(401, headers={"www-authenticate": "Negotiate"}),
        httpx.Response(302, headers={"location": BASE + "/callback"}),
    ]
    respx.get(BASE + "/callback").respond(200)
    await helpers.app(kerberos).ensure_authenticated()
    assert check.call_count == 2 and tenants.call_count == 2


@pytest.mark.parametrize(
    "location", ["http://sso.example.org/start", "https://user@sso.example.org/start"]
)
@respx.mock
async def test_reject_unsafe_sign_in_redirects(kerberos, location):
    respx.get(BASE + "/api/tenants").respond(302, headers={"location": location})
    other = respx.get(location).respond(403)
    with pytest.raises(ValueError, match="Kerberos"):
        await helpers.app(kerberos).ensure_authenticated()
    assert not other.called


@respx.mock
async def test_callback_400_starts_fresh_flow_without_replaying_code(kerberos, monkeypatch):
    """The rejected callback is single-use, even if a fresh login is permitted."""
    monkeypatch.setattr(
        sys.modules["gssapi"].SecurityContext.return_value.step, "return_value", b"sample"
    )
    endpoint = respx.get(BASE + "/api/tenants")
    endpoint.side_effect = [
        httpx.Response(302, headers={"location": "https://sso.example.org/start"}),
        httpx.Response(302, headers={"location": "https://sso.example.org/start"}),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[]),
    ]
    sign_in = respx.get("https://sso.example.org/start")
    sign_in.side_effect = [
        httpx.Response(401, headers={"www-authenticate": "Negotiate"}),
        httpx.Response(302, headers={"location": BASE + "/callback?code=expired"}),
        httpx.Response(401, headers={"www-authenticate": "Negotiate"}),
        httpx.Response(302, headers={"location": BASE + "/callback?code=current"}),
    ]
    bad = respx.get(BASE + "/callback?code=expired").respond(400)
    good = respx.get(BASE + "/callback?code=current").respond(200)
    with patch("mcp_zuul.helpers._login_sleep") as delay:
        assert await helpers.api(kerberos, "/tenants") == []
    delay.assert_awaited_once()
    assert bad.call_count == good.call_count == 1
    assert endpoint.call_count == 4


@pytest.mark.parametrize("status", [400, 401, 403, 429])
@respx.mock
async def test_non_transient_login_failure_is_not_retried(kerberos, status):
    endpoint = respx.get(BASE + "/api/tenants").respond(status)
    with pytest.raises(ValueError, match="Kerberos authentication failed"):
        await helpers.api(kerberos, "/tenants")
    assert endpoint.call_count == 1


@pytest.mark.parametrize("body", [b"<html>Login</html>", b'{"login":true}', b'["bad"]'])
@respx.mock
async def test_login_page_is_not_a_session(kerberos, body):
    tenant = respx.get(BASE + "/api/tenants")
    tenant.side_effect = [
        httpx.Response(200),
        httpx.Response(200, content=body),
        httpx.Response(200),
        httpx.Response(200, json=[{"name": "example"}]),
    ]
    route = respx.get(BASE + "/api/example").respond(json={"ok": True})
    with pytest.raises(ValueError, match="Kerberos"):
        await helpers.api(kerberos, "/example")
    assert not route.called
    assert await helpers.api(kerberos, "/example") == {"ok": True}
    assert route.call_count == 1


@respx.mock
async def test_late_login_cannot_authorize_a_write(kerberos, monkeypatch):
    app = helpers.app(kerberos)
    app.config.read_only = False
    route = respx.post(BASE + "/api/example").respond(json={"ok": True})
    loop = asyncio.get_running_loop()
    now = loop.time()

    async def late_login(client, base_url):
        client.cookies.set("partial", "value")
        monkeypatch.setattr(loop, "time", lambda: now + app.config.timeout + 1)

    monkeypatch.setattr(helpers, "kerberos_auth", late_login)
    with pytest.raises(httpx.TimeoutException):
        await helpers.api_post(kerberos, "/example", {})
    assert not route.called
    assert not app.client.cookies
    new_login = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", new_login)
    assert await helpers.api_post(kerberos, "/example", {}) == {"ok": True}
    new_login.assert_awaited_once()


@pytest.mark.parametrize("challenge", [None, 0])
async def test_late_login_shares_timeout_with_waiters(kerberos, monkeypatch, challenge):
    app = helpers.app(kerberos)
    started, finish = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    clock = loop.time

    async def late_login(client, base_url):
        started.set()
        await finish.wait()
        client.cookies.set("session", "example")
        monkeypatch.setattr(loop, "time", lambda: clock() + 10)

    auth = AsyncMock(side_effect=late_login)
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    # The login owner's request expires first. The waiter still has time left.
    app.config.timeout = 30
    monkeypatch.setattr(helpers, "remaining_log_time", lambda: 30 if started.is_set() else 5)
    owner = asyncio.create_task(app.ensure_authenticated(challenge=challenge))
    await asyncio.wait_for(started.wait(), 2)
    waiter = asyncio.create_task(app.ensure_authenticated(challenge=challenge))
    await asyncio.sleep(0)
    finish.set()
    errors = await asyncio.gather(owner, waiter, return_exceptions=True)
    assert all(isinstance(error, httpx.TimeoutException) for error in errors), errors
    auth.assert_awaited_once()
    assert not app.client.cookies

    auth.side_effect = None
    await app.ensure_authenticated()
    assert auth.await_count == 2


@respx.mock
async def test_token_generation_runs_off_event_loop(kerberos):
    import threading

    threads = []

    def step(token):
        threads.append(threading.get_ident())
        return b"response"

    sys.modules["gssapi"].SecurityContext.return_value.step.side_effect = step
    tenant = respx.get(BASE + "/api/tenants")
    tenant.side_effect = [
        httpx.Response(401, headers={"www-authenticate": "Negotiate"}),
        httpx.Response(200),
        httpx.Response(200, json=[]),
    ]
    await helpers.app(kerberos).ensure_authenticated()
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()
