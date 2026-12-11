"""Circuit breaker, level 1 (docs/region-lock-design.md 5.1; owner decisions 2026-12-11).

An SNS message from the request alarm (CloudFront requests above the limit in 15 minutes, state
ALARM) or from the budget (actual cost above 80 USD) sets the WAF rule rp-emergency-api to Block:
/api/* answers 503, the static site stays up. Only `infra/waf_rules.py --breaker reset` sets it
back to Count. An event {"dryrun": true, "trip": true} checks the path without writing.
"""

from __future__ import annotations

import copy
import json
import os

BREAKER = "rp-emergency-api"            # all of /api/*: the API-request alarm level 2 and the budget
BREAKER_PUBLIC = "rp-emergency-public"   # /api/public/* only: the API-request alarm level 1
BLOCK = {"Block": {"CustomResponse": {"ResponseCode": 503, "CustomResponseBodyKey": "rp-busy"}}}
KEEP = ("DefaultAction", "VisibilityConfig", "Description", "CaptchaConfig", "ChallengeConfig", "TokenDomains",
        "AssociationConfig", "DataProtectionConfig", "OnSourceDDoSProtectionConfig", "ApplicationConfig",
        "CustomResponseBodies")


def should_trip(event: dict) -> str | None:
    """The rule to set to Block, or None. The public alarm blocks /api/public/ only; the other alarm,
    the budget and a manual {"trip": true} block all of /api/ ({"trip": "public"}: the public rule)."""
    if event.get("trip"):
        return BREAKER_PUBLIC if event["trip"] == "public" else BREAKER
    for r in event.get("Records") or []:
        msg = (r.get("Sns") or {}).get("Message") or ""
        try:
            d = json.loads(msg)
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("NewStateValue") == "ALARM":
            return BREAKER_PUBLIC if str(d.get("AlarmName", "")).endswith("public-breaker") else BREAKER
        if "AWS Budget Notification" in msg or "Budget Name" in msg:
            return BREAKER
    return None


def blocked_rules(rules: list[dict], name: str = BREAKER) -> tuple[list[dict], bool]:
    """The rules with the named breaker rule set to Block; False if there is no such rule."""
    out, found = [], False
    for r in rules:
        r = copy.deepcopy(r)
        if r["Name"] == name:
            r.pop("Action", None)
            r["Action"] = copy.deepcopy(BLOCK)
            found = True
        out.append(r)
    return out, found


def handler(event: dict, context=None) -> dict:
    name = should_trip(event)
    if not name:
        return {"tripped": False, "reason": "not an alarm or budget message"}
    import boto3

    arn = os.environ["WEB_ACL_ARN"]
    acl_name, wid = arn.split("/")[-2], arn.split("/")[-1]
    waf = boto3.client("wafv2", region_name="us-east-1")
    got = waf.get_web_acl(Name=acl_name, Scope="CLOUDFRONT", Id=wid)
    acl = got["WebACL"]
    rules, found = blocked_rules(acl["Rules"], name)
    if not found:      # fail loudly: the Lambda error alarm mails the owner (security review A9)
        raise RuntimeError(f"breaker rule {name} missing in the web ACL")
    if event.get("dryrun"):
        return {"tripped": False, "dryrun": True, "rules": len(rules)}
    upd = {k: acl[k] for k in KEEP if acl.get(k) not in (None, "")}
    waf.update_web_acl(Name=acl_name, Scope="CLOUDFRONT", Id=wid, LockToken=got["LockToken"], Rules=rules, **upd)
    print(f"BREAKER TRIPPED: {name} set to Block in {acl_name}")
    return {"tripped": True, "rule": name}
