"""Check Wolfi SQLite inventory and published security revisions."""

import re
from urllib.parse import parse_qs

CPUS = {"amd64": "x86_64", "arm64": "aarch64"}
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"[1-9][0-9]{{0,8}}(?:\.{_NUMBER}){{2,3}}-r{_NUMBER}")
TARGETS = frozenset({"CVE-2026-154739", "CVE-2026-154740"})
# Wolfi OSV reports the same upstream IDs but distinct advisories on each CPU.
_ALIASES = {
    "GHSA-P39X-CF59-8P6V": "CVE-2026-154739",
    "CGA-C65C-9J8W-F6WG": "CVE-2026-154739",
    "CGA-PHJQ-WG36-J99W": "CVE-2026-154739",
    "GHSA-7HGG-GGRC-55CR": "CVE-2026-154740",
    "CGA-XQRV-2GXW-FM8X": "CVE-2026-154740",
    "CGA-HF7M-PGJ4-RXH7": "CVE-2026-154740",
}


def advisory_id(key: str) -> str:
    """Use one identity in the live feed, Grype DB, scan and affected control."""
    key = key.upper()
    return _ALIASES.get(key, key)


def _version_key(version: str) -> tuple[tuple[int, ...], int]:
    # Only compare canonical numeric SQLite releases. Other APK versions
    # (suffixes, leading zeroes, etc.) need apk's own ordering rules.
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError("Unexpected SQLite APK version")
    release, revision = version.split("-r")
    return tuple(map(int, release.split("."))), int(revision)


def covers(version: str, fixes: dict[str, set[str]]) -> bool:
    """Require an installed fix for every target, including backported revisions."""
    installed = _version_key(version)
    return bool(fixes) and all(
        any(_version_key(fixed) <= installed for fixed in versions) for versions in fixes.values()
    )


def inventory_version(sbom: dict, *, arch: str) -> str:
    """Require one Wolfi sqlite-libs package on the requested CPU in Grype's SBOM."""
    if sbom.get("bomFormat") != "CycloneDX" or sbom.get("specVersion") != "1.7":
        raise ValueError("Expected a CycloneDX 1.7 inventory")
    components = sbom["components"]
    (system,) = (p for p in components if p["type"] == "operating-system")
    (library,) = (p for p in components if p["name"] == "sqlite-libs")
    version = library["version"]
    _version_key(version)
    identity, _, query = library["purl"].partition("?")
    if (
        system["name"] != "wolfi"
        or library["publisher"] != "wolfi"
        or library["type"] != "library"
        or identity != f"pkg:apk/wolfi/sqlite-libs@{version}"
        or parse_qs(query, strict_parsing=True, keep_blank_values=True)
        != {"arch": [CPUS[arch]], "distro": [f"wolfi-{system['version']}"], "upstream": ["sqlite"]}
    ):
        raise ValueError("SQLite inventory does not match the Wolfi runtime")
    return version


def vendor_fixes(feed: dict, targets: frozenset[str]) -> dict[str, set[str]]:
    """Read Wolfi SecDB. Version zero denotes an unaffected record, not a fix."""
    if feed["reponame"] != "wolfi" or not set(CPUS.values()).issubset(feed["archs"]):
        raise ValueError("Expected Wolfi security data for both architectures")
    fixes: dict[str, set[str]] = {target: set() for target in targets}
    seen = set()
    for entry in feed["packages"]:
        package = entry["pkg"]
        name = package["name"]
        if name not in ("sqlite", "sqlite-libs"):
            continue
        if name in seen or not isinstance(package["secfixes"], dict):
            raise ValueError("Invalid SQLite security record")
        seen.add(name)
        for version, ids in package["secfixes"].items():
            if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                raise ValueError("Invalid SQLite advisory list")
            if version != "0":
                for target in targets.intersection(map(advisory_id, ids)):
                    _version_key(version)
                    fixes[target].add(version)
    if not seen:
        raise ValueError("Wolfi security data lacks SQLite")
    return fixes
