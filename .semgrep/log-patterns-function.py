"""Semgrep fixture only. The examples are scanned as source, never run."""

from re import compile as make_matcher


def scan(grep):
    # ruleid: zuul-dynamic-python-regex
    make_matcher(grep)
    # ruleid: zuul-dynamic-python-regex
    make_matcher(pattern=grep)
