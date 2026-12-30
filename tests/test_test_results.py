"""Tests for test results parsing (get_build_test_results)."""

import asyncio
import json

import httpx
import pytest
import respx

from mcp_zuul.tools import get_build_test_results
from tests.conftest import make_build


def _junit_xml(
    tests: int = 3,
    failures: int = 0,
    errors: int = 0,
    skipped: int = 0,
    time: float = 100.0,
) -> str:
    """Generate a JUnit XML string for testing."""
    cases = []
    for i in range(skipped):
        cases.append(
            f'<testcase name="test_skip_{i}" time="0.0"><skipped>reason</skipped></testcase>'
        )
    for i in range(failures):
        cases.append(
            f'<testcase classname="tests.TestFoo" name="test_fail_{i}" time="1.5">'
            f'<failure message="assert False" type="AssertionError">traceback</failure>'
            f"</testcase>"
        )
    for i in range(errors):
        cases.append(
            f'<testcase classname="tests.TestFoo" name="test_err_{i}" time="0.5">'
            f'<error message="RuntimeError" type="RuntimeError">traceback</error>'
            f"</testcase>"
        )
    passed = tests - failures - errors - skipped
    for i in range(max(0, passed)):
        cases.append(f'<testcase classname="tests.TestFoo" name="test_pass_{i}" time="2.0"/>')
    return (
        f'<testsuite name="tempest" tests="{tests}" failures="{failures}" '
        f'errors="{errors}" time="{time}">' + "\n".join(cases) + "</testsuite>"
    )


def _manifest_with_xml(
    path: str = "controller/ci-framework-data/tests/test_operator/tempest-tests-tempest/tempest_results.xml",
) -> dict:
    """Create a zuul-manifest.json structure with a test XML."""
    parts = path.split("/")
    tree: list = []
    current = tree
    for i, part in enumerate(parts):
        node: dict = {"name": part}
        if i < len(parts) - 1:
            node["children"] = []
            current.append(node)
            current = node["children"]
        else:
            current.append(node)
    return {"tree": tree}


