"""Configuration credentials belong to the transport, never generated service links."""

import json
from unittest.mock import patch

import httpx
import pytest
import respx

from mcp_zuul.helpers import _sanitize_url
from mcp_zuul.tools import check_health, get_badge, get_build_anomalies, get_change_status
from tests.conftest import make_build, make_buildset, make_status_item

PRIVATE = "https://user:marker@[2001:db8::1]:8443/path%2Fprefix/?key=query-marker#fragment-marker"
PUBLIC = "https://[2001:db8::1]:8443/path%2Fprefix"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (PRIVATE, PUBLIC),
        ("https://host/path;param=x?key=marker", "https://host/path;param=x"),
        ("https://host:443/prefix?token=marker", "https://host:443/prefix"),
        ("http://host:8080/zuul#marker", "http://host:8080/zuul"),
        ("https://name%40org@host/path%3Fsegment", "https://host/path%3Fsegment"),
    ],
)
def test_public_base_preserves_authority_and_encoded_path(url, expected):
    assert _sanitize_url(url) == expected


@pytest.mark.parametrize("url", ["https://host:marker", "https://[marker", "https:///marker"])
def test_invalid_configured_link_does_not_echo_input(url):
    with pytest.raises(ValueError, match=r"^Invalid configured Zuul URL$"):
        _sanitize_url(url)


async def test_status_and_badge_use_public_base(mock_ctx, config):
    config.base_url = PRIVATE
    item = make_status_item()
    item["jobs"][0]["url"] = "console"
    with patch("mcp_zuul.tools._status.api", return_value=[item]):
        (change,) = json.loads(await get_change_status(mock_ctx, "12345"))
    assert change["status_url"] == f"{PUBLIC}/t/test-tenant/status/change/12345,abc123"
    assert change["jobs"][0]["stream_url"] == f"{PUBLIC}/t/test-tenant/console"
    badge = json.loads(await get_badge(mock_ctx, "org/repo"))
    assert badge["badge_url"] == f"{PUBLIC}/tenant/test-tenant/badge"
    assert badge["embed_markdown"] == f"![CI]({PUBLIC}/tenant/test-tenant/badge?project=org%2Frepo)"
    assert config.base_url == PRIVATE


async def test_completed_build_link_uses_public_base(mock_ctx, config):
    config.base_url = PRIVATE
    responses = [[], {"pipelines": []}, [{"uuid": "buildset"}], make_buildset(), []]
    with patch("mcp_zuul.tools._status.api", side_effect=responses):
        change = json.loads(await get_change_status(mock_ctx, "12345"))
    build = change["latest_buildset"]["builds"][0]
    assert build["report_url"] == f"{PUBLIC}/t/test-tenant/build/build-uuid-1"


@respx.mock
async def test_logjuicer_receives_only_public_target(mock_ctx, config):
    config.base_url = PRIVATE
    config.logjuicer_url = "https://reports.example.com"
    submit = respx.put("https://reports.example.com/api/report/new").respond(200, json={"id": 1})
    respx.get("https://reports.example.com/api/report/1/json").respond(200, json=[])
    with patch("mcp_zuul.tools._logjuicer.api", return_value=make_build()):
        result = json.loads(await get_build_anomalies(mock_ctx, uuid="build-id"))
    assert result["report_id"] == "1"
    assert (
        submit.calls.last.request.url.params["target"] == f"{PUBLIC}/t/test-tenant/build/build-id"
    )
    assert config.base_url == PRIVATE


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.HTTPStatusError, ValueError])
async def test_health_errors_do_not_echo_configured_secrets(mock_ctx, config, error):
    config.base_url = PRIVATE
    if error is httpx.HTTPStatusError:
        request = httpx.Request("GET", PRIVATE)
        exc = error(PRIVATE, request=request, response=httpx.Response(403, request=request))
    else:
        exc = error(PRIVATE)
    with patch("mcp_zuul.tools._status.api", side_effect=exc):
        response = await check_health(mock_ctx)
    assert "marker" not in response
    assert json.loads(response)["zuul_url"] == PUBLIC


async def test_fallback_log_omits_exception_details(mock_ctx, caplog):
    responses = [[], {"pipelines": []}, ValueError(PRIVATE)]
    with patch("mcp_zuul.tools._status.api", side_effect=responses):
        result = json.loads(await get_change_status(mock_ctx, "12345"))
    assert result["status"] == "not_in_pipeline"
    assert "ValueError" in caplog.text
    assert "marker" not in caplog.text
