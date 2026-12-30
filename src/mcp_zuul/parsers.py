"""Ansible job-output.json parsing and log text analysis.

Pure functions that extract structured failure data from Zuul build
artifacts. No I/O - callers fetch the data, parsers transform it.
"""

import json
import re

from .helpers import clean, strip_ansi
from .log_search import LogPattern, iter_log_lines, search_log

__all__ = [
    "_BROAD_ERROR_PATTERN",
    "_extract_errors",
    "_extract_inner_failures",
    "_extract_inner_recap",
    "_grep_log_context",
    "_parse_playbooks",
    "_parse_rescued_count",
    "_smart_truncate",
    "extract_errors",
    "extract_inner_failures",
    "extract_inner_recap",
    "grep_log_context",
    "parse_playbooks",
    "parse_rescued_count",
    "smart_truncate",
]

_FATAL_PATTERN = re.compile(r"fatal:|FAILED!", re.IGNORECASE)
_PLAY_RECAP_RE = re.compile(r"PLAY RECAP \*+")
_GENERIC_MSGS = frozenset({"non-zero return code", "MODULE FAILURE"})
_ERROR_EXTRACT_RE = re.compile(
    # Check the host prefix without including arbitrary whitespace in the excerpt.
    r"fatal:(?=\s*\[)|level=error msg=|FAILED!|Error:|error\]:",
    re.IGNORECASE,
)
_ANSIBLE_FIELD_RE = re.compile(r"^[ \t]+([A-Za-z_][\w.-]*:[ \t].*)")
# Matches: fatal: [host]: FAILED! => {json...}
_ANSIBLE_FATAL_RE = re.compile(
    r"^fatal:\s*\[([^\]]+)\](?:\s*->\s*[^\]]*\])?\s*:\s*FAILED!\s*=>\s*(.*)",
)
# Matches: TASK [role : name] ***
_ANSIBLE_TASK_RE = re.compile(r"^TASK\s*\[([^\]]+)\]")


def smart_truncate(text: str, max_size: int = 4000, *, _pre_stripped: bool = False) -> str | None:
    """Truncate long text keeping head and tail so failures are visible.

    Short text (<= max_size) is returned as-is.  For long text, keeps a
    small head (shows what ran) and a larger tail (shows the failure).
    """
    if not text:
        return None
    if not _pre_stripped:
        text = strip_ansi(text)
    if len(text) <= max_size:
        return text or None
    head = max_size // 4
    # Separator: "\n\n[... N chars omitted ...]\n\n" is ~32-37 chars; 64 is a safe ceiling
    tail = max(1, max_size - head - 64)
    mid = len(text) - head - tail
    return f"{text[:head]}\n\n[... {mid} chars omitted ...]\n\n{text[-tail:]}"


def extract_inner_recap(text: str, *, _pre_stripped: bool = False) -> str | None:
    """Extract the last PLAY RECAP block from embedded ansible output.

    For container exec tasks (podman_container_exec, command running
    ansible-playbook), the stdout contains a nested ansible run.  The
    PLAY RECAP at the end reveals which hosts failed.  Returns the last
    RECAP block found, or None.
    """
    if not text or "PLAY RECAP" not in text:
        return None
    cleaned = text if _pre_stripped else strip_ansi(text)
    recap: list[str] = []
    collecting = False
    for line in iter_log_lines(cleaned):
        if _PLAY_RECAP_RE.search(line):
            recap = [line[:500]]
            collecting = True
        elif collecting and len(recap) < 20:
            if line.strip():
                # Preserve counters at the end of long host records.
                recap.append(smart_truncate(line, 500, _pre_stripped=True) or "")
            else:
                collecting = False
    return "\n".join(recap) or None


_RESCUED_RE = re.compile(r"rescued=(\d{1,18})(?!\d)")


def parse_rescued_count(inner_recap: str | None) -> int:
    """Extract ``rescued=N`` count from a PLAY RECAP string."""
    if not inner_recap:
        return 0
    m = _RESCUED_RE.search(inner_recap)
    return int(m.group(1)) if m else 0


def _bounded_field(value: object, max_size: int) -> object:
    """Keep short fields intact and stop rendering containers at the preview limit."""
    if isinstance(value, str):
        chunks = iter((value,))
    elif isinstance(value, (dict, list)):
        chunks = json.JSONEncoder(ensure_ascii=False).iterencode(value)
    else:
        return value

    preview = ""
    for chunk in chunks:
        remaining = max_size - len(preview)
        if len(chunk) > remaining:
            preview += chunk[:remaining]
            return preview[: max(0, max_size - 3)] + "..."[:max_size]
        preview += chunk
    return value


