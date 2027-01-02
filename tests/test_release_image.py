"""The tag workflow must scan the exact multi-platform index before publishing."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from tests.test_image_scan import control, evidence, write_xml_evidence

ROOT = Path(__file__).resolve().parents[1]
CPUS = ("amd64", "arm64")


def test_release_permissions_and_artifact_handoff():
    workflow = (ROOT / ".github/workflows/docker.yml").read_text()
    build, publish = workflow.split("\n  publish:\n")
    assert "push: true" not in build and "write" not in build
    native = (ROOT / ".github/workflows/native-image.yml").read_text()
    assert "write" not in native and "push: true" not in native
    assert "qemu" not in (build + native).lower()
    assert "ubuntu-24.04-arm" in native and "ubuntu-24.04" in native
    assert "type=oci,dest=" in native and "platforms: linux/${{ inputs.arch }}" in native
    assert "sbom: true" in native and "provenance: mode=max" in native
    assert "needs: [verify, amd64, arm64]" in build and "digest-mismatch: error" in build
    for arch in CPUS:
        assert f"arch: {arch}" in build
        assert f"needs.{arch}.outputs.artifact" in build
        assert f"needs.{arch}.outputs.digest" in build
    assert build.index("scripts/assemble_oci.py") < build.index("scripts/check_release.sh")
    assert build.index("scripts/check_release.sh") < build.index("actions/upload-artifact@")
    assert "pull_request:" in build and "scripts/assemble_oci.py" in build
    assert "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')" in publish
    assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in publish
    assert "needs: [verify, build]" in publish and "actions/checkout" not in publish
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
        ("xml-no-output", 1),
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
    write_xml_evidence(tmp_path, high=scenario == "xml-finding")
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
    test -f "${11#sbom:}"
    test "$GRYPE_DB_AUTO_UPDATE" = false
    if [ "$CASE" = xml-error ]; then exit 8; fi
    if [ "$CASE" = xml-no-output ] && [ "$(tail -1 scanned)" = arm64 ]; then exit 0; fi
    cp xml-report "${8#json=}"
    cp xml-inventory "${10#cyclonedx-json=}"
    if [ "$CASE" = xml-finding ]; then exit 2; fi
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
    if scenario in ("clean", "high-old-sqlite", "xml-finding", *CPUS):
        assert (tmp_path / "scanned").read_text().splitlines() == list(CPUS)


def workflow_step(name):
    workflow = (ROOT / ".github/workflows/docker.yml").read_text()
    step = workflow.split(f"- name: {name}", 1)[1].split("\n      - ", 1)[0]
    return dedent(step.split("run: |\n", 1)[1])


@pytest.mark.parametrize("scenario", ["valid", "branch", "malformed", "old", "unrelated"])
def test_recovery_source(tmp_path, scenario):
    script = workflow_step("Resolve the latest published tag for recovery")
    stubs = """
    gh() { echo "$LATEST"; }
    git() {
        case "$1" in
            merge-base) [[ "$2" == --is-ancestor && "$3" == 'refs/tags/v0.12.0^{commit}' && "$4" == main-sha && "$RELATED" == yes ]] ;;
            switch) [[ "$2" == --detach && "$3" == 'refs/tags/v0.12.0^{commit}' ]] && touch selected ;;
            *) return 1 ;;
        esac
    }
    """
    tag = "v0.12.0"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + script],
        cwd=tmp_path,
        env=dict(
            os.environ,
            GITHUB_REPOSITORY="example/repo",
            GITHUB_REF="refs/heads/other" if scenario == "branch" else "refs/heads/main",
            GITHUB_SHA="main-sha",
            TAG=tag + "^" if scenario == "malformed" else tag,
            LATEST="v0.12.1" if scenario == "old" else tag,
            RELATED="no" if scenario == "unrelated" else "yes",
        ),
    )
    assert (result.returncode == 0) == (scenario == "valid")
    assert (tmp_path / "selected").exists() == (scenario == "valid")


@pytest.mark.skipif(not shutil.which("jq"), reason="Requires jq")
@pytest.mark.parametrize(
    "scenario", ["valid", "exists", "bad-list", "empty", "unavailable", "moved", "superseded"]
)
def test_recovery_publish_guard(tmp_path, scenario):
    script = workflow_step("Refuse to overwrite an existing version during recovery")
    stubs = """
    gh() {
        case "$2" in
          repos/example/repo/releases/latest) echo "$LATEST" ;;
          repos/example/repo/commits/v0.12.0) echo "$COMMIT" ;;
          *) return 1 ;;
        esac
    }
    skopeo() {
        [[ "$1" == list-tags && "$2" == docker://ghcr.io/example/repo ]] || return 1
        echo "$TAGS"
        [[ "$AVAILABLE" == yes ]]
    }
    """
    tags = {"exists": ["0.12.0"], "bad-list": [None], "empty": []}.get(scenario, ["0.11.1"])
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + script],
        cwd=tmp_path,
        env=dict(
            os.environ,
            GITHUB_REPOSITORY="example/repo",
            TAG="v0.12.0",
            REVISION="expected",
            COMMIT="moved" if scenario == "moved" else "expected",
            LATEST="v0.12.1" if scenario == "superseded" else "v0.12.0",
            AVAILABLE="no" if scenario == "unavailable" else "yes",
            TAGS=json.dumps({"Tags": tags}),
        ),
    )
    assert (result.returncode == 0) == (scenario == "valid")


def test_publish_only_the_three_expected_tags(tmp_path):
    script = workflow_step("Publish the scanned index and its attestations without rebuilding")
    stubs = """
    skopeo() {
        echo "${!#}" >> published
        echo "$DIGEST" > pushed.digest
    }
    """
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + script],
        cwd=tmp_path,
        env=dict(
            os.environ,
            VERSION="0.12.0",
            DIGEST="sha256:" + "1" * 64,
            GITHUB_REPOSITORY="example/repo",
        ),
        check=True,
    )
    assert (tmp_path / "published").read_text().splitlines() == [
        "docker://ghcr.io/example/repo:" + tag for tag in ("0.12.0", "0.12", "latest")
    ]
