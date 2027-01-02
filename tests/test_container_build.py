"""The offline image tests complement checks on the produced OCI manifests."""

import base64
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_release_refreshes_distribution_packages():
    workflow = (ROOT / ".github/workflows/native-image.yml").read_text()
    build = workflow.split("id: image\n", 1)[1].split("      - name:", 1)[0]
    assert "no-cache: true" in build


def test_runtime_is_distinct_from_the_vendor_probe():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert re.search(
        r"^FROM docker.io/library/oraclelinux:10@sha256:[a-f0-9]{64} AS oracle$", dockerfile, re.M
    )
    assert "wolfi" not in dockerfile.lower()
    assert "--setopt=gpgcheck=1" in dockerfile
    assert "--nogpgcheck" not in dockerfile
    assert "FROM scratch" in dockerfile
    final = dockerfile.rsplit("FROM scratch", 1)[1]
    assert "USER 10001:10001" in final
    assert 'ENTRYPOINT ["mcp-zuul"]' in final


def test_runtime_uses_checked_lock_and_only_the_kerberos_extra():
    docker = (ROOT / "Dockerfile").read_text()
    build = docker.split("FROM oracle AS build", 1)[1].split("FROM oracle AS sqlite-build", 1)[0]
    assert "!uv.lock" in (ROOT / ".dockerignore").read_text().splitlines()
    assert "COPY pyproject.toml uv.lock README.md ./" in build
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv uv sync" in build
    assert "--locked" in build and "--frozen" not in build
    assert "--no-editable" in build and "--no-default-groups" in build
    assert re.findall(r"--extra[= ](\S+)", build) == ["kerberos"]
    assert "--all-extras" not in build and "uv pip install" not in build
    assert "--python /usr/bin/python3" in build and "--no-python-downloads" in build
    assert "uv pip check --python /opt/venv/bin/python" in build


def test_build_checks_the_runtime_without_network_access():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "RUN --network=none" in dockerfile
    assert "scripts/smoke_install.py" in dockerfile
    assert "--container" in dockerfile


def test_xml_inventory_tracks_both_pinned_build_inputs():
    dockerfile = (ROOT / "Dockerfile").read_text()
    sbom = (ROOT / "scripts/xml-components.cdx.json").read_bytes()
    digest = hashlib.sha256(sbom).hexdigest()
    assert f'io.github.imatza-rh.mcp-zuul.xml-sbom-sha256="{digest}"' in dockerfile
    components = json.loads(sbom)["components"]
    expat, python = components
    revision = expat["purl"].removeprefix("pkg:github/libexpat/libexpat@")
    assert re.fullmatch("[0-9a-f]{40}", revision)
    assert f"https://codeload.github.com/libexpat/libexpat/tar.gz/{revision}" in dockerfile
    assert expat["version"] == f"2.12.0-dev.{revision[:9]}"
    assert expat["cpe"] == "cpe:2.3:a:libexpat_project:libexpat:2.12.0:*:*:*:*:*:*:*"
    assert python["purl"] == "pkg:github/python/cpython@v" + python["version"]
    assert f"/Python-{python['version']}.tgz" in dockerfile
    assert python["cpe"] == f"cpe:2.3:a:python:python:{python['version']}:*:*:*:*:*:*:*"
    assert "COPY scripts/build_xml.sh scripts/xml-components.cdx.json /xml/" in dockerfile


def test_expat_signature_is_required_before_compilation():
    docker = (ROOT / "Dockerfile").read_text()
    build = (ROOT / "scripts/build_xml.sh").read_text()
    sbom = json.loads((ROOT / "scripts/xml-components.cdx.json").read_bytes())
    revision = sbom["components"][0]["purl"].split("@")[1]
    for name in ("verify.sh", "upstream.commit.b64", "web-flow.asc"):
        assert f"scripts/expat/{name}" in docker
    assert "RUN --network=none /bin/bash /xml/build_xml.sh" in docker
    assert build.index(f"bash proof/verify.sh upstream {revision}") < build.index("gcc ")


