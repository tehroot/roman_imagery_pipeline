"""One cloud skybox job end to end: write it to the job table, wait for a home worker, check S3.

    uv run python deploy/cloud-worker/e2e_job.py [--profile roman] [--stack roman-sky]

Uses the operator's AWS profile (not the worker key). The job goes in under the test owner
"e2e-operator-test" with member limits; the box is a stored render in the program 1007 field, so
it normally finishes in seconds without MAST downloads. Exit code 0 when the job is done and its
files are in S3. Prints no secrets.
"""

from __future__ import annotations

import argparse
import sys
import time

import boto3

from roman_pipeline.cloud import jobs
from roman_pipeline.cloud.aws import Cloud

BOX = {"ra": 293.347, "dec": 46.1601, "w": 1.5, "h": 1.2, "scale": 0.11, "fetch": True}
OWNER = "e2e-operator-test"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="roman")
    ap.add_argument("--stack", default="roman-sky")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--timeout", type=float, default=300)
    a = ap.parse_args()
    s = boto3.Session(profile_name=a.profile, region_name=a.region)
    out = {o["OutputKey"]: o["OutputValue"]
           for o in s.client("cloudformation").describe_stacks(StackName=a.stack)["Stacks"][0]["Outputs"]}
    c = Cloud(table=out["JobsTableName"], bucket=out["BucketName"], session=s)
    spec = jobs.check_spec("skybox", BOX, jobs.MEMBER)
    item = jobs.new_job("skybox", spec, OWNER, "end-to-end test", "e2e test", tier=jobs.MEMBER)
    res = c.submit(item, OWNER, 1000, time.time(), jobs.MEMBER["active_jobs"])
    if res != "ok":
        print(f"submit refused: {res}")
        return 2
    t0 = time.time()
    while time.time() - t0 < a.timeout:
        j = c.get_job(item["id"])
        if j["status"] in jobs.FINAL:
            break
        time.sleep(3)
    v = jobs.view(j)
    print(f"job {v['id']}: {v['status']} | worker {v.get('worker')} | attempts {v.get('attempts')} | "
          f"{time.time() - t0:.0f} s | error {v.get('error')}")
    files = (v.get("result") or {}).get("files", [])
    ok = v["status"] == "done" and files and all(c.exists(f["s3_key"]) for f in files)
    for f in files:
        print(f"  {f['s3_key']}: {'in S3' if c.exists(f['s3_key']) else 'MISSING'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
