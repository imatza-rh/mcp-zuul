"""Policy decisions on small, synthetic CodeQL reports. No scanner or network required."""

import json
from datetime import date

import pytest
from scripts.check_codeql import check

TODAY = date(2026, 4, 10)
PATH = "src/mcp_zuul/tools/_logs.py"
RULE = "py/regex-injection"


def report(score="6.5", cwe="1333", name=RULE):
    rule = {
        "id": name,
        "properties": {"tags": ["security", f"external/cwe/cwe-{cwe}"], "security-severity": score},
    }
    result = {
        "ruleId": name,
        "locations": [{"physicalLocation": {"artifactLocation": {"uri": PATH}}}],
        "message": {"text": "private marker"},
    }
    run = {
        "tool": {"driver": {"name": "CodeQL"}, "extensions": [{"rules": [rule]}]},
        "results": [result],
    }
    return {"runs": [run]}


def evaluate(tmp_path, data, exceptions=()):
    (tmp_path / "python.sarif").write_text(json.dumps(data))
    policy = tmp_path / "exceptions.json"
    policy.write_text(json.dumps(exceptions))
    return check(tmp_path, policy, TODAY)


@pytest.mark.parametrize("score", ["7.0", "9.9", 10])
def test_high_and_critical_always_block(tmp_path, score):
    assert evaluate(tmp_path, report(score, "999", "actions/check")) == 1


@pytest.mark.parametrize("cwe", ["079", "89", "287", "400", "532", "770", "918", "1333"])
def test_sensitive_medium_blocks_without_exposing_messages(tmp_path, capsys, cwe):
    assert evaluate(tmp_path, report("4.0", cwe, "py/sensitive")) == 1
    assert "private marker" not in capsys.readouterr().out


def test_lower_risks_are_reported(tmp_path, capsys):
    assert evaluate(tmp_path, report("3.9", "1333", "py/low")) == 0
    assert evaluate(tmp_path, report("6.9", "999", "py/other")) == 0
    output = capsys.readouterr().out
    assert "py/low" in output and "py/other" in output


def test_driver_rules_and_multiple_result_files(tmp_path):
    data = report()
    tool = data["runs"][0]["tool"]
    tool["driver"]["rules"] = tool.pop("extensions")[0]["rules"]
    (tmp_path / "actions.sarif").write_text(json.dumps(data))
    empty = report()
    empty["runs"][0]["results"] = []
    assert evaluate(tmp_path, empty) == 1


def waiver(**changes):
    return dict(
        {"rule": RULE, "path": PATH, "reason": "Synthetic test fixture", "expires": "2026-04-11"},
        **changes,
    )


def test_exception_applies_only_to_exact_medium_location(tmp_path):
    assert evaluate(tmp_path, report(), [waiver()]) == 0
    assert evaluate(tmp_path, report(), [waiver(rule="py/different")]) == 1
    assert evaluate(tmp_path, report(), [waiver(path="another.py")]) == 1
    assert evaluate(tmp_path, report("7.5"), [waiver()]) == 1


@pytest.mark.parametrize(
    "entry", [waiver(reason=" "), waiver(expires="2026-04-10"), waiver(path="*")]
)
def test_expired_or_invalid_exception_always_fails(tmp_path, entry):
    with pytest.raises(ValueError):
        evaluate(tmp_path, report("2.5"), [entry])


@pytest.mark.parametrize("score", ["NaN", "inf", "bad", -1, 11, None])
def test_invalid_security_score_is_an_error(tmp_path, score):
    with pytest.raises(ValueError):
        evaluate(tmp_path, report(score))


def test_incomplete_scan_is_not_a_pass(tmp_path):
    with pytest.raises(ValueError):
        check(tmp_path, None, TODAY)
    with pytest.raises(ValueError):
        evaluate(tmp_path, {"runs": []})
    data = report()
    data["runs"][0]["invocations"] = [{"executionSuccessful": False}]
    with pytest.raises(ValueError):
        evaluate(tmp_path, data)
    data = report()
    data["runs"][0]["tool"]["extensions"] = []
    with pytest.raises(ValueError):
        evaluate(tmp_path, data)


def test_conflicting_extension_metadata_cannot_hide_a_high_alert(tmp_path):
    data = report("9.0")
    run = data["runs"][0]
    run["results"][0]["rule"] = {"id": RULE, "toolComponent": {"index": 0}}
    run["tool"]["extensions"].append({"rules": [{"id": RULE}]})
    with pytest.raises(ValueError):
        evaluate(tmp_path, data)


def test_reference_without_legacy_id_and_conflicting_ids(tmp_path):
    data = report()
    result = data["runs"][0]["results"][0]
    result["rule"] = {"id": result.pop("ruleId"), "toolComponent": {"index": 0}}
    assert evaluate(tmp_path, data) == 1
    result["ruleId"] = "different"
    with pytest.raises(ValueError):
        evaluate(tmp_path, data)


def test_invalid_invocation_flag_fails_closed(tmp_path):
    data = report()
    data["runs"][0]["results"] = []
    data["runs"][0]["invocations"] = [{"executionSuccessful": "false"}]
    with pytest.raises(ValueError):
        evaluate(tmp_path, data)


def test_successful_scan_without_alerts(tmp_path):
    data = report()
    data["runs"][0]["results"] = []
    data["runs"][0]["invocations"] = [{"executionSuccessful": True}]
    assert evaluate(tmp_path, data) == 0
