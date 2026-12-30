"""Log reading and browsing tools."""

import asyncio
import contextlib
import json
import logging
import re
from collections import deque
from collections.abc import Iterator
from io import StringIO
from itertools import chain, islice
from time import monotonic
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from mcp.server.mcpserver import Context

from .. import log_work
from ..errors import handle_errors
from ..helpers import (
    AppContext,
    api,
    app,
    clean,
    error,
    fetch_log_url,
    safepath,
    stream_log,
    strip_ansi,
    strip_zuul_timestamp,
)
from ..log_search import (
    LogPattern,
    iter_log_batches,
    iter_log_counts,
    iter_log_lines,
    search_numbered_log,
)
from ..server import mcp
from ._common import (
    _MAX_FILE_BYTES,
    _MAX_LOG_LINES,
    _READ_ONLY,
    _RUN_END_MARKER,
    _decompress_gzip,
    _has_error,
    _is_error_noise,
    _no_log_url_error,
    _resolve,
    _validate_log_url,
    log_request,
)

log = logging.getLogger("zuul-mcp")

_MAX_GREP_LENGTH = 512
_GREP_TIMEOUT = 10.0
# Preserve the existing rejection of common nested quantifiers.
_NESTED_QUANTIFIER_RE = re.compile(r"[+*}\?]\)?[+*{]")
_SIMPLE_LITERAL = re.compile(r"[A-Za-z0-9 _-]{3,}")
# A 32 KiB batch can hold only 128-400 ordinary timestamped task lines.
_MIN_PROBE_LINES = 128
_PROBE_BACKOFF_LINES = 512
_MAX_DIRECT_PROBE_CHARS = 64 * 1024


_MAX_TAIL_LINES = 500
_MAX_DIRECTORY_ENTRIES = 500
_HREF = re.compile(r'href="([^"?][^"]*)"')


def _display(line: str) -> str:
    return strip_zuul_timestamp(line, limit=500)


def _grep_lines(
    text: str, grep: str, deadline: float, filter_noise: bool, limit: int, context: int
) -> dict[str, Any]:
    pattern = LogPattern(grep)
    literal = _SIMPLE_LITERAL.fullmatch(grep) is not None
    # For compact logs the entire input is already a bounded probe. A
    # literal miss can skip splitting and per-line matching, even when
    # timestamped records leave too few lines in each batch to probe.
    if literal and 0 < len(text) <= _MAX_DIRECT_PROBE_CHARS:
        if monotonic() >= deadline:
            raise TimeoutError
        if not pattern.search(text):
            total = sum(count for _, count in iter_log_counts(text))
            if monotonic() >= deadline:
                raise TimeoutError
            return {"total_lines": total, "grep": grep, "matched": 0, "lines": []}

    query = grep.lower()
    ignore_noise = filter_noise and "retrying" not in query and "failed=0" not in query

    def matches(line: str) -> bool:
        # Cancelling the asyncio future alone cannot stop a running worker.
        if monotonic() >= deadline:
            raise TimeoutError
        return pattern.search(line[:1000])

    def numbered_batches() -> Iterator[enumerate[str]]:
        total = 0
        probe_after = 0
        keep = max(context, 1)
        min_lines = max(_MIN_PROBE_LINES, 2 * context + 1)
        for _, batch in iter_log_batches(text):
            first = total + 1
            total += len(batch)
            # Only a negative literal probe can rule out every line. A positive
            # still needs per-line matching, the character cap and noise checks.
            # A likely first-line hit avoids the join. Only the Rust matcher
            # decides whether a line matches, including Unicode case folding.
            if (
                literal
                and len(batch) >= min_lines
                and (first > probe_after or len(batch) >= _PROBE_BACKOFF_LINES)
                and query not in batch[0][:1000].lower()
            ):
                if monotonic() >= deadline:
                    raise TimeoutError
                if not pattern.search("\n".join(batch)):
                    # Preserve context at both edges and always report the last
                    # line number, even with no context and no subsequent hits.
                    if context:
                        yield enumerate(batch[:context], first)
                    yield enumerate(batch[-keep:], total - keep + 1)
                    continue
                # A positive probe cost an extra join and scan. For frequent
                # matches, back off briefly unless the next batch is dense
                # enough to save at least that many individual searches.
                probe_after = total + _PROBE_BACKOFF_LINES
            yield enumerate(batch, first)

    result = search_numbered_log(
        chain.from_iterable(numbered_batches()),
        matches,
        context=context,
        limit=limit,
        display=_display,
        ignore=_is_error_noise if ignore_noise else None,
    )
    output: dict[str, Any] = {
        "total_lines": result.total_lines,
        "grep": grep,
        "matched": result.matched,
    }
    if context and result.matched:
        output["blocks"] = result.blocks
    else:
        output["lines"] = [
            {"n": row["n"], "text": row["text"]} for block in result.blocks for row in block
        ]
    if result.matched > limit:
        output["truncated_matches"] = result.matched - limit
    if result.filtered:
        output["noise_filtered"] = result.filtered
    return output


