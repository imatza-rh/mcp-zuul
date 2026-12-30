# Security Policy

## Reporting Vulnerabilities

**Do not open public issues for security vulnerabilities.**

Please report vulnerabilities via [GitHub Security Advisories](https://github.com/imatza-rh/mcp-zuul/security/advisories/new).

You will receive an acknowledgment within 48 hours and a detailed response within 7 days.

## Supported Versions

| Version | Supported |
|---------|-----------|
| 0.11.x  | Yes       |
| 0.10.x  | Yes       |
| < 0.10  | No        |

## Security Controls

mcp-zuul implements the following security measures:

- **Auth token protection**: `_BearerAuth` (httpx Auth subclass) on the API client. httpx strips Authorization headers on cross-origin redirects. Log fetches use a separate unauthenticated client (`log_client`) as defense-in-depth.
- **Kerberos session safety**: `asyncio.Lock` serializes re-authentication to prevent concurrent session corruption.
- **Streaming size caps**: Log downloads are capped at 10 MB (`stream_log`) and 20 MB (`fetch_log_url`) via streaming to prevent memory exhaustion.
- **XML safety**: JUnit XML parsing uses `defusedxml` (not stdlib `xml.etree.ElementTree`) to prevent entity expansion attacks on untrusted test artifacts.
- **Path traversal protection**: `safepath()` rejects `..` segments in URL paths. `browse_build_logs` and `get_build_log` validate `log_name` and `path` parameters.
- **Log search** uses non-backtracking Rust regex for user patterns, with a 512-character pattern limit and a 1,000-character search window per line.
- **Read-only by default**: Write tools (enqueue, dequeue, autohold) are removed from the server entirely when `ZUUL_READ_ONLY=true` (default). LLMs cannot invoke tools that don't exist.
- **Input validation**: All user-facing parameters are validated before use. Limits enforced on pagination (max 100), log lines (max 500), and response sizes.
- **Supply-chain integrity**: Docker images are built with SBOM generation and provenance attestation. PyPI releases use OIDC Trusted Publishing.
- **Dependency auditing** covers resolved Python packages including optional extras, pull request dependency changes and the runtime container.
- **OpenSSF Scorecard**: Weekly scorecard scans publish results to GitHub Security.

## Security checks

Every confirmed vulnerability needs a regression test that fails before the fix
and passes afterward. For #47, CI checks both the engine used by the MCP tool
and the source code for dynamic Python regex patterns. Keep these checks even
when general-purpose scanners produce no findings.

CodeQL runs separately for Python and GitHub Actions. The local policy fails
on High and Critical security results and on Medium results tagged with the
input, access control, disclosure or resource CWEs in `scripts/check_codeql.py`.
Other security results remain visible for review. The policy checks the whole
report, including existing findings. A missing or malformed report fails CI.

Only a Medium CodeQL result can have a temporary exception. Request review
of an entry in `.github/security-exceptions.json` with the exact `rule` ID,
repository-relative `path`, a `reason` documenting the risk and mitigation,
and an `expires` date in YYYY-MM-DD format. The exception stops working at
the start of that date in UTC. Remove it when the fix lands. These exceptions never apply
to regex, secret, dependency or image checks. Gitleaks filters one exact
false positive in the authentication link in `docs/index.md`. The scanner
test verifies that a synthetic secret in that file still fails.

Require the security jobs and CodeQL results in the default branch ruleset
to block merges. If the ruleset names the old `codeql` job, replace it with
both `codeql (python)` and `codeql (actions)` after they run successfully. Review changes to workflows, scanner versions, policy and
exceptions alongside the code. Report exposed credentials privately and
revoke them immediately.

## Best Practices for Users

- Never hardcode `ZUUL_AUTH_TOKEN` in config files — use environment variables
- Use `ZUUL_VERIFY_SSL=true` (default) in production
- Keep `ZUUL_READ_ONLY=true` (default) unless write operations are explicitly needed
- For Docker, forward tokens without values: `-e ZUUL_AUTH_TOKEN` (inherits from host)
- Use `ZUUL_ENABLED_TOOLS` to restrict tool exposure to only what's needed
- Pin container images to a specific digest for reproducible deployments
