"""Bounded, reproducible log-search checks using only synthetic records."""

import json
import os
import re
from math import inf
from types import SimpleNamespace
from unittest.mock import Mock

import respx
from hypothesis import given, settings
from hypothesis import strategies as st

from mcp_zuul.tools import _logs
from tests.conftest import make_build

_CHECK = settings(
    derandomize=True,
    deadline=None,
    max_examples=400 if os.getenv("GITHUB_EVENT_NAME") == "schedule" else 80,
)
_BREAKS = st.sampled_from(
    ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
)


@respx.mock
async def test_issue_47_grep_avoids_python_re(mock_ctx, monkeypatch):
    """Observe the engine selection with a harmless search, without timing a slow regex."""
    url = make_build()["log_url"]
    respx.get(url + "job-output.txt").respond(text="BUILD-OK\nignored\n")
    query = "build-(ok|skip)"
    # Keep the spy local to the MCP tool so HTTPX and pytest can use re normally.
    proxy = SimpleNamespace(**vars(re))
    proxy.compile = Mock(wraps=re.compile)
    monkeypatch.setattr(_logs, "re", proxy)
    result = json.loads(await _logs.get_build_log(mock_ctx, direct_log_url=url, grep=query))
    assert result["matched"] == 1
    assert all(call.args[0] != query for call in proxy.compile.call_args_list), (
        "get_build_log passed a client pattern to Python re.compile"
    )


@_CHECK
@given(
    rows=st.lists(
        st.tuples(
            st.sampled_from((0, 1, 499, 500, 995, 996, 1000)),
            st.sampled_from(
                ("", "ok", "ERROR", "érror", "🔥error", "error failed=0", "RETRYING: Error")
            ),
            _BREAKS,
        ),
        max_size=40,
    ),
    context=st.integers(0, 10),
    limit=st.integers(1, 6),
    filter_noise=st.booleans(),
)
def test_literal_grep_preserves_counts_caps_and_context(rows, context, limit, filter_noise):
    text = "".join("x" * width + msg + sep for width, msg, sep in rows)
    result = _logs._grep_lines(text, "error", inf, filter_noise, limit, context)

    # A whole-log oracle can inspect every line independently on these bounded inputs.
    lines = text.splitlines()
    matches = [i for i, line in enumerate(lines) if "error" in line[:1000].lower()]
    hits = [
        i
        for i in matches
        if not filter_noise or ("failed=0" not in lines[i] and "RETRYING:" not in lines[i])
    ]
    assert result["total_lines"] == len(lines)
    assert result["matched"] == len(hits)
    assert result.get("noise_filtered", 0) == len(matches) - len(hits)
    assert result.get("truncated_matches", 0) == max(0, len(hits) - limit)
    if not context or not hits:
        assert result["lines"] == [{"n": i + 1, "text": lines[i][:500]} for i in hits[:limit]]
        return

    # Hits beyond the cap can be inside a retained window but never extend it.
    expected = []
    for i, line in enumerate(lines):
        if any(abs(i - hit) <= context for hit in hits[:limit]):
            if not expected or expected[-1][-1]["n"] != i:
                expected.append([])
            expected[-1].append({"n": i + 1, "text": line[:500], "match": i in hits})
    assert result["blocks"] == expected


@_CHECK
@given(
    width=st.sampled_from((32 * 1024, 64 * 1024)),
    offset=st.integers(-3, 3),
    char=st.sampled_from(("a", "Δ", "🔥")),
    breaks=st.lists(_BREAKS, min_size=1, max_size=8),
)
def test_line_counts_at_scan_boundaries(width, offset, char, breaks):
    from mcp_zuul.log_search import iter_log_lines

    text = char * (width + offset) + "".join(breaks) + "ok"
    assert list(iter_log_lines(text)) == text.splitlines()
    result = _logs._grep_lines(text, "missing", inf, False, 1, 0)
    assert result == {
        "total_lines": len(text.splitlines()),
        "grep": "missing",
        "matched": 0,
        "lines": [],
    }
