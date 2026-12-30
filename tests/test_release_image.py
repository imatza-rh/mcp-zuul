"""The tag workflow must scan the exact multi-platform index before publishing."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_image_scan import control, evidence

ROOT = Path(__file__).resolve().parents[1]
CPUS = ("amd64", "arm64")


def test_release_permissions_and_artifact_handoff():
    workflow = (ROOT / ".github/workflows/docker.yml").read_text()
    build, publish = workflow.split("\n  publish:\n")
    assert "push: true" not in build and "write" not in build
    assert "type=oci,dest=" in build and "platforms: linux/amd64,linux/arm64" in build
    assert "sbom: true" in build and "provenance: mode=max" in build
    assert build.index("scripts/check_release.sh") < build.index("actions/upload-artifact@")
    assert "needs: build" in publish and "actions/checkout" not in publish
    assert "artifact-ids: ${{ needs.build.outputs.artifact }}" in publish
    assert "digest-mismatch: error" in publish
    assert publish.index("sha256sum --check") < publish.index("docker/login-action@")
    assert "skopeo copy --all --preserve-digests" in publish
    assert "subject-digest: ${{ needs.build.outputs.digest }}" in publish


@pytest.mark.skipif(
    not shutil.which("jq") or not shutil.which("sha256sum"), reason="Linux CI tools"
)
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("clean", 0),
        ("xml-finding", 2),
        ("xml-error", 8),
        ("wrong-db", 1),
        ("wrong-feed", 1),
        ("missing-cve", 1),
        ("wrong-fix", 1),
        ("undetected", 1),
        ("amd64", 2),
        ("arm64", 2),
        ("high-old-sqlite", 2),
        ("wrong-cpu", 1),
        ("wrong-image", 1),
        ("bad-db", 1),
        ("missing-bom", 1),
        ("wrong-os", 1),
        ("missing-sqlite", 1),
        ("ignored-sqlite", 1),
        ("mixed-bom", 1),
        ("filtered", 1),
        ("missing", 1),
        ("extra", 1),
        ("stale-index", 1),
        ("db-error", 9),
        ("scan-error", 7),
    ],
)
def test_release_gate(tmp_path, scenario, expected):
    manifests = [
        {
            "digest": "sha256:" + hashlib.sha256(cpu.encode()).hexdigest(),
            "platform": {"architecture": cpu, "os": "linux"},
        }
        for cpu in CPUS
    ]
    if scenario == "missing":
        manifests.pop()
    if scenario == "extra":
        manifests.append({"platform": {"architecture": "s390x", "os": "linux"}})
    manifests.append(
        {
            "platform": {"architecture": "unknown", "os": "unknown"},
            "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
        }
    )
    for cpu in CPUS:
        digest = "sha256:" + hashlib.sha256(cpu.encode()).hexdigest()
        report, bom = evidence(
            cpu, digest, scenario == cpu or (scenario == "high-old-sqlite" and cpu == "amd64")
        )
        if scenario == "high-old-sqlite" and cpu == "amd64":
            bom["components"][0]["version"] = "3.46.1-7.el10_3"
        if scenario == "wrong-image":
            report["source"]["target"]["manifestDigest"] = "sha256:" + "2" * 64
        if scenario == "wrong-cpu":
            report["source"]["target"]["architecture"] = "amd64"
        if scenario == "bad-db":
            report["descriptor"]["db"]["status"]["valid"] = False
        if scenario == "filtered":
            report["descriptor"]["configuration"]["exclude"] = ["*"]
        if scenario == "mixed-bom":
            bom["metadata"]["component"]["version"] = "sha256:" + "2" * 64
        if scenario == "missing-sqlite":
            bom["components"].pop(0)
        if scenario == "ignored-sqlite":
            report["ignoredMatches"] = [{"artifact": {"name": "sqlite-libs"}}]
        if scenario == "wrong-os":
            report["distro"]["name"] = "wolfi"
        probe = control("x86_64" if cpu == "amd64" else "aarch64")
        finding = probe["matches"][0]
        if scenario == "wrong-db":
            probe["descriptor"]["db"]["status"]["from"] = "other"
        if scenario == "wrong-feed":
            finding["vulnerability"]["namespace"] = "nvd:cpe"
        if scenario == "missing-cve":
            finding["relatedVulnerabilities"].pop()
        if scenario == "wrong-fix":
            finding["vulnerability"]["fix"]["versions"] = ["0:3.46.1-7.el10_3"]
        (tmp_path / (cpu + ".control")).write_text(json.dumps(probe))
        (tmp_path / (cpu + ".json")).write_text(json.dumps(report))
        (tmp_path / (cpu + ".cdx.json")).write_text(json.dumps(bom))
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"manifests": manifests}))
    digest = "sha256:" + hashlib.sha256(index.read_bytes()).hexdigest()
    if scenario == "stale-index":
        index.write_text(index.read_text() + "\n")
    skopeo = tmp_path / "skopeo"
    skopeo.write_text(
        '#!/bin/sh\nset -eu\ntest "$*" = "inspect --raw oci-archive:release.tar"\ncat index.json\n'
    )
    grype = tmp_path / "grype"
    grype.write_text(
        """#!/bin/sh
set -eu
test "$1" = "--config" && test "$(cat "$2")" = '{}'
test -z "${GRYPE_EXCLUDE:-}"
if [ "$3" = db ]; then
    test "$4" = update
    if [ "$CASE" = db-error ]; then exit 9; fi
    exit 0
fi
if [ "$6" = table ]; then
    test -f "${7#sbom:}"
    test "$GRYPE_DB_AUTO_UPDATE" = false
    if [ "$CASE" = xml-finding ]; then exit 2; fi
    if [ "$CASE" = xml-error ]; then exit 8; fi
    exit 0
fi
if [ "$6" = json ]; then
    test "$GRYPE_DB_AUTO_UPDATE" = false
    case "$7" in
        *arch=x86_64*) cat amd64.control ;;
        *arch=aarch64*) cat arm64.control ;;
        *) exit 8 ;;
    esac
    if [ "$CASE" = undetected ]; then exit 0; fi
    exit 2
fi
test "$3 $4 $5" = "--fail-on high --platform"
test "$7 $8 $9" = "-o table -o"
test "${11} ${13}" = "-o oci-archive:release.tar"
test "$GRYPE_DB_AUTO_UPDATE" = false
test "$GRYPE_DB_VALIDATE_AGE" = true
test "$GRYPE_DB_VALIDATE_BY_HASH_ON_START" = true
cpu=${6#linux/}
echo "$cpu" >> scanned
if [ "$CASE" = scan-error ]; then exit 7; fi
cp "$cpu.json" "${10#json=}"
if [ "$CASE" != missing-bom ]; then cp "$cpu.cdx.json" "${12#cyclonedx-json=}"; fi
if [ "$CASE" = "$cpu" ] || [ "$CASE/$cpu" = high-old-sqlite/amd64 ]; then exit 2; fi
"""
    )
    for program in (skopeo, grype):
        program.chmod(0o700)
    result = subprocess.run(
        ["bash", ROOT / "scripts/check_release.sh", "release.tar", digest],
        cwd=tmp_path,
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            CASE=scenario,
            GRYPE_EXCLUDE="*",
            GRYPE_DB_VALIDATE_BY_HASH_ON_START="false",
        ),
    )
    assert result.returncode == expected
    if scenario in ("clean", "high-old-sqlite", *CPUS):
        assert (tmp_path / "scanned").read_text().splitlines() == list(CPUS)
