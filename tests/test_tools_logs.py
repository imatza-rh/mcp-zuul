"""Integration tests for log tools (get_build_log, browse_build_logs)."""

import gzip
import json

import httpx
import respx

from mcp_zuul.tools import browse_build_logs, get_build_log, tail_build_log
from mcp_zuul.tools._common import _decompress_gzip
from tests.conftest import make_build

_SAMPLE_LOG = "\n".join([f"line {i}: content for line {i}" for i in range(1, 201)])
_SAMPLE_LOG_WITH_ERRORS = "\n".join(
    [
        "2025-01-01 task ok",
        "2025-01-01 FAILED! => some error",
        "2025-01-01 ok=5 changed=2 failed=0",
        "2025-01-01 fatal: connection refused",
        "2025-01-01 task completed",
        "2025-01-01 Traceback (most recent call last):",
        "2025-01-01 ok=3 changed=1 failed=1",
    ]
)


class TestGetBuildLog:
    @respx.mock
    async def test_summary_mode(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=_SAMPLE_LOG_WITH_ERRORS)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert result["total_lines"] == 7
        assert result["job"] == "test-job"
        # Should find FAILED!, fatal:, Traceback, failed=1 as errors
        error_texts = [e["text"] for e in result["error_lines"]]
        assert any("FAILED!" in t for t in error_texts)
        assert any("fatal:" in t for t in error_texts)
        assert any("Traceback" in t for t in error_texts)
        # failed=0 should be filtered by noise pattern
        assert not any("failed=0" in t for t in error_texts)

    @respx.mock
    async def test_line_range_mode(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=_SAMPLE_LOG)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", start_line=10, end_line=15)
        )
        assert result["count"] == 6
        assert result["start_line"] == 10
        assert result["end_line"] == 15
        assert result["lines"][0]["n"] == 10

    @respx.mock
    async def test_grep_mode(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=_SAMPLE_LOG)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="line 5[0-9]:"))
        assert result["grep"] == "line 5[0-9]:"
        assert result["matched"] == 10  # lines 50-59

    @respx.mock
    async def test_grep_with_context(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        log_text = "\n".join(["before", "ERROR here", "after"])
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="ERROR", context=1))
        assert "blocks" in result
        assert len(result["blocks"]) == 1
        # Block should contain before, ERROR, after
        block = result["blocks"][0]
        assert len(block) == 3
        assert block[1]["match"] is True
        # Verify context lines have correct text content
        assert "before" in block[0]["text"]
        assert "ERROR" in block[1]["text"]
        assert "after" in block[2]["text"]
        # Non-match lines should be marked as not matching
        assert block[0]["match"] is False
        assert block[2]["match"] is False

    @respx.mock
    async def test_grep_invalid_regex(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="some log content")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="[invalid"))
        assert "error" in result
        assert "regex" in result["error"].lower()

    @respx.mock
    async def test_custom_log_name(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        custom_url = f"{build['log_url']}logs/controller/custom.log"
        respx.get(custom_url).mock(return_value=httpx.Response(200, text="custom log content"))
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", log_name="logs/controller/custom.log")
        )
        assert result["total_lines"] == 1

    @respx.mock
    async def test_path_traversal_rejected(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", log_name="../../etc/passwd")
        )
        assert "error" in result

    @respx.mock
    async def test_no_log_url_in_progress(self, mock_ctx):
        """In-progress build should return status-aware error."""
        build = make_build(log_url=None)
        build["log_url"] = None
        build["result"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await get_build_log(mock_ctx, "in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]

    @respx.mock
    async def test_404_log_file(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        # .gz fallback also 404
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(return_value=httpx.Response(404))
        # Directory listing for available files hint
        respx.get(build["log_url"]).mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" in result
        assert "not found" in result["error"].lower()

    @respx.mock
    async def test_full_mode_pagination(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=_SAMPLE_LOG)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", mode="full", lines=50))
        assert result["offset"] == 50
        assert result["count"] == 150  # 200 lines - offset 50 = 150, capped at MAX_LOG_LINES=200

    @respx.mock
    async def test_start_line_beyond_total(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="only one line")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", start_line=999))
        assert "error" in result

    @respx.mock
    async def test_ansi_stripped(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="\x1b[31mERROR\x1b[0m happened")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        # Verify ANSI codes are stripped from actual line text (not just JSON encoding)
        for line_obj in result.get("error_lines", []):
            assert "\x1b" not in line_obj["text"]
        for line_text in result.get("tail", []):
            assert "\x1b" not in line_text
        # Verify content is preserved after stripping
        assert any("ERROR" in t for t in result.get("tail", []))

    @respx.mock
    async def test_grep_context_deduplication(self, mock_ctx):
        """Adjacent matches should produce merged context blocks, not duplicates."""
        # Two matches on consecutive lines — their context blocks overlap
        log = "\n".join(
            [
                "line 1",
                "line 2",
                "line 3 ERROR first",
                "line 4 ERROR second",
                "line 5",
                "line 6",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log.encode())
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="ERROR", context=2))
        assert result["matched"] == 2
        # Should be 1 merged block instead of 2 overlapping blocks
        assert len(result["blocks"]) == 1
        # The merged block should contain all lines from 1 to 6
        block_lines = [entry["n"] for entry in result["blocks"][0]]
        assert 1 in block_lines
        assert 6 in block_lines

    @respx.mock
    async def test_grep_context_non_overlapping(self, mock_ctx):
        """Distant matches should produce separate context blocks."""
        log = "\n".join([f"line {i}" for i in range(1, 21)])
        log = log.replace("line 3", "line 3 ERROR").replace("line 18", "line 18 ERROR")
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=log.encode())
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="ERROR", context=2))
        assert result["matched"] == 2
        # Should be 2 separate blocks (lines 1-5 and 16-20)
        assert len(result["blocks"]) == 2


