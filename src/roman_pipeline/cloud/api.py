"""API Lambda (HTTP API, payload format 2.0) for member jobs. docs/cloud-design.md.

Routes (CloudFront sends /api/* here; the JWT authorizer guards all but health):
  POST /api/jobs                  {"kind", "spec", "label"}  -> 202 job view
  GET  /api/jobs                  the caller's jobs (admins: ?owner=<sub>)
  GET  /api/jobs/{id}             one job (owner or admin)
  POST /api/jobs/{id}/cancel
  GET  /api/me                    the caller: sub, email, groups, member, tier and its limits
  GET  /api/health                public: {"ok", "status": "online"|"offline"} only (own route throttle)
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


def _tier(who: dict) -> dict:
    """Limits of the caller: TRUSTED for the groups "trusted" and "admins", else MEMBER. The
    member's daily jobs and download budget come from the stack parameters (environment)."""
    if who["trusted"]:
        return dict(jobs.TRUSTED)
    e = os.environ
    return {**jobs.MEMBER, "jobs_per_day": int(e.get("JOBS_PER_DAY", jobs.MEMBER["jobs_per_day"])),
            "max_budget_gb": float(e.get("MAX_BUDGET_GB", jobs.MEMBER["max_budget_gb"]))}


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
            "member": bool(groups & {"members", "trusted", "admins"}), "admin": "admins" in groups,
            "trusted": bool(groups & {"trusted", "admins"})}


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
        # Public: a status word only (no worker names, host names or job ids).
        now = time.time()
        online = any(now - w.get("seen", 0) < ONLINE_S for w in cloud().workers().values())
        return _resp(200, {"ok": True, "status": "online" if online else "offline"})
    if parts == ["api", "me"] and method == "GET":
        # The caller as the job checks see them (the app shows the groups and limits from here).
        who = _caller(event)
        if who is None:
            return _resp(401, {"error": "login required"})
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
        return _resp(200, {"sub": who["sub"], "email": claims.get("email"),
                           "groups": sorted(_groups(claims)), "member": who["member"],
                           "tier": ("trusted" if who["trusted"] else "member") if who["member"] else None,
                           "limits": _tier(who) if who["member"] else None})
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
        tier = _tier(who)
        spec = jobs.check_spec(str(body.get("kind", "")), body.get("spec"), tier)
        now = time.time()
        item = jobs.new_job(body["kind"], spec, who["sub"], who["name"], body.get("label", ""), now, tier)
        # Daily quota + active-job slot + job in one transaction.
        res = c.submit(item, who["sub"], tier["jobs_per_day"], now, tier["active_jobs"])
        if res == "active":
            # The counter can drift (a job item that expired or was removed by hand): recount once.
            n = c.count_active(who["sub"])
            if n < tier["active_jobs"]:
                c.set_active(who["sub"], n)
                res = c.submit(item, who["sub"], tier["jobs_per_day"], now, tier["active_jobs"])
        if res == "daily":
            return _resp(429, {"error": f"daily limit of {tier['jobs_per_day']} jobs reached"})
        if res == "active":
            return _resp(429, {"error": f"limit of {tier['active_jobs']} queued or running jobs reached; "
                                        "wait for one to finish or cancel one"})
        return _resp(202, jobs.view(item, admin=who["admin"]))
    if len(parts) == 2 and method == "GET":
        q = event.get("queryStringParameters") or {}
        owner = q.get("owner") if who["admin"] and q.get("owner") else who["sub"]
        return _resp(200, {"jobs": [jobs.view(i, admin=who["admin"]) for i in c.list_jobs(owner, int(q.get("limit", 50)))]})
    item = c.get_job(parts[2]) if len(parts) >= 3 and parts[2].startswith("j") else None
    if item is None or (item["owner"] != who["sub"] and not who["admin"]):
        return _resp(404, {"error": "no such job"})
    if len(parts) == 3 and method == "GET":
        v = jobs.view(item, _url_for(c), admin=who["admin"])
        if v.get("status") == "queued":
            try:
                v["queue_position"] = c.queue_position(float(item["created"]))
            except Exception:  # noqa: BLE001 - an estimate; never fail the view for it
                pass
        return _resp(200, v)
    if len(parts) == 4 and parts[3] == "cancel" and method == "POST":
        c.request_cancel(item["id"], time.time(), owner=item["owner"], counted=bool(item.get("counted")))
        return _resp(200, jobs.view(c.get_job(item["id"]), _url_for(c), admin=who["admin"]))
    return _resp(405, {"error": "method not allowed"})
