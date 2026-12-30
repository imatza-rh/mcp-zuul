"""Tests for parsers module — grep patterns, log context, and reflection."""

import pytest

from mcp_zuul.parsers import _BROAD_ERROR_PATTERN, grep_log_context


def test_legacy_parser_exports_share_the_current_implementations():
    from mcp_zuul import parsers, tools

    for name in (
        "smart_truncate",
        "extract_inner_recap",
        "parse_rescued_count",
        "extract_errors",
        "extract_inner_failures",
        "parse_playbooks",
        "grep_log_context",
    ):
        assert getattr(parsers, f"_{name}") is getattr(parsers, name)

    assert tools._smart_truncate is parsers.smart_truncate
    assert tools._extract_inner_recap is parsers.extract_inner_recap
    assert tools._parse_playbooks is parsers.parse_playbooks


class TestBroadErrorPattern:
    """_BROAD_ERROR_PATTERN must match real CI errors and reject config noise."""

    @pytest.mark.parametrize(
        "text",
        [
            "Traceback (most recent call last):",
            "RuntimeError: connection lost",
            "Exception: unexpected EOF",
            "ERROR: deployment failed",
            "timed out waiting for condition",
            "Connection timed out",
            "HTTP request timed out after 30s",
            "segfault at 0x0",
            "SIGKILL received",
            "OOMKilled",
            "container killed by signal",
            "kernel panic - not syncing",
            "assert failed: expected 5",
        ],
    )
    def test_matches_real_errors(self, text):
        assert _BROAD_ERROR_PATTERN.search(text), f"Should match: {text!r}"

    @pytest.mark.parametrize(
        "text",
        [
            "timeout=300",
            "connect_timeout: 30",
            "TIMEOUT_SECONDS=120",
            "set timeout 60",
            "INFO: build completed successfully",
            "WARNING: slow query detected",
            "TASK [Install packages] *****",
            'ok: [controller] => {"msg": "done"}',
            "PLAY RECAP *** controller : ok=45 changed=12 failed=0",
            "normal log line with no errors",
            "",
        ],
    )
    def test_rejects_config_noise(self, text):
        assert not _BROAD_ERROR_PATTERN.search(text), f"Should NOT match: {text!r}"

    def test_killed_matches_oomkilled(self):
        assert _BROAD_ERROR_PATTERN.search("OOMKilled")
        assert _BROAD_ERROR_PATTERN.search("Process OOMKilled by kernel")

    def test_timed_out_requires_space(self):
        assert _BROAD_ERROR_PATTERN.search("timed out")
        assert not _BROAD_ERROR_PATTERN.search("timeout=300")
        assert not _BROAD_ERROR_PATTERN.search("TIMEOUT_SECONDS")


class TestGrepLogContextPattern:
    """grep_log_context with custom pattern parameter."""

    def test_default_pattern_unchanged(self):
        text = "line1\nfatal: something broke\nline3"
        blocks = grep_log_context(text)
        assert len(blocks) == 1
        assert any(line["match"] for line in blocks[0])

    def test_custom_pattern(self):
        text = "line1\nTraceback found here\nline3"
        blocks = grep_log_context(text, pattern=_BROAD_ERROR_PATTERN)
        assert len(blocks) == 1
        assert any(line["match"] for line in blocks[0])

    def test_custom_pattern_no_match(self):
        text = "line1\nnormal output\nline3"
        blocks = grep_log_context(text, pattern=_BROAD_ERROR_PATTERN)
        assert blocks == []

    def test_empty_string(self):
        assert grep_log_context("", pattern=_BROAD_ERROR_PATTERN) == []

    def test_max_blocks_cap(self):
        lines = [f"ERROR: failure {i}" for i in range(20)]
        text = "\n".join(["spacer"] * 10 + [lines[0]] + ["spacer"] * 10 + [lines[1]])
        blocks = grep_log_context(text, pattern=_BROAD_ERROR_PATTERN)
        assert len(blocks) <= 7


class TestReflectOnDiagnosis:
    """_reflect_on_diagnosis edge cases."""

    def test_log_text_none_no_crash(self):
        from mcp_zuul.classifier import Classification
        from mcp_zuul.tools._builds import _reflect_on_diagnosis

        c = Classification("UNKNOWN", "No data", "low", False)
        updated, reflection = _reflect_on_diagnosis(c, "FAILURE", None, [], [], [])
        assert updated.category == "UNKNOWN"
        assert reflection["reclassified"] is False
        assert reflection["broader_matches"] == 0

    def test_reclassified_false_when_unchanged(self):
        from mcp_zuul.classifier import Classification
        from mcp_zuul.tools._builds import _reflect_on_diagnosis

        c = Classification("UNKNOWN", "No data", "low", False)
        _updated, reflection = _reflect_on_diagnosis(
            c, "FAILURE", "normal output\nno errors\n", [], [], []
        )
        assert reflection["reclassified"] is False

    def test_confidence_rank_module_level(self):
        from mcp_zuul.tools import _builds

        assert hasattr(_builds, "_CONFIDENCE_RANK")
        assert _builds._CONFIDENCE_RANK == {"low": 1, "medium": 2, "high": 3}


