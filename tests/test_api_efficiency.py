"""Regression tests for historical status, detailed pages and change investigation."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import anyio
import pytest

from mcp_zuul import formatters
from mcp_zuul.tools import _builds, _status


@pytest.mark.parametrize("brief", [False, True])
@pytest.mark.parametrize("children", ["present", "empty", "absent"])
async def test_historical_status_formats_each_child_once(mock_ctx, monkeypatch, brief, children):
    detail = {
        "uuid": "bs",
        "pipeline": "check",
        "refs": [{"project": "p", "change": "42", "ref_url": "https://example.com/42"}],
        "message": "details",
        "event_timestamp": "2026-04-18T12:00:00Z",
        "first_build_start_time": "2026-04-18T12:01:00Z",
        "last_build_end_time": "2026-04-18T12:02:00Z",
        "events": [{"description": "enqueued"}],
    }
    builds = (
        [
            {"uuid": "a", "result": "SUCCESS", "job_name": "one", "log_url": "private"},
            {"uuid": "b", "start_time": "2026-04-18T12:01:00Z", "nodeset": "large"},
        ]
        if children == "present"
        else []
    )
    if children != "absent":
        detail["builds"] = builds
    expected = formatters.fmt_buildset(detail, brief=brief)
    if builds:
        expected["builds"] = [formatters.fmt_build(b) for b in builds]
        expected["builds"][1]["elapsed"] = "1m 5s"
        for build in expected["builds"]:
            build["report_url"] = f"https://zuul.example.com/t/test-tenant/build/{build['uuid']}"

    monkeypatch.setattr(
        _status, "api", AsyncMock(side_effect=[[], {}, [{"uuid": "bs"}], detail, [1, 2, 3]])
    )
    monkeypatch.setattr(_status, "_elapsed_from_start", lambda _: 65)
    format_child = Mock(wraps=formatters.fmt_build)
    monkeypatch.setattr(formatters, "fmt_build", format_child)
    monkeypatch.setattr(_status, "fmt_build", format_child)

    result = json.loads(await _status.get_change_status(mock_ctx, change="42", brief=brief))
    assert result["latest_buildset"] == expected
    assert list(result["latest_buildset"]) == list(expected)
    assert result["chain_summary"]["total"] == len(builds)
    assert result["chain_summary"]["expected_total"] == 3
    assert format_child.call_args_list == [call(b, brief=True) for b in builds]


@pytest.mark.parametrize(
    ("limit", "available", "expected_limit", "has_more"),
    [(100, 11, 11, True), (20, 10, 11, False), (5, 6, 6, True)],
)
async def test_detailed_page_fetches_one_extra_row(
    mock_ctx, monkeypatch, limit, available, expected_limit, has_more
):
    rows = [{"uuid": str(i)} for i in range(available)]
    page_rows = rows[: expected_limit - 1]
    api = AsyncMock(side_effect=[rows, page_rows[0], TimeoutError(), *page_rows[2:]])
    monkeypatch.setattr(_builds, "api", api)
    page = json.loads(
        await _builds.list_buildsets(
            mock_ctx, include_builds=True, limit=limit, skip=12, project="p"
        )
    )
    assert api.await_args_list[0].args[-1] == {"limit": expected_limit, "skip": 12, "project": "p"}
    assert [request.args[1].rsplit("/", 1)[1] for request in api.await_args_list[1:]] == [
        row["uuid"] for row in page_rows
    ]
    assert [bs["uuid"] for bs in page["buildsets"]] == [
        row["uuid"] for row in page_rows if row["uuid"] != "1"
    ]
    assert page["count"] == len(page_rows) - 1
    assert page["has_more"] is has_more
    assert page["fetch_errors"] == 1


async def test_detail_page_keeps_successes_when_an_independent_read_is_cancelled(
    mock_ctx, monkeypatch
):
    rows = [{"uuid": "first"}, {}, {"uuid": "busy"}, {"uuid": "last"}]
    api = AsyncMock(side_effect=[rows, rows[0], asyncio.CancelledError(), rows[3]])
    monkeypatch.setattr(_builds, "api", api)
    result = json.loads(await _builds.list_buildsets(mock_ctx, include_builds=True))
    assert [bs["uuid"] for bs in result["buildsets"]] == ["first", "last"]
    assert result["fetch_errors"] == 2  # One missing UUID and one cancelled detail request.
    assert result["count"] == 2 and not result["has_more"]
    assert api.await_count == 4


async def test_detail_page_caller_cancellation_closes_every_response(mock_ctx, monkeypatch):
    started = set()
    closed = set()

    async def api(ctx, path, params=None):
        if path.endswith("/buildsets"):
            return [{"uuid": "first"}, {"uuid": "last"}]
        started.add(path)
        if len(started) == 2:
            scope.cancel()
        try:
            return await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            closed.add(path)

    monkeypatch.setattr(_builds, "api", api)
    async with asyncio.timeout(2):
        with anyio.CancelScope() as scope:
            await _builds.list_buildsets(mock_ctx, include_builds=True)
            pytest.fail("caller cancellation was lost")
    assert scope.cancelled_caught
    assert len(started) == 2 and started == closed


async def test_summary_page_can_still_return_more_than_ten_rows(mock_ctx, monkeypatch):
    rows = [{"uuid": str(i)} for i in range(20)]
    api = AsyncMock(return_value=rows)
    monkeypatch.setattr(_builds, "api", api)
    page = json.loads(await _builds.list_buildsets(mock_ctx, limit=20, skip=4))
    api.assert_awaited_once_with(
        mock_ctx, "/tenant/test-tenant/buildsets", {"limit": 21, "skip": 4}
    )
    assert page["count"] == 20
    assert not page["has_more"]
    assert "fetch_errors" not in page


async def test_filtered_detail_page_retains_full_window_and_local_skip(mock_ctx, monkeypatch):
    old = {"uuid": "old", "last_build_end_time": "2026-04-01T00:00:00Z"}
    recent = {"uuid": "recent", "last_build_end_time": "2026-04-03T00:00:00Z"}
    rows = [old] * 59 + [dict(recent, uuid="skipped"), recent]
    api = AsyncMock(side_effect=[rows, recent])
    monkeypatch.setattr(_builds, "api", api)
    page = json.loads(
        await _builds.list_buildsets(
            mock_ctx, include_builds=True, limit=20, skip=1, completed_after="2026-04-02T00:00:00Z"
        )
    )
    assert api.await_args_list[0].args[-1] == {"limit": 61, "skip": 0}
    assert api.await_args_list[1].args[-1].endswith("/buildset/recent")
    assert page == {
        "buildsets": [formatters.fmt_buildset(recent, brief=False)],
        "count": 1,
        "has_more": True,
    }


async def test_investigation_overlaps_diagnosis_with_autoholds(mock_ctx, monkeypatch):
    diagnosing = asyncio.Event()
    builds = [{"uuid": "new", "result": "FAILURE"}, {"uuid": "old", "result": "FAILURE"}]

    async def api(ctx, path, params=None):
        if path.endswith("/builds"):
            return builds
        await asyncio.wait_for(diagnosing.wait(), 1)
        return [{"id": "hold"}]

    async def diagnose(ctx, uuid, tenant, brief):
        diagnosing.set()
        return json.dumps({"uuid": uuid})

    monkeypatch.setattr(_builds, "api", api)
    monkeypatch.setattr(_builds, "diagnose_build", diagnose)
    result = json.loads(await _builds.investigate_change(mock_ctx, "42"))
    assert result["latest_failure_diagnosis"] == {"uuid": "new"}
    assert result.get("autoholds") == [{"id": "hold"}]
    assert "errors" not in result


@pytest.mark.parametrize("phase", ["builds", "diagnosis", "format"])
async def test_investigation_drains_pending_work(mock_ctx, monkeypatch, phase):
    active = set()
    ready = asyncio.Event()

    async def block(name):
        active.add(name)
        if len(active) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            active.remove(name)

    async def api(ctx, path, params=None):
        if path.endswith("/autohold"):
            return await block("holds")
        if phase == "builds":
            return await block("builds")
        return [{"uuid": "new", "result": "FAILURE"}]

    async def diagnose(*args, **kwargs):
        await block("diagnosis")

    monkeypatch.setattr(_builds, "api", api)
    monkeypatch.setattr(_builds, "diagnose_build", diagnose)
    if phase == "format":
        monkeypatch.setattr(_builds, "fmt_build", Mock(side_effect=ValueError("bad build")))
        result = await asyncio.wait_for(_builds.investigate_change(mock_ctx, "42"), 1)
        assert json.loads(result)["error"] == "bad build"
    else:
        task = asyncio.create_task(_builds.investigate_change(mock_ctx, "42"))
        try:
            await asyncio.wait_for(ready.wait(), 1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert active == set()


async def test_investigation_preserves_error_order(mock_ctx, monkeypatch):
    async def api(ctx, path, params=None):
        if path.endswith("/builds"):
            await asyncio.sleep(0)
            raise TimeoutError
        raise KeyError

    monkeypatch.setattr(_builds, "api", api)
    result = json.loads(await _builds.investigate_change(mock_ctx, "42"))
    assert result["errors"] == ["builds: TimeoutError", "autoholds: KeyError"]
    assert result["summary"] == "no builds found"


async def test_independent_source_cancellation_remains_partial(mock_ctx, monkeypatch):
    api = AsyncMock(side_effect=[asyncio.CancelledError(), [{"id": "hold"}]])
    monkeypatch.setattr(_builds, "api", api)
    result = json.loads(await _builds.investigate_change(mock_ctx, "42"))
    assert result["errors"] == ["builds: CancelledError"]
    assert result["autoholds"] == [{"id": "hold"}]
    assert result["summary"] == "no builds found"


@pytest.mark.parametrize("blocked", ["builds", "autohold", "diagnosis", "format"])
async def test_repeated_investigation_cancellation_waits_for_close(mock_ctx, monkeypatch, blocked):
    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    children = set()

    async def wait_for_cancellation(*args, **kwargs):
        children.add(asyncio.current_task())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async def api(ctx, path, params=None):
        children.add(asyncio.current_task())
        if path.endswith(f"/{blocked}") or (blocked == "format" and path.endswith("/autohold")):
            return await wait_for_cancellation()
        if path.endswith("/builds") and blocked in {"diagnosis", "format"}:
            return [{"uuid": "new", "result": "FAILURE"}]
        return []

    monkeypatch.setattr(_builds, "api", api)
    monkeypatch.setattr(_builds, "diagnose_build", wait_for_cancellation)
    if blocked == "format":
        monkeypatch.setattr(_builds, "fmt_build", Mock(side_effect=ValueError("bad build")))
    task = asyncio.create_task(_builds.investigate_change(mock_ctx, "42"))
    try:
        async with asyncio.timeout(2):
            await started.wait()
            if blocked == "format":
                # The formatting error triggers cleanup before caller cancellation.
                await closing.wait()
            task.cancel("first")
            await closing.wait()
            await asyncio.sleep(0)
            for _ in range(2):
                task.cancel("again")
                await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="first"):
                await task
            assert closed.is_set()
            assert all(child.done() for child in children)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("during_close", [False, True])
async def test_mcp_cancellation_does_not_spin_during_investigation_close(
    mock_ctx, monkeypatch, during_close
):
    parent = asyncio.current_task()
    counts = []

    async def api(ctx, path, params=None):
        if path.endswith("/builds"):
            return [{"uuid": "build"}]
        try:
            if not during_close:
                scope.cancel()
            return await asyncio.Event().wait()
        finally:
            if during_close:
                scope.cancel()
            for _ in range(12):
                await asyncio.sleep(0)
                counts.append(parent.cancelling())

    monkeypatch.setattr(_builds, "api", api)
    if during_close:
        monkeypatch.setattr(_builds, "fmt_build", Mock(side_effect=ValueError("bad build")))
    async with asyncio.timeout(2):
        with anyio.CancelScope() as scope:
            await _builds.investigate_change(mock_ctx, "42")
            pytest.fail("caller cancellation was lost")
    assert scope.cancelled_caught
    # An unshielded AnyIO scope cancels the parent on every loop turn.
    assert len(counts) == 12 and counts[-1] == counts[1]


@pytest.mark.parametrize("source", ["builds", "autohold", "diagnosis"])
async def test_investigation_cancellation_during_source_timeout(mock_ctx, monkeypatch, source):
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def timed_out_request(*args, **kwargs):
        async with asyncio.timeout(0):
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                closed.set()

    async def api(ctx, path, params=None):
        if path.endswith(f"/{source}"):
            return await timed_out_request()
        if path.endswith("/builds") and source == "diagnosis":
            return [{"uuid": "new", "result": "FAILURE"}]
        return []

    monkeypatch.setattr(_builds, "api", api)
    monkeypatch.setattr(_builds, "diagnose_build", timed_out_request)
    task = asyncio.create_task(_builds.investigate_change(mock_ctx, "42"))
    try:
        await asyncio.wait_for(closing.wait(), 2)
        task.cancel("caller")
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError, match="caller"):
            await task
        assert closed.is_set()
    finally:
        release.set()
        if not task.done() and not task.cancelling():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
