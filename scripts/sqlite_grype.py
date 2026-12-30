"""Validate Grype evidence for the Wolfi SQLite watch. Never filter a scanner result."""

import re
from datetime import datetime

from scripts.sqlite_vendor import CPUS, TARGETS, advisory_id

_PACKAGES = {"sqlite", "sqlite-libs"}


def matched_targets(match: dict) -> set[str]:
    related = match["relatedVulnerabilities"]
    if not isinstance(related, list):
        raise ValueError("Invalid Grype related vulnerabilities")
    ids = {v["id"] for v in (match["vulnerability"], *related)}
    if "" in ids:
        raise ValueError("Missing Grype vulnerability ID")
    return set(map(advisory_id, ids)) & TARGETS


def check_scan(
    report: dict, *, arch: str, version: str, image_id: str, exit_code: int
) -> tuple[str, set[str]]:
    """Bind the full High scan to the image and return DB time and outstanding target IDs."""
    try:
        descriptor = report["descriptor"]
        config = descriptor["configuration"]
        status = descriptor["db"]["status"]
        built = status["built"]
        if (
            status["valid"] is not True
            or config["db"]["validate-age"] is not True
            or config["db"]["validate-by-hash-on-start"] is not True
            or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)",
                built,
            )
        ):
            raise ValueError("Invalid Grype database")
        datetime.fromisoformat(built)
        filters = (
            "only-fixed",
            "only-notfixed",
            "ignore-wontfix",
            "ignore",
            "exclude",
            "vex-documents",
        )
        if (
            descriptor["name"] != "grype"
            or config["fail-on-severity"] != "high"
            or config["include-matcher-suppressions"] is not True
            or any(config[key] for key in filters)
        ):
            raise ValueError("Expected unfiltered Grype High scan")

        image = report["source"]["target"]
        if (
            report["source"]["type"] != "image"
            or image["imageID"] != image_id
            or image["os"] != "linux"
            or image["architecture"] != arch
            or report["distro"]["name"] != "wolfi"
            or config["distro"]
        ):
            raise ValueError("Unexpected Grype image or distribution")

        matches = report["matches"]
        ignored = report.get("ignoredMatches", [])
        if not isinstance(matches, list) or not isinstance(ignored, list):
            raise ValueError("Invalid Grype match lists")
        if any(matched_targets(m) for m in ignored):
            raise ValueError("Grype ignored a target vulnerability")

        expected_arch = CPUS[arch]
        outstanding = set()
        expected_exit = 0
        for match in matches:
            package = match["artifact"]
            if package["name"] in _PACKAGES and (
                package["type"] != "apk"
                or package["architecture"] != expected_arch
                or package["version"] != version
            ):
                raise ValueError("Unexpected SQLite package in Grype scan")
            outstanding.update(matched_targets(match))
            if match["vulnerability"]["severity"] in {"High", "Critical"}:
                expected_exit = 2
        if exit_code != expected_exit:
            raise ValueError("Grype status disagrees with its High findings")
        return built, outstanding
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Malformed Grype scan") from exc


def fixed_versions(records: list) -> dict[str, set[str]]:
    """Collect positive Wolfi fixes, excluding Grype's '< 0' unaffected records."""
    if not isinstance(records, list):
        raise ValueError("Invalid Grype database search results")
    versions = {cve: set() for cve in TARGETS}
    try:
        for record in records:
            vuln = record["vulnerability"]
            cve = advisory_id(vuln["id"])
            if cve not in TARGETS or vuln["provider"] != "wolfi" or vuln["status"] != "active":
                continue
            if not isinstance(record["packages"], list):
                raise ValueError("Invalid Grype package list")
            for entry in record["packages"]:
                if (
                    entry["namespace"] != "wolfi:distro:wolfi:rolling"
                    or entry["package"]["ecosystem"] != "apk"
                    or entry["package"]["name"] not in _PACKAGES
                ):
                    continue
                for affected in entry["detail"]["ranges"]:
                    fix = affected.get("fix", {})
                    if fix.get("state") != "fixed" or fix["version"] == "0":
                        continue
                    version = fix["version"]
                    if (
                        affected["version"]["type"] != "apk"
                        or affected["version"]["constraint"] != f"< {version}"
                        or not re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+){2,3}-r[0-9]+", version)
                    ):
                        raise ValueError("Invalid Wolfi fixed version or affected range")
                    versions[cve].add(version)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Malformed Grype database search result") from exc
    return versions
