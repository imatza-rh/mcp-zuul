# Getting Started

## Install

=== "uvx (recommended)"

    No install needed - runs directly:

    ```bash
    claude mcp add zuul \
                   -e ZUUL_URL=https://softwarefactory-project.io/zuul \
                   -e ZUUL_DEFAULT_TENANT=rdoproject.org \
                   -- uvx mcp-zuul
    ```

=== "pip"

    ```bash
    pip install mcp-zuul
    ```

=== "Docker"

    ```bash
    docker build -t mcp-zuul .
    ```

=== "LobeHub"

    Send this to your AI agent:

    ```
    Read https://lobehub.com/mcp/imatza-rh-mcp-zuul/skill.md and follow the instructions.
    ```

## Configure

All MCP clients use the same JSON structure:

```json
{
  "mcpServers": {
    "zuul": {
      "command": "uvx",
      "args": ["mcp-zuul"],
      "env": {
        "ZUUL_URL": "https://softwarefactory-project.io/zuul",
        "ZUUL_DEFAULT_TENANT": "rdoproject.org"
      }
    }
  }
}
```

| Client | Config file |
|--------|-------------|
| Claude Code | `~/.claude.json` |
| Claude Desktop | `claude_desktop_config.json` |
| Cursor | `.cursor/mcp.json` |

!!! tip
    GUI-based clients don't inherit your shell `PATH`. Use `which uvx` to find the full path and use that as `command`.

## Environment variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ZUUL_URL` | Yes | - | Zuul base URL |
| `ZUUL_DEFAULT_TENANT` | No | - | Default tenant name |
| `ZUUL_AUTH_TOKEN` | No | - | Bearer token for auth |
| `ZUUL_USE_KERBEROS` | No | `false` | Enable Kerberos/SPNEGO |
| `ZUUL_TIMEOUT` | No | `30` | HTTP timeout in seconds, including the entire API GET retry cycle |
| `ZUUL_LOG_ALLOWED_ORIGINS` | No | Unrestricted HTTP(S) | Comma-separated [log origins](#log-origins) |
| `ZUUL_LOG_BUDGET_MIB` | No | `150` | Estimated payload budget for concurrent log operations per MCP lifespan |
| `ZUUL_LOG_MAX_ACTIVE` | No | `5` | Maximum active log operations |
| `ZUUL_LOG_MAX_QUEUE` | No | `10` | Waiting operations before the server reports busy. Set to `0` to disable waiting. |
| `ZUUL_LOG_DEADLINE` | No | `300` | Shared log request deadline in seconds, including queue time and fallback reads |
| `ZUUL_VERIFY_SSL` | No | `true` | SSL verification |
| `MCP_TRANSPORT` | No | `stdio` | Transport mode |
| `ZUUL_ENABLED_TOOLS` | No | - | Comma-separated allowlist |
| `ZUUL_DISABLED_TOOLS` | No | - | Comma-separated blocklist |
| `ZUUL_READ_ONLY` | No | `true` | Set `false` for write ops |
| `LOGJUICER_URL` | No | - | LogJuicer endpoint |

## Log origins

By default, log reads can reach any HTTP or HTTPS origin. For deployments
with known log hosts, set an explicit list of trusted origins.

```bash
export ZUUL_LOG_ALLOWED_ORIGINS=https://zuul.example.com,https://logs.example.com:8443
```

Use `scheme://host` with an optional port. Empty entries, credentials, wildcards,
paths (even a trailing slash), queries and fragments cause startup to fail.
The scheme, host and effective port must match exactly. Default ports 80 for
HTTP and 443 for HTTPS can be omitted. Include the Zuul origin if it serves
logs and include all required redirect destinations.

This setting covers direct and build-provided log URLs, including diagnostic
HEAD requests and every redirect. It leaves Zuul API, live console and LogJuicer
requests unchanged. Log URLs with embedded credentials are always rejected.
Use network egress controls if you also need to restrict resolved IP addresses.

## Log resource limits

Limits apply per MCP lifespan. Stdio and streamable HTTP share capacity within
one server instance. Each legacy SSE connection has its own lifespan.
Console streaming and LogJuicer reports use separate paths.

The server admits large file operations in arrival order. It reserves
space before downloading and keeps it until processing finishes, including
workers that are still stopping after cancellation. Status calls and session
refreshes can proceed independently. A batch shares one deadline and reserves
space separately for each build.

The defaults allow five simultaneous diagnoses. Each one reserves 30 MiB for
text and structured output. Text alone reserves 10 MiB, directory browsing
2 MiB, structured prompt data 20 MiB, JUnit 25 MiB and a diagnosis including
tests 55 MiB. An operation larger than the entire budget fails immediately.
When all slots or bytes are in use, a request can wait up to 15 seconds or
the remaining deadline, whichever is shorter. A full queue returns a busy
error. Retry later or reduce the number of simultaneous calls.

Set the four log limits to positive integers, except that the queue length
can be zero. Leave memory for decoded Unicode, parsed data and other requests.
Payload estimates cannot bound process memory. Measure peak memory, queue
time and short-request latency under a representative workload before raising
limits. The `zuul-mcp` debug events report queue depth, reserved MiB, submitted
workers, durations and coarse response sizes without including log content or
request identifiers.

MCP starts and lists tools without contacting the identity provider. With
Kerberos enabled, run `check_health` to sign in and verify Zuul connectivity.
Concurrent first requests share one login. Up to three fresh attempts for
temporary network, server or callback failures fit within `ZUUL_TIMEOUT` and
any shorter log deadline. Failed sign-in leaves MCP running so you can renew
your ticket and retry. Console upgrades send only cookies valid for the
configured endpoint and refuse WebSocket redirects.

API and log GETs share 20 additional attempts per rolling minute per MCP
lifespan. A GET can retry once if the server closes the original connection
before sending response headers (50–100 ms delay). API GETs also qualify
after HTTP 500 or 503 (two seconds). Both paths use the same retry slot
and deadline. The disconnect retry never replays redirected requests,
partial responses or writes. Initial requests, authentication and writes
consume no slots from this budget.

## Multiple instances

Add separate entries per Zuul instance:

```json
{
  "mcpServers": {
    "zuul-rdo": {
      "command": "uvx", "args": ["mcp-zuul"],
      "env": {
        "ZUUL_URL": "https://softwarefactory-project.io/zuul",
        "ZUUL_DEFAULT_TENANT": "rdoproject.org"
      }
    },
    "zuul-internal": {
      "command": "mcp-zuul",
      "env": {
        "ZUUL_URL": "https://internal.example.com/zuul",
        "ZUUL_USE_KERBEROS": "true"
      }
    }
  }
}
```

## Usage examples

### Debug a build failure

```
"Why did the latest build of my-project fail?"
```

The LLM will call `list_builds` to find recent failures, then `diagnose_build` to get the structured root cause with task name, error, and return code.

### Search logs

```
"The structured data says 'non-zero return code' but no error detail.
 Check the ci_script logs."
```

Uses `browse_build_logs` to find the log file, then `get_build_log` with regex grep to find the exact error.

### Paste a URL

```
"What went wrong with this build?
 https://zuul.example.com/t/tenant/build/abc123def"
```

Tools auto-parse tenant and UUID from Zuul URLs.

### Check live status

```
"Is change 54321 in any pipeline?"
```

Returns live job progress with elapsed times and ETA, or the latest completed buildset.
