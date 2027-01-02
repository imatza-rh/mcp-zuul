# Contributing to mcp-zuul

Contributions welcome! Please open an issue first to discuss significant changes.

## Development Setup

```bash
git clone https://github.com/imatza-rh/mcp-zuul.git
cd mcp-zuul
uv sync --extra dev
```

## Running Tests

```bash
uv run pytest tests/ -v              # all tests
uv run pytest tests/ -v -k "name"    # single test
make test                            # branch coverage and ten slowest tests
make lint                            # Ruff, formatting, security rules
make typecheck                       # mypy
make audit                           # dependency advisories
make security-patterns               # Semgrep fixtures and production regex policy
make smoke                           # build packages and test an isolated wheel
make docs-check                      # generated tool reference and strict MkDocs build
make check                           # run all the make targets above
```

CI runs the suite on Python 3.11 through 3.14 with a 90% combined statement and
branch coverage floor. `make test` blocks network sockets while allowing Unix
sockets for the asyncio event loop. Log tests use synthetic inputs and check peak allocations
and formatting work so runner speed does not determine the result. Keep tests
independent of live Zuul services and credentials.

Run `make generate-docs` after changing tool descriptions. Package builds, docs
and dependency audits need network access. The security workflow audits the
resolved dependencies, including optional extras, on pull requests, pushes to
`main` and a weekly schedule. The smoke test starts the installed server over
stdio and calls a loopback Zuul stub.

The regex policy uses a pinned Semgrep version through `uvx` with metrics
disabled. The weekly run raises the deterministic property test budget from
80 to 400 examples per property. See [the security policy](SECURITY.md)
for required regression tests and CodeQL thresholds.

The [fuzz workflow](.github/workflows/fuzz.yml) runs 5,000 seeded inputs
on pull requests and pushes to `main`. Weekly and manual runs use a
120-second budget. To reproduce the short run in a clean Linux x86-64
checkout, use the pinned CPython 3.12 Atheris wheel.

```bash
uv sync --locked --no-editable --no-default-groups --python 3.12
uv pip install --only-binary=:all: --require-hashes --no-deps -r requirements-fuzz.txt
.venv/bin/python -I scripts/fuzz_targets.py -seed=47 -runs=5000 -rss_limit_mb=2048
```

The driver checks for branch probes in both target modules before fuzzing
and compares log lines and counts against `str.splitlines()`. When updating
Atheris, verify the probe check against the new wheel.

Additional local checks require separate tools.

- Run `make workflows` with Go and ShellCheck for workflow and shell lint.
- Run `make security-secrets` with Gitleaks 8.30.1 to scan tracked files,
  including unstaged edits. Stage new files first. With full history, use
  `bash scripts/check_secrets.sh range BASE_SHA HEAD_SHA` with full commit
  IDs to include intermediate commits. Weekly and manual security runs
  scan all fetched history. Only use synthetic credentials in tests.
- Run `make container-check` with Docker to build the runtime and test MCP
  stdio, non-root access, TLS trust and the Kerberos mechanism offline.
  The runtime uses signed packages from Oracle Linux 10, with the rebuilds
  described below. It includes Python 3.12 without a shell or package manager. Review the multi-platform
  digest and both native CI jobs when updating the base image.
  `make security-image` also scans that image with Grype 0.124.0 and a current
  vulnerability database. High and Critical findings fail even when there is
  no fix. CI verifies release archive checksums before installing scanners.
- Run `python3 -I scripts/check_codeql.py DIRECTORY --exceptions .github/security-exceptions.json`
  with a directory of CodeQL SARIF files and Python 3.11 or newer.

The Docker tag workflow builds AMD64 and ARM64 images in parallel on
native runners. Each build exports an OCI archive with its own SBOM
and provenance. A read-only job downloads both archives by artifact ID,
verifies the Buildx digests, platforms, source labels and attestation subjects, then
combines the original descriptors into one index. The job scans both
platforms with the same Grype database and checks each result against
its platform's manifest digest. To run
the gate locally with Grype, Skopeo and jq, use
`bash scripts/check_release.sh release.tar sha256:<index-digest>`.
Only a successful build hands the archive to the publish job. That
job checks the archive checksum before registry login and preserves
the scanned digests, SBOM and provenance when copying each tag.

