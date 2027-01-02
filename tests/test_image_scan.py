"""Exercise both image scan gates offline with synthetic Grype evidence."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from scripts import scan_image
from scripts.scan_image import validate

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_image.sh"


DB = {"valid": True, "built": "2026-12-30T06:20:26Z", "from": "grype-db?checksum=sha256:fixture"}


def control(cpu):
    purl = f"pkg:rpm/ol/sqlite-libs@3.46.1-7.el10_3?arch={cpu}&distro=ol-10.3&upstream=sqlite-3.46.1-7.el10_3.src.rpm"
    return {
        "source": {"type": "purl", "target": purl},
        "descriptor": {"db": {"status": DB.copy()}},
        "matches": [
            {
                "artifact": {"purl": purl},
                "vulnerability": {
                    "id": "ELSA-2026-120622",
                    "namespace": "oracle:distro:oraclelinux:10",
                    "severity": "High",
                    "fix": {"state": "fixed", "versions": ["0:3.46.1-8.el10_3"]},
                },
                "relatedVulnerabilities": [{"id": "CVE-2026-154739"}, {"id": "CVE-2026-154740"}],
            }
        ],
    }


def evidence(arch="amd64", digest="sha256:" + "1" * 64, high=False):
    report = {
        "source": {
            "type": "image",
            "target": {
                "architecture": arch,
                "os": "linux",
                "manifestDigest": digest,
                "labels": {
                    "io.github.imatza-rh.mcp-zuul.xml-sbom-sha256": hashlib.sha256(
                        SCRIPT.with_name("xml-components.cdx.json").read_bytes()
                    ).hexdigest()
                },
            },
        },
        "matches": [{"vulnerability": {"id": "GHSA-example", "severity": "High"}}] if high else [],
        "distro": {"name": "oraclelinux", "version": "10.3"},
        "descriptor": {
            "name": "grype",
            "db": {"status": DB.copy()},
            "configuration": {
                "fail-on-severity": "high",
                "db": {"validate-age": True, "validate-by-hash-on-start": True},
                "include-matcher-suppressions": True,
                "match-upstream-kernel-headers": True,
                "distro": "",
                "ignore": None,
                "exclude": [],
                "only-fixed": False,
                "only-notfixed": False,
                "ignore-wontfix": "",
                "vex-documents": [],
                "vex-add": [],
            },
        },
    }
    cpu = {"amd64": "x86_64", "arm64": "aarch64"}[arch]

    def component(name, rpm):
        version = "3.46.1-8.el10_3.mcp1" if name == "sqlite-libs" else "1.2"
        kind = "rpm/ol" if rpm else "pypi"
        query = f"?arch={cpu}&distro=ol-10.3" if rpm else ""
        source = "rpm-db-cataloger" if rpm else "python-installed-package-cataloger"
        return {
            "type": "library",
            "name": name,
            "version": version,
            "purl": f"pkg:{kind}/{name}@{version}{query}",
            "properties": [{"name": "syft:package:foundBy", "value": source}],
        }

    inventory = {
        "bomFormat": "CycloneDX",
        "metadata": {"component": {"type": "container", "version": digest}},
        "components": [
            *(
                component(n, True)
                for n in ("sqlite-libs", "python3-libs", "openssl-libs", "krb5-libs")
            ),
            *(component(n, False) for n in ("mcp-zuul", "gssapi", "mcp")),
            {"type": "operating-system", "name": "ol", "version": "10.3"},
        ],
    }
    return report, inventory


def xml_evidence(high=False):
    report, _ = evidence(high=high)
    report["source"] = {"type": "sbom-file", "target": str(scan_image.XML_SBOM)}
    inventory = json.loads(scan_image.XML_SBOM.read_bytes())
    # Grype reorders components and can output a newer CycloneDX schema.
    inventory["components"].reverse()
    inventory["specVersion"] = "1.7"
    return report, inventory


def write_xml_evidence(tmp_path, high=False):
    report, inventory = xml_evidence(high)
    (tmp_path / "xml-report").write_text(json.dumps(report))
    (tmp_path / "xml-inventory").write_text(json.dumps(inventory))


@pytest.mark.parametrize(("severity", "status"), [("Medium", 0), ("High", 2), ("Critical", 2)])
def test_xml_scan_preserves_severity_threshold(severity, status):
    report, inventory = xml_evidence()
    report["matches"].append({"vulnerability": {"severity": severity}})
    scan_image.validate_xml(report, inventory, DB, status)
    with pytest.raises(ValueError, match="status disagrees"):
        scan_image.validate_xml(report, inventory, DB, 2 - status)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "cpe",
        "purl",
        "version",
        "name",
        "type",
        "format",
        "database",
        "source",
        "ignore",
        "filtered",
    ],
)
def test_reject_incomplete_xml_scan(case):
    report, inventory = xml_evidence()
    components = inventory["components"]
    if case == "missing":
        components.pop()
    elif case == "duplicate":
        components.append(components[0])
    elif case in ("cpe", "purl", "version", "name", "type"):
        components[0][case] = "changed"
    elif case == "format":
        inventory["bomFormat"] = "unexpected"
    elif case == "database":
        report["descriptor"]["db"]["status"]["built"] = "different"
    elif case == "source":
        report["source"]["target"] = "unrelated.cdx.json"
    elif case == "ignore":
        report["ignoredMatches"] = [{"artifact": {"name": "libexpat"}}]
    elif case == "filtered":
        report["descriptor"]["configuration"]["only-fixed"] = True
    with pytest.raises(ValueError):
        scan_image.validate_xml(report, inventory, DB, 0)


@pytest.mark.skipif(not shutil.which("sh"), reason="CI image scan requires a POSIX shell")
@pytest.mark.parametrize("archive", ["oci-archive", "docker-archive"])
@pytest.mark.parametrize(("export_status", "scan_status"), [(0, 0), (0, 1), (0, 2), (16, 0)])
def test_image_scan_uses_local_archive_and_propagates_failures(
    tmp_path, archive, export_status, scan_status
):
    report, inventory = evidence(high=scan_status == 2)
    write_xml_evidence(tmp_path)
    (tmp_path / "control.json").write_text(json.dumps(control("x86_64")))
    (tmp_path / "report").write_text(json.dumps(report))
    (tmp_path / "inventory").write_text(json.dumps(inventory))
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/sh
set -eu
if [ "$2" = inspect ]; then echo amd64; exit 0; fi
test "$1 $2 $3 $5" = "image save --output mcp-zuul:ci"
if [ "$EXPORT_STATUS" != 0 ]; then exit "$EXPORT_STATUS"; fi
echo synthetic > manifest.json
if [ "$ARCHIVE" = oci-archive ]; then
    echo 1 > oci-layout
    tar -cf "$4" manifest.json oci-layout
else
    tar -cf "$4" manifest.json
fi
"""
    )
    grype = tmp_path / "grype"
    grype.write_text(
        """#!/bin/sh
set -eu
test "$1" = "--config"
test "$(cat "$2")" = '{}'
if [ "$6" = table ] && [ "${11%%:*}" = sbom ]; then
    test "$GRYPE_DB_AUTO_UPDATE" = false
    test -f "${11#sbom:}"
    cp xml-report "${8#json=}"
    cp xml-inventory "${10#cyclonedx-json=}"
    touch checked-xml
    exit 0
fi
if [ "$6" = json ]; then
    test "$GRYPE_DB_AUTO_UPDATE" = false
    touch checked-control
    cat control.json
    exit 2
fi
test "$3 $4 $5 $6" = "--fail-on high -o table"
test "$GRYPE_DB_VALIDATE_AGE" = true
test "$GRYPE_DB_VALIDATE_BY_HASH_ON_START" = true
test "$GRYPE_INCLUDE_MATCHER_SUPPRESSIONS" = true
test "$GRYPE_MATCH_UPSTREAM_KERNEL_HEADERS" = true
test -z "${GRYPE_ONLY_FIXED:-}${GRYPE_EXCLUDE:-}${SYFT_EXCLUDE:-}"
test "${11%%:*}" = "$ARCHIVE"
test "$(tar -xOf "${11#*:}" manifest.json)" = synthetic
touch scanned
cp report "${8#json=}"
cp inventory "${10#cyclonedx-json=}"
exit "$SCAN_STATUS"
"""
    )
    for program in (docker, grype):
        program.chmod(0o700)
    env = dict(
        os.environ,
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
        TMPDIR=str(tmp_path),
        ARCHIVE=archive,
        EXPORT_STATUS=str(export_status),
        SCAN_STATUS=str(scan_status),
        GRYPE_ONLY_FIXED="true",
        GRYPE_DB_VALIDATE_BY_HASH_ON_START="false",
        GRYPE_EXCLUDE="*",
        SYFT_EXCLUDE="*",
    )
    result = subprocess.run(["sh", SCRIPT], cwd=tmp_path, env=env, check=False)
    assert result.returncode == (export_status or scan_status)
    assert (tmp_path / "scanned").exists() == (export_status == 0)
    assert (tmp_path / "checked-control").exists() == (export_status == scan_status == 0)
    assert (tmp_path / "checked-xml").exists() == (export_status == scan_status == 0)
    assert not list(tmp_path.glob("zuul-image.*"))


