# Roman and JWST Sky

A React web app that shows where the Nancy Grace Roman Space Telescope and the
James Webb Space Telescope point, and where their footprints overlap.

The sky view is Aladin Lite v3. Its core is Rust compiled to WebAssembly, and it
draws with WebGL2. It shows real sky images (HiPS surveys from CDS) at all zoom
levels. The coverage of each telescope is a HEALPix coverage map (MOC), which
Aladin draws on the GPU. The detailed visit footprints are canvas polygons. They
show only when the field of view is less than 25°. The dense outline layers have
lower limits (see "Per-layer zoom limits" under Performance): the overlap regions
and the JWST visits before 2026-09-01 below 3°, the skycells below 5°.

## Orientation

- **The sky follows the zoom.** The base layer is the Mellinger color all-sky
  photo mosaic (about 26 arcsec per pixel): at wide fields you see the real
  Milky Way and the bright stars. Between 40° and 8° the detail image (DSS2
  color by default; 2MASS, Pan-STARRS or AllWISE as options) fades in. Below
  8° only the detail image shows. The panel toggle "Wide-field sky when zoomed
  out" turns the blend off.
- **Constellation lines and names** show above 3°. The data comes from
  d3-celestial (O. Frohn, BSD-3-Clause); the license is in
  `app/public/data/sky/`.
- **The start view** is a 70° globe (orthographic projection) centered on the
  JWST pointing: the current visit, else the next visit on the schedule.
- **Buttons on the map:** "JWST pointing" and "Roman latest" move the view to a
  30° field around that target. "Whole sky" shows an Aitoff map in Galactic
  coordinates, so the Milky Way runs along the middle of the map.
- **Roman programs in the panel:** a click on "Roman <program>" moves the view
  to the largest sky field of that program (the field with the most visits)
  and selects its newest visit. The open list shows every sky field of the
  program (visits within 3° of each other make one field), then the JWST
  programs that overlap it.
- **Labels** mark the JWST pointing ("JWST now" or "JWST next") and the latest
  Roman sky visit.
- At whole-sky scale Aladin draws the coverage maps with coarse HEALPix cells,
  so a coverage patch looks larger than the real footprint. Zoom in for the
  true outline.

## What the app shows

| Layer | Content | Source |
|---|---|---|
| Roman coverage, Roman visit footprints | Union of the 18 detector footprints of each Roman visit (sky exposures only: `WFI_IMAGE`, `WFI_SPECTRAL`) | MAST Roman mission search |
| Roman latest | The newest Roman sky visit in MAST | MAST Roman mission search |
| JWST coverage, JWST visit footprints | All JWST visits since 2026-09-01, plus all-time JWST visits within 30 arcmin of each Roman field | MAST JWST mission search |
| JWST now and next | The visits of the current and the previous weekly schedule | STScI weekly observing schedule |
| Overlap | Intersection of each Roman visit with each JWST visit | Computed by `build_footprints.py` |

## Result on 2026-12-09 (data built 01:48 UTC)

The footprints overlap. The numbers come from `app/public/data/meta.json`.

| Quantity | Value |
|---|---|
| Roman detector images in MAST | 438,869 (all commissioning, 48 programs with sky exposures) |
| Roman sky visits | 6,417, coverage 248.2 deg² |
| JWST visits in the data set | 3,818 (1,097 since 2026-09-01), coverage 3.43 deg² |
| Roman visits that overlap JWST | 3,676 |
| JWST visits that overlap Roman | 2,836 (339 JWST programs) |
| Overlapping visit pairs | 896,311 |
| Shared sky (HEALPix order 12) | 2.08 deg² in 75 one-degree fields |
| Overlap regions with a JWST visit since 2026-09-01 | 471 |

The largest shared fields:

- LMC calibration field (RA 80.5°, Dec −69.5°): Roman 1006, 1008, 1018, 1028,
  1029, 1041; JWST calibration programs (`LMC-CAL-FIELD`,
  `LMC-ASTROMETRIC-FIELD`). Roman 1018 alone has 864 visits there.
- COSMOS (RA 150.1°, Dec +2.2°): Roman 1049 and 1095; 336 JWST targets.
- Orion Nebula (RA 84°, Dec −5°): Roman 1028 and 1083; 162 JWST targets.
- Galactic Center (RA 266.5°, Dec −29°): Roman 1054 (early GBTDS); more than 100
  JWST targets.
- North ecliptic pole, NEXUS field (RA 268.5°, Dec +65°): Roman 1012, 1015,
  1028, 1033, 1034, 1042, 1096; JWST 9263 (NEXUS) observed the field on
  2026-09-27 and 2026-11-26, between the Roman visits of 2026-10-01 to
  2026-12-06.

## Pipeline imagery on the map

On the public site the mosaics come from `/data/hips/` (the C240 publishes
`products/hips` there every 15 min, since 2026-12-11): the release build sets
`VITE_ROMAN_HIPS_URL=./data/hips/` in both workflows. The dev and preview
servers keep the `roman-hips/` proxy to the C240.

The app shows the images of the local pipeline (`src/roman_pipeline`) as HiPS
layers. Aladin draws them at the true sky position, at all zoom levels, above
the detail survey. The panel section "Roman imagery from the pipeline" lists
the products, with a show box, an opacity slider and a "go to" button. Each
product also has an outline (pale yellow) and, at wide fields, a marker.

Data flow:

```
gpu_mosaic (C240 + GPU host) ->  products/mosaics/<prog>/dzi/<name>.json   (sidecar: wcs block)
                                                         <name>_valid.png    (coverage mask, display order)
                                                         <name>_files/       (Deep Zoom tiles)
python -m roman_pipeline.hips mosaic <sidecar>  ->  products/hips/<name>/   (HiPS: properties, Norder*/, Moc.fits, Moc.json, hips.json)
                                                    products/hips/index.json (all hips.json records)
app  ->  ./roman-hips/index.json, ./roman-hips/<name>/...
```

- Tiles: 512 x 512 px, lossy WebP with alpha. Pixels outside the mosaic
  coverage are transparent, so the background survey shows there.
- Deepest order: the finest HiPS order whose pixel is not more than 1.25 times
  finer than the image pixel. Binning 2 (0.11″/px) gives order 12
  (0.1006″/px). Lower orders sample the image binned by 2, 4, ... down to
  order 0.
- `Moc.fits` gives the coverage. Aladin reads it and then requests only the
  covered tiles. Aladin still asks for `Norder3/Allsky.webp` and some order 0
  tiles outside the coverage; these 404 responses are normal.
- The colours are a display stretch (Lupton asinh). They are not photometric.
- When a shown image is in the view and the field of view is below 3°, the app
  hides the coverage fills (MOC layers), so they do not tint the image. The
  visit outlines stay. The panel toggle turns this off.
- Without a product index, the app works as before and the panel says where it
  looked for `index.json`.

Checks on 2026-12-09 (program 1060, 052m38, F213/F158/F062, binning 2):

| Item | Result |
|---|---|
| Build time on the C240 | 81 s: load 33 s, pyramid 6 s, 3,445 tiles 42 s (48 processes) |
| Size | 37 MB (0.51 deg² of coverage) |
| WCS | the sidecar wcs block equals an independent rebuild from the skycell cache |
| Position | the NGC 1316 nucleus is at its SIMBAD position within about 3″ |
| Orientation | NGC 1317 is 6′ north and a little east of NGC 1316, as in the catalog |

Build the HiPS on the C240 (a long run: use a `systemd-run` unit):

```bash
cd ~/roman_imagery_pipeline
.venv/bin/python -m roman_pipeline.hips mosaic /tank/roman/products/mosaics/01060/dzi/r01060_052m38_F213_F158_F062_b2.json
.venv/bin/python -m roman_pipeline.hips index     # index.json again, after a manual change
```

Serve the products to the app. The dev and preview servers forward
`/roman-hips/` to `ROMAN_HIPS_PROXY` (default `http://127.0.0.1:8765`). For a
test, run a static server on the C240 that listens on localhost only, and an
ssh tunnel from the Mac. Open `http://127.0.0.1:5174/#product=<name>` to start
on one product, or `#ra=<deg>&dec=<deg>&fov=<deg>` for a position:

```bash
set -a; . deploy/local.env; set +a     # RP_JUMP, RP_USER, RP_API_HOST (git-ignored; see deploy/local.env.example)
ssh -J "$RP_JUMP" "$RP_USER@$RP_API_HOST" 'cd /tank/roman/products/hips && python3 -m http.server 8765 --bind 127.0.0.1'   # terminal 1
ssh -J "$RP_JUMP" -N -L 8765:127.0.0.1:8765 "$RP_USER@$RP_API_HOST"                                                         # terminal 2
cd skymap/app && npm run dev                                                                                                 # terminal 3
```

The proxy targets come from the shell environment or from `skymap/app/.env.local`
(git-ignored; copy `.env.local.example`). `SKYBOX_API_PROXY` is the render API
(default `http://127.0.0.1:8770`); `ROMAN_HIPS_PROXY` is the HiPS server (default
`http://127.0.0.1:8765`). Restart the dev server after a change to `.env.local`.

API token: `SKYBOX_API_TOKEN` in `.env.local` holds the render API token. The dev
and preview proxy adds it to each `/skybox-api` request as the header
`X-RP-Token`; the browser never gets it. The name has no `VITE_` prefix, so Vite
does not put it into the app, and a build that holds its value stops with an
error (`vite.config.ts`). Empty: the proxy sends no header.

The proxy serves only the app on this machine. It answers 403, and does not
forward, when:

- the caller is not on the loopback address (the servers listen on `127.0.0.1`
  only; do not start them with `--host`),
- a browser request comes from another site: with an `Origin` header, the
  origin must be the app's (`127.0.0.1` or `localhost`, port 5174 or 4174);
  without one, `Sec-Fetch-Site` must be `same-origin` or `none`.

A request with neither header (curl on this machine) passes. Without this rule a
foreign page in the same browser could start a render with a MAST download
through the proxy, because the proxy adds the token.

For a static build that loads the products from another URL, set
`VITE_ROMAN_HIPS_URL` at build time. That server must send CORS headers
(`Access-Control-Allow-Origin`), because Aladin loads the tiles into WebGL.

Tests: `tests/test_hips.py` checks the tile geometry against reproject's HiPS
tile headers and astropy.wcs (reproject is not a project dependency):

```bash
PYTHONPATH=src uv run --no-project --with numpy --with pillow --with astropy \
    --with astropy-healpix --with reproject --with pytest python -m pytest tests/test_hips.py
```

## Panel and map controls

The panel has five tabs. A hidden tab stays mounted, so its data and scroll
position stay. The app keeps the last tab in `localStorage` (`skymap.tab`).