def _page(text: str, offset: int, end_line: int = 0) -> dict[str, Any]:
    """Read at most one page. Offset is zero-based, end_line is one-based inclusive."""
    stop = min(offset + _MAX_LOG_LINES, end_line) if end_line > 0 else offset + _MAX_LOG_LINES
    page: list[str] = []
    total = 0
    for _, batch in iter_log_batches(text):
        if total < stop and total + len(batch) > offset:
            page.extend(line[:500] for line in batch[max(0, offset - total) : stop - total])
        total += len(batch)
    return {"total_lines": total, "count": len(page), "lines": page, "has_more": stop < total}


def _scan_log(text: str, keep: int, errors: list[dict]) -> tuple[int, Iterator[str]]:
    """Count lines and collect errors. Keep offsets, not copies of long lines."""
    positions: deque[tuple[int, int]] = deque()
    total = 0
    for start, batch in iter_log_batches(text):
        if keep:
            positions.append((start, total))
        if len(errors) < 30:
            for n, line in enumerate(batch, total + 1):
                if _has_error(line) and not _is_error_noise(line):
                    errors.append({"n": n, "text": _display(line)})
                    if len(errors) == 30:
                        break
        total += len(batch)
        while len(positions) > 1 and positions[1][1] <= total - keep:
            positions.popleft()
    if not positions:
        return total, iter(())
    start, before = positions[0]
    # Reuse the final batch when it already contains the entire tail.
    lines = iter(batch) if len(positions) == 1 else iter_log_lines(text, start)
    return total, islice(lines, max(0, total - keep - before), None)


def _summary(text: str, tail_count: int) -> dict[str, Any]:
    errors: list[dict] = []
    total, tail = _scan_log(text, tail_count, errors)
    result: dict[str, Any] = {"total_lines": total, "error_lines": errors}
    if tail_count:
        result["tail"] = [_display(line) for line in tail]
    else:
        result["error_count"] = len(errors)
    return result


def _directory_entries(html: str, limit: int) -> tuple[list[str], bool]:
    entries: list[str] = []
    for link in _HREF.finditer(html):
        name = link.group(1)
        if name.startswith(("/", "http")) or name == "../":
            continue
        if len(entries) == limit:
            return entries, True
        entries.append(name)
    return entries, False


async def _list_log_entries(a: AppContext, log_url: str) -> list[str]:
    """Best-effort, short directory hint for a missing file."""
    try:
        resp = await fetch_log_url(a, log_url, max_bytes=_MAX_FILE_BYTES)
        if resp.status_code == 200 and "text/html" in resp.headers.get("content-type", ""):
            entries, _ = _directory_entries(resp.text, 10)
            return [name[:200] for name in entries]
    except Exception:
        log.debug("Could not fetch directory hint for missing log")
    return []


async def _stream_log_with_fallback(
    a: AppContext, url: str, log_name: str, log_url: str = ""
) -> tuple[bytes, bool]:
    """Stream a log file with .gz fallback and automatic gzip decompression.

    1. Tries to fetch the exact URL.
    2. On 404, if log_name doesn't already end in .gz, retries with .gz appended.
    3. Detects gzip magic bytes and decompresses (handles file-level .gz
       compression, as opposed to HTTP Content-Encoding handled by httpx).
    4. On final 404, includes available files from the log directory in the error.

    Returns (content_bytes, truncated_bool).
    """
    download = None
    try:
        download = await stream_log(a, url)
    except FileNotFoundError:
        if not log_name.endswith(".gz"):
            with contextlib.suppress(FileNotFoundError):
                download = await stream_log(a, url + ".gz")
    if download is None:
        available = await _list_log_entries(a, log_url) if log_url else []
        # @handle_errors wraps FileNotFoundError as "Log file not found at {e}",
        # so pass just the name + hint, not a full sentence.
        msg = log_name
        if available:
            msg += f". Available: {', '.join(available)}"
        raise FileNotFoundError(msg)
    log_bytes, truncated = download
    try:
        log_bytes, gz_truncated = _decompress_gzip(log_bytes)
    except ValueError:
        # File-level corrupted gzip (magic bytes present but data invalid).
        # Re-raise as DecodingError so @handle_errors produces the helpful
        # message pointing users to diagnose_build.
        raise httpx.DecodingError("File-level gzip decompression failed") from None
    return log_bytes, truncated or gz_truncated


