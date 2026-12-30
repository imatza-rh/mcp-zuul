"""Verify the SQLite readiness decision independently of upstream availability."""

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest
from scripts import watch_sqlite
from scripts.sqlite_vendor import TARGETS
from scripts.watch_sqlite import confirmed, verify_control

from tests.test_sqlite_grype import IMAGE, empty_scan, finding, record
from tests.test_sqlite_vendor import feed, inventory

DB = "2026-12-30T06:20:26Z"
CPU = "x86_64"
FIX = "3.55.0-r1"


def control():
    return {
        "descriptor": {"db": {"status": {"valid": True, "built": DB}}},
        "matches": [
            {
                "vulnerability": {"id": cve},
                "relatedVulnerabilities": [],
                "artifact": {
                    "name": "sqlite-libs",
                    "type": "apk",
                    "architecture": CPU,
                    "version": "3.55.0-r0",
                },
            }
            for cve in TARGETS
        ],
    }


def test_affected_control_is_required():
    report = control()
    verify_control(report, CPU, DB)
    # The historical entry might switch to the advisory as its primary ID.
    match = report["matches"][0]
    match["relatedVulnerabilities"] = [match["vulnerability"]]
    match["vulnerability"] = {"id": "CGA-example"}
    verify_control(report, CPU, DB)
    for arch, db in [(CPU, "2026-12-31T06:20:26Z"), ("aarch64", DB)]:
        with pytest.raises(ValueError):
            verify_control(report, arch, db)
    report["matches"].pop()
    with pytest.raises(ValueError):
        verify_control(report, CPU, DB)


@pytest.mark.parametrize("source", ["grype", "wolfi"])
@pytest.mark.parametrize("evidence", [set(), {"3.55.0-r2"}, {"3.55.0-r0"}])
def test_both_sources_must_confirm_the_installed_fix(source, evidence):
    vendor = {cve: {FIX} for cve in TARGETS}
    grype = vendor.copy()
    assert confirmed(FIX, vendor, grype, set()) == TARGETS
    assert not confirmed("3.55.0-r0", vendor, grype, set())
    first, second = sorted(TARGETS)
    assert confirmed(FIX, vendor, grype, {first}) == {second}
    (vendor if source == "wolfi" else grype)[first] = evidence
    assert confirmed("3.55.1-r0", vendor, grype, set()) == {second}


@pytest.mark.parametrize(("code", "expected"), [(0, "ready"), (2, "waiting"), (1, "error")])
def test_probe_to_job_output(tmp_path, monkeypatch, code, expected):
    """Run the real parsers and output path, replacing just Docker, Grype and curl."""
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("GRYPE_ONLY_FIXED", "true")
    monkeypatch.setenv("GRYPE_DB_VALIDATE_BY_HASH_ON_START", "false")
    monkeypatch.setattr(watch_sqlite, "runtime", lambda *_: ("oci-archive:local.tar", IMAGE))
    aliases = ["GHSA-p39x-cf59-8p6v", "CGA-hf7m-pgj4-rxh7"]
    calls = []

    def run(args, **kwargs):
        if args[0] == "curl":
            assert args[-1] == "https://packages.wolfi.dev/os/security.json"
            return subprocess.CompletedProcess(
                args, 0, json.dumps(feed(sqlite={FIX: aliases})).encode()
            )
        assert args[0] == "grype"
        assert not kwargs["env"].get("GRYPE_ONLY_FIXED")
        assert kwargs["env"]["GRYPE_DB_VALIDATE_BY_HASH_ON_START"] == "true"
        if args[-2:] == ["db", "update"]:
            calls.append("update")
            return subprocess.CompletedProcess(args, 0)
        assert kwargs["env"]["GRYPE_DB_AUTO_UPDATE"] == "false"
        if "search" in args:
            calls.append("search")
            return subprocess.CompletedProcess(
                args, 0, json.dumps([record(key, FIX) for key in aliases]).encode()
            )
        assert args[3:5] == ["--fail-on", "high"]
        dest = Path(args[args.index("-o") + 1].removeprefix("json="))
        if "--add-cpes-if-none" in args:
            calls.append("control")
            assert "sqlite-libs@3.55.0-r0?arch=x86_64" in args[-1]
            dest.write_text(json.dumps(control()))
            return subprocess.CompletedProcess(args, 2)
        calls.append("image")
        assert args[-1] == "oci-archive:local.tar"
        report = empty_scan()
        if code == 2:
            report["matches"] = [finding(sorted(TARGETS)[0])]
        dest.write_text(json.dumps(report))
        Path(args[-2].removeprefix("cyclonedx-json=")).write_text(json.dumps(inventory()))
        return subprocess.CompletedProcess(args, code)

    monkeypatch.setattr(subprocess, "run", run)
    if expected == "error":
        with pytest.raises(subprocess.CalledProcessError):
            watch_sqlite.probe("amd64", tmp_path)
        assert not output.exists()
    else:
        watch_sqlite.probe("amd64", tmp_path)
        assert calls == ["update", "image", "control", "search"]
        assert output.read_text().splitlines() == [
            f"status={expected}",
            f"version={FIX}",
            f"db={DB}",
        ]


@pytest.mark.parametrize("layout", ["oci-archive", "docker-archive", "patched"])
def test_runtime_exports_only_fresh_vendor_stage(monkeypatch, tmp_path, layout):
    labels = (
        {"io.github.imatza-rh.mcp-zuul.sqlite-backports": "local"} if layout == "patched" else {}
    )
    config = json.dumps({"config": {"Labels": labels}}).encode()
    digest = "sha256:" + hashlib.sha256(config).hexdigest()

    def docker(args, *, check):
        assert check and args[0] == "docker"
        if args[1] == "build":
            assert "--no-cache" in args and "--pull" in args
            assert args[args.index("--file") + 1] == "scripts/wolfi.Dockerfile"
            probe = (Path(__file__).parents[1] / "scripts/wolfi.Dockerfile").read_text()
            assert "cgr.dev/chainguard/wolfi-base:latest@sha256:" in probe
            assert "apk upgrade --no-cache" in probe
            assert args[args.index("--target") + 1] == "runtime"
            assert args[args.index("--platform") + 1] == "linux/arm64"
            args[args.index("--iidfile") + 1].write_text(digest)
            return
        assert args[1:4] == ["image", "save", "--output"] and args[-1] == digest
        members = {"manifest.json": b'[{"Config":"config.json"}]', "config.json": config}
        if layout == "oci-archive":
            members["oci-layout"] = b"{}"
        with tarfile.open(args[4], "w") as tar:
            for name, content in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))

    monkeypatch.setattr(subprocess, "run", docker)
    if layout == "patched":
        with pytest.raises(ValueError, match="before local backports"):
            watch_sqlite.runtime("arm64", tmp_path)
    else:
        assert watch_sqlite.runtime("arm64", tmp_path) == (f"{layout}:{tmp_path}/image.tar", digest)
