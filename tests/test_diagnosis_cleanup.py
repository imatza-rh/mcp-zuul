"""Diagnosis owns pending log, metadata and report reads until they finish closing."""

import asyncio
import json

import anyio
import httpx
import pytest
import respx

from mcp_zuul.tools import batch_diagnose, diagnose_and_test, diagnose_build
from tests.conftest import make_build, make_job_output_json

_API = "https://zuul.example.com/api/tenant/test-tenant/build/"
_LOGS = "https://logs.example.com/"


class _BlockedBody(httpx.AsyncByteStream):
    def __init__(self, pending):
        self.pending = pending
        self.started = asyncio.Event()
        self.closing = asyncio.Event()
        self.closed = False

    async def _wait(self):
        self.pending.add(asyncio.current_task())
        self.started.set()
        await asyncio.Future()

    async def head(self, request):
        try:
            await self._wait()
        finally:
            await self.aclose()

    async def __aiter__(self):
        await self._wait()
        yield b""  # Make this an async iterator.

    async def aclose(self):
        self.closing.set()
        await asyncio.sleep(0)  # Cancellation alone doesn't finish asynchronous teardown.
        self.closed = True


@pytest.fixture
async def block_read():
    pending: set[asyncio.Task] = set()

    def block(url, *, head=False):
        body = _BlockedBody(pending)
        if head:
            respx.head(url).mock(side_effect=body.head)
        else:
            respx.get(url).mock(return_value=httpx.Response(200, stream=body))
        return body

    yield block
    # Keep blocked tasks alive and release them even if a regression leaves them running.
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def _failure(uuid="failed"):
    base = f"{_LOGS}{uuid}/"
    build = make_build(uuid=uuid, result="FAILURE", log_url=base)
    respx.get(_API + uuid).respond(json=build)
    return base


@respx.mock
async def test_batch_timeout_closes_text_before_reusing_slot(mock_ctx, block_read):
    uuids = [f"failed-{i}" for i in range(19)]
    bodies: dict[str, _BlockedBody] = {}
    peak = 0

    async def timeout(request):
        nonlocal peak
        uuid = request.url.path.split("/")[1]
        await bodies[uuid].started.wait()
        peak = max(peak, sum(b.started.is_set() and not b.closed for b in bodies.values()))
        raise httpx.ReadTimeout("structured output", request=request)

    for uuid in uuids:
        base = _failure(uuid)
        bodies[uuid] = block_read(base + "job-output.txt")
        respx.get(base + "job-output.json.gz").mock(side_effect=timeout)
    respx.get(_API + "passed").respond(json=make_build(uuid="passed"))
    uuids.insert(6, "passed")

    async with asyncio.timeout(5):
        result = json.loads(await batch_diagnose(mock_ctx, uuids))

    assert all(b.closed for b in bodies.values())
    assert 1 < peak <= 5
    assert result["count"] == 20
    rows = result["builds"]
    assert rows[6]["result"] == "SUCCESS"
    assert rows[:6] + rows[7:] == [{"error": "Request timed out"}] * 19


@respx.mock
async def test_parent_cancellation_closes_first_wave_and_allows_retry(mock_ctx, block_read):
    uuids = [f"failed-{i}" for i in range(6)]
    bodies = []
    for uuid in uuids:
        base = _failure(uuid)
        for name in ("job-output.txt", "job-output.json.gz"):
            bodies.append(block_read(base + name))

    batch = asyncio.create_task(batch_diagnose(mock_ctx, uuids))
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(body.started.wait() for body in bodies[:10]))
    finally:
        batch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch
    assert all(body.closed for body in bodies[:10])
    assert not any(body.started.is_set() for body in bodies[10:])

    base = _LOGS + uuids[0] + "/"
    respx.get(base + "job-output.json.gz").respond(json=make_job_output_json(failed=True))
    respx.get(base + "job-output.txt").respond(404)
    retry = json.loads(await batch_diagnose(mock_ctx, uuids[:1]))
    assert retry["builds"][0]["root_cause"]["task"]