@mcp.tool(title="Read Build Log", annotations=_READ_ONLY)
@handle_errors
@log_request
async def get_build_log(
    ctx: Context,
    uuid: str = "",
    tenant: str = "",
    log_name: str = "job-output.txt",
    mode: str = "summary",
    lines: int = 0,
    start_line: int = 0,
    end_line: int = 0,
    grep: str = "",
    context: int = 0,
    url: str = "",
    direct_log_url: str = "",
    max_matches: int = 50,
    filter_noise: bool = True,
) -> str:
    """Read or search a build log. Line ranges take priority over grep, then mode.

    Args:
        uuid: Build UUID
        tenant: Tenant (default from env)
        log_name: Log file to read (default "job-output.txt")
        mode: "summary" (tail + errors), "errors" (errors only, no tail), or "full" (paginated)
        lines: Summary tail size (default 50, max 500) or full-mode offset (zero-based)
        start_line: First line (1-based)
        end_line: Last line (inclusive, up to 200 lines per page)
        grep: Case-insensitive Rust regex (max 512 characters) on the first 1000
              characters per line. Use | for OR. No lookaround or backreferences.
        context: Lines of context around grep matches (default 0, max 10)
        url: Zuul build URL (alternative to uuid + tenant)
        direct_log_url: Prior build's log URL to skip the metadata request
        max_matches: Max grep matches to return (default 50, max 200)
        filter_noise: Filter out noise lines (failed=0, RETRYING) from grep results (default true)
    """
    if start_line <= 0 and len(grep) > _MAX_GREP_LENGTH:
        return error(f"Invalid regex: grep must be at most {_MAX_GREP_LENGTH} characters")

    log_url: str = ""
    if direct_log_url:
        _validate_log_url(direct_log_url)
        log_url = direct_log_url
        build: dict = {}
    else:
        uuid, t = _resolve(ctx, uuid, tenant, url, "build")
        build = await api(ctx, f"/tenant/{safepath(t)}/build/{safepath(uuid)}")
        log_url = build.get("log_url") or ""
    if not log_url:
        return _no_log_url_error(build, uuid)

    # Sanitize log_name to prevent path traversal (decode first to catch %2e%2e/%2f)
    if ".." in unquote(log_name).split("/"):
        return error(f"Invalid log_name: {log_name!r}")
    txt_url = log_url.rstrip("/") + "/" + log_name.lstrip("/")

    a = app(ctx)
    await log_work.reserve(log_work.TEXT)
    log_bytes, truncated = await _stream_log_with_fallback(a, txt_url, log_name, log_url)
    raw = log_bytes.decode("utf-8", errors="replace")
    del log_bytes
    raw = strip_ansi(raw)
    if start_line > 0:
        if end_line > 0 and end_line < start_line:
            return error(f"end_line {end_line} is before start_line {start_line}")
        result = await log_work.run_log_worker(_page, raw, start_line - 1, end_line)
        total = result["total_lines"]
        if start_line > total:
            return error(f"start_line {start_line} exceeds total {total} lines")
        result["start_line"] = start_line
        result["end_line"] = start_line + result["count"] - 1
        result["lines"] = [
            {"n": n, "text": line} for n, line in enumerate(result["lines"], start_line)
        ]
    elif grep:
        original = grep
        if r"\|" in grep and "|" not in grep.replace(r"\|", ""):
            grep = grep.replace(r"\|", "|")
        if _NESTED_QUANTIFIER_RE.search(grep):
            return error("Regex rejected: nested quantifiers can cause catastrophic backtracking")
        try:
            result = await asyncio.wait_for(
                log_work.run_log_worker(
                    _grep_lines,
                    raw,
                    grep,
                    monotonic() + _GREP_TIMEOUT,
                    filter_noise,
                    max(1, min(max_matches, 200)),
                    max(0, min(context, 10)),
                    executor=a.grep_executor,
                ),
                timeout=_GREP_TIMEOUT,
            )
        except TimeoutError:
            return error("Regex search timed out (pattern may be too complex)")
        if original != grep:
            result["grep_note"] = (
                f"Pattern auto-corrected from shell grep syntax: {original!r} -> {grep!r}"
            )
    elif mode in ("summary", "errors"):
        tail_count = max(1, min(lines or 50, _MAX_TAIL_LINES)) if mode == "summary" else 0
        result = await log_work.run_log_worker(_summary, raw, tail_count)
        if mode == "summary":
            result.update(job=build.get("job_name"), result=build.get("result"))
        result = clean(result)
    else:
        offset = max(0, lines)
        result = await log_work.run_log_worker(_page, raw, offset)
        result["offset"] = offset

    result["log_url"] = txt_url
    if truncated:
        result["truncated"] = True
    return json.dumps(result)


