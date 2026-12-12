// Client for the skybox render API of the pipeline (src/roman_pipeline/server.py, on the C240).
// The API renders an RA/Dec box from the Roman L3 coadds on demand (the GPU part runs on a separate GPU host) and
// returns an RGBA PNG (alpha 0 where Roman has no data) plus its TAN WCS.
//
// Endpoints used: GET /health, GET /profiles, GET /skybox (starts a job), GET /jobs/{id}?wait=<s> (long poll),
// GET /files/<key>.png. Limits from the API: each side 16..8192 px (HTTP 400 otherwise); a box that needs
// more than 60 new coadds or 25 GB from MAST ends with status "error".
//
// Grid snapping (API default since 2026-12-09): GET /skybox renders a box on a fixed grid that holds the asked box
// (scale 0.055 x 2^(k/2) "/px, edges in 256 px steps), so nearby requests reuse one stored render. The rendered
// box is in the job result (`wcs`); the app places and labels a render by it (renderedBox), never by its request.
// The grid depends only on ra, dec, w, h and scale, so a Roman and a JWST request of the same box stay aligned.

/**
 * API root. Default: ./skybox-api/ on the app's own server, which the dev and preview servers proxy to the render
 * API (vite.config.ts). The proxy adds the API token (header X-RP-Token), so every API request, live tiles and files
 * included, must go through it. VITE_SKYBOX_URL (a direct address at build time) cannot send the token: an API
 * with the token check answers 401 to such a build.
 */
const DIRECT = import.meta.env.VITE_SKYBOX_URL != null
export const SKYBOX_URL: string = (
  (import.meta.env.VITE_SKYBOX_URL as string | undefined) ?? new URL(`${import.meta.env.BASE_URL}skybox-api`, window.location.href).toString()
).replace(/\/$/, '')

/**
 * An URL from the API, as the browser loads it: root-relative ("/files/x.png") or relative ("hips/core__F213")
 * joins the API root; an absolute URL (older API versions) goes through the proxy too, never straight to the API host.
 */
export function apiUrl(u: string): string {
  if (/^https?:\/\//i.test(u)) {
    // a file on the site's own address (a cloud render under data/skybox/): as it is
    if (DIRECT || new URL(u).origin === window.location.origin) return u
    const x = new URL(u)
    return `${SKYBOX_URL}${x.pathname}${x.search}`
  }
  return u.startsWith('/') ? `${SKYBOX_URL}${u}` : `${SKYBOX_URL}/${u}`
}

/**
 * Live-tile layer URL: the same proxy under the other loopback name (127.0.0.1 <-> localhost). The browser opens at
 * most 6 connections per host, so the tiles then do not wait behind the API calls and the job long polls.
 * The tiles load in CORS mode (Aladin, for WebGL), so the proxy guard accepts them by their Origin.
 */
export function tileUrl(u: string): string {
  const x = new URL(apiUrl(u))
  const other: Record<string, string> = { '127.0.0.1': 'localhost', localhost: '127.0.0.1' }
  if (!DIRECT && other[x.hostname]) x.hostname = other[x.hostname]
  return x.toString().replace(/\/$/, '')
}

/** Error text for a failed API response; 502 to 504 come from the proxy when the API server does not answer. */
export function apiError(path: string, status: number): string {
  if (status >= 502 && status <= 504) return `The render API does not answer (HTTP ${status}); it may be restarting. Try again in a minute.`
  return `${path}: HTTP ${status}`
}

export const MAX_SIDE_PX = 8192
export const MIN_SIDE_PX = 16
/** Native L3 coadd pixel (arcsec). */
export const NATIVE_SCALE = 0.055

export interface SkyboxWcs {
  ctype: [string, string]
  crval: [number, number]
  crpix: [number, number]
  cdelt: [number, number]
  pc: [[number, number], [number, number]]
  naxis: [number, number]
  /** [ra, dec] top-left, top-right, bottom-right, bottom-left of the PNG. */
  corners_display_order: [number, number][]
}

/** mix: filters of both telescopes in one image, each filter from its own telescope (for example F444W,F158,F062). */
export type Telescope = 'roman' | 'jwst' | 'mix'

export interface SkyboxRequest {
  /** Default roman. A Roman and a JWST request with the same ra, dec, w, h and scale give pixel-aligned PNGs. */
  telescope?: Telescope
  ra: number
  dec: number
  /** arcmin */
  w: number
  h: number
  /** arcsec per output pixel */
  scale: number
  /** Empty: the API chooses (JWST only: 3 broad NIR filters that cover the box, else 1). */
  filters: string[]
  profile: string
  fetch: boolean
}

export type JobStage = 'queued' | 'running' | 'select' | 'mast_search' | 'mast_register' | 'download' | 'bin' | 'gpu' | 'done' | 'empty' | 'error' | string

/**
 * Progress of the step that runs now (the local API since 2026-12-10, commit 14e6fad; every field is optional, so an
 * API without it still works). bytes_total is known at the start of a download (the manifest has each file's size).
 */
export interface JobProgress {
  step?: string
  files_done?: number
  files_total?: number
  bytes_done?: number
  bytes_total?: number
  /** Moving average, bytes per second. */
  rate_bps?: number
  eta_s?: number | null
  /** Files that another job downloads now: this job waits for them. */
  shared_files?: number
  /** The transfer has been slow (below about 1 MB/s) for some time. */
  slow?: boolean
  /** Increases on each change; the long poll sends it back as `since`. */
  seq?: number
}

