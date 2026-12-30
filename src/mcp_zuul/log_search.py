"""Bounded, single-pass searches over decoded Zuul logs."""

import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import chain

from pydantic_core import SchemaError, SchemaValidator, core_schema

from .log_work import check_cancelled

# Match str.splitlines() boundaries, including CRLF as one break.
_OTHER_BREAKS = "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_LINE_BREAK = re.compile(r"\r\n|[\n" + _OTHER_BREAKS + "]")


_BATCH_CHARS = 32 * 1024


def iter_log_batches(text: str, start: int = 0) -> Iterator[tuple[int, list[str]]]:
    """Check for caller cancellation between bounded batches of lines."""
    for batch in _split_log_batches(text, start):
        check_cancelled()
        yield batch


def _split_log_batches(text: str, start: int = 0) -> Iterator[tuple[int, list[str]]]:
    """Split in C, stopping each batch at a complete line (including CRLF)."""
    while start < len(text):
        mid = start + _BATCH_CHARS
        last, end = _next_break(text, mid)
        if end - start > 2 * _BATCH_CHARS:
            # Split the short prefix separately. Slicing then splitting the entire
            # batch would allocate two copies of a multi-megabyte task record.
            # Reverse scans are costly on long records. Look beyond the last
            # LF only if a forward probe finds a different separator there.
            record = max(start, text.rfind("\n", start, mid) + 1)
            if _has_other_break(text, record, mid, narrow=True):
                record = 1 + max(text.rfind(sep, record, mid) for sep in _OTHER_BREAKS)
            if record > start:
                yield start, text[start:record].splitlines()
            yield record, [text[record:last]]
        else:
            yield start, text[start:end].splitlines()
        start = end


def iter_log_lines(text: str, start: int = 0) -> Iterator[str]:
    """Yield logical lines without making a list proportional to the line count."""
    return chain.from_iterable(lines for _, lines in iter_log_batches(text, start))


def _has_other_break(text: str, start: int, end: int, *, narrow: bool = False) -> bool:
    """Detect splitlines separators other than LF in a bounded window."""
    if narrow and end - start >= 512 and not text.isascii():
        # On CPython, a single wide character can widen the entire log.
        # A local slice lets the repeated probes use narrow string searches
        # on ASCII spans. Avoid the copy for short and already ASCII windows.
        text = text[start:end]
        start, end = 0, len(text)
    return any(text.find(sep, start, end) >= 0 for sep in _OTHER_BREAKS)


def iter_log_counts(text: str, marker: int = -1) -> Iterator[tuple[int, int]]:
    """Count lines in batches, ending one batch on the optional marker line."""
    start = 0
    while start < len(text):
        # The batch ends at the first break at or after mid. Counting through
        # mid includes the last record without copying a very long suffix.
        mid = min(start + _BATCH_CHARS, len(text) - 1)
        if start <= marker:
            # Keep the marker on the final line of its batch so the caller
            # knows its line number without scanning the post-run log twice.
            mid = min(mid, marker)
        _, end = _next_break(text, mid)
        if _has_other_break(text, start, mid):
            count = len(text[start : mid + 1].splitlines())
        else:
            count = text.count("\n", start, mid) + 1
        yield start, count
        start = end


def _next_break(text: str, pos: int) -> tuple[int, int]:
    """Find the next complete separator in bounded search windows."""
    while pos < len(text):
        check_cancelled()
        stop = min(len(text), pos + _BATCH_CHARS)
        lf = text.find("\n", pos, stop)
        end = lf if lf >= 0 else stop
        if lf > pos and text[lf - 1] == "\r":
            end -= 1
        if _has_other_break(text, pos, end, narrow=True):
            # An earlier separator is known to exist in this window. Allow
            # the regex to include the LF of a CRLF across the upper edge.
            match = _LINE_BREAK.search(text, pos, stop + 1)
            if match:
                return match.span()
        if lf >= 0:
            return end, lf + 1
        pos = stop
    return len(text), len(text)


class LogPattern:
    """Case-insensitive, non-backtracking substring search using Rust regex."""

    def __init__(self, pattern: str):
        # A compiled Python pattern bypasses Pydantic's Rust engine.
        try:
            self._validator = SchemaValidator(
                core_schema.str_schema(pattern="(?i)" + pattern, regex_engine="rust-regex")
            )
        except SchemaError as exc:
            detail = str(exc).splitlines()[-1].removeprefix("error: ")
            raise ValueError(f"Invalid regex: {detail}") from exc

    def search(self, line: str) -> bool:
        return self._validator.isinstance_python(line)


@dataclass
class SearchResult:
    total_lines: int = 0
    matched: int = 0
    filtered: int = 0
    blocks: list[list[dict]] = field(default_factory=list)


def search_log(
    lines: Iterable[str],
    matches: Callable[[str], object],
    *,
    context: int,
    limit: int,
    display: Callable[[str], str],
    ignore: Callable[[str], object] | None = None,
    max_blocks: int | None = None,
) -> SearchResult:
    """Search a contiguous stream of lines, numbered from one."""
    return search_numbered_log(
        enumerate(lines, 1),
        matches,
        context=context,
        limit=limit,
        display=display,
        ignore=ignore,
        max_blocks=max_blocks,
    )


def search_numbered_log(
    lines: Iterable[tuple[int, str]],
    matches: Callable[[str], object],
    *,
    context: int,
    limit: int,
    display: Callable[[str], str],
    ignore: Callable[[str], object] | None = None,
    max_blocks: int | None = None,
) -> SearchResult:
    """Merge adjacent windows. Diagnosis only needs the first few blocks.

    Input may omit known misses outside all context windows, but must retain
    the last line to preserve the total.

    With no block limit, continue counting after the last window for accurate
    grep totals. Later matches inside that window are marked but don't extend it.
    """
    result = SearchResult()
    before: deque[tuple[int, str, bool]] = deque(maxlen=context)
    end = 0
    for n, line in lines:
        result.total_lines = n
        hit = bool(matches(line))
        if hit and ignore and ignore(line):
            result.filtered += 1
            hit = False
        if hit:
            result.matched += 1
            if result.matched <= limit:
                if not result.blocks or n - context > end + 1:
                    if max_blocks is not None and len(result.blocks) >= max_blocks:
                        break
                    result.blocks.append([])
                result.blocks[-1].extend(
                    {"n": i, "text": text if formatted else display(text), "match": False}
                    for i, text, formatted in before
                )
                before.clear()
                end = n + context
        if n <= end:
            result.blocks[-1].append({"n": n, "text": display(line), "match": hit})
        elif context and result.matched < limit:
            # Sparse queries rarely use this context. Defer formatting ordinary
            # lines but avoid holding multiple huge records until the next hit.
            oversized = len(line) > _BATCH_CHARS
            before.append((n, display(line) if oversized else line, oversized))
        if max_blocks is not None and result.matched >= limit and n >= end:
            break
    return result
