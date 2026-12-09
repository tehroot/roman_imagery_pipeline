# Action items

Status: open items after 2026-12-08. Nothing here is started.

## 1. Containerize the services

Current state: three systemd units run Python from a uv venv (C240) and a
pip venv (big-dumb). The ssh tunnel connects them. See README, "Skybox
service".

| # | Item | Notes |
|---|---|---|
| 1.1 | Image `roman-pipeline` (CPU): romancal, the `rp` CLI, the API (uvicorn) | Base `python:3.12-slim`; install from `uv.lock` (`uv sync --frozen`). One image for the API and for batch CLI jobs. |
| 1.2 | Image `roman-gpu` (GPU): CuPy 14 (CUDA 13), numpy, scipy, pillow; render daemon and batch workers | Base `nvidia/cuda:13.x-runtime`. big-dumb runs driver 610.43.03 (CUDA UMD 13.3). Run with `--gpus device=0`. |
| 1.3 | Compose file per host: C240 (API), big-dumb (GPU daemon) | The C240 docker needs sudo (the user is not in the docker group). Compose project name `roman`. |
| 1.4 | Volumes: `/tank/roman` (rw) into the API container; `/srv_big/roman-gpu/scratch` into the GPU container | Map the container user to uid of the deploy user (`RP_USER`), so files on tank keep their owner. |
| 1.5 | Replace the ssh tunnel | Option A: keep the tunnel as a small container with the `roman_pipeline` key (secret mount). Option B: publish the GPU daemon on big-dumb port 8771 with a host firewall rule for the C240 only. Option B needs a firewall decision by the user. Note: Docker-published ports can bypass a host firewall (DOCKER chains); check the rule path. |
| 1.6 | C240 firewall | A Docker-published port goes through DNAT and FORWARD, not the `host_filter` input chain. The nft line for 8770 is then not used; the network firewall rule still controls access from the workstation network. Remove the nft line after the move. |
| 1.7 | Memory limits | The C240 containers have no memory limit today. Production Qdrant runs on the same host. Set `mem_limit` on the API container (mosaic and calibration jobs can use 60+ GB). |
| 1.8 | Health checks | API: `GET /health`. GPU daemon: `GET /health` (it reports free GPU memory). |
| 1.9 | Image build and transfer | The host egress list allows Docker Hub, PyPI, NVIDIA, GHCR, but an address table built from DNS answers can drift. Fallback: build on the Mac with `--platform linux/amd64`, `docker save`, scp, `docker load`. |
| 1.10 | Sky-map app | Static build (`npm run build`) served by nginx in a container on the C240 or big-dumb; same origin as the API removes the CORS list. Owned by the sky-map session. |
| 1.11 | Versions | Tag images with the git commit. Pin romancal 1.2.0 and CRDS context in the image labels; record both in each product JSON (already in the L2 files). |

## 2. Skybox improvements

| # | Item | Notes |
|---|---|---|
| 2.1 | Skycell choice: rank by coverage x depth, and fill gaps from a second dataset | Today: one dataset per (skycell, filter), the largest `exposure_time`. In the LMC field the chosen visit covers only part of some skycells, so the render has gaps. |
| 2.2 | Faster MAST search in crowded fields | LMC calibration field: `query_region` took about 140 s (917 skycell datasets within the radius). Cache search results per HEALPix cell. |
| 2.3 | Cleanup of on-demand downloads | Nothing deletes skybox downloads today; only the 1 TB quota limits them. Add an LRU rule (for example, keep the last N GB of on-demand data). |
| 2.4 | FITS output | `return_data` exists in the daemon; expose float32 FITS (with WCS) in the API for science use. |
| 2.6 | Profiles in GPU mosaics and HiPS | Done 2026-12-08: block worker, profiles, binning 1. Open: hips.py parses the binning from the name (`_b<N>` must stay last); it should read the sidecar `binning` field (sky-map session). |
| 2.7 | `gray_stats` in `result.bands` | So that the shader does not need a JS pass for the lsb preset (docs/profiles.md, mode gray). |
| 2.8 | Studio panel in the sky-map app (WebGL2 shader, docs/profiles.md) | Assigned to the sky-map session (user decision 2026-12-08: fixed science presets first, sliders second, exact shader). |
| 2.9 | JWST: per-pixel inverse-variance combination | Today the deepest product (by `t_exptime`) wins where JWST products overlap. Send WHT (or ERR) with each cell and combine per pixel on the GPU. Also rank products by WHT, not `t_exptime`. |
| 2.10 | JWST dynamic HiPS layer | `tiles.py` field statistics use Roman projection regions; JWST needs its own field definition. |
| 2.11 | Export: GeoTIFF tags | QGIS shows the BigTIFF in pixel coordinates. Option: a plate carree approximation as a GeoTIFF CRS, or a world file. |
| 2.12 | Export: parallel block preparation | Blocks run one after another (C240 preparation, then the GPU). Prepare block n+1 while the GPU renders block n. |
| 2.13 | Batch HiPS layer | The dynamic /hips layers already render any covered area; a per-batch layer is not built. |
| 2.5 | Render presets per field | Filter sets differ per field: COSMOS has no F213 (use F158,F106,F062); the Galactic Centre has few F158 (use F213,F184,F062). |

## 3. Science

| # | Item | Notes |
|---|---|---|
| 3.1 | Multi-band object catalog (detection image F062+F158+F213, deblending, forced photometry, 3-band cutouts) | See the plan of 2026-12-08: catalog, star/galaxy, pixel U-Net, embeddings. |
| 3.2 | Star/galaxy classifier | Labels `is_extended` (STScI) with Gaia DR3 as independent test set. |
| 3.3 | Pixel-level segmentation (U-Net, Morpheus-style) | Labels painted from 3.1 and 3.2. |
| 3.4 | Self-supervised embeddings, separate Qdrant instance, similarity and anomaly search | Not production Qdrant. |

## 4. Hardware and operations

| # | Item | Notes |
|---|---|---|
| 4.1 | Direct link C240 <-> big-dumb | Prepared in `deploy/direct-link/` (not applied): Cat6a C240 `eno1` (X550 10GBASE-T, unused) <-> big-dumb `eth0` (AQC113C, unused), addresses `RP_LINK_API` / `RP_LINK_GPU` from `deploy/local.env`, MTU 9000. Later ConnectX-5 Ex MCX556A-EDAT 100 GbE (big-dumb: free Gen4 x16 SLOT1/2/6/7, check clearance; C240: Gen3, riser slot to check; set ports to Ethernet with mlxconfig). Waits for the user to connect the cable. |
| 4.3 | NVMe cell cache on big-dumb | `/srv_big` has 44 GB free; the cell cache is limited to 30 GB. big-dumb has 3 free M.2 Gen4 slots: a 2-4 TB NVMe would hold the binning-1 cells of several programs. |
| 4.4 | Transfer without ssh on the direct link | At 10-100 GbE, ssh encryption and the `tank` HDD read rate limit the upload; plain TCP/HTTP with parallel streams, and the C240 cell cache on NVMe. |
| 4.2 | GPU priority scheduler and dashboard | The user idea: stop the chat LLM on demand when pipeline jobs need the A100s. |
