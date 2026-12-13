# Pipeline diagrams

Status: 2026-12-12. The diagrams show the parts that are live, and mark the planned parts. Sources: `README.md`, `docs/cloud-design.md`, `infra/template.yaml`, `docs/analysis-design.md`, `docs/targets-design.md`, `docs/classifier-design.md`. Host addresses are not in this repo (see `deploy/local.env.example`).

Contents:

1. Components and hosts
2. Data levels and processing stages
3. On-demand skybox render (local)
4. Member job through the cloud
5. Target registry
6. Target status
7. Classifier pipeline (planned, pilot P0)
8. Classifier review loop (planned)

## 1. Components and hosts

```mermaid
flowchart LR
    subgraph STScI["STScI / MAST"]
        MAST["MAST API<br/>mast.stsci.edu"]
        MS3[("MAST S3<br/>presigned downloads")]
        CRDS["CRDS<br/>reference files"]
    end

    subgraph HOME["Home network (LAB)"]
        subgraph C240["C240 (API host)"]
            CLI["rp CLI<br/>search, fetch, calibrate,<br/>image, rgb, mosaic, analyze"]
            MAN[("manifest.sqlite<br/>files, stages, inventory")]
            TANK[("/tank/roman<br/>archive, local_l2,<br/>products, cache")]
            SKYAPI["roman-skybox-api<br/>local API :8770"]
            WORKER["roman-cloud-worker"]
            INV["roman-inventory<br/>daily timer"]
            PUB["roman-publish<br/>timer"]
            TUN["roman-gpu-tunnel"]
        end
        subgraph BD["big-dumb (GPU host)"]
            A100["2 x A100 80 GB"]
            A4500["RTX A4500 20 GB"]
            DAEMON["roman-render-daemon :8771"]
            GPUW["gpu_worker / gpu_mosaic_worker<br/>(copied at each run)"]
        end
    end

    subgraph AWS["AWS us-east-1"]
        CF["CloudFront + WAF"]
        S3[("S3 bucket<br/>site/, data/, members/")]
        COG["Cognito<br/>members, admins"]
        API["HTTP API<br/>JWT authorizer"]
        LAPI["Lambda: API"]
        LPUB["Lambda: targets publisher<br/>every 5 min"]
        LMON["Lambda: monitor,<br/>usage report"]
        JOBS[("DynamoDB<br/>JobsTable")]
        TGT[("DynamoDB<br/>TargetsTable")]
    end

    BROWSER["Browser<br/>sky map app"]

    MAST --> CLI
    MS3 --> CLI
    CRDS --> CLI
    INV --> MAST
    CLI <--> MAN
    CLI <--> TANK
    CLI -- "ssh, 10GbE direct link" --> GPUW
    GPUW --> A100
    SKYAPI <--> MAN
    SKYAPI <--> TANK
    SKYAPI --> TUN --> DAEMON
    DAEMON --> A4500
    DAEMON --> A100
    WORKER -- "poll and claim" --> JOBS
    WORKER -- "uploads" --> S3
    WORKER --> SKYAPI
    PUB --> S3
    SKYAPI -- "targets" --> TGT

    BROWSER -- "local use" --> SKYAPI
    BROWSER -- "public site" --> CF
    CF --> S3
    CF --> API
    BROWSER -- "login" --> COG
    API --> LAPI
    LAPI --> JOBS
    LAPI --> TGT
    LPUB --> TGT
    LPUB --> S3
```

Notes:

- The C240 and big-dumb have outbound HTTPS only, through an egress allow-list. AWS cannot connect in: the worker polls DynamoDB.
- On 2026-12-12 the render daemon (`--device 0 --fallback-device 1`) held memory on the A4500 and on one A100. The classifier design (section 11) selects GPUs by UUID.

## 2. Data levels and processing stages

