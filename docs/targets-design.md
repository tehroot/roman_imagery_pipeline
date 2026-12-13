# Target registry: design

Status: DRAFT, revision 5 (2026-12-12). Nothing is built. No session builds anything until the owner gives the go.

Revision 5: owner decision D3 (section 5: SIMBAD primary classes, features, Milky Way scope). Revision 4: owner decision D2 = open data (public read through a snapshot, member write, no private targets); no HEALPix index in T1; a `source` field for later classifier targets. Revision 3: final notes of both reviews (dossier delivery, `?poly=` size, S3 key scope, rights flags, cursor name). Revision 2: the UI review by roman-imagery-pipeline-b9 (items 1–17) and the backend review by the pipeline session (points a–d and others) are in sections 4, 5, 7, 10, 11, 13, 14.

## 1. Goal and limits

A **target** is a sky position or a small sky region that a person thinks is worth a look. The registry keeps, for each target:

- the position, the components, and the name;
- the primary object class and the features that a person assigns, with a confidence and the evidence;
- links to every render, FITS file, export, and analysis that covers the target;
- the archive checks (SIMBAD, NED, VizieR, MAST, and others), with the status of each service;
- an append-only event log: who did what, and when.

Limits:

- The registry records what people and jobs did. It does not decide that an object is new or real. A category is the opinion of a person, with evidence.
- A target name from this registry is an internal designation. It is not an IAU-registered name. Do not use it in a publication without that note.
- The registry does not replace the jobs table. Jobs expire after 90 days (`JOB_TTL_DAYS`). Targets do not expire.

## 2. Owner decisions so far

| # | Decision | Answer | Date |
|---|---|---|---|
| D1 | Where the records live | Cloud, for the local API and the public site both. One store keeps the local and the cloud work together. | 2026-12-12 |
| D2 | Sharing | Open data. Every target is public: anyone can read it through a static snapshot (section 10.6). Only approved members write. No private targets. Other members may add notes and links (section 10.2). Admins can hide a note; hidden is not deleted. Contributors are shown by an automatic anonymous id (`contributor-XXXXXX`), never by an email, a name, or a Cognito id. Licence: CC BY 4.0. Renders were already public (`data/skybox/`); FITS, exports and analysis files stay members-only for download cost. Legal removal: a manual runbook step only, no feature (section 10.1). Confirmed again by the owner in the backend session 2026-12-12. | 2026-12-12 (earlier the same day: option C) |
| D2a | HEALPix index | Not in T1. Targets are few; the server reads all targets and tests the geometry. A HEALPix-partitioned catalog (for example HATS) belongs to the later classifier candidates (section 4.2). | 2026-12-12 |
| D3 | Category vocabulary | A fixed list with academic definitions (section 5): primary object class with its SIMBAD code, up to 3 features (tidal-feature classes, Galaxy Zoo answers, Roman artefacts), confidence as guidance, owner-only changes, codes never renamed or removed, free tags for context only. Extragalactic and Milky Way objects. Feature definitions and sources approved; vocabulary 1.0 live (commit a6dc04d). | 2026-12-12 |
| D4 | Priority against analysis phase 3 | Registry first: T1, T1b, T2 (T3 in parallel), then phase 3 writes its archive checks into the targets (T4, section 8). Archive results go in by hand until then. Where phase 3 runs is decided at T4. | 2026-12-12 |
| D5 | Local identity | `ROMAN_LOCAL_OWNER` in `/etc/roman/api.env`: every local API write acts as the owner's account and contributor id (section 4.3). Accepted risks: anyone with the local `X-RP-Token` acts as the owner; the C240 key can write any target (section 4.4). Later, if another person gets local API access: the local API verifies Cognito tokens instead. Both accepted risks confirmed again by the owner in the backend session 2026-12-12. | 2026-12-12 |
| D6 | Local API when the cloud is not available | Manual changes and reads: 503 with a clear message; no local queue, no stale read cache. Automatic links: one outbox line for each finished product, retried every 10 minutes; no line limit, a 1 GB disk guard; the back-fill command recovers any loss (section 4.4). | 2026-12-12 |

## 3. What exists

| Part | Where | Use for the registry |
|---|---|---|
| Render JSON (`key`, `request`, `wcs`, `cells`, `programs`, `profile`) | local `data/skybox/<key>.json`; cloud results in S3 | Footprint from `wcs` alone; survey, filters, programs |
| `GET /renders` (`_stored_items()`) | local API | Back-fill of links for renders made before the target |
| Cloud catalog `data/catalog/renders.json` | S3 | Back-fill on the cloud side |
| Analysis `result.json` (`ANALYSIS_VERSION`, git sha, params) | local and S3 | Evidence links |
| Jobs table (DynamoDB, `owner-created` GSI, TTL on final jobs) | AWS | Owner model (Cognito `sub`); job ids in events |
| CloudFront `/members/*` with signed URLs (option B, analysis design 2.1) | AWS | Member-only files that a target links to (FITS, analysis files) |
| Site data path `/data/*` (public, S3 behind CloudFront) | AWS | Public snapshot, thumbnails, dossiers (section 10.6) |
| `objects` tables (OpenNGC, BSC, Harris) | local manifest DB | Names of known objects near a target (context only) |

The local API has no owner model today. `renders_list` says so: "No owner filter yet". Section 4.3 handles this.

## 4. Storage

### 4.1 Table

A new DynamoDB table `TargetsTable`. Do not use the jobs table: it has a hash key only, and it has a TTL.

- Billing: on demand (`PAY_PER_REQUEST`), as the jobs table.
- Point-in-time recovery: on. `DeletionPolicy: Retain` and `UpdateReplacePolicy: Retain`.
- Key: partition key `pk` (string), sort key `sk` (string).

