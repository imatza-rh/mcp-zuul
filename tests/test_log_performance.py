"""Offline log performance checks using allocation and work counts, independent of CPU speed."""

import tracemalloc
from math import inf
from unittest.mock import Mock

import pytest

from mcp_zuul import helpers, log_search
from mcp_zuul.parsers import grep_log_context
from mcp_zuul.tools import _logs

_OK = "2026-12-25 15:00:00.112233 | controller-0 | ok: [controller-0] => checking packages\n"


@pytest.mark.parametrize(
    "mode", ["page", "summary", "tail", "grep", "diagnosis", "long-line", "wide-skip", "preview"]
)
def test_log_readers_bound_working_memory(mode):
    # Materializing every line here costs over 5 MiB. Don't count the input itself.
    text = "ok\n" * 100_000 + "fatal: deployment failed\n"
    if mode == "long-line":
        # A large task record should not be copied twice while splitting the batch.
        text = "begin\n" + "x" * (2 * 1024 * 1024) + "\r\nend"
    elif mode == "preview":
        text = "2026-12-25 15:00:00.112233 | worker | " + "x" * (2 * 1024 * 1024)
    elif mode == "wide-skip":
        text = "🌟\n" * 100_000
    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        initial = tracemalloc.get_traced_memory()[0]
        if mode == "long-line":
            assert _logs._page(text, 2)["lines"] == ["end"]
        elif mode == "preview":
            assert _logs._display(text) == "x" * 500
        elif mode == "wide-skip":
            assert _logs._grep_lines(text, "absent", inf, True, 50, 10)["matched"] == 0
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


@pytest.fixture
def searched_lengths(monkeypatch):
    sizes = []
    search = log_search.LogPattern.search

    def record(pattern, value):
        sizes.append(len(value))
        return search(pattern, value)

    monkeypatch.setattr(log_search.LogPattern, "search", record)
    return sizes


@pytest.mark.parametrize("context", [0, 10])
def test_literal_skip_adapts_when_lines_become_short(searched_lengths, context):
    # A matching, long first record must not disable skipping later batches.
    text = "sink" + "x" * 70_000 + "\r\n" + "ok\n" * 80_000 + "end"
    result = _logs._grep_lines(text, "sink", inf, True, 50, context)
    assert result["total_lines"] == 80_002
    assert result["matched"] == 1
    assert max(searched_lengths) > 1000
    assert len(searched_lengths) < 300
    if context:
        assert [row["n"] for row in result["blocks"][0]] == list(range(1, 12))
    else:
        assert result["lines"] == [{"n": 1, "text": text[:500]}]


def test_literal_miss_skips_full_batches(searched_lengths):
    result = _logs._grep_lines("ok\n" * 100_000, "no hits-here_1", inf, True, 50, 0)
    assert result == {"grep": "no hits-here_1", "matched": 0, "lines": [], "total_lines": 100_000}
    assert 0 < len(searched_lengths) < 50


@pytest.mark.parametrize("width", [80, 128, 200, 256])
def test_sparse_timestamped_logs_skip_medium_batches(searched_lengths, width):
    ordinary = "2026-12-25 15:00:00.112233 | controller-0 | task ok".ljust(width - 1) + "\n"
    text = ordinary * 5000 + "fatal: task failed\n" + ordinary * 5000
    result = _logs._grep_lines(text, "fatal", inf, True, 50, 2)
    assert result["total_lines"] == 10001
    assert result["matched"] == 1
    assert [row["n"] for row in result["blocks"][0]] == list(range(4999, 5004))
    assert len(searched_lengths) < 1500


@pytest.mark.parametrize(("lines", "width"), [(839, 69), (601, 76)])
def test_timestamped_miss_skips_partial_batches(searched_lengths, lines, width):
    record = "2026-12-25 15:00:00.112233 | controller-0 | ok".ljust(width - 1) + "\n"
    result = _logs._grep_lines(record * lines, "missing_warning", inf, True, 50, 3)
    assert result == {"total_lines": lines, "grep": "missing_warning", "matched": 0, "lines": []}
    assert searched_lengths == [lines * width]


