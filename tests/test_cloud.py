"""Cloud jobs (docs/cloud-design.md) against simulated AWS (moto). No real AWS access:
fake credentials, and the AWS config and credential files are /dev/null."""

import json
import threading
import time

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from roman_pipeline.cloud import api, jobs  # noqa: E402
from roman_pipeline.config import Config  # noqa: E402

LIM = {"max_budget_gb": 20.0}
MEMBER = {"sub": "u-1", "email": "a@example.org", "cognito:groups": "[members]"}


@pytest.fixture
def aws(monkeypatch, tmp_path):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1", "AWS_REGION": "us-east-1", "AWS_CONFIG_FILE": "/dev/null",
                 "AWS_SHARED_CREDENTIALS_FILE": "/dev/null"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        s = boto3.Session(region_name="us-east-1")
        s.client("dynamodb").create_table(
            TableName="jobs", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"},
                                  {"AttributeName": "owner", "AttributeType": "S"},
                                  {"AttributeName": "created", "AttributeType": "N"},
                                  {"AttributeName": "dispatch", "AttributeType": "S"},
                                  {"AttributeName": "lease_until", "AttributeType": "N"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {"IndexName": "owner-created", "Projection": {"ProjectionType": "ALL"},
                 "KeySchema": [{"AttributeName": "owner", "KeyType": "HASH"},
                               {"AttributeName": "created", "KeyType": "RANGE"}]},
                {"IndexName": "dispatch-lease", "Projection": {"ProjectionType": "KEYS_ONLY"},
                 "KeySchema": [{"AttributeName": "dispatch", "KeyType": "HASH"},
                               {"AttributeName": "lease_until", "KeyType": "RANGE"}]}])
        s.client("s3").create_bucket(Bucket="roman-test-bucket")
        from roman_pipeline.cloud.aws import Cloud

        c = Cloud("jobs", "roman-test-bucket", session=s)
        # Real DynamoDB and S3 check a write condition and write in one atomic step (the job claim
        # and the ETag-conditional catalog rely on that). moto checks and writes in two steps, so
        # parallel threads can both pass a condition. One lock around each simulated write gives the
        # tests the real services' atomicity; they then test our logic, not moto's thread safety.
        lock = threading.Lock()

        def atomic(fn):
            def call(*a, **k):
                with lock:
                    return fn(*a, **k)
            return call

        for obj, name in ((c.table, "update_item"), (c.table, "put_item"), (c.ddb, "transact_write_items"),
                          (c.s3, "put_object")):
            setattr(obj, name, atomic(getattr(obj, name)))
        monkeypatch.setattr(api, "_CLOUD", c)
        yield c


def ev(method, path, claims=None, body=None, query=None):
    e = {"rawPath": path, "requestContext": {"http": {"method": method}}}
    if claims:
        e["requestContext"]["authorizer"] = {"jwt": {"claims": claims}}
    if body is not None:
        e["body"] = json.dumps(body)
    if query:
        e["queryStringParameters"] = query
    return e


def call(*a, **k):
    r = api.handler(ev(*a, **k))
    return r["statusCode"], json.loads(r["body"])


SKY = {"ra": 50.6, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11, "filters": "F213,F158,F062"}


def submit(kind="skybox", spec=SKY, claims=MEMBER):
    code, v = call("POST", "/api/jobs", claims, {"kind": kind, "spec": spec})
    assert code == 202, v
    return v["id"]


def raw(aws, jid):
    return aws.table.get_item(Key={"id": jid}, ConsistentRead=True).get("Item")


# --- format and checks ---------------------------------------------------------------------

def test_limits_match_pipeline():
    from roman_pipeline import batch, export, skybox

    assert jobs.MAX_SIDE_PX == skybox.MAX_SIDE_PX and jobs.MAX_TILES == batch.MAX_TILES
    assert jobs.MAX_EXPORT_SIDE == export.MAX_EXPORT_SIDE and jobs.MAX_EXPORT_PX == export.MAX_EXPORT_PX
    assert set(jobs.EXPORT_FORMATS) == set(export.FORMATS)


def test_check_spec():
    s = jobs.check_spec("skybox", SKY, LIM)
    assert s["filters"] == ["F213", "F158", "F062"] and s["width_arcmin"] == 2 and s["budget_gb"] == 20
    bad = [("nope", SKY, "kind"), ("skybox", {**SKY, "filters": "F213,F158"}, "1 or 3"),
           ("skybox", {**SKY, "w": 30, "scale": 0.055}, "each side"), ("skybox", {**SKY, "budget_gb": 50}, "0..20"),
           ("skybox", {**SKY, "telescope": "mix", "filters": None}, "mix needs"),
           ("skybox", {**SKY, "ra": "x"}, "number"), ("skybox", {**SKY, "fetch": "yes"}, "true or false"),
           ("batch", {"tiles": [{"ra": 1, "dec": 2, "w": 1, "h": 1}], "skycells": ["052m38x10y10"]}, "either"),
           ("batch", {"skycells": ["../etc"]}, "skycell name"), ("batch", {"tiles": [{"ra": 1}]}, "tile 0"),
           ("export", {**SKY, "w": 50, "h": 50, "scale": 0.055}, "Gpx"),
           ("export", {**SKY, "formats": "tiff,gif"}, "formats"), ("export", {"batch": "b1"}, "batch region"),
           ("composite", {"base": "x", "top": "y"}, "render keys"),
           ("composite", {"base": "0123456789abcdef", "top": "c123456789abcdef", "mode": "add"}, "overlay")]
    for kind, spec, msg in bad:
        with pytest.raises(jobs.JobError, match=msg):
            jobs.check_spec(kind, spec, LIM)
    e = jobs.check_spec("export", {**SKY, "formats": "tiff, PNG", "overlay": {"telescope": "jwst", "opacity": 0.5,
                                                                              "fetch": False}}, LIM)
    assert e["formats"] == ["tiff", "png"] and e["overlay"] == {"telescope": "jwst", "opacity": 0.5}
    b = jobs.check_spec("batch", {"skycells": ["052m38x10y10"], "scale": 0.22}, LIM)
    assert b["skycells"] == ["052m38x10y10"] and b["scale"] == 0.22


def test_worker_client_config_pins_the_regional_endpoint():
    from roman_pipeline.cloud.worker import worker_client_config

    assert worker_client_config().account_id_endpoint_mode == "disabled"


# --- API Lambda ------------------------------------------------------------------------------