@pytest.mark.parametrize(
    "package",
    ["sqlite-libs", "python3-libs", "openssl-libs", "krb5-libs", "mcp-zuul", "gssapi", "mcp"],
)
def test_missing_runtime_package(package):
    report, inventory = evidence()
    inventory["components"] = [item for item in inventory["components"] if item["name"] != package]
    with pytest.raises(ValueError, match="Missing runtime"):
        validate(report, inventory, "amd64", None, 0)


@pytest.mark.parametrize(
    "case", ["rpm-cpu", "old-sqlite", "cataloger", "distro", "duplicate", "os-version", "status"]
)
def test_inconsistent_inventory_and_report(case):
    report, inventory = evidence()
    sqlite = inventory["components"][0]
    if case == "rpm-cpu":
        sqlite["purl"] = sqlite["purl"].replace("x86_64", "aarch64")
    if case == "old-sqlite":
        sqlite["version"] = "3.46.1-7.el10_3"
        sqlite["purl"] = sqlite["purl"].replace("-8.el10", "-7.el10")
    if case == "cataloger":
        sqlite["properties"] = []
    if case == "distro":
        inventory["components"][-1]["name"] = "rhel"
    if case == "duplicate":
        inventory["components"].append(sqlite)
    if case == "os-version":
        report["distro"]["version"] = "10.2"
    if case == "status":
        report["matches"] = [{"vulnerability": {"severity": "Critical"}}]
    with pytest.raises(ValueError):
        validate(report, inventory, "amd64", None, 0)