| Item | `pk` | `sk` | Content |
|---|---|---|---|
| Target | `t#<id>` | `meta` | name, owner, owner_display, all (constant `"t"`, for the `all-updated` GSI), source (section 4.2), status, close_reason, position, polygon, components, primary (SIMBAD code), features, confidence, lens_grade, tags, notes, created, updated, version |
| Event | `t#<id>` | `ev#<ms>#<rand4>` (API id: `<13-digit ms>-<rand4>`, because `#` cannot go in a URL path) | time, actor, actor_display, type, data (small map), ref, hidden (admin moderation: true, by, reason, time) |
| Link | `t#<id>` | `ln#<kind>#<key>` | kind, key, where (a set: `local`, `cloud`, or both; a render key is a hash of the request, so one render can exist in both places), footprint (section 7.1), filters, programs, region (optional, analysis links), thumb (S3 key of the stored copy, section 7.2), created, auto (true/false), removed |
| Archive check | `t#<id>` | `ck#<service>#<ms>` | service, mirror, query (radius, position), status (`match` / `no_match` / `failed`), rows (max 20), error text |
| Member profile | `u#<owner>` | `profile` | contributor_id (`contributor-` + 6 random base32 characters; assigned at the first write; not derived from the `sub` or the email), licence_accepted (time, licence `CC-BY-4.0`), created |
| Owner counter | `u#<owner>` | `count` | n = the owner's targets (limit 2000) |
| Owner rate | `u#<owner>` | `rate#<YYYYMMDDHHMM>` | n = writes in that minute (limit 60); `expires` (TTL) |

GSIs:

- `owner-updated`: `owner` + `updated` on the `meta` items. Lists the targets of one member.
- `all-updated`: `all` + `updated` on the `meta` items. Lists all targets, newest change first. Projection ALL (the list and `skygeom` need all fields; KEYS_ONLY would need a GetItem for each target). GSI reads are eventually consistent: `?visible=1` can lag a new target by about 1 second; the answer to the create carries the item itself. It serves `?visible=1`, the searches, and the snapshot job. One partition is no problem at this scale (thousands of items, few writes).

The targets table never stores an email address or a person's name. `owner_display` and `actor_display` hold the contributor id from the member profile. A free display name is not offered: an automatic id needs no word filter and shows no personal data.

Write rules:

- TTL: on, on the attribute `expires`. Only the rate items carry it. Targets, events, links and checks never carry it.
- A new target: one `TransactWriteItems` with the meta item, the `created` event, and the counter update (condition n < limit). The rate item is updated in the same transaction (condition n < 60).
- Every write of an event, note, link (automatic links too), check, or hide also sets `meta.updated`, in the same transaction. The publisher finds changes through `meta.updated` only (section 10.6).
- Append-only in code: every event and check `PutItem` has `ConditionExpression attribute_not_exists(sk)`. Links are the exception: they are idempotent puts on a fixed `sk`.

### 4.2 Searches by position, and later classifier targets

T1 has no spatial index (owner decision D2a):

- A search (`?near=`, `?render=`, `?poly=`) and an automatic link read all targets through `all-updated` and test the geometry in plain Python (`cloud/skygeom.py`: point in polygon, polygon overlap, and distance, on the tangent plane at the search centre; standard library only, for the Lambda).
- At a few thousand targets, one read is a few MB. On-demand DynamoDB reads at that size cost a fraction of a cent.
- Review point: when the table passes about 5000 targets, add an index. The positions are in every target, so a back-fill builds the index with no data move.

Later classifier targets (not in this design):

- An automatic classifier can produce millions of candidates once survey operations start (2027-01-01). Candidates do NOT go into `TargetsTable`. They go into a catalog: Parquet files in S3 partitioned by HEALPix cell (for example the HATS format, with LSDB), read with DuckDB or Athena.
- A candidate becomes a target when a person keeps it, or when its score passes a threshold that the owner sets.
- Each target has `source` now: `{"kind": "person"}` or `{"kind": "classifier", "model": ..., "version": ..., "candidate_id": ...}`.
- The candidate catalog gets its own design when the classifier work starts.

### 4.3 Identity (D5)

- Cloud: owner = Cognito `sub`. The jobs table uses the email as `owner_name`; the targets table does not. It uses the contributor id from the member profile (section 4.1).
- Local API: there is no login. Decided (D5): a setting `ROMAN_LOCAL_OWNER` in `/etc/roman/api.env` (root, mode 600, read by systemd; not in the repo) holds the owner's Cognito `sub` and name. Every target write from the local API uses it. Then a target that you make at home shows on the site under your contributor id.
- The local API stays behind its `X-RP-Token`. The local owner value never goes to the public repo.
- `TargetStore` never reads the owner from the environment. The owner is a call argument: the Lambda passes the Cognito `sub`; the local API passes `ROMAN_LOCAL_OWNER`.
- Local admin rights: `ROMAN_LOCAL_ADMIN=1` in `/etc/roman/api.env` (owner choice at T1; one admin account exists).
- Accepted risk (owner confirmed 2026-12-12, D5): anyone with the local `X-RP-Token` writes as the owner. Today only the owner uses the local API.
- Later: if another person gets local API access, the local API verifies Cognito tokens (JWKS from `cognito-idp`: a firewall allow-list change or a cached key set). The data model does not change.

### 4.4 Credentials and failure of the cloud path (D6)

- The local API gets its own IAM key with access to `TargetsTable` only (`GetItem`, `PutItem`, `UpdateItem`, `Query`, `ConditionCheckItem`, on the table and its indexes; IAM has no `TransactWriteItems` action, so a transaction is authorised by its parts), plus `PutObject` only on `arn:aws:s3:::<bucket>/data/catalog/targets/thumbs/*` (section 7.2). No `GetObject`, no `ListBucket`, no `DeleteObject` in S3. No `DeleteItem` on the key. Key rotation as `deploy/cloud-worker/ROTATE-KEY.md`.
- The key goes in `/etc/roman/api.env` (root, mode 600, read by systemd). The C240 cannot fetch it from SSM: `ssm.us-east-1` is not reachable from the LAB. Opening SSM is a firewall change and needs the owner's go.
- The cloud worker (`roman-worker`, its own IAM key) finishes cloud renders and exports. Its key needs `Query` on the `all-updated` GSI, `PutItem` on `ln#` items in `TargetsTable`, and `PutObject` on the thumbnail path.
- Egress: checked 2026-12-12 as `roman-api` on the C240: DynamoDB us-east-1 answers (200), S3 answers (307). The LAB allow-list is host-wide, so the `roman-api` user uses the same path as the worker. The pf table is a snapshot of DNS answers, so the DynamoDB endpoint can drift out of it, as for the worker.
- Accepted risk (owner confirmed 2026-12-12, D5): the C240 key can write the target of any owner. `dynamodb:LeadingKeys` cannot limit by owner, because `pk` is the target id. The local API is therefore a trusted client at owner level. With open data, the risk is to integrity, not to secrecy.
- `TargetStore` lives in `cloud/` and imports only boto3 and the standard library (the Lambda rule). Credentials come from the default boto3 chain: the role in the Lambda, the key in the environment on the C240. The local routes are plain `def` (thread pool), not `async`, because boto3 blocks.
- Decided (D6) when DynamoDB does not answer:
  - A person's change (new target, category, note): the local API refuses it with 503 and a clear message. Nothing is lost silently.
  - An automatic link from a new local render or analysis: the local API cannot read the targets during the outage, so it cannot compute the links. It writes the finished product to a local outbox file, `/var/lib/roman-api/outbox.jsonl` (in `ReadWritePaths`; not `/tank/roman`): one JSON line for each render, export or analysis (kind, key, `analysis_id`, footprint), about 1 KB. A retry runs every 10 minutes. It reads the targets, computes the links, uploads the thumbnails from the local files, then writes the links. Link writes are idempotent (`PutItem` on a fixed `sk`), so a second write does no harm.
  - No line limit on the outbox. Only a disk guard: above 1 GB (about one million products) the local API stops appending and logs an error. The back-fill command (section 7) recomputes every automatic link from the renders and analyses, so an outbox loss loses no link.
  - If the local file is gone at retry, the link is written with no thumbnail (`thumb_url` null).

