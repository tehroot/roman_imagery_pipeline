"""The AWS side of the cloud jobs: the DynamoDB job table (also the job queue) and S3 results.

One class for the API Lambda and the home worker. Only boto3 (the Lambda runtime has it).
Table layout (docs/cloud-design.md, "Job protocol"):

- job items: id = "j...". GSI "owner-created" (owner, created) lists a member's jobs.
  GSI "dispatch-lease" (dispatch, lease_until), KEYS_ONLY and sparse: an item is in it only
  while "dispatch" exists, i.e. while the job is queued or running. A worker queries
  dispatch = "1" AND lease_until < now: queued jobs (lease_until = created) and running jobs
  whose worker stopped renewing the lease (dead worker or network outage).
- fencing: the claim adds 1 to "attempts" and returns it. Every later write of that worker
  has the condition status = running AND worker = me AND attempts = mine, so a worker that
  lost its job (lease expired, another claim) can never overwrite the new run.
- quota counters: id = "q#<owner>#<YYYY-MM-DD>", attribute n, ttl.
- worker heartbeats: id = "workers", map attribute w: {name: {...}}.
- TTL ("ttl") is set only on final jobs (done, empty, error, cancelled): a waiting job never expires.
"""

from __future__ import annotations

import json
import os
import random
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

CATALOG_KEY = "data/catalog/renders.json"
DISPATCH_INDEX = "dispatch-lease"
LEASE_S = 600            # a running job whose lease is this old is taken over (worker renews every 60 s)
MAX_ATTEMPTS = 5         # claims per job; the next claim ends the job with "error"
JOB_TTL_DAYS = 90        # final jobs only


def _dec(v):
    """floats -> Decimal for DynamoDB (it refuses float)."""
    if isinstance(v, float):
        return Decimal(repr(v))
    if isinstance(v, dict):
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def _undec(v):
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _undec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_undec(x) for x in v]
    return v


