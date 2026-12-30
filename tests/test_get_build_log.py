"""Exercise get_build_log against a local log without reproducing its algorithms."""

import json

import pytest

from mcp_zuul.tools import get_build_log


@pytest.fixture
def read_log(monkeypatch, mock_ctx):
    async def read(text: str, **options):
        async def fetch(app, url, log_name, log_url):
            return text.encode(), False

        monkeypatch.setattr("mcp_zuul.tools._logs._stream_log_with_fallback", fetch)
        return json.loads(
            await get_build_log(mock_ctx, direct_log_url="https://example.com/logs/", **options)
        )

    return read


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (r"foo\|bar\|baz", "foo|bar|baz"),
        (r"error\|failed", "error|failed"),
        ("error|failed", "error|failed"),
        (r"foo\|bar|baz", r"foo\|bar|baz"),
        ("simple_pattern", "simple_pattern"),
    ],
)
async def test_shell_alternation(read_log, query, expected):
    result = await read_log("example", grep=query)
    assert result["grep"] == expected
    assert ("grep_note" in result) == (query != expected)


async def test_empty_grep_uses_summary(read_log):
    result = await read_log("example", grep="")
    assert result["tail"] == ["example"]
    assert "grep" not in result


async def test_alternatives_match_real_log_lines(read_log):
    text = "make certmanager failed\ncert-manager pod stuck\nmake: *** Error 1\neverything is fine"
    result = await read_log(text, grep=r"certmanager\|cert-manager\|Error 1")
    assert [row["n"] for row in result["lines"]] == [1, 2, 3]


@pytest.mark.parametrize(
    ("start", "end", "last"),
    [(10, 15, 15), (50, 50, 50), (295, 400, 300), (1, 10, 10), (10, 0, 209), (20, 300, 219)],
)
async def test_one_based_inclusive_range(read_log, start, end, last):
    text = "\n".join(f"line {n}" for n in range(1, 301))
    result = await read_log(text, start_line=start, end_line=end)
    assert result["start_line"] == start
    assert result["end_line"] == last
    assert result["count"] == last - start + 1
    assert result["lines"] == [{"n": n, "text": f"line {n}"} for n in range(start, last + 1)]


async def test_start_beyond_total_returns_error(read_log):
    assert "exceeds total" in (await read_log("only line", start_line=2))["error"]


@pytest.mark.parametrize("name", ["controller/logs/test.log", "/controller/logs/test.log"])
async def test_log_path(read_log, name):
    result = await read_log("ok", log_name=name)
    assert result["log_url"] == "https://example.com/logs/controller/logs/test.log"


async def test_default_log_name(read_log):
    assert (await read_log("ok"))["log_url"] == "https://example.com/logs/job-output.txt"


@pytest.mark.parametrize("name", ["../sample.log", "%2e%2e/sample.log"])
async def test_parent_component_rejected(read_log, name):
    assert "Invalid log_name" in (await read_log("ok", log_name=name))["error"]


class TestStripAnsi:
    """Verify ANSI escape code removal."""

    def test_strips_color_codes(self):
        from mcp_zuul import strip_ansi

        assert strip_ansi("\x1b[31mERROR\x1b[0m") == "ERROR"

    def test_strips_bold(self):
        from mcp_zuul import strip_ansi

        assert strip_ansi("\x1b[1mBOLD\x1b[0m") == "BOLD"

    def test_no_ansi_unchanged(self):
        from mcp_zuul import strip_ansi

        assert strip_ansi("plain text") == "plain text"


# ---------------------------------------------------------------------------
# Test _clean helper
# ---------------------------------------------------------------------------


class TestClean:
    """Verify None removal from dicts."""

    def test_removes_none(self):
        from mcp_zuul import clean

        assert clean({"a": 1, "b": None, "c": "x"}) == {"a": 1, "c": "x"}

    def test_keeps_falsy_non_none(self):
        from mcp_zuul import clean

        result = clean({"a": 0, "b": False, "c": None})
        assert result == {"a": 0, "b": False}


async def test_late_hits_with_touching_context_windows(read_log):
    text = "ok\r\n" * 250 + "first\rERROR\nnext\rprior\nerror\nlast"
    result = await read_log(text, grep="error", context=1)
    assert result["total_lines"] == 256
    assert result["matched"] == 2
    (block,) = result["blocks"]
    assert [row["n"] for row in block] == list(range(251, 257))
    assert [row["n"] for row in block if row["match"]] == [252, 255]