def test_api_submit_view_cancel_quota(aws, monkeypatch):
    monkeypatch.setenv("JOBS_PER_DAY", "2")
    assert call("POST", "/api/jobs", body={"kind": "skybox", "spec": SKY})[0] == 401
    assert call("POST", "/api/jobs", {"sub": "u-2", "cognito:groups": "[]"}, {"kind": "skybox", "spec": SKY})[0] == 403
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY, "label": "t"})
    assert code == 202 and v["status"] == "queued" and v["spec"]["filters"] == ["F213", "F158", "F062"]
    it = raw(aws, v["id"])
    assert it["dispatch"] == "1" and "ttl" not in it                    # a waiting job never expires
    assert aws.poll(time.time() + 1) == [v["id"]]
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": {**SKY, "w": 900}})[0] == 400
    assert call("GET", f"/api/jobs/{v['id']}", MEMBER)[1]["id"] == v["id"]
    assert call("GET", f"/api/jobs/{v['id']}", {**MEMBER, "sub": "u-3"})[0] == 404       # not the owner
    assert call("GET", f"/api/jobs/{v['id']}", {**MEMBER, "sub": "u-9", "cognito:groups": "[admins]"})[0] == 200
    assert [j["id"] for j in call("GET", "/api/jobs", MEMBER)[1]["jobs"]] == [v["id"]]
    code, c = call("POST", f"/api/jobs/{v['id']}/cancel", MEMBER)
    assert code == 200 and c["status"] == "cancelled"
    it = raw(aws, v["id"])
    assert "dispatch" not in it and "ttl" in it and aws.poll(time.time() + 1) == []
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 202
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 429  # 2 per day
    # the refused submit wrote no job (quota and job are one transaction)
    assert len(call("GET", "/api/jobs", MEMBER)[1]["jobs"]) == 2
    code, h = call("GET", "/api/health")
    assert code == 200 and h == {"ok": True, "status": "offline", "public": "closed"}


# --- worker ------------------------------------------------------------------------------------

def fake_render(calls, empty=False, fail=None):
    def render_box(cfg, man, req, prog=None, max_fetch_gb=25.0):
        calls.append((req, max_fetch_gb))
        if fail:
            raise ValueError(fail)
        if empty:
            return {"status": "empty", "reason": "no Roman L3 skycell overlaps this box"}
        prog and prog.set("gpu", "1 cells")
        key = f"{abs(hash((req.ra, req.dec))) % 16 ** 16:016x}"
        d = cfg.products_dir / "skybox"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{key}.png").write_bytes(b"\x89PNG fake")
        info = {"status": "done", "key": key, "png": f"{key}.png", "telescope": req.telescope,
                "request": {"ra": req.ra, "dec": req.dec, "width_arcmin": req.width_arcmin,
                            "height_arcmin": req.height_arcmin, "scale_arcsec": req.scale_arcsec,
                            "filters": list(req.filters or [])},
                "profile": req.profile, "wcs": {"crval": [req.ra, req.dec]}, "bands": None,
                "fetch": {"download_gb": 1.5}}
        (d / f"{key}.json").write_text(json.dumps(info))
        return info
    return render_box


def worker(aws, tmp_path, name="w1"):
    from roman_pipeline.cloud.worker import Worker

    cfg = Config(root=tmp_path)
    cfg.gpu.host = "gpu-host-x"           # an invented GPU host name (the member must never see it)
    return Worker(cfg, aws, name)


