"""Daily usage report by e-mail (owner decision 2026-12-11): growth of public rendering, uploads
from the home connection, S3 size, free space at home, traffic, WAF blocks, cost.

Runs once a day (EventBridge schedule) for the previous UTC day and publishes plain text to the
alarm topic (e-mail to the budget address). Every source is read on its own; a failing one shows
"n/a" and the report still goes out. boto3 only (the Lambda runtime has it).
"""

from __future__ import annotations

import datetime as dt
import os
import time


def _gb(n) -> str:
    return "n/a" if n is None else f"{n / 1e9:.2f} GB"


def _num(n) -> str:
    return "n/a" if n is None else f"{int(n):,}"


def _safe(f, *a):
    try:
        return f(*a)
    except Exception as e:  # noqa: BLE001 - one source must not stop the report
        print(f"usage source failed: {type(e).__name__}: {e}")
        return None


def prefix_size(s3, bucket: str, prefix: str) -> tuple[int, int]:
    total, n, kw = 0, 0, {}
    while True:
        r = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **kw)
        for o in r.get("Contents", []):
            total += o["Size"]
            n += 1
        if not r.get("IsTruncated"):
            return total, n
        kw["ContinuationToken"] = r["NextContinuationToken"]


def metric_sum(cw, namespace: str, name: str, dims: dict, start, end) -> float:
    r = cw.get_metric_statistics(Namespace=namespace, MetricName=name, StartTime=start, EndTime=end, Period=86400,
                                 Statistics=["Sum"], Dimensions=[{"Name": k, "Value": v} for k, v in dims.items()])
    return sum(p["Sum"] for p in r.get("Datapoints", []))


def month_cost(ce, today: dt.date) -> float:
    start = today.replace(day=1)
    if start == today:        # the first day of a month: the previous month in full
        start = (start - dt.timedelta(days=1)).replace(day=1)
    r = ce.get_cost_and_usage(TimePeriod={"Start": start.isoformat(), "End": today.isoformat()},
                              Granularity="MONTHLY", Metrics=["UnblendedCost"])
    return sum(float(x["Total"]["UnblendedCost"]["Amount"]) for x in r["ResultsByTime"])


def report(table, s3, bucket: str, cw=None, ce=None, env: dict | None = None, now: float | None = None) -> dict:
    """The figures for the previous UTC day."""
    env = env if env is not None else os.environ
    now = now or time.time()
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    day = today - dt.timedelta(days=1)
    d = day.isoformat()
    item = lambda k: (table.get_item(Key={"id": k}).get("Item") or {})  # noqa: E731
    up = _safe(item, f"u#{d}") or {}
    pub = _safe(item, f"q#public#{d}")
    workers = (_safe(item, "workers") or {}).get("w") or {}
    free = [float(w["data_free_gb"]) for w in workers.values() if isinstance(w, dict) and "data_free_gb" in w]
    seen = [float(w.get("seen", 0)) for w in workers.values() if isinstance(w, dict)]
    out = {
        "day": d,
        "public_renders": None if pub is None else int(pub.get("n", 0)),
        "public_cap": int(env.get("PUBLIC_JOBS_PER_DAY", 0)) or None,
        "uploads_all_bytes": int(up.get("all_bytes", 0)), "uploads_all_files": int(up.get("all_files", 0)),
        "uploads_public_bytes": int(up.get("public_bytes", 0)), "uploads_public_files": int(up.get("public_files", 0)),
        "data_free_gb": min(free) if free else None,
        "worker_last_seen_min": round((now - max(seen)) / 60) if seen else None,
    }
    sky = _safe(prefix_size, s3, bucket, "data/skybox/")
    hips = _safe(prefix_size, s3, bucket, "data/hips/")
    out["s3_skybox_bytes"], out["s3_skybox_files"] = sky or (None, None)
    out["s3_hips_bytes"], out["s3_hips_files"] = hips or (None, None)
    start = dt.datetime.combine(day, dt.time(0), dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    if cw is not None and env.get("DISTRIBUTION_ID"):
        out["cloudfront_requests"] = _safe(metric_sum, cw, "AWS/CloudFront", "Requests",
                                           {"DistributionId": env["DISTRIBUTION_ID"], "Region": "Global"}, start, end)
    if cw is not None and env.get("WEB_ACL_NAME"):
        out["waf_blocked"] = _safe(metric_sum, cw, "AWS/WAFV2", "BlockedRequests",
                                   {"WebACL": env["WEB_ACL_NAME"], "Rule": "ALL"}, start, end)
    if ce is not None:
        out["cost_month_usd"] = _safe(month_cost, ce, today)
    return out


def text(r: dict) -> str:
    cap = f" of {r['public_cap']:,}" if r.get("public_cap") else ""
    free = "n/a" if r["data_free_gb"] is None else f"{r['data_free_gb']:,.0f} GB"
    lines = [
        f"Roman sky usage, {r['day']} (UTC)",
        "",
        f"Public renders:          {_num(r['public_renders'])}{cap}",
        f"Uploads from home (all): {_gb(r['uploads_all_bytes'])} in {r['uploads_all_files']:,} files",
        f"  of them public:        {_gb(r['uploads_public_bytes'])} in {r['uploads_public_files']:,} files",
        f"S3 renders (data/skybox): {_gb(r['s3_skybox_bytes'])} in {_num(r['s3_skybox_files'])} files",
        f"S3 mosaics (data/hips):   {_gb(r['s3_hips_bytes'])} in {_num(r['s3_hips_files'])} files",
        f"Free space on the C240 data disk: {free} (worker seen {_num(r['worker_last_seen_min'])} min ago)",
    ]
    if "cloudfront_requests" in r:
        lines.append(f"Site requests (CloudFront): {_num(r['cloudfront_requests'])}")
    if "waf_blocked" in r:
        lines.append(f"Blocked by WAF:          {_num(r['waf_blocked'])}")
    if "cost_month_usd" in r:
        c = r["cost_month_usd"]
        lines.append(f"AWS cost this month so far: {'n/a' if c is None else f'${c:.2f}'} (budget alert 60, breaker 80)")
    lines += ["", "Limits: stack parameter PublicJobsPerDay; rules: infra/waf_rules.py."]
    return "\n".join(lines)


def handler(event=None, context=None) -> dict:
    import boto3

    env = os.environ
    table = boto3.resource("dynamodb").Table(env["ROMAN_JOBS_TABLE"])
    r = report(table, boto3.client("s3"), env["ROMAN_BUCKET"], boto3.client("cloudwatch", region_name="us-east-1"),
               boto3.client("ce", region_name="us-east-1"), env)
    boto3.client("sns").publish(TopicArn=env["TOPIC_ARN"], Subject=f"Roman sky usage {r['day']}"[:100],
                                Message=text(r))
    return r
