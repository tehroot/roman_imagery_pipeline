# Analysis of a render FITS (design, not built)

Status: phase 1 live and accepted by the owner (backend `7d4d733`, sky map 0.9.0
`8d7a3d4`), 2026-12-11. Phase 2 backend live (`27a614b`); phase 2 UI in progress. Phase 3
not approved. The owner chose the CPU (x86, the C240)
over CUDA for this work. Phase 2 and phase 3 are not approved yet. Decisions: section 9.
Revision 1 (2026-12-11): sky map review comments added (sections 2, 3, 4, 5, 6, 11).
Revision 2 (2026-12-11): pipeline review comments added (sections 2, 3, 4, 6, 7, 12).
Revision 3 (2026-12-11): result delivery options A and B (section 2.1), decision 5.
Revision 4 (2026-12-11): region limit decided by the owner: 50 backend, 20 UI (section 4).
Revision 5 (2026-12-11): owner decisions: members only, local and cloud, go for phase 1,
result delivery option B (section 9). Phase 3 egress is still open.
Revision 6 (2026-12-11): phase 1 live (`7d4d733`): aperture_min_valid method (section 3),
built values and the two manual values that are not references (section 8).
Revision 7 (2026-12-11): phase 1 UI live (sky map 0.9.0, `8d7a3d4`; section 11).
Revision 8 (2026-12-11): owner acceptance test passed: a member analysis in the browser on
2716747e3c5ccceb gives the section 8 values.
Revision 9 (2026-12-11): go for phase 2; background reference and error rule for regions
(section 4.1); phase 2 acceptance (section 4.2).
Revision 10 (2026-12-11): background systematic per region from a large-scale model
(section 4.1, owner decision).
Revision 11 (2026-12-11): phase 2 backend live (`27a614b`); settings and acceptance result
(section 4.3).
Revision 12 (2026-12-11): SB map export: download link for `sb_map.png` and a new annotated
`sb_figure.png` (section 3, item 4; owner decision).

Related, live: the FITS action on a render (backend `bbff188`; sky map 0.8.0, `47b84e1`) on
the own render rows, the stored list, the shared list and the shared card, for members and
local only. The Analyze action uses the same places and the same per-key state pattern
(`src/fits.ts`).

## 1. Goal and limits

A member selects a stored render. The pipeline makes the FITS of that render (if it does
not exist) and runs a fixed analysis on it. The result gives measurements with errors:
background, noise, depth, a source catalog, a surface-brightness map, and the photometry
of regions that the member draws.

Rules:

- The analysis gives numbers, not verdicts. It never writes "new object", "interacting",
  "stream" or a similar class. The member interprets the numbers.
- Every value has an error, and the error method is in the output.
- The input is the science FITS of the render (MJy/sr), never the PNG. PNG values are
  stretched display values.
- A failed step or a failed external service shows as failed. It never shows as an empty
  result (for example "no catalog match").

Origin: the manual analysis of 2026-12-11 (an interacting pair at RA 69.2297,
Dec -61.8134, Roman F146, program 1023). Its values are the test cases in section 8.

## 2. Input and job flow

The input is a stored render key (16 hex). The FITS comes from `skybox.render_fits`
(commit `bbff188`): the plan, the cells, and the sky matching of the render, float32 science
planes, no hole filling (NaN), row 0 = south, `BUNIT = MJy/sr`, `RENDKEY` in each band HDU.

```
member ── POST analyze {render, regions?} ──> job (local API or cloud /api/jobs)
            │
            ├─ <key>.fits exists?  no ──> render_fits (same path as the FITS job)
            ├─ phase 1: automatic analysis (CPU, C240)
            ├─ phase 2: regions of the member (if given)
            ├─ phase 3: catalog context (if enabled; see section 6)
            └─ results (fixed names: result.json, sb_map.png, sources.ecsv, segm.fits)
                 local: products/analysis/<key>/<hash>/
                 cloud: members/analysis/<job id>/
```

- If `render_fits` refuses because the data under the render changed (the plan key
  differs), the job fails with that error text as it is ("make a new render").
- `render_fits` needs the GPU daemon only when the FITS does not exist yet.

- Local API: `POST /renders/{key}/analyze`, then `GET /jobs/{id}`, then the files under a
  new route `/files/analysis/<key>/<hash>/<name>` with a strict name pattern (the present
  `/files` route serves flat skybox names only).
