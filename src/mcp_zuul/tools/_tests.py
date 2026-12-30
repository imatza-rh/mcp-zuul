"""JUnit XML test results parsing tools."""

import asyncio
import json
import math
from collections.abc import Iterator
from itertools import islice
from typing import Any

import defusedxml.ElementTree as ET
import httpx
from mcp.server.mcpserver import Context

from ..errors import handle_errors
from ..helpers import AppContext, api, app, clean, error, fetch_log_url, safepath
from ..log_work import JUNIT, check_cancelled, reserve, run_log_worker
from ..server import mcp
from ._common import _READ_ONLY, _no_log_url_error, _resolve, log_request
from ._diagnosis import _gather_diagnosis

_MAX_XML_FILES = 10
_MAX_FAILURES = 50
_MAX_XML_BYTES = 5 * 1024 * 1024  # 5 MB per XML file


def _find_test_xmls(tree: list, path: str = "") -> Iterator[str]:
    """Walk zuul-manifest.json tree to find JUnit XML test result files."""
    if not isinstance(tree, list):
        raise ValueError("Expected a list of manifest entries")
    for item in tree:
        name = item["name"]
        is_xml = name.endswith(".xml")
        if not is_xml and "children" not in item:
            continue
        full = f"{path}/{name}" if path else name
        if (
            is_xml
            and "test" in full.lower()
            and "must-gather" not in full
            and "crd" not in full.lower()
        ):
            yield full
        if "children" in item:
            yield from _find_test_xmls(item["children"], full)


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Convert to float, returning default on failure."""
    try:
        number = float(val)
        return number if math.isfinite(number) else default
    except (ValueError, TypeError):
        return default


def _parse_junit_xml(content: str | bytes, file_path: str) -> dict | None:
    """Parse a JUnit XML file and return structured test results."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None

    # Must be a testsuite or testsuites element
    if root.tag not in ("testsuite", "testsuites"):
        return None

    # Top-level suite times include nested suites. Walk their testcases once.
    suites = root.findall("testsuite") if root.tag == "testsuites" else [root]

    all_passed = 0
    all_skipped = 0
    all_failed = 0
    all_errored = 0
    all_failures: list[dict] = []
    total_time = 0.0

    for suite in suites:
        for index, tc in enumerate(suite.iter("testcase")):
            if index % 256 == 0:
                check_cancelled()
            if len(tc) == 0:
                all_passed += 1
                continue
            if tc.find("skipped") is not None:
                all_skipped += 1
                continue
            fail_el = tc.find("failure")
            err_el = tc.find("error")
            if fail_el is not None:
                all_failed += 1
                detail = fail_el
            elif err_el is not None:
                all_errored += 1
                detail = err_el
            else:
                all_passed += 1
                continue
            if len(all_failures) < _MAX_FAILURES:
                all_failures.append(
                    clean(
                        {
                            "name": tc.get("name", "")[:200],
                            "classname": tc.get("classname", "")[:200],
                            "time": _safe_float(tc.get("time", 0)),
                            "message": detail.get("message", "")[:500],
                            "type": detail.get("type", "")[:200],
                            "error": True if detail is err_el else None,
                        }
                    )
                )
        total_time += _safe_float(suite.get("time", 0))

    total = all_passed + all_skipped + all_failed + all_errored
    if total == 0:
        return None

    return clean(
        {
            "file": file_path,
            "name": suites[0].get("name", "")[:200],
            "tests": total,
            "passed": all_passed,
            "skipped": all_skipped,
            "failed": all_failed,
            "errored": all_errored,
            # Even finite suite durations can overflow when summed.
            "time": round(_safe_float(total_time), 2),
            "failures": all_failures or None,
            "truncated_failures": (all_failed + all_errored - len(all_failures)) or None,
        }
    )


