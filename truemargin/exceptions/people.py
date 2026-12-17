"""Who is calling, from the Cognito claims the HTTP API's JWT authorizer passes on.

Roles come from the token's cognito:groups claim (buyer, ops, ap_clerk, controller), never from
the request body. Shared by the inbox API (day 21) and the triage API (day 22).
"""
from __future__ import annotations

from truemargin.exceptions import lifecycle, taxonomy


def roles_from_claims(claims: dict) -> tuple[str, ...]:
    """cognito:groups arrives as a list, or through the HTTP API as the string "[buyer ops]"."""
    raw = claims.get("cognito:groups") or []
    if isinstance(raw, str):
        raw = raw.strip("[]").replace(",", " ").split()
    return tuple(r for r in raw if r in taxonomy.ROLES)


def actor_from(event: dict) -> lifecycle.Actor | None:
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt", {}).get("claims") or {}
    sub = claims.get("sub")
    if not sub:
        return None
    who = claims.get("email") or claims.get("username") or claims.get("cognito:username") or sub
    return lifecycle.Actor(f"user:{who}", "person", roles_from_claims(claims))


def bearer(event: dict) -> str | None:
    """The caller's own access token, already checked by the API's authorizer."""
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    auth = headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else None
