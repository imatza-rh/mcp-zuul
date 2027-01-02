"""Exercise release credential boundaries and the real registry verification step."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def test_registry_declares_required_url_and_secret_token():
    manifest = json.loads((ROOT / "server.json").read_text())
    (package,) = (p for p in manifest["packages"] if p["registryType"] == "pypi")
    variables = package["environmentVariables"]
    inputs = {item["name"]: item for item in variables}
    assert len(inputs) == len(variables)
    assert {"ZUUL_URL", "ZUUL_AUTH_TOKEN", "ZUUL_USE_KERBEROS"} <= inputs.keys()
    for name, item in inputs.items():
        # Schema validation allows unknown keys that the registry silently drops.
        assert "required" not in item
        assert item.get("isRequired", False) is (name == "ZUUL_URL")
        assert item.get("isSecret", False) is (name == "ZUUL_AUTH_TOKEN")
    # Never publish a literal token, default or example in the public manifest.
    assert inputs["ZUUL_AUTH_TOKEN"].keys() <= {"name", "description", "isSecret", "isRequired"}


def test_build_jobs_do_not_receive_publication_credentials():
    release = (WORKFLOWS / "release.yml").read_text()
    build, publish = release.split("\n  release:\n")
    docs, deploy = (WORKFLOWS / "docs.yml").read_text().split("\n  deploy:\n")
    for source in (build, docs):
        assert "write" not in source and "persist-credentials: false" in source
    for privileged in (publish, deploy):
        assert "actions/checkout@" not in privileged
        assert "uv sync" not in privileged
    assert "make test" in build and "actions/upload-artifact@" in build
    assert "make docs-ci" in docs and "needs: build" in deploy
    for job in publish.split("\n  registry:\n")[0].split("\n  github-release:\n"):
        assert "artifact-ids: ${{ needs.build.outputs.artifact }}" in job
        assert "digest-mismatch: error" in job
        assert "actions: write" not in job
    assert publish.index("actions/attest-build-provenance@") < publish.index("gh release create")
    assert (
        '--match-head-commit "$HEAD_SHA"' in (WORKFLOWS / "dependabot-auto-merge.yml").read_text()
    )


@pytest.mark.skipif(not shutil.which("sha256sum"), reason="Linux CI tool")
def test_publisher_archive_verified_before_extraction(tmp_path):
    workflow = (WORKFLOWS / "publish-registry.yml").read_text()
    assert re.search(r'MCP_PUBLISHER_SHA256: "[0-9a-f]{64}"', workflow)
    script = dedent(workflow.split("run: |\n", 1)[1].split("\n      - name:", 1)[0])
    source = tmp_path / "fixture"
    source.write_text("fixture")
    archive = tmp_path / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as out:
        out.add(source, arcname="mcp-publisher")
    valid = hashlib.sha256(archive.read_bytes()).hexdigest()
    # The same valid tarball must stay unopened if its pinned digest differs.
    for digest in ("0" * 64, valid):
        result = subprocess.run(
            ["bash", "-euc", "curl() { cp fixture.tar.gz publisher.tar.gz; }\n" + script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "MCP_PUBLISHER_VERSION": "fixture",
                "MCP_PUBLISHER_SHA256": digest,
            },
            capture_output=True,
            check=False,
        )
        assert (result.returncode == 0) == (digest == valid)
        assert (tmp_path / "mcp-publisher").exists() == (digest == valid)
