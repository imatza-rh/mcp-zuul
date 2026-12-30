"""Kerberos / SPNEGO authentication for Zuul MCP server."""

import asyncio
import base64
import logging
import secrets
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import parse_http_list

import httpx

log = logging.getLogger("zuul-mcp")


class TransientAuthError(RuntimeError):
    """A fresh session may recover from a temporary sign-in failure."""


def _status_error(status: int, message: str, *, callback: bool = False) -> RuntimeError:
    # A spent or expired callback cannot be replayed. Start a fresh flow.
    if status in (500, 502, 503, 504) or (callback and status == 400):
        return TransientAuthError(message)
    return RuntimeError(message)


def _follow_redirect(resp: httpx.Response) -> str | None:
    """Resolve an auth redirect against the current hop and reject TLS downgrades."""
    if resp.status_code not in (301, 302, 303, 307, 308):
        return None
    location = resp.headers.get("location")
    if not location:
        raise RuntimeError(f"Kerberos auth: {resp.status_code} redirect has no Location header")
    # HTTPX resolves relative Location against the response URL even when
    # follow_redirects=False. A fresh client.get(location) uses Zuul's base URL.
    target = resp.next_request.url if resp.next_request else httpx.URL(location)
    if (
        not target.host
        or target.userinfo
        or target.scheme not in ("http", "https")
        or (target.scheme == "http" and (not resp.next_request or resp.url.scheme != "http"))
    ):
        raise RuntimeError("Kerberos auth: unsafe redirect")
    return str(target)


def _extract_oidc_params(url: str) -> tuple[str, str, str, str] | None:
    """Extract OIDC params from an authorize URL.

    Returns (client_id, redirect_uri, token_url, authorize_base) or None.
    """
    parsed = urlparse(url)
    if "/openid-connect/auth" not in parsed.path:
        return None
    qs = parse_qs(parsed.query)
    client_id = qs.get("client_id", [None])[0]
    redirect_uri = qs.get("redirect_uri", [None])[0]
    if not client_id or not redirect_uri:
        return None
    realm_base = url.split("/protocol/")[0]
    token_url = realm_base + "/protocol/openid-connect/token"
    authorize_url = realm_base + "/protocol/openid-connect/auth"
    return client_id, redirect_uri, token_url, authorize_url


def _decode_challenge(www_auth: str) -> bytes | None:
    """Select a Negotiate challenge, respecting commas inside quoted auth parameters."""
    for challenge in parse_http_list(www_auth):
        parts = challenge.split(maxsplit=1)
        if not parts or parts[0].lower() != "negotiate":
            continue
        if len(parts) == 1:
            return None  # Bare Negotiate starts a fresh exchange.
        try:
            token = base64.b64decode(parts[1], validate=True)
        except ValueError:
            raise RuntimeError("Kerberos auth: invalid Negotiate challenge") from None
        # Some Python versions accept surplus padding even in strict mode.
        if base64.b64encode(token).decode("ascii") != parts[1]:
            raise RuntimeError("Kerberos auth: invalid Negotiate challenge")
        return token
    raise RuntimeError("Kerberos auth: server did not offer Negotiate")


def _spnego_token(host: str | None, www_auth: str) -> bytes:
    """Keep blocking GSSAPI work off the event loop and away from client state."""
    in_token = _decode_challenge(www_auth)
    import gssapi

    if not host:
        raise RuntimeError("Kerberos auth: missing service host")
    spn = gssapi.Name(f"HTTP@{host}", gssapi.NameType.hostbased_service)
    ctx = gssapi.SecurityContext(name=spn, usage="initiate")

    try:
        out_token = ctx.step(in_token)
    except gssapi.exceptions.GSSError:
        raise RuntimeError(
            "Kerberos auth: SPNEGO token generation failed (is your ticket valid? run kinit)"
        ) from None

    if not out_token:
        raise RuntimeError("Kerberos auth: SPNEGO context produced no token")
    return bytes(out_token)


