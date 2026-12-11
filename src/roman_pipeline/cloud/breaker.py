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

BREAKER = "rp-emergency-api"
BLOCK = {"Block": {"CustomResponse": {"ResponseCode": 503, "CustomResponseBodyKey": "rp-busy"}}}
KEEP = ("DefaultAction", "VisibilityConfig", "Description", "CaptchaConfig", "ChallengeConfig", "TokenDomains",
        "AssociationConfig", "DataProtectionConfig", "OnSourceDDoSProtectionConfig", "ApplicationConfig",
        "CustomResponseBodies")


def should_trip(event: dict) -> bool:
    if event.get("trip"):
        return True
    for r in event.get("Records") or []:
        msg = (r.get("Sns") or {}).get("Message") or ""
        try:
            d = json.loads(msg)
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("NewStateValue") == "ALARM":
            return True
        if "AWS Budget Notification" in msg or "Budget Name" in msg:
            return True
    return False


def blocked_rules(rules: list[dict]) -> tuple[list[dict], bool]:
    """The rules with the breaker rule set to Block; False if there is no breaker rule."""
    out, found = [], False
    for r in rules:
        r = copy.deepcopy(r)
        if r["Name"] == BREAKER:
            r.pop("Action", None)
            r["Action"] = copy.deepcopy(BLOCK)
            found = True
        out.append(r)
    return out, found


def handler(event: dict, context=None) -> dict:
    if not should_trip(event):
        return {"tripped": False, "reason": "not an alarm or budget message"}
    import boto3

    arn = os.environ["WEB_ACL_ARN"]
    name, wid = arn.split("/")[-2], arn.split("/")[-1]
    waf = boto3.client("wafv2", region_name="us-east-1")
    got = waf.get_web_acl(Name=name, Scope="CLOUDFRONT", Id=wid)
    acl = got["WebACL"]
    rules, found = blocked_rules(acl["Rules"])
    if not found:
        print(f"ERROR breaker rule {BREAKER} missing in {name}")
        return {"tripped": False, "reason": "breaker rule missing"}
    if event.get("dryrun"):
        return {"tripped": False, "dryrun": True, "rules": len(rules)}
    upd = {k: acl[k] for k in KEEP if acl.get(k) not in (None, "")}
    waf.update_web_acl(Name=name, Scope="CLOUDFRONT", Id=wid, LockToken=got["LockToken"], Rules=rules, **upd)
    print(f"BREAKER TRIPPED: {BREAKER} set to Block in {name}")
    return {"tripped": True}
