"""Offline Wolfi package and security feed checks for the SQLite watch."""

import pytest
from scripts.sqlite_vendor import covers, inventory_version, vendor_fixes

FIRST, SECOND = "CVE-2026-154739", "CVE-2026-154740"
TARGETS = frozenset((FIRST, SECOND))


def inventory(cpu="x86_64", version="3.55.0-r1"):
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.7",
        "components": [
            {"type": "operating-system", "name": "wolfi", "version": "20230201"},
            {
                "name": "sqlite-libs",
                "type": "library",
                "version": version,
                "publisher": "wolfi",
                "purl": f"pkg:apk/wolfi/sqlite-libs@{version}?arch={cpu}&distro=wolfi-20230201&upstream=sqlite",
            },
        ],
    }


def feed(**packages):
    return {
        "reponame": "wolfi",
        "archs": ["x86_64", "aarch64"],
        "packages": [{"pkg": {"name": k, "secfixes": v}} for k, v in packages.items()],
    }


@pytest.mark.parametrize(("arch", "cpu"), [("amd64", "x86_64"), ("arm64", "aarch64")])
def test_inventory_requires_one_matching_library(arch, cpu):
    sbom = inventory(cpu)
    assert inventory_version(sbom, arch=arch) == "3.55.0-r1"
    library = sbom["components"].pop()
    with pytest.raises(ValueError):
        inventory_version(sbom, arch=arch)
    sbom["components"].extend([library, library])
    with pytest.raises(ValueError):
        inventory_version(sbom, arch=arch)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("x86_64", "aarch64"),
        ("wolfi/", "alpine/"),
        ("3.55.0-r1", "3.55.0-r2"),
        ("upstream=sqlite", "upstream=other"),
        ("arch=x86_64", "arch=x86_64&arch=aarch64"),
    ],
)
def test_mismatched_package_identity(old, new):
    sbom = inventory()
    pkg = sbom["components"][1]
    pkg["purl"] = pkg["purl"].replace(old, new)
    with pytest.raises(ValueError):
        inventory_version(sbom, arch="amd64")


def test_vendor_requires_positive_fix_for_each_target():
    data = feed(sqlite={"0": [FIRST], "3.55.0-r1": [SECOND]}, other={"3.55.0-r1": [FIRST]})
    fixes = vendor_fixes(data, TARGETS)
    assert fixes == {FIRST: set(), SECOND: {"3.55.0-r1"}}
    assert not covers("3.55.0-r2", fixes)
    data["packages"].extend(feed(**{"sqlite-libs": {"3.55.0-r10": [FIRST]}})["packages"])
    fixes = vendor_fixes(data, TARGETS)
    assert not covers("3.55.0-r2", fixes)
    assert covers("3.55.0-r10", fixes)
    assert covers("3.55.0.1-r0", fixes)
    assert covers("3.55.1-r0", fixes)


@pytest.mark.parametrize(
    "data",
    [
        feed(other={}),
        feed(sqlite={"3.55.0-r1": FIRST}),
        feed(sqlite={"3.55.0-r1": [FIRST, None]}),
        dict(feed(sqlite={}), reponame="other"),
        dict(feed(sqlite={}), archs=["x86_64"]),
    ],
)
def test_reject_invalid_feed(data):
    with pytest.raises(ValueError):
        vendor_fixes(data, TARGETS)


@pytest.mark.parametrize(
    "value", ["3.55-r1", "3.55.0-r01", "3.55.0-r1\nstatus=ready", "3.55.0-r\uff11"]
)
def test_reject_noncanonical_versions(value):
    with pytest.raises(ValueError):
        inventory_version(inventory(version=value), arch="amd64")
    with pytest.raises(ValueError):
        vendor_fixes(feed(sqlite={value: [FIRST]}), TARGETS)
