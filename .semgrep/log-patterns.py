"""Semgrep fixtures only. The examples are scanned as source, never run."""

import re


def scan(grep, line):
    # ruleid: zuul-dynamic-python-regex
    re.compile(grep, re.IGNORECASE)
    # ruleid: zuul-dynamic-python-regex
    re.search(pattern=grep, string=line)
    # ruleid: zuul-dynamic-python-regex
    re.subn(string=line, repl="new", pattern=grep)
    # ruleid: zuul-dynamic-python-regex
    re.finditer(grep, line)
    # ruleid: zuul-dynamic-python-regex
    re.fullmatch(grep, line)
    # ruleid: zuul-dynamic-python-regex
    re.findall(grep, line)
    # ruleid: zuul-dynamic-python-regex
    re.search(f"prefix{grep}", line)
    # ruleid: zuul-dynamic-python-regex
    re.sub(grep, "", line)
    # ok: zuul-dynamic-python-regex
    re.compile(r"^ERROR: ", re.IGNORECASE)
    # ok: zuul-dynamic-python-regex
    re.search(r"step", line)
    # ok: zuul-dynamic-python-regex
    re.sub("step", grep, line)
    # ok: zuul-dynamic-python-regex
    re.search(pattern=r"^step ", string=line)
    fixed = "status"
    # ok: zuul-dynamic-python-regex
    re.findall(fixed, line)


def bounded_search(grep, line):
    from mcp_zuul.log_search import LogPattern

    # ok: zuul-dynamic-python-regex
    return LogPattern(grep).search(line)
