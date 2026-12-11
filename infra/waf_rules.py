#!/usr/bin/env python3
"""Region lock and API guards in the CloudFront flat-rate plan's WAF web ACL.

The plan created and owns the web ACL (CreatedByCloudFront-...), so CloudFormation does not manage
it (docs/region-lock-design.md). This script keeps the rules named "rp-..." equal to the list
below and leaves every other rule (the plan's AWS managed groups) as it is.

    uv run python infra/waf_rules.py                       # show the differences, change nothing
    uv run python infra/waf_rules.py --apply --mode count  # rules count matches, block nothing
    uv run python infra/waf_rules.py --apply --mode block  # rules block
    uv run python infra/waf_rules.py --breaker reset       # the API circuit breaker back to Count

The web ACL comes from the stack parameter CloudFrontWebAclArn (stack roman-sky). AWS profile:
--profile (default roman). The circuit breaker rule (rp-emergency-api) keeps its current action:
only the breaker Lambda sets Block, and only --breaker reset sets Count.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys

# Owner decisions 2026-12-11 (docs/region-lock-design.md, section 1).
COUNTRIES = ["CN", "HK", "MO", "CU", "IR", "KP", "RU", "VE", "BY"]
UA_REGIONS = ["UA-43", "UA-40", "UA-14", "UA-09", "UA-23", "UA-65"]
GUARDED = ["/api/", "/members/"]      # anonymizer list: compute and downloads only
API_RATE_PER_5_MIN = 300               # per client IP
PRIORITY_BASE = 10                     # after the plan's rules (0, 1, 2, ...)
BREAKER = "rp-emergency-api"

BODIES = {
    "rp-region": {"ContentType": "TEXT_PLAIN", "Content": "This service is not available in your region."},
    "rp-busy": {"ContentType": "TEXT_PLAIN", "Content": "Temporarily unavailable. Please try again later."},
    "rp-rate": {"ContentType": "TEXT_PLAIN", "Content": "Too many requests. Please try again later."},
}


def _vis(name: str) -> dict:
    return {"SampledRequestsEnabled": True, "CloudWatchMetricsEnabled": True, "MetricName": name}


def _starts(path: str) -> dict:
    return {"ByteMatchStatement": {"SearchString": path.encode(), "FieldToMatch": {"UriPath": {}},
                                   "TextTransformations": [{"Priority": 0, "Type": "NONE"}],
                                   "PositionalConstraint": "STARTS_WITH"}}


def _any_path(paths: list[str]) -> dict:
    return _starts(paths[0]) if len(paths) == 1 else {"OrStatement": {"Statements": [_starts(p) for p in paths]}}


def _block(code: int, body: str) -> dict:
    return {"Block": {"CustomResponse": {"ResponseCode": code, "CustomResponseBodyKey": body}}}


def desired(mode: str, breaker_action: dict | None) -> list[dict]:
    """The rp- rules. mode: "count" or "block" for the blocking rules."""
    act = (lambda code, body: _block(code, body)) if mode == "block" else (lambda code, body: {"Count": {}})
    region_labels = [{"LabelMatchStatement": {"Scope": "LABEL", "Key": f"awswaf:clientip:geo:region:{r}"}}
                     for r in UA_REGIONS]
    rules = [
        {"Name": "rp-block-countries", "Statement": {"GeoMatchStatement": {"CountryCodes": COUNTRIES}},
         "Action": act(403, "rp-region")},
        # A geo match labels the request with its region; the next rule blocks on the label
        # (AWS WAF cannot match a region with a geo match alone).
        {"Name": "rp-label-ukraine", "Statement": {"GeoMatchStatement": {"CountryCodes": ["UA"]}},
         "Action": {"Count": {}}},
        {"Name": "rp-block-regions", "Statement": {"OrStatement": {"Statements": region_labels}},
         "Action": act(403, "rp-region")},
        {"Name": BREAKER, "Statement": _starts("/api/"),
         "Action": breaker_action or {"Count": {}}},
        {"Name": "rp-api-rate",
         "Statement": {"RateBasedStatement": {"Limit": API_RATE_PER_5_MIN, "EvaluationWindowSec": 300,
                                              "AggregateKeyType": "IP", "ScopeDownStatement": _starts("/api/")}},
         "Action": act(429, "rp-rate")},
        {"Name": "rp-anonymizers",
         "Statement": {"ManagedRuleGroupStatement": {"VendorName": "AWS", "Name": "AWSManagedRulesAnonymousIpList",
                                                     "ScopeDownStatement": _any_path(GUARDED)}},
         "OverrideAction": {"None": {}} if mode == "block" else {"Count": {}}},
    ]
    for i, r in enumerate(rules):
        r["Priority"] = PRIORITY_BASE + i
        r["VisibilityConfig"] = _vis(r["Name"])
    return rules


def _norm(rule: dict) -> str:
    """Comparable JSON (bytes as text)."""
    return json.dumps(rule, sort_keys=True, default=lambda b: b.decode() if isinstance(b, bytes) else str(b))


def _action_word(rule: dict) -> str:
    a = rule.get("Action") or rule.get("OverrideAction") or {}
    return next(iter(a), "?")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--profile", default="roman")
    ap.add_argument("--stack", default="roman-sky")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: show them only)")
    ap.add_argument("--mode", choices=["count", "block"], default="count")
    ap.add_argument("--breaker", choices=["reset"], help="set rp-emergency-api back to Count")
    a = ap.parse_args()

    import boto3

    s = boto3.Session(profile_name=a.profile, region_name="us-east-1")
    params = {p["ParameterKey"]: p.get("ParameterValue") for p in
              s.client("cloudformation").describe_stacks(StackName=a.stack)["Stacks"][0]["Parameters"]}
    arn = params.get("CloudFrontWebAclArn") or ""
    if not arn:
        print("stack parameter CloudFrontWebAclArn is empty: no web ACL to manage")
        return 1
    name, wid = arn.split("/")[-2], arn.split("/")[-1]
    waf = s.client("wafv2")
    got = waf.get_web_acl(Name=name, Scope="CLOUDFRONT", Id=wid)
    acl, lock = got["WebACL"], got["LockToken"]
    others = [r for r in acl["Rules"] if not r["Name"].startswith("rp-")]
    mine = {r["Name"]: r for r in acl["Rules"] if r["Name"].startswith("rp-")}
    br = mine.get(BREAKER, {}).get("Action")
    if a.breaker == "reset":
        br = {"Count": {}}
    want = desired(a.mode, br)
    if any(r["Priority"] >= PRIORITY_BASE for r in others):
        print("a rule of the plan uses priority >= %d; raise PRIORITY_BASE first" % PRIORITY_BASE)
        return 1

    changes = 0
    print(f"web ACL {name}: {len(others)} other rule(s) kept: " + ", ".join(f"{r['Name']} ({_action_word(r)})" for r in others))
    for r in want:
        old = mine.get(r["Name"])
        state = "add" if old is None else ("same" if _norm(old) == _norm(r) else "change")
        changes += state != "same"
        print(f"  {state:6s} {r['Name']:22s} -> {_action_word(r)}")
    for n in sorted(set(mine) - {r["Name"] for r in want}):
        changes += 1
        print(f"  remove {n}")
    bodies = {**(acl.get("CustomResponseBodies") or {}), **BODIES}
    if bodies != (acl.get("CustomResponseBodies") or {}):
        changes += 1
        print("  change custom response bodies")
    if not changes:
        print("no changes")
        return 0
    if not a.apply:
        print("dry run: nothing written (add --apply)")
        return 0
    upd = {k: copy.deepcopy(acl[k]) for k in ("DefaultAction", "VisibilityConfig", "Description", "CaptchaConfig",
                                               "ChallengeConfig", "TokenDomains", "AssociationConfig",
                                               "DataProtectionConfig", "OnSourceDDoSProtectionConfig",
                                               "ApplicationConfig")
           if acl.get(k) not in (None, "")}
    upd.update(Name=name, Scope="CLOUDFRONT", Id=wid, LockToken=lock, Rules=others + want,
               CustomResponseBodies=bodies)
    waf.update_web_acl(**upd)
    print("applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