async def _discover_test_xmls(a: AppContext, base: str) -> tuple[list[str], bool]:
    """Keep only candidate paths so the manifest can be released before downloading XML."""
    paths: list[str] = []
    try:
        manifest = await fetch_log_url(a, f"{base}/zuul-manifest.json")
        if manifest.status_code != 200:
            return [], manifest.status_code != 404
        if manifest.extensions.get("truncated"):
            return [], True
        # One extra candidate tells us when the report is incomplete.
        paths.extend(islice(_find_test_xmls(manifest.json()["tree"]), _MAX_XML_FILES + 1))
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        RecursionError,
    ):
        return paths, True
    return paths[:_MAX_XML_FILES], len(paths) > _MAX_XML_FILES


async def _load_test_results(a: AppContext, base: str, *, fallback: bool = False) -> dict[str, Any]:
    """Fetch each candidate once. Report totals only for complete, parsed files."""
    paths, partial = await _discover_test_xmls(a, base)
    probing = not paths and fallback
    if probing:
        paths = [
            "controller/ci-framework-data/tests/test_operator/tempest-tests-tempest/tempest_results.xml",
            "controller/ci-framework-data/tests/test_operator/tobiko-tests-tobiko/tobiko_results.xml",
        ]

    sem = asyncio.Semaphore(5)

    async def fetch_suite(path: str) -> tuple[dict | None, bool]:
        """Return the parsed suite and whether an expected report was skipped."""
        async with sem:
            try:
                response = await fetch_log_url(a, f"{base}/{path}", max_bytes=_MAX_XML_BYTES + 1)
                if probing and response.status_code == 404:
                    return None, False
                if (
                    response.status_code != 200
                    or response.extensions.get("truncated")
                    or len(response.content) > _MAX_XML_BYTES
                ):
                    return None, True
                # Parse inside the semaphore. No raw XML retained by gather.
                suite = await run_log_worker(_parse_junit_xml, response.content, path)
                return suite, suite is None
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, LookupError):
                return None, True

    reports = await _gather_diagnosis(*(fetch_suite(p) for p in paths))
    partial = partial or any(skipped for _, skipped in reports)
    suites = [suite for suite, _ in reports if suite is not None]
    if not suites:
        if probing and partial:
            return {"status": "partial", "error": "Could not retrieve complete JUnit test results."}
        return {"status": "partial" if partial else "no_tests"}
    totals = {
        key: sum(suite[key] for suite in suites)
        for key in ("tests", "passed", "skipped", "failed", "errored")
    }
    status = "has_failures" if totals["failed"] or totals["errored"] else "all_passed"
    return {
        "status": "partial" if partial else status,
        "suite_count": len(suites),
        "totals": totals,
        "test_suites": suites,
    }


@mcp.tool(title="Test Results", annotations=_READ_ONLY)
@handle_errors
@log_request
async def get_build_test_results(
    ctx: Context,
    uuid: str = "",
    tenant: str = "",
    url: str = "",
    failures_only: bool = True,
) -> str:
    """Parse JUnit XML test results from a build's log directory.

    Discovers test result files via zuul-manifest.json. Works with
    tempest, tobiko, and any JUnit XML output. Reads up to 10 files of 5 MiB each.
    Partial totals exclude omitted reports. Shows up to 50 failures per file.

    Args:
        uuid: Build UUID
        tenant: Tenant (default from env)
        url: Zuul build URL (alternative to uuid + tenant)
        failures_only: Only return suites with failures (default true)
    """
    uuid, t = _resolve(ctx, uuid, tenant, url, "build")
    build = await api(ctx, f"/tenant/{safepath(t)}/build/{safepath(uuid)}")
    log_url = build.get("log_url")
    if not log_url:
        return _no_log_url_error(build, uuid)

    await reserve(JUNIT)
    result = await _load_test_results(app(ctx), log_url.rstrip("/"), fallback=True)
    if result["status"] == "no_tests":
        return error(
            "No test results found. Use browse_build_logs to check "
            "if tests ran and where results are stored."
        )
    if "test_suites" not in result:
        result.setdefault("error", "Found XML files but none contained valid JUnit test results.")
        return json.dumps(result)

    result.update(job=build.get("job_name", ""), result=build.get("result", ""))
    if failures_only:
        result["test_suites"] = [s for s in result["test_suites"] if s["failed"] or s["errored"]]
    if result["test_suites"] and result["status"] != "partial":
        del result["status"]
    return json.dumps(clean(result))