def extract_inner_failures(
    text: str, *, max_failures: int = 5, _pre_stripped: bool = False
) -> list[dict] | None:
    """Extract structured failure data from nested Ansible output.

    Parses ``fatal: [host]: FAILED! => {json}`` blocks from embedded
    ansible-playbook stdout. For each block, extracts host, task name
    (from the nearest preceding TASK header), msg, rc, cmd, and a
    truncated stderr excerpt. For YAML output, keep only the first
    indented field immediately following an empty failure header.

    Called when inner_recap shows failures but the full stdout would be
    lost to truncation. Returns None if no fatal blocks found.
    """
    if not text or max_failures < 1:
        return None
    cleaned = text if _pre_stripped else strip_ansi(text)
    if "FAILED!" not in cleaned:
        return None

    # Keep only the first few records and the last (often the root cause).
    # Match one line at a time so an unfinished header cannot span tasks.
    task_name = ""
    records: list[tuple[str, str, str]] = []
    expect_detail = False
    for line in iter_log_lines(cleaned):
        if expect_detail:
            # Ansible's YAML callback puts the first field below an empty
            # failure header. Never search past the immediately following line.
            expect_detail = False
            if detail := _ANSIBLE_FIELD_RE.match(line, 0, 1024):
                task_label, host, _ = records[-1]
                records[-1] = (task_label, host, detail.group(1).strip()[:500])
                continue
        if task := _ANSIBLE_TASK_RE.match(line):
            task_name = task.group(1)[:500]
        elif failure := _ANSIBLE_FATAL_RE.match(line):
            if len(records) == max_failures:
                records.pop()
            payload = failure.group(2).strip()
            expect_detail = not payload
            records.append((task_name, failure.group(1)[:500], payload))

    # Only decode JSON for records we will return.
    entries: list[dict] = []
    for task_name, host, json_str in records:
        entry: dict = {"host": host, "task": task_name}
        try:
            data = json.loads(json_str)
            if isinstance(data, dict):
                for key in ("msg", "rc", "cmd"):
                    if key in data and data[key] is not None:
                        entry[key] = _bounded_field(data[key], 500)
                stderr = data.get("stderr", "")
                if isinstance(stderr, str) and stderr:
                    entry["stderr_excerpt"] = stderr[:500]
        except (ValueError, RecursionError):
            entry["raw"] = json_str[:500]
        entries.append(clean(entry))
    return entries or None


def extract_errors(text: str, *, max_errors: int = 5, context_chars: int = 200) -> list[str] | None:
    """Extract error-bearing lines from text with surrounding context.

    Scans the full text for error patterns (fatal, FAILED, level=error)
    and returns matching lines with context. Designed to be called on the
    full stdout/stderr BEFORE smart_truncate discards the middle section.

    Returns None if no errors found (so clean() strips the field).
    """
    if not text or len(text) <= 4000:
        # Short text won't be truncated — no need to extract
        return None
    matches: list[str] = []
    for m in _ERROR_EXTRACT_RE.finditer(text):
        if len(matches) >= max_errors:
            break
        start = text.rfind("\n", max(0, m.start() - context_chars), m.start())
        start = start + 1 if start >= 0 else max(0, m.start() - context_chars)
        end = text.find("\n", m.end(), m.end() + context_chars)
        end = end if end >= 0 else min(len(text), m.end() + context_chars)
        snippet = text[start:end].strip()
        if snippet and snippet not in matches:
            matches.append(snippet)
    return matches or None


def _truncate_invocation(module_args: dict | None, max_size: int = 4000) -> dict | None:
    """Extract replay-relevant fields from module invocation args, with size cap."""
    if not module_args or not isinstance(module_args, dict):
        return None
    relevant_keys = ("target", "chdir", "params", "cmd", "creates", "removes")
    relevant = {
        k: _bounded_field(v, max_size)
        for k, v in module_args.items()
        if k in relevant_keys and v is not None
    }
    return relevant or None