@pytest.mark.skipif(
    not shutil.which("gpg") or not shutil.which("git"), reason="needs GnuPG and Git"
)
def test_expat_rejects_unrelated_tree_and_tampered_commit(tmp_path):
    proof = tmp_path / "proof"
    shutil.copytree(ROOT / "scripts/expat", proof)
    commit = proof / "upstream.commit.b64"
    # Supply the matching Git object ID in both cases. A digest alone cannot
    # establish that the signed tree and the actual files agree.
    for name, expected in (
        ("changed-source", "Expat archive differs from signed tree"),
        ("changed-commit", "Invalid Expat commit signature"),
    ):
        source = tmp_path / name
        source.mkdir()
        (source / "extra.c").write_text("/* unexpected file */")
        if name == "changed-commit":
            commit.write_bytes(
                base64.encodebytes(base64.b64decode(commit.read_bytes()) + b"altered message")
            )
        revision = (
            subprocess.check_output(
                ["git", "hash-object", "-t", "commit", "--stdin"],
                input=base64.b64decode(commit.read_bytes()),
            )
            .decode()
            .strip()
        )
        result = subprocess.run(
            ["bash", str(proof / "verify.sh"), str(source), revision],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert expected in result.stderr


def test_rebuild_keeps_signed_inputs_and_separate_rpm_identity():
    from scripts.scan_image import SQLITE

    dockerfile = (ROOT / "Dockerfile").read_text()
    recipe = (ROOT / "scripts/build_sqlite_rpm.sh").read_text()
    patch = ROOT / "scripts/sqlite-3.46.1-CVE-2026-159452.patch"
    assert f"{hashlib.sha256(patch.read_bytes()).hexdigest()}  {patch.name}" in recipe
    assert "rpmkeys --checksig" in recipe
    assert "USER 10002:10002\nRUN --network=none /bin/bash /tmp/build_sqlite_rpm.sh" in dockerfile
    assert "release=" + SQLITE in recipe
    assert f"sqlite-{SQLITE.removesuffix('.mcp1')}.src.rpm" in dockerfile
    assert "rpm --root /rootfs -V sqlite-libs" in dockerfile
    assert "COPY --from=patched /rootfs /" in dockerfile


def test_sqlite_notification_patch_only_changes_the_test_wait():
    patch = ROOT / "scripts/sqlite-3.46.1-notify-test.patch"
    changes = [line for line in patch.read_text().splitlines() if line.startswith(("+", "-"))]
    assert changes == [
        "--- a/src/test_thread.c",
        "+++ b/src/test_thread.c",
        "-    if( !un.fired ){",
        "+    while( !un.fired ){",
    ]
    recipe = (ROOT / "scripts/build_sqlite_rpm.sh").read_text()
    assert f"{hashlib.sha256(patch.read_bytes()).hexdigest()}  {patch.name}" in recipe
    assert f"Patch20: {patch.name}" in recipe
    assert recipe.count("  src/test_thread.c") == 2
    assert "%patch -P 20 -p1 -F 0" in recipe
    assert "--nocheck" not in recipe
    assert f"scripts/{patch.name}" in (ROOT / "Dockerfile").read_text()
    assert f"!scripts/{patch.name}" in (ROOT / ".dockerignore").read_text().splitlines()


def test_sqlite_explain_patch_only_formats_vcheck_output():
    patch = ROOT / "scripts/sqlite-3.46.1-test-output.patch"
    changes = [line for line in patch.read_text().splitlines() if line.startswith(("+", "-"))]
    assert changes == [
        "--- a/test/tester.tcl",
        "+++ b/test/tester.tcl",
        "+    # VCheck P4 is not text. Keep it out of the EXPLAIN test log.",
        '+    if {$opcode eq "VCheck"} {set p4 "<vtab>"}',
    ]
    recipe = (ROOT / "scripts/build_sqlite_rpm.sh").read_text()
    assert f"{hashlib.sha256(patch.read_bytes()).hexdigest()}  {patch.name}" in recipe
    assert f"Patch21: {patch.name}" in recipe
    assert recipe.count("  test/tester.tcl") == 2
    assert "%patch -P 21 -p1 -F 0" in recipe
    assert "--nocheck" not in recipe
    assert f"scripts/{patch.name}" in (ROOT / "Dockerfile").read_text()
    assert f"!scripts/{patch.name}" in (ROOT / ".dockerignore").read_text().splitlines()