### 4.5 Large content

- An item is 400 KB maximum. Notes: 8 KB maximum. Archive check rows: 20 for each check.
- Thumbnails, the snapshot, and dossier files go to S3 under `data/catalog/targets/` and are public (section 10.6). The local API serves its own copies.
- Member-only files that a target links to (FITS, analysis files) stay under `/members/*` with signed URLs. Reason: download volume costs money. Their metadata and numbers are public in the target.
- Path: `data/catalog/targets/` at the bucket root. The existing CloudFront behavior `/data/catalog/*` already serves it (Compress on; Managed-CachingOptimized, which follows the object `Cache-Control`; SandboxHeadersFunction). No new CloudFront behavior (the plan is at 9 of 10). The sky map release syncs into `site/` only, so it cannot remove these files.
- Rejected: a new behavior `/data/catalog/targets/*` (it uses the last free behavior slot), and `site/data/catalog/targets/` (the sky map release `sync --delete` removes the CSV, VOTable, HTML and PNG files there).

## 5. Categories (D3, owner decisions 2026-12-12)

Rules:

- A fixed list with academic definitions, so that automatic tools and existing databases (SIMBAD, NED, Galaxy Zoo labels) match without a translation step.
- Two axes. **Primary** = one object class, with its SIMBAD object-type code. **Features** = up to 3 secondary labels for what the object shows. SIMBAD classifies objects, not features, so a tidal stream is a feature of an object, not an object class.
- Scope: extragalactic AND Milky Way objects. The Roman surveys include the Galactic Plane Survey.
- The list lives in the repo as `src/roman_pipeline/cloud/targets_vocab.json` (the Lambda package holds only `cloud/`) with a version number. `"approved": false` keeps it off the site (the vocab route returns 503 `vocab_pending`) until the owner approves the definitions. Only the owner changes it, through a reviewed code change. A code is never renamed or removed, only marked `deprecated`, so classifier training sets stay valid.
- The API serves the list (`GET /targets/vocab`, section 10). The site deploys apart from the API, so the UI reads the list from the API and does not bundle a copy.
- Free tags (max 10, 32 characters each) give context only, for example `behind-A3266`. Tags are never used for classification.
- Each entry has a `group` for the map colours: `extragalactic`, `galactic`, or `artefact`.

### 5.1 Primary: object class (SIMBAD codes)

The codes below were checked on 2026-12-12 against the SIMBAD `otypedef` table (TAP, Harvard mirror; 226 types). Candidate forms (`LS?`, `Gl?`, ...) are not separate entries: the confidence level gives that (section 5.3).

| Group | SIMBAD code | Meaning |
|---|---|---|
| extragalactic | `G` | Galaxy (when a feature is the point of interest) |
| extragalactic | `IG` | Interacting galaxies |
| extragalactic | `PaG` | Pair of galaxies (no visible interaction) |
| extragalactic | `GrG` | Group of galaxies |
| extragalactic | `CGG` | Compact group of galaxies |
| extragalactic | `ClG` | Cluster of galaxies |
| extragalactic | `PCG` | Proto-cluster of galaxies |
| extragalactic | `BiC` | Brightest galaxy in a cluster |
| extragalactic | `LSB` | Low-surface-brightness galaxy |
| extragalactic | `bCG` | Blue compact galaxy |
| extragalactic | `gLS` | Gravitational lens system (lens + images) |
| extragalactic | `LeG` | Gravitationally lensed image of a galaxy |
| extragalactic | `LeQ` | Gravitationally lensed image of a quasar |
| galactic | `*` | Star |
| galactic | `**` | Double or multiple star |
| galactic | `BD*` | Brown dwarf |
| galactic | `Y*O` | Young stellar object |
| galactic | `HH` | Herbig-Haro object |
| galactic | `Cl*` | Cluster of stars |
| galactic | `GlC` | Globular cluster |
| galactic | `OpC` | Open cluster |
| galactic | `As*` | Association of stars |
| galactic | `St*` | Stellar stream |
| galactic | `PN` | Planetary nebula |
| galactic | `HII` | HII region |
| galactic | `SFR` | Star-forming region |
| galactic | `SNR` | Supernova remnant |
| galactic | `Cld` | Cloud (interstellar; for example Galactic cirrus). SIMBAD has no cirrus type; `Cld` is the nearest (added at vocabulary 1.0; owner confirmed 2026-12-12). |
| galactic | `DNe` | Dark cloud (nebula) |
| galactic | `RNe` | Reflection nebula |
| galactic | `GNe` | Nebula |
| galactic | `bub` | Bubble |
| artefact | `err` | Not an object (error, artefact) |

An object class that SIMBAD has but this table does not: the owner adds it with a list change. The codes stay the SIMBAD codes.

### 5.2 Features (up to 3 for each target)

Status: approved by the owner 2026-12-12 (in the backend session); live as vocabulary 1.0 (commit a6dc04d), built from these tables. In the file, `cirrus` has family `contaminant` and group `galactic`. A feature's group is for display only: the store checks only `only_with_primary`, so `cirrus` can go on any target. Citations checked on 2026-12-12 against Crossref, arXiv and the article text. The bibcodes are confirmed in the SIMBAD reference table, except the two DOI-only items. The vocabulary file stores the definition and the source of each code.