def test_reject_unverified_database():
    report, inventory = evidence()
    report["descriptor"]["configuration"]["db"]["validate-by-hash-on-start"] = False
    with pytest.raises(ValueError):
        validate(report, inventory, "amd64", None, 0)


def test_reject_vendor_package_without_later_backport():
    report, inventory = evidence()
    sqlite = inventory["components"][0]
    sqlite["version"] = "3.46.1-8.el10_3"
    sqlite["purl"] = sqlite["purl"].replace(".mcp1", "")
    with pytest.raises(ValueError, match="Review the changed SQLite"):
        validate(report, inventory, "amd64", None, 0)


def test_reject_xml_inventory_from_another_build():
    report, inventory = evidence()
    report["source"]["target"]["labels"]["io.github.imatza-rh.mcp-zuul.xml-sbom-sha256"] = "0" * 64
    with pytest.raises(ValueError, match="XML inventory"):
        validate(report, inventory, "amd64", None, 0)


def test_target_alias_blocks_even_below_threshold():
    report, inventory = evidence()
    report["matches"] = [
        {
            "vulnerability": {"id": "vendor-id", "severity": "Medium"},
            "relatedVulnerabilities": [{"id": "CVE-2026-154740"}],
        }
    ]
    assert validate(report, inventory, "amd64", None, 0) == 2
