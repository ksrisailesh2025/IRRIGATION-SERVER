"""
Optional HTTP Basic Auth.

Auth is enabled only when both env vars are set:
  DASHBOARD_USER     — username (e.g. "admin")
  DASHBOARD_PASSWORD — password

When neither is set, all requests pass through — suitable for local LAN use.
When both are set, the dashboard requires credentials — suitable for public
exposure via Cloudflare Tunnel or port-forwarding.

Timing-safe comparison (hmac.compare_digest) prevents timing attacks.
"""
import base64
import hmac
import os

from fastapi import Request
from fastapi.responses import Response


def _expected_credentials():
    username = os.getenv("DASHBOARD_USER", "").strip()
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if not username or not password:
        return None, None
    return username, password


def auth_enabled():
    username, _ = _expected_credentials()
    return bool(username)


def unauthorized_response():
    return Response(
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="AquaCtrl"'},
        content="Authentication required",
    )


def request_is_authorized(request: Request):
    """
    Return True when:
    - Auth is not configured (env vars absent) — always allowed
    - Auth is configured and the request carries correct Basic credentials
    """
    username, password = _expected_credentials()
    if not username or not password:
        return True     # auth disabled — open access

    header = request.headers.get("authorization", "")
    if not header.startswith("Basic "):
        return False

    try:
        decoded = base64.b64decode(header.split(" ", 1)[1].strip()).decode("utf-8")
    except Exception:
        return False

    if ":" not in decoded:
        return False

    provided_user, provided_password = decoded.split(":", 1)
    return (
        hmac.compare_digest(provided_user, username) and
        hmac.compare_digest(provided_password, password)
    )