- Cloud: job kind `analyze`, spec `{"render": "<key>", "regions": [...], "params": {...}}`.
  - Add `analyze` to `jobs.KINDS`, with a `check_spec` branch: the render key matches
    `KEY_RE`; the regions as in section 4; a whitelist of parameters with ranges (`nsigma`,
    `npixels`, `deblend` true/false, at most 8 aperture sizes, `n_apertures` <= 5000, source
    mask on/off); the body <= 64 KB (`MAX_BODY_BYTES`).
  - `runtime_s` needs an `analyze` entry in the MEMBER and TRUSTED tiers (`worker_limits`
    raises KeyError without it): 600 s, as for `skybox`. PUBLIC gets none.
  - Worker runner `run_analyze`: fetch the render → `render_fits` → analysis → upload with
    content types `.json` application/json, `.png` image/png, `.ecsv` text/plain,
    `.fits` application/fits.
- Cache key: a hash of the parameters, the regions, and an `ANALYSIS_VERSION` constant.
  Without the version, a corrected algorithm keeps the old results. The same request with
  the same version gives the stored result.

### 2.1 Result delivery on the public site (CSP)

The site CSP is `connect-src 'self' data:` and `img-src 'self' data:`. The app can link to a
presigned S3 URL, but it cannot fetch `result.json` or show `sb_map.png` from it.

Two designs; both keep the CSP as it is. The owner chooses (section 9, decision 5).

**Option A: through the API Lambda** (proposed by the sky map session).

- `GET /api/jobs/{id}` gives the result inline: `result.analysis` = the summary of
  `result.json`. The DynamoDB item limit is 400 KB for the whole job item, so the background
  block map is inline only when it fits (otherwise `"block_map": "omitted: size"`), and the
  source list is never inline (`sources.ecsv` stays a file).
- `GET /api/jobs/{id}/files/{name}`: a same-origin route. The Lambda reads the file from the
  member prefix and returns it. It needs the Authorization header, checks the job owner,
  and allows only the names in `result.files`. A Lambda answer is at most 6 MB, and a
  binary answer is base64 (+33 %), so the cap is about 4.5 MB per file. A small
  `sb_map.png` fits; the `segm.fits` of a large render does not and stays a download link.
  The app shows `sb_map.png` as a `data:` URL.

**Option B: member files through CloudFront** (recommended by the pipeline session, and by
this document).

- A CloudFront route `/members/*` to the member prefix, with CloudFront signed URLs (a key
  group). The API Lambda signs CloudFront URLs in place of S3 presigned URLs.
- Every member file is then same-origin: the app fetches `result.json` and shows the PNG
  directly. No size cap, no base64, no Lambda cost per byte.
- It also closes the open security review item "presigned member downloads skip CloudFront
  and the WAF" (cloud design 3.4), and it applies to the FITS downloads too.
- Cost: 1 route (9 of 10 on the Pro plan), a signing key in SSM.
- The sandbox CSP of the data routes applies to this route. It does not affect a `fetch`
  or an `img` from the app.
- Option A's inline summary in `GET /api/jobs/{id}` stays useful with option B (one request
  for the result panel).
- Rejected: add the bucket host to `img-src` and `connect-src`. It changes the CSP and puts
  the bucket host into the public repo.
- Note: the bucket CORS allows GET, but that does not help. The CSP blocks the request in
  the browser before CORS applies. A presigned URL is usable only as a download link (a
  top-level navigation is not under `connect-src`). The pipeline session agrees.

Local mode has no such problem: `/files/analysis/...` goes through the dev proxy.

### 2.2 Job stages and errors

- Label: `Analyze <key>`.
- Stage names, with the usual progress fields: `fits`, `background`, `apertures`, `detect`,
  `regions`, `catalogs`.
- One analysis job at a time per member: a second request gets HTTP 429 with a text that
  the UI shows as it is.

## 3. Phase 1: automatic analysis

Reuse `analysis.analyze_frame` (photutils: `Background2D`, `convolve_fft`, `detect_sources`,
optional `deblend_sources`, `SourceCatalog`, AB magnitudes from MJy/sr). A small adapter
makes a `Frame` from a render FITS band HDU (data, WCS, pixel area from the scale of the render).

Additions to `analyze_frame`:

