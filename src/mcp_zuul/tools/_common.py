"""Shared constants, annotations, and helpers used across tool sub-modules."""

import functools
import json
import logging
import re
import zlib
from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import urlparse

import httpx
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

from ..helpers import app, error, fetch_log_url, parse_iso_timestamp, parse_zuul_url
from ..helpers import tenant as _tenant
from ..parsers import (
    _extract_inner_recap,
    _grep_log_context,
    _parse_playbooks,
    _smart_truncate,
    parse_playbooks,
)

# Shared tool settings and compatibility imports used by sibling modules.
__all__ = [
    "_DESTRUCTIVE",
    "_MAX_FILE_BYTES",
    "_MAX_JSON_LOG_BYTES",
    "_MAX_LOG_LINES",
    "_READ_ONLY",
    "_RUN_END_MARKER",
    "_WRITE",
    "TimeFilters",
    "_extract_inner_recap",
    "_grep_log_context",
    "_parse_playbooks",
    "_smart_truncate",
    "log_request",
    "parse_playbooks",
]

log = logging.getLogger("zuul-mcp")

_MAX_DECOMPRESS_BYTES = 10 * 1024 * 1024  # 10 MB cap for decompressed text logs


def log_request(
    func: Callable[..., Coroutine[Any, Any, str]],
) -> Callable[..., Coroutine[Any, Any, str]]:
    """Own any log reservation until this tool and its workers have finished."""

    @functools.wraps(func)
    async def wrapper(ctx: Context, *args: Any, **kwargs: Any) -> str:
        with app(ctx).log_capacity.request():
            return await func(ctx, *args, **kwargs)

    return wrapper


def _decompress_gzip(data: bytes, max_bytes: int = _MAX_DECOMPRESS_BYTES) -> tuple[bytes, bool]:
    """Decompress gzip data if detected via magic bytes (0x1f 0x8b).

    Returns (data, extra_truncated). Non-gzip data is returned unchanged.
    Decompression is capped at max_bytes to prevent gzip bombs.

    Raises ValueError on corrupted gzip so callers get a clear error.
    """
    if len(data) < 2 or data[:2] != b"\x1f\x8b":
        return data, False
    try:
        d = zlib.decompressobj(wbits=31)
        decompressed = d.decompress(data, max_bytes + 1)
        # A missing trailer or more members can leave a parseable prefix.
        # Only advertise a complete log when the whole input was consumed.
        partial = len(decompressed) > max_bytes or not d.eof or bool(d.unused_data)
        return decompressed[:max_bytes], partial
    except (zlib.error, EOFError, OSError) as e:
        raise ValueError(f"Failed to decompress gzipped log: {e}") from e


_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)


def _check_url_host(ctx: Context, url: str) -> None:
    """Reject URLs that point to a different Zuul instance than configured."""
    url_host = urlparse(url).hostname or ""
    cfg_host = urlparse(app(ctx).config.base_url).hostname or ""
    if url_host and cfg_host and url_host != cfg_host:
        raise ValueError(
            f"URL points to a different Zuul instance ({url_host}) "
            f"than this server ({cfg_host}). "
            f"Use the MCP server configured for {url_host}."
        )


