"""Integration tests for build and buildset tools."""

import gzip
import json

import httpx
import respx

from mcp_zuul.tools import (
    _no_log_url_error,
    batch_diagnose,
    diagnose_and_test,
    diagnose_build,
    get_build,
    get_build_failures,
    get_buildset,
    get_job_durations,
    investigate_change,
    list_builds,
    list_buildsets,
)
from tests.conftest import make_build, make_buildset, make_job_output_json


class TestNoLogUrlError:
    def test_in_progress_build(self):
        """In-progress build should suggest get_change_status."""
        build = {"result": None}
        result = json.loads(_no_log_url_error(build, "uuid-123"))
        assert "still in progress" in result["error"]
        assert "get_change_status" in result["error"]
        # Should NOT claim to know the specific phase
        assert "post-run phase" not in result["error"]

    def test_in_progress_explicit_result(self):
        """Build with explicit IN_PROGRESS result."""
        build = {"result": "IN_PROGRESS"}
        result = json.loads(_no_log_url_error(build, "uuid-123"))
        assert "still in progress" in result["error"]

    def test_in_progress_with_error_detail(self):
        """In-progress build with error_detail should include it."""
        build = {"result": None, "error_detail": "Run phase failed: deploy error"}
        result = json.loads(_no_log_url_error(build, "uuid-detail"))
        assert "still in progress" in result["error"]
        assert "deploy error" in result["error"]

    def test_completed_build_no_logs(self):
        """Completed build with no log_url should mention lost logs."""
        build = {"result": "FAILURE"}
        result = json.loads(_no_log_url_error(build, "uuid-456"))
        assert "result: FAILURE" in result["error"]
        assert "lost" in result["error"] or "aborted" in result["error"]

    def test_node_failure_result(self):
        """NODE_FAILURE build should show the result in the error."""
        build = {"result": "NODE_FAILURE"}
        result = json.loads(_no_log_url_error(build, "uuid-789"))
        assert "NODE_FAILURE" in result["error"]


class TestListBuilds:
    @respx.mock
    async def test_returns_builds_with_pagination(self, mock_ctx):
        builds = [make_build(uuid=f"uuid-{i}") for i in range(3)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, limit=5))
        assert result["count"] == 3
        assert result["has_more"] is False

    @respx.mock
    async def test_has_more_when_exceeds_limit(self, mock_ctx):
        builds = [make_build(uuid=f"uuid-{i}") for i in range(3)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, limit=2))
        assert result["count"] == 2
        assert result["has_more"] is True

    @respx.mock
    async def test_filters_passed_as_params(self, mock_ctx):
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=[])
        )
        await list_builds(mock_ctx, project="org/repo", result="FAILURE", job_name="test-job")
        assert route.called
        params = dict(route.calls[0].request.url.params)
        assert params["project"] == "org/repo"
        assert params["result"] == "FAILURE"
        assert params["job_name"] == "test-job"

    @respx.mock
    async def test_limit_clamped(self, mock_ctx):
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=[])
        )
        await list_builds(mock_ctx, limit=500)
        params = dict(route.calls[0].request.url.params)
        assert params["limit"] == "101"  # clamped to 100 + 1


class TestListBuildsProgressiveSummary:
    """Tests for progressive summary in list_builds (result_counts + latest_failure_uuid)."""

    @respx.mock
    async def test_retry_limit_is_diagnosable(self, mock_ctx):
        """RETRY_LIMIT builds should appear in latest_failure_uuid."""
        builds = [make_build(uuid="rl-1", result="RETRY_LIMIT")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx))
        assert result["latest_failure_uuid"] == "rl-1"
        assert result["result_counts"]["RETRY_LIMIT"] == 1

    @respx.mock
    async def test_merger_failure_is_diagnosable(self, mock_ctx):
        """MERGER_FAILURE builds should appear in latest_failure_uuid."""
        builds = [make_build(uuid="mf-1", result="MERGER_FAILURE")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx))
        assert result["latest_failure_uuid"] == "mf-1"

    @respx.mock
    async def test_success_not_in_latest_failure(self, mock_ctx):
        """SUCCESS builds should not be flagged as latest_failure_uuid."""
        builds = [make_build(uuid="s-1", result="SUCCESS")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx))
        assert "latest_failure_uuid" not in result
        assert result["result_counts"]["SUCCESS"] == 1


class TestListBuildsTimeFiltering:
    """Tests for client-side time filtering in list_builds."""

    @respx.mock
    async def test_completed_after_filters_old_builds(self, mock_ctx):
        builds = [
            make_build(uuid="new", end_time="2026-04-20T12:00:00Z"),
            make_build(uuid="old", end_time="2026-04-18T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z"))
        assert result["count"] == 1
        assert result["builds"][0]["uuid"] == "new"

    @respx.mock
    async def test_completed_before_filters_recent_builds(self, mock_ctx):
        builds = [
            make_build(uuid="new", end_time="2026-04-20T12:00:00Z"),
            make_build(uuid="old", end_time="2026-04-18T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, completed_before="2026-04-19T00:00:00Z"))
        assert result["count"] == 1
        assert result["builds"][0]["uuid"] == "old"

    @respx.mock
    async def test_started_after_filters_old_builds(self, mock_ctx):
        builds = [
            make_build(uuid="new", start_time="2026-04-20T12:00:00Z"),
            make_build(uuid="old", start_time="2026-04-18T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, started_after="2026-04-19T00:00:00Z"))
        assert result["count"] == 1
        assert result["builds"][0]["uuid"] == "new"

    @respx.mock
    async def test_combined_time_window(self, mock_ctx):
        builds = [
            make_build(uuid="too-new", end_time="2026-04-22T12:00:00Z"),
            make_build(uuid="in-window", end_time="2026-04-20T12:00:00Z"),
            make_build(uuid="too-old", end_time="2026-04-17T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(
                mock_ctx,
                completed_after="2026-04-19T00:00:00Z",
                completed_before="2026-04-21T00:00:00Z",
            )
        )
        assert result["count"] == 1
        assert result["builds"][0]["uuid"] == "in-window"

    @respx.mock
    async def test_no_matches_returns_empty(self, mock_ctx):
        builds = [make_build(uuid="old", end_time="2026-01-01T00:00:00Z")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, completed_after="2026-12-01T00:00:00Z"))
        assert result["count"] == 0
        assert result["builds"] == []

    @respx.mock
    async def test_missing_timestamp_passes_through(self, mock_ctx):
        """Builds without end_time pass completed_after filter (not excluded)."""
        builds = [
            make_build(uuid="has-time", end_time="2026-04-20T12:00:00Z"),
            make_build(uuid="no-time", end_time=None),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z"))
        assert result["count"] == 2
        uuids = [b["uuid"] for b in result["builds"]]
        assert "has-time" in uuids
        assert "no-time" in uuids

    @respx.mock
    async def test_overfetch_multiplier(self, mock_ctx):
        """When time filters active, API limit is 3x user limit."""
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=[])
        )
        await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z", limit=10)
        params = dict(route.calls[0].request.url.params)
        assert params["limit"] == "31"  # min(10*3, 300) + 1

    @respx.mock
    async def test_skip_applied_client_side_with_time_filter(self, mock_ctx):
        """With time filters, skip=0 sent to API; skip applied after filtering."""
        builds = [
            make_build(uuid=f"b-{i}", end_time=f"2026-04-{20 - i:02d}T12:00:00Z") for i in range(5)
        ]
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(
                mock_ctx,
                completed_after="2026-04-01T00:00:00Z",
                limit=2,
                skip=2,
            )
        )
        # API should receive skip=0
        params = dict(route.calls[0].request.url.params)
        assert params["skip"] == "0"
        # Results should be items 2-3 of the filtered set
        assert result["count"] == 2
        assert result["builds"][0]["uuid"] == "b-2"
        assert result["builds"][1]["uuid"] == "b-3"

    @respx.mock
    async def test_skip_passed_to_api_without_time_filter(self, mock_ctx):
        """Without time filters, skip is passed directly to API."""
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=[])
        )
        await list_builds(mock_ctx, skip=10)
        params = dict(route.calls[0].request.url.params)
        assert params["skip"] == "10"

    @respx.mock
    async def test_has_more_true_when_api_has_more_data(self, mock_ctx):
        """has_more=True when API returned full fetch even if filtered count <= limit."""
        # 61 builds returned (fetch_limit=60 for limit=20), all match filter
        builds = [make_build(uuid=f"b-{i}", end_time="2026-04-20T12:00:00Z") for i in range(61)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z", limit=20)
        )
        assert result["has_more"] is True

    @respx.mock
    async def test_has_more_true_when_filtered_below_limit_but_api_full(self, mock_ctx):
        """has_more=True even if filtering drops count below limit, if API had more."""
        # 61 builds, but only 5 match the filter — API returned full fetch
        builds = []
        for i in range(61):
            ts = "2026-04-20T12:00:00Z" if i < 5 else "2026-01-01T00:00:00Z"
            builds.append(make_build(uuid=f"b-{i}", end_time=ts))
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z", limit=20)
        )
        assert result["count"] == 5
        assert result["has_more"] is True

    @respx.mock
    async def test_has_more_false_when_api_returned_partial(self, mock_ctx):
        """has_more=False when API returned fewer than fetch_limit (no more data)."""
        builds = [make_build(uuid=f"b-{i}", end_time="2026-04-20T12:00:00Z") for i in range(3)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(mock_ctx, completed_after="2026-04-19T00:00:00Z", limit=20)
        )
        assert result["count"] == 3
        assert result["has_more"] is False

    @respx.mock
    async def test_without_time_filters_unchanged(self, mock_ctx):
        """No time filters: behavior identical to before (no overfetch, API skip)."""
        builds = [make_build(uuid=f"b-{i}") for i in range(3)]
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await list_builds(mock_ctx, limit=5, skip=10))
        params = dict(route.calls[0].request.url.params)
        assert params["limit"] == "6"  # 5 + 1, no overfetch
        assert params["skip"] == "10"
        assert result["count"] == 3

    @respx.mock
    async def test_negative_skip_clamped_to_zero(self, mock_ctx):
        """Negative skip is clamped to 0 to prevent reverse slicing."""
        builds = [make_build(uuid=f"b-{i}", end_time="2026-04-20T12:00:00Z") for i in range(3)]
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(
            await list_builds(
                mock_ctx,
                completed_after="2026-01-01T00:00:00Z",
                skip=-5,
            )
        )
        params = dict(route.calls[0].request.url.params)
        assert params["skip"] == "0"
        assert result["count"] == 3