1. **Noise from empty apertures.** Resampled pixels have correlated noise, so the per-pixel
   RMS underestimates the error of a sum. Place a large number (default 2000) of random
   square apertures on pixels outside the dilated source mask. Use a summed-area table so
   each aperture costs O(1). A second summed-area table counts the pixels that are finite
   and not masked. **As built (`7d4d733`):** an aperture counts when at least
   `aperture_min_valid` (default 0.8) of its pixels are valid sky, and its mean is taken over
   those pixels. A 100 % requirement biased large apertures toward the cleanest sky
   (2716747e3c5ccceb, sigma at 88 px: 4.3e-4 with 1.0, 7.4e-4 with 0.9, 1.06e-3 with
   0.75). Give the scatter of the aperture means as a function
   of the aperture size (several sizes). This is the error model for phases 1 and 2. The
   apertures are square; a region of another shape uses the square size with the same area.
2. **Depth from the same apertures.** Report the 5-sigma point-source depth and the 1-sigma
   surface-brightness limit (for example on 1" and 10" scales), from the empty-aperture
   scatter. Keep the present `depth_5sigma_ab_white_noise` value next to it, with its name,
   so the difference is visible.
3. **Background structure.** A coarse background map (64 px blocks, masked median) in the
   JSON, and its range. On 2026-12-11 this range (about ±25e-4 MJy/sr) was the same as the
   faintest feature. A member must see that.
4. **Surface-brightness map.** A PNG of the background-subtracted, smoothed image in AB
   mag/arcsec², with contours (default 24, 25, 26, 27). Formula:
   mu = 20.472 - 2.5 log10(I [MJy/sr]).
   The PNG has exactly the pixel grid and the row order of the render PNG (north up, east
   left), with no margins, axes, title or colour bar. The sky map then shows it as an
   overlay with the code of a render image. The colour scale (the mu value at black and at
   white, and the colour map name) and the contour levels and colours go in the JSON.
   **Export (owner decision 2026-12-11):** the result view gets a download link for the bare
   `sb_map.png`, and the backend makes a second file, `sb_figure.png`, for figures:
   - the same data and colour scale as `sb_map.png`, north up, east left;
   - a colour bar in AB mag/arcsec², labelled contours, a scale bar in arcsec, N and E
     arrows;
   - a title with the render key, telescope, program, filter, and the analysis date and
     `ANALYSIS_VERSION`;
   - a footer that names the background method and the smoothing (Gaussian sigma in px);
   - with phase-2 regions: the region outlines and names, control regions dashed;
   - no verdict words.
   **As built (commit `84c84a2`):** no version bump; for stored results the figure is made
   on demand from the stored `result.json` and the render FITS (about 3 s, no new analysis).
   The figure and `sb_map.png` share one function, so the data are the same:
   `Background2D` median per band, box min(128, max(32, min(W, H) / 4)) px (128 on both test
   renders), 3 x 3 filter, NaN masked only (sources not masked), `exclude_percentile` 50; the
   mean of the bands for more than one filter; Gaussian smoothing `smooth_px` = 2 px. The
   footer states this, the formula, the grey-scale ends, "pixels at or below the background
   are black; no data in light blue", the pixel scale and the orientation. Title:
   `Render <key> | <TELESCOPE> | program <n> | <band> | analysis <date> (UTC), version <v>`
   (old results: the date of result.json). Scale bar about 1/5 of the width (15" on
   2716747e3c5ccceb). Regions in cyan, controls dashed. A regions result has its own figure.
   Note: this display background (box >= 32 px, sources not masked) is for the picture only.
   Region values use the rule of section 4.1.
5. **Colours.** For a render with more than one filter: detect on the sum of the bands, then
   measure each band in the same segments. Report colours with errors. The bands share one
   grid but are not PSF-matched unless the render was: read `profile.psf_match` from the
   render JSON and write it into the output next to the colours.

## 4. Phase 2: regions of the member

- The member draws boxes on the render in the sky map (the existing Select region tool).
  Polygon drawing comes later. A box with RA/Dec edges covers all test regions in section 8.
- Regions are ICRS polygons (degrees), not pixels, so they do not depend on the grid. A box
  is a polygon with 4 vertices, so the format does not change when polygons come.
- Each region can name a control region. The result then also gives the difference and its
  significance.
- Spec: `regions: [{"name": "...", "poly": [[ra, dec], ...], "control": "<name>" | null,
  "mask_sources": true}]`.