export interface JobView {
  job: string
  status: string
  stage: JobStage
  detail?: string
  progress?: JobProgress | null
  /** 1 = the next job to start. */
  queue_position?: number | null
  /** Increases on each change of stage, detail or progress (when the API has it at the top level). */
  seq?: number
  elapsed_s?: number
  png_url?: string
  error?: string
  message?: string
  /** The box as rendered. */
  request?: Record<string, unknown>
  /** The box as asked, only when the API snapped it to its grid (then `snapped` is true). */
  requested?: Record<string, unknown>
  snapped?: boolean
  result?: {
    key: string
    png: string
    wcs: SkyboxWcs
    programs?: number[]
    cells?: Record<string, string[]>
    timing?: Record<string, number>
    cached?: boolean
    profile?: Record<string, unknown>
    reason?: string
    telescope?: Telescope
    /** The request as the API ran it; `filters` after the automatic choice. */
    request?: { filters?: string[] | string } & Record<string, unknown>
    /** JWST: the filters with public L3 products in the box, and the automatic choice. */
    jwst?: { filters_auto?: string[]; exclusive_access_products?: number }
    /** MAST download of the job (fetch=true). */
    fetch?: { download?: { done?: number; failed?: number }; download_gb?: number }
  }
}

export interface ProfilePreset {
  name: string
  mode: string
  doc?: string
}

/** The API state. `missing`: no render API at this address (the public site, or a local API that is down). */
export interface ApiState {
  ok: boolean
  detail: string
  missing?: boolean
}

export async function health(signal?: AbortSignal): Promise<ApiState> {
  try {
    const r = await fetch(`${SKYBOX_URL}/health`, { signal })
    // No API: 403 or 404 (the public site: S3 behind CloudFront answers 403 AccessDenied for a missing path), or
    // 502/503/504 from a proxy whose API does not answer. A real API answers 401 when the token is missing.
    if (!r.ok) return { ok: false, detail: apiError('/health', r.status), missing: r.status === 403 || r.status === 404 || r.status >= 502 }
    // an answer that is not JSON (an HTML or XML page from a static server) is not the API either
    if (!(r.headers.get('content-type') ?? '').includes('json')) return { ok: false, detail: '/health: not the render API', missing: true }
    const j = (await r.json()) as { ok?: boolean; gpu_daemon?: { ok?: boolean } }
    const gpu = j.gpu_daemon?.ok
    return { ok: !!j.ok, detail: j.ok ? (gpu ? 'API and GPU daemon ready' : 'API ready; GPU daemon not ready') : 'API reports not ready' }
  } catch (e) {
    if (signal?.aborted) throw e
    return { ok: false, detail: `${SKYBOX_URL} does not answer (${e instanceof Error ? e.message : String(e)})`, missing: true }
  }
}

/**
 * The published catalogue: copies of some API answers that the C240 writes to /data/catalog/ every 15 min
 * (renderable, datasets, profiles, objects; manifest.json says what is there). The public site has no render
 * API and reads these.
 */
export const CATALOG_BASE = new URL(`${import.meta.env.BASE_URL}data/catalog/`, window.location.href).toString()
/** null: not known yet; true: the API answered; false: it did not, so the next calls go to the catalogue. */
let apiAnswers: boolean | null = null

/**
 * GET an API path as JSON; when the API does not answer (and has not answered before in this page), read the
 * catalogue file instead. After a first answer the API stays the source: a later failure is an error.
 */
export async function apiOrCatalog<T>(path: string, file: string, signal?: AbortSignal): Promise<T> {
  if (apiAnswers !== false) {
    try {
      const r = await fetch(`${SKYBOX_URL}${path}`, { signal })
      if (r.ok && (r.headers.get('content-type') ?? '').includes('json')) {
        const v = (await r.json()) as T
        apiAnswers = true
        return v
      }
      if (apiAnswers === true) throw new Error(apiError(path.split('?')[0], r.status))
    } catch (e) {
      if (signal?.aborted || apiAnswers === true) throw e
    }
    apiAnswers = false
  }
  const r = await fetch(CATALOG_BASE + file, { signal })
  if (!r.ok) throw new Error(apiError(`/data/catalog/${file}`, r.status))
  return (await r.json()) as T
}

/** The profile presets; the catalogue copy is for the default colour set F213, F158, F062. */
export async function profiles(filters: string[]): Promise<ProfilePreset[]> {
  const j = await apiOrCatalog<{ presets?: Record<string, ProfilePreset> } & Record<string, ProfilePreset>>(
    `/profiles?filters=${encodeURIComponent(filters.join(','))}`,
    'profiles.json',
  )
  const p = j.presets ?? j
  return Object.entries(p).map(([name, v]) => ({ ...v, name: v?.name ?? name }))
}

/**
 * The request for a view: the box is the view (capped), one output pixel per screen pixel, never finer than
 * the native coadd pixel, each side at most MAX_SIDE_PX.
 */
export function requestForView(ra: number, dec: number, fovXdeg: number, fovYdeg: number, widthPx: number, opts: { profile: string; fetch: boolean; filters?: string[]; telescope?: Telescope }): SkyboxRequest {
  const w = fovXdeg * 60
  const h = fovYdeg * 60
  let scale = Math.max(NATIVE_SCALE, (w * 60) / Math.max(1, widthPx))
  const side = Math.max(w, h) * 60
  if (side / scale > MAX_SIDE_PX) scale = side / MAX_SIDE_PX
  const telescope = opts.telescope ?? 'roman'
  const filters = opts.filters ?? (telescope === 'roman' ? ['F213', 'F158', 'F062'] : [])
  return { telescope, ra, dec, w: +w.toFixed(4), h: +h.toFixed(4), scale: +scale.toFixed(4), filters, profile: opts.profile, fetch: opts.fetch }
}