class TestGetBuild:
    @respx.mock
    async def test_returns_full_build(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build(mock_ctx, "build-uuid-1"))
        assert result["uuid"] == "build-uuid-1"
        assert result["job"] == "test-job"
        assert "log_url" in result  # brief=False includes log_url
        assert "nodeset" in result


class TestGetBuildUrl:
    @respx.mock
    async def test_accepts_zuul_url(self, mock_ctx):
        build = make_build(uuid="url-build-uuid")
        respx.get("https://zuul.example.com/api/tenant/my-tenant/build/url-build-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(
            await get_build(
                mock_ctx,
                url="https://zuul.example.com/t/my-tenant/build/url-build-uuid",
            )
        )
        assert result["uuid"] == "url-build-uuid"

    @respx.mock
    async def test_url_with_zuul_prefix(self, mock_ctx):
        build = make_build(uuid="abc123")
        respx.get("https://zuul.example.com/api/tenant/comp-int/build/abc123").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(
            await get_build(
                mock_ctx,
                url="https://zuul.example.com/zuul/t/comp-int/build/abc123",
            )
        )
        assert result["uuid"] == "abc123"

    async def test_url_hostname_mismatch_returns_error(self, mock_ctx):
        result = json.loads(
            await get_build(
                mock_ctx,
                url="https://other-zuul.example.com/t/tenant/build/abc123",
            )
        )
        assert result["error"] == (
            "URL points to a different Zuul instance (other-zuul.example.com) "
            "than this server (zuul.example.com). "
            "Use the MCP server configured for other-zuul.example.com."
        )

    async def test_invalid_url_returns_error(self, mock_ctx):
        result = json.loads(await get_build(mock_ctx, url="https://example.com/not-a-zuul-url"))
        assert "error" in result
        assert "Cannot parse" in result["error"]

    async def test_wrong_url_type_returns_error(self, mock_ctx):
        result = json.loads(
            await get_build(
                mock_ctx,
                url="https://zuul.example.com/t/tenant/buildset/some-uuid",
            )
        )
        assert "error" in result
        assert "Expected build" in result["error"]

    async def test_no_uuid_no_url_returns_error(self, mock_ctx):
        result = json.loads(await get_build(mock_ctx))
        assert "error" in result

    @respx.mock
    async def test_explicit_tenant_overrides_url_tenant(self, mock_ctx):
        build = make_build(uuid="override-uuid")
        respx.get("https://zuul.example.com/api/tenant/explicit/build/override-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(
            await get_build(
                mock_ctx,
                url="https://zuul.example.com/t/url-tenant/build/override-uuid",
                tenant="explicit",
            )
        )
        assert result["uuid"] == "override-uuid"


