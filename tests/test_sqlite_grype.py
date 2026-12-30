"""Offline positive and negative evidence for the SQLite watch, using Grype 0.124 JSON."""

import pytest
from scripts.sqlite_grype import check_scan, fixed_versions
from scripts.sqlite_vendor import TARGETS

FIRST, SECOND = sorted(TARGETS)
IMAGE = "sha256:" + "a" * 64
BUILT = "2026-12-30T06:20:26Z"
VERSION = "3.55.0-r1"


def finding(identifier, severity="High"):
    return {
        "vulnerability": {"id": identifier, "severity": severity},
        "relatedVulnerabilities": [],
        "artifact": {
            "name": "sqlite-libs",
            "type": "apk",
            "version": VERSION,
            "architecture": "x86_64",
        },
    }


@pytest.fixture
def report():
    return empty_scan()


def empty_scan():
    return {
        "descriptor": {
            "name": "grype",
            "db": {"status": {"valid": True, "built": BUILT}},
            "configuration": {
                "fail-on-severity": "high",
                "only-fixed": False,
                "only-notfixed": False,
                "ignore-wontfix": "",
                "ignore": None,
                "exclude": [],
                "vex-documents": [],
                "distro": "",
                "include-matcher-suppressions": True,
                "db": {"validate-age": True, "validate-by-hash-on-start": True},
            },
        },
        "source": {
            "type": "image",
            "target": {"architecture": "amd64", "imageID": IMAGE, "os": "linux"},
        },
        "distro": {"name": "wolfi"},
        "matches": [],
    }


def check(report, code=0):
    return check_scan(report, arch="amd64", version=VERSION, image_id=IMAGE, exit_code=code)


def test_scan_counts_lower_severities_and_aliases(report):
    assert check(report) == (BUILT, set())
    alias = finding("CGA-test", "Medium")
    alias["relatedVulnerabilities"].append({"id": FIRST.lower()})
    report["matches"] = [alias]
    assert check(report) == (BUILT, {FIRST})
    report["matches"].append(finding(SECOND))
    assert check(report, 2) == (BUILT, TARGETS)


def test_unrelated_critical_still_counts_towards_exit_code(report):
    report["matches"] = [finding("CVE-2026-111111", "Critical")]
    assert check(report, 2) == (BUILT, set())
    with pytest.raises(ValueError):
        check(report, 0)


def test_arm64_and_ghsa(report):
    report["source"]["target"]["architecture"] = "arm64"
    match = finding("GHSA-7hgg-ggrc-55cr")
    match["artifact"]["architecture"] = "aarch64"
    report["matches"] = [match]
    assert check_scan(report, arch="arm64", version=VERSION, image_id=IMAGE, exit_code=2) == (
        BUILT,
        {SECOND},
    )


@pytest.mark.parametrize("code", [1, 2, 3])
def test_scanner_error_or_threshold_mismatch(report, code):
    with pytest.raises(ValueError):
        check(report, code)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("distro.name", "alpine"),
        ("source.target.imageID", "sha256:" + "b" * 64),
        ("source.target.architecture", "arm64"),
        ("descriptor.db.status.built", "bad timestamp"),
        ("descriptor.db.status.valid", False),
        ("descriptor.configuration.db.validate-age", False),
        ("descriptor.configuration.db.validate-by-hash-on-start", False),
        ("descriptor.configuration.include-matcher-suppressions", False),
        ("descriptor.configuration.fail-on-severity", "critical"),
        ("descriptor.configuration.only-fixed", True),
        ("descriptor.configuration.ignore", [{"vulnerability": FIRST}]),
        ("descriptor.configuration.vex-documents", ["vex.json"]),
        ("matches", {}),
        ("matches", [{}]),
        ("ignoredMatches", [finding(FIRST)]),
        ("ignoredMatches", [finding("CGA-c65c-9j8w-f6wg")]),
    ],
)
def test_untrusted_scan(report, field, value):
    obj = report
    *path, key = field.split(".")
    for part in path:
        obj = obj[part]
    obj[key] = value
    with pytest.raises(ValueError):
        check(report)


@pytest.mark.parametrize("field", ["architecture", "version", "type"])
def test_sqlite_must_be_the_tested_apk(report, field):
    match = finding(FIRST)
    match["artifact"][field] = "other"
    report["matches"].append(match)
    with pytest.raises(ValueError):
        check(report, 2)


def record(identifier, version, package="sqlite"):
    return {
        "vulnerability": {"id": identifier, "provider": "wolfi", "status": "active"},
        "packages": [
            {
                "os": {"name": "wolfi", "version": "rolling"},
                "package": {"name": package, "ecosystem": "apk"},
                "namespace": "wolfi:distro:wolfi:rolling",
                "detail": {
                    "ranges": [
                        {
                            "version": {"type": "apk", "constraint": f"< {version}"},
                            "fix": {"version": version, "state": "fixed"},
                        }
                    ],
                },
            }
        ],
    }


def test_only_positive_vendor_evidence_for_each_id():
    assert fixed_versions([]) == {FIRST: set(), SECOND: set()}
    assert fixed_versions([record(FIRST, VERSION), record(SECOND, "0")]) == {
        FIRST: {VERSION},
        SECOND: set(),
    }
    assert fixed_versions([record(FIRST, VERSION), record(SECOND, VERSION, "sqlite-libs")]) == {
        FIRST: {VERSION},
        SECOND: {VERSION},
    }


@pytest.mark.parametrize("records", [None, {}, [{}], [{"vulnerability": {}}]])
def test_broken_database_results_fail(records):
    with pytest.raises(ValueError):
        fixed_versions(records)


def test_out_of_scope_records_do_not_supply_fixes():
    withdrawn = record(FIRST, VERSION)
    withdrawn["vulnerability"]["status"] = "withdrawn"
    other = record(SECOND, VERSION)
    other["vulnerability"]["provider"] = "alpine"
    wrong_namespace = record(FIRST, VERSION)
    wrong_namespace["packages"][0]["namespace"] = "alpine:distro:alpine:edge"
    unfixed = record(SECOND, VERSION)
    unfixed["packages"][0]["detail"]["ranges"][0]["fix"]["state"] = "not-fixed"
    assert fixed_versions([withdrawn, other, wrong_namespace, unfixed]) == {
        FIRST: set(),
        SECOND: set(),
    }


def test_check_fix_applies_to_range():
    version = "3.55.0.1-r0"
    result = record(FIRST, version)
    assert fixed_versions([result])[FIRST] == {version}
    result["packages"][0]["detail"]["ranges"][0]["version"]["constraint"] = "< 0"
    with pytest.raises(ValueError):
        fixed_versions([result])