| Tab | Content |
|---|---|
| Find | Object search, recommended datasets, Roman data you can render |
| Imagery | Pipeline mosaics, live tiles, opacity |
| Renders | Region batches and single renders, with links to the PNG and JSON files |
| Coverage | JWST and Roman pointing now, the overlap summary |
| Layers | Layer toggles, detail survey, projection, data sources |

The render settings are on the map, in the bar at the bottom: filters, profile,
MAST download, "Render view" and "Select region". While jobs run, the bar shows
the count; a click opens the Renders tab.

## JWST renders and the compare view

The render API also renders public JWST L3 images (`telescope=jwst`, pipeline
session, 2026-12-09). The output grid depends only on the box and the scale, so
a Roman render and a JWST render of the same box are pixel-aligned.

- Render bar, "Data": Roman, JWST, or Roman + JWST. With Roman + JWST, "Render
  view" sends two jobs with the same box and scale (a pair). Of a pair, only the
  Roman image shows on the map at first; the Renders tab can show the other.
- JWST filters: "Automatic" (the API chooses 3 broad near-infrared filters that
  cover the box, red first, else 1), three NIRCam colour sets, or one filter.
  The Renders tab shows the filters the API used.
- "JWST in view" lists the public JWST images in the view (`GET
  /jwst/coverage`): per filter the covered fraction, the number of images and
  the deepest exposure. A click on a filter selects it. The first call in a new
  area runs a MAST search (16 to 30 s); later calls take about 3 s.
- When both renders of a pair are done, "Compare with JWST" opens the compare
  view over the map: Swipe (a slider), Blink (800 ms) or Side by side.
- JWST jobs run one at a time in a batch. A new area takes about 40 s per
  render (range reads from MAST); a cached area 3 to 5 s.
- Limits: the JWST depth changes between programs, so shallow areas show noise
  in that filter's colour. NIRCam wisps and claws show at the core stretch.
  There is no JWST HiPS layer yet.
- Measured 2026-12-09, COSMOS (RA 150.1°, Dec +2.2°), 2.2′ × 1.9′ at 0.12″/px:
  Roman 19.4 s, JWST 37.9 s (F444W / F200W / F090W, programs 1810, 1837, 5893).
  The stars are at the same pixels in both PNGs.

## Render a region (batch)

"Select region" turns the next drag on the map into a box (Esc cancels). The
app finds the Roman skycells whose centres are in the box (`src/batch.ts`) and
shows a plan card: skycells ready, skycells that need a MAST download, the
number of renders, the pixel size and a time estimate. The planned tiles show
as dotted white boxes.

- Split: one render per skycell (the native unit of the L3 data, 0.055″/px,
  about 5,000 × 5,000 px), or a 10′, 20′ or 30′ grid on the tangent plane at
  the box centre. A grid keeps only the tiles that touch a usable skycell. A
  30′ tile is capped at 8,192 px a side (0.22″/px).
- Usable skycells: with MAST download on, all skycells with every chosen
  filter known; with it off, only the ready skycells.
