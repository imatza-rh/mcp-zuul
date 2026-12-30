"""Offline log performance checks using allocation and work counts, independent of CPU speed."""

import tracemalloc
from math import inf

import pytest

from mcp_zuul import log_search
from mcp_zuul.parsers import grep_log_context
from mcp_zuul.tools import _logs

_OK = "2026-12-25 15:00:00.112233 | controller-0 | ok: [controller-0] => checking packages\n"


@pytest.mark.parametrize("mode", ["page", "summary", "tail", "grep", "diagnosis", "long-line"])
def test_log_readers_bound_working_memory(mode):
    # Materializing every line here costs over 5 MiB. Don't count the input itself.
    text = "ok\n" * 100_000 + "fatal: deployment failed\n"
    if mode == "long-line":
        # A large task record should not be copied twice while splitting the batch.
        text = "begin\n" + "x" * (2 * 1024 * 1024) + "\r\nend"
    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        initial = tracemalloc.get_traced_memory()[0]
        if mode == "long-line":
            assert _logs._page(text, 2)["lines"] == ["end"]
        elif mode == "page":
            assert _logs._page(text, 100_000)["count"] == 1
        elif mode == "summary":
            assert _logs._summary(text, 50)["error_lines"][0]["n"] == 100_001
        elif mode == "tail":
            assert _logs._tail(text, 50, True)["tail_from"] == 99_952
        elif mode == "grep":
            result = _logs._grep_lines(text, "ok", inf, True, 50, 3)
            assert result["matched"] == 100_000
        else:
            assert grep_log_context(text)[0][-1]["n"] == 100_001
        peak = tracemalloc.get_traced_memory()[1] - initial
    finally:
        if not already_tracing:
            tracemalloc.stop()
    assert peak < 3 * 1024 * 1024


def test_summary_and_tail_only_format_their_windows(monkeypatch):
    calls = 0
    display = _logs._display

    def count_display(line):
        nonlocal calls
        calls += 1
        return display(line)

    monkeypatch.setattr(_logs, "_display", count_display)
    text = _OK * 60_000 + "job | RUN END RESULT_SUCCESS\n" + _OK * 1_999
    assert len(_logs._summary(text, 50)["tail"]) == 50
    assert calls == 50
    calls = 0
    tail = _logs._tail(text, 50, True)
    assert tail["postrun_lines"] == 1_999
    assert tail["lines"][-1] == "job | RUN END RESULT_SUCCESS"
    assert calls <= 2_050


def test_sparse_grep_formats_only_returned_context(monkeypatch):
    formatted = []
    display = _logs._display

    def record(line):
        formatted.append(line)
        return display(line)

    monkeypatch.setattr(_logs, "_display", record)
    text = _OK * 60_000
    assert _logs._grep_lines(text, "fatal", inf, True, 50, 3)["matched"] == 0
    assert not formatted
    result = _logs._grep_lines(text + "fatal: job failed\n", "fatal", inf, True, 50, 3)
    assert [row["n"] for row in result["blocks"][0]] == [59_998, 59_999, 60_000, 60_001]
    assert len(formatted) == 4


@pytest.mark.parametrize("size", [1, 3, 4, 7, 16, 64, 128])
def test_batches_preserve_numbering_at_split_boundaries(monkeypatch, size):
    monkeypatch.setattr(log_search, "_BATCH_CHARS", size)
    text = "abc\r\n12\u2028a\r\n" + "z" * 100 + "\n\nend"
    lines = text.splitlines()
    assert list(log_search.iter_log_lines(text)) == lines
    assert _logs._page(text, 1, 5)["lines"] == lines[1:5]
    assert _logs._summary(text, 4)["tail"] == lines[-4:]
    assert _logs._tail(text, 2, False)["lines"] == lines[-2:]


def test_long_context_line_is_formatted_once(monkeypatch):
    monkeypatch.setattr(log_search, "_BATCH_CHARS", 4)
    result = log_search.search_log(
        log_search.iter_log_lines("previous line\nhit\nlast line without terminator"),
        lambda line: line == "hit",
        context=1,
        limit=1,
        display=lambda line: f"[{line}]",
    )
    assert [row["text"] for row in result.blocks[0]] == [
        "[previous line]",
        "[hit]",
        "[last line without terminator]",
    ]
