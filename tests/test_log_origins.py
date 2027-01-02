"""Outbound log policy is enforced on the actual request URL before authentication."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from mcp_zuul import helpers
from mcp_zuul.config import Config
from mcp_zuul.tools import (
    browse_build_logs,
    diagnose_build,
    get_build_anomalies,
    get_build_log,
    tail_build_log,
)
from tests.conftest import make_build

API = "https://zuul.example.com"
LOGS = "https://logs.example.com"
BUILD = f"{API}/api/tenant/test-tenant/build/example"
SETTING = "ZUUL_LOG_ALLOWED_ORIGINS"


def configure(mock_ctx, monkeypatch, origins):
    a = helpers.app(mock_ctx)
    monkeypatch.setenv("ZUUL_URL", API)
    monkeypatch.setenv("ZUUL_DEFAULT_TENANT", "test-tenant")
    if origins is not None:
        monkeypatch.setenv(SETTING, origins)
    a.config = Config.from_env()
    return a


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        LOGS + ",",
        "," + LOGS,
        "logs.example.com",
        "file:///logs",
        "https://",
        "https://:443",
        "https://@logs.example.com",
        "https://user:private@logs.example.com",
        LOGS + "/",
        LOGS + "/path",
        LOGS + "?key=private",
        LOGS + "#private",
        "https://*.example.com",
        "https://bad host",
        "https://[::1",
        "https://bad..host",
        LOGS + ":",
        LOGS + ":0",
        LOGS + ":65536",
        LOGS + ":private",
        API + ", " + LOGS + "/path",
    ],
)
def test_invalid_log_origin_configuration_is_private(monkeypatch, value):
    monkeypatch.setenv("ZUUL_URL", API)
    monkeypatch.setenv(SETTING, value)
    with pytest.raises(ValueError, match=SETTING) as exc:
        Config.from_env()
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("reader", [helpers.fetch_log_url, helpers.stream_log, helpers.log_exists])
@pytest.mark.parametrize(
    ("origins", "target"),
    [
        (None, "https://user:private@zuul.example.com/file"),
        (None, "https://@logs.example.com/file"),
        (None, "https:///file"),
        (None, "https://logs.example.com:private/file"),
        (LOGS, API + "/file"),
        (LOGS, "http://logs.example.com/file"),
        (LOGS, LOGS + ":8443/file"),
        (LOGS, "https://child.logs.example.com/file"),
    ],
)
@respx.mock
async def test_rejected_logs_do_not_authenticate_or_send(
    mock_ctx, monkeypatch, reader, origins, target
):
    a = configure(mock_ctx, monkeypatch, origins)
    auth = AsyncMock()
    monkeypatch.setattr(a, "ensure_authenticated", auth)
    with pytest.raises(ValueError) as exc:
        await reader(a, target + "?signature=private")
    assert "private" not in str(exc.value)
    assert "example.com" not in str(exc.value)
    auth.assert_not_awaited()
    assert not respx.calls


@pytest.mark.parametrize(
    ("origins", "target", "authenticated"),
    [
        (None, LOGS, False),
        (None, API, True),
        (" HTTPS://ZUUL.EXAMPLE.COM:443, " + LOGS, API, True),
        (LOGS, "HTTPS://LOGS.EXAMPLE.COM:443", False),
        ("HTTP://logs.example.com:80", "http://logs.example.com", False),
        ("https://[::1]:8443", "https://[::1]:8443", False),
        ("https://[2001:db8::a]", "https://[2001:DB8:0:0:0:0:0:A]", False),
        ("https://bücher.example", "https://xn--bcher-kva.example", False),
    ],
)
@respx.mock
async def test_allowed_log_origins_keep_auth_isolated(
    mock_ctx, monkeypatch, origins, target, authenticated
):
    a = configure(mock_ctx, monkeypatch, origins)
    a.client.headers["Authorization"] = "Bearer synthetic"
    route = respx.get().respond(200, content=b"log")
    assert await helpers.stream_log(a, target + "/file") == (b"log", False)
    assert ("authorization" in route.calls[0].request.headers) is authenticated


@pytest.mark.parametrize("reader", [helpers.fetch_log_url, helpers.stream_log])
@pytest.mark.parametrize(
    "location", ["https://other.example.com/file", "//elsewhere.example.com/file", "https:///file"]
)
@respx.mock
async def test_redirects_checked_even_after_switching_clients(
    mock_ctx, monkeypatch, reader, location
):
    a = configure(mock_ctx, monkeypatch, API + "," + LOGS)
    a.client.headers["Authorization"] = "Bearer synthetic"
    respx.get(API + "/start").respond(302, headers={"Location": LOGS + "/first"})
    respx.get(LOGS + "/first").respond(302, headers={"Location": "/next"})
    respx.get(LOGS + "/next").respond(302, headers={"Location": location + "?signature=private"})
    with pytest.raises((ValueError, httpx.UnsupportedProtocol)) as exc:
        await reader(a, API + "/start")
    assert "private" not in str(exc.value)
    assert len(respx.calls) == 3
    assert ["authorization" in call.request.headers for call in respx.calls] == [True, False, False]


@pytest.mark.parametrize("tool", [get_build_log, tail_build_log, browse_build_logs])
@respx.mock
async def test_denied_direct_and_build_logs_return_safe_errors(mock_ctx, monkeypatch, tool):
    configure(mock_ctx, monkeypatch, LOGS)
    rejected = "https://other.example.com/logs/?ticket=private"
    respx.get(BUILD).respond(json=make_build(log_url=rejected))
    for kwargs in ({"direct_log_url": rejected}, {"uuid": "example"}):
        result = json.loads(await tool(mock_ctx, **kwargs))
        assert SETTING in result["error"]
        assert "private" not in result["error"] and "other.example.com" not in result["error"]
    assert len(respx.calls) == 1


@respx.mock
async def test_diagnosis_head_checks_every_redirect(mock_ctx, monkeypatch):
    a = configure(mock_ctx, monkeypatch, API + "," + LOGS)
    a.client.headers["Authorization"] = "Bearer synthetic"
    respx.get(BUILD).respond(json=make_build(log_url=API + "/logs", result="FAILURE"))
    respx.get().respond(404)
    probes = respx.head().mock(
        side_effect=[
            httpx.Response(302, headers={"Location": LOGS + "/first"}),
            httpx.Response(302, headers={"Location": "https://blocked.example.com/"}),
            httpx.Response(200),
        ]
    )
    await diagnose_build(mock_ctx, uuid="example")
    assert [str(call.request.url) for call in probes.calls] == [
        API + "/logs/fetch-output.log",
        LOGS + "/first",
    ]
    assert "authorization" not in probes.calls[1].request.headers


@respx.mock
async def test_allowed_head_redirect_back_to_api_keeps_session_detached(mock_ctx, monkeypatch):
    a = configure(mock_ctx, monkeypatch, API + "," + LOGS)
    a.client.headers["Authorization"] = "Bearer synthetic"
    a.client.cookies.set("session", "synthetic", domain="zuul.example.com")
    route = respx.head().mock(
        side_effect=[
            httpx.Response(302, headers={"Location": LOGS + "/first"}),
            httpx.Response(302, headers={"Location": API + "/final"}),
            httpx.Response(200),
        ]
    )
    assert await helpers.log_exists(a, API + "/start")
    for header in ("authorization", "cookie"):
        assert [header in c.request.headers for c in route.calls] == [True, False, False]


@respx.mock
async def test_log_policy_does_not_restrict_api_or_logjuicer(mock_ctx, monkeypatch):
    a = configure(mock_ctx, monkeypatch, LOGS)
    a.config.logjuicer_url = "https://reports.example.com"
    respx.get(BUILD).respond(json=make_build())
    respx.put(a.config.logjuicer_url + "/api/report/new").respond(json={"id": "report"})
    respx.get(a.config.logjuicer_url + "/api/report/report/json").respond(json=[])
    assert "error" not in json.loads(await get_build_anomalies(mock_ctx, uuid="example"))
    assert len(respx.calls) == 3