def test_worker_skybox_to_s3_and_catalog(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    jid = submit("skybox", {**SKY, "budget_gb": 5})
    w = worker(aws, tmp_path)
    assert w.poll_once() == "done"
    assert w.poll_once() is None                                    # nothing left to claim
    assert calls[0][1] == 5.0 and calls[0][0].filters == ("F213", "F158", "F062")
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert v["status"] == "done" and v["attempts"] == 1 and "worker" not in v    # members: no worker name
    assert raw(aws, jid)["worker"] == "w1"
    names = {f["name"]: f for f in v["result"]["files"]}
    key = v["result"]["key"]
    assert set(names) == {f"{key}.png", f"{key}.json"} and names[f"{key}.png"]["url"] == f"/data/skybox/{key}.png"
    assert aws.exists(f"data/skybox/{key}.png")
    cat = json.loads(aws.s3.get_object(Bucket=aws.bucket, Key="data/catalog/renders.json")["Body"].read())
    assert [r["key"] for r in cat["renders"]] == [key] and "owner" not in cat["renders"][0]
    it = raw(aws, jid)
    assert "dispatch" not in it and int(it["ttl"]) > time.time() + 80 * 86400


def test_worker_error_empty_and_cancel(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    def bad_filter(cfg, man, req, prog=None, max_fetch_gb=25.0):     # the package's own validation text
        skybox.BoxRequest(ra=50.6, dec=-37.2, filters=("F999", "F158", "F062")).normalised()

    monkeypatch.setattr(skybox, "render_box", bad_filter)
    jid = submit()
    w = worker(aws, tmp_path)
    assert w.poll_once() == "error"
    err = call("GET", f"/api/jobs/{jid}", MEMBER)[1]["error"]
    assert "F999" in err and err.endswith(f"(job {jid})")
    monkeypatch.setattr(skybox, "render_box", fake_render([], empty=True))
    jid2 = submit()
    assert w.poll_once() == "empty"
    jid3 = submit()
    call("POST", f"/api/jobs/{jid3}/cancel", MEMBER)
    assert w.poll_once() is None                                    # a cancelled job is out of the index
    assert call("GET", f"/api/jobs/{jid3}", MEMBER)[1]["status"] == "cancelled"
    assert call("GET", f"/api/jobs/{jid2}", MEMBER)[1]["status"] == "empty"


def test_cancel_race_claim_refuses_a_flagged_job(aws):
    now = time.time()
    item = jobs.new_job("skybox", SKY, "u-1", "a", now=now - 10)
    assert aws.submit(item, "u-1", 50, now - 10) == "ok"
    assert aws.claim(item["id"], "w1", now - 5, lease_s=1)["attempts"] == 1   # lease ends at now - 4
    aws.request_cancel(item["id"], now)                                         # running: flag only
    assert raw(aws, item["id"])["cancel"] is True
    assert aws.claim(item["id"], "w2", now) is None                             # expired lease, but cancelled
    assert aws.cancel_requested(item["id"])


def test_lease_takeover_and_fencing(aws):
    t0 = time.time()
    item = jobs.new_job("skybox", SKY, "u-1", "a", now=t0)
    assert aws.submit(item, "u-1", 50, t0) == "ok"
    jid = item["id"]
    assert aws.claim(jid, "w1", t0 + 1)["attempts"] == 1
    assert aws.poll(t0 + 100) == []                                  # lease valid: not offered
    assert aws.claim(jid, "w2", t0 + 100) is None
    assert aws.progress(jid, "w1", 1, "gpu", "", t0 + 60)             # renews to t0 + 660
    assert aws.poll(t0 + 650) == [] and aws.poll(t0 + 700) == [jid]  # w1 went silent
    assert aws.claim(jid, "w2", t0 + 700)["attempts"] == 2
    assert aws.progress(jid, "w1", 1, "gpu", "", t0 + 701) is False   # w1 comes back: fenced off
    assert aws.finish(jid, "w1", 1, "done", t0 + 702) is False
    # same worker name after an outage (the ABA case): only the attempt number tells the runs apart
    assert aws.claim(jid, "w1", t0 + 2000)["attempts"] == 3
    assert aws.finish(jid, "w2", 2, "done", t0 + 2001) is False
    assert aws.progress(jid, "w1", 1, "gpu", "", t0 + 2002) is False
    assert aws.finish(jid, "w1", 3, "done", t0 + 2003) is True
    it = raw(aws, jid)
    assert it["status"] == "done" and it["worker"] == "w1" and "dispatch" not in it
    assert aws.claim(jid, "w2", t0 + 9999) is None                   # a finished job is never claimed


def test_attempt_limit_ends_the_job(aws, tmp_path):
    from roman_pipeline.cloud.aws import MAX_ATTEMPTS

    t0 = time.time() - 100000
    item = jobs.new_job("skybox", SKY, "u-1", "a", now=t0)
    assert aws.submit(item, "u-1", 50, t0) == "ok"
    for k in range(MAX_ATTEMPTS):                                    # each run dies without renewing
        assert aws.claim(item["id"], f"w{k}", t0 + 1 + k * 1000)["attempts"] == k + 1
    w = worker(aws, tmp_path, "w-last")
    assert w.poll_once() == "error"                                  # the 6th claim ends it
    it = raw(aws, item["id"])
    assert it["status"] == "error" and "attempts" in it["error"] and "dispatch" not in it
    assert w.poll_once() is None


def test_batch_budget_and_export_presigned(aws, tmp_path, monkeypatch):
    from roman_pipeline import export, skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    tiles = [{"ra": 50.6 + i * 0.05, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11} for i in range(3)]
    jid = submit("batch", {"tiles": tiles, "filters": ["F213", "F158", "F062"], "budget_gb": 2})
    w = worker(aws, tmp_path)
    assert w.poll_once() == "done"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert v["result"]["counts"] == {"done": 3} and len(v["result"]["files"]) == 6
    # 1.5 GB per tile against a 2 GB budget: the third tile (at least) renders local data only
    assert any(not r.fetch for r, _ in calls) and v["result"]["download_gb"] >= 1.5

    def fake_export(cfg, man, ereq, out_dir, prog, cancelled=lambda: False):
        out_dir.mkdir(parents=True)
        (out_dir / "image.tif").write_bytes(b"II*\x00")
        (out_dir / "meta.json").write_text("{}")
        (out_dir / "work_rgba.npy").write_bytes(b"x")
        assert ereq.budget_gb == 20.0 and ereq.formats == ("tiff",)
        return {"status": "done", "size": [100, 80]}

    monkeypatch.setattr(export, "run_export", fake_export)
    jid = submit("export", SKY)
    assert w.poll_once() == "done"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    files = {f["name"]: f for f in v["result"]["files"]}
    assert set(files) == {"image.tif", "meta.json"} and files["image.tif"]["s3_key"] == f"members/exports/{jid}/image.tif"
    assert files["image.tif"]["url"].startswith("https://") and "Signature" in files["image.tif"]["url"]


def test_two_workers_never_run_one_job_twice(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    # 3 members with 2 jobs each (one member may have at most 3 queued or running jobs)
    ids = [submit("skybox", {**SKY, "ra": 50 + i * 0.1}, {**MEMBER, "sub": f"u-{i % 3}"}) for i in range(6)]
    ws = [worker(aws, tmp_path / f"w{k}", f"w{k}") for k in range(3)]
    results = []

    def drain(w):
        while (r := w.poll_once()) is not None:
            results.append((w.name, r))

    th = [threading.Thread(target=drain, args=(w,)) for w in ws]
    [t.start() for t in th]
    [t.join() for t in th]
    assert sorted(r for _, r in results) == ["done"] * 6 and len(calls) == 6
    assert all(raw(aws, j)["status"] == "done" and int(raw(aws, j)["attempts"]) == 1 for j in ids)


def test_catalog_concurrent_writers(aws):
    def add(t):
        for i in range(5):
            aws.catalog_add([{"key": f"{t}-{i}", "created": time.time()}])

    th = [threading.Thread(target=add, args=(t,)) for t in range(4)]
    [t.start() for t in th]
    [t.join() for t in th]
    cat = json.loads(aws.s3.get_object(Bucket=aws.bucket, Key="data/catalog/renders.json")["Body"].read())
    assert len(cat["renders"]) == 20


def test_worker_heartbeat_and_health(aws):
    aws.worker_heartbeat("c240", {"job": None}, time.time())
    aws.worker_heartbeat("cloud-gpu-1", {"job": "j1"}, time.time() - 600)
    _, h = call("GET", "/api/health")
    assert h == {"ok": True, "status": "online", "public": "closed"}  # public: status words only
    assert "c240" not in json.dumps(h) and "j1" not in json.dumps(h)


# --- limits (security review 2026-12-10: F1, F3, F4, F5) ---------------------------------------

TRUSTED = {"sub": "u-t", "email": "t@example.org", "cognito:groups": "[trusted]"}


def active_n(aws, owner):
    it = aws.table.get_item(Key={"id": f"a#{owner}"}, ConsistentRead=True).get("Item") or {}
    return int(it.get("n", 0))


def test_active_job_limit_and_release(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    monkeypatch.setattr(skybox, "render_box", fake_render([]))
    ids = [submit("skybox", {**SKY, "ra": 50 + i * 0.1}) for i in range(3)]
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})
    assert code == 429 and "3 queued or running" in v["error"] and active_n(aws, "u-1") == 3
    assert len(call("GET", "/api/jobs", MEMBER)[1]["jobs"]) == 3          # the refused job was not written
    call("POST", f"/api/jobs/{ids[0]}/cancel", MEMBER)                    # a queued cancel frees a slot
    assert active_n(aws, "u-1") == 2
    assert worker(aws, tmp_path).poll_once() == "done"                    # a finished job frees a slot
    assert active_n(aws, "u-1") == 1
    assert [submit() for _ in range(2)] and call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 429


def test_active_counter_self_repair(aws):
    aws.set_active("u-1", 3)                                               # drifted: no job is active
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 202
    assert active_n(aws, "u-1") == 1


def test_trusted_tier_limits(aws):
    big = {**SKY, "w": 30, "h": 30, "scale": 0.1}                            # 18000 px per side
    assert call("POST", "/api/jobs", MEMBER, {"kind": "export", "spec": big})[0] == 400   # member: 16384
    code, v = call("POST", "/api/jobs", TRUSTED, {"kind": "export", "spec": big})
    assert code == 202
    lim = json.loads(raw(aws, v["id"])["limits"])
    assert lim == {"tier": "trusted", "runtime_s": 21600, "max_upload_bytes": 25 * 10**9}
    for _ in range(9):
        assert submit(claims=TRUSTED)                                      # trusted: 10 active jobs
    assert call("POST", "/api/jobs", TRUSTED, {"kind": "skybox", "spec": SKY})[0] == 429
    jid = submit()
    assert json.loads(raw(aws, jid)["limits"]) == {"tier": "member", "runtime_s": 600, "max_upload_bytes": 2 * 10**9}


def test_profile_object_is_checked():
    ok = {"name": "mine", "base": "core", "mode": "rgb", "q": 12, "gamma": 1.2, "psf_match": True,
          "weights": {"f213": 1.0, "F158": 0.8, "F062": 1.1}, "doc": "a test"}
    out = jobs.check_spec("skybox", {**SKY, "profile": ok}, LIM)["profile"]
    assert out["weights"] == {"F213": 1.0, "F158": 0.8, "F062": 1.1} and out["name"] == "mine"
    bad = [({**ok, "evil": 1}, "unknown profile key"), ({**ok, "name": "<script>"}, "profile name"),
           ({**ok, "name": "x" * 40}, "profile name"), ({**ok, "gamma": 50}, "gamma"),
           ({**ok, "q": float("nan")}, "profile q"), ({**ok, "smooth_px": True}, "smooth_px"),
           ({**ok, "mode": "hdr"}, "mode"), ({**ok, "weights": {"<b>": 1}}, "weights"),
           ({**ok, "doc": "x" * 301}, "doc"), ({**ok, "psf_match": "yes"}, "psf_match")]
    for prof, msg in bad:
        with pytest.raises(jobs.JobError, match=msg):
            jobs.check_spec("skybox", {**SKY, "profile": prof}, LIM)
    with pytest.raises(jobs.JobError, match="unknown profile key"):              # the export overlay too
        jobs.check_spec("export", {**SKY, "overlay": {"telescope": "jwst", "profile": {"x": 1}}}, LIM)


def test_time_limit_stops_the_job(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    def slow_render(cfg, man, req, prog=None, max_fetch_gb=25.0):
        time.sleep(1.2)
        prog.set("gpu", "")                                                 # the next progress step
        raise AssertionError("not reached")

    monkeypatch.setattr(skybox, "render_box", slow_render)
    jid = submit()
    aws.table.update_item(Key={"id": jid}, UpdateExpression="SET limits = :l",
                          ExpressionAttributeValues={":l": json.dumps({"tier": "member", "runtime_s": 1,
                                                                       "max_upload_bytes": 10**9})})
    assert worker(aws, tmp_path).poll_once() == "error"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert v["status"] == "error" and "time limit" in v["error"] and active_n(aws, "u-1") == 0


def test_upload_limit_and_export_cleanup(aws, tmp_path, monkeypatch):
    from roman_pipeline import export

    def fake_export(cfg, man, ereq, out_dir, prog, cancelled=lambda: False):
        out_dir.mkdir(parents=True)
        (out_dir / "image.tif").write_bytes(b"x" * 5000)
        return {"status": "done", "size": [10, 10]}

    monkeypatch.setattr(export, "run_export", fake_export)
    jid = submit("export", SKY)
    aws.table.update_item(Key={"id": jid}, UpdateExpression="SET limits = :l",
                          ExpressionAttributeValues={":l": json.dumps({"tier": "member", "runtime_s": 600,
                                                                       "max_upload_bytes": 1000})})
    w = worker(aws, tmp_path)
    assert w.poll_once() == "error"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert "upload limit" in v["error"] and not aws.exists(f"members/exports/{jid}/image.tif")
    assert not (tmp_path / "products" / "exports" / jid).exists()           # no copy stays on tank
    jid = submit("export", SKY)                                             # within the limit
    assert w.poll_once() == "done" and aws.exists(f"members/exports/{jid}/image.tif")
    assert not (tmp_path / "products" / "exports" / jid).exists()


def test_composite_refuses_a_bad_png_name(aws, tmp_path):
    key = "0123456789abcdef"
    aws.s3.put_object(Bucket=aws.bucket, Key=f"data/skybox/{key}.json",
                      Body=json.dumps({"png": "../../../etc/x.png"}).encode())
    with pytest.raises(ValueError, match="bad PNG name"):
        worker(aws, tmp_path).fetch_render(key)


# --- member messages (F10) -------------------------------------------------------------------------

LEAK = "[Errno 2] No such file: '/tank/roman/archive/x.asdf' via gpu-host-x at 192.0.2.45"


def _no_leak(text):
    return not any(x in text for x in ("/tank", "gpu-host-x", "192.0.2", "Errno", "roman-test-bucket"))


def test_job_error_text_has_no_local_detail(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    def fails_at_gpu(cfg, man, req, prog=None, max_fetch_gb=25.0):
        prog.set("gpu", "3 cells, 7 MB to gpu-host-x")
        raise OSError(LEAK)

    monkeypatch.setattr(skybox, "render_box", fails_at_gpu)
    jid = submit()
    assert worker(aws, tmp_path).poll_once() == "error"
    it = raw(aws, jid)
    assert it["error"] == f"GPU step failed (job {jid})" and _no_leak(it["detail"]) and _no_leak(json.dumps(
        call("GET", f"/api/jobs/{jid}", MEMBER)[1]))
    assert "the server" in it["detail"]                               # the host name was replaced


def test_library_value_error_is_not_passed_through(aws, tmp_path, monkeypatch):
    import json as js
    from roman_pipeline import skybox

    def lib_error(cfg, man, req, prog=None, max_fetch_gb=25.0):
        prog.set("bin", "")
        js.loads("{bad")                                                  # a ValueError raised in a library

    monkeypatch.setattr(skybox, "render_box", lib_error)
    jid = submit()
    assert worker(aws, tmp_path).poll_once() == "error"
    assert raw(aws, jid)["error"] == f"render failed (job {jid})"


def test_batch_tile_error_has_no_local_detail(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    good = fake_render([])

    def second_fails(cfg, man, req, prog=None, max_fetch_gb=25.0):
        if req.ra > 50.62:
            prog.set("download", "")
            raise RuntimeError(LEAK)
        return good(cfg, man, req, prog, max_fetch_gb)

    monkeypatch.setattr(skybox, "render_box", second_fails)
    tiles = [{"ra": 50.6 + i * 0.05, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11} for i in range(2)]
    jid = submit("batch", {"tiles": tiles, "filters": ["F213", "F158", "F062"]})
    assert worker(aws, tmp_path).poll_once() == "done"
    t = [x for x in call("GET", f"/api/jobs/{jid}", MEMBER)[1]["result"]["tiles"] if x["status"] == "error"]
    assert len(t) == 1 and t[0]["error"] == f"download from MAST failed (job {jid}, tile {t[0]['idx']})"


def test_message_rules():
    from roman_pipeline.cloud import messages as m
    from roman_pipeline.diskguard import DiskFull

    assert m.safe_text("unknown ROMAN filter(s) F999") == "unknown ROMAN filter(s) F999"
    for bad in ("/tank/roman/x", "s3://bucket/key", "see https://x", "user@host", "host 10.1.2.3", "x" * 301):
        assert m.safe_text(bad) is None
    assert m.safe_text("render on gpu-host-x", ("gpu-host-x",)) is None
    assert m.clean_detail("7 MB to GPU-HOST-X", ("gpu-host-x",)) == "7 MB to the server"
    assert m.clean_detail("wrote /tank/roman/x") == ""
    assert m.member_message(DiskFull("the data file system has 87 GB free"), "download", "j1") == m.DISK + " (job j1)"
    assert m.member_message(m.JobLimit("time limit of 10 min reached"), "gpu", "j1", 3) == \
        "time limit of 10 min reached (job j1, tile 3)"
    assert m.member_message(KeyError("x"), None, "j1") == "internal error (job j1)"


# --- worker-silent check (F8) ----------------------------------------------------------------------

def test_monitor_worker_silent(aws):
    from roman_pipeline.cloud import monitor

    now = time.time()
    assert monitor.check(aws.table, now) == {"waiting": False, "last_seen_age_s": None, "silent": False}
    item = jobs.new_job("skybox", SKY, "u-1", "a", now=now - 60)
    assert aws.submit(item, "u-1", 50, now - 60) == "ok"
    r = monitor.check(aws.table, now)
    assert r["waiting"] and r["silent"] and r["last_seen_age_s"] is None      # a job waits, no worker ever
    aws.worker_heartbeat("c240", {"job": None}, now - 120)
    assert monitor.check(aws.table, now) == {"waiting": True, "last_seen_age_s": 120, "silent": False}
    aws.worker_heartbeat("c240", {"job": None}, now - 1000)
    assert monitor.check(aws.table, now)["silent"] is True                    # 16 min without a heartbeat
    assert aws.claim(item["id"], "c240", now - 5, lease_s=600)                # running, lease valid
    assert monitor.check(aws.table, now)["waiting"] is False                  # nothing waits: no alarm
    line = json.loads(monitor.emf_line({"waiting": True, "last_seen_age_s": 5, "silent": True}, "ns", now))
    m = line["_aws"]["CloudWatchMetrics"][0]
    assert m["Namespace"] == "ns" and m["Dimensions"] == [[]] and line["WorkerSilent"] == 1


# --- static catalog of the public site (cloud/publish.py) --------------------------------------------

def test_publish_uploads_only_changes(aws, monkeypatch):
    import gzip as gz

    from roman_pipeline.cloud import publish as pub

    state = {"cells": [1, 2]}

    def fake_build(man):
        return {"renderable.json": {"generated": time.time(), "seconds": 0.1, "skycells": state["cells"]},
                "datasets.json": {"datasets": ["A"]}}

    monkeypatch.setattr(pub, "build", fake_build)
    r = pub.publish(aws, None)
    assert sorted(r["changed"]) == ["datasets.json", "renderable.json"]
    get = lambda k: aws.s3.get_object(Bucket=aws.bucket, Key="data/catalog/" + k)  # noqa: E731
    m = json.loads(get("manifest.json")["Body"].read())
    assert m["version"] == 1 and set(m["files"]) == {"renderable.json", "datasets.json"}
    o = get("renderable.json")
    assert o["CacheControl"] == "no-cache" and json.loads(o["Body"].read())["skycells"] == [1, 2]
    time.sleep(0.01)
    assert pub.publish(aws, None)["changed"] == []                  # only the volatile fields changed
    state["cells"] = [1, 2, 3]
    assert pub.publish(aws, None)["changed"] == ["renderable.json"]
    monkeypatch.setattr(pub, "GZIP_ABOVE", 10)                       # a large file is stored gzipped
    assert set(pub.publish(aws, None, force=True)["changed"]) == {"renderable.json", "datasets.json"}
    o = get("renderable.json")
    assert o.get("ContentEncoding") == "gzip" and json.loads(gz.decompress(o["Body"].read()))["skycells"] == [1, 2, 3]


def test_me_shows_groups_tier_and_limits(aws):
    code, v = call("GET", "/api/me", MEMBER)
    assert code == 200 and v["sub"] == "u-1" and v["email"] == "a@example.org"
    assert v["groups"] == ["members"] and v["member"] and v["tier"] == "member"
    assert v["limits"]["jobs_per_day"] == api._tier({"trusted": False})["jobs_per_day"]
    code, v = call("GET", "/api/me", TRUSTED)
    assert v["tier"] == "trusted" and v["limits"] == api._tier({"trusted": True})
    code, v = call("GET", "/api/me", {"sub": "u-x", "email": "x@example.org"})   # signed in, no group
    assert code == 200 and not v["member"] and v["tier"] is None and v["limits"] is None
    assert call("GET", "/api/me")[0] == 401
    assert call("POST", "/api/me", MEMBER)[0] == 404


def test_worker_name_only_for_admins(aws):
    jid = submit()
    aws.table.update_item(Key={"id": jid}, UpdateExpression="SET worker = :w", ExpressionAttributeValues={":w": "host-x"})
    assert "worker" not in call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert all("worker" not in j for j in call("GET", "/api/jobs", MEMBER)[1]["jobs"])
    admin = {"sub": "u-1", "email": "a@example.org", "cognito:groups": "[admins]"}
    assert call("GET", f"/api/jobs/{jid}", admin)[1]["worker"] == "host-x"


def test_cloud_job_step_progress_while_running(aws, tmp_path, monkeypatch):
    """The worker writes the step progress (files, bytes) to the job item at most every
    PROGRESS_TICK_S; the job view shows it while the job runs; the end removes it."""
    from roman_pipeline import skybox
    from roman_pipeline.cloud import worker as wk

    monkeypatch.setattr(wk, "PROGRESS_TICK_S", 0.05)
    seen = {}
    base = fake_render([])

    def render_box(cfg, man, req, prog=None, max_fetch_gb=25.0):
        prog.set("download", "2 coadds")
        prog.begin_step("download", files_total=2, bytes_total=1000)
        prog.add_bytes(400)
        prog.file_done()
        time.sleep(0.4)                                        # the ticker writes meanwhile
        seen["view"] = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
        return base(cfg, man, req, prog, max_fetch_gb)

    monkeypatch.setattr(skybox, "render_box", render_box)
    jid = submit()
    assert worker(aws, tmp_path).poll_once() == "done"
    p = seen["view"]["progress"]
    assert p["step"] == "download" and p["files_done"] == 1 and p["files_total"] == 2
    assert p["bytes_done"] == 400 and p["bytes_total"] == 1000
    assert "progress" not in raw(aws, jid) and "progress" not in call("GET", f"/api/jobs/{jid}", MEMBER)[1]


def test_queue_position_of_queued_jobs(aws):
    ids = [submit() for _ in range(3)]
    assert call("GET", f"/api/jobs/{ids[0]}", MEMBER)[1]["queue_position"] == 1
    assert call("GET", f"/api/jobs/{ids[2]}", MEMBER)[1]["queue_position"] == 3


# --- public (anonymous) renders --------------------------------------------------------------

PUB_SPEC = {"ra": 50.6, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11, "filters": "F213,F158,F062"}


def pub_ev(method, path, body=None, token=None, ip="203.0.113.7"):
    e = ev(method, path, body=body)
    e["headers"] = {"x-forwarded-for": f"{ip}, 198.51.100.1"}
    e["requestContext"]["http"]["sourceIp"] = "198.51.100.1"         # the CloudFront edge
    e["requestContext"]["domainName"] = "site.example.org"
    if token:
        e["headers"]["x-job-token"] = token
    r = api.handler(e)
    return r["statusCode"], json.loads(r["body"]), r["headers"]


@pytest.fixture
def public(aws, monkeypatch):
    monkeypatch.setenv("PUBLIC_RENDERING", "open")
    monkeypatch.setenv("SITE_DOMAIN", "site.example.org")
    monkeypatch.setattr(api, "_LOCAL", {"t": 0.0, "cells": None})
    aws.s3.put_object(Bucket=aws.bucket, Key=api.LOCAL_CELLS_KEY, Body=json.dumps(
        {"cells": [{"f": "F158", "ra": 50.6, "dec": -37.2, "r": 3.0}]}).encode())
    return aws


def test_public_closed_by_default(aws, monkeypatch):
    monkeypatch.delenv("PUBLIC_RENDERING", raising=False)
    assert pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC})[0] == 503
    assert call("GET", "/api/health")[1]["public"] == "closed"


def test_public_submit_view_token_and_local_only(public):
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": {**PUB_SPEC, "fetch": True,
                                                                                "budget_gb": 50}})
    assert code == 202 and v["status"] == "queued" and v["token"] and v["queue_position"] == 1
    assert "owner_name" not in v and "worker" not in v
    item = raw(public, v["id"])
    assert item["dispatch"] == "p" and item["owner"] == "public" and "token" not in item
    spec = json.loads(item["spec"])
    assert spec["fetch"] is False and spec["budget_gb"] == 0                 # never from the client
    assert pub_ev("GET", f"/api/public/jobs/{v['id']}", token=v["token"])[0] == 200
    assert pub_ev("GET", f"/api/public/jobs/{v['id']}", token="wrong")[0] == 404
    assert pub_ev("GET", f"/api/public/jobs/{v['id']}")[0] == 404
    mid = submit()                                                               # a member job
    assert pub_ev("GET", f"/api/public/jobs/{mid}", token=v["token"])[0] == 404
    assert public.poll(time.time() + 1)[0] == mid                                # members first
    code, c, _ = pub_ev("POST", f"/api/public/jobs/{v['id']}/cancel", token=v["token"])
    assert code == 200 and c["status"] == "cancelled" and public.counter("a#public") == 0
    assert int(raw(public, v["id"])["ttl"]) < time.time() + 2 * 86400              # public items: 1 day


