"""API Lambda (HTTP API, payload format 2.0) for member jobs. docs/cloud-design.md.

Routes (CloudFront sends /api/* here; the JWT authorizer guards all but health):
  POST /api/jobs                  {"kind", "spec", "label"}  -> 202 job view
  GET  /api/jobs                  the caller's jobs (admins: ?owner=<sub>)
  GET  /api/jobs/{id}             one job (owner or admin)
  POST /api/jobs/{id}/cancel
  GET  /api/me                    the caller: sub, email, groups, member, tier and its limits
  *    /api/targets...            the target registry (members; cloud/targets.py, docs/targets-design.md)
  GET  /api/health                public: {"ok", "status": "online"|"offline", "public": "open"|"busy"|"closed"}
  POST /api/public/jobs           no login: a public skybox render (local data only); 202 view + "token" (once)
  GET  /api/public/jobs/{id}      header X-Job-Token; a wrong or missing token gives 404
  POST /api/public/jobs/{id}/cancel
"""

from __future__ import annotations

import base64
import hashlib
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


def _resp(code: int, body, headers: dict | None = None) -> dict:
    return {"statusCode": code,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store", **(headers or {})},
            "body": json.dumps(body, default=str)}


# --- public (anonymous) renders ------------------------------------------------------------

NOT_LOCAL = "not available for public rendering: needs data that is not on the pipeline server"
_LOCAL = {"t": 0.0, "cells": None}
LOCAL_CELLS_KEY = "data/catalog/local_cells.json"


def _public_tier() -> dict:
    """jobs.PUBLIC with the stack's daily cap (parameter PublicJobsPerDay, all visitors together)."""
    return {**jobs.PUBLIC, "jobs_per_day": int(os.environ.get("PUBLIC_JOBS_PER_DAY", jobs.PUBLIC["jobs_per_day"]))}


def _public_open() -> bool:
    return os.environ.get("PUBLIC_RENDERING", "closed") == "open"


def _public_state(c) -> str:
    if not _public_open():
        return "closed"
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if (c.counter(f"q#public#{day}") >= _public_tier()["jobs_per_day"]
            or c.counter("a#public") >= jobs.PUBLIC["active_jobs"]):
        return "busy"
    return "open"


def _origin_ok(event: dict) -> bool:
    """CloudFront adds X-Origin-Verify (stack parameter OriginSecret) to every API request. Without it
    a request came around CloudFront and the WAF (the API custom domain answers directly too).
    ORIGIN_CHECK: off | log (count and log only) | enforce (refuse)."""
    import hmac

    secret = os.environ.get("ORIGIN_SECRET", "")
    if not secret or os.environ.get("ORIGIN_CHECK", "off") == "off":
        return True
    got = (event.get("headers") or {}).get("x-origin-verify") or ""
    ok = hmac.compare_digest(got.encode(), secret.encode())
    if not ok:
        print("ORIGIN_CHECK request without the CloudFront origin header")
    return ok or os.environ.get("ORIGIN_CHECK") != "enforce"


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(str(v)))) if v is not None else default
    except ValueError:
        raise jobs.JobError("limit must be an integer") from None


def _ip_key(ip: str) -> str:
    """The per-address limit key: an IPv6 address counts by its /64 network (one subscriber)."""
    import ipaddress

    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6:
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    except ValueError:
        pass
    return ip


def _client_ip(event: dict) -> str:
    """The viewer's address. Through the site (CloudFront): the last X-Forwarded-For entry that is
    not the connecting CloudFront address (CloudFront appends the viewer's address; entries the
    viewer sent come before it). Directly: the connecting address."""
    rc = event.get("requestContext") or {}
    src = (rc.get("http") or {}).get("sourceIp", "")
    site = os.environ.get("SITE_DOMAIN")
    if site and rc.get("domainName") == site:
        xff = [x.strip() for x in ((event.get("headers") or {}).get("x-forwarded-for") or "").split(",") if x.strip()]
        xff = [x for x in xff if x != src]
        if xff:
            return xff[-1]
    return src


