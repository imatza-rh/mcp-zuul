"""Exercise the checkout-free readiness and notification steps offline."""

import json
import runpy
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/sqlite-watch.yml"
REPO = "imatza-rh/mcp-zuul"
BOT = {"login": "github-actions[bot]"}


def step(job):
    # Each job ends with a single isolated Python step. No YAML dependency.
    text = WORKFLOW.read_text().split(f"\n  {job}:\n", 1)[1].split("\n  notify:", 1)[0]
    return dedent(text.split("shell: python3 -I {0}\n", 1)[1].split("run: |\n", 1)[1])


@pytest.mark.parametrize(
    ("arch", "change", "expected"),
    [
        ("amd64", {}, "ready"),
        ("arm64", {"db": "2026-12-30T06:20:26+00:00"}, "ready"),
        ("amd64", {"status": "waiting"}, "waiting"),
        ("arm64", {"status": "waiting"}, "waiting"),
        ("arm64", {"version": "3.55.0.1-r0"}, "waiting"),
        ("amd64", {"db": "2026-12-31T06:20:26Z"}, "waiting"),
        ("arm64", {"db": "2026-12-30T06:20:26.000000001Z"}, "waiting"),
        ("amd64", {"result": "failure"}, "error"),
        ("arm64", {"result": "skipped"}, "error"),
        ("arm64", {"status": ""}, "error"),
        ("arm64", {"outputs": {}}, "error"),
        ("amd64", {"version": "3.55.0-r1\n::notice::invalid"}, "error"),
        ("arm64", {"db": "2026-02-31T06:20:26Z"}, "error"),
    ],
)
def test_sqlite_watch_summary(tmp_path, arch, change, expected):
    jobs = {
        cpu: {
            "result": "success",
            "outputs": {"status": "ready", "version": "3.55.0-r1", "db": "2026-12-30T06:20:26Z"},
        }
        for cpu in ("amd64", "arm64")
    }
    if "result" in change or "outputs" in change:
        jobs[arch].update(change)
    else:
        jobs[arch]["outputs"].update(change)

    summary = tmp_path / "summary"
    output = tmp_path / "output"
    result = subprocess.run(
        [sys.executable, "-I", "-"],
        input=step("summary"),
        text=True,
        capture_output=True,
        env={
            "PROBES": json.dumps(jobs),
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_OUTPUT": str(output),
        },
    )
    assert (result.returncode != 0) == (expected == "error"), result.stderr
    assert "::notice::" not in result.stdout
    if expected == "ready":
        assert output.read_text() == "version=3.55.0-r1\n"
    else:
        assert not output.exists()
    if expected != "error":
        content = summary.read_text()
        assert ("ready for manual review" in content) == (expected == "ready")
        assert ("Waiting" in content) == (expected == "waiting")


def test_only_scheduled_ready_results_can_notify():
    probes, notify = WORKFLOW.read_text().split("\n  notify:\n")
    assert "issues: write" not in probes and "GH_TOKEN" not in probes
    assert "version: ${{ steps.decision.outputs.version }}" in probes
    assert "id: decision" in probes
    assert "needs: summary" in notify
    assert " ".join(notify.split("if: >-")[1].split("runs-on:")[0].split()) == (
        f"github.event_name == 'schedule' && github.repository == '{REPO}' && "
        "needs.summary.result == 'success' && needs.summary.outputs.version != ''"
    )
    assert "permissions:\n      issues: write\n" in notify
    assert "group: sqlite-fixes-notification\n      cancel-in-progress: false" in notify
    assert "VERSION: ${{ needs.summary.outputs.version }}" in notify
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in notify
    assert "uses:" not in notify and "contents:" not in notify
    assert "${{" not in step("notify")


@pytest.fixture
def notifier(tmp_path, monkeypatch):
    script = tmp_path / "notify.py"
    script.write_text(step("notify"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("VERSION", "3.55.0-r1")
    posts = []

    def run(pages, *, fail=None):
        def fake_gh(args, *, check, input=None, **kwargs):
            assert args[:2] == ["gh", "api"] and check
            endpoint = f"repos/{REPO}/issues"
            if input is None:
                assert "--paginate" in args and "--slurp" in args
                assert endpoint + "?state=all&per_page=100" in args
                result = pages
                method = "GET"
            else:
                assert "POST" in args and endpoint in args and "--input" in args
                posts.append(json.loads(input))
                result = {"number": 71}
                method = "POST"
            if method == fail:
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))

        monkeypatch.setattr(subprocess, "run", fake_gh)
        runpy.run_path(str(script))

    return run, posts


def test_notify_once_even_after_close_or_version_change(notifier, monkeypatch, tmp_path):
    run, posts = notifier
    run([[]])
    (alert,) = posts
    assert "CVE-2026-154739" in alert["title"] and "CVE-2026-154740" in alert["title"]
    assert alert["body"].count("@imatza-rh") == 1
    assert "backport" not in alert["body"]
    assert f"https://github.com/{REPO}/actions/runs/123/attempts/2" in alert["body"]
    assert "3.55.0-r1" in alert["body"] and "AMD64" in alert["body"] and "ARM64" in alert["body"]
    existing = dict(alert, number=71, state="open", user=BOT)
    run([[existing]])
    monkeypatch.setenv("VERSION", "3.56.0-r0")
    run(
        [
            [dict(existing, number=70, pull_request={})],
            [dict(existing, state="closed", title="Edited")],
        ]
    )
    run([[dict(existing, body=None)]])
    assert len(posts) == 1
    assert (tmp_path / "summary").read_text().splitlines() == [
        f"[SQLite review #71](https://github.com/{REPO}/issues/71)"
    ] * 4


def test_untrusted_issue_or_bot_pull_request_cannot_silence_alert(notifier):
    run, posts = notifier
    run([[]])
    alert = posts.pop()
    run([[dict(alert, user={"login": "other"}), dict(alert, user=BOT, pull_request={})]])
    assert posts == [alert]


@pytest.mark.parametrize("pages", [[], None, [{}], [[{}]], [[{"user": {}}]]])
def test_incomplete_lookup_never_creates_issue(notifier, pages):
    run, posts = notifier
    with pytest.raises((ValueError, KeyError, SystemExit)):
        run(pages)
    assert not posts


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_api_failure_is_visible_without_retrying_write(notifier, method):
    run, posts = notifier
    with pytest.raises(subprocess.CalledProcessError):
        run([[]], fail=method)
    assert len(posts) == (1 if method == "POST" else 0)
    if method == "POST":
        # The server may have saved the issue before the response was lost.
        run([[dict(posts[0], user=BOT, number=71)]])
        assert len(posts) == 1


def test_invalid_version_cannot_inject_mentions(notifier, monkeypatch):
    run, posts = notifier
    monkeypatch.setenv("VERSION", "3.55.0-r1\n@other")
    with pytest.raises((ValueError, SystemExit)):
        run([[]])
    assert not posts