def test_public_refusals(public, monkeypatch):
    far = {**PUB_SPEC, "ra": 200.0, "dec": 10.0}
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": far})
    assert code == 400 and v["error"] == api.NOT_LOCAL
    assert pub_ev("POST", "/api/public/jobs", {"kind": "batch", "spec": PUB_SPEC})[0] == 400
    assert pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": {**PUB_SPEC, "telescope": "jwst"}})[0] == 400
    for _ in range(5):
        assert pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC})[0] == 202
    code, v, h = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC})
    assert code == 429 and v["reason"] == "rate_limit" and int(h["Retry-After"]) > 0
    # a spoofed first X-Forwarded-For entry does not escape the per-IP limit
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC}, ip="10.9.9.9, 203.0.113.7")
    assert code == 429 and v["reason"] == "rate_limit"
    monkeypatch.setitem(jobs.PUBLIC, "active_jobs", 5)                           # 5 waiting = queue full
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC}, ip="203.0.113.8")
    assert code == 429 and v["reason"] == "queue_full"
    assert call("GET", "/api/health")[1]["public"] == "busy"


def test_public_job_runs_local_only_and_tags_results(public, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC})
    w = worker(public, tmp_path)
    assert w.poll_once() == "done"
    req, budget = calls[0]
    assert req.fetch is False and budget == 0.0
    res = json.loads(raw(public, v["id"])["result"])
    for f in res["files"]:
        tags = public.s3.get_object_tagging(Bucket=public.bucket, Key=f["s3_key"])["TagSet"]
        assert {"Key": "class", "Value": "public"} in tags
    entry = {"key": "old", "created": 0, "expires": 1}
    public.catalog_add([entry])
    from roman_pipeline.cloud.aws import CATALOG_KEY
    cat = json.loads(public.s3.get_object(Bucket=public.bucket, Key=CATALOG_KEY)["Body"].read())
    keys = {r["key"] for r in cat["renders"]}
    assert "old" not in keys and res["key"] in keys                              # expired entries drop out
    assert next(r for r in cat["renders"] if r["key"] == res["key"])["expires"] > time.time() + 29 * 86400