Tidal and low-surface-brightness features (extragalactic):

| Code | Definition | Source |
|---|---|---|
| `tail` | An elongated stellar feature whose material comes from the galaxy that it is attached to. A tidal encounter pulls it out. | Sola et al. 2022, A&A 662, A124 (2022A&A...662A.124S), §3.2; Toomre & Toomre 1972, ApJ 178, 623 (1972ApJ...178..623T) |
| `stream` | A thin elongated stellar feature whose material does not come from the host galaxy: the debris of a disrupted smaller companion. | Sola et al. 2022, §3.2; Bílek et al. 2020, MNRAS 498, 2138 (2020MNRAS.498.2138B), §3 |
| `shell` | An arc centred on the galaxy core with a sharp outer edge, often in a concentric set. | Bílek et al. 2020, §3; Sola et al. 2022, §3.2; Malin & Carter 1983, ApJ 274, 534 (1983ApJ...274..534M) |
| `fan` | A diffuse fan-shaped spread of light from a galaxy, wider than a tail. | Atkinson, Abraham & Ferguson 2013, ApJ 765, 28 (2013ApJ...765...28A), §2.3 ("diffuse fans") |
| `bridge` | A link of stars or gas between two galaxies, made by the tidal pull on the near side. | Toomre & Toomre 1972 |
| `cirrus` | Galactic dust cirrus in the field: diffuse, filamentary light from Milky Way dust. It can look like a tidal feature. | Bílek et al. 2020, §3; Sola et al. 2022, §3.2 |

Galaxy Zoo answers. Source: the Galaxy Zoo DECaLS GZD-5 decision tree, Walmsley et al. 2022, MNRAS 509, 3966 (2022MNRAS.509.3966W), Fig. 4, the tree that Zoobot (Walmsley et al. 2023, JOSS 8, 5312, doi:10.21105/joss.05312) uses. Also Galaxy Zoo 2, Willett et al. 2013, MNRAS 435, 2835 (2013MNRAS.435.2835W), Table 2, task T08.

| Code | Definition | GZD-5 answer |
|---|---|---|
| `ring` | A ring of stars or star formation around the galaxy centre | Rare features: Ring |
| `lens_arc` | An arc or ring around a foreground galaxy: a possible lensed background source. Lens grades A/B/C apply (section 5.3). | Rare features: Lens or arc |
| `irregular` | No regular shape: no clear disc or bulge | Rare features: Irregular |
| `dust_lane` | A dark band of dust across the galaxy | Rare features: Dust lane |
| `overlapping` | Two or more objects overlap in projection. A physical link is not shown. | Rare features: Overlapping |
| `major_disturbance` | A clearly disturbed shape | Merging or disturbed: Major Disturbance |
| `minor_disturbance` | A slightly disturbed shape | Merging or disturbed: Minor Disturbance |

Mapping rules: the GZD-5 answer "Merging" maps to the primary class `IG` (no feature). "Something Else" maps to a free tag. "None" and "Nothing Unusual" map to no feature.

Milky Way features:

| Code | Definition | Source |
|---|---|---|
| `jet` | A collimated outflow from a young star, often with Herbig-Haro knots | Reipurth & Bally 2001, ARA&A 39, 403 (2001ARA&A..39..403R), §2 |
| `bow_shock` | A curved shock front at the head of an outflow | Reipurth & Bally 2001, §2 |

Artefact features (only with primary `err`):

| Code | Definition | Source |
|---|---|---|
| `art_persistence` | An after-image of an earlier bright source in an H4RG detector | Roman Documentation (RDox), "Non-Ideal Detector Effects", section "Persistence and Burn-In"; Mosby et al. 2020, JATIS 6, 046001 (doi:10.1117/1.JATIS.6.4.046001), §2.7.1; romancal flag `PERSISTENCE` |
| `art_bright_star` | Diffraction spikes (12 for Roman), filter ghost reflections, or the extended scattering tail of a bright star | Dalal et al., arXiv:2609.28821 (preprint, not refereed), §6.1–6.2; NASA GSFC Roman "PSF tails" page; Sola et al. 2022 ("Ghost reflections", ground-based layers) |
| `art_trail` | A streak of a moving object: an asteroid in Roman data, a satellite in ground-based layers | Masiero, arXiv:2509.20469 (preprint); Sola et al. 2022 ("Satellite Trail") |
| `art_seam` | A mosaic seam, a skycell edge, or a survey tile edge | RDox, "Skymap Tessellation" (skycells 4.6′ per side; the page gives the overlap as 5″ and as about 10″) |
| `art_detector` | Dead, hot, warm, low-QE, telegraph or other bad pixels, or a gap between detectors | `roman_datamodels` `dqflags.py`: `DEAD`, `HOT`, `WARM`, `LOW_QE`, `TELEGRAPH`, `OTHER_BAD_PIXEL`; Sola et al. 2022 ("Instrument", CCD gap) |
| `art_other` | Another artefact. The note must say what it is. | None: a catch-all, the only code without a source |

Changes from the D3 draft: `plume` became `fan` (MATLAS has no plume class; Sola et al. 2022 uses plume only as a sub-label of a tail); `cirrus` and `overlapping` are new; the Milky Way features are `jet` and `bow_shock`.

### 5.3 Confidence

| Level | Guidance | SIMBAD form |
|---|---|---|
| `candidate` | Seen in imagery only. | candidate code (`?`) where SIMBAD has one |
| `probable` | A measurement supports it, for example a region excess above 5σ that also stays above 5× its `background_systematic`, or two photo-z values that agree. | candidate code |
| `confirmed` | A spectrum or a refereed publication supports it. | plain code |

The rules are guidance. The form shows them. The system does not enforce them.

A `gLS`, `LeG` or `LeQ` target can also carry the lens grade `A`, `B` or `C` (definite, probable, possible), as lens searches use.

### 5.4 Classifier scores

A target has one primary class and its features from a person. A classifier score is a separate field (`auto_scores`: model name, model version, labels, scores, time). A score never changes the labels from a person.

Artefacts stay in the registry. They give a list of known false positives for the classifier tests.