- Limits (the server checks them; the UI checks them before it sends):
  - number of regions (owner decision, 2026-12-11): the backend accepts at most 50 regions
    as its hard input limit; the sky map allows at most 20 per analysis as its UI limit. A
    later raise of the UI number needs no backend change. The test case has 9 regions;
  - at most 64 vertices for each region;
  - finite ICRS degrees, simple polygons (no self-intersection);
  - the name has 1 to 40 characters from `[A-Za-z0-9_ -]`, and names are unique;
  - each region lies inside the render box and has a minimum area (default 100 good pixels),
    so that it has an error;
  - a control names another existing region, not itself.
- A bad region gives HTTP 400 with `{"error": "<text>", "region": "<name>"}`, so the UI can
  mark it.

### 4.1 Background reference and error for regions (phase 2 rule)

- The excess of a region is its mean minus the **masked sky median of the render** (the
  phase-1 value), **not** the phase-1 `Background2D` map. A 64 px background model absorbs
  part of a faint extended feature that is larger than about one block (the stream of
  2716747e3c5ccceb is about 260 px long), so it subtracts part of the signal.
- For transparency, each region also reports the mean of the phase-1 background map over
  its pixels (`local_background`, relative to the sky median). The UI shows it next to the
  excess, as numbers only.
- The robust test for a faint feature is the difference to its control region
  (`minus_control`); its error is the two region errors in quadrature.
- The error of a region is the empty-aperture sigma_mean at the side of a square with the
  same number of good pixels, interpolated in log-log between the measured sides. If the
  region is larger than the largest measured side, the job measures that side too. The
  error therefore includes the large-scale background structure when that structure
  dominates (see the 182 px rise on 96dd376d58ff0bc0, section 8).
- **Background systematic (owner decision 2026-12-11).** Each region also reports its excess
  against a large-scale background model (`excess_large`), and the systematic
  `background_systematic = |excess - excess_large|`. The UI shows it next to the
  statistical error as a separate number. The two are never combined without a label.
  - Large-scale model: `Background2D` with the phase-1 source mask, box 256 px, but at most
    min(W, H) / 3. If that limit is below 128 px, use a first-order plane fitted to the
    masked sky in its place. The output names the model (`"large_model": "box 256 px"` or
    `"plane"`).
  - Reason: on 2716747e3c5ccceb, 32 px and 16 px models keep only 90 % and 81 % of the
    stream, and models of 128-384 px give 0-10 % more than the median. The level of
    the local background is uncertain by about ±5e-4 MJy/sr, about half the statistical
    error of the stream. One number hides that.
  - Smaller boxes than 64 px are not offered for regions: they remove faint extended light
    (section 4.1 test, reference script `bkg_scale.py`, kept outside the repo).
- Compact-source mask inside a region (default on): pixels more than 4 x the robust pixel
  RMS above a 15 px median filter of the region.
- Each region also reports `finite_fraction` and the number of masked pixels.

### 4.2 Phase 2 acceptance

On 2716747e3c5ccceb with the 9 regions of section 8 (the stream_ridge with control
stream_control_west):

- Each excess agrees with the manual value within 1 error, after the correction for the
  difference of the sky medians (code 0.1958, manual 0.1956 MJy/sr: 2e-4).
- S/N > 3 for stream_ridge, bridge, south_tail, north_loop, south_west_loop and
  north_west_plume; |S/N| < 2 for stream_control_west.
- stream_ridge minus stream_control_west: a positive difference at > 4 sigma (manual
  64 ± 12 e-4 MJy/sr).
- background_systematic of stream_ridge between 1e-4 and 8e-4 MJy/sr (test with a 256 px
  model: 2.3e-4); large_model = "box 256 px" on this render (768 / 3 = 256).
- A render with min(W, H) < 384 px uses the plane, and the output says so.

### 4.3 As built, phase 2 (commit `27a614b`, C240 and API Lambda, 2026-12-11)

Settings to keep:

- Large-scale model: `Background2D` with `exclude_percentile = 50` (as phase 1) and
  `filter_size = 3`. With the photutils default `exclude_percentile = 10`, every 256 px box
  with more than 10 % masked pixels is dropped. With 24.7 % of the sky masked, nearly all
  boxes are dropped, the model is one flat value, and every region gets the same systematic
  (17.3e-4). The systematic also depends on `filter_size`: stream_ridge 1.2e-4 with 1,
  5.9e-4 with 3.