class TestGrepAutoFix:
    """Auto-correction of shell grep syntax (\\| -> |) should be visible."""

    @respx.mock
    async def test_shell_pipe_auto_corrected_with_note(self, mock_ctx):
        r"""grep='error\|fatal' should be auto-corrected to 'error|fatal' with a note."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="error happened\nfatal crash\nok line")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep=r"error\|fatal"))
        # Pattern should be corrected to alternation
        assert result["grep"] == "error|fatal"
        assert result["matched"] == 2
        # Note should explain the auto-correction
        assert "grep_note" in result
        assert "auto-corrected" in result["grep_note"]

    @respx.mock
    async def test_mixed_pipes_not_corrected(self, mock_ctx):
        r"""grep='a|b\|c' (mix of escaped and unescaped) should NOT be corrected."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="some log content")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep=r"a|b\|c"))
        # Should NOT have a grep_note — no correction applied
        assert "grep_note" not in result

    @respx.mock
    async def test_plain_pipe_no_correction(self, mock_ctx):
        """grep='error|fatal' (already correct) should NOT be corrected."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="error happened\nok")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="error|fatal"))
        assert "grep_note" not in result

    @respx.mock
    async def test_auto_corrected_with_context_blocks(self, mock_ctx):
        r"""Auto-correction note should appear in context-block responses too."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="before\nerror here\nafter")
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", grep=r"error\|fatal", context=1)
        )
        assert "grep_note" in result
        assert "blocks" in result


class TestNegativeInputClamping:
    """Negative integer parameters should be clamped, not silently wrong."""

    @respx.mock
    async def test_summary_negative_lines_returns_content(self, mock_ctx):
        """Negative lines in summary mode should be clamped to 1, not empty."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="line 1\nline 2\nline 3")
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", mode="summary", lines=-1000)
        )
        assert "error" not in result
        # Should have at least 1 tail line, not 0
        assert len(result["tail"]) >= 1

    @respx.mock
    async def test_full_mode_negative_lines_returns_from_start(self, mock_ctx):
        """Negative lines in full mode should be clamped to offset 0."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="line 1\nline 2\nline 3")
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", mode="full", lines=-1000))
        assert "error" not in result
        assert result["offset"] == 0
        assert result["count"] == 3