Changes to the Docker workflows and release scan scripts exercise both
native builds and the final scan on pull requests. Publication is skipped.
If the latest stable GitHub release has no versioned image, run the Docker
workflow on main with the existing tag as the `tag` input. It verifies
that the tag belongs to main, builds that exact commit and rechecks the
release, revision and registry before publishing. The GitHub attestation
identifies the recovery workflow on main. The image revision label and
BuildKit provenance identify the tagged source. Inspect any partial
publication separately. Never move a release tag to retry a build.

## Release and Pages checks

The release build runs without publish credentials. PyPI and the GitHub
release download the same distributions by immutable artifact ID and reject a
digest mismatch. Use `gh attestation verify FILE --repo imatza-rh/mcp-zuul`
to check a downloaded wheel or source archive. The MCP Registry job checks
the publisher archive before extracting it. Update its SHA-256 alongside the
version after verifying the upstream release.

CI and Pages run `make docs-ci` on Linux x86-64. Refresh the wheel hashes on
that platform with CPython 3.13, review changes and repeat the strict build.

```bash
python3.13 -m pip install --dry-run --ignore-installed --only-binary=:all: --report - --quiet mkdocs-material |
  jq -r '.install[] | "\(.metadata.name | ascii_downcase | gsub("[_.]+"; "-"))==\(.metadata.version) --hash=sha256:\(.download_info.archive_info.hashes.sha256)"' |
  LC_ALL=C sort > requirements-docs.txt
make docs-ci
```

## Container dependencies

The release uses a digest-pinned Oracle Linux 10 builder. DNF verifies
package signatures in the builder and the separate runtime root. Only
the runtime root and virtual environment ship. Keep the RPM database
and the Python package metadata intact. CI rejects missing packages,
a different OS or architecture, and ignored findings. It also requires
the same Grype database to detect both SQLite CVEs in the previous
Oracle RPM. Review the package pins and controls on every base update.