def test_public_daily_cap_from_stack_parameter(public, monkeypatch):
    monkeypatch.setenv("PUBLIC_JOBS_PER_DAY", "1")
    assert pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC})[0] == 202
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": PUB_SPEC}, ip="203.0.113.9")
    assert code == 429 and v["reason"] == "daily_cap"
    assert call("GET", "/api/health")[1]["public"] == "busy"


def test_publish_hips_uploads_only_new_or_changed(aws, tmp_path):
    import os

    from roman_pipeline.cloud import publish as pub

    cfg = Config(root=tmp_path)
    d = cfg.products_dir / "hips" / "p1" / "Norder4" / "Dir0"
    d.mkdir(parents=True)
    (d / "Npix1.webp").write_bytes(b"w1")
    (cfg.products_dir / "hips" / "p1" / "properties").write_text("x")
    (cfg.products_dir / "hips" / "index.json").write_text("{}")
    r = pub.publish_hips(aws, cfg, workers=2)
    assert r["hips_uploaded"] == 3 and r["hips_files"] == 3
    o = aws.s3.get_object(Bucket=aws.bucket, Key="data/hips/p1/Norder4/Dir0/Npix1.webp")
    assert o["ContentType"] == "image/webp" and "max-age=86400" in o["CacheControl"]
    assert aws.s3.get_object(Bucket=aws.bucket, Key="data/hips/index.json")["CacheControl"] == "no-cache"
    assert aws.s3.get_object(Bucket=aws.bucket, Key="data/hips/p1/properties")["ContentType"].startswith("text/plain")
    assert pub.publish_hips(aws, cfg)["hips_uploaded"] == 0                       # unchanged: nothing
    (d / "Npix1.webp").write_bytes(b"w1-new")
    os.utime(d / "Npix1.webp", (2e9, 2e9))
    assert pub.publish_hips(aws, cfg)["hips_uploaded"] == 1


