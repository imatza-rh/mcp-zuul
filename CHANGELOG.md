# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [0.12.0] - 2026-12-31

### Security
- Grep patterns in `get_build_log`, `tail_build_log`, and `browse_build_logs` are compiled with a non-backtracking Rust regex engine, eliminating regular-expression denial-of-service from pathological patterns (#47). Lookaround and backreference constructs are rejected up front with a clear error message
- Log reads are bounded server-wide: total streaming memory budget, concurrent-read cap with a bounded queue, and a per-read deadline (defaults: 150 MiB budget, 5 concurrent reads, 10 queued, 300s deadline)
- Weekly Atheris fuzzing of the log-text parsers and bounded log-search machinery (`scripts/fuzz_targets.py`, scheduled via `.github/workflows/fuzz.yml`)

### Added
- `has_more` field in log-tool responses marking truncated or partial results so callers know when to page
- Configuration knobs for the log-read bounds: `ZUUL_LOG_BUDGET_MIB`, `ZUUL_LOG_MAX_ACTIVE`, `ZUUL_LOG_MAX_QUEUE`, `ZUUL_LOG_DEADLINE`
- `browse_build_logs` returns log content in pages of up to 200 lines

### Changed
- CI test matrix adds Python 3.14; pull requests (including stacked ones) run container build gates on amd64 and arm64 plus audit, dependency-review, pattern-policy, secrets, docs, and workflow checks
- `uv.lock` is committed to the repository and installs use `--locked` for reproducible environments
- Release pipeline split into least-privilege jobs (build, publish, attest, registry) with digest-verified artifact handoff between stages
- Failed diagnosis workers are drained before their slots are released; duplicate build formatting and overlapping API reads removed

### Fixed
- Grep fast-path probe lowercases the query before matching, so queries containing uppercase letters are no longer misreported as zero matches
- SQLite RPM `tcltest` segfault in container image builds fixed via upstream-compatible test patches
- Grype scanner database hash validation enabled at all scan gates

### Performance
- Log grep is ~3.5x faster with ~61% lower peak memory on a 10 MB log benchmark; sparse and long log records skip redundant scans during result counting

## [0.11.1] - 2026-11-18

### Fixed
- Double decoding of streamed log responses - stale `Content-Encoding` and `Content-Length` headers are stripped when a bounded stream is reassembled, preventing spurious corrupted-gzip retries when fetching `job-output.json` and log files (#38)

## [0.11.0] - 2026-08-16

### Added
- `investigate_change` composite tool - combines builds, diagnosis, and autohold lookup for a change into a single call, replacing 3-4 separate tool calls
- `tenant_health` prompt - assesses overall Zuul tenant health (components, config errors, node pool)
- `diagnose_queue_delay` prompt - diagnoses why jobs are queued or delayed (nodes, semaphores, system state)
- Progressive summary in `list_builds` response - includes `result_counts` and `latest_failure_uuid` to help decide whether to drill deeper
- `brief` parameter on `get_build` and `get_status` for compact responses during polling
- POST_FAILURE phase-aware classification - prioritizes run-phase errors over post-run cleanup noise
- `fetch-output.log` detection in `diagnose_build` (non-brief mode)
- `rescued_count` and `inner_failures_note` in brief mode root cause output
- Natural-language `summary` field in `diagnose_build` brief response
- `error_snippet` fallback when no failed tasks but log context has error matches
- Helpful 404 guidance in `browse_build_logs` with common path suggestions
- `RETRY_LIMIT` and `MERGER_FAILURE` added to diagnosable result types

### Changed
- **Breaking**: Migrated from MCP SDK v1 (`FastMCP`) to v2 (`MCPServer`). Requires `mcp>=2.0.0,<3.0.0`
- Autohold tools (`autohold_create`, `autohold_delete`) now available in read-only mode - they are management operations, not pipeline-affecting
- Write API responses normalized - bare boolean/integer responses wrapped in `{"raw_response": data}` for consistent handling
- Classifier refactored - extracted `_classify_tasks()` helper, run-phase errors prioritized when both run and post-run phases fail
- `pick_client` renamed from `_pick_client` (now public API for tool modules)

### Fixed
- `get_change_status` brief mode not wired through on the in-pipeline path
- Non-JSON 200 responses from reverse proxies now produce clear error messages instead of crashes
- Duration formatting handles non-numeric values gracefully

## [0.10.0] - 2026-07-31

### Added
- `batch_diagnose` tool — classify multiple failed builds in one call, returns a compact triage table (parallel `diagnose_build(brief=True)` for up to 20 UUIDs)
- `diagnose_and_test` tool — combines `diagnose_build` and `get_build_test_results` in a single call, fetching build metadata once and running both analyses in parallel
- Structured reflection loop for `diagnose_build` — on UNKNOWN or low/medium confidence results, automatically runs a broader error pattern grep and re-classifies, adding a `reflection` field showing what was checked and whether the classification changed
- Token-saving parameters across multiple tools: `diagnose_build(brief=True)` for classification-only output (~95% smaller), `get_build_test_results(failures_only=True)` to skip passed suites, `find_flaky_jobs(detail=False)` to omit builds array, `get_build_times(detail=True/False)` to control build list, `get_freeze_job(include_vars=False)` to omit vars
- `direct_log_url` parameter on `get_build_log`, `tail_build_log`, and `browse_build_logs` — skip the build metadata fetch when the log URL is already known from a prior call
- Log noise filtering for `get_build_log` — new `max_matches` (default 50, max 200) and `filter_noise` (default true) parameters reduce grep output by removing common false positives (`failed=0`, `RETRYING:`)
- MkDocs Material documentation site at https://imatza-rh.github.io/mcp-zuul/ with 6 pages (getting started, tools reference, authentication, transport, troubleshooting)
- Per-module tool review checklists in `src/mcp_zuul/tools/REVIEW.md`
- Issue template chooser (`.github/ISSUE_TEMPLATE/config.yml`) with links to Discussions and Troubleshooting
- Makefile targets: `docs` (serve documentation locally) and `release-check` (dry-run release validation)
- 34 parametrized regression tests for broad error pattern matching and reflection loop

### Fixed
- `diagnose_build` brief mode now includes `log_url` in response (was stripped, making follow-up log calls require a separate `get_build` call)
- `errors-only` log mode now includes `truncated` field when output is truncated
- 4 edge-case bugs in compact playbook output from token optimization
- Reduced false positives in broad error pattern matching
- Reflection loop now correctly detects when re-classification changes the result
- Pinned `mcp<2.0.0` to prevent breaking changes from MCP SDK v2 stable release

### Performance
- Token optimization: tool docstrings reduced ~24% across existing tools, brief/detail parameter controls on build and buildset formatters
- Compact playbook summaries and brief builds in `get_change_status` not-in-pipeline path

### Security
- `direct_log_url` parameter validated via `_validate_log_url()` (scheme + hostname check) to prevent SSRF when callers pass arbitrary URLs

### Changed
- Tool count: 45 → 47 (39 read-only + 6 write + 1 LogJuicer + 1 console stream)

## [0.9.0] - 2026-07-12

### Added
- `check_health` tool — test API connectivity, auth status, and config in one call; triggers Kerberos re-auth automatically via the `api()` wrapper
- Startup Kerberos auth retry with backoff (3 attempts, 5s/10s delays) — prevents MCP server startup failure when the Kerberos ticket is not yet valid
- `_sanitize_url()` helper — strips credentials from URLs for safe display in tool responses
- Tool count consistency test — prevents drift between `__init__.py`, `CLAUDE.md`, and `README.md`

### Fixed
- Startup auth logs now include the exception details for production debuggability

## [0.8.1] - 2026-07-12

### Added
- Animated demo GIF showing real failure diagnosis workflow
- Architecture diagram in README Development section
- Minimal tool example in CONTRIBUTING.md for new contributors
- `.env.example` with all configuration variables documented
- Documentation URL in PyPI metadata sidebar
- Codecov coverage upload in CI pipeline

### Changed
- README opening reordered: outcome tagline and demo GIF before install command
- Badge row centered with HTML for consistent presentation
- CONTRIBUTING.md rewritten for `tools/` package (was referencing removed `tools.py`)
- CONTRIBUTING.md now shows annotations as `@mcp.tool()` args with `title` parameter

### Fixed
- CONTRIBUTING.md referenced non-existent `src/mcp_zuul/tools.py` (split into `tools/` package since v0.5.0)

## [0.8.0] - 2026-06-29

### Added
- `promote` tool: reorder changes in a pipeline queue (write operation, requires auth). Use for urgent fixes when the gate has a long queue
- `get_autohold` tool: get full details of a specific autohold request — held nodes, timing, project/job
- `list_system_events` tool: list system events (config updates, reconfigurations, pipeline changes). Useful for debugging "why did my job stop running?"
- `list_providers` tool: list nodepool cloud providers with flavors, images, and labels
- `list_images` tool: list nodepool disk images with build status and provider upload state
- `get_badge` tool: get a CI status badge URL (SVG) for a project, with embeddable Markdown snippet
- `smithery.yaml` for Smithery registry integration
- `CODE_OF_CONDUCT.md` (Contributor Covenant v2.1)
- Download count badge in README
- Listings section in README with all marketplace links

### Changed
- PyPI description updated to "build failure analysis, log search, pipeline status, and job configuration" (previously said "read-only access")
- Added PyPI classifiers: Build Tools, Systems Administration
- Tool count: 38 → 44 (36 read-only + 6 write + 1 LogJuicer + 1 console stream)

### Fixed
- `get_badge` uses `urllib.parse.urlencode` for query parameters instead of raw string concatenation, preventing URL injection via project names containing special characters
- `list_system_events` only sends non-default query parameters, consistent with other tools

## [0.7.0] - 2026-05-11

### Changed
- `enqueue` tool now supports both change-based and ref-based enqueue in a single tool. The separate `enqueue_ref` tool has been removed. Pass `ref`, `oldrev`, `newrev` parameters to `enqueue` for periodic pipeline re-triggers (total tools: 39 → 38)

### Fixed
- Kerberos re-auth no longer fails silently when the httpx client has a stale JWT Bearer header. The authorization header is now cleared alongside cookies before re-auth, allowing Apache to fall through to the OIDC redirect flow instead of returning 401 on the stale token
- `_api_mutate` (POST/DELETE) detects OIDC session-expired redirects (301/302/303) and triggers Kerberos re-auth instead of following the redirect. Without this fix, httpx converted POST to GET on 302, silently losing the request body
- `diagnose_build` and `get_build_failures` no longer misattribute rescued Ansible tasks as root causes. The classifier now uses the last `inner_failures` entry (the actual play-killer) instead of the first (typically a rescued task). Also fixes `extract_inner_failures` to preserve the last entry when the `max_failures` cap truncates results
- `reenqueue_buildset` read-only guard is now enforced centrally in `_api_mutate` instead of per-tool, consistent with all other write operations

### Added
- `reenqueue_buildset` tool: re-enqueue a previous buildset by looking up its project/pipeline/ref and enqueuing it again. Useful for re-triggering periodic pipeline runs
- OIDC state parameter validation on JWT auth code callback prevents CSRF-style code injection during the Kerberos OIDC flow
- Session verification GET after Kerberos auth catches silent auth failures (e.g. stale client state producing an invalid session)
- JWT acquisition failures are isolated with try/except so Phase 2 (JWT) crashes don't prevent Phase 1 (session cookies) from completing. Read-only operations continue working even if JWT acquisition fails
- `parse_rescued_count()` extracts the `rescued=N` count from Ansible PLAY RECAP strings. The `rescued_count` field is included in `diagnose_build` and `get_build_failures` output when non-zero

### Security
- OIDC auth code extraction now uses proper query parameter parsing (`parse_qs`) instead of substring matching on the full redirect URL
- OIDC state parameter is validated against the expected value before exchanging the auth code for a JWT

## [0.6.1] - 2026-04-27

### Fixed
- `stream_build_console` now forwards Kerberos session cookies to the WebSocket HTTP upgrade request. Previously, the websockets library didn't share the httpx cookie jar, causing 401 failures on Kerberos-authenticated Zuul instances
- `stream_build_console` Kerberos re-auth retry path now returns specific error messages (e.g. "Console stream connection timed out") instead of generic "Internal error" on retry failures. Restructured from nested try/except to a retry loop matching the `api()` pattern
- `get_change_status` with URL parameter now correctly strips the `,sha` suffix from Zuul status URLs (e.g. `/status/change/2134,799a6ec...` extracts `2134`). Previously the full string was percent-encoded, producing an API path the server couldn't match
- `get_change_status` now finds GitLab MRs in the live pipeline by searching the full `/status` response when the `/status/change/` endpoint returns empty. The per-change endpoint doesn't work reliably for GitLab MRs on Apache-fronted Zuul (`%2F`-encoded refs get 404, raw-slash refs serve SPA HTML). This eliminates false `not_in_pipeline` results with stale SQL data for active GitLab MRs
- Full pipeline status search gracefully degrades to SQL on malformed or non-JSON `/status` responses instead of crashing

### Added
- `_find_change_in_status` helper matches changes by numeric ID (Gerrit/GitHub) and by ref pattern (GitLab `refs/merge-requests/N/head`, GitHub `refs/pull/N/head`)

## [0.6.0] - 2026-04-26

### Added
- New tool: `stream_build_console` — live console output from RUNNING builds via Zuul's WebSocket console-stream endpoint. Connects to the WebSocket, buffers for N seconds (default 10, max 30), and returns the last M lines (default 100, max 500) using a circular buffer for tail behavior. Accepts `uuid` or `url` parameter like other build tools
- New optional extra: `[console]` installs `websockets>=14.0` for live streaming support. Users who don't need live streaming skip the dependency entirely. The tool returns a clear install message when called without the dependency
- `_no_log_url_error` now suggests `stream_build_console` when log tools are called on IN_PROGRESS builds, guiding users to the right tool for running jobs

### Highlights
- **Protocol**: Auth via JWT token in the WebSocket message body (not HTTP headers), verified against upstream Zuul source. Supports both authenticated and public tenants
- **Chunk reassembly**: Zuul streams raw 4KB chunks from the executor's finger protocol that can split mid-line. A pending-line buffer reassembles lines across chunk boundaries to prevent garbled output
- **SSL**: Handles both `wss://` (with configurable certificate verification via `ZUUL_VERIFY_SSL`) and `ws://` connections
- **Error handling**: Specific messages for auth failure (403), completed build (404), validation error (close code 4000), streaming error (4011), connection timeout, and connection refused

## [0.5.1] - 2026-03-29

### Added
- `fmt_build` computes human-readable `elapsed` field for IN_PROGRESS builds in non-brief mode, eliminating manual UTC arithmetic when monitoring running builds via `get_change_status`
- Connection error messages now classify the underlying cause (DNS resolution failed, connection refused, network unreachable) instead of generic "Cannot connect to Zuul API"

### Fixed
- `get_build_log` with negative `lines` parameter no longer produces empty/wrong output - values are clamped to valid range
- File-level corrupted gzip in log tools now shows the same helpful "use diagnose_build" message as HTTP-level gzip errors
- Removed dead exception types (`gzip.BadGzipFile`, `zlib.error`, `EOFError`, `OSError`) from `_fetch_job_output` catch block - these are now handled inside `_decompress_gzip`

## [0.5.0] - 2026-03-28

### Added
- `browse_build_logs` accepts optional `max_lines` parameter to limit file output with pagination (`total_lines`, `has_more`)
- `get_build_log` and `tail_build_log` automatically detect gzip content and retry with `.gz` suffix on 404
- Log-not-found errors now include a directory listing of available files, saving round-trips to `browse_build_logs`
- `get_change_status` enriches not-in-pipeline builds with `report_url` and `status_hint` when the buildset is still in progress
- Release pre-flight checks now require a CHANGELOG.md entry for the target version

### Fixed
- `browse_build_logs` returned binary garbage on `.gz` files instead of decompressed text
- `fmt_buildset(brief=False)` always called `fmt_build(brief=True)`, stripping `log_url`, `start_time`, `end_time`, `ref_url`, and `nodeset` from builds
- `list_buildsets(include_builds=True)` internal cap of 10 results set `has_more=False` even when more data existed
- `_extract_file_paths` now scans `extracted_errors` and `inner_failures` fields, catching file paths hidden in truncated output

### Changed
- Unified gzip decompression in `_fetch_job_output` to use shared `_decompress_gzip()` helper

### Security
- Release script hides PyPI token from bash trace output

## [0.4.2] - 2026-03-27

### Added
- Release automation script (`release.sh`) - single command for the full release pipeline: version bump, validation, commit, tag, PyPI publish, GitHub Release, and MCP Registry
- `Makefile` target: `make release V=patch|minor|major|X.Y.Z`
- `extract_errors()` scans full stdout/stderr for error patterns BEFORE `smart_truncate` discards the middle section, preserving root causes in a new `extracted_errors` field on failed tasks
- `extract_inner_failures()` parses nested Ansible `fatal:` blocks from container_exec output, extracting task name, host, msg, rc, cmd, and stderr_excerpt into a structured `inner_failures` field
- Classifier now scans `inner_failures` and `extracted_errors` fields for pattern matching, so infra errors hidden inside nested playbook output are correctly classified

### Fixed
- `stream_log` retries with `Accept-Encoding: identity` on corrupted gzip (`DecodingError`), matching existing `fetch_log_url` behavior
- UNREACHABLE classifier false positive - pattern matched `unreachable=0` in PLAY RECAP lines; changed to match `UNREACHABLE!` only
- `extract_errors()` now scans both stdout and stderr (was silently dropping stderr when stdout had matches)
- `_collect_error_text` size cap now applied to `inner_failures` and `extracted_errors` loops (was unbounded)
- Corrupted gzip error message now recommends `diagnose_build` instead of `get_build_log` (which hits the same corrupted file)

## [0.4.1] - 2026-03-26

### Security
- URL-decode `log_name` and `path` parameters before path traversal check - percent-encoded sequences (`%2e%2e/%2f`) can no longer bypass `..` detection
- Reject user-supplied regex patterns with nested quantifiers (e.g. `(a+)+`) before compilation to prevent ReDoS thread consumption
- CI: ignore CVE-2026-4539 (pygments ReDoS, CVSS 3.3 Low, transitive dev dep) with staleness guard that forces re-evaluation on update

### Added
- `get_build_failures` and `diagnose_build` now surface `ref_url`, `project`, `change`, and `files_in_failure` (repo-relative file paths extracted from failure output) to help cross-reference failing files against the change's file list

### Fixed
- `get_change_status` handles 404 from `/status/change/` endpoint (some Zuul instances return 404 instead of `[]` for changes not in pipeline) - previously killed the call before fallback logic could run
- SSL certificate errors detected at startup with actionable suggestion (`ZUUL_VERIFY_SSL=false`) instead of raw tracebacks
- Kerberos setup: added Linux prerequisites, CLI setup form, GUI client PATH note, and troubleshooting section to README
- `isinstance` type guard for refs elements in `fmt_status_item` and `get_change_status` - prevents `AttributeError` on non-dict refs from Zuul API
- Removed spurious `KeyError` from `_fetch_job_output` exception list

## [0.4.0] - 2026-03-24

### Security
- Auth generation counter prevents thundering-herd Kerberos re-auth under concurrent tool calls
- Streaming deadline (5 min) caps total log transfer time independently of per-chunk progress
- Grep context blocks now truncate lines to 1000 chars before regex matching (consistent with executor), preventing ReDoS on the main asyncio thread
- LogJuicer report ID sanitized against path traversal before URL construction

### Changed
- **BREAKING**: `clean()` now strips empty strings (`""`) and empty lists (`[]`) in addition to `None` — reduces token output but removes previously-present keys with empty values from JSON responses
- **BREAKING**: `elapsed`, `remaining`, `estimated` in status responses are now human-readable strings (`"2m 30s"`) instead of raw seconds; `elapsed_str`/`remaining_str` removed (redundant)
- **BREAKING**: `voting` field omitted from builds and jobs when `True` (default) — only emitted when `False`. Callers checking `build["voting"]` must use `.get("voting", True)`
- **BREAKING**: `buildset_uuid`, `log_url`, `start_time`, `ref_url` moved to non-brief output in `fmt_build` — `list_builds` no longer includes these fields
- `chain_summary.critical_path_remaining` replaced by `chain_summary.cp_eta` (human-readable string)
- Removed product-specific references from classifier (generic Zuul CI patterns only)

### Performance
- Token output reduced ~50% on `list_builds`, ~30% on `get_status` via conditional field inclusion
- `grep_log_context` uses single-pass regex with cached match indices (O(n) instead of O(n×m))
- `parse_playbooks` strips ANSI once per field, reuses for truncate + recap extraction
- Thread pool executor for user-supplied grep patterns with 10s timeout
- `get_change_status` retries digit-only changes with `refs/merge-requests/N/head` format before buildset lookup (replaces O(n) full-status scan)
- `diagnose_build` fetches job-output.json and job-output.txt in parallel via `asyncio.gather`
- `get_build_test_results` probes fallback paths and fetches XML files in parallel (Semaphore(5))
- Streaming uses per-request `httpx.Timeout(read=300s)` so 5-minute deadline is reachable (client-level 30s was killing large log downloads)

### Fixed
- Gzip decompression in `_fetch_job_output` detects gzip magic bytes (0x1f 0x8b) and uses incremental `zlib.decompressobj` with size cap to prevent gzip bombs
- Gzip fallback in `_fetch_job_output` now catches `gzip.BadGzipFile`, `zlib.error`, `EOFError`, `OSError`, `UnicodeDecodeError`
- `get_change_status` best-effort buildset fallback now catches `TimeoutException` and `ValueError` (was silently dropping the "not_in_pipeline" response on slow APIs)
- `_compute_chain_summary` handles dict-style dependencies (`{"name": "x"}`) and nameless jobs
- `_format_duration` handles `inf`, `nan`, and negative values without crashing
- `fmt_project` handles list-type jobs where first element is not a dict
- `_truncate_invocation` handles dict/list values and avoids dict mutation during iteration
- `parse_playbooks` caps failed tasks at 50 and guards against non-dict host results
- Defensive `.get()` throughout formatters and config tools (prevents KeyError on unexpected API data)

## [0.3.4] - 2026-03-24

### Added
- Failure classifier (`classifier.py`) — categorizes build failures as INFRA_FLAKE, REAL_FAILURE, CONFIG_ERROR, or UNKNOWN with confidence levels and retryability flags
- `diagnose_build` tool — structured failure analysis combining job-output.json parsing, log grep, and classification
- `get_build_test_results` tool — JUnit XML test result extraction from build artifacts
- `get_build_anomalies` tool — ML-based log anomaly detection via LogJuicer
- `parsers.py` module — extracted `parse_playbooks()`, `smart_truncate()`, `extract_inner_recap()`, `grep_log_context()` for shared use across tools and classifier
- Smart stdout truncation with ANSI stripping in job-output.json parsing

### Changed
- Split monolithic `tools.py` into `tools/` package with domain-specific modules (`_builds`, `_logs`, `_status`, `_config`, `_write`, `_tests`, `_logjuicer`)
- `Config` refactored to use `from_env()` classmethod (raises instead of sys.exit)
- Gzip fallback uses suffix loop over `.json.gz` → `.json` with uniform error handling

### Fixed
- `parse_playbooks()` crashes on null stats values from Zuul API (AttributeError on `.get()`)
- Deduplicated `_RUN_END_MARKER` constant (was defined in both `_common.py` and `_logs.py`)
- Replaced `__import__("re")` idiom with normal import in `_common.py`
- Gzip `DecodingError` fallback now tries uncompressed JSON before text grep
- `_no_log_url_error` used consistently across all log tools

## [0.3.3] - 2026-03-23

### Changed
- **BREAKING**: `elapsed`, `remaining`, `enqueue_time` in `get_status` and `get_change_status` now in seconds (were milliseconds)
- **BREAKING**: Running jobs get fresh `elapsed`/`remaining` recomputed from `start_time` instead of Zuul's stale scheduler snapshot
- Jobs in `get_status` and `get_change_status` now include always-present `status` field: SUCCESS, FAILURE, RUNNING, WAITING, QUEUED
- Relative `stream_url` values are absolutified with the Zuul base URL in `get_change_status`

### Added
- `get_job_durations` tool — batch avg/min/max duration for multiple jobs in one call (new tool, 35→36 total)
- `elapsed_str`, `remaining_str` — human-readable duration strings ("1h 23m") per job in status responses
- `chain_summary` at the item level — pipeline progress counts, critical-path remaining time via dependency-graph walk
- Cycle detection in chain summary dependency traversal

### CI
- Supply chain scanning via `pip-audit` in lint job
- Dependabot auto-merge gated to patch/minor only (was ungated)
- Docker workflow runs tests + lint before building
- UV cache improvements (`cache-python: true`)
- Coverage XML export and markdown summary in CI

## [0.3.2] - 2026-03-22

### Security
- Auth token protection via `_BearerAuth` (httpx.Auth subclass) — prevents token leakage on cross-origin redirects
- Streaming size caps: `fetch_log_url` (20 MB), `stream_log` (10 MB) — prevents unbounded memory from large logs
- `defusedxml.ElementTree` for JUnit XML parsing — prevents entity expansion attacks
- `asyncio.Lock` serializes concurrent Kerberos re-auth — prevents session corruption
- Non-JSON response handling in `api()`, `api_post()`, `api_delete()` — clear errors on reverse proxy HTML responses
- Precise stream truncation — includes partial last chunk up to the exact size limit
- Guard against `gssapi ctx.step()` returning None token

### Added
- Default `limit=200` for `list_jobs` and `list_projects` — prevents unbounded LLM responses
- `asyncio.Semaphore(10)` for `list_buildsets` concurrent detail fetches
- Single-tenant Zuul URL support in `parse_zuul_url`
- `_parse_playbooks()` shared helper for failure analysis
- `_truncate_invocation()` helper with size cap for module args
- CONTRIBUTING.md, SECURITY.md, CHANGELOG.md
- Makefile with standard targets (test, lint, format, typecheck, check, build, clean)
- GitHub issue and PR templates
- Test coverage gate at 85% (currently 89%)
- `.coverage` in .gitignore

### Changed
- `.env.example` expanded with all 13 config variables

## [0.3.1] - 2026-03-22

### Added
- `diagnose_build` tool — one-call failure diagnosis combining structured failures with log context
- Grep dedup for context blocks in `get_build_log`
- Richer failure output with `cmd` and `invocation` fields

### Changed
- Compact passing playbook output in `get_build_failures` (phase/name/failed only)

## [0.3.0] - 2026-03-22

### Added
- `get_build_test_results` tool — JUnit XML test result parsing
- `get_build_anomalies` tool — LogJuicer ML-based log anomaly detection
- Write operations: `enqueue`, `dequeue`, `autohold_create`, `autohold_delete`
- `ZUUL_READ_ONLY` flag (default true) gates write tool availability

### Changed
- Improved error messages, flaky detection, and ref handling

## [0.2.1] - 2026-03-21

### Added
- `get_freeze_job` tool — resolved job config after inheritance
- Prompt enhancements with flaky signal detection
- Dependabot auto-merge workflow

### Fixed
- Project resource URI handling for slashes in project names
- Deduped log streaming logic

## [0.2.0] - 2026-03-21

### Added
- `get_freeze_jobs` — resolved job dependency graph
- `find_flaky_jobs` — flaky job detection with pass/fail statistics
- `tail_build_log` — fast log tail (last N lines)
- `list_nodes`, `list_labels`, `list_semaphores`, `list_autoholds` — infrastructure tools
- `get_connections`, `get_components` — system info tools
- `get_build_times` — build duration trends
- `get_tenant_info` — tenant capabilities
- MCP resources: `zuul://{tenant}/build|job|project/...`
- MCP prompts: `compare_builds`, `check_change`
- HTTP transport support (`MCP_TRANSPORT=sse|streamable-http`)
- Tool filtering (`ZUUL_ENABLED_TOOLS`, `ZUUL_DISABLED_TOOLS`)
- Kerberos/SPNEGO authentication

### Fixed
- Strip None values from resource output

## [0.1.1] - 2026-03-20

### Added
- Docker multi-platform image (amd64 + arm64)
- MCP registry publishing workflow
- Glama MCP score badge

### Fixed
- MCP registry schema compatibility

## [0.1.0] - 2026-03-20

### Added
- Initial release with 20 tools
- `list_builds`, `get_build`, `get_build_failures`, `get_build_log`, `browse_build_logs`
- `list_buildsets`, `get_buildset`
- `get_status`, `get_change_status`, `list_pipelines`
- `list_tenants`, `list_jobs`, `get_job`, `get_project`, `list_projects`
- `get_config_errors`
- `debug_build` prompt template
- URL-based input (`url` param as alternative to `uuid` + `tenant`)
- Kerberos/SPNEGO authentication support
- PyPI package: `mcp-zuul`

[0.10.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.10.0
[0.9.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.9.0
[0.8.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.8.1
[0.8.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.8.0
[0.7.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.7.0
[0.6.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.6.1
[0.6.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.6.0
[0.5.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.5.1
[0.5.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.5.0
[0.4.2]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.4.2
[0.4.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.4.1
[0.4.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.4.0
[0.3.4]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.3.4
[0.3.3]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.3.3
[0.3.2]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.3.2
[0.3.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.3.1
[0.3.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.3.0
[0.2.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.2.1
[0.2.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.2.0
[0.1.1]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.1.1
[0.1.0]: https://github.com/imatza-rh/mcp-zuul/releases/tag/v0.1.0