export function sidePx(q: SkyboxRequest): [number, number] {
  return [Math.round((q.w * 60) / q.scale), Math.round((q.h * 60) / q.scale)]
}

export async function start(q: SkyboxRequest, signal?: AbortSignal): Promise<JobView> {
  const u = new URLSearchParams({
    ra: String(q.ra),
    dec: String(q.dec),
    w: String(q.w),
    h: String(q.h),
    scale: String(q.scale),
    profile: q.profile,
    fetch: String(q.fetch),
  })
  if (q.filters.length) u.set('filters', q.filters.join(','))
  if (q.telescope && q.telescope !== 'roman') u.set('telescope', q.telescope)
  const r = await fetch(`${SKYBOX_URL}/skybox?${u}`, { signal })
  const j = (await r.json()) as JobView & { detail?: unknown }
  if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : `HTTP ${r.status}`)
  return j
}

/** Long-poll a job until it ends (done, empty, error). onUpdate gets every intermediate view. */
export async function follow(job: string, onUpdate: (v: JobView) => void, signal?: AbortSignal): Promise<JobView> {
  // `since`: an API with progress answers as soon as the stage, detail or progress changes (at most once a
  // second); an older API ignores it and answers at the end or at the timeout
  let since = 0
  for (;;) {
    const r = await fetch(`${SKYBOX_URL}/jobs/${encodeURIComponent(job)}?wait=20&since=${since}`, { signal })
    if (!r.ok) throw new Error(`/jobs/${job}: HTTP ${r.status}`)
    const v = (await r.json()) as JobView
    since = v.seq ?? v.progress?.seq ?? since
    onUpdate(v)
    if (['done', 'empty', 'error'].includes(v.status)) return v
  }
}

/** A file of the API (render PNG or JSON, export file) as the browser loads it. */
export const fileUrl = (path: string): string => apiUrl(path)

/**
 * FITS WCS keywords for Aladin's A.image. The API WCS is for the FITS orientation (row 0 = south); the PNG is
 * that array flipped vertically. `pngRowZeroIsNorth` says which convention Aladin uses for the image rows:
 * if Aladin takes PNG row 0 as FITS row 1 (south), the WCS must be flipped to match the PNG.
 * Checked on 2026-12-09 (Aladin Lite 3.9.5): flipForPng = false is correct. A 4' x 3' box centred 1' north of
 * the NGC 1316 nucleus put the nucleus on its catalogue position; with the flip it showed 2' too far north.
 */
export function aladinWcs(w: SkyboxWcs, flipForPng: boolean): Record<string, number | string> {
  const [W, H] = w.naxis
  const k: Record<string, number | string> = {
    NAXIS: 2,
    NAXIS1: W,
    NAXIS2: H,
    CTYPE1: w.ctype[0],
    CTYPE2: w.ctype[1],
    CRVAL1: w.crval[0],
    CRVAL2: w.crval[1],
    CRPIX1: w.crpix[0],
    CRPIX2: w.crpix[1],
    CDELT1: w.cdelt[0],
    CDELT2: w.cdelt[1],
    PC1_1: w.pc[0][0],
    PC1_2: w.pc[0][1],
    PC2_1: w.pc[1][0],
    PC2_2: w.pc[1][1],
    RADESYS: 'ICRS',
    EQUINOX: 2000,
  }
  if (flipForPng) {
    // pixel y' = H + 1 - y: the reference pixel moves, and the y axis changes sign
    k.CRPIX2 = H + 1 - w.crpix[1]
    k.PC1_2 = -w.pc[0][1]
    k.PC2_2 = -w.pc[1][1]
  }
  return k
}

/** Largest box side the app requests (arcmin): a 40' box over 270 skycells took 255 s cold. */
export const MAX_BOX_ARCMIN = 60

/** One render request of this session and its job state. */
export interface RenderJob {
  /** Local id: stays the same for the life of the row (two rows can get the same API job when the API caches). */
  id: string
  /** API job id, once the API accepted the request. */
  job?: string
  /** The job ran in the cloud (POST /api/jobs, the member's job), not on the local render API. */
  cloud?: boolean
  /** A public (anonymous) cloud job: its token (header X-Job-Token), only in this tab's memory. */
  publicToken?: string
  /** Render key (result.key; jobs[].key of a batch): the input of POST /composite. */
  key?: string
  /** The request as the app sent it. The API can render a larger box on its grid: see renderedBox. */
  req: SkyboxRequest
  /** The API rendered a box on its grid, not exactly `req`. */
  snapped?: boolean
  started: number
  status: string
  stage: JobStage
  detail?: string
  progress?: JobProgress | null
  queuePosition?: number | null
  elapsedS?: number
  error?: string
  result?: JobView['result']
  pngUrl?: string
  shown: boolean
  /** Tile index in its batch. */
  idx?: number
  /** Region batch id, when the job is one tile of a batch. */
  batch?: string
  /** Skycell name, when the tile is one skycell. */
  skycell?: string
  /** Pair id: a Roman and a JWST render of the same box (pixel-aligned), for the compare view. */
  pair?: string
  /** The job went through a MAST download stage: the skycell list changes after it. */
  downloaded?: boolean
}

/** A render's box: centre (deg), size (arcmin), scale ("/px) and size in pixels. */
export interface BoxInfo {
  ra: number
  dec: number
  w: number
  h: number
  scale: number
  px: [number, number]
}

