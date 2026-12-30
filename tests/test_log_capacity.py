"""Bound concurrent downloads and retain reservations while workers still own logs."""

import asyncio
import json
import logging
import threading
import weakref

import httpx
import pytest
import respx

from mcp_zuul import log_work
from mcp_zuul.config import Config
from mcp_zuul.helpers import app, fetch_log_url, stream_log
from mcp_zuul.prompts import debug_build
from mcp_zuul.tools import (
    _builds,
    _logs,
    batch_diagnose,
    browse_build_logs,
    diagnose_and_test,
    diagnose_build,
    get_build_failures,
    get_build_log,
    get_build_test_results,
    get_status,
    tail_build_log,
)
from tests.conftest import make_build, make_job_output_json

_API = "https://zuul.example.com/api/tenant/test-tenant/"
_LOGS = "https://logs.example.com/"


@pytest.mark.parametrize(
    "variable,value,minimum",
    [
        ("ZUUL_LOG_BUDGET_MIB", "private invalid value", 1),
        ("ZUUL_LOG_MAX_ACTIVE", "0", 1),
        ("ZUUL_LOG_MAX_QUEUE", "-1", 0),
        ("ZUUL_LOG_DEADLINE", "0", 1),
    ],
)
def test_invalid_limits(monkeypatch, variable, value, minimum):
    monkeypatch.setenv("ZUUL_URL", "https://zuul.example.com")
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValueError) as exc:
        Config.from_env()
    assert str(exc.value) == f"{variable} must be an integer >= {minimum}"


def test_tunable_limits(monkeypatch):
    monkeypatch.setenv("ZUUL_URL", "https://zuul.example.com")
    monkeypatch.setenv("ZUUL_LOG_BUDGET_MIB", "55")
    monkeypatch.setenv("ZUUL_LOG_MAX_ACTIVE", "1")
    monkeypatch.setenv("ZUUL_LOG_MAX_QUEUE", "0")
    monkeypatch.setenv("ZUUL_LOG_DEADLINE", "45")
    config = Config.from_env()
    assert (config.log_budget_mib, config.log_max_active, config.log_max_queue) == (55, 1, 0)
    assert config.log_deadline == 45


async def _until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


def _failure(uuid="failed"):
    base = _LOGS + uuid + "/"
    respx.get(_API + "build/" + uuid).respond(
        json=make_build(uuid=uuid, result="FAILURE", log_url=base)
    )
    return base


@respx.mock
async def test_overload_blocks_download_but_allows_status_and_short_circuits(mock_ctx, caplog):
    caplog.set_level(logging.DEBUG, logger="zuul-mcp")
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = 1
    capacity.config.log_max_queue = 1
    with capacity.request():
        await log_work.reserve(10)
        queued = asyncio.create_task(get_build_log(mock_ctx, direct_log_url=_LOGS))
        await _until(lambda: capacity.queued == 1)
        busy = json.loads(await tail_build_log(mock_ctx, direct_log_url=_LOGS))
        assert "busy" in busy["error"]
        assert not respx.calls
        respx.get(_API + "status").respond(json={"pipelines": [], "zuul_version": "42"})
        assert json.loads(await get_status(mock_ctx))["zuul_version"] == "42"
        respx.get(_API + "build/ok").respond(json=make_build())
        assert json.loads(await diagnose_build(mock_ctx, "ok"))["result"] == "SUCCESS"
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert capacity.queued == 0
    assert capacity.active == capacity.used_mib == 0
    respx.get(_LOGS + "job-output.txt").respond(text="sensitive text\n")
    result = await get_build_log(mock_ctx, direct_log_url=_LOGS, grep="sensitive")
    assert json.loads(result)["matched"] == 1
    events = [r.getMessage() for r in caplog.records if r.getMessage().startswith("log_work ")]
    assert any("queued=1" in event for event in events)
    assert any("elapsed_ms=" in event for event in events)
    assert not any("sensitive" in event or _LOGS in event for event in events)