@pytest.mark.parametrize("grep", ["absent", "controller"])
def test_compact_probe_observes_deadline(monkeypatch, searched_lengths, grep):
    monkeypatch.setattr(_logs, "monotonic", lambda: float(bool(searched_lengths)))
    with pytest.raises(TimeoutError):
        _logs._grep_lines(_OK * 600, grep, 1, True, 50, 0)
    assert searched_lengths == [len(_OK) * 600]
    with pytest.raises(TimeoutError):
        _logs._grep_lines(_OK * 600, grep, 1, True, 50, 0)
    assert len(searched_lengths) == 1


@pytest.mark.parametrize("text", ["", "a\n\r\nb\v\f\x1c\x1d\x1e\x85\u2028\u2029", "end"])
def test_compact_miss_counts_all_line_breaks(text):
    result = _logs._grep_lines(text, "missing", inf, False, 50, 0)
    assert result == {
        "total_lines": len(text.splitlines()),
        "grep": "missing",
        "matched": 0,
        "lines": [],
    }


def test_compact_hit_preserves_context_case_fold_and_line_cap():
    text = _OK * 145 + "x" * 1_000 + "sink\n" + _OK * 15 + "\u017fin\u212a\n"
    result = _logs._grep_lines(text, "sink", inf, True, 50, 1)
    assert result["matched"] == 1
    assert [row["n"] for row in result["blocks"][0]] == [161, 162]
    assert result["blocks"][0][-1] == {"n": 162, "text": "\u017fin\u212a", "match": True}


def test_compact_probe_keeps_large_input_and_sparse_suffix_bounded(searched_lengths):
    text = "marker\n" + "ok\n" * 20_000
    assert _logs._grep_lines(text, "marker", inf, True, 50, 0)["matched"] == 1
    assert len(searched_lengths) < 12_000  # The second, all-negative batch can be skipped.
    searched_lengths.clear()
    large = "x" * (2 * 1024 * 1024)
    assert _logs._grep_lines(large, "missing", inf, True, 50, 0)["matched"] == 0
    assert searched_lengths == [1000]


def test_skipped_batches_still_observe_deadline(monkeypatch, searched_lengths):
    # The first Rust batch probe consumes the budget. No second probe is allowed.
    monkeypatch.setattr(_logs, "monotonic", lambda: float(bool(searched_lengths)))
    with pytest.raises(TimeoutError):
        _logs._grep_lines("ok\n" * 100_000, "absent", 1, True, 50, 0)
    assert len(searched_lengths) == 1
    assert searched_lengths[0] > 1000

    # Expired workers must also stop before their first probe.
    with pytest.raises(TimeoutError):
        _logs._grep_lines("ok\n" * 100_000, "absent", 1, True, 50, 0)
    assert len(searched_lengths) == 1


@pytest.mark.parametrize("grep", [r"^ok$", "ok", "o[k]", r"ok\b", "ok|err", "ééé"])
def test_only_simple_ascii_literals_use_batch_probes(searched_lengths, grep):
    text = "ok\n" * 1000 + "ÉÉÉ"
    result = _logs._grep_lines(text, grep, inf, True, 1, 0)
    assert result["matched"] == (1 if grep == "ééé" else 1000)
    assert len(searched_lengths) == 1001
    assert max(searched_lengths) == 3