/** The box as rendered (from the result WCS) when the job has one, else as requested. */
export function renderedBox(r: Pick<RenderJob, 'req' | 'result'>): BoxInfo {
  const w = r.result?.wcs
  if (!w) return { ra: r.req.ra, dec: r.req.dec, w: r.req.w, h: r.req.h, scale: r.req.scale, px: sidePx(r.req) }
  const scale = Math.abs(w.cdelt[1]) * 3600
  return { ra: w.crval[0], dec: w.crval[1], w: (w.naxis[0] * scale) / 60, h: (w.naxis[1] * scale) / 60, scale, px: [w.naxis[0], w.naxis[1]] }
}

/** Job states that do not change again. "planned": not yet sent (a batch tile); "cancelled": never sent. */
export const ENDED = new Set(['done', 'empty', 'error', 'cancelled'])
export const isEnded = (status: string) => ENDED.has(status)

/** Box corners [ra, dec] (top-left, top-right, bottom-right, bottom-left), north up, east left, gnomonic. */
export function boxCorners(q: Pick<SkyboxRequest, 'ra' | 'dec' | 'w' | 'h'>): [number, number][] {
  const d2r = Math.PI / 180
  const a0 = q.ra * d2r
  const d0 = q.dec * d2r
  const hx = ((q.w / 2) * Math.PI) / (180 * 60)
  const hy = ((q.h / 2) * Math.PI) / (180 * 60)
  // tangent-plane offsets: x positive to the east (left on the sky)
  const pts: [number, number][] = [
    [hx, hy],
    [-hx, hy],
    [-hx, -hy],
    [hx, -hy],
  ]
  return pts.map(([x, y]) => {
    const rho = Math.hypot(x, y)
    const c = Math.atan(rho)
    const dec = Math.asin(Math.cos(c) * Math.sin(d0) + (y * Math.sin(c) * Math.cos(d0)) / rho)
    const ra = a0 + Math.atan2(x * Math.sin(c), rho * Math.cos(d0) * Math.cos(c) - y * Math.sin(d0) * Math.sin(c))
    return [(((ra / d2r) % 360) + 360) % 360, dec / d2r]
  })
}

export const STAGE_TEXT: Record<string, string> = {
  planned: 'waiting to start',
  cancelled: 'cancelled',
  queued: 'waiting in the queue',
  running: 'running',
  select: 'selecting skycells',
  mast_search: 'searching MAST',
  mast_register: 'registering MAST files',
  download: 'downloading coadds from MAST',
  partial: 'reading the rows of the box from MAST coadds',
  bin: 'loading and binning skycells',
  gpu: 'resampling and stretching (GPU)',
  done: 'done',
  empty: 'no Roman data in this box',
  error: 'failed',
}

const fmtSecs = (s: number) => (s < 90 ? `${Math.max(1, Math.round(s))} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`)

/** The fraction done (0..1) of a progress, by bytes when known, else by files; null when neither is known. */
export function progressFraction(p: JobProgress | null | undefined): number | null {
  if (!p) return null
  if (p.bytes_total) return Math.min(1, (p.bytes_done ?? 0) / p.bytes_total)
  if (p.files_total) return Math.min(1, (p.files_done ?? 0) / p.files_total)
  return null
}

/** One line for a progress: "3 of 12 coadds · 1.4 of 4.2 GB · 38 MB/s · about 1 min left". Only the known parts show. */
const STEP_UNIT: Record<string, string> = { download: 'coadds', partial: 'skycells', bin: 'skycells', blocks: 'blocks', tiles: 'tiles' }

export function progressText(p: JobProgress | null | undefined, unit = STEP_UNIT[p?.step ?? ''] ?? 'files'): string {
  if (!p) return ''
  const parts: string[] = []
  if (p.files_total) parts.push(`${p.files_done ?? 0} of ${p.files_total} ${unit}`)
  if (p.bytes_total) parts.push(`${fmtBytes(p.bytes_done ?? 0)} of ${fmtBytes(p.bytes_total)}`)
  if (p.rate_bps) parts.push(`${fmtBytes(p.rate_bps)}/s`)
  if (p.eta_s != null && p.eta_s > 0) parts.push(`about ${fmtSecs(p.eta_s)} left`)
  if (p.shared_files) parts.push(`${p.shared_files} shared with another job`)
  return parts.join(' · ')
}

/** Filter choices for a render: the colour set (red, green, blue = longest to shortest) or one filter (gray). */
export const FILTER_CHOICES: { id: string; label: string; filters: string[] }[] = [
  { id: 'rgb', label: 'Colour: F213, F158, F062', filters: ['F213', 'F158', 'F062'] },
  ...['F062', 'F087', 'F106', 'F129', 'F146', 'F158', 'F184', 'F213'].map((f) => ({ id: f, label: `${f} only`, filters: [f] })),
]

export type CellFilterState = 'local' | 'registered' | 'mast'

/** One Roman L3 skycell that the pipeline knows (GET /renderable). */
export interface RenderableCell {
  skycell: string
  program: number
  ra: number
  dec: number
  s_region: [number, number][] | null
  filters: Record<string, CellFilterState>
  exptime?: Record<string, number>
  /** All requested filters on the C240: renders in seconds. */
  ready: boolean
  /** All requested filters known (on the C240 or in MAST): renders with the MAST download on. */
  renderable: boolean
}

export interface RenderableIndex {
  generated: string
  /** [oldest, newest] refresh of the MAST inventory, or nulls while it does not exist. */
  inventory_refreshed: [string | null, string | null] | null
  cells: RenderableCell[]
  error: string | null
}

/** Every filter of `filters` is known for the cell (on the C240 or in MAST): it renders, with the MAST download on. */
export const cellHas = (c: Pick<RenderableCell, 'filters'>, filters: string[]) => filters.length > 0 && filters.every((f) => c.filters[f] != null)
/** Every filter of `filters` is on the C240 for the cell: it renders now, without a download. */
export const cellHasLocal = (c: Pick<RenderableCell, 'filters'>, filters: string[]) => filters.length > 0 && filters.every((f) => c.filters[f] === 'local')