class TestBrowseBuildLogs:
    @respx.mock
    async def test_no_log_url_in_progress(self, mock_ctx):
        """In-progress build should return status-aware error."""
        build = make_build(log_url=None)
        build["log_url"] = None
        build["result"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await browse_build_logs(mock_ctx, "in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]

    @respx.mock
    async def test_directory_listing(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        html = (
            '<html><body><a href="logs/">logs/</a><a href="zuul-info/">zuul-info/</a></body></html>'
        )
        respx.get(f"{build['log_url']}").mock(
            return_value=httpx.Response(200, text=html, headers={"content-type": "text/html"})
        )
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1"))
        assert "logs/" in result["entries"]
        assert "zuul-info/" in result["entries"]

    @respx.mock
    async def test_file_content(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}zuul-info/inventory.yaml").mock(
            return_value=httpx.Response(
                200,
                text="hosts:\n  controller:\n    ip: 10.0.0.1\n",
                headers={"content-type": "text/plain"},
            )
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="zuul-info/inventory.yaml")
        )
        assert "hosts:" in result["content"]
        assert result["truncated"] is False

    @respx.mock
    async def test_gz_file_decompressed(self, mock_ctx):
        """Fetching a .gz file should decompress and return text content."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        original = "hosts:\n  controller:\n    ip: 10.0.0.1\n"
        gz_content = gzip.compress(original.encode())
        respx.get(f"{build['log_url']}zuul-info/inventory.yaml.gz").mock(
            return_value=httpx.Response(
                200,
                content=gz_content,
                headers={"content-type": "application/gzip"},
            )
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="zuul-info/inventory.yaml.gz")
        )
        assert "hosts:" in result["content"]
        assert result["truncated"] is False

    @respx.mock
    async def test_path_traversal_rejected(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="../../etc/passwd")
        )
        assert "error" in result

    @respx.mock
    async def test_404(self, mock_ctx):
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}nonexistent/").mock(return_value=httpx.Response(404))
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1", path="nonexistent/"))
        assert "error" in result

    @respx.mock
    async def test_accepts_url(self, mock_ctx):
        build = make_build(uuid="browse-uuid")
        respx.get("https://zuul.example.com/api/tenant/my-tenant/build/browse-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        html = '<html><body><a href="logs/">logs/</a></body></html>'
        respx.get(f"{build['log_url']}").mock(
            return_value=httpx.Response(200, text=html, headers={"content-type": "text/html"})
        )
        result = json.loads(
            await browse_build_logs(
                mock_ctx,
                url="https://zuul.example.com/t/my-tenant/build/browse-uuid",
            )
        )
        assert "logs/" in result["entries"]

    @respx.mock
    async def test_max_lines_limits_output(self, mock_ctx):
        """max_lines should return only the first N lines with total_lines count."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        content = "\n".join(f"line {i}" for i in range(100))
        respx.get(f"{build['log_url']}zuul-info/inventory.yaml").mock(
            return_value=httpx.Response(200, text=content, headers={"content-type": "text/plain"})
        )
        result = json.loads(
            await browse_build_logs(
                mock_ctx, "build-uuid-1", path="zuul-info/inventory.yaml", max_lines=10
            )
        )
        assert result["total_lines"] == 100
        assert result["lines_returned"] == 10
        assert result["has_more"] is True
        lines = result["content"].splitlines()
        assert len(lines) == 10
        assert lines[0] == "line 0"
        assert lines[9] == "line 9"

    @respx.mock
    async def test_max_lines_zero_returns_full(self, mock_ctx):
        """max_lines=0 (default) should return full content like before."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        content = "\n".join(f"line {i}" for i in range(20))
        respx.get(f"{build['log_url']}zuul-info/inventory.yaml").mock(
            return_value=httpx.Response(200, text=content, headers={"content-type": "text/plain"})
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="zuul-info/inventory.yaml")
        )
        # No max_lines → full content, no total_lines/has_more
        assert "line 19" in result["content"]
        assert "has_more" not in result

    @respx.mock
    async def test_max_lines_exceeds_total(self, mock_ctx):
        """max_lines > total lines should return all lines without has_more."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        content = "line 0\nline 1\nline 2"
        respx.get(f"{build['log_url']}zuul-info/inventory.yaml").mock(
            return_value=httpx.Response(200, text=content, headers={"content-type": "text/plain"})
        )
        result = json.loads(
            await browse_build_logs(
                mock_ctx, "build-uuid-1", path="zuul-info/inventory.yaml", max_lines=100
            )
        )
        assert result["total_lines"] == 3
        assert result["lines_returned"] == 3
        assert result["has_more"] is False
        assert "line 2" in result["content"]

    @respx.mock
    async def test_directory_listing_path_without_trailing_slash(self, mock_ctx):
        """Path without trailing / that returns HTML should be detected as directory listing.

        Log servers redirect 'logs' -> 'logs/', httpx follows the redirect,
        but the path variable still holds the user's original input. The tool
        should detect the HTML directory listing regardless of trailing slash.
        """
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        html = '<html><body><a href="controller/">controller/</a><a href="zuul-info/">zuul-info/</a></body></html>'
        respx.get(f"{build['log_url']}logs").mock(
            return_value=httpx.Response(200, text=html, headers={"content-type": "text/html"})
        )
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1", path="logs"))
        assert "entries" in result, f"Expected directory listing, got: {result}"
        assert "controller/" in result["entries"]
        assert "zuul-info/" in result["entries"]

    @respx.mock
    async def test_html_file_with_extension_treated_as_file(self, mock_ctx):
        """An actual HTML file (with .html extension) should be returned as file content."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        html_content = "<html><body><h1>Coverage Report</h1></body></html>"
        respx.get(f"{build['log_url']}htmlcov/index.html").mock(
            return_value=httpx.Response(
                200, text=html_content, headers={"content-type": "text/html"}
            )
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="htmlcov/index.html")
        )
        assert "content" in result, f"Expected file content, got: {result}"
        assert "Coverage Report" in result["content"]


class TestBrowseBuildLogs404Guidance:
    """browse_build_logs should provide helpful guidance when logs/ returns 404."""

    @respx.mock
    async def test_logs_404_provides_guidance(self, mock_ctx):
        """404 on logs/ should suggest diagnose_build and get_build_log."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}logs/").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}fetch-output.log").mock(return_value=httpx.Response(404))
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1", path="logs/"))
        assert "error" in result
        assert "diagnose_build" in result["error"]
        assert "get_build_log" in result["error"]

    @respx.mock
    async def test_logs_404_mentions_fetch_output_log(self, mock_ctx):
        """404 on logs/ should mention fetch-output.log if it exists."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}logs/").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}fetch-output.log").mock(
            return_value=httpx.Response(200, content=b"post-run output")
        )
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1", path="logs/"))
        assert "error" in result
        assert "fetch-output.log" in result["error"]

    @respx.mock
    async def test_root_404_provides_guidance(self, mock_ctx):
        """404 on root (no path) should also provide guidance."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}fetch-output.log").mock(return_value=httpx.Response(404))
        result = json.loads(await browse_build_logs(mock_ctx, "build-uuid-1", path=""))
        assert "error" in result
        assert "diagnose_build" in result["error"]

    @respx.mock
    async def test_nonlog_path_404_no_guidance(self, mock_ctx):
        """404 on non-logs path should return simple error (no guidance)."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}some-other-path/").mock(return_value=httpx.Response(404))
        result = json.loads(
            await browse_build_logs(mock_ctx, "build-uuid-1", path="some-other-path/")
        )
        assert "error" in result
        assert "diagnose_build" not in result["error"]


class TestGetBuildLogUrl:
    @respx.mock
    async def test_accepts_url(self, mock_ctx):
        build = make_build(uuid="log-uuid")
        respx.get("https://zuul.example.com/api/tenant/my-tenant/build/log-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="line 1\nFAILED! error\nline 3\n")
        )
        result = json.loads(
            await get_build_log(
                mock_ctx,
                url="https://zuul.example.com/t/my-tenant/build/log-uuid",
            )
        )
        assert result["total_lines"] == 3
        assert len(result["error_lines"]) >= 1


class TestTailBuildLog:
    async def test_partial_tail_warns_without_assuming_size_limit(self, mock_ctx, monkeypatch):
        async def partial_text(*args):
            return b"partial log\n", True

        monkeypatch.setattr("mcp_zuul.tools._logs._stream_log_with_fallback", partial_text)
        result = json.loads(await tail_build_log(mock_ctx, direct_log_url=make_build()["log_url"]))
        assert result["truncated"] is True
        assert "actual end" in result["warning"]
        assert "10 MB" not in result["warning"]

    @respx.mock
    async def test_returns_last_n_lines(self, mock_ctx):
        build = make_build()
        log_text = "\n".join([f"line {i}" for i in range(1, 101)])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=10))
        assert result["total_lines"] == 100
        assert result["count"] == 10
        assert result["tail_from"] == 91
        assert "line 100" in result["lines"][-1]
        assert result["job"] == "test-job"

    @respx.mock
    async def test_lines_clamped_to_500(self, mock_ctx):
        build = make_build()
        log_text = "\n".join([f"line {i}" for i in range(1, 11)])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        # Request more lines than available — should return all
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=1000))
        assert result["count"] == 10
        assert result["tail_from"] == 1

    @respx.mock
    async def test_accepts_url(self, mock_ctx):
        build = make_build(uuid="tail-uuid")
        respx.get("https://zuul.example.com/api/tenant/my-tenant/build/tail-uuid").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text="last line\n")
        )
        result = json.loads(
            await tail_build_log(
                mock_ctx,
                url="https://zuul.example.com/t/my-tenant/build/tail-uuid",
            )
        )
        assert result["count"] == 1

    @respx.mock
    async def test_skip_postrun_finds_run_end_marker(self, mock_ctx):
        """With skip_postrun=True, tail should end at the RUN END marker."""
        build = make_build()
        # Simulate a log with run phase, RUN END marker, and post-run lines
        run_lines = [f"run line {i}" for i in range(1, 51)]
        marker = "2025-01-01 | RUN END RESULT_NORMAL"
        postrun_lines = [f"post-run collecting {i}" for i in range(1, 31)]
        log_text = "\n".join([*run_lines, marker, *postrun_lines])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=10))
        assert result["total_lines"] == 81  # 50 run + 1 marker + 30 postrun
        assert result["skipped_postrun"] is True
        assert result["postrun_lines"] == 30
        # Last line should be the RUN END marker, not postrun content
        assert "RUN END" in result["lines"][-1]
        # Should NOT contain postrun lines
        assert not any("post-run collecting" in line for line in result["lines"])

    @respx.mock
    async def test_skip_postrun_no_marker(self, mock_ctx):
        """Without a RUN END marker, skip_postrun should fall back to raw tail."""
        build = make_build()
        log_text = "\n".join([f"line {i}" for i in range(1, 101)])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=10))
        assert result["count"] == 10
        assert "skipped_postrun" not in result
        assert "line 100" in result["lines"][-1]

    @respx.mock
    async def test_skip_postrun_false_shows_raw_tail(self, mock_ctx):
        """With skip_postrun=False, should show the actual last lines including postrun."""
        build = make_build()
        run_lines = [f"run line {i}" for i in range(1, 51)]
        marker = "2025-01-01 | RUN END RESULT_NORMAL"
        postrun_lines = [f"post-run collecting {i}" for i in range(1, 31)]
        log_text = "\n".join([*run_lines, marker, *postrun_lines])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(
            await tail_build_log(
                mock_ctx,
                uuid="build-uuid-1",
                lines=10,
                skip_postrun=False,
            )
        )
        assert result["count"] == 10
        assert "skipped_postrun" not in result
        # Should contain postrun lines (raw tail from end)
        assert any("post-run collecting" in line for line in result["lines"])

    @respx.mock
    async def test_skip_postrun_only_applies_to_job_output_txt(self, mock_ctx):
        """skip_postrun should not apply to custom log files."""
        build = make_build()
        run_lines = [f"run line {i}" for i in range(1, 51)]
        marker = "2025-01-01 | RUN END RESULT_NORMAL"
        postrun_lines = [f"post-run collecting {i}" for i in range(1, 31)]
        log_text = "\n".join([*run_lines, marker, *postrun_lines])
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}logs/custom.log").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        result = json.loads(
            await tail_build_log(
                mock_ctx,
                uuid="build-uuid-1",
                lines=10,
                log_name="logs/custom.log",
            )
        )
        assert "skipped_postrun" not in result
        # Should show raw tail — postrun lines at the end
        assert any("post-run collecting" in line for line in result["lines"])

    @respx.mock
    async def test_skip_postrun_short_log_shows_everything(self, mock_ctx):
        """When total lines <= requested lines, skip_postrun is bypassed."""
        build = make_build()
        log_text = "run line\n2025-01-01 | RUN END RESULT_NORMAL\npost-run line"
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=log_text)
        )
        # Request 50 lines but log only has 3 — should show all
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=50))
        assert result["count"] == 3
        assert "skipped_postrun" not in result

    @respx.mock
    async def test_no_log_url_in_progress(self, mock_ctx):
        """In-progress build with no log_url should return status-aware error."""
        build = make_build(log_url=None)
        build["log_url"] = None
        build["result"] = None
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/in-prog").mock(
            return_value=httpx.Response(200, json=build)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="in-prog"))
        assert "error" in result
        assert "in progress" in result["error"]


class TestCorruptedGzipRetry:
    """Tests for corrupted gzip retry (stream_log retries with Accept-Encoding: identity)."""

    @respx.mock
    async def test_tail_retries_on_corrupted_gzip(self, mock_ctx):
        """tail_build_log should retry with identity encoding on DecodingError."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        # First call raises DecodingError, second call succeeds
        call_count = 0

        def _mock_handler(request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.DecodingError("Error -3 while decompressing data")
            return httpx.Response(200, text="line 1\nline 2\nline 3")

        respx.get(f"{build['log_url']}job-output.txt").mock(side_effect=_mock_handler)
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=10))
        assert "error" not in result
        assert result["count"] == 3
        assert call_count == 2  # first call failed, second succeeded

    @respx.mock
    async def test_get_build_log_retries_on_corrupted_gzip(self, mock_ctx):
        """get_build_log should also retry via stream_log."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        call_count = 0

        def _mock_handler(request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.DecodingError("corrupted")
            return httpx.Response(200, text="ok\nFAILED! error\nmore")

        respx.get(f"{build['log_url']}job-output.txt").mock(side_effect=_mock_handler)
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" not in result
        assert result["total_lines"] == 3

    @respx.mock
    async def test_persistent_corruption_still_returns_error(self, mock_ctx):
        """If retry also fails, the error should propagate to the user."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            side_effect=httpx.DecodingError("persistent corruption")
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1"))
        assert "error" in result
        assert "decompression failed" in result["error"]