- `local_background`: the mean of the phase-1 block map over the good region pixels. Blocks
  with less than 25 % sky are null. The value is null when all blocks under a region are null
  (bridge, south_tail, north_west_plume on 2716747e3c5ccceb).
- A region with fewer than 100 good pixels gives a per-band status `"failed: ..."`, not a
  400. The 400 checks only the polygon area in pixels.
- `ANALYSIS_VERSION` stays "1": the phase-1 outputs did not change.

Acceptance result on 2716747e3c5ccceb (code sky median 0.19584, +2.4e-4 against the manual
value; values in 1e-4 MJy/sr; deviation in units of the error):

| Region | Code (offset applied) | Manual | Error | Deviation | S/N | Systematic |
|---|---|---|---|---|---|---|
| stream_ridge | 56.3 | 57.8 | 9.3 | -0.16 | 5.81 | 5.9 |
| stream_control_west | -6.6 | -6.4 | 9.3 | -0.02 | -0.97 | 3.2 |
| east_above | 24.1 | 25.1 | 9.1 | -0.11 | - | 5.3 |
| east_below | 14.1 | 14.2 | 9.1 | -0.01 | - | 6.2 |
| bridge | 287.8 | 287.8 | 9.7 | 0.00 | 29.5 | 4.3 |
| south_tail | 648.0 | 651.6 | 10.2 | -0.36 | - | 0.7 |
| south_west_loop | 69.3 | 74.4 | 10.1 | -0.50 | 6.66 | 0.1 |
| north_loop | 101.5 | 101.1 | 9.8 | +0.04 | - | 2.7 |
| north_west_plume | 225.0 | 224.7 | 10.3 | +0.03 | - | 2.7 |

- stream_ridge minus stream_control_west: 62.9 ± 13.1 (4.80 sigma; manual 64 ± 12). Pass.
- All excess values within 0.5 error of the manual values. Pass.
- Systematic of stream_ridge 5.9e-4, inside the 1e-4 to 8e-4 range. Pass. (The 2.3e-4 of the
  design test came from a different source mask and sky median.)
- large_model "box 256 px". Pass.
- 96dd376d58ff0bc0, stream_ridge: 63.6 ± 12.8, systematic 0.5.
- Synthetic test (300 x 360 px, so the plane): a 4e-3 MJy/sr stripe is recovered within 2
  errors.
- A region outside the render, a self-intersecting polygon, a bad name, a control that
  names itself or a missing region, and region 51: each gives 400 with the region name.
- The UI refuses region 21 before it sends.
- The UI keeps the regions for each render key in localStorage. The same regions after a
  reload give the same parameter hash, so the stored result.
- Per region: number of good pixels, mean excess over the background, error (from the
  empty-aperture scatter at that area), S/N, and surface brightness in AB mag/arcsec².
- Compact sources inside a region are masked by default (pixels more than 4 sigma above a
  local 15 px median). The member can turn the mask off.

## 5. Output format (result.json, outline)

Rules for the JSON (the result view needs them):

- Plain values in the units that the `units` object names. No scaled fields such as
  `*_1e4`. Intensities are in MJy/sr, surface brightness in AB mag/arcsec², magnitudes in AB.
- Each measured value with an error also has its error method as a short text (`method`).
  The UI shows it as a footnote.
- Each phase has a status: `"ok"`, `"failed: <text>"`, or `"not run"`. A failed step never
  looks like an empty result.
- One block per band. With more than one band, a `colours` block.