def test_literal_skip_preserves_both_context_edges_caps_and_counts(searched_lengths):
    width = log_search._BATCH_CHARS
    # Place a hit on either side of an all-negative batch. CRLF counts as one
    # break. The following Unicode fold is a Rust case-insensitive match.
    first = ".\n" * (width // 2 - 1) + "sink\n"
    middle = "a\r\nb\x85" + ".\n" * ((width - 8) // 2) + "c\u2028d\n"
    assert len(middle) == width + 1
    last = "x" * 996 + "\u017fin\u212a\n" + "x" * 997 + "sink\nRETRYING: sink\nsink\n"
    text = first + middle + last + ".\n" * 20_000 + "sink"
    lines = text.splitlines()
    result = _logs._grep_lines(text, "sink", inf, True, 2, 2)
    hits = [len(first.splitlines()), len((first + middle).splitlines()) + 1]
    assert result["total_lines"] == len(lines)
    assert result["matched"] == 4
    assert result["noise_filtered"] == 1
    assert result["truncated_matches"] == 2
    assert result["blocks"] == [
        [{"n": n, "text": lines[n - 1][:500], "match": n == hit} for n in range(hit - 2, hit + 3)]
        for hit in hits
    ]
    assert len(searched_lengths) < len(lines) - len(middle.splitlines()) + 100


def test_lf_records_just_over_two_batches_avoid_regex_scan(monkeypatch):
    class UnexpectedScan:
        def search(self, *args):
            pytest.fail("LF-terminated record rescanned by boundary regex")

    monkeypatch.setattr(log_search, "_LINE_BREAK", UnexpectedScan())
    text = ("🌟" * (2 * log_search._BATCH_CHARS + 1) + "\r\n") * 3
    assert list(log_search.iter_log_lines(text)) == text.splitlines()


def test_mixed_breaks_keep_batches_bounded_before_late_lf():
    width = log_search._BATCH_CHARS
    text = "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029" * (width // 4) + "\r\nlast"
    batches = list(log_search.iter_log_batches(text))
    assert all(len(lines) <= width + 1 for _, lines in batches)
    assert [line for _, lines in batches for line in lines] == text.splitlines()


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


@pytest.mark.parametrize("marker", ["failed=0", "RETRYING:", "failed=1", "FAILED=0", "retrying:"])
def test_noise_filter_matches_original_literals(marker):
    from mcp_zuul.tools._common import _is_error_noise

    line = f"job | error reporting {marker} after a retry"
    assert _is_error_noise(line) == (marker in ("failed=0", "RETRYING:"))


def test_dense_literal_hits_avoid_joining_batches(searched_lengths):
    result = _logs._grep_lines("error\n" * 20_000, "error", inf, True, 5, 1)
    assert result["matched"] == 20_000
    assert max(searched_lengths) == 5


def test_mixed_case_first_line_hits_avoid_joining_batches(searched_lengths):
    record = "2026-12-25 15:00:00.112233 | controller-0 | FAILED!".ljust(127) + "\n"
    result = _logs._grep_lines(record * 8192, "FaIlEd", inf, True, 5, 1)
    assert result["matched"] == 8192
    assert max(searched_lengths) == 127


@pytest.mark.parametrize("past_cap", [True, False])
def test_frequent_timestamped_matches_back_off_batch_probes(searched_lengths, past_cap):
    # The 32 KiB boundary falls inside the final record of each batch.
    ordinary = "ok".ljust(127) + "\n"
    long_record = "x" * 2048
    candidate = long_record + "FAILED" if past_cap else "FAILED" + long_record
    batch = ordinary * 240 + candidate + "\n"
    result = _logs._grep_lines(batch * 32 + "x" * 994 + "FAILED", "failed", inf, True, 5, 0)
    # The last hit ends exactly at the 1000-character line cap.
    assert result["matched"] == (1 if past_cap else 33)
    assert result["lines"][0]["n"] == (241 * 32 + 1 if past_cap else 241)
    # Probe again periodically without joining all 32 batches.
    assert 1 < sum(length > 1000 for length in searched_lengths) < 16


@pytest.mark.parametrize("eol", ["\n", "\r\n", ""])
def test_very_long_records_skip_regex_and_keep_offsets(monkeypatch, eol):
    class UnexpectedScan:
        def search(self, *args):
            pytest.fail("Long record rescanned by the boundary regex")

        def finditer(self, *args):
            pytest.fail("Long prefix rescanned by the boundary regex")

    monkeypatch.setattr(log_search, "_LINE_BREAK", UnexpectedScan())
    width = log_search._BATCH_CHARS
    prefix = "ready\r\nok\u2028"
    text = prefix + "🌟" * (4 * width + 713) + eol
    batches = list(log_search.iter_log_batches(text))
    assert [line for _, batch in batches for line in batch] == text.splitlines()
    assert batches[-1][0] == len(prefix)


def test_long_record_uses_bounded_search_windows(monkeypatch):
    class Measured(str):
        def find(self, sub, start, end):
            assert end - start <= log_search._BATCH_CHARS
            return super().find(sub, start, end)

    monkeypatch.setattr(log_search, "_BATCH_CHARS", 16)
    text = Measured("ok\n" + "x" * 108 + "\r\n" + "y" * 170 + "\x85tail")
    assert list(log_search.iter_log_lines(text)) == text.splitlines()


def test_strip_ansi_skips_regex_for_plain_logs(monkeypatch):
    pattern = Mock(wraps=helpers._ANSI_RE)
    monkeypatch.setattr(helpers, "_ANSI_RE", pattern)
    plain = "test passed\n" * 100_000
    assert helpers.strip_ansi(plain) == plain
    assert pattern.sub.call_count == 0

    assert helpers.strip_ansi(plain + "\x1b[31mERR\x1b[0m") == plain + "ERR"


def test_diagnosis_avoids_regex_for_ordinary_ascii_lines(monkeypatch):
    from mcp_zuul import parsers

    pattern = parsers._FATAL_PATTERN
    long_line = "x" * 100_000 + "FAILED!"
    text = "ok\n" * 1024 + f"fAtaL: failure\r\nfailed!\nFAİLED!\n{long_line}\n"
    expected = grep_log_context(text, pattern=pattern)
    calls = []

    class CountSearch:
        def search(self, line):
            calls.append(len(line))
            return pattern.search(line)

    monkeypatch.setattr(parsers, "_FATAL_PATTERN", CountSearch())
    assert grep_log_context(text) == expected
    assert calls == [len("FAİLED!"), len(long_line)]


def test_summary_reuses_last_batch(monkeypatch):
    # A previous batch need not be retained or scanned again.
    text = "ok\n" * 15_000 + "end\n"
    split_again = Mock(wraps=_logs.iter_log_lines)
    monkeypatch.setattr(_logs, "iter_log_lines", split_again)
    assert _logs._summary(text, 2)["tail"] == ["ok", "end"]
    assert split_again.call_count == 0


@pytest.mark.parametrize("following", [0, 1, 1_999, 2_000, 2_001])
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_postrun_formats_only_returned_lines(monkeypatch, following, ending):
    marker = "node | RUN END RESULT_FAILURE"
    lines = ["old | RUN END RESULT_SUCCESS", "check", marker] + ["cleanup"] * following
    text = "\r\n".join(lines[:2]) + "\u2028" + "\x85".join(lines[2:]) + ending
    display = Mock(wraps=_logs._display)
    monkeypatch.setattr(_logs, "_display", display)
    result = _logs._tail(text, 2, True)
    end = 3 if following < 2_000 else len(lines)
    assert result["lines"] == lines[end - 2 : end]
    assert result["tail_from"] == end - 1
    assert result.get("skipped_postrun", False) == (following < 2_000)
    assert display.call_count == 2


def test_marker_near_start_does_not_include_cleanup():
    marker = "node | RUN END RESULT_SUCCESS"
    text = marker + "\ncleanup\n" * 5
    result = _logs._tail(text, 4, True)
    assert result["lines"] == [marker]
    assert result["tail_from"] == 1
    assert result["postrun_lines"] == 9


def test_summary_searches_only_failure_counts_with_regex(monkeypatch):
    from mcp_zuul.tools import _common

    counts = Mock(wraps=_common._FAILED_COUNT)
    monkeypatch.setattr(_common, "_FAILED_COUNT", counts)
    text = "plain\n" * 2_000 + (
        "FAILED!\r\nUNREACHABLE\u2028fatal:\nTraceback\n"
        "\u03b1 failed=9\nfailed=bad failed=12\nfailed=\uff19\nfailed=\n"
        "failed=0 FAILED!\nRETRYING: fatal:\ntraceback\nFailed!\n"
    )
    result = _logs._summary(text, 0)
    assert [row["n"] for row in result["error_lines"]] == list(range(2001, 2007))
    assert counts.search.call_count == 4


def test_tail_skips_splitting_unreturned_lf_records(monkeypatch):
    text = _OK * 5_000 + "node | RUN END RESULT_SUCCESS\n" + _OK * 1_999
    original = log_search.iter_log_batches
    seen = []

    def measured(*args, **kwargs):
        for start, lines in original(*args, **kwargs):
            seen.append(len(lines))
            yield start, lines

    monkeypatch.setattr(log_search, "iter_log_batches", measured)
    monkeypatch.setattr(_logs, "iter_log_batches", measured)
    result = _logs._tail(text, 3, True)
    assert result["total_lines"] == 7_000
    assert result["postrun_lines"] == 1_999
    assert result["lines"][-1] == "node | RUN END RESULT_SUCCESS"
    assert sum(seen) < 1000


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n", "\x85", "\u2028", "\u2029"])
@pytest.mark.parametrize("before", [7, 8, 9])
def test_batch_counts_match_splitlines_at_window_edges(monkeypatch, separator, before):
    monkeypatch.setattr(log_search, "_BATCH_CHARS", 8)
    body = "x" * before + separator + "🌟" * 70 + separator * 2 + "last"
    lines = body.splitlines(keepends=True)
    taken = 0
    for offset, size in log_search.iter_log_counts(body):
        assert offset == sum(map(len, lines[:taken]))
        assert size > 0
        taken += size
    assert taken == len(lines)


def test_timestamp_preview_preserves_unbounded_helper():
    payload = "🌟" * 700
    record = "2026-12-25 15:00:00 | worker | " + payload
    assert helpers.strip_zuul_timestamp(record) == payload
    assert _logs._display(record) == payload[:500]
    assert _logs._display(payload) == payload[:500]


def test_long_records_avoid_repeated_wide_string_scans():
    # One wide character can make the entire buffer use wide storage. Most
    # windows in a task record are plain ASCII and need only a narrow scan.
    backwards = []
    wide = []

    class Measured(str):
        def rfind(self, sub, start, end):
            backwards.append(sub)
            return super().rfind(sub, start, end)

        def find(self, sub, start, end):
            if sub != "\n" and end - start > 4096:
                wide.append(sub)
            return super().find(sub, start, end)

    width = log_search._BATCH_CHARS
    text = Measured("🌟\nready\n" + "x" * (5 * width) + "\r\nend")
    assert list(log_search.iter_log_lines(text)) == text.splitlines()
    assert backwards == ["\n"]
    assert not wide


@pytest.mark.parametrize("sep", [*log_search._OTHER_BREAKS, "\r\n"])
def test_long_line_keeps_last_separator_and_noise_after_match_cap(sep):
    width = log_search._BATCH_CHARS
    line = "fatal " + "x" * (3 * width) + " failed=0"
    prefix = "first\n🌟" + sep
    text = prefix + line + sep + "fatal end"
    batches = list(log_search.iter_log_batches(text))
    assert [line for _, lines in batches for line in lines] == text.splitlines()
    assert batches[1] == (len(prefix), [line])
    result = _logs._grep_lines(text, "fatal", inf, True, 50, 1)
    assert result["matched"] == result["noise_filtered"] == 1
    assert result["blocks"] == [
        [
            {"n": 3, "text": line[:500], "match": False},
            {"n": 4, "text": "fatal end", "match": True},
        ]
    ]


def test_non_ascii_tail_does_not_copy_ordinary_count_windows():
    class Measured(str):
        def __getitem__(self, key):
            if isinstance(key, slice):
                pytest.fail("Counting regular LF records copied a window")
            return super().__getitem__(key)

    text = Measured("café\n" * 50_000)
    assert sum(n for _, n in log_search.iter_log_counts(text)) == 50_000
