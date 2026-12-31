"""Concurrent retries and diagnostics should stay bounded and independent of payloads."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx
from anyio import CancelScope

from mcp_zuul import errors, helpers
from mcp_zuul.tools import _console


def test_read_retry_window_is_per_lifespan_and_recovers(config):
    client = AsyncMock()
    first = helpers.AppContext(client, client, config)
    second = helpers.AppContext(client, client, config)
    for _ in range(20):
        assert first.allow_read_retry(0)
    assert not first.allow_read_retry(59.99)
    assert second.allow_read_retry(0)
    assert first.allow_read_retry(60)


@respx.mock
async def test_exhaustion_preserves_original_error_without_sleep(mock_ctx, monkeypatch, caplog):
    a = helpers.app(mock_ctx)
    sleep = AsyncMock()
    proxy = SimpleNamespace(**vars(asyncio))
    proxy.sleep = sleep
    monkeypatch.setattr(helpers, "asyncio", proxy)
    route = respx.get(f"{a.config.base_url}/api/private-change").respond(503)
    with caplog.at_level(logging.INFO, logger="zuul-mcp"):
        for _ in range(21):
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await helpers.api(mock_ctx, "/private-change")
            assert exc.value.response.status_code == 503
    assert route.call_count == 41
    assert sleep.await_count == 20
    assert "private-change" not in " ".join(
        r.getMessage() for r in caplog.records if r.name == "zuul-mcp"
    )
    respx.get(f"{a.config.base_url}/api/healthy").respond(200, json=[])
    assert await helpers.api(mock_ctx, "/healthy") == []


@pytest.mark.parametrize("kind", ["get", "log", "post"])
@respx.mock
async def test_stale_challenge_reuses_intervening_auth_refresh(mock_ctx, monkeypatch, kind):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    auth = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", auth)

    def stale(request):
        # A different request finished authentication during this round-trip.
        a._auth_generation += 1
        return httpx.Response(401)

    method = "POST" if kind == "post" else "GET"
    url = f"{a.config.base_url}/api/resource"
    route = respx.route(method=method, url=url).mock(
        side_effect=[stale, httpx.Response(200, json={"ok": True})]
    )
    if kind == "log":
        assert (await helpers.fetch_log_url(a, url)).json() == {"ok": True}
    elif kind == "post":
        assert await helpers.api_post(mock_ctx, "/resource", {"value": 1}) == {"ok": True}
        assert route.calls[0].request.content == route.calls[1].request.content
    else:
        assert await helpers.api(mock_ctx, "/resource") == {"ok": True}
    assert route.call_count == 2
    auth.assert_not_awaited()


async def test_error_cleaning_processes_only_a_bounded_prefix(monkeypatch):
    seen = []
    monkeypatch.setattr(errors, "_clean_body", lambda body: seen.append(len(body)) or "bad")

    @errors.handle_errors
    async def failure():
        response = httpx.Response(
            503, text="bad " * 100_000, request=httpx.Request("GET", "https://example.com")
        )
        response.raise_for_status()

    result = await failure()
    assert "503" in result and "truncated" in result
    assert seen and max(seen) <= 4096


async def test_always_ready_console_makes_progress_for_other_tasks():
    progress = []

    async def frames():
        asyncio.get_running_loop().call_soon(progress.append, "tick")
        for _ in range(500):
            yield b"job | ok\n"

    rows = 0
    async for _ in _console._console_chunks(frames(), 3):
        rows += 1
        if rows == 250:
            assert progress == ["tick"]
    assert rows == 501


@respx.mock
async def test_api_budget_spans_retry_backoff(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    budget = asyncio.timeout(None)
    route = respx.get(f"{a.config.base_url}/api/test").respond(503)
    entered = asyncio.Event()

    async def stall(delay):
        entered.set()
        budget.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    proxy = SimpleNamespace(**vars(asyncio))
    proxy.sleep = stall
    from mcp_zuul import log_work

    proxy.timeout = lambda delay: budget if delay is None else asyncio.timeout(delay)
    monkeypatch.setattr(log_work, "asyncio", proxy)
    monkeypatch.setattr(helpers, "asyncio", proxy)
    async with asyncio.timeout(1):
        with pytest.raises(httpx.TimeoutException):
            await helpers.api(mock_ctx, "/test")
    assert entered.is_set()
    assert route.call_count == 1


@respx.mock
async def test_stream_timing_is_bounded_and_private(mock_ctx, caplog):
    a = helpers.app(mock_ctx)
    url = "https://logs.example.com/private-id?token=private-token"
    respx.get(url).respond(200, content=b"private-log")
    with caplog.at_level(logging.DEBUG, logger="zuul-mcp"):
        assert await helpers.stream_log(a, url) == (b"private-log", False)
    rows = [r.getMessage() for r in caplog.records if r.name == "zuul-mcp"]
    assert any("headers_ms=" in r and "body_ms=" in r and "bytes_bucket=" in r for r in rows)
    assert "private" not in " ".join(rows)


@pytest.mark.parametrize("source", ["log", "api"])
@respx.mock
async def test_expired_challenge_cannot_trigger_auth_or_replay(mock_ctx, monkeypatch, source):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    auth = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    url = f"{a.config.base_url}/api/secret"

    with a.log_capacity.request() as work:

        def late_challenge(request):
            work.deadline = 0
            return httpx.Response(401)

        route = respx.get(url).mock(side_effect=[late_challenge, httpx.Response(200, json=[])])
        with pytest.raises(httpx.TimeoutException):
            if source == "api":
                await helpers.api(mock_ctx, "/secret")
            else:
                await helpers.stream_log(a, url)
    auth.assert_not_awaited()
    assert route.call_count == 1


async def test_error_response_with_non_text_charset_still_reports_status():
    @errors.handle_errors
    async def failure():
        httpx.Response(
            503,
            headers={"Content-Type": "text/plain; charset=idna"},
            content=b"unavailable",
            request=httpx.Request("GET", "https://example.com"),
        ).raise_for_status()

    assert "503: unavailable" in await failure()


@respx.mock
async def test_standalone_server_does_not_log_signed_request_urls(mock_ctx, monkeypatch, caplog):
    from mcp_zuul import Config, main, mcp

    monkeypatch.setattr(Config, "from_env", lambda: helpers.app(mock_ctx).config)
    monkeypatch.setattr(mcp, "run", lambda **kwargs: None)
    with caplog.at_level(logging.INFO, logger="httpx"):
        main()
        url = "https://logs.example.com/private-job?token=private-token"
        respx.get(url).respond(content=b"ok")
        await helpers.stream_log(helpers.app(mock_ctx), url)
    assert "private" not in caplog.text


@pytest.mark.parametrize("compare", [False, True])
async def test_structured_prompt_reads_share_metadata_deadline(mock_ctx, monkeypatch, compare):
    from mcp_zuul import log_work, prompts

    seen = []

    async def metadata(*args):
        work = log_work._current.get()
        seen.append(work.deadline if work else None)
        if args[1].endswith("/builds"):
            return []
        return {"result": "FAILURE", "job_name": "test", "log_url": "https://logs.example.com"}

    async def output(*args):
        seen.append(log_work._current.get().deadline)
        return [], [], True

    monkeypatch.setattr(prompts, "api", metadata)
    monkeypatch.setattr(prompts, "_fetch_job_output", output)
    if compare:
        await prompts.compare_builds("one", "two", ctx=mock_ctx)
    else:
        await prompts.debug_build("one", ctx=mock_ctx)
    assert len(seen) == (4 if compare else 3)
    assert None not in seen and len(set(seen)) == 1


async def test_failed_structured_candidate_released_before_fallback(mock_ctx, monkeypatch):
    import weakref

    from mcp_zuul.tools import _common

    refs = []

    async def respond(*args):
        if refs:
            assert refs[0]() is None
            return httpx.Response(200, json=[])
        response = httpx.Response(200, content=b"invalid")
        refs.append(weakref.ref(response))
        return response

    monkeypatch.setattr(_common, "fetch_log_url", respond)
    assert await _common._fetch_job_output(mock_ctx, "https://logs.example.com") == ([], [], True)


@respx.mock
@pytest.mark.parametrize("kind", ["api", "log"])
async def test_cancel_scope_allows_response_teardown(mock_ctx, kind):
    closed = False

    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            scope.cancel()
            await asyncio.sleep(0)
            yield b""

        async def aclose(self):
            nonlocal closed
            await asyncio.sleep(0)
            closed = True

    app = helpers.app(mock_ctx)
    url = f"{app.config.base_url}/api/x"
    respx.get(url).mock(return_value=httpx.Response(200, stream=Interrupted()))
    with CancelScope() as scope:
        if kind == "api":
            await helpers.api(mock_ctx, "/x")
        else:
            await helpers.stream_log(app, url)
    assert scope.cancelled_caught and closed


@respx.mock
async def test_scope_cancelled_while_closing_cannot_return_a_partial_success(mock_ctx):
    closed = False

    class EarlyClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"too long"

        async def aclose(self):
            nonlocal closed
            scope.cancel()
            await asyncio.sleep(0)
            closed = True

    app = helpers.app(mock_ctx)
    url = f"{app.config.base_url}/logs/x"
    respx.get(url).mock(return_value=httpx.Response(200, stream=EarlyClose()))
    with CancelScope() as scope:
        await helpers.fetch_log_url(app, url, max_bytes=1)
        pytest.fail("cancelled read returned a truncated payload")
    assert scope.cancelled_caught and closed


@respx.mock
async def test_api_timeout_cannot_interrupt_caller_cleanup(mock_ctx):
    a = helpers.app(mock_ctx)
    a.config.timeout = 0.15
    started = asyncio.Event()
    closed = asyncio.Event()

    class SlowClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.Future()
            yield b""

        async def aclose(self):
            await asyncio.sleep(0.2)
            closed.set()

    respx.get(f"{a.config.base_url}/api/test").mock(
        return_value=httpx.Response(200, stream=SlowClose())
    )
    async with asyncio.timeout(3):
        task = asyncio.create_task(helpers.api(mock_ctx, "/test"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


@pytest.mark.parametrize("early", [False, True])
@respx.mock
async def test_native_cancellation_during_response_close_waits_for_teardown(mock_ctx, early):
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PausedClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"payload"

        async def aclose(self):
            started.set()
            await release.wait()
            closed.set()

    app = helpers.app(mock_ctx)
    url = f"{app.config.base_url}/api/x"
    respx.get(url).mock(return_value=httpx.Response(200, stream=PausedClose()))
    # HTTPX closes automatically on EOF. A truncated read closes in our finalizer.
    read = helpers.fetch_log_url(app, url, max_bytes=1) if early else helpers.api(mock_ctx, "/x")
    async with asyncio.timeout(2):
        task = asyncio.create_task(read)
        try:
            await started.wait()
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


@pytest.mark.parametrize("cancel_read", [False, True])
@respx.mock
async def test_stalled_response_close_has_a_deadline(mock_ctx, monkeypatch, cancel_read):
    reading = asyncio.Event()
    stopped = asyncio.Event()

    class StalledClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            if cancel_read:
                reading.set()
                await asyncio.Event().wait()
            yield b"{}"

        async def aclose(self):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    app = helpers.app(mock_ctx)
    monkeypatch.setattr(helpers, "_CLOSE_TIMEOUT", 0.01)
    respx.get(f"{app.config.base_url}/api/x").mock(
        return_value=httpx.Response(200, stream=StalledClose())
    )
    async with asyncio.timeout(2):
        task = asyncio.create_task(helpers.api(mock_ctx, "/x"))
        if cancel_read:
            await reading.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(httpx.TimeoutException, match="close"):
                await task
    assert stopped.is_set()


async def test_complete_console_frames_split_once_without_losing_fragments(monkeypatch):
    hits = []

    class CompleteFrame(str):
        def find(self, *args):
            hits.append(1)
            return super().find(*args)

    async def chunks(*args):
        yield CompleteFrame("ok\n\n\x1b[32mpassed\x1b[0m\n")
        yield "a" * 4000
        yield "b" * 100 + "\nafter\n"
        yield "c" * 5000 + "\n"
        yield CompleteFrame("last\n")

    monkeypatch.setattr(_console, "_console_chunks", chunks)
    ws = SimpleNamespace(connect=lambda *args, **kwargs: AsyncMock())
    rows, total, clipped = await _console._ws_stream(ws, "wss://example.com", None, None, {}, 6, 3)
    assert (total, clipped) == (6, 2)
    assert list(rows) == ["ok", "passed", "a" * 4000 + "b" * 96, "after", "c" * 4096, "last"]
    assert not hits


_EOF = "Server disconnected without sending a response."


async def _read(ctx, kind, url):
    if kind == "api":
        return await helpers.api(ctx, "/result", {"page": 1})
    if kind == "fetch":
        return (await helpers.fetch_log_url(helpers.app(ctx), url)).json()
    data, _ = await helpers.stream_log(helpers.app(ctx), url)
    return json.loads(data)


@pytest.mark.parametrize("kind", ["api", "fetch", "stream"])
@respx.mock
async def test_get_recovers_once_before_headers(mock_ctx, kind):
    a = helpers.app(mock_ctx)
    url = f"{a.config.base_url}/api/result?page=1"
    route = respx.get(url).mock(
        side_effect=[httpx.RemoteProtocolError(_EOF), httpx.Response(200, json={"ok": True})]
    )
    assert await _read(mock_ctx, kind, url) == {"ok": True}
    assert route.call_count == 2
    assert len(a._read_retries) == 1


@pytest.mark.parametrize("kind", ["api", "fetch", "stream"])
@respx.mock
async def test_get_body_disconnect_never_replays_or_returns_a_prefix(mock_ctx, kind):
    closed = asyncio.Event()

    class Incomplete(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"partial":true}'
            # Even this exact error after header receipt must never replay the GET.
            raise httpx.RemoteProtocolError(_EOF)

        async def aclose(self):
            closed.set()

    a = helpers.app(mock_ctx)
    url = f"{a.config.base_url}/api/result?page=1"
    route = respx.get(url).mock(return_value=httpx.Response(200, stream=Incomplete()))
    with pytest.raises(httpx.RemoteProtocolError):
        await _read(mock_ctx, kind, url)
    assert route.call_count == 1 and closed.is_set()
    assert not a._read_retries


@pytest.mark.parametrize("first,second", [(503, None), (None, 500), (None, None)])
@respx.mock
async def test_status_and_disconnect_share_one_retry(mock_ctx, monkeypatch, first, second):
    a = helpers.app(mock_ctx)
    proxy = SimpleNamespace(**vars(asyncio))
    proxy.sleep = AsyncMock()
    monkeypatch.setattr(helpers, "asyncio", proxy)
    responses = [
        httpx.Response(s) if s else httpx.RemoteProtocolError(_EOF) for s in (first, second)
    ]
    route = respx.get(f"{a.config.base_url}/api/result").mock(side_effect=responses)
    with pytest.raises(httpx.HTTPStatusError if second else httpx.RemoteProtocolError):
        await helpers.api(mock_ctx, "/result")
    assert route.call_count == 2
    assert len(a._read_retries) == proxy.sleep.await_count == 1


@respx.mock
async def test_log_disconnect_uses_same_lifespan_budget_as_api(mock_ctx):
    a = helpers.app(mock_ctx)
    for _ in range(19):
        assert a.allow_read_retry(helpers._time.monotonic())
    url = "https://logs.example.com/log"
    route = respx.get(url).mock(side_effect=httpx.RemoteProtocolError(_EOF))
    with pytest.raises(httpx.RemoteProtocolError):
        await helpers.stream_log(a, url)
    assert route.call_count == 2
    api = respx.get(f"{a.config.base_url}/api/result").respond(503)
    with pytest.raises(httpx.HTTPStatusError):
        await helpers.api(mock_ctx, "/result")
    assert api.call_count == 1


@respx.mock
async def test_read_retry_excludes_mutations_auth_and_redirects(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    endpoint = f"{a.config.base_url}/api/change"
    for method in ("POST", "DELETE"):
        route = respx.route(method=method, url=endpoint).mock(
            side_effect=httpx.RemoteProtocolError(_EOF)
        )
        with pytest.raises(httpx.RemoteProtocolError):
            if method == "POST":
                await helpers.api_post(mock_ctx, "/change", {})
            else:
                await helpers.api_delete(mock_ctx, "/change")
        assert route.call_count == 1
    auth = AsyncMock(side_effect=httpx.RemoteProtocolError(_EOF))
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    respx.get(endpoint).respond(401)
    with pytest.raises(httpx.RemoteProtocolError):
        await helpers.api(mock_ctx, "/change")
    auth.assert_awaited_once()
    redirected = "https://logs.example.com/redirect"
    login = "https://login.example.com/sso"
    route = respx.get(redirected).respond(302, headers={"Location": login})
    target = respx.get(login).mock(side_effect=httpx.RemoteProtocolError(_EOF))
    with pytest.raises(httpx.RemoteProtocolError):
        await helpers.stream_log(a, redirected)
    assert route.call_count == target.call_count == 1
    assert not a._read_retries


@respx.mock
async def test_other_protocol_errors_are_private_and_not_replayed(mock_ctx, caplog):
    a = helpers.app(mock_ctx)
    url = "https://logs.example.com/private?key=abcdef"
    route = respx.get(url).mock(side_effect=httpx.RemoteProtocolError("bad headers " + url))
    result = json.loads(await errors.handle_errors(helpers.stream_log)(a, url))
    assert "error" in result
    assert "private" not in result["error"] and "private" not in caplog.text
    assert route.call_count == 1 and not a._read_retries


@pytest.mark.parametrize("cancel", [False, True])
@respx.mock
async def test_log_retry_wait_honors_cancellation_and_original_deadline(
    mock_ctx, monkeypatch, cancel
):
    a = helpers.app(mock_ctx)
    url = "https://logs.example.com/private"
    route = respx.get(url).mock(side_effect=httpx.RemoteProtocolError(_EOF))
    waiting = asyncio.Event()
    with a.log_capacity.request() as work:

        async def backoff(delay):
            waiting.set()
            if cancel:
                await asyncio.Future()
            work.deadline = 0

        proxy = SimpleNamespace(**vars(asyncio))
        proxy.sleep = backoff
        monkeypatch.setattr(helpers, "asyncio", proxy)
        async with asyncio.timeout(1):
            task = asyncio.create_task(helpers.stream_log(a, url))
            if cancel:
                await waiting.wait()
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else httpx.TimeoutException):
                await task
    assert route.call_count == 1 and waiting.is_set()


@pytest.mark.parametrize("kind", ["fetch", "stream"])
@respx.mock
async def test_log_retry_reuses_parsed_target_but_rebuilds_request(mock_ctx, monkeypatch, kind):
    a = helpers.app(mock_ctx)
    target = "https://ZUUL.EXAMPLE.COM:443/logs/a%2Fb?name=a%20b"
    route = respx.get(target).mock(
        side_effect=[httpx.RemoteProtocolError(_EOF), httpx.Response(200, json={"ok": True})]
    )
    build = Mock(wraps=a.client.build_request)
    monkeypatch.setattr(a.client, "build_request", build)
    assert await _read(mock_ctx, kind, target) == {"ok": True}
    assert route.call_count == build.call_count == 2
    first, second = (call.args[1] for call in build.call_args_list)
    assert isinstance(first, httpx.URL) and first is second
    assert route.calls[1].request.url.raw_path == b"/logs/a%2Fb?name=a%20b"


@respx.mock
async def test_byte_stream_does_not_rebuild_success_response(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    target = "https://logs.example.com/log.txt"
    respx.get(target).respond(content=b"ok")
    # Observe only this module's response construction, not HTTPX itself.
    proxy = SimpleNamespace(**vars(httpx))
    proxy.Response = Mock(wraps=httpx.Response)
    monkeypatch.setattr(helpers, "httpx", proxy)
    assert await helpers.stream_log(a, target) == (b"ok", False)
    proxy.Response.assert_not_called()


@respx.mock
async def test_stream_error_preserves_bounded_decoded_body(mock_ctx, monkeypatch):
    import gzip

    a = helpers.app(mock_ctx)
    target = "https://logs.example.com/log.txt"
    monkeypatch.setattr(helpers, "_MAX_LOG_BYTES", 4)
    respx.get(target).respond(
        403, content=gzip.compress(b"forbidden"), headers={"Content-Encoding": "gzip"}
    )
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await helpers.stream_log(a, target)
    response = caught.value.response
    assert response.request.url == httpx.URL(target)
    assert response.status_code == 403 and response.content == b"forb"
    assert "content-encoding" not in response.headers
    assert response.headers["content-length"] == "4"


@pytest.mark.parametrize(
    "origin",
    [
        "http://zuul.example.com",
        "http://zuul.example.com:443",
        "https://zuul.example.com:0",
        "https://zuul.example.com:8443",
        "https://logs.example.com:443",
        "https://logs.zuul.example.com",
    ],
)
@respx.mock
async def test_log_auth_client_is_scoped_to_origin(mock_ctx, origin):
    a = helpers.app(mock_ctx)
    a.client.headers["Authorization"] = "Bearer private"
    a.client.cookies.set("session", "scoped", domain="zuul.example.com")
    route = respx.get(f"{origin}/log").respond(content=b"ok")
    assert await helpers.stream_log(a, f"{origin}/log") == (b"ok", False)
    assert "authorization" not in route.calls[0].request.headers
    assert "cookie" not in route.calls[0].request.headers
    assert helpers.pick_client(a, "https://ZUUL.EXAMPLE.COM:443/log") is a.client
    a.config.base_url = "https://zuul.example.com:443"
    assert helpers.pick_client(a, httpx.URL("https://zuul.example.com/log")) is a.client


@pytest.mark.parametrize(
    ("base", "target"),
    [
        ("https://zuul.example.com", "HTTPS://ZUUL.EXAMPLE.COM:443"),
        ("HtTpS://zuul.example.com:443", "https://zuul.example.com"),
        ("http://zuul.example.com", "HTTP://zuul.example.com:80"),
    ],
)
@respx.mock
async def test_log_default_port_preserves_session_on_refresh(mock_ctx, monkeypatch, base, target):
    a = helpers.app(mock_ctx)
    a.config.base_url = base
    a.config.use_kerberos = True
    a.client.headers["Authorization"] = "Bearer private"
    a.client.cookies.set("session", "before", domain="zuul.example.com")

    async def refresh(client, base_url):
        assert client is a.client and base_url == base
        client.cookies.set("session", "after", domain="zuul.example.com")

    monkeypatch.setattr(helpers, "kerberos_auth", refresh)
    route = respx.get().mock(side_effect=[httpx.Response(401), httpx.Response(200, content=b"ok")])
    assert await helpers.stream_log(a, f"{target}/log") == (b"ok", False)
    assert [call.request.headers["cookie"] for call in route.calls] == [
        "session=before",
        "session=after",
    ]
    assert all(call.request.headers["authorization"] == "Bearer private" for call in route.calls)
    expected_host = httpx.URL(target).netloc.decode()
    assert all(call.request.headers["host"] == expected_host for call in route.calls)


@pytest.mark.parametrize("kind", ["fetch", "stream"])
@respx.mock
async def test_disconnect_allowance_spans_auth_and_identity(mock_ctx, monkeypatch, kind):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    auth = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    url = f"{a.config.base_url}/api/result"
    route = respx.get(url).mock(
        side_effect=[
            httpx.RemoteProtocolError(_EOF),
            httpx.Response(401),
            httpx.DecodingError("invalid gzip"),
            httpx.RemoteProtocolError(_EOF),
        ]
    )
    with pytest.raises(httpx.RemoteProtocolError):
        await _read(mock_ctx, kind, url)
    assert route.call_count == 4
    assert route.calls[-1].request.headers["accept-encoding"] == "identity"
    auth.assert_awaited_once()
    assert len(a._read_retries) == 1


@respx.mock
async def test_status_retry_cannot_repeat_kerberos_refresh(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    auth = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", auth)
    proxy = SimpleNamespace(**vars(asyncio))
    proxy.sleep = AsyncMock()
    monkeypatch.setattr(helpers, "asyncio", proxy)
    route = respx.get(f"{a.config.base_url}/api/test").mock(
        side_effect=[httpx.Response(x) for x in (401, 503, 401, 401)]
    )
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await helpers.api(mock_ctx, "/test")
    assert exc.value.response.status_code == 401
    auth.assert_awaited_once()
    assert route.call_count == 3


@pytest.mark.parametrize(
    "external",
    ["https://logs.zuul.example.com", "https://zuul.example.com:8443"],
)
@respx.mock
async def test_log_redirect_leaves_api_session_at_origin(mock_ctx, external):
    a = helpers.app(mock_ctx)
    a.client.headers["Authorization"] = "Bearer private"
    # Exercise real host-only cookie parsing, including rotation on the first hop.
    route = respx.get().mock(
        side_effect=[
            httpx.Response(200, headers={"Set-Cookie": "session=first; Secure; Path=/"}),
            httpx.Response(
                302, headers={"Location": "/next", "Set-Cookie": "session=new; Secure; Path=/"}
            ),
            httpx.Response(307, headers={"Location": f"{external}/file"}),
            httpx.Response(
                302,
                headers={
                    "Location": f"{a.config.base_url}/final",
                    "Set-Cookie": "download=ok; Secure; Path=/",
                },
            ),
            httpx.Response(200, content=b"ok"),
        ]
    )
    await a.client.get("/login")
    assert await helpers.stream_log(a, "HTTPS://ZUUL.EXAMPLE.COM:443/log") == (b"ok", False)
    _, start, same, other, back = [call.request for call in route.calls]
    assert start.headers["cookie"] == "session=first"
    assert same.headers["cookie"] == "session=new"
    assert start.headers["authorization"] == same.headers["authorization"] == "Bearer private"
    assert other.url == httpx.URL(f"{external}/file")
    assert back.url == httpx.URL(f"{a.config.base_url}/final")
    for request in (other, back):
        assert "authorization" not in request.headers
        assert "session=" not in request.headers.get("cookie", "")
    assert "download" not in a.client.cookies
    assert a.log_client.cookies["download"] == "ok"


@respx.mock
async def test_log_redirect_external_challenge_does_not_refresh_api(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    refresh = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", refresh)
    url = f"{a.config.base_url}/log"
    external = "https://logs.example.com/download"
    route = respx.get(url).respond(302, headers={"Location": external})
    target = respx.get(external).respond(401)
    assert (await helpers.fetch_log_url(a, url)).status_code == 401
    refresh.assert_not_awaited()
    assert route.call_count == target.call_count == 1


@pytest.mark.parametrize("external", ["/local", "https://logs.example.com/download"])
@respx.mock
async def test_authenticated_log_redirect_does_not_replay_disconnect(mock_ctx, external):
    a = helpers.app(mock_ctx)
    url = f"{a.config.base_url}/log"
    route = respx.get(url).respond(302, headers={"Location": external})
    target = respx.get(httpx.URL(url).join(external)).mock(
        side_effect=httpx.RemoteProtocolError(_EOF)
    )
    with pytest.raises(httpx.RemoteProtocolError):
        await helpers.stream_log(a, url)
    assert route.call_count == target.call_count == 1
    assert not a._read_retries


@respx.mock
async def test_log_redirect_limit_spans_both_clients(mock_ctx):
    a = helpers.app(mock_ctx)
    a.client.max_redirects = 1
    route = respx.get().respond(302, headers={"Location": "https://logs.example.com/download"})
    with pytest.raises(httpx.TooManyRedirects):
        await helpers.stream_log(a, f"{a.config.base_url}/log")
    assert route.call_count == 2


@respx.mock
async def test_log_redirect_upgrade_does_not_forward_api_authorization(mock_ctx):
    a = helpers.app(mock_ctx)
    a.config.base_url = "http://zuul.example.com"
    a.client.headers["Authorization"] = "Bearer private"
    url = "https://zuul.example.com/file"
    route = respx.get().mock(
        side_effect=[httpx.Response(301, headers={"Location": url}), httpx.Response(200)]
    )
    await helpers.fetch_log_url(a, "HTTP://zuul.example.com:80/log")
    assert "authorization" in route.calls[0].request.headers
    assert "authorization" not in route.calls[1].request.headers


@respx.mock
async def test_log_redirect_same_origin_challenge_still_refreshes(mock_ctx, monkeypatch):
    a = helpers.app(mock_ctx)
    a.config.use_kerberos = True
    refresh = AsyncMock()
    monkeypatch.setattr(helpers, "kerberos_auth", refresh)
    url = f"{a.config.base_url}/log"
    route = respx.get(url).respond(302, headers={"Location": "/file"})
    target = respx.get(f"{a.config.base_url}/file").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, content=b"ok")]
    )
    assert await helpers.stream_log(a, url) == (b"ok", False)
    refresh.assert_awaited_once()
    assert route.call_count == target.call_count == 2


@pytest.mark.parametrize(
    "location", ["https://user@logs.example.com/file", "ftp://logs.example.com/file"]
)
@respx.mock
async def test_log_redirect_rejects_userinfo_and_non_http_schemes(mock_ctx, location):
    a = helpers.app(mock_ctx)
    route = respx.get().mock(
        side_effect=[httpx.Response(302, headers={"Location": location}), httpx.Response(200)]
    )
    with pytest.raises(httpx.UnsupportedProtocol, match="Invalid log redirect URL"):
        await helpers.stream_log(a, f"{a.config.base_url}/log")
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("size", "drain"), [(0, True), (96, True), (4096, True), (4097, False), (None, False)]
)
@respx.mock
async def test_log_redirect_drains_only_small_bounded_bodies(mock_ctx, size, drain):
    a = helpers.app(mock_ctx)
    events = []

    class RedirectBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            events.append("read")
            if size:
                yield b"x" * size

        async def aclose(self):
            events.append("closed")

    # Keep HTTP/1.1 connections reusable without ever decoding intermediate content.
    headers = {"Location": "/file", "Content-Encoding": "gzip"}
    if size is not None:
        headers["Content-Length"] = str(size)
    respx.get(f"{a.config.base_url}/log").mock(
        return_value=httpx.Response(302, headers=headers, stream=RedirectBody())
    )
    respx.get(f"{a.config.base_url}/file").respond(200, content=b"ok")
    assert await helpers.stream_log(a, f"{a.config.base_url}/log") == (b"ok", False)
    assert events == (["read", "closed"] if drain else ["closed"])