```json
{
  "render": "<key>", "params": {...}, "versions": {"pipeline": "<git sha>", "photutils": "..."},
  "units": {"intensity": "MJy/sr", "sb": "AB mag/arcsec2", "mag": "AB"},
  "status": {"fits": "ok", "phase1": "ok", "phase2": "ok", "phase3": "not run"},
  "bands": {
    "F146": {
      "background": {"median": 0.1956, "range": [-0.0028, 0.0038], "block_px": 64,
                     "block_map": [[...]], "method": "masked median, 64 px blocks"},
      "noise": {"pixel_rms": 0.00548,
                "empty_apertures": [{"area_px": 7800, "sigma_mean": 8.7e-4, "n": 2000}],
                "method": "scatter of random empty apertures (correlated noise included)"},
      "depth": {"point_5sigma": 0.0, "point_5sigma_white_noise": 0.0,
                "sb_1sigma": {"1arcsec": 0.0, "10arcsec": 0.0},
                "method": "empty apertures; white-noise value from the pixel RMS, for comparison"},
      "sources": {"n": 415, "file": "sources.ecsv"},
      "sb_map": {"file": "sb_map.png", "black_mu": 28.5, "white_mu": 21.0, "cmap": "gray_r",
                 "contours": [{"mu": 24, "colour": "#d62728"}, {"mu": 25, "colour": "#ff7f0e"},
                              {"mu": 26, "colour": "#2ca02c"}, {"mu": 27, "colour": "#1f77b4"}]}
    }
  },
  "regions": [{"name": "stream", "band": "F146", "npix": 7713, "finite_fraction": 1.0,
               "excess": 5.78e-3, "error": 8.7e-4, "snr": 6.7, "mu": 26.07,
               "control": "west", "minus_control": {"value": 6.42e-3, "error": 1.21e-3},
               "method": "mean minus background median; error from empty apertures of the same area"}],
  "catalogs": {"status": "not run", "services": {"simbad": "ok", "ned": "failed: 503"}},
  "files": ["result.json", "sb_map.png", "sources.ecsv", "segm.fits"]
}
```

The zero values in the depth block are placeholders.

## 6. Phase 3: catalog context (needs a decision)

A cone search around the render center in SIMBAD, NED (TAP), and Legacy Survey DR10
(tractor + photo-z), cross-matched with the phase-1 sources.

- The egress allowlist of the C240 does not include CDS, NED or NOIRLab. Options: add these
  hosts, or run the queries in the cloud (Lambda).
- The browser is not an option: the site CSP (`connect-src 'self'`) blocks SIMBAD, NED and
  NOIRLab. For the same reason, the SIMBAD pointer of Aladin is blocked today. A CSP change
  would undo the security review work (A4) and send visitor data to third parties.
- The C240 allowlist is a firewall change and needs approval.
- Least work (pipeline review): a small separate Lambda without a VPC (so it has internet
  egress). It runs the cone searches with fallbacks and returns JSON. The worker calls it
  after phase 1 with a direct invoke (one IAM permission on the worker key; the 30 s limit
  of API Gateway does not apply). Alternative: phase 3 runs as its own small cloud step.
- On 2026-12-11 the main CDS host and the NED web search were down; the Harvard SIMBAD
  mirror and NED TAP worked; MAST TAP returned 504. Each service needs a fallback and a
  per-service status in the output.

## 7. Compute: CPU on the C240 (decided)

The owner decided on 2026-12-11: CPU, x86, the C240. No CUDA for this work.

Measured on the Mac (photutils, mostly one core):

| Image | Background | Convolve | Detect | Deblend | Catalog | Total | Sources |
|---|---|---|---|---|---|---|---|
| Render 1280 x 768 | 0.05 s | 0.15 s | 0.06 s | 0.05 s | 0.14 s | 0.45 s | 415 |
| Tiled test 3840 x 3840 | 0.66 s | 2.10 s | 0.67 s | 1.15 s | 0.26 s | 4.8 s | 6234 |

- Input limit: render FITS <= 8192 px a side (skybox `MAX_SIDE_PX`). The worst case,
  8192² x 3 bands, is about 0.8 GB float32 plus the segmentation and background maps: a few
  GB of RAM, and about 25 s per band on one core (scaled from the table). Deblend time
  grows with the source density.
- Single process at first, no tiling across cores: the C240 also runs production Qdrant.
  More cores only with the owner's go.
- The cloud worker runs one job at a time, so an analysis job delays the renders behind
  it. With the 600 s cap and typical runtimes of seconds, that is acceptable.
- The GPUs on big-dumb serve the render daemon, the ColPali replicas, and the chat LLM.
  Analysis jobs there would compete with interactive renders.
- CUDA stays the choice for the classifier plan (U-Net, embeddings).
- Limits: a runtime limit per tier (600 s for members), as for the other job kinds; one
  analysis job at a time per member at first.

## 8. Test cases

Render `2716747e3c5ccceb` (Roman F146, program 1023, 1280 x 768 at 0.055"/px, center
RA 69.22536, Dec -61.81316). Values of the manual analysis on 2026-12-11:

