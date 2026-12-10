# Roman WFI imagery pipeline

This pipeline downloads Nancy Grace Roman Space Telescope Wide Field
Instrument (WFI) data products from MAST. It calibrates L1 ramps to L2 with
romancal on our own hardware. It makes images, colour composites and mosaics.
It does source detection and image statistics on the CPU (C240) and on the
GPU (big-dumb, 2 × A100 80 GB).

Status on 2026-12-08: Roman launched on 2026-08-30. Commissioning products
are in MAST from 2026-12-08. Science operations start on 2027-01-01. The
First Images came from programs 1059, 1060 and 1061.

## Hosts and data flow

```
MAST (mast.stsci.edu)  --302-->  S3 presigned URL (roman-hlpp-arch-stor-*-ops, us-east-1)
        |                                   |
        +------------- C240 vector-store (API host) <-------+
                        /tank/roman (ZFS, quota 1 TB)
                        romancal L1->L2, imagery, CPU analysis
                                   |  ssh over a direct 10GBASE-T link (~940 MB/s, deploy/direct-link)
                                   v
                        big-dumb (GPU host), 2 x A100 80 GB
                        /srv_big/roman-gpu: CuPy venv, worker, scratch
CRDS reference files: roman-crds.stsci.edu -> /tank/roman/crds_cache
```

| Item | Where |
|---|---|
| Code and venv | C240 `~/roman_imagery_pipeline` (rsync from this repo) |
| Data root | C240 `/tank/roman` (ZFS `tank/roman`, quota 1 TB, recordsize 1M, zstd-3, L2ARC metadata only) |
| Manifest | `/tank/roman/state/manifest.sqlite` |
| Downloads | `/tank/roman/archive/<program>/<category>/<dataset>/<file>` |
| Our L2 from L1 | `/tank/roman/local_l2/<program>/<dataset>/` |
| Products | `/tank/roman/products/{images,rgb,mosaics,focalplane,analysis,gpu_detect}`; GPU mosaics in `products/mosaics/<program>/dzi/` |
| Binned skycell cache | `/tank/roman/cache/binned<b>/` (float16 .npy + .json, valid while the ASDF size and mtime are unchanged) |
| GPU venv and worker | big-dumb `/srv_big/roman-gpu/` (CuPy 14.2, CUDA 13) |
| C240 to big-dumb SSH | key `~/.ssh/roman_pipeline` on the C240, alias `big-dumb`; big-dumb accepts it from the C240 address only (`from=` in `authorized_keys`) |

## Commands

Run on the C240: `cd ~/roman_imagery_pipeline && .venv/bin/rp <command>`.

| Command | What it does |
|---|---|
| `rp search --program 1060 [--filter F158] [--category skycell]` | Searches MAST and writes the datasets and product files into the manifest |
| `rp fetch --program 1060 --suffix coadd,cat,asn --filter F158` | Downloads registered files that are not yet local. `--dry-run` shows the volume |
| `rp calibrate --program 1060 --detector WFI01` | Runs romancal ExposurePipeline on local `_uncal` files and compares the result with the STScI `_cal` |
| `rp image --suffix coadd --program 1060 --binning 2` | Single-band PNG (asinh stretch); `--tiff` adds a 16-bit TIFF |
| `rp rgb 1060 --filters F213,F158,F062` | RGB composite for each skycell that has all 3 filters |
| `rp mosaic 1060 --rgb-filters F213,F158,F062 --binning 1 --gpu --profile core` | Mosaic of each projection region on the big-dumb GPU: Deep Zoom tiles, preview PNG, coverage mask, sidecar JSON with a FITS TAN WCS, HiPS (sky map). Binning 1 = native 0.055"/px. The worker works in blocks of rows, so the mosaic does not have to fit in GPU memory. Profiles: see "Colour and stretch profiles". Without `--gpu`, the older CPU path (balance flux/noise) |
| `rp focalplane r0106001001001003001_0001` | Quick-look mosaic of the 18 detectors of one exposure |
| `rp analyze --program 1060 --suffix coadd` | CPU analysis (photutils) and cross-match with the STScI catalog |
| `rp gpu-detect --program 1060 --suffix coadd` | GPU detection on big-dumb |
| `rp gpu-status`, `rp status`, `rp report --stage analyze` | State |