async def kerberos_auth(client: httpx.AsyncClient, base_url: str) -> None:
    """Authenticate via SPNEGO/Kerberos against an OIDC-protected Zuul.

    Two-phase flow:
      1. Session establishment: OIDC redirect chain → SPNEGO → callback → session cookie.
      2. JWT acquisition: direct OIDC authorize request → SSO auto-authenticates →
         intercept auth code → exchange for JWT at token endpoint.

    Phase 2 goes directly to the SSO (not through the reverse proxy), so the
    session cookies from phase 1 are preserved.

    Requires a valid Kerberos ticket (run ``kinit`` first).
    """
    max_hops = 10
    url = f"{base_url}/api/tenants"

    # Clear ALL stale auth state so the OIDC redirect chain starts fresh.
    # Without this, a long-running client accumulates stale cookies and
    # headers that cause re-auth to silently produce invalid sessions.
    client.cookies.clear()
    client.headers.pop("authorization", None)

    auth_headers: dict[str, str] = {"Accept": "text/html"}
    oidc_params: tuple[str, str, str, str] | None = None

    # Follow redirects until we hit a 401 Negotiate challenge.
    resp = await client.get(url, headers=auth_headers, follow_redirects=False)
    for _ in range(max_hops):
        location = _follow_redirect(resp)
        if location:
            if not oidc_params:
                oidc_params = _extract_oidc_params(location)
            url = location
            resp = await client.get(url, headers=auth_headers, follow_redirects=False)
        else:
            break

    if resp.status_code == 200:
        await _finish_login(client, base_url, oidc_params)
        return
    if resp.status_code != 401:
        raise _status_error(
            resp.status_code,
            f"Kerberos auth: expected 401 Negotiate challenge, got {resp.status_code}",
        )
    www_auth = resp.headers.get("www-authenticate", "")

    # Generate SPNEGO token for the SSO host.
    host = urlparse(url).hostname
    out_token = await asyncio.to_thread(_spnego_token, host, www_auth)

    # Send the authenticated request to the SSO endpoint.
    resp = await client.get(
        url,
        headers={"Authorization": f"Negotiate {base64.b64encode(out_token).decode()}"},
        follow_redirects=False,
    )

    # Follow remaining redirects (SSO callback -> Zuul session).
    followed_callback = False
    for _ in range(max_hops):
        location = _follow_redirect(resp)
        if location:
            followed_callback = True
            resp = await client.get(location, follow_redirects=False)
        else:
            break

    if resp.status_code != 200:
        raise _status_error(
            resp.status_code,
            f"Kerberos auth: final response was {resp.status_code}, expected 200",
            callback=followed_callback,
        )
    await _finish_login(client, base_url, oidc_params)


async def _finish_login(
    client: httpx.AsyncClient,
    base_url: str,
    oidc_params: tuple[str, str, str, str] | None,
) -> None:
    if oidc_params:
        try:
            await _acquire_admin_jwt(client, *oidc_params)
        except Exception:
            log.warning("JWT acquisition failed (admin API may not work)")

    # An IdP can return a login page with HTTP 200. Require the Zuul endpoint
    # itself to return a tenant list before allowing protected operations.
    response = await client.get(f"{base_url}/api/tenants", follow_redirects=False)
    if response.status_code != 200:
        raise _status_error(
            response.status_code,
            f"Kerberos auth: session verification failed (status {response.status_code}).",
        )
    try:
        tenants = response.json()
    except ValueError:
        tenants = None
    if not isinstance(tenants, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str) for item in tenants
    ):
        raise RuntimeError("Kerberos auth: expected a Zuul tenant list")
    log.info("Kerberos session verified")


async def _acquire_admin_jwt(
    client: httpx.AsyncClient,
    client_id: str,
    redirect_uri: str,
    token_url: str,
    authorize_url: str,
) -> None:
    """Acquire a JWT by hitting the OIDC authorize URL directly.

    Goes straight to the SSO (not through the reverse proxy), so the
    Zuul session cookies from phase 1 are untouched. The SSO auto-
    authenticates using the Kerberos ticket and redirects to the callback
    with a fresh auth code. We intercept the code and exchange it for a JWT.
    """
    # Build a fresh OIDC authorize URL with new state/nonce.
    expected_state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "scope": "openid profile roles",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": expected_state,
        "nonce": secrets.token_urlsafe(24),
    }
    url = f"{authorize_url}?{urlencode(params)}"

    # Hit the SSO directly — it should auto-authenticate (Kerberos session
    # is still valid) and redirect to the callback with an auth code.
    max_hops = 10
    code = None
    resp = await client.get(url, follow_redirects=False)
    for _ in range(max_hops):
        location = _follow_redirect(resp)
        if not location:
            break
        qs = parse_qs(urlparse(location).query)
        location_code = qs.get("code", [None])[0]
        if location_code:
            returned_state = qs.get("state", [None])[0]
            if returned_state != expected_state:
                log.warning("JWT acquisition: OIDC state mismatch")
                return
            code = location_code
            break
        # If SSO needs Kerberos negotiate again, handle it.
        resp = await client.get(location, follow_redirects=False)
        if resp.status_code == 401:
            www_auth = resp.headers.get("www-authenticate", "")
            host = urlparse(location).hostname
            try:
                out_token = await asyncio.to_thread(_spnego_token, host, www_auth)
            except RuntimeError:
                log.warning("JWT acquisition: SPNEGO re-negotiate failed")
                return
            resp = await client.get(
                location,
                headers={"Authorization": f"Negotiate {base64.b64encode(out_token).decode()}"},
                follow_redirects=False,
            )

    if not code:
        log.warning("JWT acquisition: no auth code captured, admin API may not work")
        return

    # Exchange the code for a JWT (public client, no client_secret).
    token_resp = await client.post(
        token_url,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
        },
        follow_redirects=False,
    )

    if token_resp.status_code != 200:
        log.warning("JWT acquisition: token endpoint returned %d", token_resp.status_code)
        return

    try:
        token_data = token_resp.json()
    except Exception:
        log.warning("JWT acquisition: token endpoint returned non-JSON")
        return

    access_token = token_data.get("access_token")
    if not access_token:
        log.warning("JWT acquisition: no access_token in response")
        return

    client.headers["authorization"] = f"Bearer {access_token}"
    expires_in = token_data.get("expires_in", "?")
    log.info("JWT acquired for admin API (expires in %ss)", expires_in)