def test_usage_report_and_upload_counter(aws):
    from roman_pipeline.cloud import usage

    now = time.time()
    y = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
    aws.count_upload(now - 86400, 1_000_000, True)
    aws.count_upload(now - 86400, 500_000, False)
    aws.table.put_item(Item={"id": f"q#public#{y}", "n": 7})
    aws.worker_heartbeat("c240", {"job": None, "data_free_gb": 4321.5}, now - 120)
    aws.s3.put_object(Bucket=aws.bucket, Key="data/skybox/a.png", Body=b"x" * 2000)
    aws.s3.put_object(Bucket=aws.bucket, Key="data/hips/index.json", Body=b"{}")

    class CW:
        def get_metric_statistics(self, **k):
            return {"Datapoints": [{"Sum": 1234.0}]}

    class CE:
        def get_cost_and_usage(self, **k):
            raise RuntimeError("no access")              # a failing source shows n/a

    r = usage.report(aws.table, aws.s3, aws.bucket, CW(), CE(),
                     {"PUBLIC_JOBS_PER_DAY": "1000", "DISTRIBUTION_ID": "D1", "WEB_ACL_NAME": "acl"}, now)
    assert r["day"] == y and r["public_renders"] == 7 and r["public_cap"] == 1000
    assert r["uploads_all_bytes"] == 1_500_000 and r["uploads_public_files"] == 1
    assert r["s3_skybox_bytes"] == 2000 and r["s3_hips_files"] == 1 and r["data_free_gb"] == 4321.5
    assert r["cloudfront_requests"] == 1234.0 and r["cost_month_usd"] is None
    t = usage.text(r)
    assert "Public renders:          7 of 1,000" in t and "4,322 GB" in t and "n/a" in t