class TestGetBuildTestResults:
    @respx.mock
    async def test_parses_successful_results(self, mock_ctx):
        build = make_build(uuid="test-uuid", result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/test-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(
                200,
                json=_manifest_with_xml(),
            )
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(
            return_value=httpx.Response(
                200, text=_junit_xml(tests=10, failures=0, skipped=3, time=500.0)
            )
        )
        result = json.loads(await get_build_test_results(mock_ctx, uuid="test-uuid"))
        assert result["job"] == "test-job"
        assert result["suite_count"] == 1
        assert result["totals"]["tests"] == 10
        assert result["totals"]["passed"] == 7
        assert result["totals"]["skipped"] == 3
        assert result["totals"]["failed"] == 0

    @respx.mock
    async def test_parses_failed_tests(self, mock_ctx):
        build = make_build(uuid="fail-uuid", result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(
            return_value=httpx.Response(
                200, text=_junit_xml(tests=5, failures=2, errors=1, skipped=0)
            )
        )
        result = json.loads(await get_build_test_results(mock_ctx, uuid="fail-uuid"))
        assert result["totals"]["failed"] == 2
        assert result["totals"]["errored"] == 1
        assert result["totals"]["passed"] == 2
        suite = result["test_suites"][0]
        assert len(suite["failures"]) == 3  # 2 failures + 1 error
        assert suite["failures"][0]["name"] == "test_fail_0"
        assert suite["failures"][0]["message"] == "assert False"

    @pytest.mark.parametrize("status, expected", [(404, "all_passed"), (200, "partial")])
    @respx.mock
    async def test_missing_or_malformed_manifest_falls_back(self, mock_ctx, status, expected):
        build = make_build(uuid="fb-uuid")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fb-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(status, json={})
        )
        # Fallback path exists
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(200, text=_junit_xml(tests=3, failures=0)))
        # Tobiko fallback doesn't exist
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tobiko-tests-tobiko/tobiko_results.xml"
        ).mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_test_results(mock_ctx, uuid="fb-uuid"))
        assert result["status"] == expected
        assert result["suite_count"] == 1
        assert result["totals"]["tests"] == 3
        assert len(respx.calls) == 4  # build, manifest, two fallback requests

    @respx.mock
    async def test_no_results_found(self, mock_ctx):
        build = make_build(uuid="no-tests")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/no-tests").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json={"tree": []})
        )
        # Fallback paths don't exist
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(404))
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tobiko-tests-tobiko/tobiko_results.xml"
        ).mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_test_results(mock_ctx, uuid="no-tests"))
        assert "error" in result
        assert "No test results" in result["error"]

    @respx.mock
    async def test_accepts_url(self, mock_ctx):
        build = make_build(uuid="url-uuid")
        respx.get("https://zuul.example.com/api/tenant/my-tenant/build/url-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(200, text=_junit_xml(tests=1)))
        result = json.loads(
            await get_build_test_results(
                mock_ctx, url="https://zuul.example.com/t/my-tenant/build/url-uuid"
            )
        )
        assert result["totals"]["tests"] == 1

    @respx.mock
    async def test_skips_non_junit_xml(self, mock_ctx):
        build = make_build(uuid="non-junit")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/non-junit").mock(
            return_value=httpx.Response(200, json=build)
        )
        manifest = {
            "tree": [
                {
                    "name": "controller",
                    "children": [
                        {
                            "name": "ci-framework-data",
                            "children": [
                                {
                                    "name": "tests",
                                    "children": [{"name": "config.xml"}],
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        respx.get(f"{build['log_url']}controller/ci-framework-data/tests/config.xml").mock(
            return_value=httpx.Response(200, text="<config><setting>value</setting></config>")
        )
        # Fallback paths
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(404))
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tobiko-tests-tobiko/tobiko_results.xml"
        ).mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_test_results(mock_ctx, uuid="non-junit"))
        assert "error" in result
        assert "none contained valid" in result["error"]
        assert result["status"] == "partial"

    async def test_no_log_url_completed(self, mock_ctx):
        """Completed build with no log_url should mention lost/aborted logs."""
        build = make_build(uuid="no-log", log_url=None)
        build["log_url"] = None
        respx.mock(assert_all_mocked=False)
        with respx.mock:
            respx.get("https://zuul.example.com/api/tenant/test-tenant/build/no-log").mock(
                return_value=httpx.Response(200, json=build)
            )
            result = json.loads(await get_build_test_results(mock_ctx, uuid="no-log"))
        assert "error" in result
        assert "lost" in result["error"] or "aborted" in result["error"]

    async def test_no_log_url_in_progress(self, mock_ctx):
        """In-progress build should return status-aware error."""
        build = make_build(uuid="in-prog", log_url=None)
        build["log_url"] = None
        build["result"] = None
        with respx.mock:
            respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
                return_value=httpx.Response(200, json=build)
            )
            result = json.loads(await get_build_test_results(mock_ctx, uuid="in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]

    @respx.mock
    async def test_testsuites_wrapper(self, mock_ctx):
        """Handle <testsuites> wrapper around multiple <testsuite> elements."""
        build = make_build(uuid="multi-uuid")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/multi-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        xml = (
            "<testsuites>"
            '<testsuite name="suite1" tests="2" time="10">'
            '<testcase name="test_a" time="5"/>'
            '<testcase name="test_b" time="5"/>'
            "</testsuite>"
            '<testsuite name="suite2" tests="1" time="3">'
            '<testcase name="test_c" time="3"/>'
            "</testsuite>"
            "</testsuites>"
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(200, text=xml))
        result = json.loads(await get_build_test_results(mock_ctx, uuid="multi-uuid"))
        assert result["totals"]["tests"] == 3
        assert result["totals"]["passed"] == 3

    @respx.mock
    async def test_empty_time_attribute(self, mock_ctx):
        """Handle testcases with empty or missing time attributes."""
        build = make_build(uuid="empty-time")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/empty-time").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        xml = (
            '<testsuite tests="2" time="">'
            '<testcase name="test_a" time=""><failure message="bad"/></testcase>'
            '<testcase name="test_b"/>'
            "</testsuite>"
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(return_value=httpx.Response(200, text=xml))
        result = json.loads(await get_build_test_results(mock_ctx, uuid="empty-time"))
        assert result["totals"]["failed"] == 1
        assert result["totals"]["passed"] == 1
        assert result["test_suites"][0]["failures"][0]["time"] == 0.0

    @respx.mock
    async def test_failures_only_filters_passed_suites(self, mock_ctx):
        """failures_only=True (default) should omit suites with zero failures."""
        build = make_build(uuid="fo-uuid", result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fo-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(
            return_value=httpx.Response(
                200, text=_junit_xml(tests=10, failures=0, skipped=2, time=500.0)
            )
        )
        result = json.loads(await get_build_test_results(mock_ctx, uuid="fo-uuid"))
        assert result["status"] == "all_passed"
        assert "test_suites" not in result
        assert result["totals"]["tests"] == 10
        assert result["totals"]["passed"] == 8
        assert result["suite_count"] == 1

    @respx.mock
    async def test_failures_only_false_returns_all(self, mock_ctx):
        """failures_only=False should return all suites including passed ones."""
        build = make_build(uuid="fa-uuid", result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fa-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(
            return_value=httpx.Response(
                200, text=_junit_xml(tests=10, failures=0, skipped=2, time=500.0)
            )
        )
        result = json.loads(
            await get_build_test_results(mock_ctx, uuid="fa-uuid", failures_only=False)
        )
        assert "status" not in result
        assert result["suite_count"] == 1
        assert len(result["test_suites"]) == 1
        assert result["totals"]["passed"] == 8

    @respx.mock
    async def test_failures_only_keeps_failed_suites(self, mock_ctx):
        """failures_only=True should keep suites that have failures."""
        build = make_build(uuid="fk-uuid", result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fk-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=_manifest_with_xml())
        )
        respx.get(
            f"{build['log_url']}controller/ci-framework-data/tests/test_operator/"
            "tempest-tests-tempest/tempest_results.xml"
        ).mock(
            return_value=httpx.Response(
                200, text=_junit_xml(tests=5, failures=2, errors=0, time=100.0)
            )
        )
        result = json.loads(await get_build_test_results(mock_ctx, uuid="fk-uuid"))
        assert result["suite_count"] == 1
        assert len(result["test_suites"]) == 1
        assert result["totals"]["failed"] == 2

    @respx.mock
    async def test_failures_only_mixed_suites_reports_total_count(self, mock_ctx):
        """failures_only=True with mixed suites: suite_count = total, test_suites = failed only."""
        build = make_build(uuid="mx-uuid", result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/mx-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        # Manifest with 2 XML files
        manifest = {
            "tree": [
                {
                    "name": "tests",
                    "children": [
                        {"name": "passing_test_results.xml"},
                        {"name": "failing_test_results.xml"},
                    ],
                }
            ]
        }
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        # Suite 1: all passing (10 tests, 0 failures)
        respx.get(f"{build['log_url']}tests/passing_test_results.xml").mock(
            return_value=httpx.Response(200, text=_junit_xml(tests=10, failures=0, time=50.0))
        )
        # Suite 2: has failures (5 tests, 2 failures)
        respx.get(f"{build['log_url']}tests/failing_test_results.xml").mock(
            return_value=httpx.Response(200, text=_junit_xml(tests=5, failures=2, time=30.0))
        )
        result = json.loads(await get_build_test_results(mock_ctx, uuid="mx-uuid"))
        # suite_count should be TOTAL (2), not filtered (1)
        assert result["suite_count"] == 2, (
            f"suite_count should be total suites (2), got {result['suite_count']}"
        )
        # test_suites should contain only the failing suite
        assert len(result["test_suites"]) == 1
        # totals should reflect ALL suites
        assert result["totals"]["tests"] == 15
        assert result["totals"]["passed"] == 13
        assert result["totals"]["failed"] == 2


@respx.mock
async def test_ten_file_budget_marks_totals_partial(mock_ctx):
    build = make_build()
    url = build["log_url"]
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
        return_value=httpx.Response(200, json=build)
    )
    manifest = {"tree": [{"name": f"test-{n}.xml"} for n in range(12)]}
    respx.get(url + "zuul-manifest.json").mock(return_value=httpx.Response(200, json=manifest))
    for n in range(10):
        respx.get(url + f"test-{n}.xml").mock(return_value=httpx.Response(200, text=_junit_xml()))
    result = json.loads(await get_build_test_results(mock_ctx, uuid="build-uuid-1"))
    assert len(respx.calls) == 12
    assert result["status"] == "partial"
    assert result["totals"]["tests"] == 30


@respx.mock
async def test_mixed_report_failures_keep_complete_totals_and_details(mock_ctx):
    build = make_build()
    url = build["log_url"]
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
        return_value=httpx.Response(200, json=build)
    )
    reports = {
        "test-pass.xml": httpx.Response(200, text=_junit_xml(tests=6, skipped=2)),
        "test-timeout.xml": httpx.ReadTimeout("report timed out"),
        "test-unavailable.xml": httpx.Response(503),
        "test-fail.xml": httpx.Response(200, text=_junit_xml(tests=3, failures=1, errors=1)),
    }
    manifest = {"tree": [{"name": name} for name in reports]}
    respx.get(url + "zuul-manifest.json").mock(return_value=httpx.Response(200, json=manifest))
    for name, response in reports.items():
        respx.get(url + name).mock(side_effect=[response])

    result = json.loads(await get_build_test_results(mock_ctx, uuid="build-uuid-1"))
    assert result["status"] == "partial"
    assert result["suite_count"] == 2
    assert result["totals"] == {"tests": 9, "passed": 5, "skipped": 2, "failed": 1, "errored": 1}
    (suite,) = result["test_suites"]
    assert suite["file"] == "test-fail.xml"
    assert [failure["name"] for failure in suite["failures"]] == ["test_fail_0", "test_err_0"]


@respx.mock
async def test_cancelled_report_batch_releases_downloads_and_allows_retry(mock_ctx, monkeypatch):
    from mcp_zuul.tools import _tests

    build = make_build()
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
        return_value=httpx.Response(200, json=build)
    )
    manifest = {"tree": [{"name": f"test-{i}.xml"} for i in range(10)]}
    started = asyncio.Event()
    release = asyncio.Event()
    active = peak = 0

    async def fetch(a, url, *, max_bytes=None):
        nonlocal active, peak
        if url.endswith("zuul-manifest.json"):
            return httpx.Response(200, json=manifest)
        active += 1
        peak = max(peak, active)
        started.set()
        try:
            await release.wait()
            return httpx.Response(200, text=_junit_xml())
        finally:
            active -= 1

    monkeypatch.setattr(_tests, "fetch_log_url", fetch)
    batch = asyncio.create_task(get_build_test_results(mock_ctx, uuid="build-uuid-1"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        batch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch
    assert active == 0
    assert 1 < peak <= 5

    release.set()
    result = json.loads(await get_build_test_results(mock_ctx, uuid="build-uuid-1"))
    assert result["status"] == "all_passed"
    assert result["suite_count"] == 10
    assert result["totals"]["tests"] == 30


@pytest.mark.parametrize("truncated", ["zuul-manifest.json", "test.xml"])
async def test_incomplete_download_excludes_parseable_prefix(mock_ctx, monkeypatch, truncated):
    from mcp_zuul.tools import _tests

    async def fetch(a, url, *, max_bytes=None):
        extensions = {"truncated": url.endswith(truncated)}
        if url.endswith("zuul-manifest.json"):
            return httpx.Response(200, json=_manifest_with_xml("test.xml"), extensions=extensions)
        assert max_bytes == 5 * 1024 * 1024 + 1
        return httpx.Response(200, text=_junit_xml(), extensions=extensions)

    monkeypatch.setattr(_tests, "fetch_log_url", fetch)
    data = await _tests._load_test_results(_tests.app(mock_ctx), "https://logs.example.com")
    assert data == {"status": "partial"}


@respx.mock
async def test_invalid_manifest_url_marks_results_partial(mock_ctx):
    from mcp_zuul.tools import _tests

    base = "https://logs.example.com"
    respx.get(base + "/zuul-manifest.json").mock(side_effect=httpx.InvalidURL("invalid URL"))
    assert await _tests._load_test_results(_tests.app(mock_ctx), base) == {"status": "partial"}


@respx.mock
async def test_oversized_xml_is_skipped_without_parsing_a_prefix(mock_ctx, monkeypatch):
    from mcp_zuul.tools import _tests

    build = make_build()
    url = build["log_url"]
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
        return_value=httpx.Response(200, json=build)
    )
    xml = _junit_xml()
    monkeypatch.setattr(_tests, "_MAX_XML_BYTES", len(xml))
    manifest = {"tree": [{"name": "test-a.xml"}, {"name": "test-b.xml"}]}
    respx.get(url + "zuul-manifest.json").mock(return_value=httpx.Response(200, json=manifest))
    respx.get(url + "test-a.xml").mock(return_value=httpx.Response(200, text=xml))
    respx.get(url + "test-b.xml").mock(return_value=httpx.Response(200, text=xml + " "))
    result = json.loads(await get_build_test_results(mock_ctx, uuid="build-uuid-1"))
    assert result["status"] == "partial"
    assert result["totals"]["tests"] == 3


def test_mixed_direct_and_nested_testcases_counted_once():
    from mcp_zuul.tools._tests import _parse_junit_xml

    xml = """<testsuites>
        <testsuite name="parent" time="5">
            <testcase name="pass"/>
            <testsuite name="child" time="3">
                <testcase name="nested"><failure message="failed"/></testcase>
            </testsuite>
        </testsuite>
        <testsuite name="sibling" time="1"><testcase name="skip"><skipped/></testcase></testsuite>
    </testsuites>"""
    suite = _parse_junit_xml(xml, "tests/a.xml")
    assert suite["tests"] == 3
    assert suite["passed"] == suite["skipped"] == suite["failed"] == 1
    assert suite["failures"] == [{"name": "nested", "message": "failed", "time": 0.0}]
    assert suite["time"] == 6


def test_failure_detail_limit_does_not_change_totals():
    from mcp_zuul.tools._tests import _parse_junit_xml

    suite = _parse_junit_xml(_junit_xml(tests=65, failures=48, errors=12), "tests/a.xml")
    assert suite["failed"] == 48
    assert suite["errored"] == 12
    assert suite["passed"] == 5
    assert len(suite["failures"]) == 50
    assert suite["truncated_failures"] == 10


def test_junit_discovery_does_not_build_paths_for_unrelated_leaves():
    from mcp_zuul.tools._tests import _find_test_xmls

    class UnrelatedLog(str):
        def __format__(self, spec):
            pytest.fail("built a full path for a non-XML leaf")

    tree = [
        {"name": UnrelatedLog("log.txt")},
        {"name": "report.xml"},
        {"name": "nested", "children": [{"name": "other.xml"}]},
        {"name": "crd", "children": [{"name": "excluded.xml"}]},
    ]
    assert list(_find_test_xmls(tree, "Tests")) == ["Tests/report.xml", "Tests/nested/other.xml"]


def test_junit_cases_without_children_skip_status_lookups(monkeypatch):
    from xml.etree.ElementTree import Element

    from mcp_zuul.tools import _tests

    class PassingCase(Element):
        def find(self, *args):
            pytest.fail("searched for a child of an empty testcase")

    suite = Element("testsuite")
    suite.append(PassingCase("testcase"))
    monkeypatch.setattr(_tests.ET, "fromstring", lambda content: suite)
    assert _tests._parse_junit_xml(b"", "a.xml")["passed"] == 1