[Oracle's security update](https://linux.oracle.com/errata/ELSA-2026-120622.html)
fixes CVE-2026-154739 and CVE-2026-154740 in `3.46.1-8.el10_3`.
The build checks the signed library digest for each CPU. It also rebuilds
the signed Oracle source package with the later
[FTS5 bounds checks](https://sqlite.org/src/info/d24f3115a8bd)
for [CVE-2026-159452](https://www.cve.org/CVERecord?id=CVE-2026-159452).
Two test-only patches preserve the full SQLite suite. The Tcl harness
rechecks the notification flag after each condition variable wake. Its
EXPLAIN formatter prints `<vtab>` for the non-text VCheck P4 operand
so the output channel can write the row. Both patches leave the SQL,
test assertions and installed library unchanged.
The extra RPM release suffix `.mcp1` identifies our local build.
Compare the source hashes, exported symbols and SQLite options before
installing it. The offline smoke test checks the loaded library's hash,
OAuth storage and column-filtered FTS5 queries. Once Oracle covers the
later fix, remove the rebuild, refresh the pins and keep the smoke tests.

[Python's XML advisory](https://mail.python.org/archives/list/security-announce@python.org/thread/PNY5OMBDPM2FRUZTWFFPJ6LISWKV627K/)
requires both updated CPython bindings and Expat 2.8 or newer.
The service venv uses CPython 3.12.16 XML modules rebuilt against
[the 2.12.0 preview](https://github.com/libexpat/libexpat/pull/1616).
GitHub signed the [test merge](https://github.com/libexpat/libexpat/commit/6ac34cceb359b2db1fd7296cec09c097896cb4b5).
This signature authenticates the merge object. The maintainer has yet to
publish a signed release. The build pins the archive checksum, checks the
commit against [GitHub's signing key](https://github.com/web-flow.gpg)
and compares the entire extracted Git tree before compiling. A missing
archive or failed check stops the build. Never substitute the moving PR ref.
Replace the preview with a signed stable release when available. To refresh
this pin, verify the source against the published fixes, export the signed
commit with `git cat-file commit <sha> | base64`, update the build and inventory
together, and repeat the tests and both architecture scans.
The system packages remain in the RPM inventory.
Grype also scans [the extra components](scripts/xml-components.cdx.json)
directly because nested inventories can be missed. Remove the private
modules when both system bindings use the stronger salt API.

## Wolfi availability monitor

The [Wolfi SQLite fixes workflow](.github/workflows/sqlite-watch.yml) runs
daily at 07:37 UTC and on manual dispatch. Each native runner builds the
[isolated vendor image](scripts/wolfi.Dockerfile) without cached packages.
This image is never published. The monitor provides evidence for a future
runtime review and cannot authorize a release.

A successful run can report **waiting**. Read the summary for each CVE.
For **ready for manual review**, both CPUs must see the same package version
and Grype database timestamp. For each CVE, Wolfi and Grype must agree on
a positive fixed revision covered by the installed APK. The image must
contain the expected package and have neither a match nor an ignored
match for those CVEs. The same database must still detect both CVEs on
the affected `3.55.0-r0` package. Missing scan evidence or a failed
control fails the workflow.

To reproduce a probe from the checkout, use Docker and the pinned Grype
release and run `python3 -I scripts/watch_sqlite.py amd64` or substitute
`arm64` on that architecture.

The first ready scheduled run in `imatza-rh/mcp-zuul` opens one GitHub
issue mentioning `@imatza-rh` and linking to the run. Only the
notification job has issue write access. It runs without a checkout.
Manual runs and forks are read-only. A failed lookup stops the job.

The job checks open and closed issues created by GitHub Actions for
the advisory pair's hidden marker or original title. Keep at least one
of those identifiers when editing the issue. Later runs link to it in
the summary, even after a version change. Closing it acknowledges the
alert. The workflow never reopens it, comments on it, removes patches
or changes the High gate.

## Adding a New Tool

Tools live in `src/mcp_zuul/tools/` as domain-specific submodules:

| Submodule | Domain |
|-----------|--------|
| `_builds.py` | Build listing, failures, diagnosis |
| `_logs.py` | Log reading, grep, browsing |
| `_status.py` | Pipeline status, change status, flaky detection |
| `_config.py` | Jobs, projects, nodes, labels, semaphores |
| `_write.py` | Enqueue, dequeue, promote, autohold |
| `_tests.py` | JUnit XML test result parsing |
| `_logjuicer.py` | ML-based log anomaly detection |
| `_console.py` | Live WebSocket console streaming (optional dep: `websockets`) |

To add a tool:

1. Add the function to the appropriate submodule (or create a new `_domain.py` if none fits)
2. Decorate with `@mcp.tool(title="Human Title", annotations=_READ_ONLY)` and `@handle_errors`
3. Pass an annotation from `_common.py` as `annotations=` arg: `_READ_ONLY`, `_WRITE`, or `_DESTRUCTIVE`
4. All tools must return JSON strings (use `json.dumps()`)
5. Accept optional `tenant` param — use `_tenant(ctx, tenant)` for simple tools, or `_resolve(ctx, uuid, tenant, url, "build")` for tools that also accept a `url` param (these are alternative patterns, not both)
7. Re-export the function from `tools/__init__.py` (tests import from `mcp_zuul.tools`)
8. Add tests in `tests/` using `respx` for HTTP mocking and `mock_ctx` fixture
9. Update the tool count in `README.md`, `CLAUDE.md`, and `tools/__init__.py` docstring

A minimal tool looks like this (`_logjuicer.py` is a good reference at ~80 lines):

```python
import json
from mcp.server.mcpserver import Context
from ..errors import handle_errors
from ..helpers import api, clean, safepath
from ..helpers import tenant as _tenant
from ..server import mcp
from ._common import _READ_ONLY

@mcp.tool(title="My Tool Name", annotations=_READ_ONLY)
@handle_errors
async def my_tool(ctx: Context, tenant: str = "") -> str:
    """One-line description shown to LLMs.

    Args:
        tenant: Tenant name (uses default if empty)
    """
    t = _tenant(ctx, tenant)
    data = await api(ctx, f"/tenant/{safepath(t)}/my-endpoint")
    return json.dumps(clean(data))
```

## Adding a New Prompt or Resource

- Prompts go in `src/mcp_zuul/prompts.py` with `@mcp.prompt()`
- Resources go in `src/mcp_zuul/resources.py` with `@mcp.resource()`
- Both use the same helpers (`api`, `safepath`, `clean`, `_tenant`)

## Commit Convention

Commits follow `[SCOPE] Subject` format:
- Scopes: FEATURE, BUGFIX, DOCS, STYLE, REFACTOR, PERFORMANCE, TEST, CHORE, CI, SECURITY
- Subject: imperative mood, max 50 chars
- Body: wrap at 72 chars, explain *why* not *what*

## Code Style

- Ruff enforces formatting and lint rules (see `pyproject.toml`)
- Line length: 100 characters
- Target: Python 3.11+
- All tools return JSON strings via `json.dumps()`
- Use `clean()` to strip None values from dicts (saves tokens)
- Use `safepath()` for URL path segments (prevents traversal)
