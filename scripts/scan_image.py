"""Require an unfiltered Grype scan and runtime inventory from the same image."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs

CPUS = {"amd64": "x86_64", "arm64": "aarch64"}
RPMS = {"sqlite-libs", "python3-libs", "openssl-libs", "krb5-libs"}
PYPI = {"gssapi", "mcp", "mcp-zuul"}
SQLITE = "3.46.1-8.el10_3.mcp1"
XML_SBOM = Path(__file__).with_name("xml-components.cdx.json")
TARGETS = {"CVE-2026-154739", "CVE-2026-154740", "ELSA-2026-120622"}


def check_inventory(bom, arch, digest):
    image = bom["metadata"]["component"]
    if (
        bom["bomFormat"] != "CycloneDX"
        or image["type"] != "container"
        or image["version"] != digest
    ):
        raise ValueError("Inventory does not match the scanned manifest")

    systems = [
        (c["name"], c["version"]) for c in bom["components"] if c["type"] == "operating-system"
    ]
    if systems != [("ol", "10.3")]:
        raise ValueError("Unexpected inventory OS")

    found = set()
    for item in bom["components"]:
        name = item["name"]
        if name not in RPMS | PYPI:
            continue
        rpm = name in RPMS
        cataloger = "rpm-db-cataloger" if rpm else "python-installed-package-cataloger"
        source = {"name": "syft:package:foundBy", "value": cataloger}
        package, _, query = item["purl"].partition("?")
        namespace = "rpm/ol" if rpm else "pypi"
        if (
            item["type"] != "library"
            or name in found
            or source not in item["properties"]
            or not item["version"]
            or package != f"pkg:{namespace}/{name}@{item['version'].split(':')[-1]}"
        ):
            raise ValueError("Invalid runtime package evidence")
        if rpm:
            fields = parse_qs(query)
            if fields["arch"] != [CPUS[arch]] or fields["distro"] != ["ol-10.3"]:
                raise ValueError("Wrong RPM platform")
        if name == "sqlite-libs" and item["version"] != SQLITE:
            raise ValueError("Review the changed SQLite package before release")
        found.add(name)
    if missing := (RPMS | PYPI) - found:
        raise ValueError(f"Missing runtime packages: {sorted(missing)}")


def check_report(report, status):
    """Apply the same Grype policy to the runtime and its supplemental inventory."""
    descriptor = report["descriptor"]
    config = descriptor["configuration"]
    filters = (
        "ignore",
        "exclude",
        "only-fixed",
        "only-notfixed",
        "ignore-wontfix",
        "vex-documents",
        "vex-add",
        "distro",
    )
    if (
        descriptor["name"] != "grype"
        or descriptor["db"]["status"]["valid"] is not True
        or config["db"]["validate-age"] is not True
        or config["db"]["validate-by-hash-on-start"] is not True
        or config["include-matcher-suppressions"] is not True
        or config["match-upstream-kernel-headers"] is not True
        or config["fail-on-severity"] != "high"
        or any(config[key] for key in filters)
        or report.get("ignoredMatches", []) != []
    ):
        raise ValueError("Expected unfiltered Grype High scan with a valid database")
    matches = report["matches"]
    if not isinstance(matches, list):
        raise ValueError("Invalid Grype match list")
    high = any(m["vulnerability"]["severity"] in ("High", "Critical") for m in matches)
    if status != (2 if high else 0):
        raise ValueError("Grype status disagrees with High findings")


def validate_xml(report, bom, db, status):
    check_report(report, status)
    if report["descriptor"]["db"]["status"] != db or report["source"] != {
        "type": "sbom-file",
        "target": str(XML_SBOM),
    }:
        raise ValueError("XML scan used a different database or inventory")

    def components(inventory):
        if inventory["bomFormat"] != "CycloneDX" or not inventory["components"]:
            raise ValueError("Invalid XML component inventory")
        fields = ("type", "name", "version", "purl", "cpe")
        return sorted(tuple(item[key] for key in fields) for item in inventory["components"])

    # Compare the catalogued components even when no vulnerabilities match.
    if components(bom) != components(json.loads(XML_SBOM.read_bytes())):
        raise ValueError("Grype did not scan the complete XML inventory")


def validate(report, bom, arch, manifest, status):
    check_report(report, status)

    target = report["source"]["target"]
    expected = target["labels"]["io.github.imatza-rh.mcp-zuul.xml-sbom-sha256"]
    if hashlib.sha256(XML_SBOM.read_bytes()).hexdigest() != expected:
        raise ValueError("XML inventory does not match the image")
    digest = target["manifestDigest"]
    if (
        report["source"]["type"] != "image"
        or (target["os"], target["architecture"]) != ("linux", arch)
        or (report["distro"]["name"], report["distro"]["version"]) != ("oraclelinux", "10.3")
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        or (manifest is not None and manifest != digest)
    ):
        raise ValueError("Unexpected image, manifest or operating system")
    check_inventory(bom, arch, digest)
    for match in report["matches"]:
        ids = {v["id"] for v in (match["vulnerability"], *match.get("relatedVulnerabilities", []))}
        if ids & (TARGETS | {"CVE-2026-159452"}):
            print("SQLite security advisory detected", file=sys.stderr)
            return 2
    return status


def check_oracle(command, env, arch, db):
    """A clean report is meaningful only if the same DB detects the affected RPM."""
    purl = (
        f"pkg:rpm/ol/sqlite-libs@3.46.1-7.el10_3?arch={CPUS[arch]}&distro=ol-10.3"
        "&upstream=sqlite-3.46.1-7.el10_3.src.rpm"
    )
    result = subprocess.run(
        [*command, "-o", "json", purl],
        env={**env, "GRYPE_DB_AUTO_UPDATE": "false"},
        capture_output=True,
        check=False,
    )
    if result.returncode != 2:
        raise ValueError("Expected Grype High finding for known affected Oracle SQLite RPM")
    probe = json.loads(result.stdout)
    if (
        not db["from"]
        or not db["built"]
        or probe["descriptor"]["db"]["status"] != db
        or probe["source"] != {"type": "purl", "target": purl}
    ):
        raise ValueError("Oracle SQLite control used different database or package")
    for match in probe["matches"]:
        vuln = match["vulnerability"]
        if (
            match["artifact"]["purl"] == purl
            and vuln["namespace"] == "oracle:distro:oraclelinux:10"
            and vuln["id"] == "ELSA-2026-120622"
            and vuln["severity"] in ("High", "Critical")
            and vuln["fix"]["state"] == "fixed"
            and "0:3.46.1-8.el10_3" in vuln["fix"]["versions"]
            and {vuln["id"], *(v["id"] for v in match["relatedVulnerabilities"])} >= TARGETS
        ):
            return
    raise ValueError("Oracle feed did not confirm both SQLite fixes")


def run_grype(command, env, tmp, stem, source):
    report = tmp / f"{stem}.json"
    inventory = tmp / f"{stem}.cdx.json"
    outputs = ["-o", "table", "-o", f"json={report}", "-o", f"cyclonedx-json={inventory}"]
    status = subprocess.run([*command, *outputs, source], env=env, check=False).returncode
    return status, report, inventory


def scan(tmp, archive, arch, manifest):
    # Drop settings that might hide a component before it reaches Grype.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GRYPE_", "SYFT_")) or k == "GRYPE_DB_CACHE_DIR"
    }
    env.update(
        GRYPE_CHECK_FOR_APP_UPDATE="false",
        GRYPE_DB_VALIDATE_AGE="true",
        GRYPE_DB_VALIDATE_BY_HASH_ON_START="true",
        GRYPE_INCLUDE_MATCHER_SUPPRESSIONS="true",
        GRYPE_MATCH_UPSTREAM_KERNEL_HEADERS="true",
    )
    command = ["grype", "--config", tmp / "grype.yaml", "--fail-on", "high"]
    probe = command.copy()
    if manifest:
        env["GRYPE_DB_AUTO_UPDATE"] = "false"
        command.extend(["--platform", f"linux/{arch}"])
    status, report, inventory = run_grype(command, env, tmp, arch, archive)
    if status not in (0, 2):
        return status
    try:
        evidence = json.loads(report.read_bytes())
        outcome = validate(evidence, json.loads(inventory.read_bytes()), arch, manifest, status)
        if outcome:
            return outcome
        db = evidence["descriptor"]["db"]["status"]
        check_oracle(probe, env, arch, db)
        # Grype does not automatically scan nested component inventories.
        env["GRYPE_DB_AUTO_UPDATE"] = "false"
        status, report, inventory = run_grype(probe, env, tmp, f"{arch}.xml", f"sbom:{XML_SBOM}")
        if status in (0, 2):
            validate_xml(
                json.loads(report.read_bytes()), json.loads(inventory.read_bytes()), db, status
            )
        return status
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Preserve a High failure even if that image also fails inventory checks.
        # The release loop must still report the other platform's scan.
        print(f"Image scan rejected: {exc}", file=sys.stderr)
        return status or 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tmp", type=Path)
    parser.add_argument("archive")
    parser.add_argument("arch", choices=CPUS)
    parser.add_argument("manifest", nargs="?")
    sys.exit(scan(**vars(parser.parse_args())))
