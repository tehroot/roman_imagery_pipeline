"""Scheduled check (every 5 minutes): is the home worker silent while a job waits? (F8)

Reads the worker heartbeats (item "workers") and asks the dispatch index for one claimable job.
It writes the result as one CloudWatch metric through the embedded metric format (a JSON log
line), so the function needs no cloudwatch:PutMetricData permission. The alarm "worker silent"
fires on WorkerSilent >= 1; a missing value (this check not running) also counts as breaching.
boto3 only (the Lambda runtime has it).
"""

from __future__ import annotations

import json
import os
import time
from decimal import Decimal

SILENT_S = 900            # no heartbeat for 15 minutes
DISPATCH_INDEX = "dispatch-lease"


def check(table, now: float) -> dict:
    """{"waiting": a job can be claimed now, "last_seen_age_s": seconds since the newest
    heartbeat (None: never), "silent": waiting and no heartbeat for SILENT_S}."""
    from boto3.dynamodb.conditions import Key

    workers = (table.get_item(Key={"id": "workers"}).get("Item") or {}).get("w") or {}
    seen = [float(w.get("seen", 0)) for w in workers.values() if isinstance(w, dict)]
    age = now - max(seen) if seen else None
    waiting = False
    for klass in ("t", "1", "p"):      # trusted/admins, members, public (cloud/jobs.py DISPATCH_ORDER)
        r = table.query(IndexName=DISPATCH_INDEX, Limit=1,
                        KeyConditionExpression=Key("dispatch").eq(klass) & Key("lease_until").lt(Decimal(repr(now))))
        if r.get("Items"):
            waiting = True
            break
    silent = waiting and (age is None or age > SILENT_S)
    return {"waiting": waiting, "last_seen_age_s": None if age is None else round(age), "silent": silent}


def emf_line(res: dict, namespace: str, now: float) -> str:
    """One embedded-metric-format record: WorkerSilent and JobWaiting (no dimensions)."""
    return json.dumps({"_aws": {"Timestamp": int(now * 1000), "CloudWatchMetrics": [
        {"Namespace": namespace, "Dimensions": [[]],
         "Metrics": [{"Name": "WorkerSilent", "Unit": "Count"}, {"Name": "JobWaiting", "Unit": "Count"}]}]},
        "WorkerSilent": int(res["silent"]), "JobWaiting": int(res["waiting"]),
        "LastSeenAgeS": res["last_seen_age_s"]})


def handler(event=None, context=None) -> dict:
    import boto3

    now = time.time()
    table = boto3.resource("dynamodb").Table(os.environ["ROMAN_JOBS_TABLE"])
    res = check(table, now)
    print(emf_line(res, os.environ.get("METRIC_NAMESPACE", "roman-sky"), now))
    return res