def _local_cells(c) -> list | None:
    """The published local coverage (cloud/publish.py), cached 10 min; None when unavailable."""
    now = time.time()
    if _LOCAL["cells"] is None or now - _LOCAL["t"] > 600:
        try:
            o = c.s3.get_object(Bucket=c.bucket, Key=LOCAL_CELLS_KEY)
            _LOCAL["cells"] = json.loads(o["Body"].read())["cells"]
        except Exception as e:  # noqa: BLE001 - the worker enforces local data anyway
            print(f"local cells: {type(e).__name__}")
            _LOCAL["cells"] = None
        _LOCAL["t"] = now
    return _LOCAL["cells"]


def _sep_arcmin(ra1, dec1, ra2, dec2) -> float:
    import math

    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c)))) * 60


def _covered(cells: list, spec: dict) -> bool:
    """A local cell of a requested filter overlaps the box (partial coverage is enough)."""
    half = 0.5 * (spec["width_arcmin"] ** 2 + spec["height_arcmin"] ** 2) ** 0.5
    want = {f.upper() for f in (spec.get("filters") or [])}
    return any((not want or c["f"] in want) and _sep_arcmin(spec["ra"], spec["dec"], c["ra"], c["dec"]) <= half + c["r"]
               for c in cells)


def _busy(reason: str, retry: int) -> dict:
    return _resp(429, {"error": "public rendering is busy; try again later", "reason": reason,
                       "retry_after_s": retry}, {"Retry-After": str(retry)})