- Roman filters (on the plan card): only the filter choices with data in the
  box. Each shows the number of skycells it renders ("F146 only · 153 of
  186"). The group "All N skycells" holds the choices that render every
  skycell; "Some skycells" holds the rest, most first. Mixed fields often
  have no choice that fits all skycells (2026-12-09, a 0.6° LMC box: 186
  skycells, best F146 with 153). The choice is the same as the one in the
  render bar.
- Skycell panel: a skycell without the chosen filters shows the choices that
  work ("works with F146 only") and up to 3 "Use …" buttons (filters on the
  C240 first, then the deepest exposure). A button sets the filter choice.
- Limit: 400 renders per batch (the limit of the planned `POST /batch`). With
  Roman + JWST, each tile is 2 renders.
- JWST only: the Roman skycells do not apply, so the tiles are a grid over the
  whole box (10′, 20′ or 30′). Tiles without public JWST images end as "no
  data".
- The app sends one `POST /batch` per telescope (a Roman + JWST batch is two
  server batches with the same tiles, so each pair stays pixel-aligned). The
  Roman skycell split sends the skycell names; the server takes each skycell's
  exact box. The server owns the queue: one work item at a time, 2 tiles in
  parallel, a per-file download lock, and a download budget per batch (100 GB).
  After the budget, the remaining tiles render from local data only; the
  Renders tab says so.
- The app follows each batch with `GET /batch/{id}?wait=60` and updates the
  tile rows. Cancel sends `DELETE /batch/{id}`: queued tiles stop, running
  tiles finish.
- POST bodies take `filters` and `formats` as a JSON list or a comma string
  (fixed on the API 2026-12-09; before, a comma string failed with "give 1 or
  3 filters"). The app sends lists.
- The batch images stay hidden on the map by default. Each is a full-resolution
  PNG in GPU memory; "Show images" shows at most 40. The live tiles show the
  same data at all scales.
- "File list" saves a JSON file with each tile's box, status, PNG URL and
  provenance (JSON) URL.
- "Download zip" (each batch) and "Download all as zip" (top of the Renders
  tab, all finished renders of this page session) save the PNGs, the JSON of
  each (WCS, filters, provenance) and a `manifest.json` (asked and rendered
  box, filters, profile, key). `src/zipdl.ts` with `client-zip`: store only,
  Zip64, 2 renders fetched ahead. Chrome and Edge stream the zip to a file the
  user picks (`showSaveFilePicker`); other browsers get zips of up to 1 GB
  each (`_part-001.zip` …), each with the manifest of its own items (a part
  closes after the item that passes 1 GB). The list empties on a page reload;
  the files stay on the server. Test hook: `window.__zipPartBytes` sets a
  smaller part size. The manifest has one entry per item in `items`.
- "On the server" (end of the Renders tab) lists what the render API has
  stored (`GET /renders`): renders, composites and finished exports, newest
  first, 50 per page. Filters: kind, telescope, skycell, date ("Since"). Each
  row has "Go to", the file links and, for a render, "Show on map" (it joins
  the session list; its full WCS comes from its JSON). "Download all as zip"
  takes every item that matches the filters (a render: PNG, JSON and bands
  file when present; an export: all its files). The list loads after the file
  picker, because the picker needs the click. Measured 2026-12-10: 6 renders
  of one skycell (20 MB) in 1.5 s; the 9 exports (0.8 GB) in 30 s as 3 parts
  of 200 MB (test part size). Until the API maps tokens to owners, the list
  shows everything on the server; then the same call returns only the
  caller's items.
- The skycell list (4 MB) reloads 5 s after a tile that downloaded coadds
  (`jobs[].downloaded > 0`), not after each tile.
- "Stitch" on a finished batch sends `POST /export {batch}`: one seamless
  image of the batch area (one projection and one stretch, no seams).
- Measured 2026-12-09, 4 ready skycells of program 1060 near NGC 1316, no
  download, 0.055″/px: the batch 20.4 s through `POST /batch` (25.1 s before,
  one job at a time from the browser); Stitch 87.2 s for 9,954 × 9,953 px
  (TIFF 115 MB, PNG 71 MB).

## Stitched exports and composites

- The plan card of a region also has "One stitched image": `POST /export` for
  the drawn box, at 0.055″ to 0.88″ per pixel. The card shows the size in
  pixels and checks the API limits (65,536 px a side, 2.2 Gpx). The PNG and the
  FITS file exist only up to 16,384 px a side; above that the export is a
  tiled TIFF only. "FITS too" adds a FITS file with one extension per filter.
- With "Roman + JWST", the export is one image: JWST over Roman at 60 %
  opacity (the export `overlay`).
- The Renders tab lists the exports: stage and time left while they run, then
  the TIFF, PNG, FITS and meta.json links with their sizes. "Show on map" puts
  the PNG on the map with the WCS from meta.json (the same convention as a
  render). Measured: a 10.4′ × 8.0′ box at 0.88″/px (709 × 545 px) in 22 s;
  at 0.055″/px (11,345 × 8,727 px, PNG 54 MB) in 76 s; both show at the
  correct position.
- Aladin cannot show the TIFF. The TIFF is a tiled pyramidal BigTIFF, RGBA,
  row 0 = north; its WCS is in meta.json (`wcs_display`) and in the TIFF
  ImageDescription.
- Compare view, "Overlay": JWST over Roman with an opacity slider (in the
  browser). "Save as PNG" sends `POST /composite {base, top, opacity}` with the
  two render keys and links the PNG (1.5 s for 1,100 × 950 px).
- "Mixed filters" in the render bar (`telescope=mix`): one image from filters
  of both telescopes, each filter from its own telescope, for example
  F444W, F158, F062.

## Render Roman here (skybox)

The pipeline has a render API on the C240 (`src/roman_pipeline/server.py`,
port 8770, owned by the pipeline session; the dev server reaches it at `SKYBOX_API_PROXY`). It renders an RA/Dec
box from the Roman L3 coadds on demand; the GPU part runs on a separate GPU host. The app
(`src/skybox.ts`, "Render view" in the map's render bar):

- The box is the current view (at most 60′ per side), one output pixel per
  screen pixel, never finer than the native 0.055″, each side at most 8,192 px.
- Profile: `core`, `lens`, `ratio`, `lsb` or `detection` (from `GET /profiles`).
  The pipeline's `docs/profiles.md` defines them.
- "Download missing coadds from MAST": the API fetches coadds that are not on
  the C240 (at most 60 coadds or 25 GB per box, else the job fails).
- While the job runs, a dashed green box marks it on the map, and the panel
  shows the stage. When it ends, the PNG shows as an image layer. The panel
  links the PNG and its JSON (request, profile, WCS: the provenance).
- Progress (local API since 2026-12-10, commit 14e6fad). A queued job shows
  its place in the queue. During a MAST download or a partial read, the row
  shows a bar and "3 of 12 coadds · 1.4 GB of 4.2 GB · 38 MB/s · about 1 min
  left", and a warning when the transfer stays below 1 MB/s for 30 s. A batch
  shows the same line for its whole download, and an export shows a bar for its
  blocks. While a job runs, the Renders view lists the MAST transfers of the
  whole server (`GET /downloads`, every 2 s), so that a job that waits for the
  transfer of another job shows why.
  - The long polls send `since=<seq>`: the API answers when the job changes, at
    most once a second, not only at the end. An API without these fields still
    works: the row then shows the API's detail text.
  - The time left is known only for whole-file downloads (the manifest has the
    file sizes). A partial read shows the bytes read and the rate.
- Measured 2026-12-09: a 4.4′ × 3.8′ box on NGC 1316 at 0.24″/px in 2.3 s; a box
  with no Roman data ends in about 2 s with the API's reason.
- The PNG overlay uses the API WCS as delivered: Aladin takes PNG row 0 as the
  top. A test with a box 1′ north of the NGC 1316 nucleus put the nucleus on its
  catalogue position; the flipped WCS put it 2′ too far north.
- Set `VITE_SKYBOX_URL` at build time for another API address. The API's CORS
  rules allow `localhost`, `127.0.0.1` and the origins of the local work network.
  Such a build calls the API directly and cannot send the token: an API with the
  token check answers it with 401.

## Background surveys

The app gives Aladin direct HiPS URLs (`SURVEY_HIPS` in `SkyView.tsx`), not
survey IDs. With an ID, Aladin first asks a MocServer mirror for the URL, and the
mirror `alaskybis.cds.unistra.fr` does not answer from this network (checked
2026-12-09): then the sky does not load.

The URLs start with `./hips-cds/` on the app's own server, not with
`https://alasky.cds.unistra.fr` (user decision, 2026-12-10):

- Public site: CloudFront caches `alasky.cds.unistra.fr` at `/hips-cds/*`
  (infra template, pipeline session). Measured on the live site before the
  change: 44 tile requests to alasky at start-up (6.5 MB, median 762 ms each,
  against 84 ms for a file from CloudFront) and 111 in a tour of 5 zooms. A
  cached tile comes from the nearest CloudFront edge, and the visitor's browser
  does not contact a third party.
- Dev and preview servers: a proxy at the same path (`vite.config.ts`, with
  the same guard as the other proxies). Test: 155 tile requests through
  `/hips-cds/`, none direct to alasky.
- `VITE_CDS_HIPS_URL` at build time sets another base, for example
  `https://alasky.cds.unistra.fr` for a server without that path.
- The CSP has no CDS host since commit 5a7a333 (`csp.txt` and the template
  together). Test before that change: no request went to alasky directly.
- Aladin's Simbad pointer control is off: it queried SIMBAD TAP servers
  (`simbad.cds.unistra.fr` and two mirrors), which the CSP does not allow.
- CDS asks for an acknowledgement; the Sources section of the app names CDS and
  the survey authors.

## Roman image layers in Aladin: rules (from a fixed bug, 2026-12-09)

Around the Roman image layers, Aladin 3.9.5 erased the background survey (DSS)
and, with the sky off, showed grey and transparent bands (36 to 45 % of a 1.4°
view, measured with a red page background behind the canvas). The cause was the
app: it created the HiPS layers with `maxOrder`, `minOrder` and `cooFrame`
options. Aladin then left the layer's sky fraction unset and drew it as an
all-sky layer. Rules now in the code:

- Create a HiPS layer with `name` and `imgFormat` only. Aladin reads the orders,
  the frame and the sky fraction (`moc_sky_fraction`) from `properties`.
- Never remove an image layer and add the same URL again (Aladin draws holes
  after that); hide a layer with opacity 0.
- `hips.py` writes no orders below 4, no Allsky preview and no placeholder
  tiles, and every tile pixel has alpha ≥ 1. These changes were made during the
  search; they are kept because they match the pipeline's dynamic layers.
- With the sky off, the base layer is a uniform black survey
  (`public/data/sky/black-hips`, 108 KB) and the ground behind the canvas is
  black.

## Object search and recommended datasets

- "Find an object" (top of the panel) sends the name to the render API
  (`GET /resolve`): NGC/IC numbers, Messier numbers, common names (Fornax A),
  Harris globular clusters (47 Tuc), HR/HD stars. One match opens directly;
  several matches show as a list. The card gives type, other names, catalogue
  size and magnitude, and the Roman skycells that overlap the object.
  "Render this object" renders a box of 1.6 times the catalogue size (2′ to 60′).
- Catalogued objects in the view (`GET /objects`) show below 3° as labelled
  markers with their catalogue ellipses (layer "Catalogued objects"). The
  skycell card lists the objects of that skycell (`GET /skycell/<name>/objects`).
- Without the render API (the public site), the search, the object layer and
  the skycell card read `/data/catalog/objects.json` (22,504 objects, 1.6 MB on
  the wire), which the C240 publishes every 15 min from the same tables
  (`src/objects.ts`). The app loads it once, at the first need, and only after
  an object call to the API fails. The matching follows the server: the
  normalised name, catalogue ID and aliases, each split at parentheses. A test
  of 19 searches, cones and skycells gave the same answers in both modes. One
  difference: the file holds at most 8 aliases per object, the server indexes
  all.
- Aladin's Simbad pointer control is off (user decision, 2026-12-10): it
  queried SIMBAD servers that the CSP does not allow. The panel's search is the
  object search.
- "Recommended datasets" lists the 18 STScI commissioning datasets (A to R,
  `GET /datasets`), grouped by category, with "go to". STScI notes that the
  mosaics on its pages are illustrations; MAST has the L3 skycells.
- Catalogues: OpenNGC (CC-BY-SA 4.0), Yale Bright Star Catalogue, Harris (2010).
  The extent is the catalogue ellipse, not the real outline; OpenNGC has major
  objects only.
- All API requests go through the dev server's proxy `/skybox-api`, which adds
  the token. The app joins each URL from the API (`/files/...`, `hips/...`) to
  that path. An absolute URL (older API versions) also goes to the proxy, never
  straight to the API host (`apiUrl` in `src/skybox.ts`).
- The live tiles load through the same proxy under the other loopback name
  (`localhost` when the page is on `127.0.0.1`, and the reverse; `tileUrl`).
  Browsers open at most 6 connections per host, so the tiles then do not wait
  behind the API calls and the job long polls (a search waited 14.9 s when both
  shared one host). The tiles load in CORS mode, so the proxy accepts them by
  their `Origin`.

## Live Roman tiles (dynamic HiPS)

The render API serves dynamic HiPS layers (`GET /hips`): tiles rendered on
demand from all Roman L3 data on the pipeline server, one layer per display
profile (`core`, `lens`, `ratio`, `lsb`, `detection`, and one-filter `lsb`).
The panel switch "Live tiles from all Roman data on the pipeline server" (on by
default) shows the chosen profile below 10°, down to the native 0.055″ pixel.
While it is on, the static mosaics are hidden. The first view of a field takes
about half a minute (the server computes the field values once); later tiles
take less than a second.

## Make the data

Run from the project root. The first run takes about 10 minutes. Later runs ask
MAST only for Roman exposures that are newer than the cache.

```bash
uv run --with mocpy --with shapely python -I skymap/build_footprints.py
```

- The script writes the data files to `skymap/app/public/data/`.
- The cache is in `skymap/.cache/` (Roman rows per detector, APT target lists).
- Use `--refresh` to query all Roman rows again.
- Use `--no-horizons` to skip the JPL Horizons positions of moving targets.
- Use `--depth-only` to make only `depth_moc.json` (revisit depth) from the
  visit files already in the output, with no MAST query (about 20 s).
- Use `--groups-only` to make only `jwst_groups.json` (JWST visits grouped by
  program) from `jwst_visits.json`, with no MAST query (about 1 s).
- Use `--roman-split-only` to write `roman_visits.json` (one hull outline per
  visit) and `roman_rings.json` (the detector outlines by visit id) from the
  Roman files already in the output (either format), with no MAST query.

## Run the app

```bash
cd skymap/app
npm install
npm run dev        # development server at http://127.0.0.1:5174/
npm run build      # static build in skymap/app/dist/
npm run preview    # serve the build at http://127.0.0.1:4174/
```

The build is a static folder. Any web server can serve it (`base` is `./`).
The server must serve the CDS sky tiles at `./hips-cds/` (CloudFront on the
public site, a proxy in `vite.config.ts` locally), or the build must set
`VITE_CDS_HIPS_URL` (see "Background surveys"). The browser must support WebGL2. Aladin's usage record to CDS is
off (`log: false`: it sends the page URL and the referrer). The fonts (Inter, Space Grotesk,
JetBrains Mono; SIL Open Font License, `@fontsource`) are in the build, so the
app calls no font service.

### Tour and Help (2026-12-11)

- At the first visit, a line under the title offers "Take the tour" or "Not now"
  (it does not start by itself); the answer is kept in this browser
  (`localStorage` `skymap.tour.offered`), then "Tour" stays under the title.
- The tour (`src/Tour.tsx`, no library) has up to 10 steps: the map, the
  colours, Find, a click for details (at Fornax A), the jump buttons, Layers,
  Coverage, the render bar, member sign-in and Help. Each step draws a ring
  around its part of the app and a card beside it (Back, Next, Close; the arrow
  keys and Esc work); some steps open a tab or move the map. A part that is not
  on the page (the render bar while rendering is closed, the sign-in in a build
  without login) is left out.
- The Help tab has short topics that open one at a time (what the map shows,
  move and zoom, find, click for details, layers and colours, render a view,
  members, data and credits) and a button that starts the tour. The render
  topic follows the mode (public, member or local, or closed).
- Six tabs fit a 400 px panel; on a narrower panel the tab row scrolls
  sideways (`flex-shrink: 0` keeps its height in the panel column).
- Rendering tour (6 steps: filters, profile, MAST download (not in public
  mode), Render view, the data in a skycell at Fornax A, the Renders tab): from
  Help ("Rendering tour") or the "?" at the end of the render bar. The Help tab
  also explains rendering step by step for the current mode, the Roman filters
  (centre wavelengths), the colour profiles (each preset's own description from
  `/profiles` or `profiles.json`), the data in a skycell, the public limits and
  members' cloud jobs.

### Hide layers and quick views (2026-12-11)

- "Hide layers" (with the map buttons at the top right) turns off all
  outlines, coverage maps and markers, the coordinate grid, the legend and the
  render boxes; the background sky and all imagery stay. "Show layers" brings
  back exactly the layers that were on before. A change in the Layers tab ends
  the hidden state.
- Quick views at the top of the Layers tab: Everything, Imagery only, Roman,
  JWST, Overlap, Revisit depth. Each sets the overlay layers only (the imagery
  layer and the JWST display choices stay); the active one is marked. "Save
  this view" keeps the current overlay layers under a name in this browser
  (`localStorage` `skymap.layerViews`); × deletes it.
- Test: hide and show restored the exact layer set; each quick view set its
  layers and was marked; a saved view was stored, applied and deleted; a layer
  change while hidden ended the hidden state; no page errors.
- The map buttons and the legend are one column (`.map-right`), so the legend
  starts below the last button. (0.6.0 had a fixed legend top of 232 px, and
  the sixth button, "Hide layers", ran under it.)

### Shared renders (2026-12-11)

All visitors see every finished render (member, public and admin): the C240
publishes the catalogue `/data/catalog/renders.json` (`{"version": 1,
"updated", "renders": [...]}`, oldest first, `Cache-Control: public,
max-age=60`). An entry has `key`, `png` and `json` (site paths under
`data/skybox/`), `telescope`, `filters`, `profile`, `ra`, `dec`, `w`, `h`
(arcmin), `scale` (″/px), `created` and, for a public render, `expires` (epoch
seconds; the files go after 30 days). It has no owner or worker data.

- `src/gallery.ts` reads the file at the start and every 5 min, keeps the
  valid entries, and leaves out the expired ones (the copy can be 60 s old).
  A 403, 404 or non-JSON answer gives an empty list.
- Layer "Shared renders" (on by default; in the Everything and Roman quick
  views): a violet outline per render, and a marker above 0.25° fov. A click
  selects the render: its card has the image size, the box, the times, Show
  image / Hide image and PNG.
- The Renders tab lists the shared renders, newest first (20 at a time), with
  Go to, Show image, PNG and JSON. The tab now shows for all visitors when the
  catalogue has entries, also where rendering is closed.
- Show image reads the render's JSON for the WCS and adds a render row for the
  map only (`sharedOn`, merged with this browser's renders in `mapRenders`;
  not in the render list or its zip). A render that is already in this
  browser's list is not added twice.
- Only the renders of the site (member and public cloud jobs, which the home
  worker uploads) are shared; renders made directly against the C240 API are
  not. The Help says "Each finished render on this site is shared with all
  visitors" (not in local mode), and has a "Shared renders" topic. The public daily cap in the Help is 1,000 (stack parameter
  `PublicJobsPerDay`).
- Dev server: with `CLOUD_API_PROXY` set, `/data/catalog/renders.json` and
  `/data/skybox/` go to the site (public files, no token).
- Test (dev server, live catalogue of 25): 25 outlines; 20 rows and "Show more
  (5)"; the card from a row; Show image loaded the PNG as one image layer,
  Hide image removed it; the layer switch hid the outlines; no page errors.

### Security review fixes (2026-12-11)

From the post-deploy security review (no Critical or High in the app):

- B1: the sign-in state and the PKCE verifier are in `sessionStorage`
  (`stateStore` in `src/auth.ts`); the library default was `localStorage`.
- B2: a shared render is kept only when `png` and `json` are
  `data/skybox/<16 hex>.png|json` (`src/gallery.ts`), so the catalogue cannot
  give a link to another host or scheme. A cloud job file must be a plain path
  under `data/` (`auth.isSiteFile`); otherwise the row shows an error.
- B3: a sign-in error shows a fixed text for each OAuth error code
  (`SIGNIN_ERRORS`), never the `error_description` of the URL.
- For refresh token rotation (A10, API session): `cloudFetch` renews the
  tokens once at a time per tab (`renewOnce`): parallel job polls share one
  renewal, and a call that gets a 401 after another call has renewed uses the
  new token. The library's own renewal before expiry is separate; the pool's
  rotation grace period must cover an overlap with it. oidc-client-ts keeps
  a new refresh token from the refresh answer (`_useRefreshToken`).
- Not changed (Info): the console globals (`window.aladin`, `__skyPerf`,
  `__skyPick`, `__zipPartBytes`), `?outlines=all`, the Aladin context menu, no
  nonce (PKCE and state protect the code flow).
- The CDS path filter on `/hips-cds/*` (API session, CloudFront; live since
  `2919810`) permits the five survey bases in `SURVEY_HIPS` (`src/SkyView.tsx`) and their
  `properties`, `Moc.fits`, `Norder*/Allsky.*` and `Norder*/Dir*/Npix*.*` only.
  A change of the survey list needs the filter change in the same release.
- Test: path rules on good and bad values (other host, `//`, `javascript:`,
  `..`, query); 25 of 25 live entries pass; a crafted `?error_description`
  did not show; the sign-in request has an S256 challenge and a state, and
  the state is in `sessionStorage` only.
- Test (2026-12-11): all 10 steps with the card inside the window and the
  ring on its part; Esc closes; the offer becomes "Tour"; no page errors.

### FITS of a render (2026-12-11)

A FITS button on each finished render (the own render rows, the stored
renders list, the shared renders list and the shared render card) gives the
science values of the render: float32 in MJy/sr on the render's own pixel
grid and WCS (north up, TAN, row 0 = south), one image extension per filter
(`EXTNAME` = filter), header `RENDKEY`; no stretch, no hole filling (NaN).
Backend: commit `bbff188` (pipeline session).

- Local API (`src/fits.ts`, `skybox.startRenderFits`): `POST
  /renders/{key}/fits` starts a job; the app follows `GET /jobs/{id}` and
  links `/files/<key>.fits` (`application/fits`). A second request answers at
  once (`cached`). 404 "no such render on this host": the row says so.
- Site, signed-in members: a cloud job `{"kind": "export", "spec":
  {"render": key}}`; it counts toward `jobs_per_day` and `active_jobs`. The
  result file URL is presigned (S3, 15 minutes; `application/fits`, so a
  click downloads it as `<key>.fits`). It is
  an `https` link that the browser opens; the app never loads it, so the CSP
  needs no change. After 10 minutes the button asks the same job again
  (`GET /api/jobs/{id}`) for a new link; it starts no second job. A failed
  job starts a new job at the next click.
- Anonymous visitors get no FITS button (public jobs are skybox only).
- The state is per render key and outside React (`useSyncExternalStore`):
  the row and the card of one render show one state, and a job continues when
  its row leaves the page. A click while a job runs does nothing.
- Test (dev server, local API): the shared row of `2716747e3c5ccceb` gave
  `FITS (4 MB)` -> `/skybox-api/files/2716747e3c5ccceb.fits`; the card
  showed the same link. Member path with mocked `/api/jobs` answers: queue
  and progress text, done link, 404 text, failed job then a new job, new
  link from the same job after 10 minutes; one POST per click.

### Analysis of a render, phase 1 (2026-12-11)

An Analyze action next to FITS (same places; members and local only) runs
the phase-1 analysis of `docs/analysis-design.md` on the render's science
FITS: background and range, pixel noise, empty-aperture noise, depth, a
source list, colours (more than one filter) and a surface-brightness (SB)
map. Backend: commit `7d4d733` (pipeline session).

- `src/analysis.ts`: per render key outside React, as `src/fits.ts`. Local:
  `POST /renders/{key}/analyze` (body `{}`, default parameters), follow
  `GET /jobs/{id}`; `result.analysis` inline and `result.files` under
  `/files/analysis/<key>/<hash>/`. Site: cloud job `{"kind": "analyze",
  "spec": {"render": key}}` (label `Analyze <key>`); `result.analysis`
  inline; `result.files[].url` are signed root-relative `/members/...` links
  (1 hour; each GET of the job makes new ones). The app accepts only
  same-origin links and renews them from the same job after 50 minutes. A
  429 text (one analysis at a time) shows as it is.
- The result panel (under the row and on the shared card) shows numbers with
  units; the method texts and versions are under "Methods"; a step whose
  status is not "ok" or "not run" shows as a warning. No verdict words.
- SB map on the map: the PNG has the render's pixel grid, so it is an image
  layer on the render's WCS (from `/files/<key>.json` locally, from
  `data/skybox/<key>.json` on the site), through the export image layers of
  `SkyView`. A signed link is loaded once as a `data:` URL: the layer can then
  be added again with a count (`;v=n` in the media type) without a change to
  the signed query (CloudFront refuses an added `v=` parameter).
- Layer order fix: a survey (detail sky, pipeline mosaic, live tiles) that
  Aladin adds after an image layer drew over it. `surveyBelowImages` moves
  such a survey below the `skybox:` and `export:` layers when Aladin has
  added it. Seen with an SB map shown at a wide view before the first zoom-in;
  the same applied to a shared render image.
- FITS links: since `7d4d733` member FITS links are also signed `/members/...`
  links of 1 hour; `src/fits.ts` now renews after 50 minutes (was 10). The
  dev proxy has `/members` to the site (`CLOUD_API_PROXY`).
- `.render-actions` wraps (a row has up to seven actions).
- 0.9.1: download links "SB figure (PNG)" (`sb_figure.png`, backend `84c84a2`:
  colour bar, contour labels, scale bar, N/E arrows, title; a download only,
  never a map layer, because it has margins) and "SB map (overlay PNG)"
  (`sb_map.png`, the map layer). A link shows when the result has the file;
  an old result gets the figure at its next Analyze request (stage `figure`).
- Test (dev server, local API): the shared row of `2716747e3c5ccceb` gave the
  full panel (background 0.1958 MJy/sr, 592 sources, 6 aperture sizes) and
  the SB map on the render box. Member path with mocked `/api/jobs` and
  `/members` answers: queue and progress text, done, SB map as a data URL
  (shown, hidden, shown again with `;v=1`), signed query unchanged, 429 text.

### Analysis regions, phase 2 (2026-12-12)

Region tool of `docs/analysis-design.md` sections 4, 4.1 and 11 (backend
`27a614b`): boxes with RA/Dec edges, measured against the sky median of the
render.

- `src/regions.ts`: the regions of each render key in localStorage
  (`skymap.regions.v1.<key>`); the server's checks ported (names
  `[A-Za-z0-9_ -]{1,40}` and unique, 3 to 64 vertices, control = another
  region, inside the render pixel grid via the render's TAN WCS, simple
  polygon, area at least 100 px) plus the UI limit of 20 regions. A list with
  a problem cannot be sent; the row shows the text.
