#!/usr/bin/env python3
"""Atheris fuzz harness for the untrusted-input parsing surfaces.

Targets the log-text parsers (mcp_zuul.parsers) and the bounded log-search
machinery (mcp_zuul.log_search) — the code that consumes arbitrary CI log
content fetched from Zuul tenants. Run:

    python scripts/fuzz_targets.py -max_total_time=120 -rss_limit_mb=2048
"""

import contextlib
import sys
from pathlib import Path

import atheris

# Instrument everything before importing the targets so libFuzzer gets
# coverage feedback (without this it runs as a blind blackbox).
atheris.instrument_all()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp_zuul import log_search, parsers  # noqa: E402

# Bound input size so each fuzz iteration stays fast; the parsers must be
# robust to any byte content, and shallow depth finds shallow crashes.
_MAX_CHARS = 8192


@atheris.instrument_func
def fuzz_one(data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")[:_MAX_CHARS]

    parsers.smart_truncate(text)
    parsers.extract_errors(text)
    parsers.extract_inner_failures(text)
    parsers.extract_inner_recap(text)
    parsers.grep_log_context(text)

    list(log_search.iter_log_lines(text))
    list(log_search.iter_log_counts(text))

    # Arbitrary fuzz input as a regex pattern: invalid patterns are an
    # expected, documented failure mode; anything else is a crash.
    with contextlib.suppress(ValueError):
        parsers.grep_log_context(text, pattern=log_search.LogPattern(text[:256]))


def main() -> None:
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