@respx.mock
@pytest.mark.parametrize("tool", [diagnose_build, diagnose_and_test])
async def test_fatal_timeout_drains_all_diagnosis_branches(mock_ctx, block_read, tool):
    base = _failure()
    text = block_read(base + "job-output.txt")
    if tool is diagnose_build:
        extra = block_read(base + "fetch-output.log", head=True)
    else:
        respx.get(base + "zuul-manifest.json").respond(json={"tree": [{"name": "test.xml"}]})
        extra = block_read(base + "test.xml")

    async def timeout(request):
        await text.started.wait()
        await extra.started.wait()
        raise httpx.ReadTimeout("structured output", request=request)

    respx.get(base + "job-output.json.gz").mock(side_effect=timeout)
    async with asyncio.timeout(5):
        result = json.loads(await tool(mock_ctx, "failed"))
    assert result == {"error": "Request timed out"}
    assert text.closed
    assert extra.closed


@respx.mock
async def test_cancellation_during_timeout_cleanup_finishes_closing_text(mock_ctx, block_read):
    base = _failure()
    text = block_read(base + "job-output.txt")

    async def timeout(request):
        await text.started.wait()
        raise httpx.ReadTimeout("structured output", request=request)

    respx.get(base + "job-output.json.gz").mock(side_effect=timeout)
    diagnosis = asyncio.create_task(diagnose_build(mock_ctx, "failed", brief=True))
    try:
        async with asyncio.timeout(5):
            await text.closing.wait()
    finally:
        diagnosis.cancel()
        with pytest.raises(asyncio.CancelledError):
            await diagnosis
    assert text.closed


@respx.mock
async def test_fatal_report_error_drains_other_report_reads(mock_ctx, block_read):
    base = _failure()
    respx.get(base + "job-output.json.gz").respond(json=[])
    respx.get(base + "job-output.txt").respond(404)
    manifest = {"tree": [{"name": "test-a.xml"}, {"name": "test-b.xml"}]}
    respx.get(base + "zuul-manifest.json").respond(json=manifest)
    other = block_read(base + "test-a.xml")

    async def fail(request):
        await other.started.wait()
        raise RuntimeError("unexpected report error")

    respx.get(base + "test-b.xml").mock(side_effect=fail)
    async with asyncio.timeout(5):
        result = json.loads(await diagnose_and_test(mock_ctx, "failed"))
    assert result == {"error": "Internal error: RuntimeError: unexpected report error"}
    assert other.closed


@respx.mock
async def test_missing_text_and_bad_report_preserve_partial_diagnosis(mock_ctx):
    base = _failure()
    respx.get(base + "job-output.json.gz").respond(json=make_job_output_json(failed=True))
    respx.get(base + "job-output.txt").respond(404)
    manifest = {"tree": [{"name": "test-a.xml"}, {"name": "test-b.xml"}]}
    respx.get(base + "zuul-manifest.json").respond(json=manifest)
    respx.get(base + "test-a.xml").respond(text="<testsuite>")
    respx.get(base + "test-b.xml").respond(
        text='<testsuite><testcase name="broken"><failure/></testcase></testsuite>'
    )

    result = json.loads(await diagnose_and_test(mock_ctx, "failed"))
    assert result["diagnosis"]["root_cause"]["task"]
    reports = result["test_results"]
    assert reports["status"] == "partial"
    assert reports["totals"]["failed"] == 1
    assert [s["file"] for s in reports["failed_suites"]] == ["test-b.xml"]


async def test_repeated_parent_cancellation_cannot_interrupt_a_close():
    from mcp_zuul.tools._diagnosis import _gather_diagnosis

    ready = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def child():
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async with asyncio.timeout(5):
        task = asyncio.create_task(_gather_diagnosis(child()))
        await ready.wait()
        task.cancel()
        await closing.wait()
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


@pytest.mark.parametrize("during_close", [False, True])
async def test_mcp_cancellation_does_not_spin_during_diagnosis_close(during_close):
    from mcp_zuul.tools._diagnosis import _gather_diagnosis

    parent = asyncio.current_task()
    counts = []

    async def read():
        try:
            if not during_close:
                scope.cancel()
            await asyncio.Event().wait()
        finally:
            if during_close:
                scope.cancel()
            for _ in range(12):
                await asyncio.sleep(0)
                counts.append(parent.cancelling())

    async def sibling():
        if during_close:
            raise ValueError("bad report")

    async with asyncio.timeout(2):
        with anyio.CancelScope() as scope:
            await _gather_diagnosis(read(), sibling())
            pytest.fail("caller cancellation was lost")
    assert scope.cancelled_caught
    # An unshielded AnyIO scope cancels the parent on every loop turn.
    assert len(counts) == 12 and counts[-1] == counts[1]
