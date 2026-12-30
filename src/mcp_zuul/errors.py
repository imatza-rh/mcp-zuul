"""Uniform error handling decorator for Zuul MCP tools."""

import functools
import logging
import re
from collections.abc import Callable, Coroutine
from typing import Any

import httpx

from .helpers import error, is_ssl_error

log = logging.getLogger("zuul-mcp")

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CSS_BLOCK_RE = re.compile(r"(?<![\w#.\-])[\w#.\-]+\s*\{[^}]*\}")


def _clean_body(text: str, limit: int = 200) -> str:
    """Extract a clean error message from an HTTP response body.

    Strips HTML tags, CSS blocks, and collapses whitespace so error
    messages are useful for LLM consumers.
    """
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub(" ", text)
    cleaned = _CSS_BLOCK_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit].strip()


_DNS_HINTS = ("getaddrinfo failed", "name or service not known", "nodename nor servname")
_REFUSED_HINTS = ("connection refused",)
_UNREACHABLE_HINTS = ("network is unreachable", "no route to host")


def _connect_detail(e: httpx.ConnectError) -> str:
    """Extract a diagnostic detail from a ConnectError for error messages."""
    msg = str(e)
    lower = msg.lower()
    if any(h in lower for h in _DNS_HINTS):
        return "DNS resolution failed"
    if any(h in lower for h in _REFUSED_HINTS):
        return "connection refused (service may be down)"
    if any(h in lower for h in _UNREACHABLE_HINTS):
        return "network unreachable"
    # Fallback: include raw message (capped)
    return msg[:200] if msg else "unknown connection error"


def handle_errors(
    func: Callable[..., Coroutine[Any, Any, str]],
) -> Callable[..., Coroutine[Any, Any, str]]:
    """Wrap tool functions with uniform error handling."""

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return await func(*args, **kwargs)
        except httpx.HTTPStatusError as e:
            # Keep decoding, HTML cleanup and whitespace splitting bounded.
            content = e.response.content
            prefix = content[:4096]
            try:
                text = prefix.decode(e.response.encoding or "utf-8", errors="replace")
            except (LookupError, UnicodeError):
                text = prefix.decode("utf-8", errors="replace")
            body = _clean_body(text)
            if len(content) > len(prefix):
                body += " (truncated)"
            msg = f"API returned {e.response.status_code}: {body}"
            if e.response.status_code == 404:
                host = e.request.url.host
                msg += (
                    f" (on {host} — if this resource is from a different "
                    f"Zuul instance, use the corresponding MCP server)"
                )
            return error(msg)
        except httpx.RemoteProtocolError:
            return error("Upstream connection closed or returned an invalid HTTP response")
        except httpx.DecodingError:
            return error(
                "Log file decompression failed (corrupted gzip). "
                "Use diagnose_build which reads job-output.json (usually not corrupted) "
                "and falls back to text grep automatically."
            )
        except httpx.ConnectError as e:
            if is_ssl_error(e):
                return error(
                    "SSL certificate verification failed. "
                    "If using self-signed certificates, set ZUUL_VERIFY_SSL=false"
                )
            return error(f"Cannot connect to Zuul API: {_connect_detail(e)}")
        except httpx.TimeoutException:
            return error("Request timed out")
        except FileNotFoundError as e:
            return error(f"Log file not found at {e}")
        except ValueError as e:
            return error(str(e))
        except Exception as e:
            log.exception("Unexpected error in %s", func.__name__)
            return error(f"Internal error: {type(e).__name__}: {e}")

    return wrapper
