"""Compare streaming grep with a simple whole-log reference on ordinary job output."""

import json
import re

import httpx
import pytest
import respx

from mcp_zuul.tools import get_build_log
from tests.conftest import make_build


@pytest.mark.parametrize("context", [0, 1, 3, 10])
@pytest.mark.parametrize("limit", [1, 5, 50])
@pytest.mark.parametrize("filter_noise", [False, True])
@respx.mock
async def test_grep_matches_union_of_context_windows(mock_ctx, context, limit, filter_noise):
    # Includes adjacent, overlapping and disjoint windows, plus hits on both edges.
    lines = [f"task {n}: ok" for n in range(1, 90)]
    for n in (1, 2, 5, 12, 20, 21, 50, 89):
        lines[n - 1] = f"task {n}: " + ("ERROR" if n % 2 else "failed=1")
    for n in (3, 11, 22, 78):
        lines[n - 1] = f"task {n}: ok=3 changed=0 failed=0"
    lines[4 - 1] = ""
    pattern = r"\berror\b|failed=\d+"
    url = make_build()["log_url"]
    respx.get(url + "job-output.txt").mock(
        return_value=httpx.Response(200, text="\r\n".join(lines) + "\r\n")
    )

    result = json.loads(
        await get_build_log(
            mock_ctx,
            direct_log_url=url,
            grep=pattern,
            context=context,
            max_matches=limit,
            filter_noise=filter_noise,
        )
    )

    matches = [n for n, line in enumerate(lines, 1) if re.search(pattern, line, re.I)]
    hits = [n for n in matches if not filter_noise or "failed=0" not in lines[n - 1]]
    assert result["total_lines"] == len(lines)
    assert result["matched"] == len(hits)
    assert result.get("noise_filtered", 0) == len(matches) - len(hits)
    assert result.get("truncated_matches", 0) == max(0, len(hits) - limit)
    if context == 0:
        assert result["lines"] == [{"n": n, "text": lines[n - 1]} for n in hits[:limit]]
        return

    blocks = []
    for n, line in enumerate(lines, 1):
        if any(abs(n - hit) <= context for hit in hits[:limit]):
            if not blocks or n != blocks[-1][-1]["n"] + 1:
                blocks.append([])
            blocks[-1].append({"n": n, "text": line, "match": n in hits})
    assert result["blocks"] == blocks


@pytest.mark.parametrize("length", [7, 8, 15, 16, 23, 24, 25])
def test_record_separator_across_scan_windows(monkeypatch, length):
    from mcp_zuul import log_search

    monkeypatch.setattr(log_search, "_BATCH_CHARS", 8)
    text = "skip\n" + "x" * length + "\r\nnext\u2028final"
    batches = list(log_search.iter_log_batches(text, start=5))
    assert [line for _, lines in batches for line in lines] == text[5:].splitlines()
    for start, lines in batches:
        assert text[start:].splitlines()[: len(lines)] == lines