/** The short name of a Roman filter choice, as the filter lists show it. */
export const choiceName = (c: { id: string; label: string }) => (c.id === 'rgb' ? 'F213 / F158 / F062' : c.label)

/** A Roman filter choice and the number of skycells it renders: `known` with the MAST download, `local` without. */
export interface ChoiceFit {
  id: string
  label: string
  filters: string[]
  known: number
  local: number
}

/** The Roman filter choices for a set of skycells, with their counts; choices that fit no skycell are left out. */
export function choiceFits(cells: Pick<RenderableCell, 'filters'>[]): ChoiceFit[] {
  return FILTER_CHOICES.map((ch) => ({
    ...ch,
    known: cells.filter((c) => cellHas(c, ch.filters)).length,
    local: cells.filter((c) => cellHasLocal(c, ch.filters)).length,
  })).filter((x) => x.known > 0)
}

const STATE_RANK: Record<CellFilterState, number> = { mast: 0, registered: 1, local: 2 }

/** The key of a footprint: its corners rounded to 1e-5 deg and sorted, so the corner order does not matter. */
const footprintKey = (s: [number, number][]) =>
  s
    .map(([ra, dec]) => `${ra.toFixed(5)},${dec.toFixed(5)}`)
    .sort()
    .join(';')

/**
 * One cell per footprint. /renderable has one row per skycell and program, and MAST lists some footprints under two
 * skycell names (the same corners, the x/y index turned by 90 degrees). The API renders one dataset per footprint and
 * filter (the deepest of all programs), under the alphabetically first name. Thus merge all rows of one footprint into
 * one cell with that name, the best state and the longest exposure per filter. `program` is the program of the first row.
 */
export function mergeFootprints(cells: RenderableCell[], filters: string[]): RenderableCell[] {
  const by = new Map<string, RenderableCell>()
  const out: RenderableCell[] = []
  for (const c of cells) {
    if (!c.s_region?.length) {
      out.push(c)
      continue
    }
    const k = footprintKey(c.s_region)
    const a = by.get(k)
    if (!a) {
      const copy = { ...c, filters: { ...c.filters }, exptime: c.exptime && { ...c.exptime } }
      by.set(k, copy)
      out.push(copy)
      continue
    }
    if (c.skycell < a.skycell) {
      a.skycell = c.skycell
      a.ra = c.ra
      a.dec = c.dec
      a.s_region = c.s_region
    }
    for (const [f, st] of Object.entries(c.filters)) if (a.filters[f] == null || STATE_RANK[st] > STATE_RANK[a.filters[f]]) a.filters[f] = st
    if (c.exptime) {
      a.exptime ??= {}
      for (const [f, t] of Object.entries(c.exptime)) a.exptime[f] = Math.max(a.exptime[f] ?? 0, t)
    }
    a.ready = a.ready || c.ready || cellHasLocal(a, filters)
    a.renderable = a.renderable || c.renderable || cellHas(a, filters)
  }
  return out
}

/**
 * The skycell list, without a filter choice: the per-filter states are in each row, and withFlags computes
 * ready/renderable for a choice in the app. A new filter choice then needs no download (with filters, the API
 * computed the list per choice: 4.95 s for an uncached choice, and 4 MB again). The no-filter list is the one
 * the API keeps ready, and the one the catalogue publishes.
 */
export async function renderable(signal?: AbortSignal): Promise<RenderableIndex> {
  try {
    const j = await apiOrCatalog<{ generated: string; inventory_refreshed?: [string | null, string | null]; skycells: RenderableCell[] }>('/renderable', 'renderable.json', signal)
    return { generated: j.generated, inventory_refreshed: j.inventory_refreshed ?? null, cells: j.skycells ?? [], error: null }
  } catch (e) {
    if (signal?.aborted) throw e
    return { generated: '', inventory_refreshed: null, cells: [], error: e instanceof Error ? e.message : String(e) }
  }
}

/** The cells with ready (every filter on the C240) and renderable (every filter known) for a filter choice. */
export const withFlags = (cells: RenderableCell[], filters: string[]): RenderableCell[] =>
  cells.map((c) => ({ ...c, ready: cellHasLocal(c, filters), renderable: cellHas(c, filters) }))

/** One observed field of one program: its skycells within FIELD_DEG of each other's first member. */
export interface DataField {
  key: string
  program: number
  ra: number
  dec: number
  /** Degrees across, for "go to". */
  size: number
  cells: RenderableCell[]
  ready: number
  download: number
  /** Filters on the C240 in this field (any skycell). */
  localFilters: string[]
  /** Filters known in this field (C240 or MAST). */
  knownFilters: string[]
}

const FIELD_DEG = 2