def test_monitor_sees_waiting_jobs_of_every_class(aws):
    from roman_pipeline.cloud import monitor

    now = time.time()
    aws.table.put_item(Item={"id": "jp", "dispatch": "p", "lease_until": int(now - 10)})
    assert monitor.check(aws.table, now)["waiting"] is True


# --- security review 2026-12-11, batch 1 ------------------------------------------------------------

def test_origin_check_off_log_enforce(public, monkeypatch):
    monkeypatch.setenv("ORIGIN_SECRET", "s3cret-value")
    monkeypatch.setenv("ORIGIN_CHECK", "log")
    assert call("GET", "/api/health")[0] == 200                   # log: counted, not refused
    monkeypatch.setenv("ORIGIN_CHECK", "enforce")
    assert call("GET", "/api/health")[0] == 403
    e = ev("GET", "/api/health")
    e["headers"] = {"x-origin-verify": "s3cret-value"}
    assert api.handler(e)["statusCode"] == 200
    e["headers"] = {"x-origin-verify": "wrong"}
    assert api.handler(e)["statusCode"] == 403


def test_public_spec_filter_and_ipv6_key(public):
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": {**PUB_SPEC, "profile": {"mode": "rgb"}}})
    assert code == 400 and "preset" in v["error"]
    code, v, _ = pub_ev("POST", "/api/public/jobs", {"kind": "skybox", "spec": {**PUB_SPEC, "bands": True}})
    assert code == 202 and not json.loads(raw(public, v["id"])["spec"]).get("bands")
    assert api._ip_key("2001:db8:1:2:aaaa::1") == api._ip_key("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert api._ip_key("203.0.113.7") == "203.0.113.7"
    assert jobs.PUBLIC["max_upload_bytes"] == 300 * 10**6
    assert call("GET", "/api/jobs", MEMBER, query={"limit": "abc"})[0] == 400


def test_cancelled_job_of_a_dead_worker_is_ended_and_frees_the_queue(aws):
    jid = submit()
    now = time.time()
    item = aws.claim(jid, "w1", now)
    assert item is not None
    aws.request_cancel(jid, now)                                     # running: the cancel flag only
    later = now + 3600                                               # the lease expired, the worker is gone
    assert aws.claim(jid, "w2", later) is None
    assert aws.end_cancelled(jid, later)
    it = raw(aws, jid)
    assert it["status"] == "cancelled" and "dispatch" not in it
    assert aws.counter(f"a#{MEMBER['sub']}") == 0
    assert aws.poll(later) == []


def test_cleanup_of_local_public_renders(tmp_path):
    import os

    from roman_pipeline.cloud import publish as pub

    cfg = Config(root=tmp_path)
    d = cfg.products_dir / "skybox"
    d.mkdir(parents=True)
    for k in ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"):
        for ext in (".png", ".json", "_bands.bin"):
            (d / f"{k}{ext}").write_bytes(b"x" * 10)
    (d / "aaaaaaaaaaaaaaaa.public").touch()
    os.utime(d / "aaaaaaaaaaaaaaaa.public", (1, 1))                  # old public-only render
    r = pub.cleanup_public_renders(cfg, days=30)
    assert r["public_renders_removed"] == 1 and r["public_bytes_freed"] == 30
    assert not (d / "aaaaaaaaaaaaaaaa.png").exists() and (d / "bbbbbbbbbbbbbbbb.png").exists()


# --- FITS of a stored render -------------------------------------------------------------------------

RENDER_JSON = {"key": "2716747e3c5ccceb", "telescope": "roman",
               "request": {"ra": 69.22535535213211, "dec": -61.813155555555554, "width_arcmin": 1.173320461308668,
                           "height_arcmin": 0.7040000000000001, "scale_arcsec": 0.055, "filters": ["F146"],
                           "program": None, "fetch": True, "profile": {"name": "lsb", "mode": "gray"}},
               "wcs": {"naxis": [1280, 768], "crpix": [640.5, 384.5]}}


def test_export_spec_from_render_keeps_the_grid():
    s = jobs.export_spec_from_render(RENDER_JSON, "2716747e3c5ccceb")
    assert s["w"] == RENDER_JSON["request"]["width_arcmin"] and s["scale"] == 0.055 and s["filters"] == ["F146"]
    assert s["formats"] == ["fits"] and s["render_key"] == "2716747e3c5ccceb" and s["profile"] == "core"
    out = jobs.check_spec("export", s, jobs.MEMBER)
    assert out["render_key"] == "2716747e3c5ccceb" and out["width_arcmin"] == RENDER_JSON["request"]["width_arcmin"]
    with pytest.raises(jobs.JobError):
        jobs.export_spec_from_render(RENDER_JSON, "../x")


def test_cloud_export_of_a_render(aws):
    aws.s3.put_object(Bucket=aws.bucket, Key="data/skybox/2716747e3c5ccceb.json", Body=json.dumps(RENDER_JSON).encode())
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "export", "spec": {"render": "2716747e3c5ccceb"}})
    assert code == 202 and v["spec"]["render_key"] == "2716747e3c5ccceb" and v["spec"]["formats"] == ["fits"]
    assert v["spec"]["ra"] == RENDER_JSON["request"]["ra"] and v["spec"]["scale_arcsec"] == 0.055
    assert call("POST", "/api/jobs", MEMBER, {"kind": "export", "spec": {"render": "0000000000000000"}})[0] == 404
    assert call("POST", "/api/jobs", MEMBER, {"kind": "export", "spec": {"render": "../../etc"}})[0] == 400