- Masked sky median 0.1956 MJy/sr (22.24 mag/arcsec²).
- Pixel RMS 0.00548 MJy/sr (manual). **Not a reference value:** the manual script took the
  MAD of all finite pixels, sources included, so the value is too high. The code measures
  0.00424 (robust) and 0.00438 (std) on the masked sky; the code value is the reference.
- Background block map range about -28 to +38 (1e-4 MJy/sr) (manual). The high side is the
  halo of LEDA 127174 to the northwest. **Mask-dependent, not a reference value:** the manual
  mask was aggressive (Gaussian sigma 2 px, threshold at median + 1 pixel-RMS of the whole
  image, dilation 6 px, blocks shown only with > 30 % unmasked pixels), so it removed much
  of the halo light. The code gives +88 (+54 with a 20 px dilation).

Phase 1 values of the built code (`7d4d733`, defaults: aperture_min_valid 0.8; mask =
segmentation dilated 5 px; 64 px blocks with >= 25 % sky pixels; about 3 s on the C240):

| Render | Sky median (MJy/sr) | Pixel RMS (robust) | Sources | Point 5σ (AB) | Same, white noise | SB 1σ, 1" / 10" | Block range (1e-4 MJy/sr) |
|---|---|---|---|---|---|---|---|
| 2716747e3c5ccceb | 0.1958 | 0.00424 | 592 | 28.05 | 29.21 | 27.59 / 28.15 | -29.8 .. +88.3 |
| 96dd376d58ff0bc0 | 0.2064 | 0.00454 | 794 | 27.87 | 29.13 | 27.36 / 27.58 | -89.3 .. +120.3 |

Empty-aperture sigma_mean on 96dd376d58ff0bc0 by aperture side (n = 2000 each): 5 px
2.90e-3, 9 px 2.18e-3, 18 px 1.76e-3, 36 px 1.51e-3, 91 px 1.27e-3, 182 px 1.43e-3. The
rise at 182 px is the large-scale background structure (the LEDA 127174 halo). For this
reason its 10" limit (27.58) is shallower than that of 2716747e3c5ccceb (28.15). Such a
rise is a useful warning in the result view: above that scale, the background structure,
not the noise, limits the measurement.

Empty-aperture sigma at 7800 px on 2716747e3c5ccceb: 9.3e-4 (manual: 8.7e-4, +6 %). The
synthetic test passes against the exact value Var(box sum) = sigma0² (s - 2 sigma_k /
sqrt(pi))², within 3.4 %. The edge term matters at s = 16 sigma_k.

Regions (ICRS corners, degrees). Excess over the masked sky median, in 1e-4 MJy/sr:

| Region | Corners | Excess | Error | mu (AB) |
|---|---|---|---|---|
| stream_ridge | [69.242820, -61.811291], [69.234411, -61.811291], [69.234411, -61.811750], [69.242820, -61.811749] | 57.8 | 8.7 | 26.07 |
| stream_control_west | [69.223415, -61.811292], [69.215006, -61.811291], [69.215006, -61.811750], [69.223415, -61.811750] | -6.4 | 8.4 | - |
| east_above | [69.242820, -61.810343], [69.234411, -61.810344], [69.234411, -61.810955], [69.242820, -61.810954] | 25.1 | 7.7 | 26.97 |
| east_below | [69.242821, -61.812177], [69.234411, -61.812177], [69.234412, -61.812789], [69.242821, -61.812788] | 14.2 | 7.1 | 27.59 |
| bridge | [69.231339, -61.812483], [69.229722, -61.812483], [69.229722, -61.814164], [69.231339, -61.814164] | 287.8 | 8.5 | 24.32 |
| south_tail | [69.231340, -61.815539], [69.229884, -61.815539], [69.229884, -61.816837], [69.231340, -61.816837] | 651.6 | 9.4 | 23.44 |
| south_west_loop | [69.226002, -61.814775], [69.224062, -61.814775], [69.224061, -61.815844], [69.226002, -61.815844] | 74.4 | 8.7 | 25.79 |
| north_loop | [69.232147, -61.809428], [69.228589, -61.809428], [69.228589, -61.810115], [69.232147, -61.810115] | 101.1 | 8.6 | 25.46 |
| north_west_plume | [69.228751, -61.810344], [69.227619, -61.810344], [69.227619, -61.811872], [69.228751, -61.811872] | 224.7 | 9.9 | 24.59 |