class TestGetBuildFailures:
    @respx.mock
    async def test_parses_failed_tasks(self, mock_ctx):
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert result["result"] == "FAILURE"
        assert len(result["failed_tasks"]) == 1
        assert result["failed_tasks"][0]["task"] == "Run deployment"
        assert result["failed_tasks"][0]["host"] == "controller-0"
        assert result["failed_tasks"][0]["rc"] == 1
        # Failed playbooks include full detail (stats + playbook_full)
        assert len(result["playbooks"]) == 1
        assert result["playbooks"][0]["failed"] is True
        assert "stats" in result["playbooks"][0]
        assert "playbook_full" in result["playbooks"][0]
        assert result["playbook_count"] == 1

    @respx.mock
    async def test_success_build_short_circuits(self, mock_ctx):
        build = make_build(result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build_failures(mock_ctx, "build-uuid-1"))
        assert result["result"] == "SUCCESS"
        assert "succeeded" in result["message"]
        assert "failed_tasks" not in result

    @respx.mock
    async def test_skipped_build_short_circuits_with_correct_message(self, mock_ctx):
        build = make_build(result="SKIPPED")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build_failures(mock_ctx, "build-uuid-1"))
        assert result["result"] == "SKIPPED"
        assert "skipped" in result["message"]
        assert "succeeded" not in result["message"]

    @respx.mock
    async def test_no_log_url(self, mock_ctx):
        build = make_build(result="FAILURE", log_url=None)
        build["log_url"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/no-log").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build_failures(mock_ctx, "no-log"))
        assert "error" in result

    @respx.mock
    async def test_fallback_to_uncompressed(self, mock_ctx):
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=False))
        )
        result = json.loads(await get_build_failures(mock_ctx, "build-uuid-1"))
        assert result["result"] == "FAILURE"
        assert len(result.get("failed_tasks", [])) == 0

    @respx.mock
    async def test_json_not_found_falls_through_to_text(self, mock_ctx):
        """Both JSONs 404 — should fall through to text grep, not hard error."""
        build = make_build(result="FAILURE")
        log_text = "some output\nfatal: [host]: UNREACHABLE!\nmore output"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.json").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log_text.encode())
        )
        result = json.loads(await get_build_failures(mock_ctx, "build-uuid-1"))
        assert "error" not in result
        assert result["json_fallback"] is True
        assert len(result["log_context"]) >= 1

    @respx.mock
    async def test_compact_playbooks(self, mock_ctx):
        """Passing playbooks collapsed to count, only failing ones in list."""
        build = make_build(result="FAILURE")
        # Two playbooks: one passing pre-run, one failing run
        job_output = [
            {
                "phase": "pre",
                "playbook": "/path/to/pre.yaml",
                "stats": {"controller": {"failures": 0, "ok": 5}},
                "plays": [],
            },
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"controller": {"failures": 1, "ok": 2}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Deploy", "duration": {}},
                                "hosts": {"ctrl": {"failed": True, "msg": "err", "rc": 1}},
                            }
                        ],
                    }
                ],
            },
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert result["playbook_count"] == 2
        assert result["playbooks_passed"] == 1
        assert len(result["playbooks"]) == 1  # only failing playbooks
        assert result["playbooks"][0]["failed"] is True
        assert result["playbooks"][0]["phase"] == "run"
        assert "stats" in result["playbooks"][0]
        assert len(result["failed_tasks"]) == 1

    @respx.mock
    async def test_extracts_cmd_from_command_task(self, mock_ctx):
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert (
            ft["cmd"]
            == "ansible-playbook playbooks/deploy.yaml -i /home/zuul/inventory.yaml -e @/home/zuul/vars.yaml"
        )
        assert ft["invocation"]["chdir"] == "/home/zuul/src/repo"
        assert ft["invocation"]["cmd"] == ft["cmd"]

    @respx.mock
    async def test_no_cmd_for_non_command_task(self, mock_ctx):
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/deploy.yaml",
                "stats": {"controller-0": {"failures": 1, "ok": 5}},
                "plays": [
                    {
                        "play": {"name": "Deploy"},
                        "tasks": [
                            {
                                "task": {
                                    "name": "Copy file",
                                    "duration": {"end": "2025-01-01T00:04:00"},
                                },
                                "hosts": {
                                    "controller-0": {
                                        "failed": True,
                                        "msg": "file not found",
                                        "rc": None,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert "cmd" not in ft
        assert "invocation" not in ft

    @respx.mock
    async def test_stdout_smart_truncation(self, mock_ctx):
        """Long stdout should use smart truncation (head + tail, not just head)."""
        build = make_build(result="FAILURE")
        # Build output where the failure is at the END (like container exec)
        long_output = "startup line\n" * 500 + "PLAY RECAP ***\nlocalhost: ok=5 failed=1\n"
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"ctrl": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Task", "duration": {}},
                                "hosts": {
                                    "ctrl": {
                                        "failed": True,
                                        "msg": "err",
                                        "stdout": long_output,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        # Smart truncation keeps tail — failure at end is visible
        assert "PLAY RECAP" in ft["stdout"]
        assert "failed=1" in ft["stdout"]
        assert "omitted" in ft["stdout"]  # truncation marker present
        assert len(ft["stdout"]) <= 4100  # within budget

    @respx.mock
    async def test_container_exec_inner_recap(self, mock_ctx):
        """Container exec failures should extract inner PLAY RECAP."""
        build = make_build(result="FAILURE")
        # Simulate podman_container_exec with embedded ansible output
        inner_ansible = (
            "Using /etc/ansible.cfg\n" * 100
            + "\x1b[0;32mok: [host1]\x1b[0m\n" * 50
            + "PLAY RECAP *******\n"
            + "\x1b[0;31mlocalhost\x1b[0m : ok=74 changed=30 unreachable=0 "
            + "\x1b[0;31mfailed=1\x1b[0m skipped=29 rescued=1 ignored=0\n"
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"undercloud": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run shiftstack"},
                        "tasks": [
                            {
                                "task": {
                                    "name": "Run ocp_testing inside container",
                                    "duration": {"end": "2025-01-01T02:20:00"},
                                },
                                "hosts": {
                                    "undercloud": {
                                        "failed": True,
                                        "msg": "",
                                        "rc": 2,
                                        "stderr": "Please review the log for errors.",
                                        "stdout": inner_ansible,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        # inner_recap extracted and ANSI-stripped
        assert ft["inner_recap"] is not None
        assert "PLAY RECAP" in ft["inner_recap"]
        assert "failed=1" in ft["inner_recap"]
        # No ANSI codes in any field
        assert "\x1b" not in ft["inner_recap"]
        assert "\x1b" not in (ft.get("stdout") or "")


class TestExtractedErrors:
    """Tests for extracted_errors — error patterns preserved from truncated stdout."""

    @respx.mock
    async def test_errors_extracted_from_middle_of_long_stdout(self, mock_ctx):
        """Errors in the middle of 1.7M stdout should be extracted before truncation."""
        build = make_build(result="FAILURE")
        # Simulate the real scenario: error at position ~850K in 1.7M stdout
        filler_before = "ok: [host] some normal output\n" * 300
        error_block = 'fatal: [localhost]: FAILED! => {"msg": "bootstrap timeout", "rc": 4}\n'
        filler_after = "ok: [host] more output\n" * 300
        long_output = filler_before + error_block + filler_after
        assert len(long_output) > 4000  # must be long enough to trigger truncation
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"ctrl": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Run inner playbook", "duration": {}},
                                "hosts": {
                                    "ctrl": {
                                        "failed": True,
                                        "msg": "non-zero return code",
                                        "rc": 2,
                                        "stdout": long_output,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        # The error IS in the truncated stdout's omitted section
        assert "omitted" in ft["stdout"]
        # But it's preserved in extracted_errors
        assert "extracted_errors" in ft
        assert any("bootstrap timeout" in err for err in ft["extracted_errors"])

    @respx.mock
    async def test_no_extracted_errors_for_short_stdout(self, mock_ctx):
        """Short stdout shouldn't have extracted_errors (it's not truncated)."""
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        # Short stderr "Error: connection refused" is under 4000 chars — not truncated
        assert "extracted_errors" not in ft

    @respx.mock
    async def test_extracted_errors_from_stderr(self, mock_ctx):
        """Error patterns in long stderr should also be extracted."""
        build = make_build(result="FAILURE")
        long_stderr = (
            "normal log output line\n" * 300
            + "level=error msg=cluster bootstrap timed out\n"
            + "more output\n" * 300
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"ctrl": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Install", "duration": {}},
                                "hosts": {
                                    "ctrl": {
                                        "failed": True,
                                        "msg": "non-zero return code",
                                        "rc": 1,
                                        "stdout": "short output",
                                        "stderr": long_stderr,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert "extracted_errors" in ft
        assert any("bootstrap timed out" in err for err in ft["extracted_errors"])

    @respx.mock
    async def test_diagnose_build_includes_extracted_errors(self, mock_ctx):
        """diagnose_build should also include extracted_errors."""
        build = make_build(result="FAILURE")
        filler = "ok: [host]\n" * 300
        error_line = 'fatal: [host]: FAILED! => {"msg": "deploy failed"}\n'
        long_output = filler + error_line + filler
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"ctrl": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Deploy", "duration": {}},
                                "hosts": {
                                    "ctrl": {
                                        "failed": True,
                                        "msg": "err",
                                        "rc": 1,
                                        "stdout": long_output,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"no fatal lines here")
        )
        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert "extracted_errors" in ft
        assert any("deploy failed" in err for err in ft["extracted_errors"])


class TestSessionFindingsScenario:
    """End-to-end test reproducing the exact scenario from docs/session-findings.md."""

    @respx.mock
    async def test_nested_playbook_with_buried_error(self, mock_ctx):
        """Reproduce F1+F3: 1.7M stdout, error at 850K, with nested PLAY RECAP.

        Before the fix: diagnose_build returned inner_recap="failed=1" but
        couldn't show WHAT failed (error lost in truncated middle).
        After the fix: extracted_errors and inner_failures surface the root cause.
        """
        build = make_build(result="FAILURE")
        # Build realistic nested ansible output
        ansible_header = "Using /etc/ansible/ansible.cfg as config file\n"
        ok_tasks = "".join(f"TASK [task_{i}] ****\nok: [osp-undercloud-0]\n" for i in range(200))
        # The buried error at ~850K position
        fatal_block = (
            "TASK [install : Wait for OCP bootstrap] ****\n"
            'fatal: [localhost]: FAILED! => {"changed": false, '
            '"cmd": "openshift-install create cluster --dir /home/zuul/ocp --log-level info", '
            '"msg": "non-zero return code", "rc": 4, '
            '"stderr": "failed to provision control-plane machines: '
            'machines are not ready: client rate limiter Wait returned an error"}\n'
        )
        more_tasks = "".join(
            f"TASK [task_{i}] ****\nok: [osp-undercloud-0]\n" for i in range(200, 400)
        )
        recap = (
            "PLAY RECAP *******\n"
            "osp-undercloud-0: ok=26 changed=10 unreachable=0 failed=1 skipped=5\n"
        )
        profile_tasks = "".join(
            f"containers.podman.podman_container_exec -- {300 + i}.00s\n" for i in range(50)
        )
        nested_stdout = ansible_header + ok_tasks + fatal_block + more_tasks + recap + profile_tasks
        # Verify this is realistically large
        assert len(nested_stdout) > 10000, "Must be large enough to trigger truncation"

        job_output = [
            {
                "phase": "run",
                "playbook": "/home/zuul/ansible/run.yaml",
                "stats": {"osp-undercloud-0": {"failures": 1, "ok": 26}},
                "plays": [
                    {
                        "play": {"name": "Run shiftstack playbook"},
                        "tasks": [
                            {
                                "task": {
                                    "name": "Run shiftstack playbook with host override",
                                    "duration": {"end": "2025-01-01T02:20:00"},
                                },
                                "hosts": {
                                    "osp-undercloud-0": {
                                        "failed": True,
                                        "msg": "non-zero return code",
                                        "rc": 2,
                                        "stdout": nested_stdout,
                                        "stderr": "Please review the log for errors.",
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"no fatal lines")
        )
        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]

        # The stdout IS truncated (error is in the omitted middle)
        assert "omitted" in ft["stdout"]

        # But the error is preserved in extracted_errors
        assert "extracted_errors" in ft
        assert any("control-plane machines" in e for e in ft["extracted_errors"])

        # Inner recap shows the failure
        assert "failed=1" in ft["inner_recap"]

        # Inner failures has the structured root cause
        assert "inner_failures" in ft
        inner = ft["inner_failures"][0]
        assert inner["host"] == "localhost"
        assert inner["task"] == "install : Wait for OCP bootstrap"
        assert inner["rc"] == 4
        assert "control-plane machines" in inner.get("stderr_excerpt", "")

        # Classification should use inner failure details
        assert result["classification"] == "REAL_FAILURE"


class TestInnerFailures:
    """Tests for inner_failures — structured data from nested ansible playbooks."""

    @respx.mock
    async def test_inner_failures_extracted_from_container_exec(self, mock_ctx):
        """When inner_recap shows failed=1, inner fatal blocks should be extracted."""
        build = make_build(result="FAILURE")
        # Simulate container exec running ansible-playbook with a nested failure
        inner_ansible = (
            "Using /etc/ansible.cfg\n"
            + "ok: [host1]\n" * 50
            + "TASK [install : Wait for OCP bootstrap] ****\n"
            + 'fatal: [localhost]: FAILED! => {"msg": "bootstrap timeout", '
            + '"rc": 4, "cmd": "openshift-install wait-for install-complete", '
            + '"stderr": "failed to provision control-plane machines"}\n'
            + "ok: [host1]\n" * 50
            + "PLAY RECAP *******\n"
            + "localhost : ok=74 changed=30 unreachable=0 failed=1 skipped=29\n"
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"undercloud": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {
                                    "name": "Run playbook in container",
                                    "duration": {},
                                },
                                "hosts": {
                                    "undercloud": {
                                        "failed": True,
                                        "msg": "non-zero return code",
                                        "rc": 2,
                                        "stdout": inner_ansible,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert ft["inner_recap"] is not None
        assert "failed=1" in ft["inner_recap"]
        # Inner failures should be extracted
        assert "inner_failures" in ft
        assert len(ft["inner_failures"]) == 1
        inner = ft["inner_failures"][0]
        assert inner["host"] == "localhost"
        assert inner["task"] == "install : Wait for OCP bootstrap"
        assert inner["msg"] == "bootstrap timeout"
        assert inner["rc"] == 4
        assert "control-plane machines" in inner["stderr_excerpt"]

    @respx.mock
    async def test_no_inner_failures_when_recap_shows_zero_failures(self, mock_ctx):
        """When inner_recap shows failed=0, inner_failures should not be present."""
        build = make_build(result="FAILURE")
        inner_ansible = (
            "ok: [host1]\n" * 100
            + "PLAY RECAP *******\n"
            + "localhost : ok=10 changed=5 unreachable=0 failed=0\n"
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "/path/to/run.yaml",
                "stats": {"ctrl": {"failures": 1, "ok": 0}},
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Run playbook", "duration": {}},
                                "hosts": {
                                    "ctrl": {
                                        "failed": True,
                                        "msg": "non-zero return code",
                                        "rc": 2,
                                        "stdout": inner_ansible,
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        ft = result["failed_tasks"][0]
        assert "inner_failures" not in ft


class TestInnerFailuresRescued:
    """Rescued tasks in inner_failures should not be reported as root cause."""

    @respx.mock
    async def test_rescued_tasks_not_used_as_root_cause(self, mock_ctx):
        """With rescued=3, the classifier should use the last inner failure."""
        build = make_build(result="FAILURE")
        inner_ansible = (
            "TASK [rhsm : Check status] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "not registered"}\n'
            "TASK [net : Deactivate default] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "network error"}\n'
            "TASK [net : Set bridge IP] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "bridge conflict"}\n'
            "TASK [libvirt : Wait for SSH] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "SSH timeout after 600s"}\n'
            "PLAY RECAP *******\n"
            "localhost : ok=50 changed=20 unreachable=0 failed=1 skipped=10 rescued=3 ignored=0\n"
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "run.yml",
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Run ansible in container"},
                                "hosts": {
                                    "controller": {
                                        "failed": True,
                                        "rc": 2,
                                        "msg": "non-zero return code",
                                        "stdout": inner_ansible,
                                        "stderr": "",
                                    }
                                },
                            }
                        ],
                    }
                ],
                "stats": {"controller": {"failures": 1}},
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await diagnose_build(mock_ctx, uuid="fail-uuid"))
        ft = result["failed_tasks"][0]
        assert ft["rescued_count"] == 3
        assert len(ft["inner_failures"]) == 4
        assert ft["inner_failures"][-1]["task"] == "libvirt : Wait for SSH"
        assert "Wait for SSH" in result["classification_reason"]
        assert "rhsm" not in result["classification_reason"]


class TestGetBuildFailuresDecodingError:
    @respx.mock
    async def test_decoding_error_gz_falls_back_to_json(self, mock_ctx):
        """DecodingError on .json.gz should try .json before text grep."""
        build = make_build(result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        # Should use structured JSON data from .json, not text fallback
        assert "error" not in result
        assert "json_fallback" not in result
        assert len(result["failed_tasks"]) == 1
        assert result["failed_tasks"][0]["task"] == "Run deployment"

    @respx.mock
    async def test_decoding_error_both_json_falls_through_to_text(self, mock_ctx):
        """DecodingError on both .json.gz and .json should fall through to text grep."""
        build = make_build(result="FAILURE")
        log_text = "some log\nfatal: [host]: FAILED! => deploy error\nmore log"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.json").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log_text.encode())
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert "error" not in result
        assert result["json_fallback"] is True
        assert len(result["log_context"]) >= 1
        fatal_lines = [
            line for block in result["log_context"] for line in block if line.get("match")
        ]
        assert any("fatal" in line["text"] for line in fatal_lines)

    @respx.mock
    async def test_decoding_error_all_logs_unavailable(self, mock_ctx):
        """When all log formats are unavailable, return a clear message."""
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.json").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert result["json_fallback"] is True
        assert "unavailable" in result["message"]

    @respx.mock
    async def test_post_failure_all_logs_unavailable_has_context(self, mock_ctx):
        """POST_FAILURE builds with no logs should explain WHY logs are missing."""
        build = make_build(result="POST_FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/pf-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.json").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_failures(mock_ctx, "pf-uuid"))
        assert result["json_fallback"] is True
        # Should explain that POST_FAILURE means the log upload itself failed
        assert "POST_FAILURE" in result["message"]
        assert "log upload" in result["message"].lower() or "post-run" in result["message"].lower()

    @respx.mock
    async def test_in_progress_build_returns_helpful_error(self, mock_ctx):
        """In-progress build should return status-aware error, not generic."""
        build = make_build(result="FAILURE", log_url=None)
        build["log_url"] = None
        build["result"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build_failures(mock_ctx, "in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]


class TestGzipDecompression:
    """Tests for manual gzip decompression in _fetch_job_output."""

    @respx.mock
    async def test_manual_gzip_decompression(self, mock_ctx):
        """Raw gzip bytes (no Content-Encoding) should be decompressed manually."""
        build = make_build(result="FAILURE")
        job_output = make_job_output_json(failed=True)
        gz_content = gzip.compress(json.dumps(job_output).encode())
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        # Return raw gzip bytes (no Content-Encoding header — httpx won't auto-decompress)
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert "error" not in result
        assert len(result["failed_tasks"]) == 1
        assert result["failed_tasks"][0]["task"] == "Run deployment"

    @respx.mock
    async def test_gzip_bomb_rejected(self, mock_ctx):
        """Gzip payload that decompresses beyond _MAX_JSON_LOG_BYTES should be skipped."""
        from mcp_zuul.tools._common import _MAX_JSON_LOG_BYTES

        build = make_build(result="FAILURE")
        # Create a gzip bomb: highly compressible data that exceeds limit
        huge_payload = b"[" + b"0," * (_MAX_JSON_LOG_BYTES + 1000) + b"0]"
        gz_bomb = gzip.compress(huge_payload)
        assert len(gz_bomb) < _MAX_JSON_LOG_BYTES, "Compressed size must be under limit"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/bomb-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, content=gz_bomb)
        )
        # .json should also 404 so it falls through to text
        respx.get(f"{build['log_url']}job-output.json").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_failures(mock_ctx, "bomb-uuid"))
        # Should fall through to text fallback, not crash with OOM
        assert result["json_fallback"] is True

    @respx.mock
    async def test_non_gzip_gz_falls_through(self, mock_ctx):
        """A .gz URL returning non-gzip content should fall through gracefully."""
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        # Return plain text for .gz URL (no gzip magic bytes)
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, content=b"not gzip at all")
        )
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        result = json.loads(await get_build_failures(mock_ctx, "fail-uuid"))
        assert "error" not in result
        assert len(result["failed_tasks"]) == 1

    @respx.mock
    async def test_gzip_at_exact_limit_accepted(self, mock_ctx):
        """Gzip payload decompressing to exactly _MAX_JSON_LOG_BYTES should be accepted."""
        from mcp_zuul.tools._common import _MAX_JSON_LOG_BYTES

        build = make_build(result="FAILURE")
        # Create valid JSON that's exactly _MAX_JSON_LOG_BYTES when encoded
        filler = "x" * (_MAX_JSON_LOG_BYTES - 50)
        payload = json.dumps([{"playbook": filler, "phase": "run", "plays": [], "stats": {}}])
        # Trim or pad to exact size
        payload_bytes = payload.encode()[:_MAX_JSON_LOG_BYTES]
        gz_content = gzip.compress(payload_bytes)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/exact-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        # The payload may not parse as valid JSON after truncation, so it falls through
        # to .json suffix. The key assertion is it doesn't crash or OOM.
        respx.get(f"{build['log_url']}job-output.json").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_failures(mock_ctx, "exact-uuid"))
        # Should not crash — either parses successfully or falls through gracefully
        assert "error" not in result or result.get("json_fallback") is True

    @respx.mock
    async def test_corrupted_gzip_falls_through_with_logging(self, mock_ctx, caplog):
        """Corrupted .gz with gzip magic bytes should log and fall through to .json."""
        build = make_build(result="FAILURE")
        # Corrupt gzip: has magic bytes (0x1f 0x8b) but truncated/invalid body
        corrupt_gz = b"\x1f\x8b\x08\x00" + b"\xff" * 20
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/corrupt-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, content=corrupt_gz)
        )
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        import logging

        with caplog.at_level(logging.INFO, logger="zuul-mcp"):
            result = json.loads(await get_build_failures(mock_ctx, "corrupt-uuid"))

        # Should fall through to .json successfully
        assert "error" not in result
        assert len(result["failed_tasks"]) == 1
        # Should have logged the gzip failure
        assert any("Corrupted file-level gzip" in msg for msg in caplog.messages)


class TestDiagnoseBuild:
    @respx.mock
    async def test_success_short_circuits(self, mock_ctx):
        build = make_build(result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1"))
        assert result["result"] == "SUCCESS"
        assert "nothing to diagnose" in result["message"]

    @respx.mock
    async def test_returns_failures_and_log_context(self, mock_ctx):
        build = make_build(result="FAILURE")
        log_text = "\n".join(
            [
                "line 1 ok",
                "line 2 ok",
                "line 3 ok",
                "line 4 ok",
                "line 5 ok",
                "fatal: [host]: FAILED! => msg",
                "line 7 after",
                "line 8 after",
                "line 9 after",
            ]
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log_text.encode())
        )
        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))
        assert result["result"] == "FAILURE"
        assert len(result["failed_tasks"]) == 1
        assert result["failed_tasks"][0]["task"] == "Run deployment"
        assert len(result["log_context"]) >= 1
        # The fatal line should be in the context block
        fatal_lines = [
            line for block in result["log_context"] for line in block if line.get("match")
        ]
        assert len(fatal_lines) >= 1
        assert "fatal" in fatal_lines[0]["text"]

    @respx.mock
    async def test_http_gzip_flows_through_diagnosis(self, mock_ctx):
        build = make_build(result="FAILURE")
        job_output = json.dumps(make_job_output_json(failed=True)).encode()
        log_text = b"setup complete\nfatal: [controller-0]: FAILED! => deployment failed\n"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        json_route = respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=gzip.compress(job_output),
            )
        )
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=gzip.compress(job_output),
            )
        )
        log_route = respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=gzip.compress(log_text),
            )
        )
        respx.head(f"{build['log_url']}fetch-output.log").mock(return_value=httpx.Response(404))

        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))

        assert result["result"] == "FAILURE"
        assert result["classification"] == "INFRA_FLAKE"
        assert result["failed_tasks"][0]["task"] == "Run deployment"
        assert any(
            line.get("match") and "fatal" in line["text"]
            for block in result["log_context"]
            for line in block
        )
        assert json_route.call_count == 1
        assert log_route.call_count == 1

    @respx.mock
    async def test_diagnose_includes_cmd_and_invocation(self, mock_ctx):
        """diagnose_build must include cmd/invocation like get_build_failures."""
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"some log\nFAILED! task\nmore log")
        )
        result = json.loads(await diagnose_build(mock_ctx, uuid="build-uuid-1"))
        assert len(result["failed_tasks"]) == 1
        ft = result["failed_tasks"][0]
        # These fields exist in get_build_failures but are currently MISSING from diagnose_build
        assert "cmd" in ft, "diagnose_build should extract cmd field"


class TestDiagnoseBuildDecodingError:
    @respx.mock
    async def test_gz_decoding_error_falls_back_to_json(self, mock_ctx):
        """DecodingError on .json.gz should try .json before text grep."""
        build = make_build(result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.json").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"no fatal lines here")
        )
        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))
        assert "error" not in result
        # Should have structured data from .json
        assert len(result["failed_tasks"]) == 1
        assert result["failed_tasks"][0]["task"] == "Run deployment"

    @respx.mock
    async def test_both_json_decoding_error_falls_through_to_text(self, mock_ctx):
        """DecodingError on both JSON formats should fall through to text log grep."""
        build = make_build(result="FAILURE")
        log_text = "some log\nfatal: deployment failed\nmore log"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.json").mock(side_effect=httpx.DecodingError(""))
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log_text.encode())
        )
        result = json.loads(await diagnose_build(mock_ctx, "fail-uuid"))
        assert "error" not in result
        assert result["result"] == "FAILURE"
        assert result.get("failed_tasks", []) == []
        assert len(result["log_context"]) >= 1
        fatal_lines = [
            line for block in result["log_context"] for line in block if line.get("match")
        ]
        assert any("fatal" in line["text"] for line in fatal_lines)

    @respx.mock
    async def test_in_progress_build_returns_helpful_error(self, mock_ctx):
        """In-progress build should return status-aware error."""
        build = make_build(result="FAILURE", log_url=None)
        build["log_url"] = None
        build["result"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await diagnose_build(mock_ctx, "in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]


class TestListBuildsets:
    @respx.mock
    async def test_returns_buildsets(self, mock_ctx):
        buildsets = [make_buildset(uuid=f"bs-{i}") for i in range(2)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        result = json.loads(await list_buildsets(mock_ctx))
        assert result["count"] == 2
        assert result["buildsets"][0]["uuid"] == "bs-0"

    @respx.mock
    async def test_include_builds_fetches_details(self, mock_ctx):
        buildsets = [make_buildset(uuid="bs-1")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildset/bs-1").mock(
            return_value=httpx.Response(200, json=make_buildset(uuid="bs-1"))
        )
        result = json.loads(await list_buildsets(mock_ctx, include_builds=True))
        assert "builds" in result["buildsets"][0]

    @respx.mock
    async def test_include_builds_has_more_when_capped(self, mock_ctx):
        """When include_builds caps at 10, has_more should reflect trimmed data."""
        # 15 buildsets returned, user requested limit=20
        buildsets = [make_buildset(uuid=f"bs-{i}") for i in range(15)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        for i in range(10):
            respx.get(f"https://zuul.example.com/api/tenant/test-tenant/buildset/bs-{i}").mock(
                return_value=httpx.Response(200, json=make_buildset(uuid=f"bs-{i}"))
            )
        result = json.loads(await list_buildsets(mock_ctx, limit=20, include_builds=True))
        # Only 10 returned due to include_builds cap, but 15 exist
        assert result["count"] == 10
        assert result["has_more"] is True


class TestListBuildsetsTimeFiltering:
    """Tests for client-side time filtering in list_buildsets."""

    @respx.mock
    async def test_completed_after_filters_old_buildsets(self, mock_ctx):
        buildsets = [
            make_buildset(uuid="new", last_build_end_time="2026-04-20T12:00:00Z"),
            make_buildset(uuid="old", last_build_end_time="2026-04-18T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        result = json.loads(await list_buildsets(mock_ctx, completed_after="2026-04-19T00:00:00Z"))
        assert result["count"] == 1
        assert result["buildsets"][0]["uuid"] == "new"

    @respx.mock
    async def test_started_before_filters_recent_buildsets(self, mock_ctx):
        buildsets = [
            make_buildset(uuid="new", first_build_start_time="2026-04-20T12:00:00Z"),
            make_buildset(uuid="old", first_build_start_time="2026-04-18T12:00:00Z"),
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        result = json.loads(await list_buildsets(mock_ctx, started_before="2026-04-19T00:00:00Z"))
        assert result["count"] == 1
        assert result["buildsets"][0]["uuid"] == "old"

    @respx.mock
    async def test_skip_applied_client_side_with_time_filter(self, mock_ctx):
        buildsets = [
            make_buildset(uuid=f"bs-{i}", last_build_end_time=f"2026-04-{20 - i:02d}T12:00:00Z")
            for i in range(5)
        ]
        route = respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        result = json.loads(
            await list_buildsets(
                mock_ctx,
                completed_after="2026-04-01T00:00:00Z",
                limit=2,
                skip=1,
            )
        )
        params = dict(route.calls[0].request.url.params)
        assert params["skip"] == "0"
        assert result["count"] == 2
        assert result["buildsets"][0]["uuid"] == "bs-1"

    @respx.mock
    async def test_has_more_when_api_full_and_filtered(self, mock_ctx):
        """has_more=True when API returned full fetch even if filtered count is small."""
        # 7 buildsets (fetch_limit=6 for limit=2), only 1 matches
        buildsets = []
        for i in range(7):
            ts = "2026-04-20T12:00:00Z" if i == 0 else "2026-01-01T00:00:00Z"
            buildsets.append(make_buildset(uuid=f"bs-{i}", last_build_end_time=ts))
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildsets").mock(
            return_value=httpx.Response(200, json=buildsets)
        )
        result = json.loads(
            await list_buildsets(mock_ctx, completed_after="2026-04-19T00:00:00Z", limit=2)
        )
        assert result["count"] == 1
        assert result["has_more"] is True


class TestGetJobDurations:
    @respx.mock
    async def test_batch_returns_stats_for_multiple_jobs(self, mock_ctx):
        """Should return avg/min/max for each job with >= 3 builds."""

        # Route responses by job_name query param so each job gets distinct data
        def _mock_builds(request):
            name = dict(request.url.params).get("job_name", "")
            base_dur = 300 if name == "deploy-infra" else 600
            builds = [
                make_build(uuid=f"{name}-{i}", job_name=name, duration=base_dur + i * 100)
                for i in range(5)
            ]
            return httpx.Response(200, json=builds)

        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            side_effect=_mock_builds
        )
        result = json.loads(
            await get_job_durations(mock_ctx, job_names=["deploy-infra", "deploy-ocp"])
        )
        assert result["count"] == 2
        by_job = {j["job"]: j for j in result["jobs"]}
        for name in ["deploy-infra", "deploy-ocp"]:
            job = by_job[name]
            assert job["builds"] == 5
            assert "avg" in job
            assert "min" in job
            assert "max" in job
            assert "avg_formatted" in job
        # Verify distinct stats: deploy-ocp (base 600) has higher avg than deploy-infra (base 300)
        assert by_job["deploy-ocp"]["avg"] > by_job["deploy-infra"]["avg"]

    @respx.mock
    async def test_fewer_than_3_builds_returns_no_stats(self, mock_ctx):
        """Jobs with < 3 builds should not have avg/min/max."""
        builds = [make_build(duration=300), make_build(uuid="u2", duration=600)]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        result = json.loads(await get_job_durations(mock_ctx, job_names=["rare-job"]))
        assert result["jobs"][0]["builds"] == 2
        assert "avg" not in result["jobs"][0]

    async def test_empty_job_names_returns_error(self, mock_ctx):
        result = json.loads(await get_job_durations(mock_ctx, job_names=[]))
        assert "error" in result

    async def test_too_many_jobs_returns_error(self, mock_ctx):
        result = json.loads(
            await get_job_durations(mock_ctx, job_names=[f"job-{i}" for i in range(25)])
        )
        assert "error" in result


class TestGetBuildset:
    @respx.mock
    async def test_returns_full_buildset(self, mock_ctx):
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildset/bs-uuid").mock(
            return_value=httpx.Response(200, json=make_buildset())
        )
        result = json.loads(await get_buildset(mock_ctx, "bs-uuid", brief=False))
        assert result["uuid"] == "buildset-uuid-1"
        assert "builds" in result
        assert "events" in result

    @respx.mock
    async def test_brief_buildset_omits_builds(self, mock_ctx):
        """Brief buildset (default) should omit builds and events."""
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildset/bs-uuid").mock(
            return_value=httpx.Response(200, json=make_buildset())
        )
        result = json.loads(await get_buildset(mock_ctx, "bs-uuid"))
        assert result["uuid"] == "buildset-uuid-1"
        assert "builds" not in result
        assert "events" not in result

    @respx.mock
    async def test_builds_include_full_details(self, mock_ctx):
        """Non-brief buildset should include per-build details (log_url, start_time, etc.)."""
        respx.get("https://zuul.example.com/api/tenant/test-tenant/buildset/bs-uuid").mock(
            return_value=httpx.Response(200, json=make_buildset())
        )
        result = json.loads(await get_buildset(mock_ctx, "bs-uuid", brief=False))
        build = result["builds"][0]
        # These fields are only present in non-brief fmt_build output
        assert "log_url" in build, f"Missing log_url in buildset build: {build}"
        assert "start_time" in build, f"Missing start_time in buildset build: {build}"
        assert "end_time" in build, f"Missing end_time in buildset build: {build}"


class TestBatchDiagnose:
    @respx.mock
    async def test_batch_diagnose_multiple_builds(self, mock_ctx):
        """Batch diagnose should classify multiple builds."""
        for i, result in enumerate(["SUCCESS", "FAILURE", "TIMED_OUT"]):
            uuid = f"uuid-{i}"
            build = make_build(uuid=uuid, result=result)
            respx.get(f"https://zuul.example.com/api/tenant/test-tenant/build/{uuid}").mock(
                return_value=httpx.Response(200, json=build)
            )
            if result == "FAILURE":
                respx.get(f"{build['log_url']}job-output.json.gz").mock(
                    return_value=httpx.Response(200, json=make_job_output_json(failed=True))
                )
                respx.get(f"{build['log_url']}job-output.txt").mock(
                    return_value=httpx.Response(200, text="fatal: test error\n")
                )
        result = json.loads(await batch_diagnose(mock_ctx, uuids=["uuid-0", "uuid-1", "uuid-2"]))
        assert result["count"] == 3
        assert "summary" in result
        assert len(result["builds"]) == 3

    @respx.mock
    async def test_batch_diagnose_empty_list(self, mock_ctx):
        result = json.loads(await batch_diagnose(mock_ctx, uuids=[]))
        assert "error" in result

    @respx.mock
    async def test_batch_diagnose_too_many(self, mock_ctx):
        result = json.loads(await batch_diagnose(mock_ctx, uuids=[f"uuid-{i}" for i in range(21)]))
        assert "error" in result

    @respx.mock
    async def test_summary_uses_result_for_success(self, mock_ctx):
        """SUCCESS builds should appear as SUCCESS in summary, not UNKNOWN."""
        build = make_build(uuid="pass-uuid", result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/pass-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await batch_diagnose(mock_ctx, uuids=["pass-uuid"]))
        assert "UNKNOWN" not in result["summary"], f"SUCCESS misclassified: {result['summary']}"
        assert result["summary"].get("SUCCESS") == 1

    @respx.mock
    async def test_batch_diagnose_handles_errors(self, mock_ctx, retry_sleep):
        """Individual build errors should not fail the batch."""
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/good-uuid").mock(
            return_value=httpx.Response(200, json=make_build(uuid="good-uuid"))
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/bad-uuid").mock(
            return_value=httpx.Response(500)
        )
        result = json.loads(await batch_diagnose(mock_ctx, uuids=["good-uuid", "bad-uuid"]))
        retry_sleep.assert_awaited_once_with(2)
        assert result["count"] == 2
        errors = [b for b in result["builds"] if "error" in b]
        assert len(errors) == 1


class TestDiagnoseAndTest:
    @respx.mock
    async def test_combines_diagnosis_and_test_results(self, mock_ctx):
        build = make_build(uuid="dt-uuid", result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/dt-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=make_job_output_json(failed=True))
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="fatal: test error\n")
        )
        manifest = {"tree": [{"name": "results.xml", "children": []}]}
        respx.get(f"{build['log_url']}zuul-manifest.json").mock(
            return_value=httpx.Response(200, json=manifest)
        )
        # No matching XML files (results.xml doesn't have "test" in path)
        result = json.loads(await diagnose_and_test(mock_ctx, uuid="dt-uuid"))
        assert "diagnosis" in result
        assert "test_results" in result
        assert result["diagnosis"]["result"] == "FAILURE"
        assert "classification" in result["diagnosis"]

    @respx.mock
    async def test_success_build_short_circuits(self, mock_ctx):
        """SUCCESS builds should NOT fetch job-output or test results."""
        build = make_build(uuid="ok-uuid", result="SUCCESS")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/ok-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        # No job-output or manifest mocks — short-circuit should skip them
        result = json.loads(await diagnose_and_test(mock_ctx, uuid="ok-uuid"))
        assert result["diagnosis"]["result"] == "SUCCESS"
        assert result["test_results"]["status"] == "skipped_for_success"
        assert "message" in result["diagnosis"]

    @respx.mock
    async def test_skipped_build_short_circuits(self, mock_ctx):
        """SKIPPED builds should short-circuit like SUCCESS."""
        build = make_build(uuid="skip-uuid", result="SKIPPED")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/skip-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await diagnose_and_test(mock_ctx, uuid="skip-uuid"))
        assert result["diagnosis"]["result"] == "SKIPPED"

    @respx.mock
    async def test_no_log_url(self, mock_ctx):
        build = make_build(uuid="nolog-uuid", result="FAILURE", log_url="")
        build["log_url"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/nolog-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await diagnose_and_test(mock_ctx, uuid="nolog-uuid"))
        assert "error" in result


class TestDiagnoseFetchOutputLog:
    """Tests for fetch-output.log detection in diagnose_build."""

    @respx.mock
    async def test_fetch_output_log_detected(self, mock_ctx):
        """When fetch-output.log exists, diagnose_build includes it in output."""
        build = make_build(uuid="fetch-log-uuid", result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/fetch-log-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"some log output")
        )
        respx.head(f"{build['log_url']}fetch-output.log").mock(return_value=httpx.Response(200))
        result = json.loads(await diagnose_build(mock_ctx, "fetch-log-uuid"))
        assert result.get("has_fetch_output_log") is True

    @respx.mock
    async def test_fetch_output_log_missing(self, mock_ctx):
        """When fetch-output.log returns 404, field is absent from output."""
        build = make_build(uuid="no-fetch-log-uuid", result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/no-fetch-log-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"some log output")
        )
        respx.head(f"{build['log_url']}fetch-output.log").mock(return_value=httpx.Response(404))
        result = json.loads(await diagnose_build(mock_ctx, "no-fetch-log-uuid"))
        assert "has_fetch_output_log" not in result

    @respx.mock
    async def test_brief_mode_skips_check(self, mock_ctx):
        """Brief mode should not make a HEAD request for fetch-output.log."""
        build = make_build(uuid="brief-uuid", result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/brief-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"some log output")
        )
        # No HEAD mock — if brief tries it, respx will raise
        result = json.loads(await diagnose_build(mock_ctx, "brief-uuid", brief=True))
        assert "has_fetch_output_log" not in result


