"""Regression checks for partial files and malformed diagnostic fields."""

import gzip
import json

import httpx
import pytest

from mcp_zuul.parsers import (
    extract_errors,
    extract_inner_recap,
    parse_playbooks,
    parse_rescued_count,
)
from mcp_zuul.tools import _common
from mcp_zuul.tools._tests import _parse_junit_xml


@pytest.mark.parametrize(
    "suffix", [b"", gzip.compress(b"another record")], ids=["missing-end", "extra-member"]
)
async def test_incomplete_gzip_does_not_mask_complete_fallback(mock_ctx, monkeypatch, suffix):
    # The first member is valid JSON even when its footer or the rest is missing.
    first = gzip.compress(b"[]")
    content = first + suffix if suffix else first[:-8]
    assert _common._decompress_gzip(content) == (b"[]", True)

    async def fetch(_app, url):
        if url.endswith(".gz"):
            return httpx.Response(200, content=content)
        return httpx.Response(200, json=[{"playbook": "complete.yaml"}])

    monkeypatch.setattr(_common, "fetch_log_url", fetch)
    playbooks, _, ok = await _common._fetch_job_output(mock_ctx, "https://logs.example/build")
    assert ok and playbooks[0]["playbook"] == "complete.yaml"


def test_exact_gzip_limit_is_complete():
    assert _common._decompress_gzip(gzip.compress(b"data"), max_bytes=4) == (b"data", False)


@pytest.mark.parametrize("time", ["NaN", "-Infinity", "1e309", "invalid"])
def test_junit_ignores_nonfinite_times_without_losing_results(time):
    xml = (
        f'<testsuites><testsuite time="{time}">'
        f'<testcase time="{time}"><failure message="failed"/></testcase></testsuite>'
        '<testsuite time="1.25"><testcase/></testsuite></testsuites>'
    )
    suite = _parse_junit_xml(xml, "results.xml")
    json.dumps(suite, allow_nan=False)
    assert suite["time"] == 1.25
    assert suite["failures"][0]["time"] == 0.0
    assert suite["failed"] == suite["passed"] == 1


def test_junit_duration_sum_stays_valid_json():
    xml = "<testsuites>" + '<testsuite time="1e308"><testcase/></testsuite>' * 2 + "</testsuites>"
    suite = _parse_junit_xml(xml, "results.xml")
    json.dumps(suite, allow_nan=False)
    assert suite["tests"] == 2


def test_nested_ansible_output_preserves_failure_with_bounded_previews():
    text = "fatal:" + " " * 8000 + "[node]: FAILED!\nPLAY RECAP " + "*" * 8000
    text += "\n" + "long-host" * 900 + " : failed=1 rescued=2"
    recap = extract_inner_recap(text)
    assert len(recap) <= 1001
    assert "failed=1 rescued=2" in recap
    errors = extract_errors(text)
    assert errors and all(len(item) <= 500 for item in errors)


def test_unusable_rescued_count_cannot_discard_diagnosis():
    assert parse_rescued_count("rescued=" + "1" * 5000) == 0


@pytest.mark.parametrize("invocation", [None, "omitted", []])
def test_optional_invocation_does_not_discard_task_failure(invocation):
    result = {"failed": True, "invocation": invocation, "stderr": "task failed"}
    play = {"tasks": [{"hosts": {"node": result}}]}
    _, failures = parse_playbooks([{"stats": {"node": {"failures": 1}}, "plays": [play]}])
    assert failures[0]["stderr"] == "task failed"
    assert "invocation" not in failures[0]
