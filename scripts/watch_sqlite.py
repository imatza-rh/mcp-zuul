"""Check the unmodified Wolfi runtime for SQLite fixes. Never approve a release."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

# In isolated mode Python omits the script directory from sys.path.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.sqlite_grype import check_scan, fixed_versions, matched_targets
from scripts.sqlite_vendor import CPUS, TARGETS, covers, inventory_version, vendor_fixes

AFFECTED = "3.55.0-r0"


def confirmed(version, vendor, grype, outstanding):
    """Both authorities must agree on a real fixed revision for each CVE."""
    return {
        cve
        for cve in TARGETS - outstanding
        if covers(version, {cve: vendor[cve] & grype[cve]})
        and not covers(AFFECTED, {cve: vendor[cve] | grype[cve]})
    }


def verify_control(report, cpu, built):
    """A clean scan is inconclusive if the same DB misses the known affected APK."""
    db = report["descriptor"]["db"]["status"]
    detected = set()
    for match in report["matches"]:
        pkg = match["artifact"]
        if (
            pkg["name"] == "sqlite-libs"
            and pkg["type"] == "apk"
            and pkg["architecture"] == cpu
            and pkg["version"] == AFFECTED
        ):
            detected.update(matched_targets(match))
    if db["valid"] is not True or db["built"] != built or not detected >= TARGETS:
        raise ValueError("Grype did not confirm the affected SQLite control with the same DB")


def runtime(arch, work):
    """Probe Wolfi independently of the distribution used for production."""
    ref = work / "image-id"
    archive = work / "image.tar"
    subprocess.run(
        [
            "docker",
            "build",
            "--pull",
            "--no-cache",
            "--file",
            "scripts/wolfi.Dockerfile",
            "--target",
            "runtime",
            "--platform",
            f"linux/{arch}",
            "--iidfile",
            ref,
            ".",
        ],
        check=True,
    )
    subprocess.run(
        ["docker", "image", "save", "--output", archive, ref.read_text().strip()], check=True
    )
    with tarfile.open(archive) as image:
        (manifest,) = json.load(image.extractfile("manifest.json"))
        config = image.extractfile(manifest["Config"]).read()
        labels = json.loads(config)["config"].get("Labels") or {}
        if "io.github.imatza-rh.mcp-zuul.sqlite-backports" in labels:
            raise ValueError("Expected the vendor runtime before local backports")
        image_id = "sha256:" + hashlib.sha256(config).hexdigest()
        layout = "oci-archive" if "oci-layout" in image.getnames() else "docker-archive"
    return f"{layout}:{archive}", image_id


def probe(arch, work):
    source, image_id = runtime(arch, work)
    config = work / "grype.yaml"
    config.write_text("{}\n")
    command = ["grype", "--config", config]
    # Refresh once, then use this same validated database for all three checks.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GRYPE_") or k == "GRYPE_DB_CACHE_DIR"
    }
    env.update(
        GRYPE_CHECK_FOR_APP_UPDATE="false",
        GRYPE_DB_VALIDATE_AGE="true",
        GRYPE_DB_VALIDATE_BY_HASH_ON_START="true",
        GRYPE_MATCH_UPSTREAM_KERNEL_HEADERS="true",
        GRYPE_INCLUDE_MATCHER_SUPPRESSIONS="true",
    )
    subprocess.run([*command, "db", "update"], env=env, check=True)
    env["GRYPE_DB_AUTO_UPDATE"] = "false"

    def scan(name, *args):
        output = work / f"{name}.json"
        result = subprocess.run(
            [*command, "--fail-on", "high", "-o", f"json={output}", *args], env=env
        )
        # Code 2 indicates findings. Every other failure invalidates the probe.
        if result.returncode != 2:
            result.check_returncode()
        return json.loads(output.read_bytes()), result.returncode

    sbom = work / "inventory.json"
    report, code = scan("image", "-o", f"cyclonedx-json={sbom}", source)
    version = inventory_version(json.loads(sbom.read_bytes()), arch=arch)
    built, outstanding = check_scan(
        report, arch=arch, version=version, image_id=image_id, exit_code=code
    )
    cpu = CPUS[arch]
    control, _ = scan(
        "affected",
        "--add-cpes-if-none",
        f"pkg:apk/wolfi/sqlite-libs@{AFFECTED}?arch={cpu}&distro=wolfi-20230201&upstream=sqlite",
    )
    verify_control(control, cpu, built)
    # Query the package, since CVE-only searches miss records keyed by GHSA.
    records = subprocess.check_output(
        [
            *command,
            "db",
            "search",
            "--distro",
            "wolfi",
            "--pkg",
            "sqlite",
            "--pkg",
            "sqlite-libs",
            "-o",
            "json",
        ],
        env=env,
    )
    grype = fixed_versions(json.loads(records))
    feed = subprocess.check_output(
        [
            "curl",
            "-q",
            "--fail",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--max-time",
            "60",
            "--retry",
            "2",
            "--max-filesize",
            "33554432",
            "https://packages.wolfi.dev/os/security.json",
        ]
    )
    vendor = vendor_fixes(json.loads(feed), TARGETS)
    publish(arch, version, built, vendor, grype, outstanding, report["matches"])


def publish(arch, version, built, vendor, grype, outstanding, matches):
    """Only emit validated values after every evidence check succeeds."""
    high = [m for m in matches if m["vulnerability"]["severity"] in {"High", "Critical"}]
    lines = [
        f"### Wolfi sqlite-libs {version} on {arch}",
        f"Grype DB {built} · {len(high)} High/Critical matches in the vendor stage.",
        "This separate vendor image is never published.",
        "",
    ]
    for cve in sorted(TARGETS):
        lines.append(
            f"- {cve} · Wolfi {sorted(vendor[cve]) or 'pending'} · Grype {sorted(grype[cve]) or 'pending'} · "
            f"scan {'affected' if cve in outstanding else 'clear'}"
        )
    for match in high:
        # Quote external values in logs. Never pass them through to workflow outputs.
        print(
            "High/Critical package match",
            ascii(match["artifact"]["name"]),
            ascii(match["vulnerability"]["id"]),
        )
    print(*lines, sep="\n")
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            print(*lines, sep="\n", file=stream)
    status = "ready" if confirmed(version, vendor, grype, outstanding) == TARGETS else "waiting"
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            print(f"status={status}\nversion={version}\ndb={built}", file=stream)
    print(f"SQLite review status on {arch} is {status}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arch", choices=CPUS)
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        probe(args.arch, Path(temp))