Acceptance:

- With the same simple background (masked global median) the excess values agree within
  0.5 error. With the 2-D background of phase 1 they can differ by a few 1e-4 MJy/sr; the
  test then checks the sign and S/N > 3 for stream_ridge, bridge, south_tail, north_loop,
  south_west_loop and north_west_plume, and |S/N| < 2 for stream_control_west.
- stream_ridge minus stream_control_west: 64 ± 12 (5.3 sigma) with the simple background.
- Render `96dd376d58ff0bc0` (same field, 1280 x 1024, 93.9 % finite): the job runs, NaN
  pixels are excluded, and the background range includes the LEDA 127174 halo.
- A unit test with a synthetic image: correlated noise (white noise smoothed with a known
  kernel) plus a flat stripe of known surface brightness. The empty-aperture error must
  match the analytic error of the correlated noise within 10 %, and the stripe value must be
  recovered within its error.

Reference script of the manual analysis: kept outside the repo; the method is in
sections 3 and 4.

## 9. Decisions (owner)

1. Access: **decided 2026-12-11: members only.** Anonymous visitors get no Analyze action,
   and a member's analysis of a shared render stays private to that member.
2. Cloud path: **decided 2026-12-11: yes. Both the local API and the public site (via the
   home worker) support analysis jobs.** Result delivery as in section 2.1.
3. Phase 3 egress: open. Allowlist on the C240 or Lambda (the browser is excluded;
   section 6). Phase 1 does not need it.
4. Build order: **decided 2026-12-11: go for phase 1** (local and cloud); phase 1 accepted.
   **Go for phase 2 (regions, local and cloud), 2026-12-11**, with the rules of section 4.1
   and the acceptance of section 4.2.
5. Result delivery on the public site (section 2.1): **decided 2026-12-11: option B**
   (CloudFront route `/members/*` with signed URLs, a key group, the signing key in SSM).
   The existing member FITS downloads move to this route too. The inline summary in
   `GET /api/jobs/{id}` stays. Option A is not built.

## 10. Ownership

- Backend (job kind, `analysis.py` additions, adapter, tests): the pipeline session.
- Sky map UI (an "Analyze" action on a render, the region tool, the result view): the
  sky map session (`roman-imagery-pipeline-b9`).

## 11. Sky map UI (from the sky map review)

**As built, phase 1 (sky map 0.9.0, commit `8d7a3d4`, tag `skymap-v0.9.0`, 2026-12-11):**
local `POST /renders/{key}/analyze` with body `{}`; cloud `{"kind": "analyze", "spec":
{"render": key}}`; default parameters only; the summary from `result.analysis` inline;
same-origin `/members` links only, renewed after 50 min; the SB map placed on the render
WCS (the signed link is loaded once as a `data:` URL). Anonymous visitors see no Analyze
action. The first real member analysis is the owner's acceptance test.

Design (from the review):

- Phase 1 UI: an Analyze action in the same places as the FITS action, the progress text
  (stage names of section 2.2), and the result panel with the SB map overlay (Show/Hide).
- Result view, under the render row in the Renders tab and on the card: background median
  and range; noise (pixel RMS and the empty-aperture sigma at the region areas); depth (the
  empty-aperture value and the white-noise value side by side, with their names; the SB
  1-sigma values); the number of sources with a link to `sources.ecsv`; the region table
  (name, band, npix and finite fraction, excess ± error, S/N, mu, minus control ± error).
  The background range shows next to each excess, as numbers only. No verdict words.
- Several bands: one table per band, plus the colours.
- Phase 2 UI: the region tool (boxes first) with the limits of section 4 checked before it
  sends.
- Help text: the analysis is for members; the result of an analysis of a shared render is
  private to the member.

## 12. Review status

- Sky map session (`roman-imagery-pipeline-b9`), 2026-12-11: comments added (revision 1).
- Pipeline session, 2026-12-11: "feasible as written"; comments added (revision 2). It
  withdrew the point on result fetch from presigned URLs through CORS (section 2.1 note),
  confirmed option A with its limits, and proposed option B (revision 3).
- Owner, 2026-12-11 (in the pipeline session): region limit 50 in the backend, 20 in the UI.
- Owner, 2026-12-11: go for phase 1 (local and cloud, members only, delivery option B).
  Phase 2 and phase 3 wait for a separate go.
