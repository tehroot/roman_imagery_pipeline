# Cloud design: public viewing, member renders, home workers (option B)

Status: Phase 1 in development (2026-12-09). Nothing is deployed to AWS yet.
The running API on the C240 (port 8770) is not changed by this work.

## Goals

1. **Viewers** (no login) see the sky map, the published HiPS layers and every
   render that a member made before. A viewer never starts compute.
2. **Members** (invited, logged in) start new renders: skybox boxes, batches,
   stitched exports, composites. These can download data from MAST.
3. **Compute stays at home first** (C240 CPU + big-dumb A100s). No inbound
   connection to the home network: the home hosts only open outbound HTTPS.
4. **Phase 3 uses the same design**: cloud GPU workers take jobs from the same
   queue as the home workers.

## Architecture

```
                         +------------------- AWS us-east-1 -------------------+
 viewer  --GET-------->  | CloudFront --/*----------> S3 site/ (app build)      |
                         |            --/data/*-----> S3 data/ (renders, HiPS,  |
                         |                              catalog)  public        |
 member  --login------>  | Cognito (invite only; groups members, admins)        |
 member  --/api/*----->  | CloudFront -> HTTP API (JWT authorizer) -> Lambda    |
                         |                 jobs table (DynamoDB) + queue (SQS)  |
                         +------------------------------^-----------------------+
                                                        | outbound HTTPS only:
                         home: rp cloud-worker (C240)   | SQS long poll, DynamoDB
                           render_box / run_export -----+ updates, S3 uploads
                           GPU daemon on big-dumb (unchanged)
```

| Part | AWS service | Role |
|---|---|---|
| Static site and public data | S3 (private bucket) + CloudFront (origin access control) | App build under `site/` (its own `./data/*.json` too); worker output under `data/catalog/`, `data/skybox/`, `data/hips/`. Only those three paths go to `data/`, so a site deploy (`s3 sync --delete` into `site/`) cannot remove renders |
| Member results that cost egress | S3 `members/` | Large exports; members get presigned URLs (15 min) |
| Login | Cognito user pool | Admin creates users (no self sign-up). Group `members` may submit; `admins` see all jobs and have higher limits |
| API | HTTP API + one Lambda (`roman_pipeline.cloud.api.handler`) | Validates, applies quotas, writes the job, sends the queue message |
| Job state | DynamoDB `jobs` table | One item per job; quota counters; worker heartbeats |
| Queue | SQS standard queue + dead-letter queue | Message = job id only; the job spec is in DynamoDB |
| Home worker | `rp cloud-worker` on the C240 | Takes jobs, runs the existing pipeline code, uploads results |

## Job protocol

Kinds: `skybox`, `batch`, `export`, `composite`. The spec of each kind is the
body that the local API accepts today (`POST /skybox`, `/batch`, `/export`,
`/composite`), so the app code can send the same objects.

```
POST /api/jobs        {"kind": "skybox", "label": "...", "spec": {...}}   -> 202 job view
GET  /api/jobs/{id}   job view (owner or admin)
GET  /api/jobs        the caller's jobs, newest first
POST /api/jobs/{id}/cancel
GET  /api/health      public: worker heartbeats (is home compute online?)
GET  /data/catalog/renders.json   public, static (CloudFront)
```

Job item: `id, kind, owner, owner_name, status, label, spec (JSON), created,
started, finished, worker, stage, detail, heartbeat, result (JSON), error,
cancel, ttl`. Status: `queued -> running -> done | empty | error | cancelled`.

Lifecycle:

1. The API checks the request (`cloud/jobs.py`: types, ranges, sizes; no
   pipeline imports) and the daily quota (atomic counter), writes the item
   (`queued`) and sends `{"id": ...}` to SQS.
2. A worker receives the message and claims the job with a conditional update
   (`queued -> running`, or a `running` job whose heartbeat is older than 10
   min: a dead worker). A message for a finished job is deleted. SQS delivers
   at least once; the claim makes the run happen once.
3. While it runs, a heartbeat thread extends the message visibility (5 min
   steps) and writes `stage`, `detail` and `heartbeat` (at most every 5 s). A
   `cancel` flag set by the API stops the job at the next check.