@pytest.mark.parametrize(
    "text", ["", "\n", "\r\n\n", "a\rb\nc\r\nd\v\f\x1c\x1d\x1e\x85\u2028\u2029end"]
)
def test_log_iterator_matches_python_line_boundaries(text):
    from mcp_zuul.log_search import iter_log_lines

    assert list(iter_log_lines(text)) == text.splitlines()


def test_diagnosis_marks_matches_inside_last_context_then_stops():
    class CountingPattern:
        calls = 0

        def search(self, line):
            self.calls += 1
            return True

    pattern = CountingPattern()
    blocks = grep_log_context("error\n" * 100, context_lines=2, pattern=pattern)
    assert [row["n"] for row in blocks[0]] == list(range(1, 18))
    assert all(row["match"] for row in blocks[0])
    assert pattern.calls == 17


def test_nested_failures_keep_nearest_task_and_last_record(monkeypatch):
    import json
    from unittest.mock import Mock

    from mcp_zuul.parsers import extract_inner_failures

    decoder = Mock(wraps=json)
    monkeypatch.setattr("mcp_zuul.parsers.json", decoder)

    text = "\n".join(
        f'TASK [step {i}] ***\nfatal: [host-{i}]: FAILED! => {{"rc":{i}}}' for i in range(20)
    )
    failures = extract_inner_failures(text, max_failures=3)
    assert decoder.loads.call_count == 3
    assert [(failure["task"], failure["rc"]) for failure in failures] == [
        ("step 0", 0),
        ("step 1", 1),
        ("step 19", 19),
    ]
    assert extract_inner_failures(text, max_failures=0) is None


def test_unfinished_task_does_not_consume_later_headers():
    from mcp_zuul.parsers import extract_inner_failures

    text = "TASK [unfinished\nTASK [next] ***\nfatal: [node]: FAILED! => invalid"
    assert extract_inner_failures(text) == [{"host": "node", "task": "next", "raw": "invalid"}]


@pytest.mark.parametrize(
    "cmd", [["run", "x" * 500], {"arg": "x" * 500}, ["run", "ok"], {"arg": "ok"}]
)
def test_nested_failure_command_preview(cmd):
    import json

    from mcp_zuul.parsers import extract_inner_failures

    text = "fatal: [node]: FAILED! => " + json.dumps({"cmd": cmd})
    (failure,) = extract_inner_failures(text)
    rendered = json.dumps(cmd)
    assert failure["cmd"] == (cmd if len(rendered) <= 500 else rendered[:497] + "...")


def test_failed_task_and_invocation_share_command_preview():
    from mcp_zuul.parsers import parse_playbooks

    cmd = ["run", "x" * 4000]
    result = {"failed": True, "cmd": cmd, "invocation": {"module_args": {"cmd": cmd}}}
    play = {"tasks": [{"hosts": {"node": result}}]}
    _, failures = parse_playbooks([{"stats": {"node": {"failures": 1}}, "plays": [play]}])
    preview = failures[0]["cmd"]
    assert preview == failures[0]["invocation"]["cmd"]
    assert len(preview) == 4000
    assert preview.endswith("...")


@pytest.mark.parametrize("suffix", ["", " ", "    "])
def test_nested_yaml_failure_keeps_one_indented_field(suffix):
    from mcp_zuul.parsers import extract_inner_failures

    output = (
        "TASK [probe]\r\n"
        f"fatal: [node]: FAILED! =>{suffix}\r\n"
        "    api_found: true\r\n"
        "    changed: false\r\n"
    )
    assert extract_inner_failures(output) == [
        {"task": "probe", "host": "node", "raw": "api_found: true"}
    ]


@pytest.mark.parametrize("separator", ["", "unrelated", "    not a field", "changed: false"])
def test_nested_yaml_detail_does_not_cross_record_boundaries(separator):
    from mcp_zuul.parsers import extract_inner_failures

    output = (
        "TASK [one]\nfatal: [a]: FAILED! => \n"
        f"{separator}\n    changed: false\n"
        'TASK [two]\nfatal: [b]: FAILED! => {"rc": 1}\n    ignored: true\n'
    )
    assert extract_inner_failures(output) == [
        {"task": "one", "host": "a"},
        {"task": "two", "host": "b", "rc": 1},
    ]


def test_nested_yaml_detail_is_bounded_and_keeps_last_failure():
    from mcp_zuul.parsers import extract_inner_failures

    output = (
        'TASK [check]\nfatal: [first]: FAILED! => {"rc": 1}\n'
        "fatal: [last]: FAILED! => \n    msg: " + "x" * 100_000
    )
    assert extract_inner_failures(output, max_failures=1) == [
        {"task": "check", "host": "last", "raw": "msg: " + "x" * 495}
    ]
