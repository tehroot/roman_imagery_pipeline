"""The AWS side of the cloud jobs: DynamoDB job table, SQS queue, S3 results.

One class for the API Lambda and the home worker. Only boto3 (the Lambda
runtime has it). Table layout (docs/cloud-design.md):

- job items: id = "j...", GSI "owner-created" (owner, created)
- quota counters: id = "q#<owner>#<YYYY-MM-DD>", attribute n, ttl
- worker heartbeats: id = "workers", map attribute w: {name: {...}}
"""

from __future__ import annotations

import json
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

CATALOG_KEY = "data/catalog/renders.json"
VISIBILITY_S = 300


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


class Cloud:
    def __init__(self, table: str | None = None, queue_url: str | None = None, bucket: str | None = None,
                 region: str | None = None, session: boto3.Session | None = None):
        self.table_name = table or os.environ["ROMAN_JOBS_TABLE"]
        self.queue_url = queue_url or os.environ["ROMAN_QUEUE_URL"]
        self.bucket = bucket or os.environ["ROMAN_BUCKET"]
        s = session or boto3.Session(region_name=region or os.environ.get("AWS_REGION", "us-east-1"))
        self.table = s.resource("dynamodb").Table(self.table_name)
        self.sqs = s.client("sqs")
        self.s3 = s.client("s3")

    # --- jobs ------------------------------------------------------------------------
    def put_job(self, item: dict) -> None:
        self.table.put_item(Item=_dec(item), ConditionExpression="attribute_not_exists(id)")

    def get_job(self, jid: str) -> dict | None:
        r = self.table.get_item(Key={"id": jid}, ConsistentRead=True).get("Item")
        return _undec(r) if r else None

    def list_jobs(self, owner: str, limit: int = 50) -> list[dict]:
        r = self.table.query(IndexName="owner-created", KeyConditionExpression=Key("owner").eq(owner),
                             ScanIndexForward=False, Limit=limit)
        return [_undec(i) for i in r.get("Items", [])]

    def request_cancel(self, jid: str, now: float) -> None:
        """Queued: cancelled at once. Running: the worker stops at its next check."""
        try:
            self.table.update_item(Key={"id": jid}, UpdateExpression="SET #s = :c, finished = :t, stage = :c",
                                   ConditionExpression="#s = :q", ExpressionAttributeNames={"#s": "status"},
                                   ExpressionAttributeValues={":c": "cancelled", ":q": "queued", ":t": _dec(now)})
        except ClientError as e:
            if not _cond_failed(e):
                raise
            try:
                self.table.update_item(Key={"id": jid}, UpdateExpression="SET cancel = :y",
                                       ConditionExpression="#s = :r", ExpressionAttributeNames={"#s": "status"},
                                       ExpressionAttributeValues={":y": True, ":r": "running"})
            except ClientError as e2:
                if not _cond_failed(e2):
                    raise

    def take_quota(self, owner: str, limit: int, now: float) -> bool:
        """Count one job for the owner today (UTC); False when the day's limit is reached."""
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        try:
            self.table.update_item(Key={"id": f"q#{owner}#{day}"}, UpdateExpression="ADD n :one SET #ttl = :ttl",
                                   ConditionExpression="attribute_not_exists(n) OR n < :lim",
                                   ExpressionAttributeNames={"#ttl": "ttl"},
                                   ExpressionAttributeValues={":one": 1, ":lim": limit, ":ttl": int(now + 3 * 86400)})
            return True
        except ClientError as e:
            if _cond_failed(e):
                return False
            raise

    # --- worker side -------------------------------------------------------------------
    def claim(self, jid: str, worker: str, now: float, stale_s: float = 600) -> dict | None:
        """queued -> running for this worker, or take over a running job with an old heartbeat."""
        try:
            r = self.table.update_item(
                Key={"id": jid},
                UpdateExpression="SET #s = :r, worker = :w, started = if_not_exists(started, :t), heartbeat = :t, "
                                 "stage = :st",
                ConditionExpression="attribute_exists(id) AND (#s = :q OR (#s = :r AND heartbeat < :old))",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":r": "running", ":q": "queued", ":w": worker, ":t": _dec(now),
                                           ":old": _dec(now - stale_s), ":st": "started"},
                ReturnValues="ALL_NEW")
            return _undec(r["Attributes"])
        except ClientError as e:
            if _cond_failed(e):
                return None
            raise

    def progress(self, jid: str, worker: str, stage: str, detail: str, now: float) -> bool:
        """False when the job is no longer this worker's (taken over or cancelled while queued)."""
        try:
            self.table.update_item(Key={"id": jid}, UpdateExpression="SET stage = :s, detail = :d, heartbeat = :t",
                                   ConditionExpression="#st = :r AND worker = :w",
                                   ExpressionAttributeNames={"#st": "status"},
                                   ExpressionAttributeValues={":s": stage[:60], ":d": str(detail)[:300],
                                                              ":t": _dec(now), ":r": "running", ":w": worker})
            return True
        except ClientError as e:
            if _cond_failed(e):
                return False
            raise

    def finish(self, jid: str, worker: str, status: str, now: float, result: dict | None = None,
               error: str | None = None) -> bool:
        vals = {":s": status, ":t": _dec(now), ":r": "running", ":w": worker}
        expr = "SET #st = :s, finished = :t, stage = :s"
        if result is not None:
            expr += ", #res = :res"
            vals[":res"] = json.dumps(result, default=str)
        if error is not None:
            expr += ", #err = :e"
            vals[":e"] = error[:4000]
        names = {"#st": "status"}
        if result is not None:
            names["#res"] = "result"
        if error is not None:
            names["#err"] = "error"
        try:
            self.table.update_item(Key={"id": jid}, UpdateExpression=expr, ConditionExpression="#st = :r AND worker = :w",
                                   ExpressionAttributeNames=names, ExpressionAttributeValues=vals)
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

    # --- queue ---------------------------------------------------------------------------
    def send(self, jid: str) -> None:
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps({"id": jid}))

    def receive(self, wait_s: int = 20) -> list[dict]:
        r = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=wait_s,
                                     VisibilityTimeout=VISIBILITY_S)
        return r.get("Messages", [])

    def extend(self, receipt: str, seconds: int = VISIBILITY_S) -> None:
        self.sqs.change_message_visibility(QueueUrl=self.queue_url, ReceiptHandle=receipt, VisibilityTimeout=seconds)

    def delete(self, receipt: str) -> None:
        self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)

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

    def catalog_add(self, entries: list[dict], tries: int = 8) -> int:
        """Merge render entries (by key) into the public catalog with an ETag-conditional write,
        so several workers can add at the same time. Returns the catalog size."""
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
                if not _cond_failed(e):
                    raise
                time.sleep(0.05 * (i + 1))
        raise RuntimeError("catalog update: too many concurrent writers")