# ---------------------------------------------------------------------------
# _decompress_gzip unit tests
# ---------------------------------------------------------------------------


class TestDecompressGzip:
    def test_non_gzip_unchanged(self):
        data = b"plain text content"
        result, truncated = _decompress_gzip(data)
        assert result == data
        assert truncated is False

    def test_valid_gzip_decompressed(self):
        original = b"hello world\nline 2\nFAILED! error\n"
        compressed = gzip.compress(original)
        result, truncated = _decompress_gzip(compressed)
        assert result == original
        assert truncated is False

    def test_large_gzip_truncated(self):
        original = b"x" * (20 * 1024 * 1024)  # 20 MB
        compressed = gzip.compress(original)
        result, truncated = _decompress_gzip(compressed, max_bytes=1024)
        assert len(result) == 1024
        assert truncated is True

    def test_corrupted_gzip_raises_value_error(self):
        import pytest

        # Gzip magic bytes followed by garbage
        data = b"\x1f\x8b" + b"\x00" * 100
        with pytest.raises(ValueError, match="Failed to decompress"):
            _decompress_gzip(data)

    def test_empty_data_unchanged(self):
        result, truncated = _decompress_gzip(b"")
        assert result == b""
        assert truncated is False

    def test_single_byte_unchanged(self):
        result, truncated = _decompress_gzip(b"\x1f")
        assert result == b"\x1f"
        assert truncated is False


