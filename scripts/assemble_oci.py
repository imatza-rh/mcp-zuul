"""Join the two native OCI exports without repacking any image layers."""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CPUS = ("amd64", "arm64")
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_IMAGE = "application/vnd.oci.image.manifest.v1+json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def blob(layout, descriptor):
    digest = descriptor["digest"]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Invalid blob digest")
    data = (layout / "blobs" / "sha256" / digest[7:]).read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest[7:], "Blob digest mismatch")
    require(descriptor.get("size", len(data)) == len(data), "Blob size mismatch")
    return json.loads(data)


def validate(layout, cpu, digest, revision, version):
    index = blob(layout, {"digest": digest})
    require(
        index["mediaType"] == OCI_INDEX and index["schemaVersion"] == 2,
        "Expected an OCI index",
    )
    runtime, proofs = sorted(index["manifests"], key=lambda m: m["platform"]["os"])
    require(
        runtime["mediaType"] == proofs["mediaType"] == OCI_IMAGE,
        "Expected OCI image manifests",
    )
    config = blob(layout, blob(layout, runtime)["config"])
    for platform in (runtime["platform"], config):
        require((platform["os"], platform["architecture"]) == ("linux", cpu), "Wrong CPU")
    identity = config["config"]["Labels"]
    require(
        identity["org.opencontainers.image.revision"] == revision
        and identity["org.opencontainers.image.version"] == version,
        "Wrong source revision or version",
    )
    labels = proofs["annotations"]
    require(
        proofs["platform"] == {"os": "unknown", "architecture": "unknown"},
        "Unexpected attestation platform",
    )
    require(
        labels["vnd.docker.reference.type"] == "attestation-manifest"
        and labels["vnd.docker.reference.digest"] == runtime["digest"],
        "Wrong attestation target",
    )
    predicates = set()
    for layer in blob(layout, proofs)["layers"]:
        doc = blob(layout, layer)
        require(
            any(sub["digest"].get("sha256") == runtime["digest"][7:] for sub in doc["subject"]),
            "Wrong subject",
        )
        require(
            doc["predicateType"] == layer["annotations"]["in-toto.io/predicate-type"],
            "Wrong predicate",
        )
        predicates.add(doc["predicateType"])
    require(
        "https://spdx.dev/Document" in predicates
        and any(p.startswith("https://slsa.dev/provenance/") for p in predicates),
        "Missing SBOM or provenance",
    )
    return runtime, proofs


def copy(src, dst, temporary, expected):
    result = Path(temporary) / "copied.digest"
    result.unlink(missing_ok=True)
    subprocess.run(
        [
            "skopeo",
            "--tmpdir",
            str(temporary),
            "copy",
            "--quiet",
            "--all",
            "--preserve-digests",
            "--digestfile",
            str(result),
            src,
            dst,
        ],
        check=True,
    )
    require(result.read_text().strip() == expected, "Wrong archive digest")


def assemble(pairs, output, revision, version):
    require(len(pairs) == 2, "Require exactly two archives")
    with tempfile.TemporaryDirectory() as temp:
        layout = Path(temp) / "layout"
        entries = []
        for cpu, (archive, digest) in zip(CPUS, pairs, strict=True):
            copy("oci-archive:" + str(archive), f"oci:{layout}:{cpu}", temp, digest)
            entries.append(validate(layout, cpu, digest, revision, version))
        index = {
            "schemaVersion": 2,
            "mediaType": OCI_INDEX,
            "manifests": [v for group in zip(*entries, strict=True) for v in group],
        }
        encoded = json.dumps(index, separators=(",", ":"), sort_keys=True).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        (layout / "blobs" / "sha256" / digest).write_bytes(encoded)
        descriptor = {
            "mediaType": OCI_INDEX,
            "digest": "sha256:" + digest,
            "size": len(encoded),
        }
        (layout / "index.json").write_text(
            json.dumps({"schemaVersion": 2, "manifests": [descriptor]})
        )
        copy(f"oci:{layout}", "oci-archive:" + str(output), temp, descriptor["digest"])
        return descriptor["digest"]


if __name__ == "__main__":
    revision, version, amd, amdhash, arm, armhash, dest = sys.argv[1:]
    print(assemble([(amd, amdhash), (arm, armhash)], dest, revision, version))