Run a long command as a systemd unit, so that it does not depend on the ssh
session (see the `c240` skill).

## Data facts (from the files, 2026-12-08)

| Level | Suffix | Arrays | Units |
|---|---|---|---|
| L1 | `_uncal` | `data` uint16 (N resultants, 4096, 4096), `amp33`, `reference_read` | DN |
| L2 | `_cal` | `data` float32 (4088, 4088), `dq` uint32, `err` float16, `var_*`, `dumo`, `chisq` | DN/s; × `meta.photometry.conversion_megajanskys` gives MJy/sr |
| L3 | `_coadd` | `data`, `err`, `weight`, `var_*` float32 (5000, 5000), `context` | MJy/sr; NaN outside coverage |
| L4 | `_cat.parquet`, `_segm` | catalog fluxes in nJy: m_AB = −2.5 log10(f) + 31.4 | |

Sizes per detector exposure: `_uncal` 547 MB, `_cal` 215 MB, `_segm` 69 MB.
One L3 skycell `_coadd` is 27–400 MB (it depends on the coverage).
Program 1060 alone has about 1.4 TB of products. Do not fetch all of it:
select the suffixes and filters.

## Measured results (2026-12-08)

Sample: `r0106001001001003001_0001_wfi01_f158` (L2) and skycell
`048m38x31y55` F158 (L3, 5 % coverage), program 1060.

| Measurement | Result |
|---|---|
| Download from the C240 (one 215 MB file) | 47 MB/s |
| CPU analysis, one L2 detector | 21 s; 83.8 % of STScI sources recovered; median astrometric offset < 1 mas; Kron mag difference +0.15 (σ 0.39) |
| PSF FWHM, point sources, L2 F158 | 0.170″ (556 sources) |
| GPU detection, one L2 detector (warm) | 0.43 s on one A100 (95,647 segments at 1.5σ) |
| GPU job, 2 images, end to end | 7.7 s: file load 2.8 s, upload 1.7 s, GPU 2.3 s, download 0.5 s |

The GPU computation is about 50 × faster than the CPU path. For a batch, the
file load on the C240 and the 1 GbE link limit the speed, not the GPU.

Program 1060, 128 F158 skycells (L3):

| Measurement | CPU (photutils, 16 workers) | GPU (CuPy, 2 × A100) |
|---|---|---|
| Sources | 3,615,185 | 3,757,613 |
| Compute | median 62 s per skycell | 92.9 s for all 128 |
| Wall time | about 12 min | about 6.5 min (load and 1 GbE upload dominate) |
| STScI sources recovered (median) | 84 % | not computed |
| Kron magnitude vs STScI (median) | +0.004 mag | not computed |

L1 -> L2 on the C240 (romancal 1.2.0, CRDS `roman_0104.pmap`, tweakreg
skipped), one detector, compared with the STScI `_cal`:

| Measurement | Result |
|---|---|
| Wall time | 1,078 s, including about 3 min of CRDS downloads; `linearity` 5.5 min and `source_catalog` 6 min are single-threaded |
| `data` | 0.046 % of good pixels differ; largest difference 1.2e-6 DN/s (4e-5 of `err`): float32 rounding |
| WCS | 39–56 mas from the STScI WCS, because STScI ran tweakreg against Gaia |

RGB mosaic F213/F158/F062, region `052m38` (120 skycells, 31,300 × 38,500 px at binning 2):

| Path | Wall time |
|---|---|
| CPU, one thread (`rp mosaic` without `--gpu`) | 35.5 min for both regions |
| GPU, first run (reads 360 ASDF files, about 130 GB, from the HDD mirrors) | 332 s: load 266 s, upload 55 s, GPU 9 s |
| GPU, from the binned cache | 51–60 s: load 6–8 s, upload 32 s, GPU and tiles 9–16 s |

