"""Fuzz driver regressions without a native Atheris dependency in the test suite."""

import runpy
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_zuul import log_search, parsers

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def harness(monkeypatch):
    # The package is already imported, so no import hook can instrument it.
    stub = SimpleNamespace(
        instrument_imports=lambda **kwargs: nullcontext(),
        instrument_func=lambda f: f,
        instrument_all=lambda: None,
        Setup=Mock(),
        Fuzz=Mock(),
    )
    monkeypatch.setitem(sys.modules, "atheris", stub)
    return runpy.run_path(str(ROOT / "scripts" / "fuzz_targets.py"))


def test_fuzzing_requires_target_instrumentation(harness):
    with pytest.raises(RuntimeError, match="instrumentation"):
        harness["main"]()
    harness["atheris"].Setup.assert_not_called()


def test_invalid_patterns_are_expected_but_search_errors_fail(harness, monkeypatch):
    def grep(text, *, pattern=None):
        if pattern is not None:
            raise ValueError("search failed")

    monkeypatch.setattr(parsers, "grep_log_context", grep)
    harness["fuzz_one"](b"[")
    with pytest.raises(ValueError, match="search failed"):
        harness["fuzz_one"](b"valid")


@pytest.mark.parametrize("target", ["iter_log_lines", "iter_log_counts"])
def test_fuzzing_detects_incorrect_line_results(harness, monkeypatch, target):
    monkeypatch.setattr(log_search, target, lambda text: iter(()))
    with pytest.raises(AssertionError):
        harness["fuzz_one"](b"one\r\ntwo\xe2\x80\xa8three")
