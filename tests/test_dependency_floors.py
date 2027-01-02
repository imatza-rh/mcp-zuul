"""Check the requirements published to installers that do not read uv.lock."""

from importlib.metadata import requires, version

import pytest
from packaging.requirements import Requirement


@pytest.mark.parametrize(
    ("name", "affected"),
    [
        ("anyio", "4.14.1"),  # GHSA-82r6-8w77-94w6, GHSA-5p39-cfhj-2xmp
        ("mcp", "2.1.0"),  # GHSA-qx49-fqc8-xw99 and the other SDK fixes in 2.2.0
    ],
)
def test_runtime_requirement_excludes_affected_releases(name, affected):
    dependencies = [Requirement(raw) for raw in requires("mcp-zuul")]
    (requirement,) = [dep for dep in dependencies if dep.name == name and dep.marker is None]
    assert affected not in requirement.specifier
    assert version(name) in requirement.specifier