### 5.5 Test target 15.1 with this list

Primary `IG`; features `bridge`, `tail` (or `stream`, after the source check of the definitions); confidence `probable`.

## 6. Status

`new` → `in_analysis` → `documented` → `closed`.

- `closed` needs a reason: `known_object`, `artefact`, `not_of_interest`, `published`, `duplicate` (with the id of the other target).
- A closed target can open again. The log records both changes.

## 7. Links

| Kind | Key | Source of the footprint |
|---|---|---|
| `render` | render key | render JSON `wcs` (`crval`, `cdelt`, `pc`, `naxis`, `corners_display_order`) |
| `fits` | render key | the same as the render |
| `composite` | composite key | the `wcs` that the composite copies from its base render |
| `analysis` | `analysis_id` = `<render key>/<params hash>` | the render that it analysed; also `ANALYSIS_VERSION`, git sha, and an optional `region` name. The params hash is the same locally and in the cloud, and it includes the regions. |
| `export` | export key | `products/exports/<key>/meta.json` `wcs` |
| `job` | job id | the job spec (cloud only). A cloud analysis gets an `analysis` link and a separate `job` link. |

Checked 2026-12-12 on the C240: 516 renders, 3 composites and 10 exports all have a `wcs` with the 4 corners. `GET /renders` items carry `_wcs_part` (`crval`, `cdelt`, `naxis`, `corners_display_order`), so the back-fill can use the list directly. The cloud catalog entries also carry `wcs`.

- Automatic link: when a render, an export, or an analysis finishes, the producer (the local API for local work; the cloud worker for cloud renders and exports) reads all targets (`all-updated`), tests them against the footprint, and writes a link for each target that the footprint contains. The link has `auto = true`.
- All targets are public, so an automatic link goes to every target that the footprint contains. An anonymous public render also makes links.
- Manual link: a person adds a link from a target panel or from an analysis result. The link has `auto = false`.
- Back-fill: a command `roman-pipeline targets backfill` reads `GET /renders` (local), the local analysis results, and the cloud catalog. It writes the links for renders and analyses made before the target, or not linked during a cloud outage (section 4.4). It runs again safely (idempotent).

### 7.1 Footprint fields

Each link stores the footprint of its image, from the `wcs` alone:

| Field | Unit | Content |
|---|---|---|
| `ra`, `dec` | degree, ICRS | Image centre |
| `width`, `height` | arcmin | Image size |
| `pa` | degree | Position angle of the image +y axis, east of north |
| `corners` | degree, ICRS | 4 × [ra, dec], in the order bottom-left, bottom-right, top-right, top-left (FITS pixel order) |

The "Go to" action in the UI uses `ra`, `dec`, `width`, `height`, `pa`. The geometry tests and the map outline use `corners`.

### 7.2 Analysis id and thumbnails

- Analysis id: `result.json` gets a new field `analysis_id` = `<render key>/<params hash>`, local and cloud. The params hash is the hash that the analysis cache uses today, so a cached result keeps its id. An analysis result without this field (made before the change) gets the id from its cache path during back-fill.
- An analysis link can name one region (`region`). The panel and the dossier then show that region's numbers.
- Thumbnail copy for EVERY link. A cloud render is public at `data/skybox/<key>.png`, but the lifecycle rule `public-renders-30-days` deletes anonymous public renders (tag `class=public`) after 30 days. A copy of a few kB keeps the link independent of the render's life.
- The producer copies a small PNG (max 512 px on the long side) to S3 at `data/catalog/targets/thumbs/<kind>-<key>.png` (public; one copy for each image, shared by all targets that link to it). The link stores that S3 key.
  - A local-only render with no cloud copy: the local API uploads the thumbnail to the public path (owner decision 2026-12-12: yes). This is the first public form of that render; the full render stays on the C240. If the upload fails, the outbox (section 4.4) retries it.
  - The full render stays where it is. If the full render is gone, the link shows `gone` for the full file and keeps the thumbnail.

## 8. Archive checks

- Analysis phase 3 (catalog context) writes each service result as a `ck#` item.
- `failed` is never shown as `no_match`. The check records the mirror that answered (for example SIMBAD at the Harvard mirror when CDS is down).
- A check has a date. The dossier shows the date. An old `no_match` can become a match later.
- Manual checks are allowed: a person records a service, a radius, and a result, with `manual = true`.

## 9. Event log

- Event types: `created`, `edited` (field names and old/new values), `classification`, `status`, `note`, `linked`, `unlinked`, `analysis`, `check`, `export`, `note_hidden`.
- The code only appends events. No API route removes an event. The one change: an admin can set `hidden: {reason, at, by}` on a note event (moderation). The text stays in the table. The snapshot and the API for members leave the text out and show "note hidden by a moderator". The API gives the text to admins only. A `note_hidden` event records who, when, and why.
- `unlinked` is an event. The link item stays, with `removed = true`.
- Point-in-time recovery (35 days) gives a second copy against a code error.

## 10. API

The same routes on the local API and on the cloud API. One Python class, `TargetStore`, serves both (as `cloud/aws.py` serves the jobs for the Lambda and the worker).

On the site, the member routes use the existing CloudFront path `/api/targets*` under `/api/*`. Public reading uses the snapshot under `/data/catalog/targets/` (section 10.6), not the API. That path uses the existing `/data/catalog/*` behavior (section 4.5). No new CloudFront path: `/api/*` already allows `PATCH` and `DELETE`. Each route needs an `HttpApi` event in the template. The WAF rule `rp-api-rate` (300 requests in 5 minutes for each IP address) applies in addition to the limits of section 10.4. The VOTable export in the Lambda writes the XML by hand, because astropy is not in the Lambda.

### 10.1 Routes