The GPU worker matches the sky between skycells. It measures the median
difference in the overlap strips (386 pairs per band) and solves one
least-squares offset per skycell. Offsets before the fit: F213 −0.051 to
+0.110 MJy/sr (sky σ 0.035); after the fit, the median pair residual is
0.0006 MJy/sr.

## Limits and caveats

- Detection at 1.5σ with no deblending finds many noise peaks. The source
  counts are higher than the STScI counts. Use `--deblend` (CPU) for crowded
  fields. The GPU path has no deblending.
- L3 resampling correlates the noise. The 5σ depth from the per-pixel RMS
  is optimistic for L3.
- `tweakreg` (absolute astrometry against Gaia DR3) uses `gsss.stsci.edu`,
  so the C240 needs HTTPS egress to that host. `rp calibrate` runs it by
  default; `--no-tweakreg` skips it.
- RGB colour balance: `flux` (default) uses one common scale for the 3 bands
  in MJy/sr, so the colour follows the f_nu ratios. `noise` divides each band
  by its own sky sigma; F213 (thermal sky) then looks weak. Neither is a
  calibrated colour.
- The colour mosaic of region `052m38` is green-yellow in the galaxies.
  That agrees with f_nu of an old stellar population (highest near 1.6 µm).
- The mask and saturation flags make the cores of bright stars NaN; they
  show as a black dot.
- `concurrent.futures.ProcessPoolExecutor(max_tasks_per_child=k)` stopped
  on Python 3.12 after each worker finished k tasks. `pool.run_pool`
  (multiprocessing.Pool with maxtasksperchild) replaces it.
- The region `052m38` mosaic sidecar holds a FITS TAN WCS (`wcs` block) for
  the unflipped array. The sky-map session uses it for HiPS. Verified
  2026-12-08: `meta.wcsinfo` x_ref/y_ref are 0-based; a TAN WCS with
  CRPIX = x_ref + 1 matches the skycell gwcs to 1e-7 mas (skycell
  052m38x62y58, F158). An independent rebuild of the 052m38 mask also gives
  43.3 % valid.
- The focal-plane mosaic is a quick-look product. It does not conserve flux.
- `cupyx.scipy.ndimage.sum_labels` took 14 s for 235k labels. The worker uses
  `cupy.bincount` with weights instead (0.43 s for the full detection).

## Network changes for this project

The hosts have restricted egress. The pipeline needs HTTPS (TCP 443) to
`mast.stsci.edu`, `roman-crds.stsci.edu`, `gsss.stsci.edu`, and AWS S3
us-east-1 (the MAST presigned download URLs; use the published AWS IPv4
prefixes). The firewall changes are recorded in the private network changelog,
not in this repo.

## Deploy

```bash
. deploy/local.env   # real hosts and user; git-ignored (template: deploy/local.env.example)
J="-o BatchMode=yes ${RP_JUMP:+-J $RP_JUMP} ${RP_HOSTKEY_ALIAS:+-o HostKeyAlias=$RP_HOSTKEY_ALIAS}"
rsync -a --exclude .venv --exclude .git -e "ssh $J" ./ "$RP_USER@$RP_API_HOST:~/roman_imagery_pipeline/"
ssh $J "$RP_USER@$RP_API_HOST" 'cd ~/roman_imagery_pipeline && ~/.local/bin/uv sync'
```

Host addresses, the user name and the network layout are not in this repo:
copy `deploy/local.env.example` to `deploy/local.env` and set the values.

The GPU workers (`src/roman_pipeline/gpu_worker.py`,
`gpu_mosaic_worker.py`) are copied to big-dumb at each run. The big-dumb
venv `/srv_big/roman-gpu/.venv` has cupy-cuda13x, numpy, scipy and pillow.

## Skybox service (on-demand RA/Dec box renders)