def test_write_fits_records_the_render(tmp_path):
    import numpy as np
    from astropy.io import fits

    from roman_pipeline.export import write_fits
    from roman_pipeline.skybox import BoxRequest

    r = RENDER_JSON["request"]
    req = BoxRequest(ra=r["ra"], dec=r["dec"], width_arcmin=r["width_arcmin"], height_arcmin=r["height_arcmin"],
                     scale_arcsec=0.055, filters=("F146",)).normalised()
    W, H = req.size_px
    assert [W, H] == RENDER_JSON["wcs"]["naxis"]                       # the export grid is the render's
    write_fits(np.zeros((1, H, W), np.float32), ["F146"], req, tmp_path / "x.fits", "u", render_key="2716747e3c5ccceb")
    h = fits.getheader(tmp_path / "x.fits", 1)
    assert h["RENDKEY"] == "2716747e3c5ccceb" and h["BUNIT"] == "MJy/sr"
    assert [h["CRPIX1"], h["CRPIX2"]] == RENDER_JSON["wcs"]["crpix"] and h["NAXIS1"] == 1280


# --- CloudFront signed member URLs; the analyze job kind ---------------------------------------------

def _rsa_key():
    crypto = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    k = crypto.generate_private_key(public_exponent=65537, key_size=2048)
    nums = k.private_numbers()
    return k, nums.public_numbers.n, nums.d


def test_cloudfront_signature_equals_botocore():
    from botocore.signers import CloudFrontSigner
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    from roman_pipeline.cloud import cfsign

    k, n, d = _rsa_key()
    now = 1_800_000_000
    mine = cfsign.sign_path("members/analysis/j1/result.json", "site.example.org", "KXYZ", n, d, now=now)
    signer = CloudFrontSigner("KXYZ", lambda m: k.sign(m, padding.PKCS1v15(), hashes.SHA1()))
    import datetime as dt
    ref = signer.generate_presigned_url("https://site.example.org/members/analysis/j1/result.json",
                                        date_less_than=dt.datetime.fromtimestamp(now + cfsign.LIFETIME_S, dt.timezone.utc))
    assert mine.startswith("/members/analysis/j1/result.json?Expires=")
    assert mine.split("?", 1)[1] == ref.split("?", 1)[1]                   # identical query: policy, signature, id


def test_member_urls_use_cloudfront_when_configured(aws, monkeypatch):
    from roman_pipeline.cloud import cfsign

    k, n, d = _rsa_key()
    monkeypatch.setenv("CF_KEY_PAIR_ID", "KXYZ")
    monkeypatch.setenv("CF_SIGNING_PARAM", "/test/key")
    monkeypatch.setenv("SITE_DOMAIN", "site.example.org")
    monkeypatch.setattr(cfsign, "_KEY", {"n": n, "d": d, "t": time.time()})
    url = api._url_for(aws)("members/exports/j1/x.fits")
    assert url.startswith("/members/exports/j1/x.fits?Expires=") and "Key-Pair-Id=KXYZ" in url
    assert api._url_for(aws)("data/skybox/a.png") == "/data/skybox/a.png"
    monkeypatch.delenv("CF_KEY_PAIR_ID")
    assert api._url_for(aws)("members/exports/j1/x.fits").startswith("https://roman-test-bucket.s3")  # S3 presign


def test_analyze_job_spec(aws):
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "analyze", "spec": {"render": "2716747e3c5ccceb",
                                                                             "params": {"nsigma": 2}}})
    assert code == 202 and v["kind"] == "analyze" and v["spec"]["params"]["nsigma"] == 2.0
    assert v["spec"]["params"]["aperture_min_valid"] == 0.8
    for bad in ({"render": "../x"}, {"render": "2716747e3c5ccceb", "params": {"nsigma": 99}},
                {"render": "2716747e3c5ccceb", "regions": [[1, 2]]}, {"render": "2716747e3c5ccceb", "params": {"x": 1}}):
        assert call("POST", "/api/jobs", MEMBER, {"kind": "analyze", "spec": bad})[0] == 400
    with pytest.raises(jobs.JobError):
        jobs.check_spec("analyze", {"render": "2716747e3c5ccceb"}, jobs.PUBLIC)
    assert jobs.worker_limits(jobs.MEMBER, "analyze")["runtime_s"] == 600


def test_analyze_regions_api(aws):
    """Regions: geometry checked against the render JSON in S3; a bad region gives 400 with its name;
    a region error of the worker shows as error_region in the job view."""
    from roman_pipeline.cloud.regions import RegionError, error_region

    wcs = {"crval": [69.22535535213211, -61.813155555555554], "crpix": [640.5, 384.5],
           "cdelt": [1.5277777777777777e-05, 1.5277777777777777e-05], "pc": [[-1.0, 0.0], [0.0, 1.0]],
           "naxis": [1280, 768]}
    aws.s3.put_object(Bucket=aws.bucket, Key="data/skybox/2716747e3c5ccceb.json", Body=json.dumps({"wcs": wcs}).encode())
    ridge = [[69.242820, -61.811291], [69.234411, -61.811291], [69.234411, -61.811750], [69.242820, -61.811749]]
    west = [[69.223415, -61.811292], [69.215006, -61.811291], [69.215006, -61.811750], [69.223415, -61.811750]]
    good = [{"name": "stream_ridge", "poly": ridge, "control": "west"}, {"name": "west", "poly": west}]
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "analyze", "spec": {"render": "2716747e3c5ccceb",
                                                                             "regions": good}})
    assert code == 202 and v["spec"]["regions"][1] == {"name": "west", "poly": west, "control": None,
                                                       "mask_sources": True}
    far = [[10, 10], [10.01, 10], [10.01, 10.01], [10, 10.01]]
    for regions, name in (([{"name": "out", "poly": far}], "out"),
                          ([{"name": f"r{i}", "poly": ridge} for i in range(51)], "r50"),
                          ([{"name": "a", "poly": ridge, "control": "a"}], "a")):
        code, v = call("POST", "/api/jobs", MEMBER, {"kind": "analyze", "spec": {"render": "2716747e3c5ccceb",
                                                                                 "regions": regions}})
        assert code == 400 and v["region"] == name, v
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "analyze", "spec": {"render": "0000000000000000",
                                                                             "regions": good}})
    assert code == 404
    text = RegionError("the region is not inside the render", "west").job_text()
    assert error_region(text + " (job j1)") == "west" and error_region("other failure") is None
    item = {"id": "j1", "kind": "analyze", "status": "error", "error": text + " (job j1)", "spec": "{}",
            "created": 1.0, "finished": 2.0}
    assert jobs.view(item)["error_region"] == "west"