4. The worker runs the pipeline code that the local API uses (`render_box`,
   `run_export`, `composite_skybox`), with the authoritative validation
   (`BoxRequest.normalised`, `ExportRequest.layers`). A validation error ends the
   job with `error` and its text.
5. Results go to S3 (`data/skybox/<key>.*`, `members/exports/<id>/*`); the
   worker adds each render to `data/catalog/renders.json` (conditional write
   with the ETag, retried, so several workers can update it). Then `done`.
6. After 5 failed receives a message goes to the dead-letter queue.

Results:

| Kind | S3 objects | Who reads them |
|---|---|---|
| skybox, batch tiles, composite | `data/skybox/<key>.png`, `.json`, `_bands.bin` | Everyone (CloudFront); the key is the content hash, so identical requests share one object |
| export | `members/exports/<id>/image.tif`, `.png`, `.fits`, `meta.json` | Members (presigned URLs). Default chosen because an export can be many GB of egress; a later switch can publish small exports |
| catalog | `data/catalog/renders.json` | Everyone: footprints of all public renders |

## Limits (defaults, Lambda environment)

| Limit | Default | Note |
|---|---|---|
| Jobs per member per day | 50 | Admins: 500 |
| MAST download budget per job | 20 GB | `budget_gb` / `fetch`; admins up to 100 |
| Tiles per batch | 400 | As the local API |
| Export size | 65536 px per side, 2.2 Gpx | As the local API |
| Request body | 64 KB | Profile JSON included |

## Security

- No inbound path to the home network. The worker needs outbound HTTPS to
  `sqs.us-east-1.amazonaws.com`, `dynamodb.us-east-1.amazonaws.com` and S3
  us-east-1 (already allowed for MAST downloads). This is a firewall change
  for the user to approve (egress list), recorded in the network changelog.
- Worker credentials: an IAM user with one policy (receive/delete/visibility on
  the queue; get/update/put on the jobs table; put/get on `data/` and
  `members/`). Its access key lives only on the C240, in a file readable only by
  the worker user. Later option: IAM Roles Anywhere (certificates, short-lived
  credentials) instead of a long-lived key.
- The bucket is private; CloudFront reads it through origin access control.
  `members/` is not served by CloudFront.
- Members are created by an admin (Cognito `AllowAdminCreateUserOnly`). The
  JWT authorizer checks the token; the Lambda checks the `members` group.
- A viewer request never reaches the home hosts: viewers read only S3.
- Cost guard: an AWS Budgets alarm (e-mail) on the monthly cost.
- GitHub Actions (stack `roman-sky-cicd`, `infra/cicd.yaml`): OIDC, no stored AWS keys.
  The site role writes only `site/` and invalidates the distribution. The backend role
  only creates change sets; executing them stays with an admin, because a role that
  executes stack changes can create IAM roles and so escalate. Both roles trust one
  repository and one GitHub environment (`aws-production`).
- Account audit: CloudTrail trail `roman-account-trail` (multi-region, log file
  validation) since 2026-12-09.

## Phases

| Phase | Content | State |
|---|---|---|
| 1a | Job format, API Lambda, home worker, SAM template, tests with simulated AWS | In development |
| 1b | Deploy to AWS (user's account, after review of the change set); firewall egress for SQS/DynamoDB; worker as a systemd service on the C240 | Needs the user's go |
| 1c | App: login, member controls, public catalog layer; publish the HiPS layers to `data/hips/` | Sky-map session |
| 2 | Member HiPS tiles through the queue; worker writes tiles to S3 | Later |
| 3 | Cloud GPU workers: container image of the worker + GPU daemon, scale from zero on queue depth (spot), data read from the MAST S3 bucket in us-east-1, caches in S3 or instance NVMe; the job table replaces the SQLite work tables | To design with the user |

## Not in Phase 1

- Export of a cloud batch region (`"batch": <id>` in an export spec). The
  local API supports it; the worker reports a clear error for now.
- Dynamic HiPS tiles for members (Phase 2).
- Per-member storage quotas.
