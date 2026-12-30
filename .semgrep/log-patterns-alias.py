"""Semgrep fixture only. The examples are scanned as source, never run."""

import re as regex


def scan(grep, line):
    # ruleid: zuul-dynamic-python-regex
    regex.match(grep, line)
    # ruleid: zuul-dynamic-python-regex
    regex.split(grep, line)