```mermaid
flowchart TD
    INVSCAN["rp inventory<br/>all L3 skycells known in MAST"] --> SEARCH
    SEARCH["rp search<br/>datasets and files into the manifest"] --> FETCH["rp fetch<br/>selected suffixes and filters"]

    FETCH --> L1["L1 _uncal<br/>ramps, DN"]
    FETCH --> L2S["L2 _cal (STScI)<br/>detector images, DN/s"]
    FETCH --> L3["L3 _coadd<br/>skycell 5000 x 5000 px, MJy/sr"]
    FETCH --> L4["L4 _cat.parquet, _segm<br/>STScI source catalogue"]

    L1 --> CAL["rp calibrate<br/>romancal ExposurePipeline (CPU)"]
    CAL --> L2O["Our L2<br/>local_l2/"]
    L2O -. "compare" .-> L2S

    L2S --> FP["rp focalplane<br/>18-detector quick look"]
    L3 --> IMG["rp image<br/>single band PNG / TIFF"]
    L3 --> RGB["rp rgb<br/>3-filter composite"]
    L3 --> MOS["rp mosaic --gpu<br/>Deep Zoom tiles, preview,<br/>mask, WCS sidecar"]
    MOS --> HIPS["HiPS layers<br/>sky map"]
    L3 --> SKY["Skybox renders<br/>RA/Dec box on demand"]
    L3 --> ANA["rp analyze (CPU, photutils)<br/>optional deblend"]
    L3 --> GDET["rp gpu-detect (A100)<br/>1.5 sigma, no deblend"]
    L4 --> XM["cross-match 0.2 arcsec<br/>summary numbers"]
    ANA --> XM
    SKY --> RA["Render analysis<br/>sky, RMS, depth, regions, SB maps"]
```

## 3. On-demand skybox render (local)

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (sky map)
    participant A as C240 roman-skybox-api
    participant M as manifest + /tank/roman
    participant S as MAST
    participant G as big-dumb render daemon

    B->>A: GET /skybox?ra&dec&size&profile
    A->>M: select skycells (s_region)
    alt skycells missing
        A->>S: download coadds
        S-->>A: ASDF files
        A->>M: store, record
    end
    A->>M: binned cache (float16)
    A->>G: render request (ssh tunnel :8771)
    G-->>A: RGBA image + WCS
    A->>M: store in products/skybox
    A-->>B: PNG + sidecar JSON
```

## 4. Member job through the cloud

```mermaid
sequenceDiagram
    autonumber
    participant U as Member browser
    participant C as Cognito
    participant F as CloudFront
    participant L as Lambda API
    participant J as JobsTable
    participant W as C240 cloud worker
    participant P as Pipeline + GPU
    participant S as S3

    U->>C: login (invite only)
    C-->>U: JWT
    U->>F: POST /api/jobs {kind, spec}
    F->>L: HTTP API (JWT check)
    L->>J: quota check + write job (one transaction)
    L-->>U: 202 job view
    loop every 5 s
        W->>J: query dispatch-lease index
    end
    W->>J: conditional claim (lease 10 min, attempts + 1)
    W->>P: render_box / run_export / analysis
    P-->>W: result files
    W->>S: upload (data/skybox or members/)
    W->>J: finish (fenced by attempts)
    U->>F: GET /api/jobs/{id}
    F->>L: read job
    L-->>U: done + result URLs
```

## 5. Target registry

```mermaid
flowchart LR
    subgraph WRITERS["Writers"]
        LOC["Local API (C240)<br/>owner = ROMAN_LOCAL_OWNER"]
        SITE["Site: Lambda API<br/>owner = Cognito sub"]
        CW["Cloud worker<br/>automatic links"]
    end

    OUT[("Outbox<br/>/var/lib/roman-api<br/>one line per product")]
    TT[("TargetsTable<br/>meta, events, links,<br/>checks, profiles")]
    PUBL["Publisher Lambda<br/>every 5 min"]
    SNAP[("S3 data/catalog/targets/<br/>index.json, t/id.json,<br/>targets.csv, targets.vot, thumbs/")]
    CFN["CloudFront /data/catalog/*"]
    PUBLIC["Anyone (read)"]
    MAP["Sky map: Targets tab,<br/>markers, panel"]

    LOC -- "DynamoDB up" --> TT
    LOC -- "DynamoDB down:<br/>auto links only" --> OUT
    OUT -- "retry every 10 min" --> TT
    LOC -- "manual writes when down" --> E503["503, nothing queued"]
    SITE --> TT
    CW --> TT
    TT --> PUBL --> SNAP --> CFN --> PUBLIC
    TT --> MAP
    BF["rp targets backfill<br/>renders + analyses"] --> TT