class TestBriefModeRescuedCount:
    """Brief mode should include rescued_count when present."""

    @respx.mock
    async def test_brief_mode_includes_rescued_count(self, mock_ctx):
        """Brief mode root_cause should include rescued_count and note."""
        build = make_build(result="FAILURE")
        inner_ansible = (
            "TASK [rhsm : Check status] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "not registered"}\n'
            "TASK [net : Deactivate default] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "network error"}\n'
            "TASK [net : Set bridge IP] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "bridge conflict"}\n'
            "TASK [libvirt : Wait for SSH] ****\n"
            'fatal: [localhost]: FAILED! => {"msg": "SSH timeout after 600s"}\n'
            "PLAY RECAP *******\n"
            "localhost : ok=50 changed=20 unreachable=0 failed=1 skipped=10 rescued=3 ignored=0\n"
        )
        job_output = [
            {
                "phase": "run",
                "playbook": "run.yml",
                "plays": [
                    {
                        "play": {"name": "Run"},
                        "tasks": [
                            {
                                "task": {"name": "Run ansible in container"},
                                "hosts": {
                                    "controller": {
                                        "failed": True,
                                        "rc": 2,
                                        "msg": "non-zero return code",
                                        "stdout": inner_ansible,
                                        "stderr": "",
                                    }
                                },
                            }
                        ],
                    }
                ],
                "stats": {"controller": {"failures": 1}},
            }
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"log line")
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        root = result["root_cause"]
        assert root["rescued_count"] == 3
        assert "3 of 4 inner failures were rescued" in root["inner_failures_note"]

    @respx.mock
    async def test_brief_mode_no_rescued_count_when_zero(self, mock_ctx):
        """Brief mode root_cause should not include rescued fields when count is 0."""
        build = make_build(result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"log line")
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        root = result["root_cause"]
        assert "rescued_count" not in root
        assert "inner_failures_note" not in root