| Route | Function |
|---|---|
| `GET /targets/vocab` | Vocabulary version, primary classes (SIMBAD code, name, group), features (code, name, definition, source), confidence levels with their rules, statuses, close reasons, and the limits of section 10.4 |
| `GET /targets/me` / `PUT /targets/me` | GET returns `{"contributor_id": str \| null, "licence": "CC-BY-4.0" \| null, "accepted_at": time \| null}`. PUT body `{"licence": "CC-BY-4.0"}` accepts the licence once and assigns the contributor id. |
| `POST /targets` | Make a target: position or polygon (section 10.3), components, name, primary class, features, notes. Returns the full meta item with `version`, `mine`, `can_edit`. |
| `GET /targets?visible=1` | Compact list of all targets (live, for members). The public map layer uses the snapshot. |
| `GET /targets?mine=1` | The caller's targets, newest change first |
| `GET /targets?near=ra,dec,radius` | Targets near a position (radius max 1°) |
| `GET /targets?render=<key>` | Targets inside a render footprint. 404 for an unknown render. The cloud API reads `data/skybox/<key>.json` from S3, so it does not know local-only renders: for those, the UI asks the local API, or sends `?poly=`. |
| `GET /targets?poly=ra1,dec1,ra2,dec2,...` | Targets inside a footprint that the caller gives (ICRS degrees, 3–64 vertices). For a render that the API does not have locally, for example a shared render from S3. The polygon must fit in a circle of 1° radius, as `?near=`; a larger polygon gets 400. |
| `GET /targets/{id}` | Meta item, links (with thumbnail URLs, section 10.5), checks, and the newest 100 events |
| `GET /targets/{id}/events?cursor=<cursor>` | Older events, newest first |
| `PATCH /targets/{id}` | Change primary class, features, confidence, status, tags, notes, name, position, polygon. The body has the `version` that the caller read. Returns the new meta item and the new events. |
| `POST /targets/{id}/notes` | Add a note event (any member, section 10.2) |
| `POST /targets/{id}/notes/{event}/hide` | Admin only: hide a note, with a reason |
| `POST /targets/{id}/links` | Add a manual link (kind, key, optional `region`) |
| `DELETE /targets/{id}/links/{kind}/{key}` | Mark a link removed (event `unlinked`). The link item stays. |
| `POST /targets/{id}/checks` | Add a manual archive check |
| `GET /targets/{id}/dossier.json` | The dossier data (section 11) |
| `GET /targets/{id}/dossier.html` | The dossier page, as a download (section 11) |
| `GET /targets/export?format=csv\|votable` | All targets as a table (the snapshot job also writes this file publicly) |

There is no route that deletes a target. The UI shows "Close" with a reason, and no "Delete". Legal removal (owner decision 2026-12-12): no route, no UI, no code. If personal data or other unlawful content ever gets into a note, an admin removes it by hand with a runbook step:
  1. Remove the text from the table item.
  2. Let the publisher rewrite `t/<id>.json`, then delete the noncurrent S3 versions of that file explicitly (`s3api delete-object --version-id`). The bucket keeps old versions for 7 days (`old-versions-7-days`).
  3. Invalidate `t/<id>.json` in CloudFront, so that the removal takes effect at once.
  4. DynamoDB point-in-time recovery keeps the old item for 35 days. It cannot be removed before expiry.
  Public text says "records are kept permanently, except where the law requires removal".

### 10.2 Who can do what (D2)

| Action | Anyone (public) | Owner | Other member | Admin |
|---|---|---|---|---|
| Read (snapshot) | yes | yes | yes | yes |
| Read live (API) | no | yes | yes | yes |
| Make a target | no | yes | yes | yes |
| Change meta (primary class, features, confidence, status, tags, name, position) | no | yes | no | close only (moderation, for example spam) |
| Add a note | no | yes | yes | yes |
| Hide a note | no | no | no | yes |
| Add or remove a manual link | no | yes | add: yes; remove: own links only | no |
| Add a manual archive check | no | yes | yes | yes |

Every response gives the caller's rights as flags, so the UI shows only the buttons that work:

| Flag | On | True when |
|---|---|---|
| `mine` | target item | the caller is the owner |
| `can_edit` | target item | the caller may change meta (owner only) |
| `can_note` | target item | the caller may add a note (all members) |
| `can_link` | target item | the caller may add a link (all members; not admin) |
| `can_hide` | target item | the caller may hide a note (admin) |
| `can_close` | target item | the caller may close the target (owner, admin) |
| `can_remove` | link item | the caller may remove this link (owner: all links; other member: own manual links only) |

The local API computes the flags from `ROMAN_LOCAL_OWNER`. The UI does not need to know the owner `sub`.

### 10.3 Positions and polygons

All target positions and polygons are in ICRS degrees. They are not in render pixels, as analysis regions are.

Server checks (the UI uses the same checks, as for `cloud/regions.py`):

| Check | Rule |
|---|---|
| Vertices | 3 to 64, each `[ra, dec]` with 0 ≤ ra < 360 and −90 ≤ dec ≤ 90 |
| Projection | The server projects the polygon onto the tangent plane at the vertex mean (unit-vector mean). All later checks use that plane. This handles RA = 0/360 and the poles. |
| Size | Largest vertex distance from the centre ≤ 0.5°. Area ≥ 1 arcsec². |
| Shape | Simple polygon (no self-crossing), in the tangent plane |
| Order | Either direction. The server stores counter-clockwise on the sky (east of north). |
| Point target | `position` only; searches and automatic links treat it as a circle of 5″ radius |

A failed check returns 400 with `{"error": "<text>", "field": "<field name>"}`. For a polygon, `field` is `polygon`. The text names the rule.

### 10.4 Limits

Defaults. The backend session can change them. `GET /targets/vocab` returns the values in use.

| Limit | Value |
|---|---|
| Targets for each member | 2000 |
| Events for each target | 5000 |
| Writes for each member each minute | 60 |
| Search radius (`near`) | 1° |
| Tags | 10, 32 characters each |
| Notes | 8 KB |
| Polygon vertices | 64 |
| Page size | default 200, max 1000 |

### 10.5 Responses

- Lists (`visible`, `mine`, `near`, `render`, `poly`): compact items with id, designation, name, position, polygon, primary, features, confidence, status, updated, `mine`, `can_edit`. A 64-vertex polygon is about 1.5 KB, so 1000 items stay well below the Lambda answer limit of 6 MB.
- Paging: the answer has `next`, an opaque cursor string, or `null` at the end. The caller sends it back as `cursor=`. The same name applies to all lists and to `events`.
- `POST` returns the full meta item with `version`.
- `PATCH` returns the new meta item with `version` and the new events.
- A stale `version` returns 409 with the current meta item. The UI can show "changed elsewhere" with the current values.
- Links in `GET /targets/{id}` carry `thumb_url` and `full_url`:
  - local API: a path that the local API serves, for example `/files/<key>.png`;
  - site: the public `/data/catalog/targets/thumbs/...` path for thumbnails; a signed `/members/...` URL (valid 60 minutes; the UI asks again after 50 minutes) for a member-only full file;
  - `null` when the file is gone, or when the file exists only on the C240 and the caller is on the site.
