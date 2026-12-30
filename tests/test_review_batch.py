"""Exercise admission through batch_diagnose and its individual log requests."""

import asyncio
import json

import httpx
import pytest
import respx

from mcp_zuul.helpers import app
from mcp_zuul.log_work import DIAGNOSIS
from mcp_zuul.tools import batch_diagnose
from tests.conftest import make_build, make_job_output_json

_API = "https://zuul.example.com/api/tenant/test-tenant/build/"


@pytest.mark.parametrize(
    "active,budget,expected",
    [(1, 150, 1), (5, 2 * DIAGNOSIS - 1, 1), (5, 2 * DIAGNOSIS, 2), (10, 300, 5)],
)
@respx.mock
async def test_batch_does_not_overfill_its_own_log_queue(mock_ctx, active, budget, expected):
    capacity = app(mock_ctx).log_capacity
    capacity.config.log_max_active = active
    capacity.config.log_budget_mib = budget
    capacity.config.log_max_queue = 0
    peak = 0

    async def output(request):
        nonlocal peak
        peak = max(peak, capacity.active)
        await asyncio.sleep(0)
        return httpx.Response(200, json=make_job_output_json(failed=True))

    uuids = [f"build-{i}" for i in range(7)]
    for uuid in uuids:
        base = f"https://logs.example.com/{uuid}/"
        build = make_build(uuid=uuid, job_name=uuid, result="FAILURE", log_url=base)
        respx.get(_API + uuid).respond(json=build)
        respx.get(base + "job-output.json.gz").mock(side_effect=output)
        respx.get(base + "job-output.txt").respond(text="ok\n")

    rows = json.loads(await batch_diagnose(mock_ctx, uuids))["builds"]

    assert [row.get("job") for row in rows] == uuids
    assert all(row["root_cause"]["task"] for row in rows)
    assert peak == expected
    assert capacity.active == capacity.queued == capacity.used_mib == 0


@respx.mock
async def test_batch_below_one_reservation_still_returns_metadata(mock_ctx):
    app(mock_ctx).config.log_budget_mib = DIAGNOSIS - 1
    respx.get(_API + "failed").respond(json=make_build(result="FAILURE"))
    respx.get(_API + "passed").respond(json=make_build(result="SUCCESS"))

    async with asyncio.timeout(3):
        rows = json.loads(await batch_diagnose(mock_ctx, ["failed", "passed"]))["builds"]

    assert "memory budget" in rows[0]["error"]
    assert rows[1]["result"] == "SUCCESS"
    assert len(respx.calls) == 2