@mcp.tool(title="Browse Log Files", annotations=_READ_ONLY)
@handle_errors
@log_request
async def browse_build_logs(
    ctx: Context,
    uuid: str = "",
    tenant: str = "",
    path: str = "",
    url: str = "",
    max_lines: int = 0,
    direct_log_url: str = "",
) -> str:
    """List up to 500 entries or fetch a file (max 512 KiB).
    Omit path for the root. End directory paths with /. Use get_build_log for grep.

    Args:
        uuid: Build UUID
        tenant: Tenant (default from env)
        path: Relative path within the log dir (e.g. "logs/controller/")
        url: Zuul build URL (alternative to uuid + tenant)
        max_lines: Limit file content to first N lines (0 = no limit)
        direct_log_url: Log URL from a prior call. Skips build metadata fetch.
    """
    log_url: str = ""
    if direct_log_url:
        _validate_log_url(direct_log_url)
        log_url = direct_log_url
        build: dict = {}
    else:
        uuid, t = _resolve(ctx, uuid, tenant, url, "build")
        build = await api(ctx, f"/tenant/{safepath(t)}/build/{safepath(uuid)}")
        log_url = build.get("log_url") or ""
    if not log_url:
        return _no_log_url_error(build, uuid)

    parsed = urlparse(log_url)
    if parsed.scheme not in ("http", "https"):
        return error(f"Invalid log URL scheme: {parsed.scheme}")

    # Prevent path traversal (decode first to catch %2e%2e/%2f)
    if ".." in unquote(path).split("/"):
        return error("Path traversal not allowed")

    a = app(ctx)
    target_url = log_url.rstrip("/") + "/" + path.lstrip("/")

    # Cap download at 4x the file display limit — enough headroom for
    # gzip compression ratios while avoiding the 20 MB default that
    # wastes bandwidth when the output is capped at _MAX_FILE_BYTES.
    await log_work.reserve(log_work.BROWSE)
    resp = await fetch_log_url(a, target_url, max_bytes=_MAX_FILE_BYTES * 4)
    if resp.status_code == 404:
        display_path = path or "/"
        # Provide helpful guidance for common "logs not found" scenario
        if not path or path.startswith("logs"):
            msg = f"Not found: {display_path}. "
            msg += (
                "Post-run log collection may have failed. Alternatives: "
                "use diagnose_build for structured failure analysis, "
                "or get_build_log for the outer job-output.txt"
            )
            # Check if fetch-output.log exists (post-run log capture output)
            try:
                fetch_url = log_url.rstrip("/") + "/fetch-output.log"
                fetch_resp = await fetch_log_url(a, fetch_url, max_bytes=1)
                if fetch_resp.status_code == 200:
                    msg += ". fetch-output.log is available — use browse_build_logs(path='fetch-output.log') to check post-run failures"
            except Exception:
                log.debug("Could not check availability of fetch-output.log")
            return error(msg)
        return error(f"Not found: {display_path}")
    resp.raise_for_status()

    download_truncated = resp.extensions.get("truncated", False)
    content_type = resp.headers.get("content-type", "")

    # Directory listing (Apache/nginx index page).
    # Detect directories by: empty path, trailing slash, OR path without a file
    # extension (log servers redirect "logs" -> "logs/" but our path variable
    # still holds the user's original input without trailing slash).
    has_ext = bool(re.search(r"\.\w{1,10}$", path))
    if "text/html" in content_type and (not path or path.endswith("/") or not has_ext):
        entries, more = _directory_entries(resp.text, _MAX_DIRECTORY_ENTRIES)
        listing: dict[str, Any] = {"log_url": target_url, "path": path or "/", "entries": entries}
        if more or download_truncated:
            listing["truncated"] = True
        return json.dumps(listing)

    # File content — decompress gzip if detected (same pattern as log tools)
    content, gz_truncated = _decompress_gzip(resp.content, _MAX_FILE_BYTES)
    raw = content[:_MAX_FILE_BYTES]
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return error(f"Cannot decode file at {path}")
    truncated = download_truncated or len(content) > _MAX_FILE_BYTES or gz_truncated

    result_dict: dict[str, Any] = {
        "log_url": target_url,
        "path": path,
        "size": len(content),
        "truncated": truncated,
    }

    if max_lines > 0:
        # Normalize line endings without retaining a list of every line.
        limited = StringIO()
        total = 0
        for total, line in enumerate(iter_log_lines(text), 1):
            if total <= max_lines:
                if total > 1:
                    limited.write("\n")
                limited.write(line)
        result_dict["content"] = limited.getvalue()
        result_dict["total_lines"] = total
        result_dict["lines_returned"] = min(max_lines, total)
        result_dict["has_more"] = max_lines < total
    else:
        result_dict["content"] = text

    return json.dumps(result_dict)