- Errors: 400 `{"error","field"}` for a bad input; 403 for a change that the caller may not make; 403 `{"error", "code": "licence_required"}` for a write before the licence is accepted (the UI then opens the licence dialog, not an error); 404 for no target or an unknown render; 409 for a stale `version`; 429 for the rate limit; 503 when the store does not answer (local API).

### 10.6 Public snapshot

Public reading never touches DynamoDB. A traffic peak then costs almost nothing, and nobody outside can write.

- A publisher Lambda runs every 5 minutes (SAM `Schedule`, the same pattern as `MonitorFunction`). It queries `all-updated` for targets changed since its watermark.
- Watermark: stored in the table (`pk` `sys#publisher`). `updated` comes from the writer's clock (Lambda or C240), and a transaction can commit after the query with an older `updated`. So each run reads again an overlap of 10 minutes before the watermark, and rewrites the files idempotently.
- For each changed target, it writes `data/catalog/targets/t/<id>.json`: the meta item, the links (with public thumbnail paths), the checks, and the events.
- Same shape as the API, so the UI uses one parser: `index.json` items = `GET /targets?visible=1` items; `t/<id>.json` = `GET /targets/{id}`. All rights flags are false. `index.json` is one file, with no paging.
- Left out of the snapshot: `job` links, the local paths of `where: local` links (only the render key and the public thumbnail stay), and the text of hidden notes. The text is removed from the public files, not only flagged.
- `t/<id>.json`, `index.json`, `targets.csv`, `targets.vot` have `Cache-Control: public, max-age=60`. Thumbnails have `max-age=86400` (a fixed key for each image). Without `Cache-Control`, the `/data/catalog/*` behavior (Managed-CachingOptimized) keeps a file up to 24 hours.
- Content-Type on each object: `application/json` (`.json`), `text/csv` (`.csv`), `application/x-votable+xml` (`.vot`), `image/png` (thumbnails).
- Limit: CloudFront compresses only files of 1 KB to 10 MB. At about 1.5 KB for each item, `index.json` passes 10 MB at about 6700 targets and then goes out without compression. Review point, as for the 5000-target index in section 4.2: split `index.json` (for example by sky region) before that size. The `/data/catalog/*` behavior compresses JSON (Compress on), so a `index.json` of several MB goes out as gzip.
- If anything changed, it rebuilds `data/catalog/targets/index.json` (the compact list for the map layer), `data/catalog/targets/targets.csv`, and `data/catalog/targets/targets.vot`.
- The public view is at most about 6 minutes old (5-minute schedule + 60-second cache). Members see live data through the API.
- The snapshot shows the contributor ids only. It never contains an email address, a name, or a Cognito id.
- Every public page and file says: the status of the target (for example `candidate`); "not peer reviewed"; and that the designation is internal, not an IAU name.
- Each file carries the licence: CC BY 4.0, with the attribution "<site name> target registry, contributors <ids>".

## 11. Dossier

The target panel in the sky map draws from `GET /targets/{id}` (members) or `t/<id>.json` (signed-out visitors). It does not use the dossier routes.

Only members can make a dossier. Signed-out visitors download `t/<id>.json`, `targets.csv` and `targets.vot`.

`dossier.json` and `dossier.html` are downloads only. Content:

- designation, positions (sexagesimal and decimal ICRS), components, separation, position angle;
- primary class (with SIMBAD code), features, confidence, status, tags, notes;
- links: thumbnails of the linked renders, the analysis numbers (sky, RMS, depth, region excesses with errors and systematics);
- archive checks: service, mirror, date, result;
- external links: Legacy Survey viewer, IRSA Finder Chart;
- the event log.

The HTML file must work when saved and opened later:

- Thumbnails are in the file as `data:` URLs. Signed URLs stop after 1 hour, so the file does not use them.
- The file has a meta CSP: `default-src 'none'; img-src data:; style-src 'unsafe-inline'`.
- No script. External links are plain links.
- Total size max 10 MB. Above that, the dossier uses smaller thumbnails and says so in the file.

Delivery:

- Site: the route makes the file and writes it to S3 at `data/catalog/targets/dossier/<id>.html` (and `.json`), with the object metadata `ContentDisposition: attachment; filename=<designation>.html`. The route returns `{"url": "/data/catalog/targets/dossier/<id>.html"}`. The browser saves the file to disk. The file then opens from the disk with its own meta CSP.
- Reason for the attachment: a page opened in the browser from a site route gets that route's CSP headers, and a meta CSP can only add limits. A saved file is free of the route's headers. Do NOT change the `/members/*` headers (`default-src 'none'; sandbox`): that route serves member FITS and analysis files, and the sandbox stays.
- The S3 path also avoids the Lambda answer limit of 6 MB.
- Local API: the route answers with the file directly, with `Content-Disposition: attachment`.

## 12. Designation

- Format: `RJS JHHMMSS.ss±DDMMSS.s`, from the target position (or the polygon centroid), truncated, not rounded, as the IAU convention.
- Prefix `RJS` (owner decision 2026-12-12). Checked 2026-12-12: the CDS Dictionary of Nomenclature (last update 2026-10-21) has no entry for `RJS`, and SIMBAD has no identifier that starts with `RJS`. The prefix is internal and not registered with the IAU (section 1). Register it through the CDS Dictionary before any publication uses the names.
- The id (`pk`) is separate from the designation: `t#` + 12 random base32 characters. The designation can change if the position changes. The id does not change.


## 13. Sky map UI (owner: roman-imagery-pipeline-b9)