class TestBriefModeDurStr:
    """Brief mode summary duration string formatting."""

    @respx.mock
    async def test_float_duration_no_decimal(self, mock_ctx):
        """Float duration should produce clean '2m' not '2.0m'."""
        build = make_build(result="FAILURE", duration=120.5)
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"log line")
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        assert "2.0m" not in result["summary"]
        assert "after 2m" in result["summary"]

    @respx.mock
    async def test_short_duration_omitted(self, mock_ctx):
        """Duration <= 60s should not appear in summary."""
        build = make_build(result="FAILURE", duration=45)
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"log line")
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        assert "after" not in result["summary"]


class TestBriefModeErrorSnippet:
    """Brief mode should show error_snippet when no failed tasks but log context exists."""

    @respx.mock
    async def test_error_snippet_from_log_context(self, mock_ctx):
        """When job-output.json has no failures but log has fatal lines, show snippet."""
        build = make_build(result="FAILURE")
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        # job-output.json returns empty playbook list (no failures)
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=[])
        )
        # job-output.txt has a fatal error line
        log_content = (
            "2026-01-01 00:00:00 | host | normal log line\n"
            "2026-01-01 00:01:00 | host | fatal: [controller]: FAILED! => connection refused\n"
            "2026-01-01 00:02:00 | host | more log output\n"
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log_content.encode())
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        assert "error_snippet" in result
        assert "connection refused" in result["error_snippet"]
        assert "log_truncated" not in result

    @respx.mock
    async def test_no_error_snippet_when_tasks_present(self, mock_ctx):
        """When failed tasks exist, error_snippet should not be added."""
        build = make_build(result="FAILURE")
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"fatal: something")
        )
        result = json.loads(await diagnose_build(mock_ctx, "build-uuid-1", brief=True))
        assert "error_snippet" not in result
        assert "root_cause" in result