def _validate_log_url(url: str) -> None:
    """Validate a direct_log_url to prevent SSRF.

    Only http/https schemes are allowed. Rejects file://, ftp://, etc.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Invalid log URL scheme: {parsed.scheme!r} (only http/https allowed)")
    if not parsed.hostname:
        raise ValueError("Invalid log URL: no hostname")


def _resolve(
    ctx: Context, uuid: str, tenant: str, url: str, kind: str = "build"
) -> tuple[str, str]:
    """Resolve resource ID and tenant from explicit params or Zuul URL."""
    if url:
        parts = parse_zuul_url(url)
        if not parts:
            raise ValueError(f"Cannot parse Zuul URL: {url}")
        url_tenant, url_kind, url_id = parts
        if url_kind != kind:
            raise ValueError(f"Expected {kind} URL, got {url_kind}")
        _check_url_host(ctx, url)
        return url_id, _tenant(ctx, tenant or url_tenant)
    if not uuid:
        raise ValueError(f"{kind} identifier or url is required")
    return uuid, _tenant(ctx, tenant)


# Log fetching constants
_MAX_LOG_LINES = 200
_MAX_JSON_LOG_BYTES = 20 * 1024 * 1024  # 20 MB (JSON is larger)
_MAX_FILE_BYTES = 512 * 1024  # 512 KB for fetched log files
_FAILED_COUNT = re.compile(r"failed=[1-9]")
_RUN_END_MARKER = "| RUN END RESULT_"


def _has_error(line: str) -> bool:
    """Search literal summary markers directly. Only a failure count needs a regex."""
    return (
        "FAILED!" in line
        or "UNREACHABLE" in line
        or "fatal:" in line
        or "Traceback" in line
        or ("failed=" in line and _FAILED_COUNT.search(line) is not None)
    )


def _is_error_noise(line: str) -> bool:
    """Check both fixed, case-sensitive markers without a regex scan per hit."""
    return "failed=0" in line or "RETRYING:" in line


def _no_log_url_error(build: dict, uuid: str) -> str:
    """Return a helpful error when a build has no log_url yet."""
    result = build.get("result")
    if not result or result == "IN_PROGRESS":
        detail = build.get("error_detail")
        msg = (
            f"Build {uuid} is still in progress — "
            "logs not yet available (uploaded after post-run completes). "
            "Note: IN_PROGRESS covers both actively running and "
            "post-run (log collection) phases."
        )
        if detail:
            msg += f" Error detail: {detail}"
        msg += (
            " Use stream_build_console for live output, "
            "get_change_status for progress, or wait for the build to complete."
        )
        return error(msg)
    return error(
        f"No log_url for build {uuid} (result: {result}). "
        "Logs may have been lost or the build was aborted before log upload."
    )


async def _fetch_job_output(ctx: Context, log_url: str) -> tuple[list[dict], list[dict], bool]:
    """Fetch and parse job-output.json with gz/json fallback.

    Shared by get_build_failures, diagnose_build, and prompts.
    Returns (playbooks, failed_tasks, json_ok).
    """
    a = app(ctx)

    async def read_candidate(suffix: str) -> Any:
        # Release the response and decompressed bytes before fetching a fallback.
        resp = await fetch_log_url(a, log_url.rstrip("/") + "/" + suffix)
        if resp.status_code != 200:
            return None
        # A prefix ending on a valid JSON boundary is still incomplete.
        if resp.extensions.get("truncated") or len(resp.content) >= _MAX_JSON_LOG_BYTES:
            log.info(
                "job-output.json truncated at %d bytes, falling back to text",
                len(resp.content),
            )
            return None
        content = resp.content
        # Decompress file-level gzip (some log servers return raw gzip
        # bytes without Content-Encoding header, so httpx doesn't
        # auto-decompress). _decompress_gzip detects via magic bytes
        # and caps decompressed size. ValueError = corrupt gzip.
        if suffix.endswith(".gz"):
            try:
                content, gz_truncated = _decompress_gzip(content, _MAX_JSON_LOG_BYTES)
            except ValueError:
                log.info("Corrupted file-level gzip, trying next suffix")
                return None
            if gz_truncated:
                log.info("Incomplete or oversized gzip job output, skipping")
                return None
        return json.loads(content)

    for suffix in ("job-output.json.gz", "job-output.json"):
        try:
            data = await read_candidate(suffix)
            if isinstance(data, list):
                playbooks, failed_tasks = parse_playbooks(data)
                return playbooks, failed_tasks, True
            del data
        except (httpx.DecodingError, json.JSONDecodeError, UnicodeDecodeError):
            continue
    return [], [], False


class TimeFilters:
    """Parsed time filter parameters for list_builds / list_buildsets."""

    __slots__ = ("active", "completed_after", "completed_before", "started_after", "started_before")

    def __init__(
        self,
        completed_after: str = "",
        completed_before: str = "",
        started_after: str = "",
        started_before: str = "",
    ) -> None:
        self.completed_after = parse_iso_timestamp(completed_after) if completed_after else None
        self.completed_before = parse_iso_timestamp(completed_before) if completed_before else None
        self.started_after = parse_iso_timestamp(started_after) if started_after else None
        self.started_before = parse_iso_timestamp(started_before) if started_before else None
        self.active = any(
            (self.completed_after, self.completed_before, self.started_after, self.started_before)
        )

    def fetch_limit(self, user_limit: int) -> int:
        """API fetch limit: overfetch 3x (capped at 300) when filters are active."""
        if not self.active:
            return user_limit
        return min(user_limit * 3, 300)


def _apply_time_filters(
    items: list[dict],
    tf: TimeFilters,
    end_field: str = "end_time",
    start_field: str = "start_time",
) -> list[dict]:
    """Filter items by parsed time boundaries.

    Items missing the relevant timestamp field pass through (not excluded).
    """
    if not tf.active:
        return items
    filtered = []
    for item in items:
        end_time = parse_iso_timestamp(item.get(end_field) or "")
        start_time = parse_iso_timestamp(item.get(start_field) or "")
        if tf.completed_after and end_time and end_time < tf.completed_after:
            continue
        if tf.completed_before and end_time and end_time > tf.completed_before:
            continue
        if tf.started_after and start_time and start_time < tf.started_after:
            continue
        if tf.started_before and start_time and start_time > tf.started_before:
            continue
        filtered.append(item)
    return filtered
