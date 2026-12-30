"""Bounded, single-pass searches over decoded Zuul logs."""

import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import chain

from pydantic_core import SchemaError, SchemaValidator, core_schema

# Match str.splitlines() boundaries, including CRLF as one break.
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


_BATCH_CHARS = 32 * 1024


def iter_log_batches(text: str, start: int = 0) -> Iterator[tuple[int, list[str]]]:
    """Split in C, stopping each batch at a complete line (including CRLF)."""
    while start < len(text):
        last, end = _next_break(text, start + _BATCH_CHARS)
        if end - start > 2 * _BATCH_CHARS:
            # Split the short prefix separately. Slicing then splitting the entire
            # batch would allocate two copies of a multi-megabyte task record.
            record = start
            for separator in _LINE_BREAK.finditer(text, start, start + _BATCH_CHARS):
                record = separator.end()
            if record > start:
                yield start, text[start:record].splitlines()
            yield record, [text[record:last]]
        else:
            yield start, text[start:end].splitlines()
        start = end


def iter_log_lines(text: str, start: int = 0) -> Iterator[str]:
    """Yield logical lines without making a list proportional to the line count."""
    return chain.from_iterable(lines for _, lines in iter_log_batches(text, start))


def _next_break(text: str, pos: int) -> tuple[int, int]:
    """Find the next complete separator in bounded search windows."""
    while pos < len(text):
        stop = min(len(text), pos + _BATCH_CHARS)
        # Include a possible LF after a CR at the edge of this window.
        match = _LINE_BREAK.search(text, pos, stop + 1)
        if match and match.start() < stop:
            return match.span()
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
    """Merge adjacent windows. Diagnosis only needs the first few blocks.

    With no block limit, continue counting after the last window for accurate
    grep totals. Later matches inside that window are marked but don't extend it.
    """
    result = SearchResult()
    before: deque[tuple[int, str, bool]] = deque(maxlen=context)
    end = 0
    for n, line in enumerate(lines, 1):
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