- A "Targets" layer from `GET /targets?visible=1`. Marker colour by group (extragalactic / galactic / artefact) and by status. The primary class and the features show in the label and in the filter. Filters: primary class, feature, group, status, owner (mine / all). Signed-out visitors get the layer from the snapshot (`/data/catalog/targets/index.json`); members get it from the API.
- "Mark target" in the render view: a click gives a point; a drag gives a polygon in ICRS degrees. The form asks for a primary class, features, and a note. The UI runs the checks of section 10.3 before it sends. After a create, the UI adds the item from the create answer to its own list: GSI reads are eventually consistent, so `?visible=1` and `?render=` show a new target usually within about 1 second, not at once.
- In the analysis result: "Attach to target" (a list from `?render=<key>`, plus "new target"). An optional region name goes with the link.
- A target panel: the content of `GET /targets/{id}` and the timeline. Meta controls show only when `can_edit` is true. "Add note" shows for all members. "Hide note" shows for admins. Before the first write, the UI asks the member to accept the CC BY 4.0 licence once, and shows the contributor id that the member gets. "Close" with a reason; no "Delete".
- "Download dossier" (HTML or JSON).
- The UI rules in the `llm-ui-smells` skill apply.

## 14. Phases

| Phase | Content | Depends on |
|---|---|---|
| T1 | Template: `TargetsTable` (PITR, Retain, GSIs `owner-updated` and `all-updated`, TTL on `expires`), routes, Lambda policy. `cloud/skygeom.py`. `TargetStore`, member profiles, the routes of section 10 except dossier and export, manual links, events, note hiding; local and cloud | D5, D6; IAM key for the local API |
| T1b | Publisher Lambda, schedule, IAM, and the public snapshot under `data/catalog/targets/` (section 10.6). No CloudFront change. | T1 |
| T2 | Automatic links from renders, exports, analyses; `analysis_id` in `result.json`; thumbnail copies; back-fill; the sky map layer and panel | T1; worker IAM key update |
| T3 | Dossier JSON and HTML; CSV and VOTable export | T1 |
| T4 | Analysis phase 3 writes archive checks | T1; phase 3 go |

Status 2026-12-12: T1 live (backend commit 0c34bf0; vocabulary 1.0, commit a6dc04d). Sky map member UI live (skymap-v0.11.0, commit 7668fd8): Targets tab, markers, target panel, "Attach to target". T1b done (commit b945ee4: public snapshot every 5 minutes). T2 done (commit 6d48b67: automatic links, thumbnails, outbox, back-fill). T3 in work in the backend session.

## 15. Test cases

### 15.1 The interacting pair behind Abell 3266 (first target)

| Field | Value |
|---|---|
| Designation | `RJS J043655.12-614848.0` (midpoint) |
| Position (midpoint, ICRS) | 69.229706, −61.813353 |
| Components | north 69.230295, −61.811695 (04ʰ36ᵐ55.27ˢ −61°48′42.1″); south 69.229116, −61.815010 (04ʰ36ᵐ54.99ˢ −61°48′54.0″) = MRSS 118-040981 (0.48″) |
| Separation, PA | 12.1″, 189.5° (north to south) |
| Classification, confidence | primary `IG`, features `bridge` + `tail`, `probable` (morphology; bridge about 30σ; stream ridge − control 4.8σ, `background_systematic` 5.9e-4) |
| Tags | `behind-A3266` |
| Photo-z | LS DR10 0.31 / 0.33; DR8 (VII/292) 0.212 ± 0.015 / 0.265 ± 0.051 |
| Status | `documented` |
| Links | renders `2716747e3c5ccceb`, `96dd376d58ff0bc0` (local); their FITS; the phase 1 and phase 2 analyses |
| Archive checks | SIMBAD (Harvard mirror; CDS down): no classification; NED: no classification; VizieR (CfA mirror): photometric catalogs only; MAST: no HST, no JWST; spectrum: none found. ADS: not checked. |
| Notes | LEDA 127174 (z 0.0571, edge-on) about 37″ NW is a foreground cluster member. Owner decision 2026-12-12: no spectrum request. |

Checks:

- `GET /targets?render=2716747e3c5ccceb` returns this target.
- `GET /targets?near=69.2297,-61.8134,0.01` returns this target.
- A new render that contains the midpoint gets an automatic link.
- A render 1° away gets no link.

### 15.2 Other checks

- An artefact target (for example a seam): primary `err`, feature `art_seam`, status `closed`, reason `artefact`.
- A polygon target that crosses RA = 0 h, and a target within 1° of a pole: `?near=` and `?poly=` must find both.
- A stale `PATCH` gets 409. The event log has no event from the stale write.
- The local API with DynamoDB blocked: a manual change gets 503; an automatic link goes to the outbox and arrives after the block ends.
- A member cannot change the meta of another member's target (403), but can add a note and a link.
- An admin hides a note. The snapshot and the API show "hidden"; the table still has the text; a `note_hidden` event exists.
- No public file (snapshot, dossier, CSV, VOTable) contains an email address or a Cognito id.
- A target change shows in `/data/catalog/targets/t/<id>.json` within 6 minutes.
- `cloud/skygeom.py` agrees with astropy (`SkyCoord.separation`, and point-in-polygon on the same tangent plane) for 10 000 random cases, including RA = 0/360 and both poles.
- The 2001st target of a member gets 429. The 61st write in one minute gets 429.
- A render that exists locally and in the cloud has one link with `where` = {local, cloud}.

## 16. Ownership

- Backend (table, IAM, `TargetStore`, routes, automatic links, back-fill, dossier, publisher Lambda): the "Roman WFI imagery pipeline" session.
- UI (layer, panel, forms): roman-imagery-pipeline-b9.
- Deploy steps and commits need the owner's confirmation in each session.

## 17. Review status

| Review | By | Date | Result |
|---|---|---|---|
| UI (sections 10, 11, 13) | roman-imagery-pipeline-b9 | 2026-12-12 | 17 items in revision 2; rights flags and cursor name in revision 3. Covered. |
| Backend (sections 4, 7, 10, 14) | Roman WFI imagery pipeline | 2026-12-12 | Facts (a)–(d) checked on the C240; one blocker (astropy-healpix in the Lambda) solved by `cloud/healpix.py`; all points added in revision 2; revision 3: dossier delivery, `?poly=` size, S3 key scope |

Revision 4 (open data, no HEALPix index): UI review by roman-imagery-pipeline-b9 on 2026-12-12, all items added (path `data/catalog/targets/`, `can_close`, `licence_required` code, `/targets/me` shape, snapshot shape = API shape, hidden-note field, dossier for members only, gzip, no job ids or local paths in public). Backend review on 2026-12-12: the same path choice (A, `data/catalog/targets/`), watermark with overlap, `meta.updated` on every child write, projection ALL, cache headers, thumbnail copy for every link (30-day lifecycle of public renders), runbook with S3 versions; all added.
