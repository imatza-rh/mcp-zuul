#!/usr/bin/env python3
"""Fuzz the parsers and log search in an isolated interpreter. See CONTRIBUTING.md."""

import sys

import atheris

# Atheris instruments only the Python modules loaded inside this context.
# Restrict the import hook to the project to exclude third-party code.
with atheris.instrument_imports(include=["mcp_zuul"]):
    from mcp_zuul import log_search, parsers

_MAX_CHARS = 8192


@atheris.instrument_func
def fuzz_one(data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")[:_MAX_CHARS]

    parsers.smart_truncate(text)
    parsers.extract_errors(text)
    parsers.extract_inner_failures(text)
    parsers.extract_inner_recap(text)
    parsers.grep_log_context(text)

    lines = text.splitlines()
    if list(log_search.iter_log_lines(text)) != lines:
        raise AssertionError("log lines differ from splitlines")
    if sum(count for _, count in log_search.iter_log_counts(text)) != len(lines):
        raise AssertionError("log line count differs from splitlines")

    try:
        pattern = log_search.LogPattern(text[:256])
    except ValueError:
        return  # Arbitrary input can be an invalid regex.
    parsers.grep_log_context(text, pattern=pattern)


def main() -> None:
    # The pinned Atheris wheel inserts _trace_branch calls into target bytecode.
    # A rising global coverage count alone could come entirely from the driver.
    for target in (parsers.grep_log_context, log_search.iter_log_lines, log_search.iter_log_counts):
        if "_trace_branch" not in target.__code__.co_names:
            raise RuntimeError(f"Missing Atheris instrumentation in {target.__qualname__}")
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