def parse_playbooks(data: list) -> tuple[list[dict], list[dict]]:
    """Parse job-output.json into playbook summaries and failed task details.

    Returns (playbooks, failed_tasks). Passing playbooks are compact;
    failed playbooks include stats and full path.
    """
    _MAX_FAILED_TASKS = 50
    playbooks: list[dict] = []
    failed_tasks: list[dict] = []
    for pb in data:
        phase = pb.get("phase", "")
        playbook = pb.get("playbook", "")
        stats = pb.get("stats", {})
        has_failure = any(isinstance(s, dict) and s.get("failures", 0) > 0 for s in stats.values())

        if has_failure:
            pb_summary = clean(
                {
                    "phase": phase,
                    "playbook": playbook.split("/")[-1] if "/" in playbook else playbook,
                    "playbook_full": playbook,
                    "failed": True,
                    "stats": stats,
                }
            )
        else:
            pb_summary = {
                "phase": phase,
                "playbook": playbook.split("/")[-1] if "/" in playbook else playbook,
                "failed": False,
            }
        playbooks.append(pb_summary)

        if has_failure and len(failed_tasks) < _MAX_FAILED_TASKS:
            for play in pb.get("plays", []):
                for task in play.get("tasks", []):
                    if len(failed_tasks) >= _MAX_FAILED_TASKS:
                        break
                    task_info = task.get("task", {})
                    task_name = task_info.get("name", "")
                    for host, res in task.get("hosts", {}).items():
                        if len(failed_tasks) >= _MAX_FAILED_TASKS:
                            break
                        if not isinstance(res, dict):
                            continue
                        if res.get("failed"):
                            # Strip ANSI once per field, reuse for truncate + recap
                            raw_stdout = strip_ansi(str(res.get("stdout", "")))
                            raw_stderr = strip_ansi(str(res.get("stderr", "")))
                            raw_msg = strip_ansi(str(res.get("msg", "")))
                            # Extract errors from full text BEFORE truncation
                            # so patterns in the middle (lost by smart_truncate) are preserved.
                            # Check both stdout and stderr — stdout errors alone may be
                            # false positives while stderr has the real root cause.
                            stdout_errs = extract_errors(raw_stdout) or []
                            stderr_errs = extract_errors(raw_stderr) or []
                            extracted = (stdout_errs + stderr_errs)[:5] or None
                            # Suppress generic msg when stderr has the real error
                            msg = smart_truncate(raw_msg, _pre_stripped=True)
                            if msg and raw_stderr and msg in _GENERIC_MSGS:
                                msg = None
                            inner_recap = extract_inner_recap(raw_stdout, _pre_stripped=True)
                            inner_failures = None
                            rescued_count = 0
                            if (
                                inner_recap
                                and "failed=" in inner_recap
                                and re.search(r"failed=[1-9]", inner_recap)
                            ):
                                inner_failures = extract_inner_failures(
                                    raw_stdout, _pre_stripped=True
                                )
                                rescued_count = parse_rescued_count(inner_recap)
                            invocation = res.get("invocation")
                            ft = clean(
                                {
                                    "phase": phase or None,
                                    "task": task_name,
                                    "host": host,
                                    "msg": msg,
                                    "rc": res.get("rc"),
                                    "cmd": _bounded_field(res.get("cmd"), 4000),
                                    "stderr": smart_truncate(raw_stderr, _pre_stripped=True),
                                    "stdout": smart_truncate(raw_stdout, _pre_stripped=True),
                                    "extracted_errors": extracted,
                                    "inner_recap": inner_recap,
                                    "inner_failures": inner_failures,
                                    "rescued_count": rescued_count or None,
                                    "invocation": _truncate_invocation(
                                        invocation.get("module_args")
                                        if isinstance(invocation, dict)
                                        else None
                                    ),
                                }
                            )
                            failed_tasks.append(ft)
    return playbooks, failed_tasks


_BROAD_ERROR_PATTERN = LogPattern(
    r"Traceback|Exception:|ERROR\b|\btimed\s+out\b|\bassert\b.*?\bfail"
    r"|segfault|SIGKILL|killed|\bpanic\b",
)


def _matches_fatal(line: str) -> bool:
    # Bound the lowercase copy and preserve Unicode IGNORECASE semantics.
    if len(line) <= 1024 and line.isascii():
        folded = line.lower()
        return "fatal:" in folded or "failed!" in folded
    return _FATAL_PATTERN.search(line) is not None


def grep_log_context(
    text: str, *, context_lines: int = 3, pattern: re.Pattern[str] | LogPattern | None = None
) -> list[list[dict]]:
    """Return context around the first error lines for automatic diagnosis."""
    return search_log(
        iter_log_lines(text),
        pattern.search if pattern is not None else _matches_fatal,
        context=max(0, min(context_lines, 10)),
        limit=15,
        display=lambda line: line[:300],
        max_blocks=7,
    ).blocks


# Backward-compatible aliases (tests and tools import underscore-prefixed names)
_smart_truncate = smart_truncate
_extract_inner_recap = extract_inner_recap
_parse_rescued_count = parse_rescued_count
_extract_errors = extract_errors
_extract_inner_failures = extract_inner_failures
_parse_playbooks = parse_playbooks
_grep_log_context = grep_log_context
