"""API Lambda (HTTP API, payload format 2.0) for member jobs. docs/cloud-design.md.

Routes (CloudFront sends /api/* here; the JWT authorizer guards all but health):
  POST /api/jobs                  {"kind", "spec", "label"}  -> 202 job view
  GET  /api/jobs                  the caller's jobs (admins: ?owner=<sub>)
  GET  /api/jobs/{id}             one job (owner or admin)
  POST /api/jobs/{id}/cancel
  GET  /api/health                public: worker heartbeats
"""

from __future__ import annotations

import base64
import json
import os
import time

from . import jobs

_CLOUD = None
ONLINE_S = 180


def cloud():
    global _CLOUD
    if _CLOUD is None:
        from .aws import Cloud

        _CLOUD = Cloud()
    return _CLOUD


def _limits(admin: bool) -> dict:
    e = os.environ
    return {"jobs_per_day": int(e.get("ADMIN_JOBS_PER_DAY" if admin else "JOBS_PER_DAY", 500 if admin else 50)),
            "max_budget_gb": float(e.get("ADMIN_MAX_BUDGET_GB" if admin else "MAX_BUDGET_GB", 100 if admin else 20))}


def _resp(code: int, body) -> dict:
    return {"statusCode": code, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(body, default=str)}


def _groups(claims: dict) -> set[str]:
    g = claims.get("cognito:groups") or []
    if isinstance(g, str):  # the HTTP API JWT authorizer gives list claims as "[a b]"
        g = g.strip("[]").replace(",", " ").split()
    return set(g)


def _caller(event: dict) -> dict | None:
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    if not claims.get("sub"):
        return None
    groups = _groups(claims)
    return {"sub": claims["sub"], "name": claims.get("email") or claims.get("username") or claims["sub"],
            "member": bool(groups & {"members", "admins"}), "admin": "admins" in groups}


def _url_for(c):
    def url(key: str) -> str:
        return c.presign(key) if key.startswith("members/") else "/" + key
    return url


def handler(event: dict, context=None) -> dict:
    try:
        return _route(event)
    except jobs.JobError as e:
        return _resp(400, {"error": str(e)})
    except Exception as e:  # noqa: BLE001 - the client gets a 500 with the type only
        print(f"ERROR {type(e).__name__}: {e}")
        return _resp(500, {"error": f"internal error ({type(e).__name__})"})


def _route(event: dict) -> dict:
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = (event.get("rawPath") or "/").rstrip("/")
    parts = path.split("/")[1:]  # ["api", "jobs", ...]
    if parts[:2] == ["api", "health"]:
        now = time.time()
        ws = cloud().workers()
        return _resp(200, {"ok": True, "workers": {n: {**w, "online": now - w.get("seen", 0) < ONLINE_S}
                                                   for n, w in ws.items()},
                           "online": any(now - w.get("seen", 0) < ONLINE_S for w in ws.values())})
    if parts[:2] != ["api", "jobs"]:
        return _resp(404, {"error": "not found"})
    who = _caller(event)
    if who is None:
        return _resp(401, {"error": "login required"})
    if not who["member"]:
        return _resp(403, {"error": "your account is not in the members group"})
    c = cloud()
    if len(parts) == 2 and method == "POST":
        raw = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode()
        if len(raw) > jobs.MAX_BODY_BYTES + 1024:
            return _resp(413, {"error": "request too large"})
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            raise jobs.JobError("body must be JSON") from None
        if not isinstance(body, dict):
            raise jobs.JobError("body must be an object")
        lim = _limits(who["admin"])
        spec = jobs.check_spec(str(body.get("kind", "")), body.get("spec"), lim)
        now = time.time()
        if not c.take_quota(who["sub"], lim["jobs_per_day"], now):
            return _resp(429, {"error": f"daily limit of {lim['jobs_per_day']} jobs reached"})
        item = jobs.new_job(body["kind"], spec, who["sub"], who["name"], body.get("label", ""), now)
        c.put_job(item)
        c.send(item["id"])
        return _resp(202, jobs.view(item))
    if len(parts) == 2 and method == "GET":
        q = event.get("queryStringParameters") or {}
        owner = q.get("owner") if who["admin"] and q.get("owner") else who["sub"]
        return _resp(200, {"jobs": [jobs.view(i) for i in c.list_jobs(owner, int(q.get("limit", 50)))]})
    item = c.get_job(parts[2]) if len(parts) >= 3 and parts[2].startswith("j") else None
    if item is None or (item["owner"] != who["sub"] and not who["admin"]):
        return _resp(404, {"error": "no such job"})
    if len(parts) == 3 and method == "GET":
        return _resp(200, jobs.view(item, _url_for(c)))
    if len(parts) == 4 and parts[3] == "cancel" and method == "POST":
        c.request_cancel(item["id"], time.time())
        return _resp(200, jobs.view(c.get_job(item["id"]), _url_for(c)))
    return _resp(405, {"error": "method not allowed"})