# ---------------------------------------------------------------------------
# Gzip log decompression integration tests (F1)
# ---------------------------------------------------------------------------


class TestGzipLogDecompression:
    """get_build_log and tail_build_log should decompress .gz log files."""

    @respx.mock
    async def test_get_build_log_reads_gz_file(self, mock_ctx):
        """get_build_log with log_name=*.gz should decompress and work."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        log_text = "line 1\nFAILED! some error\nline 3\n"
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", log_name="job-output.txt.gz")
        )
        assert "error" not in result
        assert result["total_lines"] == 3
        assert any("FAILED!" in e["text"] for e in result["error_lines"])

    @respx.mock
    async def test_get_build_log_grep_on_gz_file(self, mock_ctx):
        """grep should work on decompressed .gz content."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        log_text = "ok line\nERROR timeout reached\nok line\n"
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(
            await get_build_log(
                mock_ctx, "build-uuid-1", log_name="job-output.txt.gz", grep="timeout"
            )
        )
        assert result["matched"] == 1
        assert "timeout" in result["lines"][0]["text"]

    @respx.mock
    async def test_tail_build_log_reads_gz_file(self, mock_ctx):
        """tail_build_log with log_name=*.gz should decompress."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        log_text = "\n".join([f"line {i}" for i in range(1, 51)])
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(
            await tail_build_log(
                mock_ctx, uuid="build-uuid-1", log_name="job-output.txt.gz", lines=10
            )
        )
        assert result["count"] == 10
        assert "line 50" in result["lines"][-1]


# ---------------------------------------------------------------------------
# .gz fallback tests (F2)
# ---------------------------------------------------------------------------


class TestGzFallback:
    """When log_name is not found, auto-retry with .gz appended."""

    @respx.mock
    async def test_get_build_log_falls_back_to_gz(self, mock_ctx):
        """get_build_log should try .gz when .txt returns 404."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        # .txt returns 404
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        # .txt.gz returns content
        log_text = "decompressed line 1\nFAILED! error from gz\nline 3\n"
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" not in result
        assert result["total_lines"] == 3
        assert any("FAILED!" in e["text"] for e in result["error_lines"])

    @respx.mock
    async def test_tail_build_log_falls_back_to_gz(self, mock_ctx):
        """tail_build_log should try .gz when .txt returns 404."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        log_text = "line 1\nline 2\nline 3\n"
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1", lines=10))
        assert "error" not in result
        assert result["count"] == 3

    @respx.mock
    async def test_no_double_gz_fallback(self, mock_ctx):
        """When log_name already ends in .gz, should NOT try .gz.gz."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(return_value=httpx.Response(404))
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", log_name="job-output.txt.gz")
        )
        assert "error" in result
        assert "not found" in result["error"].lower()

    @respx.mock
    async def test_both_missing_includes_available_files(self, mock_ctx):
        """When both .txt and .txt.gz are 404, error should list available files."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(return_value=httpx.Response(404))
        html = (
            "<html><body>"
            '<a href="job-output.txt.gz">job-output.txt.gz</a>'
            '<a href="logs/">logs/</a>'
            '<a href="zuul-info/">zuul-info/</a>'
            "</body></html>"
        )
        respx.get(build["log_url"]).mock(
            return_value=httpx.Response(200, text=html, headers={"content-type": "text/html"})
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" in result
        assert "not found" in result["error"].lower()
        assert "job-output.txt.gz" in result["error"]
        assert "logs/" in result["error"]

    @respx.mock
    async def test_both_missing_no_listing_still_works(self, mock_ctx):
        """When dir listing also fails, error should still be clear."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(return_value=httpx.Response(404))
        respx.get(f"{build['log_url']}job-output.txt.gz").mock(return_value=httpx.Response(404))
        respx.get(build["log_url"]).mock(return_value=httpx.Response(404))
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" in result
        assert "not found" in result["error"].lower()

    @respx.mock
    async def test_custom_log_name_fallback(self, mock_ctx):
        """Fallback should work for custom log names too."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}logs/custom.log").mock(return_value=httpx.Response(404))
        log_text = "custom log content\n"
        gz_content = gzip.compress(log_text.encode())
        respx.get(f"{build['log_url']}logs/custom.log.gz").mock(
            return_value=httpx.Response(200, content=gz_content)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", log_name="logs/custom.log")
        )
        assert "error" not in result
        assert result["total_lines"] == 1


# ---------------------------------------------------------------------------
# File-level corrupted gzip (ValueError from _decompress_gzip)
# ---------------------------------------------------------------------------


class TestFileLevelCorruptedGzip:
    """When a .gz file has gzip magic bytes but is corrupted, the error
    message should point users to diagnose_build (same as HTTP-level
    DecodingError), not show a raw ValueError."""

    @respx.mock
    async def test_corrupted_gz_file_suggests_diagnose_build(self, mock_ctx):
        """File-level corrupted gzip should produce the same helpful error
        as HTTP-level DecodingError."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        # Gzip magic bytes + garbage = file-level corruption
        corrupted = b"\x1f\x8b" + b"\x00" * 100
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=corrupted)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert "error" in result
        assert "diagnose_build" in result["error"]

    @respx.mock
    async def test_tail_corrupted_gz_suggests_diagnose_build(self, mock_ctx):
        """tail_build_log with file-level corrupted gzip should also suggest diagnose_build."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        corrupted = b"\x1f\x8b" + b"\x00" * 100
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, content=corrupted)
        )
        result = json.loads(await tail_build_log(mock_ctx, uuid="build-uuid-1"))
        assert "error" in result
        assert "diagnose_build" in result["error"]

    @respx.mock
    async def test_browse_corrupted_gz_does_not_suggest_diagnose(self, mock_ctx):
        """browse_build_logs with corrupted gzip should NOT suggest diagnose_build -
        it's for arbitrary files where that suggestion doesn't apply."""
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        corrupted = b"\x1f\x8b" + b"\x00" * 100
        respx.get(f"{build['log_url']}some-file.gz").mock(
            return_value=httpx.Response(200, content=corrupted)
        )
        result = json.loads(
            await browse_build_logs(mock_ctx, uuid="build-uuid-1", path="some-file.gz")
        )
        assert "error" in result
        assert "diagnose_build" not in result["error"]


class TestMaxMatches:
    @respx.mock
    async def test_grep_caps_at_max_matches(self, mock_ctx):
        """Grep with many matches should cap at max_matches."""
        lines = "\n".join([f"error line {i}" for i in range(200)])
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", grep="error", max_matches=10)
        )
        assert len(result["lines"]) == 10
        assert result["matched"] == 200
        assert result["truncated_matches"] == 190

    @respx.mock
    async def test_grep_no_truncation_below_cap(self, mock_ctx):
        lines = "\n".join([f"error line {i}" for i in range(5)])
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", grep="error", max_matches=50)
        )
        assert len(result["lines"]) == 5
        assert result["matched"] == 5
        assert "truncated_matches" not in result


class TestTimestampStripping:
    @respx.mock
    async def test_zuul_timestamps_stripped_from_grep(self, mock_ctx):
        lines = "\n".join(
            [
                "2026-07-27 21:33:15.213396 | controller | fatal: connection refused",
                "plain line without timestamp",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="fatal|plain"))
        assert result["lines"][0]["text"] == "fatal: connection refused"
        assert result["lines"][1]["text"] == "plain line without timestamp"

    @respx.mock
    async def test_zuul_timestamps_stripped_from_tail(self, mock_ctx):
        lines = "\n".join(
            [
                "2026-07-27 21:33:15.213396 | controller | task completed",
                "plain line",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await tail_build_log(mock_ctx, "build-uuid-1", lines=10))
        assert result["lines"][0] == "task completed"
        assert result["lines"][1] == "plain line"

    @respx.mock
    async def test_zuul_timestamps_stripped_from_summary(self, mock_ctx):
        lines = "\n".join(
            [
                "2026-07-27 21:00:00.000000 | host | FAILED! => some error",
                "2026-07-27 21:00:01.000000 | host | ok line",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1"))
        assert result["tail"][0] == "FAILED! => some error"
        assert result["error_lines"][0]["text"] == "FAILED! => some error"


class TestNoiseFilter:
    @respx.mock
    async def test_noise_filtered_by_default(self, mock_ctx):
        """Broad grep should filter noise lines like 'failed=0'."""
        lines = "\n".join(
            [
                "ok=5 changed=2 failed=0",
                "fatal: real error",
                "ok=3 changed=1 failed=1",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="fatal|failed"))
        assert result["matched"] == 2
        assert result["noise_filtered"] == 1
        assert result["lines"][0]["text"] == "fatal: real error"
        assert result["lines"][1]["text"] == "ok=3 changed=1 failed=1"

    @respx.mock
    async def test_noise_filter_disabled(self, mock_ctx):
        lines = "\n".join(
            [
                "ok=5 changed=2 failed=0",
                "fatal: real error",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(
            await get_build_log(mock_ctx, "build-uuid-1", grep="failed|fatal", filter_noise=False)
        )
        assert result["matched"] == 2
        assert "noise_filtered" not in result

    @respx.mock
    async def test_noise_filter_skipped_when_grep_targets_noise(self, mock_ctx):
        """Grep for 'RETRYING' should NOT filter out RETRYING lines."""
        lines = "\n".join(
            [
                "RETRYING: deploy task (attempt 2/5)",
                "RETRYING: deploy task (attempt 3/5)",
                "fatal: deploy failed after retries",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="RETRYING"))
        assert result["matched"] == 2, f"RETRYING lines should NOT be filtered: {result}"
        assert "noise_filtered" not in result

    @respx.mock
    async def test_noise_filter_skipped_for_case_insensitive_match(self, mock_ctx):
        """Grep for 'retrying' (case-insensitive full word) should skip filtering."""
        lines = "\n".join(
            [
                "RETRYING: deploy task",
                "other line",
            ]
        )
        build = make_build()
        respx.get("https://zuul.example.com/api/tenant/test-tenant/build/build-uuid-1").mock(
            return_value=httpx.Response(200, json=build)
        )
        respx.get(f"{build['log_url']}job-output.txt").mock(
            return_value=httpx.Response(200, text=lines)
        )
        result = json.loads(await get_build_log(mock_ctx, "build-uuid-1", grep="retrying"))
        assert result["matched"] == 1, f"Noise word match should skip filter: {result}"
        assert "noise_filtered" not in result


class TestLogBudgets:
    @respx.mock
    async def test_pages_and_summary_apply_limits(self, mock_ctx):
        url = make_build()["log_url"]
        text = "\n".join(f"line {i}" for i in range(1, 602))
        respx.get(url + "job-output.txt").mock(return_value=httpx.Response(200, text=text))

        async def read(**options):
            return json.loads(await get_build_log(mock_ctx, direct_log_url=url, **options))

        first = await read(start_line=2, end_line=600)
        assert first["count"] == 200
        assert first["end_line"] == 201
        assert first["has_more"] is True
        assert (await read(start_line=202))["count"] == 200
        assert (await read(start_line=601))["count"] == 1
        summary = await read(lines=10000)
        assert len(summary["tail"]) == 500
        assert summary["tail"][0] == "line 102"
        assert summary["tail"][-1] == "line 601"
        assert summary["total_lines"] == 601

    async def test_partial_download_visible_in_every_log_mode(self, mock_ctx, monkeypatch):
        async def partial(*args):
            return b"first\nERROR\nlast", True

        monkeypatch.setattr("mcp_zuul.tools._logs._stream_log_with_fallback", partial)
        for options in (
            {"mode": "errors"},
            {"mode": "summary"},
            {"mode": "full"},
            {"start_line": 1},
            {"grep": "error", "context": 1},
        ):
            result = json.loads(
                await get_build_log(mock_ctx, direct_log_url=make_build()["log_url"], **options)
            )
            assert result["truncated"] is True
            assert result["total_lines"] == 3

    @respx.mock
    async def test_directory_and_missing_file_hints_are_bounded(self, mock_ctx):
        url = make_build()["log_url"]
        text = '<a href="../">parent</a>' + "".join(f'<a href="f{i}">file</a>' for i in range(550))
        respx.get(url).mock(return_value=httpx.Response(200, html=text))
        listing = json.loads(await browse_build_logs(mock_ctx, direct_log_url=url))
        assert len(listing["entries"]) == 500
        assert listing["truncated"] is True
        respx.get(url + "missing.gz").mock(return_value=httpx.Response(404))
        result = json.loads(
            await get_build_log(mock_ctx, direct_log_url=url, log_name="missing.gz")
        )
        assert "f9" in result["error"]
        assert "f10" not in result["error"]

    async def test_partial_directory_marks_download_truncated(self, mock_ctx, monkeypatch):
        async def partial(*args, **kwargs):
            return httpx.Response(
                200,
                html='<a href="job-output.txt">output</a>',
                request=httpx.Request("GET", make_build()["log_url"]),
                extensions={"truncated": True},
            )

        monkeypatch.setattr("mcp_zuul.tools._logs.fetch_log_url", partial)
        result = json.loads(
            await browse_build_logs(mock_ctx, direct_log_url=make_build()["log_url"])
        )
        assert result["entries"] == ["job-output.txt"]
        assert result["truncated"] is True

    async def test_partial_file_marks_download_truncated(self, mock_ctx, monkeypatch):
        async def partial(*args, **kwargs):
            return httpx.Response(
                200,
                text="first\r\n\rsecond\u2028third",
                request=httpx.Request("GET", make_build()["log_url"]),
                extensions={"truncated": True},
            )

        monkeypatch.setattr("mcp_zuul.tools._logs.fetch_log_url", partial)
        result = json.loads(
            await browse_build_logs(
                mock_ctx, direct_log_url=make_build()["log_url"], path="log.txt", max_lines=3
            )
        )
        assert result["content"] == "first\n\nsecond"
        assert result["lines_returned"] == 3
        assert result["total_lines"] == 4
        assert result["has_more"] is True
        assert result["truncated"] is True