def _cond_failed(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") in ("ConditionalCheckFailedException", "PreconditionFailed")


def _ttl(now: float) -> int:
    return int(now + JOB_TTL_DAYS * 86400)


class Cloud:
    def __init__(self, table: str | None = None, bucket: str | None = None, region: str | None = None,
                 session: boto3.Session | None = None, client_config=None):
        """client_config: a botocore Config for the clients (the worker passes timeouts, retries and
        account_id_endpoint_mode="disabled", so the endpoint stays dynamodb.<region>.amazonaws.com)."""
        self.table_name = table or os.environ["ROMAN_JOBS_TABLE"]
        self.bucket = bucket or os.environ["ROMAN_BUCKET"]
        s = session or boto3.Session(region_name=region or os.environ.get("AWS_REGION", "us-east-1"))
        kw = {"config": client_config} if client_config is not None else {}
        self.table = s.resource("dynamodb", **kw).Table(self.table_name)
        self.ddb = self.table.meta.client        # takes and returns Python types (resource client)
        self.s3 = s.client("s3", **kw)

    # --- jobs (API side) ------------------------------------------------------------------
    def submit(self, item: dict, owner: str, limit: int, now: float) -> bool:
        """Count one job for the owner today (UTC) and write the job, in one transaction.
        False when the day's limit is reached (nothing is written)."""
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        try:
            self.ddb.transact_write_items(TransactItems=[
                {"Update": {"TableName": self.table_name, "Key": {"id": f"q#{owner}#{day}"},
                            "UpdateExpression": "ADD n :one SET #ttl = :ttl",
                            "ConditionExpression": "attribute_not_exists(n) OR n < :lim",
                            "ExpressionAttributeNames": {"#ttl": "ttl"},
                            "ExpressionAttributeValues": {":one": 1, ":lim": limit, ":ttl": int(now + 3 * 86400)}}},
                {"Put": {"TableName": self.table_name, "Item": _dec(item),
                         "ConditionExpression": "attribute_not_exists(id)"}},
            ])
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = e.response.get("CancellationReasons") or []
            if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
                return False
            raise

    def get_job(self, jid: str) -> dict | None:
        r = self.table.get_item(Key={"id": jid}, ConsistentRead=True).get("Item")
        return _undec(r) if r else None

    def list_jobs(self, owner: str, limit: int = 50) -> list[dict]:
        r = self.table.query(IndexName="owner-created", KeyConditionExpression=Key("owner").eq(owner),
                             ScanIndexForward=False, Limit=limit)
        return [_undec(i) for i in r.get("Items", [])]

    def request_cancel(self, jid: str, now: float) -> None:
        """Queued: cancelled at once (and out of the dispatch index). Running: the cancel flag;
        the worker stops at its next check, and no new claim takes the job."""
        try:
            self.table.update_item(
                Key={"id": jid}, UpdateExpression="SET #s = :c, finished = :t, stage = :c, #ttl = :ttl REMOVE dispatch",
                ConditionExpression="#s = :q", ExpressionAttributeNames={"#s": "status", "#ttl": "ttl"},
                ExpressionAttributeValues={":c": "cancelled", ":q": "queued", ":t": _dec(now), ":ttl": _ttl(now)})
            return
        except ClientError as e:
            if not _cond_failed(e):
                raise
        try:
            self.table.update_item(Key={"id": jid}, UpdateExpression="SET cancel = :y",
                                   ConditionExpression="#s = :r", ExpressionAttributeNames={"#s": "status"},
                                   ExpressionAttributeValues={":y": True, ":r": "running"})
        except ClientError as e:
            if not _cond_failed(e):
                raise

    # --- worker side ------------------------------------------------------------------------
    def poll(self, now: float, limit: int = 10) -> list[str]:
        """Job ids that a worker can claim now: queued, or running with an expired lease.
        The index is eventually consistent; the claim (a conditional write) decides."""
        r = self.table.query(IndexName=DISPATCH_INDEX, Limit=limit,
                             KeyConditionExpression=Key("dispatch").eq("1") & Key("lease_until").lt(_dec(now)))
        return [i["id"] for i in r.get("Items", [])]

    def claim(self, jid: str, worker: str, now: float, lease_s: float = LEASE_S) -> dict | None:
        """Take a job: queued, or running with an expired lease; never one with a cancel flag.
        Adds 1 to attempts (the fencing token). Returns the new item, or None if another worker
        was first or the job changed."""
        try:
            r = self.table.update_item(
                Key={"id": jid},
                UpdateExpression="SET #s = :r, worker = :w, started = if_not_exists(started, :t), heartbeat = :t, "
                                 "lease_until = :lease, stage = :st ADD attempts :one",
                ConditionExpression="attribute_exists(dispatch) AND lease_until < :t AND attribute_not_exists(cancel) "
                                    "AND (#s = :q OR #s = :r)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":r": "running", ":q": "queued", ":w": worker, ":t": _dec(now),
                                           ":lease": _dec(now + lease_s), ":st": "started", ":one": 1},
                ReturnValues="ALL_NEW")
            return _undec(r["Attributes"])
        except ClientError as e:
            if _cond_failed(e):
                return None
            raise

    def _fenced(self, worker: str, attempt: int) -> tuple[str, dict, dict]:
        return ("#st = :running AND worker = :w AND attempts = :a", {"#st": "status"},
                {":running": "running", ":w": worker, ":a": attempt})

    def progress(self, jid: str, worker: str, attempt: int, stage: str, detail: str, now: float,
                 lease_s: float = LEASE_S) -> bool:
        """Stage, detail, heartbeat, and a new lease. False when the job is no longer this run's
        (taken over after an expired lease, or ended): the worker must stop the job."""
        cond, names, vals = self._fenced(worker, attempt)
        try:
            self.table.update_item(Key={"id": jid},
                                   UpdateExpression="SET stage = :s, detail = :d, heartbeat = :t, lease_until = :lease",
                                   ConditionExpression=cond, ExpressionAttributeNames=names,
                                   ExpressionAttributeValues={**vals, ":s": stage[:60], ":d": str(detail)[:300],
                                                              ":t": _dec(now), ":lease": _dec(now + lease_s)})
            return True
        except ClientError as e:
            if _cond_failed(e):
                return False
            raise

    def finish(self, jid: str, worker: str, attempt: int, status: str, now: float, result: dict | None = None,
               error: str | None = None) -> bool:
        """End this run: final status, out of the dispatch index, TTL set. Fenced like progress()."""
        cond, names, vals = self._fenced(worker, attempt)
        expr = "SET #st = :s, finished = :t, stage = :s, #ttl = :ttl"
        vals = {**vals, ":s": status, ":t": _dec(now), ":ttl": _ttl(now)}
        names = {**names, "#ttl": "ttl"}
        if result is not None:
            expr += ", #res = :res"
            names["#res"] = "result"
            vals[":res"] = json.dumps(result, default=str)
        if error is not None:
            expr += ", #err = :e"
            names["#err"] = "error"
            vals[":e"] = error[:4000]
        try:
            self.table.update_item(Key={"id": jid}, UpdateExpression=expr + " REMOVE dispatch",
                                   ConditionExpression=cond, ExpressionAttributeNames=names,
                                   ExpressionAttributeValues=vals)
            return True
        except ClientError as e:
            if _cond_failed(e):
                return False
            raise

    def cancel_requested(self, jid: str) -> bool:
        it = self.table.get_item(Key={"id": jid}, ConsistentRead=True,
                                 ProjectionExpression="cancel, #s", ExpressionAttributeNames={"#s": "status"}).get("Item")
        return bool(it and (it.get("cancel") or it.get("status") == "cancelled"))

    def worker_heartbeat(self, name: str, info: dict, now: float) -> None:
        self.table.update_item(Key={"id": "workers"}, UpdateExpression="SET w = if_not_exists(w, :empty)",
                               ExpressionAttributeValues={":empty": {}})
        self.table.update_item(Key={"id": "workers"}, UpdateExpression="SET w.#n = :i",
                               ExpressionAttributeNames={"#n": name},
                               ExpressionAttributeValues={":i": _dec({**info, "seen": now})})

    def workers(self) -> dict:
        it = self.table.get_item(Key={"id": "workers"}).get("Item") or {}
        return _undec(it.get("w", {}))

    # --- results ---------------------------------------------------------------------------
    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def upload(self, path, key: str, content_type: str, immutable: bool = True) -> None:
        cc = "public, max-age=31536000, immutable" if immutable else "public, max-age=60"
        self.s3.upload_file(str(path), self.bucket, key, ExtraArgs={"ContentType": content_type, "CacheControl": cc})

    def presign(self, key: str, seconds: int = 900) -> str:
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
                                              ExpiresIn=seconds)

    def catalog_add(self, entries: list[dict], tries: int = 10) -> int:
        """Merge render entries (by key) into the public catalog with an ETag-conditional write,
        so several workers can add at the same time (retry with jittered backoff). Returns the size."""
        for i in range(tries):
            try:
                o = self.s3.get_object(Bucket=self.bucket, Key=CATALOG_KEY)
                cat, cond = json.loads(o["Body"].read()), {"IfMatch": o["ETag"]}
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                    raise
                cat, cond = {"version": 1, "renders": []}, {"IfNoneMatch": "*"}
            by_key = {r["key"]: r for r in cat["renders"]}
            for r in entries:
                by_key[r["key"]] = r
            cat["renders"] = sorted(by_key.values(), key=lambda r: r.get("created", 0))
            cat["updated"] = time.time()
            try:
                self.s3.put_object(Bucket=self.bucket, Key=CATALOG_KEY, Body=json.dumps(cat).encode(),
                                   ContentType="application/json", CacheControl="public, max-age=60", **cond)
                return len(cat["renders"])
            except ClientError as e:
                if not _cond_failed(e) and e.response.get("Error", {}).get("Code") != "ConditionalRequestConflict":
                    raise
                time.sleep(min(2.0, 0.05 * 2 ** i) * random.uniform(0.5, 1.5))
        raise RuntimeError("catalog update: too many concurrent writers")