def _public(event: dict, method: str, parts: list) -> dict:
    c = cloud()
    now = time.time()
    if len(parts) == 3 and method == "POST":
        if not _public_open():
            return _resp(503, {"error": "public rendering is closed"})
        raw = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode()
        if len(raw) > jobs.MAX_BODY_BYTES + 1024:
            return _resp(413, {"error": "request too large"})
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            raise jobs.JobError("body must be JSON") from None
        if not isinstance(body, dict) or not isinstance(body.get("spec"), dict):
            raise jobs.JobError("body must be an object with a spec object")
        if body.get("kind", "skybox") not in jobs.PUBLIC_KINDS:
            raise jobs.JobError("public rendering supports kind skybox only")
        if isinstance(body["spec"].get("profile"), dict):
            raise jobs.JobError("public rendering supports preset profiles only")
        # no band data files (large) for anonymous renders; local data only
        spec = {k: v for k, v in body["spec"].items() if k not in ("fetch", "budget_gb", "bands")}
        if str(spec.get("telescope") or "roman").lower() != "roman":
            raise jobs.JobError("public rendering supports Roman data only")
        spec = jobs.check_spec("skybox", spec, jobs.PUBLIC)
        spec.update(fetch=False, budget_gb=0)       # local data only: no downloads, no MAST partial reads
        cells = _local_cells(c)
        if cells is not None and not _covered(cells, spec):
            return _resp(400, {"error": NOT_LOCAL})
        item = jobs.new_job("skybox", spec, "public", "public", body.get("label", ""), now, jobs.PUBLIC)
        token, item["token_hash"] = jobs.new_token()
        ip = hashlib.sha256(_ip_key(_client_ip(event)).encode()).hexdigest()[:20]
        hour = int(now // 3600)
        extra = (f"q#ip#{ip}#{hour}", jobs.PUBLIC["per_ip_per_hour"], int(now + 7200))
        tier = _public_tier()
        res = c.submit(item, "public", tier["jobs_per_day"], now, tier["active_jobs"], extra)
        if res == "active":       # the counter can drift: recount once
            n = c.count_active("public")
            if n < tier["active_jobs"]:
                c.set_active("public", n)
                res = c.submit(item, "public", tier["jobs_per_day"], now, tier["active_jobs"], extra)
        if res == "daily":
            return _busy("daily_cap", int(86400 - now % 86400))
        if res == "active":
            return _busy("queue_full", 60)
        if res == "extra":
            return _busy("rate_limit", int(3600 - now % 3600))
        v = jobs.view(item)
        v["queue_position"] = c.queue_position(now, "p")
        return _resp(202, {**v, "token": token})
    jid = parts[3] if len(parts) >= 4 else ""
    item = c.get_job(jid) if jid else None
    tok = (event.get("headers") or {}).get("x-job-token")
    if not item or item.get("owner") != "public" or not jobs.token_ok(item, tok):
        return _resp(404, {"error": "no such job"})
    if len(parts) == 4 and method == "GET":
        v = jobs.view(item, _url_for(c))
        if v.get("status") == "queued":
            try:
                v["queue_position"] = c.queue_position(float(item["created"]), item.get("dispatch", "p"))
            except Exception:  # noqa: BLE001
                pass
        return _resp(200, v)
    if len(parts) == 5 and parts[4] == "cancel" and method == "POST":
        c.request_cancel(jid, now, owner="public", counted=bool(item.get("counted")))
        return _resp(200, jobs.view(c.get_job(jid), _url_for(c)))
    return _resp(405, {"error": "method not allowed"})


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
    """Member files: a CloudFront signed URL on the site (route /members/*, 1 h) when the signing key is
    configured, else an S3 presigned URL; public files: their site path."""
    from . import cfsign

    def url(key: str) -> str:
        if not key.startswith("members/"):
            return "/" + key
        return cfsign.signed_member_url(key) if cfsign.configured() else c.presign(key)
    return url


def handler(event: dict, context=None) -> dict:
    from .regions import RegionError

    try:
        return _route(event)
    except RegionError as e:
        return _resp(400, {"error": str(e), "region": e.region})
    except jobs.JobError as e:
        return _resp(400, {"error": str(e)})
    except Exception as e:  # noqa: BLE001 - the client gets a 500 with the type only
        print(f"ERROR {type(e).__name__}: {e}")
        return _resp(500, {"error": f"internal error ({type(e).__name__})"})


_TSTORE = None


def _target_render_info(kind: str, key: str, link: bool = False) -> dict | None:
    """Footprint of a cloud render or composite (its JSON in data/skybox/); None if S3 has none."""
    from .targets import footprint_from_wcs

    if kind not in ("render", "fits", "composite", "analysis"):
        return None
    c = cloud()
    try:
        o = c.s3.get_object(Bucket=c.bucket, Key=f"data/skybox/{key.split('/')[0]}.json")
        m = json.loads(o["Body"].read())
    except Exception:  # noqa: BLE001 - missing or unreadable: no footprint
        return None
    fp = footprint_from_wcs(m.get("wcs") or {})
    return {"footprint": fp, "filters": (m.get("request") or {}).get("filters"), "programs": m.get("programs")} \
        if fp else None


def _targets(event: dict, method: str, rest: list[str]) -> dict:
    """/api/targets*: members only (docs/targets-design.md 10.2); one handler with the local API."""
    global _TSTORE
    from .targets import TargetStore, handle

    who = _caller(event)
    if who is None:
        return _resp(401, {"error": "login required"})
    if not who["member"]:
        return _resp(403, {"error": "your account is not in the members group"})
    raw = event.get("body") or ""
    if event.get("isBase64Encoded") and raw:
        raw = base64.b64decode(raw).decode()
    if len(raw) > 64 * 1024:
        return _resp(413, {"error": "request too large"})
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return _resp(400, {"error": "body must be JSON"})
    if _TSTORE is None and os.environ.get("ROMAN_TARGETS_TABLE"):
        _TSTORE = TargetStore(os.environ["ROMAN_TARGETS_TABLE"], region=os.environ.get("AWS_REGION", "us-east-1"))
    c = cloud()

    def thumb_bytes(ln: dict) -> bytes | None:           # the stored public thumbnail copies
        u = ln.get("thumb_url") or ""
        if not u.startswith("/data/catalog/targets/thumbs/"):
            return None
        try:
            return c.s3.get_object(Bucket=c.bucket, Key=u.lstrip("/"))["Body"].read()
        except Exception:  # noqa: BLE001 - the dossier works without it
            return None

    def dossier_out(tid: str, name: str, data: bytes, ctype: str, fname: str) -> dict:
        key = f"data/catalog/targets/dossier/{tid}{'.html' if name.endswith('.html') else '.json'}"
        c.s3.put_object(Bucket=c.bucket, Key=key, Body=data, ContentType=ctype, CacheControl="no-cache",
                        ContentDisposition=f'attachment; filename="{fname}"')
        return {"url": "/" + key, "filename": fname, "bytes": len(data)}

    code, out = handle(_TSTORE, method, rest, event.get("queryStringParameters") or {}, body,
                       {"owner": who["sub"], "admin": who["admin"]}, render_info=_target_render_info,
                       where="cloud", vocab_public=False, thumb_bytes=thumb_bytes, dossier_out=dossier_out)
    if isinstance(out, dict) and out.get("__raw__"):    # the table export: a text download
        return {"statusCode": code, "headers": {"Content-Type": out["content_type"], "Cache-Control": "no-store",
                                                "Content-Disposition": f'attachment; filename="{out["filename"]}"'},
                "body": out["body"].decode()}
    return _resp(code, out)


def _route(event: dict) -> dict:
    if not _origin_ok(event):
        return _resp(403, {"error": "forbidden"})
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = (event.get("rawPath") or "/").rstrip("/")
    parts = path.split("/")[1:]  # ["api", "jobs", ...]
    if parts[:2] == ["api", "health"]:
        # Public: a status word only (no worker names, host names or job ids).
        now = time.time()
        online = any(now - w.get("seen", 0) < ONLINE_S for w in cloud().workers().values())
        try:
            pub = _public_state(cloud())
        except Exception:  # noqa: BLE001 - the health answer must not fail for it
            pub = "closed"
        return _resp(200, {"ok": True, "status": "online" if online else "offline", "public": pub})
    if parts[:3] == ["api", "public", "jobs"]:
        return _public(event, method, parts)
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
    if parts[:2] == ["api", "targets"]:
        return _targets(event, method, parts[2:])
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
        spec_in = body.get("spec")
        if body.get("kind") == "export" and isinstance(spec_in, dict) and spec_in.get("render") is not None:
            # The FITS (or other formats) of a stored render: the box comes from the render's JSON.
            key = str(spec_in["render"])
            if not jobs.KEY_RE.match(key):
                raise jobs.JobError("render must be a render key (16 hex characters)")
            try:
                o = c.s3.get_object(Bucket=c.bucket, Key=f"data/skybox/{key}.json")
                info = json.loads(o["Body"].read())
            except Exception:  # noqa: BLE001 - missing or unreadable: the same answer
                return _resp(404, {"error": "no such render"})
            extra = {k: spec_in[k] for k in ("fetch", "budget_gb") if k in spec_in}
            spec_in = {**jobs.export_spec_from_render(info, key, spec_in.get("formats") or ["fits"]), **extra}
        spec = jobs.check_spec(str(body.get("kind", "")), spec_in, tier)
        if body.get("kind") == "analyze" and spec.get("regions"):
            # The geometry needs the render's WCS (its JSON in S3): inside the render, simple, large enough.
            from .regions import normalise_regions

            try:
                o = c.s3.get_object(Bucket=c.bucket, Key=f"data/skybox/{spec['render']}.json")
                rinfo = json.loads(o["Body"].read())
            except Exception:  # noqa: BLE001
                return _resp(404, {"error": "no such render"})
            w = rinfo.get("wcs") or {}
            spec["regions"] = normalise_regions(spec["regions"], w, w.get("naxis"))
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
        return _resp(200, {"jobs": [jobs.view(i, admin=who["admin"]) for i in c.list_jobs(owner, _int(q.get("limit"), 50, 1, 200))]})
    item = c.get_job(parts[2]) if len(parts) >= 3 and parts[2].startswith("j") else None
    if item is None or (item["owner"] != who["sub"] and not who["admin"]):
        return _resp(404, {"error": "no such job"})
    if len(parts) == 3 and method == "GET":
        v = jobs.view(item, _url_for(c), admin=who["admin"])
        if v.get("status") == "queued":
            try:
                v["queue_position"] = c.queue_position(float(item["created"]), item.get("dispatch", "1"))
            except Exception:  # noqa: BLE001 - an estimate; never fail the view for it
                pass
        return _resp(200, v)
    if len(parts) == 4 and parts[3] == "cancel" and method == "POST":
        c.request_cancel(item["id"], time.time(), owner=item["owner"], counted=bool(item.get("counted")))
        return _resp(200, jobs.view(c.get_job(item["id"]), _url_for(c), admin=who["admin"]))
    return _resp(405, {"error": "method not allowed"})