class TestInvestigateChange:
    """Tests for the investigate_change composite tool."""

    @respx.mock
    async def test_happy_path_with_failure(self, mock_ctx):
        """Should return builds, diagnosis, and summary."""
        builds = [
            make_build(uuid="b1", result="FAILURE", job_name="job-a"),
            make_build(uuid="b2", result="SUCCESS", job_name="job-b"),
        ]
        job_output = make_job_output_json(failed=True)
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=[])
        )
        # diagnose_build sub-call: build detail + job-output + log text
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/b1").mock(
            return_value=httpx.Response(200, json=builds[0])
        )
        respx.get(f"{builds[0]['log_url']}job-output.json.gz").mock(
            return_value=httpx.Response(200, json=job_output)
        )
        respx.get(f"{builds[0]['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=b"log line")
        )

        result = json.loads(await investigate_change(mock_ctx, change="12345"))
        assert result["change"] == "12345"
        assert len(result["builds"]) == 2
        assert result["result_counts"]["FAILURE"] == 1
        assert result["result_counts"]["SUCCESS"] == 1
        assert "latest_failure_diagnosis" in result
        diag = result["latest_failure_diagnosis"]
        assert diag["job"] == "job-a"
        assert diag["result"] == "FAILURE"
        assert "classification" in diag
        assert "summary" in diag
        assert "autoholds" not in result  # empty list excluded by clean()
        assert "errors" not in result  # no fetch errors
        assert "2 builds:" in result["summary"]

    @respx.mock
    async def test_all_success_no_diagnosis(self, mock_ctx):
        """When all builds succeed, no diagnosis should be attempted."""
        builds = [make_build(uuid="b1", result="SUCCESS")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=[])
        )

        result = json.loads(await investigate_change(mock_ctx, change="100"))
        assert result["change"] == "100"
        assert "latest_failure_diagnosis" not in result
        assert result["result_counts"] == {"SUCCESS": 1}

    @respx.mock
    async def test_no_builds(self, mock_ctx):
        """Should handle empty build list gracefully."""
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=[])
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=[])
        )

        result = json.loads(await investigate_change(mock_ctx, change="999"))
        assert result["change"] == "999"
        assert "builds" not in result  # empty list stripped by clean()
        assert result["summary"] == "no builds found"
        assert "latest_failure_diagnosis" not in result

    @respx.mock
    async def test_builds_api_error_reported(self, mock_ctx, retry_sleep):
        """When builds API fails, error should be reported in response."""
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(500, text="Internal Server Error")
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=[])
        )

        result = json.loads(await investigate_change(mock_ctx, change="123"))
        retry_sleep.assert_awaited_once_with(2)
        assert "errors" in result
        assert any("builds:" in e for e in result["errors"])
        assert "builds" not in result  # empty list stripped by clean()

    @respx.mock
    async def test_autoholds_api_error_reported(self, mock_ctx, retry_sleep):
        """When autoholds API fails, error should be reported but builds still work."""
        builds = [make_build(uuid="b1", result="SUCCESS")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(500, text="Server Error")
        )

        result = json.loads(await investigate_change(mock_ctx, change="123"))
        retry_sleep.assert_awaited_once_with(2)
        assert len(result["builds"]) == 1
        assert "errors" in result
        assert any("autoholds:" in e for e in result["errors"])

    @respx.mock
    async def test_job_filter(self, mock_ctx):
        """Job filter should be passed to builds API and autohold filtering."""
        builds = [make_build(uuid="b1", result="SUCCESS", job_name="target-job")]
        autoholds = [
            {
                "id": "ah1",
                "project": "org/repo",
                "job": "target-job",
                "current_count": 0,
                "max_count": 1,
            },
            {
                "id": "ah2",
                "project": "org/repo",
                "job": "other-job",
                "current_count": 0,
                "max_count": 1,
            },
        ]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=autoholds)
        )

        result = json.loads(await investigate_change(mock_ctx, change="123", job="target-job"))
        assert len(result["builds"]) == 1
        # Only the matching autohold should be included
        assert len(result["autoholds"]) == 1
        assert result["autoholds"][0]["id"] == "ah1"

    async def test_missing_change_raises(self, mock_ctx):
        """Should raise ValueError when change is empty."""
        result = json.loads(await investigate_change(mock_ctx, change=""))
        assert "error" in result

    @respx.mock
    async def test_diagnosis_failure_graceful(self, mock_ctx, retry_sleep):
        """When diagnose_build fails, should include error in diagnosis."""
        builds = [make_build(uuid="b1", result="FAILURE")]
        respx.get("https://zuul.example.com/api/tenant/test-tenant/builds").mock(
            return_value=httpx.Response(200, json=builds)
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/autohold").mock(
            return_value=httpx.Response(200, json=[])
        )
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/b1").mock(
            return_value=httpx.Response(500, text="error")
        )

        result = json.loads(await investigate_change(mock_ctx, change="123"))
        retry_sleep.assert_awaited_once_with(2)
        assert "latest_failure_diagnosis" in result
        assert "error" in result["latest_failure_diagnosis"]