export function dataFields(cells: RenderableCell[]): DataField[] {
  const d2r = Math.PI / 180
  const sep = (a: number, b: number, c: number, d: number) =>
    Math.acos(Math.min(1, Math.sin(b * d2r) * Math.sin(d * d2r) + Math.cos(b * d2r) * Math.cos(d * d2r) * Math.cos((a - c) * d2r))) / d2r
  // The first group (in creation order) of the same program whose first member is within FIELD_DEG; the groups
  // are kept per program, so a cell is tested only against the groups of its own program
  const groups: RenderableCell[][] = []
  const byProgram = new Map<number, RenderableCell[][]>()
  for (const c of cells) {
    let mine = byProgram.get(c.program)
    if (!mine) byProgram.set(c.program, (mine = []))
    const g = mine.find((g) => sep(g[0].ra, g[0].dec, c.ra, c.dec) < FIELD_DEG)
    if (g) g.push(c)
    else {
      const ng = [c]
      mine.push(ng)
      groups.push(ng)
    }
  }
  return groups
    .map((g) => {
      let x = 0
      let y = 0
      let z = 0
      for (const c of g) {
        x += Math.cos(c.dec * d2r) * Math.cos(c.ra * d2r)
        y += Math.cos(c.dec * d2r) * Math.sin(c.ra * d2r)
        z += Math.sin(c.dec * d2r)
      }
      const ra = ((Math.atan2(y, x) / d2r) % 360 + 360) % 360
      const dec = Math.atan2(z, Math.hypot(x, y)) / d2r
      const size = Math.max(0.15, 2 * Math.max(...g.map((c) => sep(ra, dec, c.ra, c.dec))) + 0.1)
      const local = new Set<string>()
      const known = new Set<string>()
      for (const c of g)
        for (const [f, st] of Object.entries(c.filters)) {
          known.add(f)
          if (st === 'local') local.add(f)
        }
      return {
        key: `${g[0].program}:${g[0].skycell}`,
        program: g[0].program,
        ra,
        dec,
        size,
        cells: g,
        ready: g.filter((c) => c.ready).length,
        download: g.filter((c) => !c.ready && c.renderable).length,
        localFilters: [...local].sort(),
        knownFilters: [...known].sort(),
      }
    })
    .sort((a, b) => b.ready - a.ready || b.download - a.download || a.program - b.program)
}

/** One dynamic HiPS layer of the render API (GET /hips): tiles rendered on demand from all local L3 data. */
export interface DynamicLayer {
  layer: string
  profile: string
  filters: string[]
  url: string
}

export async function dynamicLayers(): Promise<DynamicLayer[]> {
  try {
    const r = await fetch(`${SKYBOX_URL}/hips`)
    if (!r.ok) return []
    const j = (await r.json()) as { layers?: DynamicLayer[] }
    // the API gives the layer url relative to its root (or absolute, in older versions)
    return (j.layers ?? []).map((l) => ({ ...l, url: tileUrl(l.url) }))
  } catch {
    return []
  }
}

export const telescopeOf = (q: SkyboxRequest): Telescope => q.telescope ?? 'roman'
export const TELESCOPE_TEXT: Record<Telescope, string> = { roman: 'Roman', jwst: 'JWST', mix: 'Roman and JWST mixed' }

/** The filters a finished job used (after the API's automatic choice), else the request's. */
export const usedFilters = (r: RenderJob): string[] => {
  const f = r.result?.request?.filters
  return Array.isArray(f) ? (f as string[]) : typeof f === 'string' ? f.split(',') : r.req.filters
}

/** JWST filter choices: the API's automatic choice, common NIRCam colour sets (red, green, blue), single filters. */
export const JWST_FILTER_CHOICES: { id: string; label: string; filters: string[] }[] = [
  { id: 'auto', label: 'Automatic', filters: [] },
  { id: 'f444-277-150', label: 'F444W / F277W / F150W', filters: ['F444W', 'F277W', 'F150W'] },
  { id: 'f356-200-115', label: 'F356W / F200W / F115W', filters: ['F356W', 'F200W', 'F115W'] },
  { id: 'f444-200-090', label: 'F444W / F200W / F090W', filters: ['F444W', 'F200W', 'F090W'] },
  ...['F090W', 'F115W', 'F150W', 'F200W', 'F277W', 'F356W', 'F410M', 'F444W', 'F770W', 'F1000W', 'F1500W', 'F2100W'].map((f) => ({ id: f, label: `${f} only`, filters: [f] })),
]

export interface JwstProduct {
  filename: string
  obs_id: string
  program: number
  instrument: string
  target: string
  t_exptime: number
  size: number | null
  local: boolean
  chosen: boolean
}

export interface JwstCoverage {
  filters: Record<string, { coverage: number; products: JwstProduct[] }>
  auto_filters: string[]
  exclusive_access_products: number
}

/** Public JWST L3 images in a box (w, h in arcmin). The first call in a new area runs a MAST search (16 to 30 s). */
export async function jwstCoverage(ra: number, dec: number, w: number, h: number, signal?: AbortSignal): Promise<JwstCoverage> {
  const r = await fetch(`${SKYBOX_URL}/jwst/coverage?ra=${ra}&dec=${dec}&w=${w}&h=${h}`, { signal })
  if (!r.ok) throw new Error(apiError('/jwst/coverage', r.status))
  return (await r.json()) as JwstCoverage
}

// ---------------------------------------------------------------- batches, exports, composites (server side)

async function send<T>(method: 'POST' | 'DELETE', path: string, body?: unknown): Promise<T> {
  const r = await fetch(`${SKYBOX_URL}${path}`, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const j = (await r.json().catch(() => ({}))) as T & { detail?: unknown }
  if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : apiError(path, r.status))
  return j
}

/** GET an API path ("/files/x.json") or a full URL as JSON. */
async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const r = await fetch(fileUrl(path), { signal })
  if (!r.ok) throw new Error(apiError(path.split('?')[0], r.status))
  return (await r.json()) as T
}

export interface TileBox {
  ra: number
  dec: number
  w: number
  h: number
  scale: number
}

export interface BatchJob {
  job: string
  idx: number
  skycell: string | null
  tile: TileBox
  status: string
  stage: string
  detail: string | null
  png_url: string | null
  key: string | null
  /** Files this tile downloaded from MAST. */
  downloaded: number
  error: string | null
  progress?: JobProgress | null
  queue_position?: number | null
}