- Entry: "Draw a box" (the map's drag tool; the drawn corners become a box
  with the RA/Dec extent of the corners), "Add a box" (a tenth of the render
  at its centre), typed RA/Dec edges (6 decimals), and JSON import/export of
  the same `regions` array as the job spec. An imported polygon that is not a
  box keeps its vertices (edit it as JSON).
- Job: `regions` in the local POST body and in the cloud spec; the server
  reuses the stored phase-1 result. While it runs, the earlier result stays on
  show. A 400 `{"error", "region"}` or a job error with `error_region` marks
  that row; the earlier result stays.
- Result: per band a table in 1e-4 MJy/sr: excess ± statistical error, the
  background systematic as its own column (never added), S/N, mu, local
  background, good pixels; a second table for region minus control; the
  method text and the large-scale model in the footnote.
- Map: the regions of the open result panels in cyan with their names;
  control regions dashed.
- Test (dev server, local API): the 9 regions of section 8 imported as JSON
  gave the stored result (`cached: true`, so the same parameter hash as the
  pipeline session's run) with its values (stream_ridge 53.9 ± 9.3, ridge
  minus control 62.9 ± 13.1, 4.8 sigma); 21 regions: the 21st is marked and
  Measure is off; a region outside the render: server 400, row marked, result
  kept; a drawn box became a region with RA/Dec edges. Member path with
  mocked `/api/jobs`: 400 with region, job error with `error_region`, success.

### Targets, phase T1 (2026-12-12)

UI of `docs/targets-design.md` section 13 for the T1 backend (`0c34bf0`,
vocabulary 1.0 in `a6dc04d`, `analysis_id` in `d56dca4`). Members and the
local API only: the public snapshot for signed-out visitors is phase T1b.

