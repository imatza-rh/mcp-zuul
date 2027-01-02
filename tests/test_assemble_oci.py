"""Validate native release inputs before they reach the scan and publication jobs."""

import hashlib
import json
import shutil
import subprocess

import pytest
from scripts import assemble_oci as oci

REVISION = "a" * 40
VERSION = "0.12.0"


def fixture(layout, cpu, scenario="ok"):
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    def add(payload):
        encoded = json.dumps(payload).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        (blobs / digest).write_bytes(encoded)
        return {"digest": "sha256:" + digest, "size": len(encoded)}

    platform = {"os": "linux", "architecture": cpu}
    labels = {
        "org.opencontainers.image.revision": "b" * 40 if scenario == "revision" else REVISION,
        "org.opencontainers.image.version": "0.11.1" if scenario == "version" else VERSION,
    }
    config = add(
        dict(
            platform,
            architecture="s390x" if scenario == "config" else cpu,
            config={"Labels": labels},
        )
    )
    config["mediaType"] = "application/vnd.oci.image.config.v1+json"
    manifest = {"schemaVersion": 2, "mediaType": oci.OCI_IMAGE, "config": config, "layers": []}
    image = dict(add(manifest), mediaType=oci.OCI_IMAGE, platform=platform)
    layers = []
    for kind in ["https://spdx.dev/Document", "https://slsa.dev/provenance/v1"]:
        if (scenario == "sbom" and "spdx" in kind) or (scenario == "provenance" and "slsa" in kind):
            continue
        target = "0" * 64 if scenario == "subject" else image["digest"][7:]
        layer = add({"predicateType": kind, "subject": [{"digest": {"sha256": target}}]})
        layer["mediaType"] = "application/vnd.in-toto+json"
        layer["annotations"] = {"in-toto.io/predicate-type": kind}
        layers.append(layer)
    attestation = add(dict(manifest, layers=layers))
    attestation.update(
        mediaType=oci.OCI_IMAGE,
        platform={"os": "unknown", "architecture": "unknown"},
        annotations={
            "vnd.docker.reference.type": "attestation-manifest",
            "vnd.docker.reference.digest": "sha256:" + "0" * 64
            if scenario == "link"
            else image["digest"],
        },
    )
    if scenario == "size":
        image["size"] += 1
    if scenario == "path":
        image["digest"] = "../file"
    items = [image, attestation]
    if scenario == "extra":
        items.append(image)
    desc = add({"mediaType": oci.OCI_INDEX, "schemaVersion": 2, "manifests": items})
    if scenario == "corrupt":
        (blobs / desc["digest"][7:]).write_bytes(b"{}")
    desc["mediaType"] = oci.OCI_INDEX
    (layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [desc]}))
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    return desc["digest"], items


@pytest.mark.parametrize(
    "issue",
    [
        "version",
        "revision",
        "config",
        "link",
        "subject",
        "sbom",
        "provenance",
        "extra",
        "size",
        "path",
        "corrupt",
    ],
)
def test_invalid_inputs(tmp_path, issue):
    digest, _ = fixture(tmp_path, "amd64", issue)
    with pytest.raises(ValueError):
        oci.validate(tmp_path, "amd64", digest, REVISION, VERSION)


def test_validate_platform(tmp_path):
    digest, items = fixture(tmp_path, "arm64")
    assert oci.validate(tmp_path, "arm64", digest, REVISION, VERSION) == tuple(items)
    with pytest.raises(ValueError, match="CPU"):
        oci.validate(tmp_path, "amd64", digest, REVISION, VERSION)


@pytest.mark.skipif(not shutil.which("skopeo"), reason="Requires Skopeo")
def test_oci_archive_join(tmp_path):
    inputs = []
    expected = []
    for arch in oci.CPUS:
        digest, items = fixture(tmp_path / arch, arch)
        path = tmp_path / f"{arch}.tar"
        oci.copy(f"oci:{tmp_path / arch}", f"oci-archive:{path}", tmp_path, digest)
        inputs.append((path, digest))
        expected.append(items)
    output = tmp_path / "joined.tar"
    digest = oci.assemble(inputs, output, REVISION, VERSION)
    raw = subprocess.check_output(
        ["skopeo", "--tmpdir", str(tmp_path), "inspect", "--raw", f"oci-archive:{output}"]
    )
    assert "sha256:" + hashlib.sha256(raw).hexdigest() == digest
    assert json.loads(raw)["manifests"] == [d for pair in zip(*expected, strict=True) for d in pair]
    with pytest.raises(ValueError, match="Wrong archive digest"):
        oci.assemble(
            [(inputs[0][0], inputs[1][1]), inputs[1]],
            tmp_path / "unexpected.tar",
            REVISION,
            VERSION,
        )
