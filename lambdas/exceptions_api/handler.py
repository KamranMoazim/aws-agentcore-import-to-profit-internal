"""Exception API: the inbox people work from.

    GET  /me                        who you are and which roles you hold
    GET  /exception-types           the taxonomy: owners, SLAs, what "resolved" means
    GET  /exceptions                your open exceptions (?all=1 for every owner, ?closed=1, ?po=, ?shipment=)
    GET  /exceptions/{id}           one exception with its evidence, history and allowed resolutions
    POST /exceptions/{id}/events    act on it: comment, wait, resume, resolve, dismiss, reassign, reopen

Behind a Cognito JWT authorizer. Roles come from the token's cognito:groups claim (buyer, ops,
ap_clerk, controller), never from the request body. Agents do not call this API: they reach the
data through the AgentCore Gateway (day 22) and can only propose.
"""
from __future__ import annotations

import json

from db import exceptions_repo
from db.runtime import data_api_from_env
from truemargin.exceptions import lifecycle, taxonomy

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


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


def type_json(t: taxonomy.ExceptionType) -> dict:
    return {"code": t.code, "title": t.title, "stage": t.stage, "day": t.day, "owner": t.owner,
            "severity": t.severity, "slaHours": t.sla_hours, "resolvedMeans": t.resolved_means,
            "resolutions": [{"code": r, "needs": list(taxonomy.RESOLUTIONS[r]),
                             "dismissal": r in lifecycle.DISMISSALS} for r in t.resolutions],
            "raisedBy": list(t.sources)}


def handler(event, _context=None):
    route = event.get("routeKey", "")
    actor = actor_from(event)
    if actor is None:
        return _resp(401, {"errors": ["sign in"]})
    if not actor.roles:
        return _resp(403, {"errors": ["your account has no role yet; ask the controller to add you to a group"]})
    if route == "GET /me":
        return _resp(200, {"id": actor.id, "roles": list(actor.roles)})
    if route == "GET /exception-types":
        return _resp(200, {"types": [type_json(t) for t in taxonomy.TYPES], "roles": list(taxonomy.ROLES)})

    db = database()
    if route == "GET /exceptions":
        q = event.get("queryStringParameters") or {}
        roles = None if q.get("all") == "1" else actor.roles
        items = exceptions_repo.list_inbox(db, roles=roles, include_closed=q.get("closed") == "1",
                                           po_number=q.get("po"), shipment_ref=q.get("shipment"))
        return _resp(200, {"items": items, "count": len(items)})

    raw_id = (event.get("pathParameters") or {}).get("id", "")
    if not raw_id.isdigit():
        return _resp(400, {"errors": ["exception id must be a number"]})
    ex_id = int(raw_id)
    if route == "GET /exceptions/{id}":
        try:
            row = exceptions_repo.get(db, ex_id)
        except exceptions_repo.NotFound as e:
            return _resp(404, {"errors": [str(e)]})
        view = lifecycle.view(row, exceptions_repo._now())
        mine = actor.is_controller or row["owner_role"] in actor.roles
        return _resp(200, {**view, "detail": row["detail"], "evidence": row["evidence"], "path": row.get("path"),
                           "documentId": row.get("document_id"), "resolution": row.get("resolution"),
                           "typeInfo": type_json(taxonomy.get(row["type"])), "canAct": mine,
                           "events": [{"at": e["at"].isoformat(), "actor": e["actor"], "kind": e["actor_kind"],
                                       "action": e["action"], "from": e["from_status"], "to": e["to_status"],
                                       "note": e["note"], "resolution": e["resolution"], "details": e["details"]}
                                      for e in exceptions_repo.events(db, ex_id)]})
    if route == "POST /exceptions/{id}/events":
        try:
            body = json.loads(event.get("body") or "{}")
        except json.JSONDecodeError:
            return _resp(400, {"errors": ["body is not JSON"]})
        if not isinstance(body, dict) or not isinstance(body.get("details", {}), dict):
            return _resp(400, {"errors": ["body must be an object; details must be an object"]})
        ev = lifecycle.Event(action=str(body.get("action", "")), note=str(body.get("note", "")),
                             resolution=str(body.get("resolution", "")), details=body.get("details") or {},
                             owner_role=str(body.get("ownerRole", "")), waiting_on=str(body.get("waitingOn", "")))
        try:
            row = exceptions_repo.act(db, ex_id, ev, actor)
        except exceptions_repo.NotFound as e:
            return _resp(404, {"errors": [str(e)]})
        except lifecycle.Refused as r:
            return _resp({"state": 409, "forbidden": 403}.get(r.kind, 422), {"errors": [str(r)]})
        return _resp(200, lifecycle.view(row, exceptions_repo._now()))
    return _resp(404, {"errors": [f"no route {route}"]})