- `src/targets.ts`: the API calls (local `/skybox-api/targets...` through the
  proxy; site `/api/targets...` with the access token), the store, and the
  polygon checks of section 10.3 ported from `cloud/skygeom.py` (3 to 64
  vertices, 0.5° from the centre on the tangent plane at the vertex mean,
  simple, at least 1 arcsec²). Writes of this tab go into the list at once
  (the list index lags about 1 s).
- `src/TargetPanel.tsx` (not `Targets.tsx`: macOS file names ignore case, and
  `targets.ts` exists): the Targets tab with the filter (group, status, made
  by, class), "Mark target" (a click on the map gives a point, a drag gives a
  4-corner area), the new-target form, the target panel (classification,
  links, archive checks, timeline with notes) and "Attach to target" in an
  analysis result.
- Rights come only from the flags in each answer (`can_edit`, `can_note`,
  `can_link`, `can_hide`, `can_close`, and `can_remove` on a link); the UI
  shows only the controls that the API allows. An admin on another member's
  target gets Close (with a reason) only.
- Licence: before the first write the panel asks the member once to accept
  CC BY 4.0 (`PUT /targets/me`); a 403 `licence_required` shows the form
  again. Every target view shows the status, "not peer reviewed", that the
  designation is internal, and the licence.
- A stale edit (409) puts the current values on show and asks for the change
  again.
- Attach: `?render=<key>`, and `?poly=` with the render corners when the API
  does not know the render (404). The links are the render and, with an
  `analysis_id`, the analysis (with the chosen region). A new target from a
  region uses the region's sky polygon; without a region, the render centre.
  Older cloud results without `analysis_id` link the render only.
- Map: a marker per target, colour and shape by group (extragalactic
  `#f2685f` circle, galactic `#9d8cf5` rhomb, artefact `#8f9bb0` cross; the
  two object colours pass the dataviz palette checks on the grey and the
  black sky; the artefact grey is neutral on purpose), the outline of an area
  target, closed targets dashed; a click opens the target. The legend lists
  the groups on show.
- Test (dev server): the vocabulary from the real local API; all other target
  calls mocked, because the local API writes as the owner and a licence
  acceptance or a target there would be real and permanent. Point and box
  marks, licence, create, edit with a 409 first, note, manual check, attach
  from a real local analysis (links `render 2716747e3c5ccceb` and
  `analysis 2716747e3c5ccceb/4bd3c4048c0f`). Member mode with mocked `/api`:
  the tab shows and the calls carry the token; signed out: no tab, no calls.

### Targets for signed-out visitors, phase T1b (2026-12-12)

Read-only Targets tab from the public snapshot (backend `b945ee4`), which the
site publishes every 5 minutes under `/data/catalog/targets/` (Cache-Control
60 s, so a change shows within about 6 minutes).

- Mode `public` in `src/targets.ts`: `index.json` (the signed-out
  `?visible=1` answer) for the list and the map, `t/<id>.json` (the signed-out
  `GET /targets/{id}` answer) for the panel. No `/api/targets` call. A target
  id that is not in the snapshot (S3 answers 403) shows "not in the public
  list". The requests revalidate (`cache: 'no-cache'`).
- Vocabulary: the API route is for members only, so public mode bundles the
  server's file `src/roman_pipeline/cloud/targets_vocab.json` (repo root) at
  build time (`?raw` import). The dev server allows that one file
  (`server.fs.allow`), and the skymap CI runs when it changes. Codes are never
  renamed or removed (D3); a new code shows as its code until the next app
  release.
- The list shows the snapshot's notice, the licence link, the attribution
  (contributor ids only), the publish time, and download links for
  `targets.csv` and `targets.vot`; the panel repeats the notice, licence and
  attribution of that target's file. No write controls: Mark target, the
  "Made by" filter and Attach to target show only for members and the local
  API, and the flags in the snapshot are all false.
- Link images (T2, backend `6d48b67`): each link with a `thumb_url` shows a
  56 px thumbnail (512 px file, lazy) that opens `full_url`, else the
  thumbnail. Site paths resolve against the app's address; local paths
  (`/files/...`) go through the local API proxy; other addresses are not
  loaded (`linkImage` in `src/targets.ts`). The panel shows 8 links, then
  "Show all N links".
- Dev server: `/data/catalog/targets` goes to the site (`CLOUD_API_PROXY`).
- Tabs: with 7 tabs the last one ("Help") was cut off in the 400 px panel;
  the tab padding is now 4 px (bar 11 px), which leaves 26 px free.
- Test (dev server): signed out with a mocked snapshot (list, filters, panel
  with a hidden note, links, downloads, a missing record, no write controls,
  only snapshot calls); signed out against the live snapshot (read only; the
  first real target shows with its notice and attribution, and its 23
  automatic links with all 23 thumbnails loaded); member and local
  modes as in T1 (all writes mocked).

### Target dossier, table export and analysis values, phase T3 (2026-12-14)

Uses the backend's T3 routes (0bb2625). Members and the local API only; signed-out visitors keep the
snapshot's `targets.csv` and `targets.vot`.

- **Dossier** (target panel: "Dossier" for HTML, "JSON"). Site: `GET /api/targets/{id}/dossier.html|json`
  answers `{url, filename, bytes}`; the app saves the same-origin file under
  `/data/catalog/targets/dossier/` (S3 sends it as an attachment). The app accepts only that path. Local API:
  `GET /targets/{id}/dossier.html|json` answers the file itself. The dossier is the public view: hidden-note
  text is never in it.
- **Table export** (list: "CSV", "VOTable" for members): `GET /api/targets/export?format=csv|votable`
  (local `/targets/export`), all targets as they are now. The snapshot files can be about 6 minutes old.
- The app saves a file under the server's name only if the name is plain (letters, digits, `_ . + -`);
  else it uses `targets.csv`, `targets.vot` or `<id>.<ext>`.
- **Measured values** on analysis links ("numbers"; also in the snapshot, so signed-out visitors see them): a
  closed section with one column per band (sky, pixel RMS, 5σ point depth, 1σ surface-brightness depths,
  sources) and the regions (excess ± error, SNR, μ, minus control). A link to one region shows only that
  region. A manual link made on the site has values only if the C240 also linked that analysis.
- Test (mocked, member and local): the downloads keep their names, an unsafe name falls back, an API error
  shows in the panel, and the tables fit the 400 px panel.
- Fix (found in the 0.12.0 live check): the target mode is set only after the health answer. Before, the
  app started in local mode, and a signed-out visit sent 3 target calls to the local routes, which the site
  refused (403), before it changed to public mode.

### Candidates: the public candidate list (2026-12-14)

The second view of the Targets tab ("Registry" | "Candidates"); spec `docs/classifier-design.md` 9.2 (decision
C6). Read only, for all visitors. Code: `src/candidates.ts` (data), `src/CandidatePanel.tsx` (view).

- Files: `/data/catalog/candidates/releases.json` (`{releases: [{name, date, status, reason}]}`; status
  current, superseded, withdrawn, or draft locally) and `<release>/index.json`, `candidates.csv`, `img/*.png`.
  The app loads releases.json when the view opens first (no load at start-up), with `cache: no-cache`; the
  release files are immutable, so the normal browser cache applies. A 403 or 404 for releases.json shows
  "No candidate list is published yet."
- Default: the current release. With no current release the selector shows "Choose a release", and the map
  shows no markers. A withdrawn release shows its reason, and has no "Make target".
- Input checks: release names `cand-…` only; image paths `img/<name>.png` only; rows without finite RA, Dec
  and rank are dropped.
- Every view shows "Automatic ranking, not reviewed, not a classification." and the release footer:
  release, date, program, filter, versions, the CC BY 4.0 licence of the list, and the credits. Each label
  shows its source catalogue, tier, separation, and the source's own terms: `label_terms` attribution
  and licence, for example "ESA/Gaia/DPAC, CC BY-NC 3.0 IGO" (the licence alone when there is no
  attribution).