@respx.mock
async def test_cancelled_grep_download_restores_shared_prompt_budget(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = 2
    capacity.config.log_max_queue = 0
    capacity.config.log_budget_mib = log_work.STRUCTURED
    started, closed = asyncio.Event(), asyncio.Event()

    class PausedLog(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"line\n"
            started.set()
            await asyncio.Future()

        async def aclose(self):
            closed.set()

    base = _failure()
    respx.get(_API + "builds").respond(json=[])
    respx.get(base + "job-output.txt").mock(return_value=httpx.Response(200, stream=PausedLog()))
    structured = respx.get(base + "job-output.json.gz").respond(
        json=make_job_output_json(failed=True)
    )
    task = asyncio.create_task(get_build_log(mock_ctx, direct_log_url=base, grep="line"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        # A second slot is available, but the prompt cannot fit beside the text download.
        with pytest.raises(ValueError, match="busy"):
            await debug_build("failed", ctx=mock_ctx)
        assert not structured.called
        assert capacity.used_mib == log_work.TEXT
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert closed.is_set()
    assert "## Failed Tasks" in await debug_build("failed", ctx=mock_ctx)
    assert structured.call_count == 1
    assert capacity.active == capacity.used_mib == capacity.queued == capacity.workers == 0


@pytest.mark.parametrize("reader", [get_build_log, tail_build_log])
@respx.mock
async def test_log_read_stops_at_overflow_and_reports_truncation(mock_ctx, monkeypatch, reader):
    monkeypatch.setattr("mcp_zuul.helpers._MAX_LOG_BYTES", 6)
    closed = asyncio.Event()

    class OversizedLog(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ok\n"
            yield b"ok\nneedle\n"
            pytest.fail("read beyond the chunk that exceeded the log budget")

        async def aclose(self):
            closed.set()

    respx.get(_LOGS + "job-output.txt").mock(
        return_value=httpx.Response(200, stream=OversizedLog())
    )
    options = {"grep": "needle"} if reader is get_build_log else {}
    result = json.loads(await reader(mock_ctx, direct_log_url=_LOGS, **options))
    assert closed.is_set()
    assert result["truncated"] is True and result["total_lines"] == 2
    if reader is get_build_log:
        assert result["matched"] == 0
    else:
        assert result["lines"] == ["ok", "ok"]
    capacity = app(mock_ctx).log_capacity
    assert capacity.active == capacity.used_mib == capacity.workers == 0


async def test_fifo_weight_limit_and_cancellation_after_wakeup(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_budget_mib = 30
    seen = []

    async def visit(weight):
        with capacity.request():
            await log_work.reserve(weight)
            seen.append(weight)

    with capacity.request():
        await log_work.reserve(20)
        first = asyncio.create_task(visit(30))
        second = asyncio.create_task(visit(10))
        await _until(lambda: capacity.queued == 2)
        assert not seen
    first.cancel()  # Woken, but not yet scheduled.
    with pytest.raises(asyncio.CancelledError):
        await first
    async with asyncio.timeout(3):
        await second
    assert seen == [10]
    assert capacity.active == capacity.used_mib == capacity.queued == 0


@respx.mock
async def test_no_head_of_line_stall_when_first_waiter_cancels(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_budget_mib = 30
    with capacity.request():
        await log_work.reserve(20)
        base = _failure()
        first = asyncio.create_task(diagnose_build(mock_ctx, "failed"))
        await _until(lambda: capacity.queued == 1)
        second = asyncio.create_task(tail_build_log(mock_ctx, direct_log_url=base))
        await _until(lambda: capacity.queued == 2)
        respx.get(base + "job-output.txt").respond(text="ok\n")
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        async with asyncio.timeout(3):
            assert json.loads(await second)["total_lines"] == 1
        assert capacity.used_mib == 20


@pytest.mark.parametrize(
    "tool,mib",
    [
        (get_build_log, 10),
        (tail_build_log, 10),
        (browse_build_logs, 2),
        (diagnose_build, 30),
        (get_build_failures, 30),
        (get_build_test_results, 25),
        (diagnose_and_test, 55),
    ],
)
@respx.mock
async def test_impossible_reservation_fails_before_fetch(mock_ctx, tool, mib):
    _failure()
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_budget_mib = mib - 1
    data = json.loads(await tool(mock_ctx, "failed"))
    assert "budget" in data["error"]
    assert len(respx.calls) == 1
    assert capacity.used_mib == capacity.queued == 0


@respx.mock
async def test_nested_diagnosis_reserves_all_children_once(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_budget_mib = 55
    capacity.config.log_max_active = 1
    capacity.config.log_max_queue = 0
    base = _failure()
    respx.get(base + "zuul-manifest.json").respond(
        json={"tree": [{"name": f"test{i}.xml"} for i in range(6)]}
    )
    seen = set()

    async def respond(request):
        assert capacity.active == 1 and capacity.used_mib == 55
        seen.add(request.url.path)
        await _until(lambda: len(seen) >= 7)
        if request.url.path.endswith(".xml"):
            return httpx.Response(200, text='<testsuite><testcase name="ok"/></testsuite>')
        if request.url.path.endswith(".json.gz"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, text="ok\n")

    respx.get(url__startswith=base).mock(side_effect=respond)
    async with asyncio.timeout(5):
        result = json.loads(await diagnose_and_test(mock_ctx, "failed"))
    assert result["test_results"]["suite_count"] == 6
    assert capacity.active == capacity.used_mib == 0


@respx.mock
async def test_queue_timeout_does_not_leak_or_start_http(mock_ctx, monkeypatch):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = 1
    monkeypatch.setattr(log_work, "_QUEUE_TIMEOUT", 0)
    with capacity.request():
        await log_work.reserve(10)
        data = json.loads(await get_build_log(mock_ctx, direct_log_url=_LOGS))
        assert "busy" in data["error"]
        assert capacity.queued == 0
        assert not respx.calls


@pytest.mark.parametrize("queued", [False, True])
@respx.mock
async def test_cancelled_worker_retains_capacity_until_settled(mock_ctx, monkeypatch, queued):
    a = app(mock_ctx)
    capacity = a.log_capacity
    capacity.config.log_max_active = 1
    capacity.config.log_max_queue = 0
    blocker = threading.Event()
    entered = threading.Event()
    ran = []
    original = _logs._grep_lines

    def grep(*args):
        ran.append(True)
        entered.set()
        assert blocker.wait(5)
        return original(*args)

    monkeypatch.setattr(_logs, "_grep_lines", grep)
    respx.get(_LOGS + "job-output.txt").respond(text="ok\n")
    if queued:
        for _ in range(2):
            a.grep_executor.submit(blocker.wait, 5)
    task = asyncio.create_task(get_build_log(mock_ctx, direct_log_url=_LOGS, grep="ok"))
    try:
        await _until(lambda: capacity.workers == 1 and (queued or entered.is_set()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert capacity.used_mib == 10
        assert "busy" in json.loads(await tail_build_log(mock_ctx, direct_log_url=_LOGS))["error"]
        assert len(respx.calls) == 1
    finally:
        blocker.set()
    await _until(lambda: capacity.active == 0)
    assert capacity.used_mib == capacity.workers == 0
    assert bool(ran) is not queued
    assert (
        json.loads(await get_build_log(mock_ctx, direct_log_url=_LOGS, grep="ok"))["matched"] == 1
    )


@pytest.mark.parametrize("options", [{"grep": "missing"}, {"mode": "summary"}, {}])
@respx.mock
async def test_stop_signal_reaches_long_scans(mock_ctx, monkeypatch, options):
    capacity = app(mock_ctx).log_capacity
    entered = threading.Event()
    blocker = threading.Event()
    calls = []
    original = log_work.check_cancelled

    def barrier():
        calls.append(1)
        entered.set()
        assert blocker.wait(5)
        original()
        calls.append(2)

    monkeypatch.setattr("mcp_zuul.log_search.check_cancelled", barrier)
    respx.get(_LOGS + "job-output.txt").respond(text="line\n" * 50000)
    task = asyncio.create_task(get_build_log(mock_ctx, direct_log_url=_LOGS, **options))
    try:
        await _until(entered.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert capacity.active == 1
    finally:
        blocker.set()
    await _until(lambda: capacity.active == 0)
    assert calls == [1]


@respx.mock
async def test_grep_timeout_preserves_worker_charge(mock_ctx, monkeypatch):
    capacity = app(mock_ctx).log_capacity
    assert _logs._GREP_TIMEOUT == 10
    blocker = threading.Event()
    entered = threading.Event()

    def grep(*args):
        entered.set()
        assert blocker.wait(5)
        raise RuntimeError("late worker error")

    monkeypatch.setattr(_logs, "_grep_lines", grep)
    monkeypatch.setattr(_logs, "_GREP_TIMEOUT", 0.1)
    respx.get(_LOGS + "job-output.txt").respond(text="ok\n")
    try:
        data = json.loads(await get_build_log(mock_ctx, direct_log_url=_LOGS, grep="ok"))
        assert "Regex search timed out" in data["error"]
        assert entered.is_set() and capacity.active == 1
    finally:
        blocker.set()
    await _until(lambda: capacity.active == 0)


@respx.mock
async def test_deadline_includes_queue_and_allows_completed_batch_rows(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = 1
    capacity.config.log_deadline = 0.1
    _failure()
    respx.get(_API + "build/ok").respond(json=make_build())
    with capacity.request():
        await log_work.reserve(10)
        async with asyncio.timeout(3):
            result = json.loads(await batch_diagnose(mock_ctx, ["ok", "failed"]))
        assert result["builds"][0]["result"] == "SUCCESS"
        assert result["builds"][1] == {"error": "Request timed out"}
        assert capacity.queued == 0
    assert len(respx.calls) == 2


@respx.mock
async def test_deadline_expires_before_fallback_request(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    with capacity.request() as request:

        def expire(_request):
            request.deadline = 0
            return httpx.Response(404)

        respx.get(_LOGS + "job-output.txt").mock(side_effect=expire)
        await log_work.reserve(10)
        with pytest.raises(httpx.TimeoutException):
            await _logs._stream_log_with_fallback(
                app(mock_ctx), _LOGS + "job-output.txt", "job-output.txt", _LOGS
            )
    assert len(respx.calls) == 1


@respx.mock
async def test_deadline_partial_junit_keeps_completed_totals(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_deadline = 0.1
    base = _failure()
    respx.get(base + "zuul-manifest.json").respond(
        json={"tree": [{"name": "test-ok.xml"}, {"name": "test-blocked.xml"}]}
    )
    respx.get(base + "test-ok.xml").respond(text='<testsuite><testcase name="ok"/></testsuite>')

    async def hang(request):
        await asyncio.Future()

    respx.get(base + "test-blocked.xml").mock(side_effect=hang)
    async with asyncio.timeout(3):
        result = json.loads(await get_build_test_results(mock_ctx, "failed"))
    assert result["status"] == "partial"
    assert result["totals"]["tests"] == 1
    assert capacity.active == 0


@pytest.mark.parametrize("read", [fetch_log_url, stream_log])
@respx.mock
async def test_synchronous_decode_error_starts_no_identity_retry_after_deadline(mock_ctx, read):
    a = app(mock_ctx)
    with a.log_capacity.request() as request:

        def expire(_request):
            request.deadline = 0
            raise httpx.DecodingError("corrupt gzip")

        respx.get(_LOGS).mock(side_effect=expire)
        await log_work.reserve(20)
        with pytest.raises(httpx.TimeoutException):
            await read(a, _LOGS)
    assert len(respx.calls) == 1


@respx.mock
async def test_optional_worker_deadline_preserves_structured_evidence(mock_ctx, monkeypatch):
    base = _failure()
    respx.get(base + "job-output.json.gz").respond(json=make_job_output_json(failed=True))
    respx.get(base + "job-output.txt").respond(text="ok\n")

    async def timeout(*args, **kwargs):
        raise httpx.TimeoutException("scan deadline")

    monkeypatch.setattr(_builds, "run_log_worker", timeout)
    result = json.loads(await diagnose_build(mock_ctx, "failed", brief=True))
    assert result["root_cause"]["task"]
    assert app(mock_ctx).log_capacity.active == 0


async def test_duplicate_reservation_fails_instead_of_deadlocking(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = 1
    with capacity.request():
        await log_work.reserve(10)
        with pytest.raises(RuntimeError, match="one reservation"):
            await log_work.reserve(10)
    assert capacity.active == 0


async def test_independent_worker_timeout_is_not_reclassified(mock_ctx):
    def timeout():
        raise TimeoutError("grep")

    with app(mock_ctx).log_capacity.request():
        await log_work.reserve(10)
        with pytest.raises(TimeoutError, match="grep"):
            await log_work.run_log_worker(timeout)
    assert app(mock_ctx).log_capacity.workers == 0


@pytest.mark.parametrize(
    "reader", [_logs.get_build_log, _logs.tail_build_log, _builds._diagnostic_log]
)
async def test_log_readers_release_payload_before_ansi_cleanup(mock_ctx, monkeypatch, reader):
    class Payload:
        def decode(self, *args, **kwargs):
            return "ok\n"

    refs = []
    released = []

    async def download(*args):
        payload = Payload()
        refs.append(weakref.ref(payload))
        return payload, False

    def check_release(text):
        released.append(refs[0]() is None)
        return text

    monkeypatch.setattr(_logs, "_stream_log_with_fallback", download)
    monkeypatch.setattr(_builds, "stream_log", download)
    monkeypatch.setattr(_logs, "strip_ansi", check_release)
    monkeypatch.setattr(_builds, "strip_ansi", check_release)
    url = "https://logs.example.com/build/"
    if reader is _builds._diagnostic_log:
        await reader(mock_ctx, url)
    else:
        await reader(mock_ctx, direct_log_url=url)
    assert released == [True]


@respx.mock
async def test_request_deadline_does_not_cancel_sibling_teardown_twice(mock_ctx):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_deadline = 0.15
    base = _failure()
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

    async def fail(request):
        await started.wait()
        raise httpx.ReadTimeout("structured read", request=request)

    respx.get(base + "job-output.json.gz").mock(side_effect=fail)
    respx.get(base + "job-output.txt").mock(return_value=httpx.Response(200, stream=SlowClose()))
    async with asyncio.timeout(3):
        result = await diagnose_build(mock_ctx, "failed", brief=True)
    assert "timed out" in result
    assert closed.is_set()
    assert capacity.active == 0


@respx.mock
async def test_manifest_timeout_does_not_claim_xml_was_found(mock_ctx):
    base = _failure()
    respx.get(base + "zuul-manifest.json").mock(side_effect=httpx.ReadTimeout("manifest"))
    respx.get(url__startswith=base).respond(404)
    result = json.loads(await get_build_test_results(mock_ctx, "failed"))
    assert result["status"] == "partial"
    assert "Found XML" not in result["error"]
    assert "JUnit" in result["error"]


async def test_caught_prior_cancellation_does_not_disable_deadline(mock_ctx):
    async def caller():
        asyncio.current_task().cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        with app(mock_ctx).log_capacity.request() as work:
            work.deadline = asyncio.get_running_loop().time() + 0.02
            with pytest.raises(httpx.TimeoutException):
                await log_work.log_step(asyncio.sleep)(0.1)

    await asyncio.create_task(caller())


@pytest.mark.parametrize("reader", ["batches", "long-tail", "multiline-tail"])
def test_cancel_during_log_scan(monkeypatch, reader):
    from mcp_zuul import log_search

    calls = 0

    def cancel_on_second_window():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(log_search, "check_cancelled", cancel_on_second_window)
    text = "ok\n" * 100_000 if reader == "multiline-tail" else "x" * (5 * log_search._BATCH_CHARS)
    with pytest.raises(asyncio.CancelledError):
        if reader != "batches":
            _logs._tail(text, 2, False)
        else:
            next(log_search.iter_log_batches(text))


@respx.mock
async def test_combined_releases_text_while_waiting_for_job_output(mock_ctx, monkeypatch):
    class LogText(str):
        pass

    base = _failure()
    respx.get(base + "zuul-manifest.json").respond(json={"tree": []})
    respx.get(base + "job-output.txt").respond(text="fatal: deployment failed")
    refs = []
    scanned = asyncio.Event()

    def track_text(raw):
        text = LogText(raw)
        refs.append(weakref.ref(text))
        asyncio.current_task().add_done_callback(lambda _: scanned.set())
        return text

    async def job_output(request):
        await _until(scanned.is_set)
        assert refs[0]() is None
        return httpx.Response(200, json=[])

    respx.get(base + "job-output.json.gz").mock(side_effect=job_output)
    monkeypatch.setattr(_builds, "strip_ansi", track_text)
    result = json.loads(await diagnose_and_test(mock_ctx, "failed", brief=False))
    assert result["diagnosis"]["log_context"][0][0]["text"] == "fatal: deployment failed"