```

## 6. Target status

```mermaid
stateDiagram-v2
    [*] --> new
    new --> in_analysis
    in_analysis --> documented
    new --> closed
    in_analysis --> closed
    documented --> closed
    closed --> new: open again (logged)
    note right of closed
        reason: known_object, artefact,
        not_of_interest, published, duplicate
    end note
    new --> retracted: planned C4, automatic targets only
    retracted --> [*]
```

`retracted` is planned (classifier design section 9.1): only for automatic targets, and only while no person has used them. It is not in the live registry.

## 7. Classifier pipeline (planned, pilot P0)

```mermaid
flowchart TD
    INVT[("manifest inventory<br/>F158 skycells")] --> Q{"classify row for<br/>current versions?"}
    Q -- "yes" --> SKIP["skip"]
    Q -- "no" --> F["rp fetch<br/>F158 _coadd + _cat.parquet"]
    F --> DET["GPU detection (A100)<br/>fixed settings = detection version"]
    F --> STC["STScI L4 catalogue"]
    DET --> XM{"per-object cross-match<br/>0.2 arcsec"}
    STC --> XM
    XM --> M1["matched: our id + stsci_id"]
    XM --> M2["ours_only"]
    XM --> M3["stsci_only"]
    XM --> M4["blend: one segment,<br/>2+ STScI sources"]
    M1 --> CUT
    M2 --> CUT
    M3 --> CUT
    M4 --> CUT
    CUT["cutout spec v1<br/>224 x 224, F158, fixed asinh,<br/>masks, edge flag"] --> ENC["encoder on A4500<br/>Zoobot greyscale ConvNeXt nano<br/>(weights via timm)"]
    ENC --> EMB[("embeddings<br/>640 values per object")]
    EMB --> AN["anomaly score"]
    EMB --> PB["pairs / blends head (P2)"]
    EMB --> AF["artefact filter (P2)"]
    EMB --> NN["similarity search"]

    REF["reference set cross-match<br/>Gaia DR4 (epoch J2017.5 to exposure date),<br/>SIMBAD / NED, spectroscopic surveys"] --> LAB[("labels with<br/>source + tier")]
    DET --> REF

    AN --> ROWS[("object rows (Parquet per skycell)<br/>address, ids, flags, versions, scores")]
    PB --> ROWS
    AF --> ROWS
    ROWS --> SUM[("skycell summary row<br/>depth, counts, candidates")]
    ROWS -. "P1" .-> HATS[("HATS catalogue<br/>HEALPix partitions")]
    SUM -. "P1 sweep only" .-> DEL["delete coadd<br/>(re-fetch by address)"]

    FT["field track (P4)<br/>binned tiles: tidal features,<br/>cirrus, artefacts"] -.-> ROWS
```

## 8. Classifier review loop (planned)

```mermaid
flowchart LR
    CAT[("candidate catalogue")] --> TOP["top anomalies, blends<br/>per data release"]
    CAT --> RND["random sample<br/>(completeness)"]
    KNOWN["known answers<br/>reference set, artefact targets"] --> REV
    TOP --> REV["Candidates list in the sky map<br/>(owner, members)"]
    RND --> REV
    REV -. "only if volume needs it" .-> ZOO["Zooniverse project<br/>(niche questions)"]
    REV --> VOTES[("votes")]
    ZOO -.-> VOTES
    VOTES --> KEEP["accepted:<br/>a person makes a target"]
    VOTES --> TRAIN["labels for the<br/>next head version"]
    VOTES --> EVAL["purity, completeness,<br/>calibration per version"]
    EVAL -- "purity proven" --> AUTO["automatic targets (C4)<br/>retractable"]
    KEEP --> REG[("Target registry")]
    AUTO --> REG
    TRAIN --> CAT
```