The JWST/Roman sky-map app asks for a box of sky; the service renders it
from the L3 skycells and downloads missing skycells from MAST.

```
browser (WORK) --HTTP 8770--> C240 roman-skybox-api (uvicorn, roman_pipeline.server)
                                 |  select skycells (manifest s_region), MAST download, bin (cache)
                                 |  ssh tunnel roman-gpu-tunnel: 127.0.0.1:8771 -> big-dumb 127.0.0.1:8771
                                 v
                              big-dumb roman-render-daemon (GPU 0, gpu_render_daemon.py)
                                 analytic TAN resample, sky matching, colour, PNG
```

| Endpoint | Use |
|---|---|
| `GET /health` | API and GPU daemon state |
| `GET /skybox?ra=&dec=&w=&h=&scale=&filters=&wait=` | Start a render (w, h in arcmin; scale in arcsec/px); `wait` (s) waits for the result |
| `GET /skybox.png?...` | Waits and returns the PNG |
| `GET /jobs/{id}` | Job state: select, mast_search, download, bin, gpu, done, empty, error |
| `GET /files/<key>.png` / `.json` | Stored result; the JSON has the WCS and the corners |
| `GET /renderable?filters=&ra=&dec=&radius=` | L3 skycells per (program, skycell) with a status per filter: `local` (on tank), `registered` (manifest), `mast` (inventory only); `ready` / `renderable` for the requested filters |
| `GET /datasets` | The STScI recommended commissioning datasets A-R with program IDs, and the inventory state per program |
| `GET /profiles` | Colour and stretch presets |
| `GET /hips`, `/hips/<layer>/properties`, `/hips/<layer>/Moc.fits`, `/hips/<layer>/Norder{k}/Dir{d}/Npix{n}.webp` | Dynamic HiPS: tiles rendered on demand from all local L3 data, orders 4-13 (order 13 = about 0.050"/px, the native pixel). Layer = `<profile>__<F1>-<F2>-<F3>` |
| `GET /skycell/<name>/objects` | Major catalogued objects in one skycell, ranked (type, size, brightness) |
| `GET /objects?ra=&dec=&radius=` | Objects in a cone, each with the skycells that contain it |
| `GET /resolve?name=` | Name lookup (NGC/IC, Messier, common names, 47 Tuc, HR/HD) -> objects and their skycells |

Pixel inspection: `scale=0.055` is the native L3 pixel (at most 7.5' per side
per request, 8192 px). A smaller scale zooms below the pixel. `interp=nearest`
gives exact coadd values (square pixels, no hole filling); the default
`bilinear` is smooth. Use `profile=ratio` or `core` for pixel work; note that
`lens` and `core` are PSF-matched (blurred to the F213 PSF).

The PNG is RGBA (alpha 0 = no Roman data), north up, east left, TAN at
the box centre. Results are stored in `/tank/roman/products/skybox/`; an
identical request returns the stored result.

Measured 2026-12-08: an 8' x 6' box from local data, 4.6 s from the Mac;
a 6' box in a new field (15 coadds from MAST), 48 s; a 9.5' box after the
cache is warm, 5.8 s (GPU 1.9 s). Display only: small NaN holes (coadd
pixels flagged on steep galaxy cores) are filled with the local mean, and a
pixel with data in only some bands shows the brightest band in all three.

Services: `roman-skybox-api.service` and `roman-gpu-tunnel.service` on the
C240, `roman-render-daemon.service` on big-dumb. Firewall: the workstation
network must reach the C240 on TCP 8770 (network firewall and C240 host
firewall); the changes are in the private network changelog.

## MAST inventory

`rp inventory --scan 1000-1150` stores every Roman L3 skycell dataset row
from MAST (name, program, filter, centre, footprint, exposure time) in the
manifest table `inventory`; /renderable reports them as `mast`. It counts
each program first and fetches only programs whose count changed. MAST
returns 5000 rows in 26-46 s; the first full run (469,440 rows) takes about
1 h. Service `roman-inventory.service`, timer `roman-inventory.timer` (daily
03:30 + up to 10 min, approved by the user 2026-12-09). Program discovery
scans 1000-1150; science programs from 2027 may need a wider range.

The STScI list of recommended commissioning datasets (A-R) is in
`inventory.RECOMMENDED`. The mosaics on those STScI pages are illustrations;
MAST has the L3 skycells.

## JWST imagery for the same box (`telescope=jwst`)

`GET /skybox?telescope=jwst&ra=..&dec=..&w=..&h=..&scale=..&profile=..` renders
public JWST L3 imaging (NIRCam, MIRI, NIRISS `_i2d.fits`) for the box. The output
WCS depends only on ra, dec, w, h and scale, so a JWST render and a Roman render
of the same box are pixel-aligned (checked on COSMOS: the stars fall on the same
pixels). Code: `src/roman_pipeline/jwst.py`; the GPU daemon is unchanged.

| Step | What happens |
|---|---|
| Search | MAST CAOM (`Observations.query_criteria`): JWST, calib_level 3, image, science. Rows in table `jwst_products`; a search circle is reused for 7 days (`jwst_queries`). About 16-30 s per new circle. |
| Filters | `filters=` (1 or 3 JWST names, red first), or none: automatic choice of 3 broad near-infrared filters (shortest, longest, geometric-mean middle) that cover the box, else 1. |
| Products | Per filter, the products are taken deepest first (`t_exptime`) until the box is covered (max 12). The daemon gets them shallowest first, so the deeper one wins where they overlap. |
| Read | Products up to 1.5 GB download whole to `/tank/roman/jwst/files/`. Larger ones (NIRCam mosaics up to 31 GB) are read with HTTP range requests: only the SCI and WHT rows of the box. Binned cutouts are cached in `/tank/roman/jwst/cutouts/v2/` (LRU, 100 GB). |
| Clean | Pixels with WHT < 30 % of the product median WHT are masked (noisy mosaic edges). Each product cutout gets its sigma-clipped sky pedestal subtracted. |
| Limits | 25 GB transfer per request (the same as Roman); `fetch=false` uses only local files and cached cutouts. Only `PUBLIC` data; exclusive-access products are counted in the result, not read. |

`GET /jwst/coverage?ra=..&dec=..&w=..&h=..` lists the public products per filter,
their box coverage, the products the render would use, and the automatic filters.

Measured 2026-12-09 (COSMOS, 2' x 2' at 0.06"/px, core, F444W/F200W/F090W, 6 products):
first render 42 s (3.2 GB range reads at about 90 MB/s, GPU 4 s); repeat from
the cutout cache 3-5 s. MAST answers more than about 8 parallel range requests
with HTTP 429; the reader uses 4-6 connections and retries with back-off.

Colour: JWST filters use a flat f_nu white point (AB colour 0 = neutral). The
NGC 1316 white point is defined only for the Roman bands (docs/profiles.md).

Known limits:
- Depth differs between programs (for example PRIMER and COSMOS-3D in COSMOS).
  Where only a shallow product covers a filter, its noise shows in that band's
  colour. The overlap order uses the total exposure time of the observation,
  not the local depth. Fix: per-pixel inverse-variance combination from WHT/ERR
  in the daemon (docs/action-items.md 2.9).
- NIRCam scattered light (wisps, claws) and 1/f stripes in the archive mosaics
  show at the deep `core` stretch. The pipeline does not remove them.
- Different instruments of one filter name (NIRCam and NIRISS F150W) are combined
  as one band.
- No dynamic HiPS layer for JWST yet (the HiPS field statistics use Roman regions).

## Batches, stitched exports and composites

Code: `batch.py` (work queue), `export.py` (export, composite). The queue runs
in the API process: one item at a time, oldest first; a batch renders 2 tiles
in parallel. State is in the manifest (tables `work`, `work_tiles`); after an
API restart, running items go back to the queue. Two jobs never download the
same file at the same time (a lock per file in `fetch.py` and `jwst.py`).

| Endpoint | Purpose |
|---|---|
| `POST /batch` | `{tiles:[{ra,dec,w,h,scale}]` or `skycells:[names]`, `filters, profile, fetch, interp, telescope, scale` (skycells; default 0.055), `label, budget_gb}` (default 100). Max 400 tiles. Errors: HTTP 400 with the reason (for example `tile 17: ...`). |
| `GET /batch/{id}?wait=s` | `status, counts{queued,running,done,empty,error,cancelled}, downloaded_files, download_gb, budget_reached, jobs[{job, idx, skycell, tile, status, stage, detail, png_url, key, downloaded, error}]` |
| `GET /batches`, `DELETE /batch/{id}` | list; cancel the queued tiles (running tiles finish) |
| `POST /export` | `{ra, dec, w, h, scale}` or `{batch: id}` (the box around its tiles, with its settings), plus `telescope, filters, profile` (default core), `fetch, interp, formats` (`tiff`, `png`, `fits`), `overlay {telescope, filters, profile, opacity}`, `label, budget_gb` |
| `GET /export/{id}?wait=s` | `status, stage, detail` (blocks done, time left), `files{name: {bytes, url}}`, `meta_url, timing` |
| `GET /exports`, `DELETE /export/{id}`, `GET /exports/{id}/{image.tif,image.png,image.fits,meta.json}` | list; cancel; files |
| `POST /composite` | `{base: key, top: key, opacity, mode: "overlay"}`: blends two stored skybox renders of the same grid (HTTP 400 if the grids differ) |
| `GET /skybox?telescope=mix&filters=F444W,F158,F062` | one image with bands from both telescopes (each filter from its own telescope, by name) |

When the download budget of a batch is used up, the remaining tiles render with
local data only (`budget_reached: true`).

In POST bodies, `filters` (and `formats`) can be a JSON list or a comma string
(`"F213,F158,F062"`); both give the same request.

Export method (no seams): one data download for the region; a coarse pass over
the whole region (<= 4096 px) gives the sky offset of each cell and the JWST
sky pedestals; up to 6 sample boxes of 1024 px at the export scale give the band
statistics and the stretch limits; then 4096 px blocks (32 px margin) render in
one projection (the region centre) with these fixed values. Limits: 65,536 px
per side and 2.2 Gpx; PNG and FITS up to 16,384 px per side.

Output: `image.tif` is a tiled pyramidal BigTIFF (RGBA, deflate, 512 px tiles,
levels down to <= 1024 px), row 0 = north. The WCS for the stored orientation is
`wcs_display` in `meta.json` and in the TIFF ImageDescription (JSON); there are
no GeoTIFF tags, so GIS tools show pixel coordinates. `image.fits`: one float32
extension per filter, MJy/sr, row 0 = south, with a TAN WCS (combined and
sky-offset matched; no hole filling, no PSF matching).

Measured 2026-12-09:
- Batch of 4 skycells (program 1060, 0.11"/px, core, local data): 19.8 s.
- Export of that batch: 2681 x 9741 px, 3 blocks, TIFF + PNG + FITS: 47 s
  (field values 17 s, blocks 18 s, write 8 s). No visible seam at the block
  boundaries.
- COSMOS 5' x 5' at 0.06"/px, Roman F158 lsb with a JWST core overlay (0.8):
  5000 x 5000 px in 228 s, of which 140 s was the first read of the JWST region
  cutouts.

## Dynamic HiPS (zoom to the native pixel)

`roman_pipeline.tiles` + the `/tile` endpoint of the GPU daemon. A tile of
order k uses cells binned by 2^(13 - k) from the binned cache, so a wide view
reads little data. Sky offsets between skycells, band stats and the profile
normalisation are fixed per field (projection region) and stored in the
manifest table `tile_fields`, so tiles of one field match at every zoom.
Tiles are stored in `/tank/roman/products/hipsdyn/<layer>/<epoch>/`; the
epoch is a hash of the local cell set, so new downloads give new tiles.
`rp tiles --layer core__F213-F158-F062 [--render-to 9]` prepares the field
values (and pre-renders coarse orders).

Measured 2026-12-09 (NGC 1316): first tile of a field 37.6 s (field values
26.9 s, once); new tile 0.2-0.4 s; cached tile 0.02 s. Limit: with fixed
field values, the brightest cores saturate at full zoom (same exposure as
the wide view).

## Objects per skycell

`rp objects` loads OpenNGC (NGC, IC, Messier, common names; CC-BY-SA 4.0),
the Yale Bright Star Catalog and the Harris 2010 globular clusters from
`/tank/roman/catalogs` (sources and versions in `SOURCES.txt`) and links each
object to every known skycell: the centre is inside the skycell polygon, or
the catalogue ellipse (circle of half the major axis) overlaps it. 22,504
objects, 87,225 lookup names; the match takes seconds and runs again after
each inventory refresh that adds skycells. Limits: the extent is the
catalogue ellipse, not the real outline; OpenNGC lists major objects only.
The CDS VizieR services did not answer on 2026-12-09; the catalogues came
from the CfA mirror (vizier.cfa.harvard.edu).

## Colour and stretch profiles

Fixed science presets (`ratio`, `lens`, `core`, `lsb`, `detection`), one
definition in `src/roman_pipeline/profile_core.py`, used on the A100s and
specified for the app shader in `docs/profiles.md`. Use `profile=<preset>` on
`/skybox`, and `bands=true` for float16 bands for the shader. The `lsb` preset
shows the shells and tidal structure of Fornax A (40' box, 12 s).

## Render cache, grid snapping and partial reads

- **Render cache:** a skybox render is stored under a content key (the normalised request plus
  the input files with their mtimes, or `mast:<file>` and size for remote coadds). An identical
  request returns the stored PNG (about 0.3 s). `/files/<key>.*` is served with
  `Cache-Control: immutable`.
- **Grid snapping (default for `/skybox`, `/skybox.png`, POST `/skybox` and cloud skybox
  jobs):** the scale snaps to 0.055 x 2^(k/2) "/px and the box edges to 256-pixel steps
  (RA steps divide 360 deg exactly), so nearby requests reuse one render. The job view has
  `requested` (as asked) and `request` (as rendered); place the image by the result's WCS
  and corners. `snap=false` renders the exact box. Exports and batches never snap.
- **Partial reads for new fields:** when a box with a diagonal of at most 4' needs coadds that
  are not on tank, the skybox reads only their rows (`partial.py`, with the lz4 chunk engine
  from astrocut-lite in `vendor/`, BSD license). Bytes come through the MAST page cache
  (`mastpages.py`, `<root>/mastpages/`, 1 MiB pages): each byte of a product is fetched from
  MAST once; a later whole download (`fetch.py`) fetches only the missing pages. Measured
  2026-12-09 (program 1007, new field): 26.7 MB of 116.9 MB for the first 1.9' box, 6.3 MB for
  a neighbour box, 0 MB for a third. The result has `partial` (files, MAST bytes, whole-file
  bytes). A coadd that the engine cannot read is downloaded whole.

## Cloud front (in development, not deployed)

Public viewing and invite-only renders through AWS, with the compute at home:
members submit jobs to an API Lambda; `rp cloud-worker` on the C240 takes them
from the DynamoDB job table (outbound HTTPS only), runs the pipeline and uploads the results to S3
behind CloudFront. Design: `docs/cloud-design.md`. AWS template and deploy
steps: `infra/`. Code: `src/roman_pipeline/cloud/`. Tests run against simulated
AWS (`tests/test_cloud.py`, moto). The local API on port 8770 is not changed.

## Sky map

`skymap/` has a separate web app (Vite, React, Aladin Lite) that shows the
Roman and JWST pointings and their overlap. See `skymap/README.md`.