def _tail(text: str, count: int, skip_postrun: bool) -> dict[str, Any]:
    """Count once, retaining offsets for the run tail or the raw tail."""
    marker = text.rfind(_RUN_END_MARKER) if skip_postrun else -1
    positions: deque[tuple[int, int]] = deque()
    total = run_end = 0
    for offset, size in iter_log_counts(text, marker):
        positions.append((offset, total))
        total += size
        if offset <= marker:
            run_end = total
        if total - run_end >= 2_000:
            run_end = 0
        while len(positions) > 1 and positions[1][1] <= (run_end or total) - count:
            positions.popleft()

    skipped = bool(run_end and total > count)
    end = run_end if skipped else total
    start = max(0, end - count)
    offset, before = positions[0] if positions else (0, 0)
    lines = islice(iter_log_lines(text, offset), start - before, end - before)
    tail = [_display(line) for line in lines]
    result: dict[str, Any] = {
        "total_lines": total,
        "tail_from": start + 1,
        "count": len(tail),
        "lines": tail,
    }
    if skipped:
        result.update(skipped_postrun=True, postrun_lines=total - end)
    return result


@mcp.tool(title="Log Tail", annotations=_READ_ONLY)
@handle_errors
@log_request
async def tail_build_log(
    ctx: Context,
    uuid: str = "",
    tenant: str = "",
    lines: int = 50,
    log_name: str = "job-output.txt",
    url: str = "",
    skip_postrun: bool = True,
    direct_log_url: str = "",
) -> str:
    """Return the end of a build log, optionally skipping post-run output.

    Args:
        uuid: Build UUID
        tenant: Tenant (default from env)
        lines: Lines from the end (default 50, max 500)
        log_name: Log file to read (default "job-output.txt")
        url: Zuul build URL (alternative to uuid + tenant)
        skip_postrun: Tail from run phase end, skipping post-run (default true)
        direct_log_url: Log URL from a prior call. Skips build metadata fetch.
    """
    log_url: str = ""
    if direct_log_url:
        _validate_log_url(direct_log_url)
        log_url = direct_log_url
        build: dict = {}
    else:
        uuid, t = _resolve(ctx, uuid, tenant, url, "build")
        build = await api(ctx, f"/tenant/{safepath(t)}/build/{safepath(uuid)}")
        log_url = build.get("log_url") or ""
    if not log_url:
        return _no_log_url_error(build, uuid)
    if ".." in unquote(log_name).split("/"):
        return error(f"Invalid log_name: {log_name!r}")

    txt_url = log_url.rstrip("/") + "/" + log_name.lstrip("/")
    await log_work.reserve(log_work.TEXT)
    log_bytes, truncated = await _stream_log_with_fallback(app(ctx), txt_url, log_name, log_url)
    raw = log_bytes.decode("utf-8", errors="replace")
    del log_bytes
    raw = strip_ansi(raw)
    result_dict = await log_work.run_log_worker(
        _tail,
        raw,
        max(1, min(lines, _MAX_TAIL_LINES)),
        skip_postrun and log_name == "job-output.txt",
    )
    result_dict.update(log_url=txt_url, job=build.get("job_name"), result=build.get("result"))
    if truncated:
        result_dict["truncated"] = True
        result_dict["warning"] = "Log was truncated. The tail may omit the actual end of the log."
    return json.dumps(clean(result_dict))