export interface BatchView {
  id: string
  label: string
  status: 'queued' | 'running' | 'done' | 'cancelled' | 'error' | string
  counts: Record<string, number>
  n: number
  downloaded_files: number
  download_gb: number
  budget_gb: number
  /** The download budget is used up: the remaining tiles render with fetch=false. */
  budget_reached: boolean
  /** The MAST download of the whole batch (optional). */
  download?: JobProgress | null
  /** 1 = the next batch to start, while it waits. */
  queue_position?: number | null
  seq?: number
  elapsed_s: number
  jobs?: BatchJob[]
  error?: string
}

/** POST /batch: tiles (explicit boxes) or skycells (names; the server takes each skycell's box). At most 400. */
export interface BatchRequest {
  tiles?: TileBox[]
  skycells?: string[]
  scale?: number
  telescope: Telescope
  filters?: string[]
  profile: string
  fetch: boolean
  label: string
  budget_gb?: number
}

export const BATCH_ENDED = new Set(['done', 'cancelled', 'error'])

// POST bodies take filters as a JSON list or a comma string (the API accepts both since 2026-12-09); an empty
// list means the API's automatic choice, so it is left out
export const startBatch = (q: BatchRequest) => send<BatchView>('POST', '/batch', { ...q, filters: q.filters?.length ? q.filters : undefined })
export const cancelBatch = (id: string) => send<BatchView>('DELETE', `/batch/${encodeURIComponent(id)}`)

/** Long-poll a batch until it ends; onUpdate gets each view (with the jobs list). */
export async function followBatch(id: string, onUpdate: (v: BatchView) => void, signal?: AbortSignal): Promise<BatchView> {
  // `since`: see follow(); an API without it answers at the end or at the timeout
  let since = 0
  for (;;) {
    const v = await getJson<BatchView>(`/batch/${encodeURIComponent(id)}?wait=60&since=${since}`, signal)
    since = v.seq ?? since
    onUpdate(v)
    if (BATCH_ENDED.has(v.status)) return v
  }
}

/** One active MAST transfer on the server (GET /downloads): a whole file, or the range reads of a partial render. */
export interface ServerDownload {
  filename: string
  kind: 'file' | 'partial' | string
  bytes_done: number
  bytes_total: number | null
  rate_bps: number
  /** The jobs that wait for this transfer. */
  jobs: string[]
}

/** The active MAST transfers of the server; an empty list when the API does not have the endpoint. */
export const serverDownloads = (signal?: AbortSignal) =>
  getJson<{ downloads: ServerDownload[] }>('/downloads', signal).then(
    (v) => v.downloads ?? [],
    (e) => {
      if (e instanceof DOMException && e.name === 'AbortError') throw e
      return [] as ServerDownload[]
    },
  )

export interface ExportFile {
  bytes: number
  url: string
  levels?: [number, number][]
}

export interface ExportView {
  id: string
  label?: string
  status: string
  stage?: string
  /** For example "12/64 blocks, 80 s, about 340 s left". */
  detail?: string | null
  /** Blocks done and total (step "blocks"; optional). */
  progress?: JobProgress | null
  seq?: number
  size_px?: [number, number]
  files?: Record<string, ExportFile>
  meta_url?: string
  elapsed_s?: number
  error?: string
  request?: Record<string, unknown>
}

/** Export limits of the API: 65,536 px a side and 2.2 Gpx in all; PNG and FITS at most 16,384 px a side. */
export const EXPORT_MAX_SIDE = 65536
export const EXPORT_MAX_PX = 2.2e9
export const EXPORT_PNG_MAX_SIDE = 16384

export interface ExportRequest {
  /** A box (w, h in arcmin), or a finished batch (the box around its tiles, with its settings). */
  ra?: number
  dec?: number
  w?: number
  h?: number
  scale?: number
  batch?: string
  telescope?: Telescope
  filters?: string[]
  profile?: string
  fetch?: boolean
  formats: ('tiff' | 'png' | 'fits')[]
  overlay?: { telescope: Telescope; filters?: string[]; profile?: string; opacity: number }
  label: string
}

export const startExport = (q: ExportRequest) =>
  send<ExportView>('POST', '/export', {
    ...q,
    filters: q.filters?.length ? q.filters : undefined,
    overlay: q.overlay ? { ...q.overlay, filters: q.overlay.filters?.length ? q.overlay.filters : undefined } : undefined,
  })
export const cancelExport = (id: string) => send<ExportView>('DELETE', `/export/${encodeURIComponent(id)}`)

export async function followExport(id: string, onUpdate: (v: ExportView) => void, signal?: AbortSignal): Promise<ExportView> {
  let since = 0
  for (;;) {
    const v = await getJson<ExportView>(`/export/${encodeURIComponent(id)}?wait=60&since=${since}`, signal)
    since = v.seq ?? since
    onUpdate(v)
    if (['done', 'error', 'cancelled'].includes(v.status)) return v
  }
}

/** The WCS of an export's PNG: the same convention as a skybox WCS (FITS rows; aladinWcs with flip = false). */
export const exportWcs = (metaUrl: string) => getJson<{ wcs: SkyboxWcs }>(metaUrl).then((m) => m.wcs)

/** The WCS of a finished render, from its JSON sidecar (batch jobs do not carry it). `pngUrl` is the API path. */
export const renderWcs = (pngUrl: string) => getJson<{ wcs: SkyboxWcs }>(pngUrl.replace(/\.png$/, '.json')).then((m) => m.wcs)

export interface CompositeView {
  key: string
  png: string
  png_url: string
  wcs: SkyboxWcs
}

