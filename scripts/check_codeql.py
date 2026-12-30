"""Apply local merge policy to CodeQL SARIF. Never echo source or alert messages."""

import argparse
import json
import math
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

# CodeQL reports CWE tags as external/cwe/cwe-NNN. These families matter
# even below 7.0 for a service accepting user queries and remote artifacts.
# fmt: off
SENSITIVE = {
    # Untrusted input, traversal, injection, unsafe deserialization and SSRF.
    20, 22, 23, 36, 73, 74, 77, 78, 79, 89, 94, 95, 113, 116, 352, 502, 601, 611, 730, 918,
    # Authentication, authorization, credentials and disclosure.
    200, 201, 209, 259, 269, 284, 285, 287, 295, 306, 307, 312, 319, 321, 522, 532, 598, 614,
    639, 798, 862, 863, 1004,
    # Resource exhaustion, including expensive regex matching.
    400, 409, 674, 770, 772, 776, 789, 835, 1333,
}
# fmt: on


def exceptions(path: Path | None, today: date) -> set[tuple[str, str]]:
    if path is None:
        return set()
    entries = json.loads(path.read_text())
    if not isinstance(entries, list):
        raise ValueError("Expected a list of exceptions")
    allowed = set()
    for entry in entries:
        if set(entry) != {"rule", "path", "reason", "expires"} or not all(
            isinstance(v, str) and v.strip() for v in entry.values()
        ):
            raise ValueError("Invalid exception")
        rule, filename = entry["rule"], entry["path"]
        if (
            any(c in rule + filename for c in "*?[]")
            or filename.startswith("/")
            or ".." in filename.split("/")
            or date.fromisoformat(entry["expires"]) <= today
            or (rule, filename) in allowed
        ):
            raise ValueError("Invalid, duplicate or expired exception")
        allowed.add((rule, filename))
    return allowed


def blocks(rule: dict, result: dict, allowed: set[tuple[str, str]]) -> bool:
    props = rule.get("properties", {})
    tags = props.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("Invalid rule tags")
    if "security-severity" not in props and "security" not in tags:
        return False  # Non-security quality diagnostics are still visible on GitHub.
    score = float(str(props.get("security-severity", "")))
    if not 0 <= score <= 10 or not math.isfinite(score):
        raise ValueError("Invalid security severity")
    cwes = {int(m[1]) for tag in tags if (m := re.fullmatch(r"external/cwe/cwe-(\d+)", tag))}
    blocking = score >= 7 or (score >= 4 and bool(cwes & SENSITIVE))
    if blocking and score < 7 and allowed:
        locations = result.get("locations", [])
        if len(locations) == 1:
            uri = locations[0]["physicalLocation"]["artifactLocation"]["uri"]
            if (rule["id"], uri) in allowed:
                print("EXEMPT", rule["id"], score)
                return False
    print("BLOCK" if blocking else "REPORT", rule["id"], score)
    return blocking


def check(directory: Path, policy: Path | None, today: date) -> int:
    allowed = exceptions(policy, today)
    files = sorted(directory.glob("*.sarif"))
    if not files:
        raise ValueError("Missing CodeQL output")
    failed = False
    for path in files:
        runs = json.loads(path.read_text())["runs"]
        if not isinstance(runs, list) or not runs:
            raise ValueError("No runs")
        for run in runs:
            tool = run["tool"]
            if tool["driver"]["name"] != "CodeQL" or any(
                inv["executionSuccessful"] is not True for inv in run.get("invocations", [])
            ):
                raise ValueError("Unsuccessful CodeQL run")
            rules = {}
            for component in [tool["driver"], *tool.get("extensions", [])]:
                for rule in component.get("rules", []):
                    if rules.setdefault(rule["id"], rule) != rule:
                        raise ValueError("Conflicting rule metadata")
            if not rules or not isinstance(run["results"], list):
                raise ValueError("Incomplete CodeQL report")
            for result in run["results"]:
                reference = result.get("rule", {}).get("id")
                rule_id = result.get("ruleId", reference)
                if reference is not None and rule_id != reference:
                    raise ValueError("Conflicting rule IDs")
                rule = rules.get(rule_id)
                if rule is None:
                    raise ValueError("Missing rule metadata")
                failed |= blocks(rule, result, allowed)
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("--exceptions", type=Path)
    args = parser.parse_args()
    try:
        sys.exit(check(args.reports, args.exceptions, datetime.now(UTC).date()))
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        sys.exit("Security check failed. Verify the CodeQL reports and exception expiry dates.")