- `release_notes` (the known limits of a release) show under the not-reviewed notice. `marks.near_star` null
  shows as "Near a star: not computed in this release" (the index's `near_star` text), never as "no".
- Candidate panel: the 224 px cutout and the full-resolution crop (click opens full size; north up, east
  left), position, magnitude, rank and bin percentile, radius, marks, skycell, MAST file, the object id with
  its detection version.
- List rows show the ICRS position; a click opens the candidate and goes to its position (field of view
  12 radii, at least 36″), the same as a target row.
- Map: one marker catalogue (triangle, `#c8f05a`, label `#rank`), "Show candidates on the map", legend line
  "Candidates (not reviewed)". A click on a marker opens the candidate.
- "Make target" (members, local API): a registry draft with the source
  `{"kind": "candidate", release, ra, dec, skycell, mast_file}`. It needs the backend's candidate source
  kind on the API that the app uses. Without it, the API refuses the save, and the form shows the error.
- Dev proxy: `/data/catalog/candidates` to the site, as the target snapshot.
- Test (mocked; the backend's sample folder served for any release name): current release, member Make
  target (POST body checked), no current release with a withdrawn one, not published, bad release names.

### Member login (Phase 1c, first step: 2026-12-11)

Members sign in with Cognito's hosted pages (password and TOTP; `docs/login-and-mfa.md`).
The app (`src/auth.ts`, library `oidc-client-ts` 3.5.0, Apache-2.0):

- "Member sign-in" under the title starts the OpenID Connect code flow with PKCE
  (S256). The return (`?code=…&state=…`) is finished in `main.tsx` before the app
  starts: the code is exchanged, the address bar is cleaned and the view
  (`#ra=…&dec=…&fov=…`) that the sign-in carried comes back. A failed return
  shows "Sign-in failed: …".
- The token request goes to `./oauth2/token`, and the sign-out revokes the
  refresh token at `./oauth2/revoke`: CloudFront (and the dev and preview
  servers) pass both paths to the login domain. Thus the CSP needs no login host,
  and the site domain stays out of the repo. The sign-in and `/logout` pages are
  normal navigations to the login domain.
- Tokens are in `sessionStorage` (the session ends with the tab); the refresh
  token renews them (no iframe). An API call that gets 401 renews once and
  repeats once; then the member must sign in again.
- Signed in: the e-mail and the groups (`cognito:groups`, display only), "Sign
  out", and in the Renders tab the tier and its limits as the API sees them
  (`GET /api/me`; an account in no group sees "not in a member group yet") and
  the member's cloud jobs (`GET /api/jobs`, read-only; the API no longer sends
  the `worker` field to members). In public mode the Renders tab
  shows only this list. Submitting cloud jobs is the next step.
- The library loads only at a sign-in, at the return, or when the tab already
  has a session: visitors who do not sign in load nothing more.
- Config at build time: `VITE_AUTH_CLIENT_ID`, `VITE_AUTH_ISSUER` and
  `VITE_AUTH_LOGIN_URL` (GitHub repository variables for the CI builds,
  `.env.local` locally; see `.env.local.example`). Without them the app shows
  no sign-in. The dev server proxies `/api` to `CLOUD_API_PROXY`, the site
  address (the API's own execute-api address is off: only CloudFront and WAF
  reach the API).
- Local login test: open `http://localhost:5174/` (the callback URL), not
  `127.0.0.1`.
- Tests (2026-12-11): through the dev proxy, a wrong code gives
  `{"error":"invalid_grant"}` and `/api/jobs` without a token gives 401. With
  simulated Cognito and API answers in the browser: the token request carries the
  code and the PKCE verifier; the view comes back; the jobs call carries the
  access token; sign-out revokes, deletes the tokens and goes to `/logout` with
  `client_id` and `logout_uri`. A real sign-in needs a member account.

### Cloud renders for members (Phase 1c, second step: 2026-12-11)

Cloud mode: no local render API (public mode) and a signed-in member.

- The render bar shows (data, filters, profile, MAST download, "Render view").
  "Render view" sends a `skybox` job to `POST /api/jobs` with the box, scale,
  telescope, filters, profile and `fetch`; the API checks it against the
  member's limits (an error such as a daily limit shows in the row). The home
  worker runs it; the app polls `GET /api/jobs/{id}` (5 s while it waits,
  2.5 s while it runs) and shows the stage. A finished render's PNG and JSON
  come from `data/skybox/` on the site (CloudFront), and the image shows on the
  map as a local render does; "Render this object" and "Render this skycell"
  in the cards work the same way.
- "Select region" (batches) and "JWST in view" need the local API and do not
  show in cloud mode; region batches in the cloud are a later step.
- The bar warns when the home worker is offline (`GET /api/health`, public,
  every 60 s): jobs then wait in the queue.
- Progress (since the API's fb4ebd0): a running cloud job has `progress` (the
  local fields; the worker writes it at most every 10 s), and a waiting job its
  estimated `queue_position`. The rows and the "Cloud jobs" list show the same
  bar and text as the local rows; batch jobs count "tiles".
- "Cloud jobs" in the Renders tab refreshes every 10 s while a job waits or
  runs, and after each new job. "Show on map" puts a finished render of an
  earlier visit on the map; "Cancel" stops a waiting or running job.
- `apiUrl` keeps a URL on the site's own origin as it is (the cloud files);
  other absolute URLs still go through the local API proxy.
- Locally (with the API) nothing changes: the render bar uses the C240 API.
- Test with simulated answers in public mode (2026-12-11): sign-in, the bar
  with "Render view" only, the job request with the full spec, two polls to
  "done", the PNG from `data/skybox/` on the map, no page errors. A real cloud
  render needs a member and the home worker.

### Public renders (anonymous; app ready 2026-12-11, opens after the region lock)

The API (pipeline session) decides; the app follows `GET /api/health`
`"public": "open" | "busy" | "closed"` (every 60 s on the public site).

- Closed (until the region lock is live, or by the admin switch): as before,
  no render bar for visitors.
- Open: visitors get the render bar without the MAST-download switch
  ("Render view" only; no region batches, no JWST check). "Render view"
  sends `POST /api/public/jobs` with the box, scale, telescope, filters and
  profile (no `fetch`: the server uses local data only). The answer carries a
  job token; the app keeps it in the row (this tab's memory only) and sends it
  as `X-Job-Token` when it polls `GET /api/public/jobs/{id}`. Queue place,
  progress and the image on the map work as for members. The Renders tab says
  that public renders use the data on the pipeline server, run when it has free
  time (members first) and stay available for 30 days.
- Busy (public queue full or daily total reached): the button waits, and the
  bar says so.
- Roman only: in public mode the bar has no data choice (the API refuses
  JWST and mixed jobs from visitors); the member and local choice stays.
- Local coverage: the app loads `/data/catalog/local_cells.json` (1,611
  cells, 97 kB, published by the C240) once in public mode and checks the view
  every second with the API's rule (a local cell of a chosen filter overlaps the
  box: centre distance at most the half-diagonal plus the cell radius). Outside,
  "Render view" is disabled and the bar says "No public data in this view."
  Test: Fornax field enabled, an empty area disabled, back enabled.
- A 429 shows its reason and the wait time ("the limit of public renders from
  your address is reached; try again in 20 min"); a box without local data
  shows the API's 400 text.
- CloudFront's WAF answers on `/api/*` in plain text, not JSON: 403 "This
  service is not available in your region." (region lock), 429 "Too many
  requests. Please try again later." (300 requests per 5 min per IP), 503
  "Temporarily unavailable. Please try again later." (circuit breaker).
  `readAnswer` in `src/auth.ts` shows these texts as they are, for members and
  for public jobs; only a JSON 403 from the API means "not in a member group".
  A 503 on `/api/health` counts as public rendering closed.
- Server rules (API): 5 submits per hour per IP, 100 public renders per day,
  20 waiting at most, 5 min per job, skybox only, local data only, results
  kept 30 days; members keep priority.
- Test with simulated answers (2026-12-11): open (the request without
  `fetch`, the token header on the polls, the image on the map), a 429 with
  its wait time, busy (button off), closed (no bar, no Renders tab); no page
  errors.

### No crawling, no indexing

The public site asks all crawlers not to crawl or index it, and not to use its
content for AI training (user decision, 2026-12-10). Three layers:

- `public/robots.txt` (in the build, at the site root): `Disallow: /` for all
  user agents, and the main AI and data crawlers by name.
- `<meta name="robots" content="noindex, nofollow">` in `index.html`.
- The CloudFront header `X-Robots-Tag: noindex, nofollow` (infra template,
  pipeline session).

robots.txt has no domain name: the repo is public.

Link previews (user decision, 2026-12-11): a group in robots.txt lets the named
link-preview bots (X/Twitter, Facebook, LinkedIn, Slack, Discord, WhatsApp,
Telegram) read the start page (`/`) and `/og-image.jpg` only; everything else
stays disallowed for them, and all other bots stay blocked. `index.html` has the
Open Graph and X tags; `og:image` must be an absolute URL, so the build writes
the site address from `SITE_URL` (a GitHub repository variable, read by
`linkPreview` in `vite.config.ts`; without it the URL is relative and there is
no `og:url`). The image (1200 × 630, 95 kB) is our own Roman WFI render of
Fornax A (NGC 1316) with JWST program outlines, the background survey off, so it
holds no third-party image rights.

### Content-Security-Policy

`skymap/app/csp.txt` holds the policy of the public site, on one line. The
CloudFront security headers policy uses the same value (stack parameter
`SiteContentSecurityPolicy`). `npm run preview` sends it too, plus the two
loopback origins of the live tiles, so a change that breaks the policy shows
as a console violation before a release.

| Source | Why |
|---|---|
| `script-src 'wasm-unsafe-eval'` | Aladin compiles its WebAssembly. No `unsafe-eval`, no `unsafe-inline` for scripts. |
| `connect-src data:` | Aladin loads its `.wasm` from a `data:` URL. |
| `worker-src blob:` | Aladin starts a worker from a blob. |
| `img-src data:` | The favicon is a `data:` SVG. |
| `style-src 'unsafe-inline'` | React style attributes and Aladin's own styles. |

The policy has no external host (since 2026-12-10, commit 5a7a333): the CDS sky
tiles come from `./hips-cds/` on the site's own address. A build with
`VITE_CDS_HIPS_URL` set to an external base needs that host in `img-src` and
`connect-src`.

Font files stay separate files in the build (`assetsInlineLimit`), because
`font-src` allows only `'self'`. When the app gets a new external host, add it
to `csp.txt` and to the template default in `infra/template.yaml` (owned by
the pipeline session) in the same change: `tests/test_csp_sync.py` fails when
the two differ. The login phase
will add the Cognito domain, the API origin and the S3 domain for presigned
downloads to `connect-src`.

## Release and deploy (GitHub Actions)

| Workflow | Starts on | Does |
|---|---|---|
| `.github/workflows/skymap-ci.yml` | Push to `main` and pull requests that change `skymap/app/` | `npm ci`, oxlint, `tsc -b` and `vite build`, address scan |
| `.github/workflows/skymap-release.yml` | Tag `skymap-v<major>.<minor>.<patch>[-<pre>]`; manual run builds only | The same checks, then a GitHub Release with `roman-skymap-<version>.tar.gz`, `.zip` and `SHA256SUMS`; then the AWS deploy if it is on |

Make a release:

```bash
git tag skymap-v0.1.0 && git push origin skymap-v0.1.0
```

- A tag with a suffix (`skymap-v0.2.0-rc.1`) makes a pre-release.
- A release tag cannot be deleted or moved (tag ruleset "release tags: no move,
  no delete" on `skymap-v*` and `backend-v*`, no bypass, since 2026-12-10).
  After a wrong tag, make the next version number.
- A manual run (`workflow_dispatch`) builds only. From a branch it cannot use
  the environment `aws-production`, so it cannot get the AWS role.
- The build has `version.json` (version, commit, build time) next to `index.html`.
- The release holds the app only (user decision 2026-12-09). The footprint data
  (`public/data/*.json`) is not in git and not in the release. The fixed sky
  files (`public/data/sky/`: constellations, black HiPS base) are in git,
  because no script makes them.
- The job stops if the build holds footprint data or a private network address
  (`.github/scripts/skymap-scan-dist.sh`). The scan prints the file and line
  only, never the address, because the Actions log of a public repo is public.

### AWS deploy

The `deploy` job copies the build to `s3://<bucket>/site/` and invalidates
CloudFront. The stack `roman-sky-cicd` (`infra/cicd.yaml`) gives the AWS role.
The role trusts only the GitHub environment `aws-production`.

The environment `aws-production` exists (2026-12-10). It accepts only tags
`skymap-v*` and `backend-v*`. Each deploy job waits for the owner's approval on
the GitHub run page; admins cannot bypass it.

To turn the deploy on, after both stacks are deployed:

1. Add environment secrets (not variables: they hold the account ID):
   `AWS_SITE_DEPLOY_ROLE_ARN` (output `SiteDeployRoleArn`), `AWS_SITE_BUCKET`
   (output `BucketName`), `AWS_DISTRIBUTION_ID` (output `DistributionId`).
2. Add the repository variable `SKYMAP_DEPLOY` = `true`. Without it the
   deploy job is skipped and only the GitHub Release is made.

Upload order and cache:

- `assets/` (hashed names) first, with a cache time of one year. Old hashed
  files stay in S3, so a page that is already open can still load its chunks.
- Then all other files, with `no-cache` and `--delete`. The delete never
  removes `assets/*` or the footprint data `data/*.json`.
- CloudFront serves `/data/catalog/`, `/data/skybox/` and `/data/hips/` from
  the worker's `data/` prefix. Put no app files at those paths.

Upload the footprint data from the Mac with your own AWS login, after each run
of `build_footprints.py`:

```bash
aws s3 sync skymap/app/public/data/ "s3://$BUCKET/site/data/" --exclude "sky/*" --exclude "roman_visits.json" --exclude "roman_rings.json" --cache-control no-cache
for f in roman_visits roman_rings; do
  gzip -9 -n -c "skymap/app/public/data/$f.json" > "/tmp/$f.json.gz"
  aws s3 cp "/tmp/$f.json.gz" "s3://$BUCKET/site/data/$f.json" --content-encoding gzip --content-type application/json --cache-control no-cache
done
aws cloudfront create-invalidation --distribution-id "$DISTRIBUTION" --paths "/data/*"
```

CloudFront compresses only files up to 10,000,000 bytes. `roman_rings.json`
(9.9 MB on 2026-12-11) passes that limit as Roman visits come in, and the
single `roman_visits.json` of older builds was 12.5 MB. Thus the sync leaves
both Roman files out, and the loop uploads gzip copies with
`Content-Encoding: gzip`. A later sync cannot overwrite them, because the sync
excludes them. `-n` leaves the name and time out of the gzip header, so the same
input gives the same bytes. All browsers accept gzip.

Order: deploy an app that reads the split Roman files (since 2026-12-11) before
the first data upload with `roman_rings.json`; an older app cannot read the
hull-only `roman_visits.json`. The new app reads both formats.

CloudFront accepts `*` only at the end of an invalidation path, so the path is
`/data/*`.

## Performance

Navigation profiler: `npm run profile` (with `npm run dev` running). It drives
headless Chrome (real GPU through ANGLE Metal) with wheel zoom and drag pan in
8 scenarios, for 5 layer variants, and writes `skymap/.profile/nav-*.json`.
Options: `--only <ids>`, `--variants legacy,all,nopoly,nomoc,bare`,
`--trace on` (what runs inside each long task), `--cpu on` (CDP CPU profile;
slow with the large Aladin WASM module). The `legacy` variant opens the app with
`?outlines=all`, the outline handling from before 2026-12-09, for a fair
comparison in the same run.

Findings on 2026-12-09 (Apple M2 Pro, 1600 x 1000):

- Aladin Lite 3.9.5 draws graphic overlays on a 2D canvas. For each polygon in
  each frame it converts every vertex with a call into WASM, also off screen.
  Mouse-move hit testing also loops over all polygons. The old app loaded all
  120,000 outlines (97,555 of them Roman detector outlines): 133 to 200 ms per
  frame in the LMC.
- Now (`src/footprints.ts`): identical outlines (5″) draw once (in the LMC,
  30,591 Roman detector outlines are 2,401 distinct ones); the overlays hold only
  outlines within 1.6 view radii; above 1.5° a Roman visit is one convex outline.
  Overlay draw in the LMC: 8 to 13 ms per frame (before: 21 to 70 ms).
- A zoom event re-rendered the whole panel in React. The panel now gets the
  field of view at most every 200 ms, and the heavy sections are memo components.
- The outline sets build in idle time after start-up (about 80 ms for the Roman
  hulls on a quiet machine).
- The coverage maps (MOC) cost almost nothing: Aladin draws them on the GPU.

### Per-layer zoom limits (2026-12-09, later)

Measured in the LMC: Aladin's canvas outlines cost about 10 ms per frame for each
1,000 outlines on the screen (about 6,000 corner points). At 10° the map held
4,666 outlines and drew them in 47 ms; at 14°, 7,437 outlines in 53 ms. One
batched `Path2D` per layer, with one projection call for all points (3 to 5 ms
for 45,000 points), was not faster (25 to 37 ms): the 2D canvas line drawing is
the cost. The largest layers at 10° were the skycells (1,674), the overlap
regions (1,501) and the JWST visits before 2026-09-01 (1,035).

| Layer | Outlines | Above the limit |
|---|---|---|
| Roman visits, JWST visits since 2026-09-01 | below 25° | coverage maps |
| Overlap regions, JWST visits before 2026-09-01 (`DENSE_FOV`) | at and below 3° | the overlap and JWST coverage maps |
| Roman skycells (`CELL_LINE_FOV`) | at and below 5° | 5° to 15°: one state map per render state (ready, download, other filters); above 15°: one marker per field |

- A click where a layer shows only as a map finds the item in the app data
  (point in polygon) and opens it. A click on a drawn marker wins.
- The skycell state maps are HEALPix order 11 (1.7′, about 9 px at 5° on
  1600 px), built in a Web Worker (`src/cellMoc.worker.ts`, `src/healpix.ts`):
  the 53,158 skycells take 0.2 s in Node and 3.5 to 6 s in the app on this Mac
  under memory pressure, off the main thread. Making the maps in Aladin costs
  150 to 450 ms on the main thread. Full groups of 4 pixels merge into their
  parent (1.27 million order-12 pixels became about 26,000 MOC cells at order 11).
  `ang2pixNest` matches astropy_healpix except for points within 1e-6° of a pixel edge.
- With 5° for all dense layers, the LMC drew 4,560 outlines at 4° to 5°
  (39 to 49 ms per frame). With 3° (5° for the skycells): 3 to 15 ms per frame
  at every scale from 10° to 2.5°.
- The outlines refresh after a 1.5 times zoom in (was 3 times): a zoom in from
  20° to 10° kept the 8,630 outlines of the 20° view.
- Aladin adds a MOC in a promise step; `show()` or `hide()` before it is ready
  makes the WASM core panic, and every later Aladin call fails with "recursive use
  of an object detected which would lead to unsafe aliasing in rust". The app
  changes a MOC only after its success callback (the 3rd argument of
  `A.MOCFromJSON`; an option key of that name is ignored).

Same run, all layers vs no outlines (frames over 33 ms; before the change in brackets):

| Scenario | All layers | No outlines |
|---|---|---|
| LMC pan at 10° | 6.6 % (52.1 %) | 3.5 % |
| LMC pan at 2° | 10.6 % (8.5 %) | 5.7 % |
| LMC zoom out 0.3° → 60° | 11.9 % (36.1 %) | 9.8 % |
| LMC zoom in 60° → 0.3° | 32.6 % (45.3 %) | 24.2 % |

The zoom in includes the one-time outline builds (the Roman hulls took 4.3 s in
this run, with 13.7 of 15 GB swap in use).

Same run, all layers, legacy vs now (median frame, total long tasks):

| Scenario | Legacy | Now |
|---|---|---|
| LMC zoom in 60° → 0.3° | 166.7 ms, 38.1 s | 16.7 ms, 20.4 s |
| LMC pan at 2° | 133.3 ms, 14.8 s | 16.7 ms, 2.1 s |
| LMC pan at 10° | 200 ms, 21.9 s | 16.7 ms, 1.5 s |
| COSMOS zoom in 30° → 0.2° | 133.4 ms, 27.7 s | 16.7 ms, 5.3 s |
| Imagery zoom in 3° → 0.03° | 183.4 ms, 25.8 s | 16.7 ms, 2.5 s |

Caveat: the profiler shares the CPU, GPU and memory with the desktop. On
2026-12-09 the Mac had 18.1 of 18.4 GB swap in use, and the same JavaScript task
ran 40 to 70 times slower in some runs than in others. Compare variants of one
run; do not compare absolute numbers between runs.

Start-up, measured earlier in headless Chrome (Apple M2 Pro):

| Step | Time |
|---|---|
| Data download (24 MB, about 4.5 MB with gzip) | 2.4 s from `vite preview` |
| Panel visible | about 3 s |
| Aladin Lite start (WebGL context, shader compile) | 3.3 to 4.7 s, inside Aladin |
| Coverage maps (MOC), markers | less than 0.5 s |

- The Aladin layer menu is off. It rebuilt on each added layer and cost 3.5 s.
- Console: `window.__skyPerf` (start-up), `window.__skyPolys` (outlines in the
  overlays now, last refresh), `window.__skyOutlineBuildMs`, `window.__skyPick`, `window.__skyCellMoc`
  (skycell state maps: worker, main thread and total ms), `window.aladin`.

### Profile of 2026-12-10 (native Chrome, production build)

Pan and zoom run at the 60 Hz limit: 15.8-16.7 ms median per frame in the LMC,
COSMOS and an empty field at 40° to 0.5°, and an outline refresh costs 0-7 ms
with up to 5,558 outlines. React costs little: 0-16 ms over 20 zoom steps. The
costs are in memory, data size and start-up:

| Finding | Change |
|---|---|
| A hidden render or export kept its Aladin image layer (only opacity 0). | The layer is removed (`removeImageLayer` by name; `removeLayer` removes only graphic overlays and catalogues). When it shows again, the image gets a new URL (`?v=n`), because Aladin draws holes when the same URL is added again. Test: 20 layers to 0 after hide; 3 shown again draw correctly. |
| `/health` and `/profiles` answered after 6-11 s: they waited behind the live tile requests at the API. | The live tiles start after both answer: now 0.3-1.4 s and 0.4-2.3 s. |
| `roman_visits.json` (12.5 MB) is above the CloudFront compression limit. | The data sync uploads a gzip copy (see "AWS deploy"). |
| The field list grouping searched all groups for each of the 53,000 skycell rows. | The groups are kept per program: 36.7 ms with the field statistics, against 37 ms before for the search alone. The result is the same (checked on the live list and on test points near the poles and at RA 0°). |

Open, not changed: `/renderable` is 17 MB of JSON (144 ms parse on the main
thread); the bundle is 2.96 MB (940 kB gzip), of which Aladin Lite is 2.6 MB;
the Roman hull build is one task of about 124 ms in the idle prewarm.

### Start-up and public mode (2026-12-11)

- **Roman visit file split.** `roman_visits.json` has one hull outline per
  visit: 0.48 MB gzip instead of 2.94 MB on the first load. `roman_rings.json`
  (2.6 MB gzip) has the detector outlines and loads at the first zoom below
  1.5° or the first revisit-depth click; until then the hulls stand in. The
  browser no longer computes the hulls (about 124 ms at start-up). Test: the
  same 2,410 detector outlines at 1° in the LMC and the same depth list (1,437
  visits) with the split and with the older single file.
- **JWST visits and overlaps at their first use** (2026-12-11, later).
  `jwst_visits.json` (0.63 MB gzip) loads when the per-visit JWST outlines show
  (grouping off), when a program card lists its visits, or when the revisit
  depth layer is on. `overlaps.json` and `overlap_groups.json` (0.85 MB) load at
  the first view below 25° with the overlap layer on, at an overlap click, or
  when the Coverage tab opens. A whole-sky start loads neither. `loadDeferred`
  in `src/data.ts` fills the arrays of the one data object (the map's start-up
  code holds it) and the app draws again. Test: whole-sky start loads none; an
  8° start loads only the overlap files, after the map; the program card, the
  Coverage list, grouping off and the depth list (16 Roman and 28 JWST visits
  in COSMOS) work.
- **Detail survey only when visible.** Aladin loads the tiles of a layer at
  opacity 0 too, so the DSS layer is added at the first view below 40° (or with
  the blend off). At a wide start view: 22 tile requests (4.95 MB) instead of
  44 (6.48 MB).
- **Skycell list once.** `/renderable` loads without a filter choice; the app
  computes "ready" and "needs a download" per choice (`withFlags`, 6.8 ms for
  53,089 rows). Before, each new choice loaded the list again (4 MB, and 4.95 s
  on the server for a choice it had not cached). Test: the same flags as the API
  for all rows and three filter sets.
- **Data before code.** `main.tsx` starts the data download and then loads the
  app code (React, Aladin, the panels) as a separate chunk; the entry is 4.5 kB.
  On a throttled local test link the total time did not change (both downloads
  share the link); it stays, because it costs nothing.
- **Measured on the live site** (native Chrome, cache off, COSMOS at 8°), all
  changes together (0.1.1 against `1cf0343`):

  | Link | Panels and map before | After |
  |---|---|---|
  | 20 Mbit/s, 40 ms | 3.2 s, 3.3 s | 2.0 s, 2.1 s |
  | 5 Mbit/s, 80 ms | 11.2 s, 11.3 s | 6.3 s, 6.4 s |

  The data download starts at 0.25 s (before: 0.9 s and 3.0 s). At 5 Mbit/s the
  last files are now `overlaps.json` (0.74 MB gzip, done at 6.0 s) and
  `jwst_visits.json` (0.63 MB, 5.5 s).
- **Public mode.** With no render API (`/health` answers 403 or 404 (the public site: S3 behind CloudFront answers 403), a proxy error, or a page that is not JSON,
  or does not answer), the app hides the render bar, the Renders tab and the
  render actions of the cards, and reads the published catalogue
  (`/data/catalog/`: `renderable.json`, `datasets.json`, `profiles.json`,
  `objects.json`) through `apiOrCatalog` in `src/skybox.ts`. The field list is
  "Roman data in MAST" and the skycell card gives the filters in MAST. A local
  app whose API is down shows the same view.

### Revisit depth (2026-12-10)

"Revisit depth (visits per position)" in the Layers tab shows how many visits
cover each position, in place of the plain Roman and JWST coverage fills (the
Roman and JWST coverage switches still choose the telescope). Off by default.

| Band (visits) | 1 | 2-5 | 6-20 | 21-100 | more than 100 |
|---|---|---|---|---|---|
| Roman, share of the covered cells (order 11) | 47 % | 30 % | 16 % | 5.0 % | 1.4 % |
| JWST, share of the covered cells (order 12) | 43 % | 34 % | 19 % | 4.1 % | 0.2 % |

- Data: `depth_moc.json`, made by `build_footprints.py` (also `--depth-only`).
  A visit counts once in each HEALPix cell that its outline touches: Roman
  order 11 (1.7′), JWST order 12 (0.86′; a JWST detector is smaller than 1.7′).
  One MOC per band; the bands do not overlap. Maximum on 2026-12-10: 1,668
  Roman visits (LMC deep field), 311 JWST visits. 958 kB.
- Colours (`src/depth.ts`): one ramp per telescope, dim to bright, checked with
  the dataviz palette validator on the app background (ordinal, dark).
- The band maps are made on the first switch-on, not at start-up. With the
  file missing (an older data build), the switch is off and greyed.
- A click above 3° lists every Roman and JWST visit whose outline contains the
  position, newest first (25 per telescope, then "Show N more"); a visit row
  opens that visit. A click on a drawn marker or outline still selects that
  item. At and below 3° the outlines come first and the list is the last
  choice. The hover does not run the list (it tests about 10,000 visits).
- Over shown pipeline imagery below 3°, the depth fill hides, as the other
  coverage fills do.
- Measured 2026-12-10 (headless Chrome, LMC): frame time while the view moves
  16.7 ms median with the layer off and on, at 8° and at 40°; a click list
  30-70 ms (1,474 Roman visits at the deepest point). These runs used Chrome
  under Rosetta (x86_64), where page JavaScript runs about 20 times slower, so
  the click time is an upper limit. Use native Chrome for measurements: on an
  Apple silicon Mac, start it with `arch -arm64`; puppeteer can start the x86_64
  build.

### JWST visits grouped by program (2026-12-10)

"Group JWST visits by program (colour: year)" in the Layers tab is on by
default. It draws one outline for each program and area in place of one outline
for each visit. Off: each visit as before.

| | Each visit | Grouped |
|---|---|---|
| Outlines, all visits (3,818) | 8,544 rings | 775 groups, 2,369 rings |
| Corner points | 60,339 | 22,467 |
| COSMOS, 2° view: outlines in the overlay | 2,799 | 1,017 |

- Data: `jwst_groups.json`, made by `build_footprints.py` (also
  `--groups-only`, about 1 s). The visits of a program join a group when their
  centres are within 1° of each other (single link). The group outline is the
  union of the visit outlines (shapely, gnomonic about the group centre,
  simplified at 0.5″; holes dropped). Two lists: all visits, and the visits
  since 2026-09-01 only, so the "Include JWST visits before 2026-09-01" switch
  still applies. 930 kB.
- Order and colour: the newest group draws on top (the list is oldest first).
  The colour is the year of the newest visit of the group, 2022 (dim) to 2026
  (bright), with the JWST ramp of the revisit depth layer. The legend shows the
  years while the layer is on.
- Grouped outlines show at all zooms that have outlines (below 25°). The
  per-visit outlines of older visits show only below 3°.
- A click inside a group selects the newest group at that position, as drawn.
  The card gives the program title, the visit count, the time span, the
  instruments and the most common targets, and lists the visits newest first.
  A click on a visit in the list opens that visit. A click on an overlap region
  still selects the overlap region (it draws on top).
- Measured 2026-12-10 (headless Chrome, native arm64, dev server, 3 runs):
  frame time while the view moves in COSMOS at 2°: 16.6 ms median grouped,
  19.8-20.2 ms per visit. At 8° in COSMOS, and at 2° and 8° in the LMC:
  16.6-16.7 ms in both modes. A click inside a group opens its card in 25-49 ms.

### Skycell hover and click (2026-12-09)

Aladin hits a polygon only on its edge (`isPointInStroke` with the line width
plus 3 px), also when it has a fill. In the LMC at 4°, 14 of 30 test points were
on Roman visit edges (up to 19 at one point), so a skycell took a click only
between edges. Now:

- The whole skycell takes the hover and the click while its outlines or state
  maps show (at and below 15°, not over live tiles below 3°). The app finds the
  cell with a 1° grid of the cells (`pickCell`, under 1 ms).
- The hover draws a white edge on the item that a click selects. The selected
  skycell keeps a thicker white edge until the panel closes. One overlay
  (`Highlight`) holds both.
- Inside a shown skycell, the visit and overlap outlines take no hover or click.
  Alt + click (Option + click on a Mac) selects the outline under the pointer,
  as before. Markers (fields, objects, images) always win.
- Aladin does not test the skycell polygons (`isInStroke` returns false): it
  tests every polygon in every overlay on each mouse move.
- Order where both show: below 5° the skycell, then the overlap or older JWST
  item; from 5° to 15° (both maps) the overlap or JWST item first.
- Test (4°, LMC): 12 of 12 points inside cells selected the highlighted cell; the
  9 other points were outside all cells. Hover moves: 0 frames over 33 ms.
- `window.__skyPick(ra, dec)` gives the kind of item that a click there selects.

## Why this is not a claude.ai artifact

The artifact sandbox allows images and requests only from the files of the
artifact. Aladin Lite loads the HiPS sky images and the survey records from the
CDS servers at run time. In an artifact, the sky images do not load. The app is
therefore a normal static web app.

## Limits of the data

- **No live pointing telemetry is public** for either telescope.
- **JWST now** comes from the weekly schedule. The schedule is a plan. A visit
  can fail, move or be skipped. The schedule gives no coordinates. The app takes
  the coordinates of each target from the public APT file of the program. For a
  moving target (solar system), it takes the position from JPL Horizons, with
  JWST (id `-170`) as the observer. A gap between visits shows as "between
  visits": that time is a slew or an activity that the schedule does not list.
- **Roman** publishes no public observing schedule. The newest Roman exposure in
  MAST is the best public proxy for its pointing. The MAST latency for Roman L1
  data is about 24 hours.
- **JWST in MAST** has a latency of a few hours (on 2026-12-08 the newest
  exposure was less than 3 hours old). Proprietary JWST data still has public
  footprints.
- **All-time JWST coverage** is complete only near Roman fields. Elsewhere the
  app shows only JWST visits since 2026-09-01.
- The overlap area in the summary comes from HEALPix order-12 maps (cell size
  about 0.86 arcmin). The area of each pair comes from the polygon intersection
  in a tangent plane.
- 82,957 of the 304,230 JWST rows have no footprint: their `s_region` value is
  `0.0`. Of these, 79,228 are NIRSpec (74,469 `NRS_MSASPEC`, 2,806 `NRS_IFU`),
  2,929 are MIRI (mostly `MIR_MRS`). JWST spectroscopy is therefore
  under-represented, and the overlap numbers are a lower limit.
- Many Roman visits repeat the same fields (for example 864 visits of program
  1018). One overlap region in the app is the part of one JWST visit that the
  Roman visits of one field cover. One region can stand for hundreds of visit
  pairs.
- All Roman data in MAST is commissioning data at this time (program category
  `COM`). Science operations start on 2027-01-01.

## Files

| File | Purpose |
|---|---|
| `build_footprints.py` | Queries MAST, aggregates footprints, computes overlaps and MOCs, writes the data files |
| `jwst_schedule.py` | Downloads and parses the JWST weekly schedule; resolves target coordinates |
| `app/` | The Vite, React and TypeScript web app |
| `app/src/SkyView.tsx` | The Aladin Lite component: layers, markers, selection |
| `app/src/App.tsx` | The panel tabs, the render bar and the region plan card on the map, the batch queue |
| `app/src/batch.ts` | Region batches: skycells in a box, tile plans (per skycell or grid), concurrency, file list |
| `app/src/skybox.ts` | Client of the render API: jobs, profiles, skycell list, live-tile layers |
| `app/src/healpix.ts`, `app/src/cellMoc.worker.ts` | HEALPix pixel numbers and MOCs in the browser; the worker that builds the skycell state maps |
| `../src/roman_pipeline/hips.py` | HiPS tile sets from pipeline images (runs on the C240) |