/** POST /composite: `top` over `base` (both render keys on the same grid) at an opacity. */
export const composite = (base: string, top: string, opacity: number) => send<CompositeView>('POST', '/composite', { base, top, opacity, mode: 'overlay' })

/** FITS of a stored render (science values on its pixel grid): a job; follow it, the file is /files/<key>.fits (src/fits.ts). */
export const startRenderFits = (key: string) => send<JobView>('POST', `/renders/${encodeURIComponent(key)}/fits`)
/**
 * Analysis of a stored render (default parameters; with regions: phase 2): a job; the result has the analysis inline
 * (src/analysis.ts). A refused region list answers 400 {"error", "region"}: the error carries `region` (null for a
 * problem of the whole list).
 */
export async function startRenderAnalysis(key: string, regions?: unknown[]): Promise<JobView> {
  const path = `/renders/${encodeURIComponent(key)}/analyze`
  const r = await fetch(`${SKYBOX_URL}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(regions ? { regions } : {}) })
  const j = (await r.json().catch(() => ({}))) as JobView & { detail?: unknown; error?: unknown; region?: string | null }
  if (r.ok) return j
  if (typeof j.error === 'string') throw Object.assign(new Error(j.error), { region: j.region ?? null })
  throw new Error(typeof j.detail === 'string' ? j.detail : apiError(path, r.status))
}

export const fmtBytes = (b: number) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : b >= 1e6 ? `${(b / 1e6).toFixed(0)} MB` : `${Math.max(1, Math.round(b / 1e3))} kB`)

/**
 * GET /renders: what the render API has stored, newest first: renders, composites and finished exports. Until the
 * API maps tokens to owners, the list has everything on the server; after that the same call returns only the
 * caller's items. `created` is the file time.
 */
export type StoredKind = 'render' | 'composite' | 'export'
export interface StoredItem {
  key: string
  kind: StoredKind
  created: string
  /** roman, jwst, mix; "composite" for a composite. */
  telescope: string
  filters: string[] | null
  profile: string | null
  skycells?: string[]
  programs?: number[] | null
  /** Part of the WCS: the full WCS is in the item's JSON file (renderWcs). */
  wcs?: { crval: [number, number]; cdelt: [number, number]; naxis: [number, number]; corners_display_order?: [number, number][] }
  png_url?: string
  json_url?: string
  /** Only when the render made its per-filter bands. */
  bands_url?: string
  bytes?: number
  /** Composite: the render keys of its two layers. */
  base?: string
  top?: string
  /** Export: its size in px and its files. */
  size?: [number, number]
  files?: Record<string, { url: string; bytes: number }>
}
export interface StoredQuery {
  kind?: StoredKind
  telescope?: Telescope
  skycell?: string
  /** ISO 8601 date or time. */
  since?: string
}
export interface StoredPage {
  renders: StoredItem[]
  next: string | null
  total: number
}

const storedPath = (q: StoredQuery, limit: number, cursor?: string | null) => {
  const u = new URLSearchParams()
  for (const [k, v] of Object.entries(q)) if (v) u.set(k, String(v))
  u.set('limit', String(limit))
  if (cursor) u.set('cursor', cursor)
  return `/renders?${u}`
}

/** One page of the stored list (the API allows 1 to 1000 per page; the cursor is opaque). */
export const storedPage = (q: StoredQuery, cursor?: string | null, limit = 50, signal?: AbortSignal) =>
  getJson<StoredPage>(storedPath(q, limit, cursor), signal)

/** All stored items that match the filters, 1000 per request. */
export async function storedAll(q: StoredQuery, signal?: AbortSignal): Promise<StoredItem[]> {
  const out: StoredItem[] = []
  let cursor: string | null = null
  do {
    const p: StoredPage = await getJson<StoredPage>(storedPath(q, 1000, cursor), signal)
    out.push(...p.renders)
    cursor = p.next
  } while (cursor)
  return out
}

/** The size of a stored item: px and arcsec per px from its WCS (an export without a WCS: its size only). */
export function storedSize(s: StoredItem): { px: [number, number] | null; scale: number | null } {
  if (s.wcs) return { px: s.wcs.naxis, scale: Math.abs(s.wcs.cdelt[1]) * 3600 }
  return { px: s.size ?? null, scale: null }
}

/** A stored render as a finished render row, so the map and the render list can show it (the full WCS comes from its JSON). */
export async function storedAsRender(s: StoredItem): Promise<RenderJob> {
  if (s.kind !== 'render' || !s.png_url || !s.wcs) throw new Error('only a stored render can go on the map')
  const wcs = await renderWcs(s.png_url)
  const scale = Math.abs(wcs.cdelt[1]) * 3600
  const tel: Telescope = s.telescope === 'jwst' || s.telescope === 'mix' ? s.telescope : 'roman'
  return {
    id: `stored-${s.key}`,
    key: s.key,
    req: {
      telescope: tel,
      ra: wcs.crval[0],
      dec: wcs.crval[1],
      w: (wcs.naxis[0] * scale) / 60,
      h: (wcs.naxis[1] * scale) / 60,
      scale,
      filters: s.filters ?? [],
      // older renders store no profile name
      profile: s.profile ?? '',
      fetch: false,
    },
    started: Date.parse(s.created) || Date.now(),
    status: 'done',
    stage: 'done',
    pngUrl: s.png_url,
    result: { key: s.key, png: s.png_url.replace(/^.*\//, ''), wcs, programs: s.programs ?? undefined, request: { filters: s.filters ?? [] } },
    shown: true,
    skycell: s.skycells?.length === 1 ? s.skycells[0] : undefined,
  }
}