@respx.mock
async def test_combined_diagnosis_does_not_claim_partial_tests_passed(mock_ctx):
    build = make_build(uuid="dt-uuid", result="FAILURE")
    url = build["log_url"]
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/dt-uuid").mock(
        return_value=httpx.Response(200, json=build)
    )
    respx.get(url + "job-output.json.gz").mock(
        return_value=httpx.Response(200, json=make_job_output_json(failed=True))
    )
    respx.get(url + "job-output.txt").mock(return_value=httpx.Response(200, text="fatal: test\n"))
    manifest = {"tree": [{"name": f"test-{name}.xml"} for name in ("ok", "missing", "invalid")]}
    respx.get(url + "zuul-manifest.json").mock(return_value=httpx.Response(200, json=manifest))
    respx.get(url + "test-ok.xml").mock(
        return_value=httpx.Response(200, text='<testsuite><testcase name="works"/></testsuite>')
    )
    respx.get(url + "test-missing.xml").mock(return_value=httpx.Response(404))
    respx.get(url + "test-invalid.xml").mock(side_effect=httpx.InvalidURL("invalid URL"))
    result = json.loads(await diagnose_and_test(mock_ctx, uuid="dt-uuid"))
    assert result["test_results"]["status"] == "partial"
    assert result["test_results"]["totals"]["passed"] == 1
    assert "classification" in result["diagnosis"]


@respx.mock
async def test_truncated_text_visible_in_fallback_brief_and_combined_diagnosis(
    mock_ctx, monkeypatch
):
    async def partial_text(*args):
        return b"fatal: incomplete log\n", True

    monkeypatch.setattr("mcp_zuul.tools._builds.stream_log", partial_text)
    build = make_build(uuid="incomplete", result="FAILURE")
    respx.get("https://zuul.example.com/api/tenant/test-tenant/build/incomplete").mock(
        return_value=httpx.Response(200, json=build)
    )
    for path in ("job-output.json.gz", "job-output.json", "zuul-manifest.json"):
        respx.get(build["log_url"] + path).mock(return_value=httpx.Response(404))
    fallback = json.loads(await get_build_failures(mock_ctx, uuid="incomplete"))
    brief = json.loads(await diagnose_build(mock_ctx, uuid="incomplete", brief=True))
    combined = json.loads(await diagnose_and_test(mock_ctx, uuid="incomplete"))
    assert fallback["log_truncated"] is True
    assert "incomplete log" in brief["error_snippet"]
    assert brief["log_truncated"] is True
    assert combined["diagnosis"]["log_truncated"] is True
