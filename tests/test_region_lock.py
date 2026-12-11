"""Region lock: the block list exists twice (infra/waf_rules.py for the CloudFront web ACL, the
Cognito web ACL in infra/template.yaml); they must be equal. The breaker trips only on an alarm in
state ALARM or a budget message, and changes only its own rule."""

import importlib.util
import json
from pathlib import Path

from roman_pipeline.cloud import breaker

ROOT = Path(__file__).resolve().parents[1]


def _waf_rules():
    spec = importlib.util.spec_from_file_location("waf_rules", ROOT / "infra" / "waf_rules.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_block_list_same_in_script_and_template():
    w = _waf_rules()
    t = (ROOT / "infra" / "template.yaml").read_text()
    block = t[t.index("  CognitoWebAcl:"):t.index("  CognitoWebAclAssociation:")]
    for c in w.COUNTRIES:
        assert f'"{c}"' in block or f" {c}," in block or f" {c}]" in block, c
    for r in w.UA_REGIONS:
        assert f"awswaf:clientip:geo:region:{r}" in block, r
    assert block.count("awswaf:clientip:geo:region:UA-") == len(w.UA_REGIONS)


def test_script_rules_count_and_block_modes():
    w = _waf_rules()
    count = {r["Name"]: r for r in w.desired("count", None)}
    block = {r["Name"]: r for r in w.desired("block", None)}
    assert all("Count" in (r.get("Action") or r.get("OverrideAction")) for r in count.values())
    assert block["rp-block-countries"]["Action"]["Block"]["CustomResponse"]["ResponseCode"] == 403
    assert block["rp-api-rate"]["Action"]["Block"]["CustomResponse"]["ResponseCode"] == 429
    assert block["rp-anonymizers"]["OverrideAction"] == {"None": {}}
    assert "Count" in block["rp-label-ukraine"]["Action"] and "Count" in block[w.BREAKER]["Action"]
    assert "Count" in block[w.BREAKER_PUBLIC]["Action"]
    assert block["rp-site-rate"]["Statement"]["RateBasedStatement"]["Limit"] == w.SITE_RATE_PER_5_MIN
    assert block["rp-public-rate"]["Statement"]["RateBasedStatement"]["Limit"] >= 10      # WAF minimum
    names = [r["Name"] for r in w.desired("block", None)]
    assert names.index(w.BREAKER_PUBLIC) < names.index(w.BREAKER)                         # public first
    assert len(names) + 3 <= 25                                                           # Pro plan: 25 rules
    tripped = w.desired("block", breaker.BLOCK)
    assert next(r for r in tripped if r["Name"] == w.BREAKER)["Action"] == breaker.BLOCK
    assert len({r["Priority"] for r in tripped}) == len(tripped)


def test_breaker_trips_only_on_alarm_or_budget():
    sns = lambda m: {"Records": [{"Sns": {"Message": m}}]}  # noqa: E731
    assert breaker.should_trip(sns(json.dumps({"NewStateValue": "ALARM", "AlarmName": "roman-sky-api-breaker"}))) \
        == breaker.BREAKER
    assert breaker.should_trip(sns(json.dumps({"NewStateValue": "ALARM",
                                               "AlarmName": "roman-sky-api-public-breaker"}))) == breaker.BREAKER_PUBLIC
    assert not breaker.should_trip(sns(json.dumps({"NewStateValue": "OK"})))
    assert breaker.should_trip(sns("AWS Budget Notification December 11, 2026 ...")) == breaker.BREAKER
    assert not breaker.should_trip({})
    assert breaker.should_trip({"trip": "public"}) == breaker.BREAKER_PUBLIC
    rules = [{"Name": "AWS-x", "Action": {"Count": {}}}, {"Name": breaker.BREAKER, "Action": {"Count": {}}}]
    out, found = breaker.blocked_rules(rules)
    assert found and out[0] == rules[0] and out[1]["Action"] == breaker.BLOCK and rules[1]["Action"] == {"Count": {}}
