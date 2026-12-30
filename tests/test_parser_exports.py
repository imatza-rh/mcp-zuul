"""Compatibility checks for parser and shared tool exports."""

from mcp_zuul import parsers, tools
from mcp_zuul.tools import _common


def test_declared_exports_exist():
    assert "_BROAD_ERROR_PATTERN" in parsers.__all__
    assert {"_READ_ONLY", "_WRITE", "_DESTRUCTIVE"} <= set(_common.__all__)
    for module in (parsers, _common):
        assert set(module.__all__) <= vars(module).keys()


def test_legacy_parser_names_are_aliases():
    for name in (
        "extract_errors",
        "extract_inner_failures",
        "extract_inner_recap",
        "grep_log_context",
        "parse_playbooks",
        "parse_rescued_count",
        "smart_truncate",
    ):
        assert {name, "_" + name} <= set(parsers.__all__)
        assert getattr(parsers, "_" + name) is getattr(parsers, name)


def test_tool_reexports_refer_to_the_parser_implementations():
    for name in ("_extract_inner_recap", "_parse_playbooks", "_smart_truncate"):
        assert name in _common.__all__
        assert getattr(tools, name) is getattr(_common, name) is getattr(parsers, name)
    assert "_grep_log_context" in _common.__all__
    assert _common._grep_log_context is parsers.grep_log_context
