import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import SkyView, { CELL_LINE_FOV, CLEAN_FOV, COLORS, DENSE_FOV, productUrl, sepDeg, type GotoTarget, type InitialView, type ViewState } from './SkyView'
import * as cat from './objects'
import * as skybox from './skybox'
import * as batchLib from './batch'
import * as zipdl from './zipdl'
import * as auth from './auth'
import * as gallery from './gallery'
import * as fits from './fits'
import * as analysis from './analysis'
import * as regionsLib from './regions'
import * as cands from './candidates'
import * as targets from './targets'
import { AttachToTarget, TargetsTab } from './TargetPanel'
import { Tour, type TourStep } from './Tour'
import { DEPTH_COLORS, GROUP_YEARS, groupYearColor } from './depth'
import type { Box, Region, SplitMode } from './batch'
import type { RenderJob } from './skybox'
import { fmtAge, fmtDuration, fmtRaDec, fmtUtc, loadDeferred, loadSkyData, onDeferred, romanHull } from './data'
import type { JwstVisit, Layers, OverlapGroup, RomanProduct, RomanVisit, ScheduleVisit, Selection, SkyData } from './types'

const SURVEYS: [string, string][] = [
  ['P/DSS2/color', 'DSS2 color (optical)'],
  ['P/2MASS/color', '2MASS color (near-infrared)'],
  ['P/PanSTARRS/DR1/color-z-zg-g', 'Pan-STARRS DR1 color'],
  ['P/allWISE/color', 'AllWISE color (mid-infrared)'],
]
const PROJECTIONS: [string, string][] = [
  ['SIN', 'Globe (orthographic)'],
  ['AIT', 'Aitoff (all sky)'],
  ['MOL', 'Mollweide (all sky)'],
  ['TAN', 'Gnomonic'],
]

let gotoSeq = 0

/** The JWST visit to show as "the pointing": the current visit, else the next one, else the last one with a position. */
function jwstPointing(data: SkyData, now: number): ScheduleVisit | null {
  const vs = data.schedule.visits.filter((v) => v.ra != null)
  return (
    vs.find((v) => Date.parse(v.start) <= now && now < Date.parse(v.end)) ??
    vs.find((v) => Date.parse(v.start) > now) ??
    [...vs].reverse().find((v) => Date.parse(v.end) <= now) ??
    null
  )
}

const START_FOV = 70

/** Start view from the URL fragment: #product=<id>, or #ra=<deg>&dec=<deg>&fov=<deg>. */
function hashView(data: SkyData): { view: InitialView; product: RomanProduct | null } | null {
  const h = new URLSearchParams(window.location.hash.slice(1))
  const pid = h.get('product')
  if (pid) {
    const p = data.imagery.products.find((x) => x.id === pid)
    if (p) return { view: { ra: p.ra, dec: p.dec, fov: Number(h.get('fov')) || p.fov_deg }, product: p }
  }
  const ra = Number(h.get('ra'))
  const dec = Number(h.get('dec'))
  if (h.has('ra') && h.has('dec') && Number.isFinite(ra) && Number.isFinite(dec)) {
    return { view: { ra, dec, fov: Number(h.get('fov')) || 1 }, product: null }
  }
  return null
}

/** One sky field of a Roman program: visits whose centres are within FIELD_JOIN_DEG of the first visit of the field. */
interface ProgramField {
  ra: number
  dec: number
  fov: number
  visits: RomanVisit[]
  newest: RomanVisit
}

const FIELD_JOIN_DEG = 3

/** The sky fields of one Roman program, largest (most visits) first. A program can observe several far-apart fields. */
function programFields(data: SkyData, program: number): ProgramField[] {
  const groups: RomanVisit[][] = []
  for (const v of data.roman) {
    if (v.program !== program) continue
    const g = groups.find((g) => sepDeg(g[0].ra, g[0].dec, v.ra, v.dec) < FIELD_JOIN_DEG)
    if (g) g.push(v)
    else groups.push([v])
  }
  return groups
    .map((vs) => {
      // centre: mean unit vector of the visit centres (safe across RA 0/360)
      const r = Math.PI / 180
      let x = 0, y = 0, z = 0
      for (const v of vs) {
        x += Math.cos(v.dec * r) * Math.cos(v.ra * r)
        y += Math.cos(v.dec * r) * Math.sin(v.ra * r)
        z += Math.sin(v.dec * r)
      }
      const ra = ((Math.atan2(y, x) / r) + 360) % 360
      const dec = Math.atan2(z, Math.hypot(x, y)) / r
      // field of view: all visit corners plus a margin; one WFI visit is about 0.8 deg across
      let rad = 0
      for (const v of vs) for (const [a, d] of romanHull(v)) rad = Math.max(rad, sepDeg(ra, dec, a, d))
      const newest = vs.reduce((a, b) => (b.t1 > a.t1 ? b : a))
      return { ra, dec, fov: Math.min(60, Math.max(0.6, rad * 2.4)), visits: vs, newest }
    })
    .sort((a, b) => b.visits.length - a.visits.length)
}

/** Products of one region overlap: only one of them shows at a time (the last layer would cover the others). */
const regionOf = (p: RomanProduct) => p.region ?? p.id.split('_')[1] ?? p.id

/** Default image per region: colour before gray, finer binning first, then the newest. */
function defaultShown(products: RomanProduct[]): string[] {
  const best = new Map<string, RomanProduct>()
  const rank = (p: RomanProduct) => [p.rgb && p.profile_name !== 'lsb' ? 0 : 1, p.binning ?? 99, -Date.parse(p.built)]
  for (const p of products) {
    const cur = best.get(regionOf(p))
    if (!cur) {
      best.set(regionOf(p), p)
      continue
    }
    const a = rank(p)
    const b = rank(cur)
    const i = a.findIndex((v, k) => v !== b[k])
    if (i >= 0 && a[i] < b[i]) best.set(regionOf(p), p)
  }
  return [...best.values()].map((p) => p.id)
}

/** Shown ids with `p` as the one image of its region. */
function showOnly(shown: string[], products: RomanProduct[], p: RomanProduct): string[] {
  const reg = regionOf(p)
  const other = new Set(products.filter((x) => regionOf(x) === reg && x.id !== p.id).map((x) => x.id))
  return [...shown.filter((id) => !other.has(id) && id !== p.id), p.id]
}

/** True if (ra, dec) is inside the product image. Tangent-plane test about the product centre (images are < 5 deg). */
function productContains(p: RomanProduct, ra: number, dec: number): boolean {
  const d2r = Math.PI / 180
  const a0 = p.ra * d2r
  const d0 = p.dec * d2r
  const proj = (a: number, d: number): [number, number] | null => {
    const ar = a * d2r
    const dr = d * d2r
    const c = Math.sin(d0) * Math.sin(dr) + Math.cos(d0) * Math.cos(dr) * Math.cos(ar - a0)
    if (c <= 0) return null
    return [(Math.cos(dr) * Math.sin(ar - a0)) / c, (Math.cos(d0) * Math.sin(dr) - Math.sin(d0) * Math.cos(dr) * Math.cos(ar - a0)) / c]
  }
  const q = proj(ra, dec)
  if (!q) return false
  const poly = p.corners.map(([a, d]) => proj(a, d))
  if (poly.some((v) => v == null)) return false
  let inside = false
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const [xi, yi] = poly[i]!
    const [xj, yj] = poly[j]!
    if (yi > q[1] !== yj > q[1] && q[0] < ((xj - xi) * (q[1] - yi)) / (yj - yi) + xi) inside = !inside
  }
  return inside
}

/** Sidebar tabs. Each panel stays mounted when hidden, so its data and its scroll position stay. */
type Tab = 'find' | 'imagery' | 'renders' | 'targets' | 'coverage' | 'layers' | 'help'
const TABS: [Tab, string][] = [
  ['find', 'Find'],
  ['imagery', 'Imagery'],
  ['renders', 'Renders'],
  ['targets', 'Targets'],
  ['coverage', 'Coverage'],
  ['layers', 'Layers'],
  ['help', 'Help'],
]
/** localStorage: the first-visit tour offer was answered (taken or declined). */
const TOUR_KEY = 'skymap.tour.offered'

/** The overlay layers (outlines, coverage maps, markers): everything but the imagery and the JWST display modifiers. */
const OVERLAY_KEYS: (keyof Layers)[] = ['romanMoc', 'jwstMoc', 'overlapMoc', 'romanFoot', 'jwstFoot', 'overlapFoot', 'schedule', 'constellations', 'renderable', 'objects', 'depth', 'shared']
const none = Object.fromEntries(OVERLAY_KEYS.map((k) => [k, false])) as Partial<Layers>
/** Quick views of the Layers tab: a set of overlay layers for one use. The imagery layer is not changed. */
const QUICK_VIEWS: { id: string; label: string; hint: string; set: Partial<Layers> }[] = [
  { id: 'all', label: 'Everything', hint: 'All outlines, coverage maps and markers', set: { ...none, romanMoc: true, jwstMoc: true, overlapMoc: true, romanFoot: true, jwstFoot: true, overlapFoot: true, schedule: true, constellations: true, renderable: true, objects: true, shared: true } },
  { id: 'imagery', label: 'Imagery only', hint: 'No outlines, maps or markers: only the sky and the Roman imagery', set: { ...none } },
  { id: 'roman', label: 'Roman', hint: 'Roman coverage, visits and the skycells with data', set: { ...none, romanMoc: true, romanFoot: true, renderable: true, constellations: true, objects: true, shared: true } },
  { id: 'jwst', label: 'JWST', hint: 'JWST coverage, programs and the schedule', set: { ...none, jwstMoc: true, jwstFoot: true, schedule: true, constellations: true, objects: true } },
  { id: 'overlap', label: 'Overlap', hint: 'Where both have looked, with both outlines', set: { ...none, overlapMoc: true, overlapFoot: true, romanFoot: true, jwstFoot: true, constellations: true, objects: true } },
  { id: 'depth', label: 'Revisit depth', hint: 'How often each place was observed', set: { ...none, depth: true, romanMoc: true, jwstMoc: true, constellations: true } },
]
/** localStorage: the quick views that the user saved ({name, set}). */
const VIEWS_KEY = 'skymap.layerViews'
const sameOverlays = (a: Layers, set: Partial<Layers>) => OVERLAY_KEYS.every((k) => (set[k] ?? false) === a[k])
const TAB_KEY = 'skymap.tab'

/** JWST opacity over Roman in a Roman + JWST export. */
const EXPORT_OVERLAY_OPACITY = 0.6

/** One region batch of this session. Its tiles are RenderJob rows with `batch` = id. */
export interface BatchInfo {
  id: string
  label: string
  created: number
  n: number
  fetch: boolean
  ra: number
  dec: number
  fov: number
  /** The server batch per telescope (POST /batch): a Roman + JWST pair is two server batches with the same tiles. */
  server: { tel: skybox.Telescope; id: string | null; status?: string; error?: string; downloadGb?: number; budgetReached?: boolean; download?: skybox.JobProgress | null; queuePosition?: number | null }[]
}

/** One stitched export of this session (POST /export). */
export interface ExportInfo {
  id: string
  label: string
  view: skybox.ExportView
  /** The PNG shows on the map (needs `wcs`, read from meta.json). */
  shown: boolean
  wcs?: skybox.SkyboxWcs
  error?: string
}

let batchSeq = 0

export default function App() {
  const [data, setData] = useState<SkyData | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const [sel, setSel] = useState<Selection>(null)
  const [target, setTarget] = useState<GotoTarget | null>(null)
  const [survey, setSurvey] = useState(SURVEYS[0][0])
  const [blend, setBlend] = useState(true)
  const [sky, setSky] = useState(true)
  const [projection, setProjection] = useState('SIN')
  const [fov, setFov] = useState(START_FOV)
  const [tab, setTabState] = useState<Tab>(() => {
    const t = localStorage.getItem(TAB_KEY)
    return TABS.some(([k]) => k === t) ? (t as Tab) : 'find'
  })
  const setTab = useCallback((t: Tab) => {
    setTabState(t)
    localStorage.setItem(TAB_KEY, t)
  }, [])
  const [layers, setLayers] = useState<Layers>({
    romanMoc: true,
    jwstMoc: true,
    overlapMoc: true,
    romanFoot: true,
    jwstFoot: true,
    overlapFoot: true,
    schedule: true,
    jwstAllTime: true,
    jwstGroup: true,
    constellations: true,
    imagery: true,
    renderable: true,
    objects: true,
    depth: false,
    shared: true,
  })
  // "Hide layers": the layers before (to restore them); while set, the map also hides the grid, the legend and the
  // render boxes. A change of a layer in the Layers tab ends it.
  const [hiddenLayers, setHiddenLayers] = useState<Layers | null>(null)
  const clean = hiddenLayers != null
  const toggleHide = useCallback(() => {
    if (hiddenLayers) {
      setLayers(hiddenLayers)
      setHiddenLayers(null)
    } else {
      setHiddenLayers(layers)
      setLayers({ ...layers, ...none })
    }
  }, [hiddenLayers, layers])
  const setLayersByUser = useCallback((l: Layers) => {
    setHiddenLayers(null)
    setLayers(l)
  }, [])
  // Pipeline imagery: null = not yet initialised from the index (then all products show).
  const [imageryShown, setImageryShown] = useState<string[] | null>(null)
  const [imageryOpacity, setImageryOpacity] = useState(1)
  const [imageryClean, setImageryClean] = useState(true)
  // dynamic Roman tiles from the render API (all local L3 data, any zoom); default: on, profile core
  const [dynList, setDynList] = useState<skybox.DynamicLayer[]>([])
  const [dynOn, setDynOn] = useState(true)
  const [dynLayer, setDynLayer] = useState('core__F213-F158-F062')
  const dynUrl = dynOn ? (dynList.find((d) => d.layer === dynLayer)?.url ?? null) : null
  // memoised: a new array at each render would re-run the SkyView effects that depend on it
  const shownIds = useMemo(() => imageryShown ?? defaultShown(data?.imagery.products ?? []), [imageryShown, data])
  // One entry point for selection: selecting a product also makes it the visible image of its region.
  const select = useCallback(
    (s: Selection) => {
      if (s?.kind === 'target') {
        cands.setView('targets')
        targets.openTarget(s.item.id)
        return
      }
      if (s?.kind === 'candidate') {
        cands.openCandidate(s.item.rank)
        setTab('targets')
        return
      }
      setSel(s)
      if (s?.kind === 'product' && data) {
        const prods = data.imagery.products
        setImageryShown((cur) => showOnly(cur ?? defaultShown(prods), prods, s.item))
      }
    },
    [data, setTab],
  )

  // ---- render API: state, settings and presets
  const [api, setApi] = useState<skybox.ApiState | null>(null)
  // Public mode: no render API here (the public site, or a local API that is down). The map, the search and the
  // skycell list read the published catalogue; the render controls and the Renders tab hide.
  const publicMode = api?.missing === true
  // The signed-in member of this tab (cloud job API). The login library loads only when a session may exist.
  const [member, setMember] = useState<auth.Member | null>(null)
  const [signInError] = useState(() => auth.takeSignInError())
  useEffect(() => {
    if (!auth.mayHaveSession()) return
    void auth.currentMember().then(setMember)
    return auth.onMemberChange(setMember)
  }, [])
  // Cloud mode: no local render API, and a member is signed in. Renders then go to the cloud job API
  // (POST /api/jobs); the member's home worker runs them, and the result files come from data/skybox/ on the site.
  const cloudMode = publicMode && member != null
  // The cloud API's health (public): the home worker, and whether public rendering is open. Polled every 60 s on the
  // public site.
  const [cloud, setCloud] = useState<auth.CloudHealth | null>(null)
  useEffect(() => {
    if (!publicMode) return
    const ac = new AbortController()
    const tick = () => void auth.cloudHealth(ac.signal).then((h) => !ac.signal.aborted && setCloud(h), () => {})
    tick()
    const t = setInterval(tick, 60_000)
    return () => {
      ac.abort()
      clearInterval(t)
    }
  }, [publicMode])
  // Public render mode: the public site, no member signed in, and public rendering not closed. Renders go to the
  // public job API (local data only, lower priority than members).
  const publicRender = publicMode && member == null && cloud != null && cloud.public !== 'closed'
  const renderMode: 'local' | 'member' | 'public' | null = !publicMode ? 'local' : cloudMode ? 'member' : publicRender ? 'public' : null
  // FITS of a render: the local API, or a cloud job for a signed-in member (not for anonymous visitors)
  const fitsMode: fits.FitsMode | null = renderMode === 'local' ? 'local' : member ? 'member' : null
  // Target registry: the same API as the FITS and the analysis (local API, or the site for members); signed-out
  // visitors read the public snapshot
  // only after the health answer: before it, renderMode is 'local' by default, and the site refuses the local routes
  const apiKnown = api != null
  useEffect(() => {
    if (apiKnown) targets.setMode(fitsMode ?? 'public')
  }, [apiKnown, fitsMode])
  const tSnap = targets.useTargets()
  const mapTargets = useMemo(
    () =>
      targets.mapItems(tSnap).map((t) => ({
        id: t.id,
        label: t.name || t.designation,
        position: t.position,
        polygon: t.polygon,
        group: targets.groupOf(tSnap.vocab, t.primary),
        closed: t.status === 'closed',
      })),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [tSnap.list, tSnap.shown, tSnap.filter, tSnap.vocab],
  )
  const cSnap = cands.useCandidates()
  const mapCands = useMemo(() => cands.mapItems(cSnap), [cSnap.shown, cSnap.release, cSnap.index]) // eslint-disable-line react-hooks/exhaustive-deps
  const renderModeRef = useRef(renderMode)
  useEffect(() => {
    renderModeRef.current = renderMode
  }, [renderMode])
  // public renders: the local Roman cells (the API refuses a box outside them), loaded when public mode is on
  const [localCells, setLocalCells] = useState<auth.LocalCell[] | null>(null)
  useEffect(() => {
    if (renderMode === 'public') void auth.loadLocalCells().then(setLocalCells)
  }, [renderMode])
  const [presets, setPresets] = useState<skybox.ProfilePreset[]>([])
  useEffect(() => {
    // The live tiles start after /health and /profiles: else these small calls wait 6-11 s behind the tile
    // requests at the API (measured 2026-12-10), and the render buttons wait for /health.
    Promise.allSettled([skybox.health().then((h) => (setApi(h), h)), skybox.profiles(['F213', 'F158', 'F062']).then(setPresets, () => setPresets([]))]).then(
      ([h]) => {
        // no live tiles without the API
        if (h.status === 'fulfilled' && !h.value.missing) skybox.dynamicLayers().then(setDynList)
      },
    )
  }, [])
  const viewRef = useRef<(() => ViewState) | null>(null)
  const [renders, setRenders] = useState<RenderJob[]>([])
  // Shared renders: the site catalogue of all finished renders (all visitors see it), read at the start and every
  // 5 min. A shown one becomes a render row for the map only (not in this browser's render list).
  const [sharedAll, setSharedAll] = useState<gallery.SharedRender[]>([])
  const [sharedOn, setSharedOn] = useState<Record<string, RenderJob>>({})
  const [sharedBusy, setSharedBusy] = useState<string | null>(null)
  const [sharedErr, setSharedErr] = useState<{ key: string; msg: string } | null>(null)
  useEffect(() => {
    const ac = new AbortController()
    const load = () => gallery.loadShared(ac.signal).then(setSharedAll, () => {})
    load()
    const t = setInterval(load, 300_000)
    return () => {
      clearInterval(t)
      ac.abort()
    }
  }, [])
  const toggleShared = useCallback(
    (s: gallery.SharedRender) => {
      setSharedErr(null)
      if (sharedOn[s.key]) {
        setSharedOn((o) => {
          const n = { ...o }
          delete n[s.key]
          return n
        })
        return
      }
      setSharedBusy(s.key)
      gallery.sharedAsRender(s).then(
        (r) => {
          setSharedOn((o) => ({ ...o, [s.key]: r }))
          setSharedBusy(null)
        },
        (e) => {
          setSharedErr({ key: s.key, msg: e instanceof Error ? e.message : String(e) })
          setSharedBusy(null)
        },
      )
    },
    [sharedOn],
  )
  // newest first; without the expired ones (the catalogue can be 60 s old)
  const shared = useMemo(() => sharedAll.filter((s) => gallery.notExpired(s, now)).sort((a, b) => b.created - a.created), [sharedAll, now])
  // the map's render rows: this browser's renders, then the shown shared renders that are not one of them
  const mapRenders = useMemo(() => {
    const own = new Set(renders.map((r) => r.key).filter(Boolean))
    const extra = Object.values(sharedOn).filter((r) => !own.has(r.key))
    return extra.length ? [...renders, ...extra] : renders
  }, [renders, sharedOn])
  const sharedCtl = useMemo<SharedCtl>(() => ({ on: sharedOn, busy: sharedBusy, err: sharedErr, toggle: toggleShared }), [sharedOn, sharedBusy, sharedErr, toggleShared])
  // the Renders tab: this browser's renders (where it can render or a member is signed in) and the shared renders
  const rendersTab = renderMode != null || !!member || shared.length > 0
  const [batches, setBatches] = useState<BatchInfo[]>([])
  const [renderProfile, setRenderProfile] = useState('core')
  const [renderFetch, setRenderFetch] = useState(true)
  const [renderFilterId, setRenderFilterId] = useState('rgb')
  const renderFilters = useMemo(() => (skybox.FILTER_CHOICES.find((c) => c.id === renderFilterId) ?? skybox.FILTER_CHOICES[0]).filters, [renderFilterId])
  const [renderTelChoice, setRenderTel] = useState<batchLib.TelescopeSet>('roman')
  // public renders are Roman only (the API refuses other data): the choice stays, but does not apply there
  const renderTel: batchLib.TelescopeSet = renderMode === 'public' ? 'roman' : renderTelChoice
  const [jwstFilterId, setJwstFilterId] = useState('auto')
  // mix: one image from filters of both telescopes, each filter from its own telescope
  const [mixText, setMixText] = useState('F444W, F158, F062')
  const mixFilters = useMemo(() => mixText.toUpperCase().split(/[\s,/]+/).filter((f) => /^F\d+[A-Z0-9]*$/.test(f)), [mixText])
  // a JWST filter id is a preset id, or one filter name picked from the coverage list (for example F182M)
  const jwstFilters = useMemo(() => skybox.JWST_FILTER_CHOICES.find((c) => c.id === jwstFilterId)?.filters ?? (/^F\d+[WMN]2?$/.test(jwstFilterId) ? [jwstFilterId] : []), [jwstFilterId])
  const filtersFor = useCallback(
    (t: skybox.Telescope) => (t === 'roman' ? renderFilters : t === 'jwst' ? jwstFilters : mixFilters),
    [renderFilters, jwstFilters, mixFilters],
  )
  /** A Roman and a JWST render of the same box, shown in the compare view. */
  const [compare, setCompare] = useState<[RenderJob, RenderJob] | null>(null)
  // Roman L3 skycells the render API knows (or the published copy), with their state per filter. Loaded once and
  // after downloads; a new filter choice only computes the flags again (withFlags).
  const [cellIndex, setCellIndex] = useState<skybox.RenderableIndex | null>(null)
  const [cellsSeq, setCellsSeq] = useState(0)
  useEffect(() => {
    const ac = new AbortController()
    skybox.renderable(ac.signal).then(
      (r) => {
        if (!ac.signal.aborted) setCellIndex(r)
      },
      () => {},
    )
    return () => ac.abort()
  }, [cellsSeq])
  // After a MAST download the skycell states change. The list is 4 MB: reload it at most once per 5 s.
  const cellsTimer = useRef<number | undefined>(undefined)
  const reloadCellsSoon = useCallback(() => {
    window.clearTimeout(cellsTimer.current)
    cellsTimer.current = window.setTimeout(() => setCellsSeq((n) => n + 1), 5000)
  }, [])
  const cells = useMemo(() => skybox.withFlags(cellIndex?.cells ?? [], renderFilters), [cellIndex, renderFilters])
  const fields = useMemo(() => skybox.dataFields(cells), [cells])
  const patchRender = useCallback((id: string, f: (r: RenderJob) => RenderJob) => setRenders((rs) => rs.map((r) => (r.id === id ? f(r) : r))), [])

  /**
   * One render as a member's cloud job: POST /api/jobs (kind skybox), then poll GET /api/jobs/{id} (every 2.5 s
   * while it runs, 5 s while it waits) to its end. The result files are under data/skybox/ on the site.
   */
  const runCloudJob = useCallback(
    async (id: string, req: skybox.SkyboxRequest, mode: 'member' | 'public' = 'member') => {
      patchRender(id, (r) => ({ ...r, cloud: true, status: 'queued', stage: 'queued', started: Date.now() }))
      const tel = skybox.telescopeOf(req)
      // public: the server uses local data only and ignores fetch; the spec leaves it out
      const spec: Record<string, unknown> = { ra: req.ra, dec: req.dec, w: req.w, h: req.h, scale: req.scale, telescope: tel, profile: req.profile, ...(mode === 'member' ? { fetch: req.fetch } : {}) }
      if (req.filters.length) spec.filters = req.filters
      const label = `${skybox.TELESCOPE_TEXT[tel]} ${req.w.toFixed(1)}′ × ${req.h.toFixed(1)}′ ${req.profile} at ${req.ra.toFixed(3)} ${req.dec.toFixed(3)}`
      const ENDED = ['done', 'error', 'cancelled']
      try {
        let token: string | undefined
        let j: auth.CloudJob
        if (mode === 'public') {
          const first = await auth.submitPublicJob(spec, label)
          token = first.token
          j = first
        } else j = await auth.submitCloudJob('skybox', spec, label)
        const first = j
        patchRender(id, (r) => ({ ...r, job: first.id, publicToken: token, status: first.status, stage: (first.stage as skybox.JobStage) ?? (first.status as skybox.JobStage), queuePosition: first.queue_position ?? null }))
        while (!ENDED.includes(j.status)) {
          await new Promise((ok) => setTimeout(ok, j.status === 'queued' ? 5000 : 2500))
          j = mode === 'public' && token ? await auth.getPublicJob(j.id, token) : await auth.getCloudJob(j.id)
          const v = j
          patchRender(id, (r) => ({ ...r, status: v.status, stage: (v.stage as skybox.JobStage) ?? (v.status as skybox.JobStage), detail: v.detail, progress: v.progress ?? null, queuePosition: v.queue_position ?? null, elapsedS: v.elapsed_s }))
        }
        const res = (j.result ?? {}) as { status?: string; reason?: string; key?: string; wcs?: skybox.SkyboxWcs; cached?: boolean; files?: { name?: string; s3_key?: string }[] }
        const png = res.files?.find((f) => f.s3_key?.endsWith('.png'))
        const empty = j.status === 'done' && (res.status === 'empty' || !png)
        patchRender(id, (r) => ({
          ...r,
          status: empty ? 'empty' : j.status,
          stage: (empty ? 'empty' : j.status) as skybox.JobStage,
          detail: undefined,
          progress: null,
          queuePosition: null,
          elapsedS: j.elapsed_s,
          key: res.key,
          pngUrl: !empty && png?.s3_key ? auth.cloudFileUrl(png.s3_key) : undefined,
          result: res.key && res.wcs ? { key: res.key, png: png?.name ?? '', wcs: res.wcs, cached: res.cached, telescope: tel } : undefined,
          error: j.status === 'error' ? (j.error ?? 'render failed') : j.status === 'cancelled' ? 'cancelled' : empty ? (res.reason ?? 'no data in this box') : undefined,
        }))
      } catch (e) {
        patchRender(id, (r) => ({ ...r, status: 'error', stage: 'error', error: e instanceof Error ? e.message : String(e) }))
      }
    },
    [patchRender],
  )

  /** A finished cloud render of the member (from the Cloud jobs list) as a render row on the map. */
  const showCloudJob = useCallback(
    (j: auth.CloudJob) => {
      const sp = (j.spec ?? {}) as { ra?: number; dec?: number; width_arcmin?: number; height_arcmin?: number; scale_arcsec?: number; telescope?: skybox.Telescope; filters?: string[]; profile?: string; fetch?: boolean }
      const res = (j.result ?? {}) as { key?: string; wcs?: skybox.SkyboxWcs; files?: { name?: string; s3_key?: string }[] }
      const png = res.files?.find((f) => f.s3_key?.endsWith('.png'))
      if (!res.key || !res.wcs || !png?.s3_key || !auth.isSiteFile(png.s3_key) || sp.ra == null || sp.dec == null) return
      const id = `cloud-${j.id}`
      const row: RenderJob = {
        id,
        job: j.id,
        cloud: true,
        req: { ra: sp.ra, dec: sp.dec, w: sp.width_arcmin ?? 1, h: sp.height_arcmin ?? 1, scale: sp.scale_arcsec ?? skybox.NATIVE_SCALE, telescope: sp.telescope, filters: sp.filters ?? [], profile: sp.profile ?? '', fetch: !!sp.fetch },
        started: j.created * 1000,
        status: 'done',
        stage: 'done',
        elapsedS: j.elapsed_s,
        shown: true,
        key: res.key,
        pngUrl: auth.cloudFileUrl(png.s3_key),
        result: { key: res.key, png: png.name ?? '', wcs: res.wcs, telescope: sp.telescope },
      }
      setRenders((rs) => (rs.some((r) => r.id === id) ? rs.map((r) => (r.id === id ? { ...r, shown: true } : r)) : [row, ...rs]))
      const b = skybox.renderedBox(row)
      setTarget({ ra: b.ra, dec: b.dec, fov: (Math.max(b.w, b.h) / 60) * 1.3, seq: ++gotoSeq, frame: 'ICRS' })
    },
    [],
  )

  /** Send one request to the API and follow the job to its end. The row `id` must exist in `renders`. */
  const runJob = useCallback(
    async (id: string, req: skybox.SkyboxRequest) => {
      const mode = renderModeRef.current
      if (mode === 'member' || mode === 'public') return runCloudJob(id, req, mode)
      patchRender(id, (r) => ({ ...r, status: 'queued', stage: 'queued', started: Date.now() }))
      try {
        const j = await skybox.start(req)
        patchRender(id, (r) => ({ ...r, job: j.job, status: j.status, stage: j.stage, queuePosition: j.queue_position ?? null }))
        let downloaded = false
        const end = await skybox.follow(j.job, (u) => {
          if (u.stage === 'download') downloaded = true
          patchRender(id, (r) => ({ ...r, status: u.status, stage: u.stage, detail: u.detail, progress: u.progress ?? null, queuePosition: u.queue_position ?? null, elapsedS: u.elapsed_s }))
        })
        downloaded ||= (end.result?.fetch?.download?.done ?? 0) > 0
        patchRender(id, (r) => ({
          ...r,
          status: end.status,
          stage: end.stage,
          detail: end.detail,
          progress: null,
          queuePosition: null,
          elapsedS: end.elapsed_s,
          result: end.result,
          downloaded,
          snapped: end.snapped === true,
          pngUrl: end.png_url ?? (end.result?.png ? `/files/${end.result.png}` : undefined),
          key: end.result?.key,
          error: end.status === 'error' ? (end.error ?? end.message ?? end.detail ?? 'render failed') : end.status === 'empty' ? (end.result?.reason ?? 'no Roman data in this box') : undefined,
        }))
        if (downloaded) reloadCellsSoon() // downloaded coadds make their skycells ready
      } catch (e) {
        patchRender(id, (r) => ({ ...r, status: 'error', stage: 'error', error: e instanceof Error ? e.message : String(e) }))
      }
    },
    [patchRender, reloadCellsSoon, runCloudJob],
  )

  /** Render the current view, or a given box (ra, dec in degrees; w, h in arcmin) at the native pixel. */
  const startRender = useCallback(
    (box?: Box) => {
      const v = box ? null : viewRef.current?.()
      if (!box && !v) return
      const tels = batchLib.telescopes(renderTel)
      const pair = tels.length > 1 ? `p${Date.now()}` : undefined
      const rows: RenderJob[] = tels.map((telescope) => {
        // the same box and scale for both telescopes: the two PNGs are pixel-aligned
        const opts = { profile: renderProfile, fetch: renderFetch, filters: filtersFor(telescope), telescope }
        const req = box
          ? skybox.requestForView(box.ra, box.dec, box.w / 60, box.h / 60, (box.w * 60) / skybox.NATIVE_SCALE, opts)
          : skybox.requestForView(v!.ra, v!.dec, Math.min(v!.fovX, skybox.MAX_BOX_ARCMIN / 60), Math.min(v!.fovY, skybox.MAX_BOX_ARCMIN / 60), v!.widthPx, opts)
        // of a pair, only the Roman image shows on the map at first (the two cover the same box); the compare view shows both
        return { id: `r${Date.now()}-${telescope}-${Math.random().toString(36).slice(2, 6)}`, req, started: Date.now(), status: 'queued', stage: 'queued', shown: !pair || telescope === 'roman', skycell: box?.skycell, pair }
      })
      setRenders((rs) => [...rows, ...rs])
      for (const r of rows) runJob(r.id, r.req)
    },
    [renderProfile, renderFetch, filtersFor, renderTel, runJob],
  )
  const renderCell = useCallback((c: skybox.RenderableCell) => startRender(batchLib.cellBox(c)), [startRender])

  // ---- region batches: the server owns the queue (POST /batch); the app follows each batch and updates the rows
  const dlSeen = useRef(new Set<string>())
  const applyBatch = useCallback(
    (local: string, tel: skybox.Telescope, v: skybox.BatchView) => {
      const jobs = v.jobs ?? []
      // a tile that downloaded coadds changes the skycell list: reload it (once per tile)
      let newDownload = false
      for (const j of jobs) {
        const k = `${v.id}:${j.idx}`
        if (j.downloaded > 0 && !dlSeen.current.has(k)) {
          dlSeen.current.add(k)
          newDownload = true
        }
      }
      if (newDownload) reloadCellsSoon()
      const bySkycell = new Map(jobs.filter((j) => j.skycell).map((j) => [j.skycell!, j]))
      const byIdx = new Map(jobs.map((j) => [j.idx, j]))
      setRenders((rs) =>
        rs.map((r) => {
          if (r.batch !== local || skybox.telescopeOf(r.req) !== tel) return r
          const j = (r.skycell ? bySkycell.get(r.skycell) : undefined) ?? (r.idx != null ? byIdx.get(r.idx) : undefined)
          if (!j) return r
          return {
            ...r,
            job: j.job,
            status: j.status,
            stage: j.stage,
            detail: j.detail ?? undefined,
            progress: j.progress ?? null,
            queuePosition: j.queue_position ?? null,
            pngUrl: j.png_url ?? undefined,
            key: j.key ?? undefined,
            downloaded: j.downloaded > 0,
            req: { ...r.req, ...j.tile },
            error: j.error ?? (j.status === 'empty' ? 'no data in this tile' : undefined),
          }
        }),
      )
      setBatches((bs) =>
        bs.map((b) =>
          b.id !== local
            ? b
            : { ...b, server: b.server.map((x) => (x.tel === tel ? { ...x, id: v.id, status: v.status, downloadGb: v.download_gb, budgetReached: v.budget_reached, download: skybox.BATCH_ENDED.has(v.status) ? null : (v.download ?? null), queuePosition: v.queue_position ?? null } : x)) },
        ),
      )
    },
    [reloadCellsSoon],
  )
  const [regionMode, setRegionMode] = useState(false)
  // the analysis box tool (phase 2): a drawn box becomes a region of that render; Esc stops it
  const drawFor = regionsLib.useDrawFor()
  const onBox = useCallback(
    (corners: [number, number][] | null, why?: string) => {
      if (!drawFor) return
      if (!corners) return regionsLib.setMark(drawFor.key, { name: '', msg: why ?? 'The box was not taken.' })
      const rs = regionsLib.getRegions(drawFor.key)
      if (rs.length >= regionsLib.UI_MAX_REGIONS) return regionsLib.setDrawFor(null)
      regionsLib.setRegions(drawFor.key, [...rs, { name: regionsLib.newName(rs), poly: regionsLib.boxFromCorners(corners), control: null, mask_sources: true }])
      if (rs.length + 1 >= regionsLib.UI_MAX_REGIONS) regionsLib.setDrawFor(null)
    },
    [drawFor],
  )
  useEffect(() => {
    if (!drawFor) return
    const k = (e: KeyboardEvent) => {
      if (e.key === 'Escape') regionsLib.setDrawFor(null)
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [drawFor])
  // the target Mark tool: Esc stops it
  useEffect(() => {
    if (!tSnap.markTool) return
    const k = (e: KeyboardEvent) => {
      if (e.key === 'Escape') targets.setMarkTool(false)
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [tSnap.markTool])
  // an opened target or a new-target form shows in the Targets tab
  useEffect(() => {
    if (tSnap.open || tSnap.draft) setTab('targets')
  }, [tSnap.open, tSnap.draft, setTab])
  // the regions of the open analysis panels, for the map
  const openKeys = analysis.useOpenKeys()
  const allRegions = regionsLib.useAllRegions()
  const mapRegions = useMemo(() => allRegions.filter((x) => openKeys.includes(x.key)), [allRegions, openKeys])
  const [region, setRegion] = useState<Region | null>(null)
  const [regionMsg, setRegionMsg] = useState<string | null>(null)
  const [split, setSplit] = useState<SplitMode>('skycell')
  const planTiles = useMemo(() => (region ? batchLib.planTiles(region, split, renderFetch, renderFilters, renderTel) : []), [region, split, renderFetch, renderFilters, renderTel])
  const onRegion = useCallback((r: Region | null, why?: string) => {
    setRegionMode(false)
    setRegion(r)
    setRegionMsg(r ? null : (why ?? null))
  }, [])
  const closePlan = useCallback(() => {
    setRegion(null)
    setRegionMode(false)
    setRegionMsg(null)
  }, [])
  useEffect(() => {
    if (!regionMode && !region && !regionMsg) return
    const k = (e: KeyboardEvent) => {
      if (e.key === 'Escape') closePlan()
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [regionMode, region, regionMsg, closePlan])
  const startBatch = useCallback(() => {
    const tels = batchLib.telescopes(renderTel)
    if (!region || !planTiles.length || planTiles.length * tels.length > batchLib.BATCH_MAX) return
    const id = `batch${++batchSeq}-${Date.now()}`
    // Roman skycell split: send the skycell names (the server takes each skycell's exact box). Otherwise, and for
    // pairs, send explicit boxes: the same boxes for both telescopes keep each pair pixel-aligned.
    const bySkycell = split === 'skycell' && renderTel === 'roman'
    const tiles = planTiles.map((b) => {
      const q = skybox.requestForView(b.ra, b.dec, b.w / 60, b.h / 60, (b.w * 60) / skybox.NATIVE_SCALE, { profile: renderProfile, fetch: renderFetch })
      return { ra: q.ra, dec: q.dec, w: q.w, h: q.h, scale: q.scale }
    })
    const rows: RenderJob[] = planTiles.flatMap((b, i) =>
      tels.map((telescope) => ({
        id: `${id}-${i}-${telescope}`,
        idx: i,
        req: { ...tiles[i], telescope, filters: filtersFor(telescope), profile: renderProfile, fetch: renderFetch },
        started: Date.now(),
        status: 'queued',
        stage: 'queued',
        // the images of a batch stay hidden: hundreds of full-resolution PNGs exceed the GPU memory of a browser;
        // the live tiles show the same data
        shown: false,
        batch: id,
        skycell: b.skycell,
        pair: tels.length > 1 ? `${id}-${i}` : undefined,
      })),
    )
    const progs = renderTel === 'jwst' ? [] : [...new Set(batchLib.usableCells(region, renderFetch, renderFilters).map((c) => c.program))].sort((a, b) => a - b)
    const radius = Math.max(...region.corners.map(([a, d]) => sepDeg(region.center[0], region.center[1], a, d)))
    const label = `${progs.length ? `Roman ${progs.join(', ')}` : 'Region'} · ${planTiles.length} ${bySkycell ? 'skycells' : 'tiles'}${
      renderTel === 'both' ? ', Roman + JWST' : renderTel === 'jwst' ? ', JWST' : renderTel === 'mix' ? `, mixed ${mixFilters.join(' / ')}` : ''
    }`
    setRenders((rs) => [...rows, ...rs])
    setBatches((bs) => [
      { id, label, created: Date.now(), n: rows.length, fetch: renderFetch, ra: region.center[0], dec: region.center[1], fov: Math.max(0.1, radius * 2.4), server: tels.map((tel) => ({ tel, id: null })) },
      ...bs,
    ])
    closePlan()
    for (const tel of tels) {
      const body: skybox.BatchRequest = {
        ...(bySkycell ? { skycells: planTiles.map((b) => b.skycell!), scale: skybox.NATIVE_SCALE } : { tiles }),
        telescope: tel,
        filters: filtersFor(tel),
        profile: renderProfile,
        fetch: renderFetch,
        label: tels.length > 1 ? `${label} (${skybox.TELESCOPE_TEXT[tel]})` : label,
      }
      skybox
        .startBatch(body)
        .then((v) => {
          applyBatch(id, tel, v)
          return skybox.followBatch(v.id, (u) => applyBatch(id, tel, u))
        })
        .catch((e) => {
          const msg = e instanceof Error ? e.message : String(e)
          setRenders((rs) => rs.map((r) => (r.batch === id && skybox.telescopeOf(r.req) === tel && !skybox.isEnded(r.status) ? { ...r, status: 'error', stage: 'error', error: msg } : r)))
          setBatches((bs) => bs.map((b) => (b.id !== id ? b : { ...b, server: b.server.map((x) => (x.tel === tel ? { ...x, status: 'error', error: msg } : x)) })))
        })
    }
  }, [region, planTiles, renderProfile, renderFetch, renderFilters, filtersFor, mixFilters, renderTel, split, closePlan, applyBatch])
  const cancelBatch = useCallback(
    (id: string) => {
      // queued tiles become "cancelled" on the server; running tiles finish. The follow loop gets the new states.
      for (const x of batches.find((b) => b.id === id)?.server ?? []) if (x.id) skybox.cancelBatch(x.id).catch(() => {})
    },
    [batches],
  )
  const removeBatch = useCallback((id: string) => {
    setRenders((rs) => rs.filter((r) => r.batch !== id))
    setBatches((bs) => bs.filter((b) => b.id !== id))
  }, [])

  // ---- stitched exports (POST /export): one seamless image of a box or of a finished batch
  const [exports, setExports] = useState<ExportInfo[]>([])
  const patchExport = useCallback((id: string, f: (e: ExportInfo) => ExportInfo) => setExports((es) => es.map((e) => (e.id === id ? f(e) : e))), [])
  const runExport = useCallback(
    async (q: skybox.ExportRequest): Promise<void> => {
      let v: skybox.ExportView
      try {
        v = await skybox.startExport(q)
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e)
        // PNG and FITS have a lower size limit than the TIFF: try again with the TIFF only
        if (q.formats.length > 1 && /png|fits|16384|16,384/i.test(msg)) return runExportRef.current({ ...q, formats: ['tiff'] })
        setExports((es) => [{ id: `failed-${Date.now()}`, label: q.label, view: { id: '', status: 'error' }, shown: false, error: msg }, ...es])
        return
      }
      setExports((es) => [{ id: v.id, label: q.label, view: v, shown: false }, ...es])
      try {
        await skybox.followExport(v.id, (u) => patchExport(v.id, (e) => ({ ...e, view: u })))
      } catch (e) {
        patchExport(v.id, (x) => ({ ...x, error: e instanceof Error ? e.message : String(e) }))
      }
    },
    [patchExport],
  )
  const runExportRef = useRef(runExport)
  runExportRef.current = runExport
  const stitchBatch = useCallback(
    (b: BatchInfo) => {
      for (const x of b.server)
        if (x.id && x.status === 'done')
          runExport({ batch: x.id, formats: ['tiff', 'png'], label: `${b.label}${b.server.length > 1 ? ` (${skybox.TELESCOPE_TEXT[x.tel]})` : ''}, stitched` })
    },
    [runExport],
  )
  const exportRegion = useCallback(
    (scale: number, fits: boolean) => {
      if (!region) return
      const box = batchLib.regionBox(region)
      const both = renderTel === 'both'
      const tel: skybox.Telescope = both ? 'roman' : renderTel
      runExport({
        ...box,
        scale,
        telescope: tel,
        filters: filtersFor(tel),
        profile: renderProfile,
        fetch: renderFetch,
        formats: fits ? ['tiff', 'png', 'fits'] : ['tiff', 'png'],
        // Roman + JWST as one image: JWST over Roman (the composite of the export)
        overlay: both ? { telescope: 'jwst', filters: jwstFilters, profile: renderProfile, opacity: EXPORT_OVERLAY_OPACITY } : undefined,
        label: `${box.w.toFixed(1)}′ × ${box.h.toFixed(1)}′ at ${fmtRaDec(box.ra, box.dec)}${both ? ', JWST over Roman' : ''}`,
      })
      closePlan()
      setTab('renders')
    },
    [region, renderTel, filtersFor, jwstFilters, renderProfile, renderFetch, runExport, closePlan, setTab],
  )
  const showExport = useCallback(
    async (id: string, on: boolean) => {
      const e = exports.find((x) => x.id === id)
      if (!e) return
      if (on && !e.wcs && e.view.meta_url) {
        try {
          const wcs = await skybox.exportWcs(e.view.meta_url)
          patchExport(id, (x) => ({ ...x, wcs, shown: true }))
        } catch (err) {
          patchExport(id, (x) => ({ ...x, error: err instanceof Error ? err.message : String(err) }))
        }
        return
      }
      patchExport(id, (x) => ({ ...x, shown: on }))
    },
    [exports, patchExport],
  )
  const cancelExport = useCallback((id: string) => skybox.cancelExport(id).catch(() => {}), [])
  const removeExport = useCallback((id: string) => setExports((es) => es.filter((e) => e.id !== id)), [])
  // stitched exports and the surface-brightness maps of analyses: image layers on their own WCS
  const sbMaps = analysis.useSbMaps()
  const exportImages = useMemo(
    () => [
      ...exports.filter((e) => e.wcs && e.view.files?.['image.png']).map((e) => ({ id: e.id, url: skybox.fileUrl(e.view.files!['image.png'].url), wcs: e.wcs!, shown: e.shown })),
      ...sbMaps.map((m) => ({ ...m, name: `Surface-brightness map ${m.id.slice(3)}` })),
    ],
    [exports, sbMaps],
  )

  const programTitle = useMemo(() => {
    const m = new Map<number, string>()
    for (const v of data?.roman ?? []) if (!m.has(v.program)) m.set(v.program, v.title)
    return m
  }, [data])

  const setImageryEnabled = useCallback((on: boolean) => setLayers((l) => ({ ...l, imagery: on })), [])

  // A file that loads at its first use is in: draw again. The data object stays the same object (the map and the
  // loader hold it; loadDeferred fills its arrays), so a counter makes the panels that list those files update.
  const [deferredSeq, setDeferredSeq] = useState(0)
  useEffect(() => onDeferred(() => setDeferredSeq((n) => n + 1)), [])
  // the Coverage tab lists the overlaps
  useEffect(() => {
    if (tab === 'coverage' && data) void loadDeferred(data, 'overlaps')
  }, [tab, data])
  useEffect(() => {
    loadSkyData().then((d) => {
      const hv = hashView(d)
      if (hv?.product) {
        setSel({ kind: 'product', item: hv.product })
        setImageryShown(showOnly(defaultShown(d.imagery.products), d.imagery.products, hv.product))
      }
      if (hv && hv.view.fov < 25) setProjection('TAN')
      setData(d)
    }, (e) => setError(String(e)))
  }, [])
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 30_000)
    return () => clearInterval(t)
  }, [])

  // Stable callbacks: the panel sections are memo components, so a zoom re-renders only the Layers section.
  const goto = useCallback((ra: number | null, dec: number | null, f = 2) => {
    if (ra == null || dec == null) return
    setProjection((p) => (p === 'AIT' || p === 'MOL' ? 'SIN' : p))
    setTarget({ ra, dec, fov: f, seq: ++gotoSeq, frame: 'ICRS' })
  }, [])

  // ---- guided tour: offered once at the first visit (remembered in this browser), then "Tour" under the title
  // which tour runs: the general one, the rendering one, or none
  const [touring, setTouringState] = useState<'main' | 'render' | null>(null)
  const setTouring = useCallback((on: boolean) => setTouringState(on ? 'main' : null), [])
  const [tourOffered, setTourOffered] = useState(() => localStorage.getItem(TOUR_KEY) != null)
  const answerTour = useCallback((take: boolean) => {
    localStorage.setItem(TOUR_KEY, take ? 'taken' : 'declined')
    setTourOffered(true)
    if (take) setTouring(true)
  }, [setTouring])
  const tourTab = useCallback((t: string) => setTab(t as Tab), [setTab])
  const startRenderTour = useCallback(() => setTouringState('render'), [])
  const tourGoto = useCallback((ra: number, dec: number, fov: number) => goto(ra, dec, fov), [goto])
  const tourSteps = useMemo((): TourStep[] => {
    const publicRender = renderMode === 'public'
    return [
      {
        target: '.sky',
        view: { ra: 80.9, dec: -69.7, fov: 12 },
        title: 'The sky map',
        text: 'Orange: where Roman has looked. Blue: JWST. Pink: where both have looked (here the Large Magellanic Cloud). Drag to move the sky; scroll or pinch to zoom.',
      },
      { target: '.legend', title: 'Colours', text: 'The legend names each colour. JWST programs have the colour of the year of their newest visit.' },
      {
        target: 'form.search',
        tab: 'find',
        title: 'Find an object',
        text: 'Type a name, for example NGC 1316, M 31 or 47 Tuc. The map goes there, and the card lists the Roman skycells that cover the object.',
      },
      {
        target: '.sky',
        view: { ra: 50.67, dec: -37.21, fov: 0.6 },
        title: 'Click for details',
        text: 'Click an outline or a coloured area to see its visit, program or skycell. Here: Fornax A in Roman data. Below 15°, green squares are Roman skycells with data.',
      },
      { target: '.sky-nav', title: 'Jump to', text: "These buttons go to JWST's pointing now, Roman's latest visit, the Roman imagery of the pipeline, or the whole sky." },
      { target: '.tab-body:not([hidden]) .toggles', tab: 'layers', title: 'Layers', text: 'Turn outlines and coverage maps on or off. Revisit depth shows how often each place was observed.' },
      { target: '.tab-body:not([hidden]) .block', tab: 'coverage', title: 'Coverage', text: 'Where Roman and JWST have both looked, and what JWST observes this week.' },
      {
        target: '.render-bar',
        when: renderMode != null,
        title: 'Render a view',
        text: publicRender
          ? 'Zoom in to a field with Roman data and click Render view. The pipeline server makes a colour image of the view; it shows on the map and in the Renders tab. Public renders wait for free time on the server.'
          : 'Zoom in and click Render view: the pipeline makes a colour image of the view from Roman data. It shows on the map and in the Renders tab.',
      },
      {
        target: '.account',
        when: auth.authConfigured,
        title: 'Members',
        text: 'Members sign in for priority on the render server, downloads of missing data from MAST, and a list of their cloud jobs.',
      },
      { target: '.tabs [data-tab="help"]', title: 'Help', text: 'The Help tab explains each part again. "Tour" under the title starts this tour again.' },
    ]
  }, [renderMode])
  // the rendering tour: the render bar, a skycell's data, and the Renders tab (only where a render bar shows)
  const renderTourSteps = useMemo((): TourStep[] => {
    const pub = renderMode === 'public'
    return [
      {
        target: '[data-tour="filters"]',
        view: { ra: 50.67, dec: -37.21, fov: 0.5 },
        title: 'Filters',
        text: 'The colour set F213, F158, F062 makes red, green and blue from the longest to the shortest wavelength. One filter makes a gray image. The Help tab lists the filters.',
      },
      {
        target: '[data-tour="profile"]',
        title: 'Profile',
        text: 'The profile sets the colour and the stretch: core for bright cores and dust lanes, lsb for faint structure, ratio for physical colour, and others. Help lists them all. The data do not change.',
      },
      {
        target: '[data-tour="mast"]',
        when: !pub,
        title: 'MAST download',
        text: 'On: the server first downloads coadds that are only in MAST (slower; within your limit). Off: only the data already on the pipeline server.',
      },
      {
        target: '[data-tour="render"]',
        title: 'Render view',
        text: pub
          ? "Zoom in below 1° to a field with Roman data and click. The button is off where the pipeline server has no data for this view. The image covers the view, a little larger, on the server's grid."
          : "Zoom in below 1° and click. The image covers the view (at most 60′ a side and 8,192 px), a little larger, on the server's grid, so that nearby renders reuse one image.",
      },
      {
        target: '.sky',
        view: { ra: 50.67, dec: -37.21, fov: 0.3 },
        title: 'Data in a skycell',
        text: 'Green squares are Roman skycells (4.6′ each). Click one: the card lists each filter, where its data are (on the pipeline server, or in MAST) and the exposure time, and it can render the skycell.',
      },
      {
        target: '.tabs [data-tab="renders"]',
        title: 'Your renders',
        text: pub
          ? 'Each render has a row in the Renders tab: its place in the queue, its progress, then the image on the map with its PNG and JSON (the sky position of each pixel). Public images stay for 30 days.'
          : 'Each render has a row in the Renders tab: the stage and progress, then the image on the map with its PNG and JSON (the sky position of each pixel). Members also see their cloud jobs and limits there.',
      },
    ]
  }, [renderMode])

  const active = useMemo(() => {
    let running = 0
    let waiting = 0
    for (const r of renders) {
      if (r.status === 'planned' || r.status === 'queued') waiting++
      else if (!skybox.isEnded(r.status)) running++
    }
    // a running export counts as one running job
    running += exports.filter((e) => !e.error && !['done', 'error', 'cancelled'].includes(e.view.status)).length
    return { running, waiting }
  }, [renders, exports])
  const startView = useCallback(() => startRender(), [startRender])
  const openCompare = useCallback(
    (pair: string) => {
      const ps = renders.filter((r) => r.pair === pair && r.status === 'done')
      const a = ps.find((r) => skybox.telescopeOf(r.req) === 'roman')
      const b = ps.find((r) => skybox.telescopeOf(r.req) === 'jwst')
      if (a && b) setCompare([a, b])
    },
    [renders],
  )
  const getView = useCallback(() => viewRef.current?.() ?? null, [])
  const openRenders = useCallback(() => setTab('renders'), [setTab])

  if (error) return <div className="fatal">{error}</div>
  if (!data) return <div className="fatal">Loading data files…</div>

  // Start on the JWST pointing at a wide field, so the first view shows real sky with context.
  const jp = jwstPointing(data, now)
  const lr = data.meta.roman.latest_sky_visit
  const hv = hashView(data)
  const initial: InitialView = hv ? hv.view : jp && jp.ra != null && jp.dec != null
    ? { ra: jp.ra, dec: jp.dec, fov: START_FOV }
    : lr ? { ra: lr.ra, dec: lr.dec, fov: START_FOV } : { ra: 266.405, dec: -28.936, fov: START_FOV }
  const nav = {
    jwst: () => {
      const v = jwstPointing(data, Date.now())
      if (v) {
        select({ kind: 'schedule', item: v })
        goto(v.ra, v.dec, 30)
      }
    },
    roman: () => {
      if (lr) {
        select({ kind: 'roman', item: lr })
        goto(lr.ra, lr.dec, 30)
      }
    },
    imagery: () => {
      const p = [...data.imagery.products].sort((a, b) => b.built.localeCompare(a.built))[0]
      if (p) {
        select({ kind: 'product', item: p })
        goto(p.ra, p.dec, p.fov_deg)
      }
    },
    sky: () => {
      // whole sky in Galactic coordinates: the Milky Way runs along the equator of the map
      setProjection('AIT')
      setTarget({ ra: 266.405, dec: -28.936, fov: 360, seq: ++gotoSeq, frame: 'galactic' })
    },
  }
  const busy = active.running + active.waiting

  return (
    <div className="app">
      <aside className="panel">
        <header className="brand">
          <h1>Roman and JWST Sky</h1>
          <p className="sub">
            Data built {fmtUtc(data.meta.generated)} ({fmtAge(data.meta.generated, now)})
          </p>
          <AccountLine member={member} error={signInError} />
          <p className="sub tour-line">
            {!tourOffered ? (
              <>
                New here?{' '}
                <button className="link-btn" onClick={() => answerTour(true)}>
                  Take the tour
                </button>
                {' · '}
                <button className="link-btn" onClick={() => answerTour(false)}>
                  Not now
                </button>
              </>
            ) : (
              <button className="link-btn" onClick={() => setTouring(true)}>
                Tour
              </button>
            )}
          </p>
        </header>
        <nav className="tabs" role="tablist" aria-label="Panel sections">
          {TABS.filter(([k]) => (rendersTab || k !== 'renders')).map(([k, label]) => (
            <button key={k} role="tab" data-tab={k} aria-selected={tab === k} className={tab === k ? 'on' : ''} onClick={() => setTab(k)}>
              {label}
              {k === 'renders' && busy > 0 && <span className="tab-count">{busy}</span>}
            </button>
          ))}
        </nav>
        <div className="tab-body" hidden={tab !== 'find' && !(!rendersTab && tab === 'renders')}>
          <ObjectSearch goto={goto} select={select} />
          <DatasetsPanel goto={goto} />
          <DataPanel fields={fields} index={cellIndex} filters={renderFilters} titles={programTitle} goto={goto} publicMode={publicMode} />
        </div>
        <div className="tab-body" hidden={tab !== 'imagery'}>
          <Imagery
            data={data}
            shown={shownIds}
            setShown={setImageryShown}
            opacity={imageryOpacity}
            setOpacity={setImageryOpacity}
            clean={imageryClean}
            setClean={setImageryClean}
            enabled={layers.imagery}
            setEnabled={setImageryEnabled}
            dynList={dynList}
            dynOn={dynOn}
            setDynOn={setDynOn}
            dynLayer={dynLayer}
            setDynLayer={setDynLayer}
            goto={goto}
            select={select}
          />
        </div>
        <div className="tab-body" hidden={tab !== 'renders' || !rendersTab}>
          {member && <CloudJobs member={member} show={showCloudJob} submitted={renders.filter((r) => r.cloud && r.job).length} />}
          {renderMode != null && (
          <RenderPanel
            api={api}
            cloud={renderMode !== 'local'}
            note={renderMode === 'public' ? 'Public renders use the data on the pipeline server and run when it has free time; members have priority. The images stay available for 30 days, and all visitors see them in the shared renders.' : undefined}
            renders={renders}
            setRenders={setRenders}
            batches={batches}
            cancelBatch={cancelBatch}
            removeBatch={removeBatch}
            stitchBatch={stitchBatch}
            exports={exports}
            showExport={showExport}
            cancelExport={cancelExport}
            removeExport={removeExport}
            openCompare={openCompare}
            goto={goto}
            member={!!member}
          />
          )}
          <SharedList shared={shared} ctl={sharedCtl} goto={goto} select={select} fitsMode={fitsMode} />
        </div>
        <div className="tab-body" hidden={tab !== 'targets'}>
          <TargetsTab goto={goto} />
        </div>
        <div className="tab-body" hidden={tab !== 'coverage'}>
          <Now data={data} now={now} goto={goto} select={select} />
          <OverlapSummary data={data} seq={deferredSeq} goto={goto} select={select} />
        </div>
        <div className="tab-body" hidden={tab !== 'layers'}>
          <LayerControls
            layers={layers}
            setLayers={setLayersByUser}
            survey={survey}
            setSurvey={setSurvey}
            blend={blend}
            setBlend={setBlend}
            sky={sky}
            setSky={setSky}
            projection={projection}
            setProjection={setProjection}
            fov={fov}
            depthAvailable={!!data.depth}
            groupsAvailable={!!data.jwstGroups}
          />
          <Sources data={data} />
        </div>
        <div className="tab-body" hidden={tab !== 'help'}>
          <Help startTour={() => setTouring(true)} startRenderTour={startRenderTour} renderMode={renderMode} presets={presets} />
        </div>
      </aside>
      <main className="main">
        <SkyView
          data={data}
          layers={layers}
          survey={survey}
          blend={blend}
          sky={sky}
          projection={projection}
          initial={initial}
          target={target}
          nowMs={now}
          imageryShown={shownIds}
          imageryOpacity={imageryOpacity}
          imageryClean={imageryClean}
          clean={clean}
          renders={mapRenders}
          shared={shared}
          dynUrl={dynUrl}
          selectedObject={sel?.kind === 'object' ? sel.item : null}
          selectedCell={sel?.kind === 'skycell' ? sel.item : null}
          cells={cells}
          fields={fields}
          viewRef={viewRef}
          regionMode={regionMode && !drawFor && !tSnap.markTool}
          boxTool={!!drawFor && !tSnap.markTool}
          onBox={onBox}
          analysisRegions={mapRegions}
          targets={mapTargets}
          candidates={mapCands}
          markTool={tSnap.markTool}
          onMark={targets.marked}
          onRegion={onRegion}
          region={region}
          planTiles={planTiles}
          exportImages={exportImages}
          onSelect={select}
          onFov={setFov}
        />
        {/* the map buttons, and the legend below them (one column: the legend starts where the buttons end) */}
        <div className="map-right">
          <nav className="sky-nav" aria-label="Move the view">
            <button onClick={nav.jwst}>
              <i style={{ background: COLORS.jwst }} />
              JWST pointing
            </button>
            <button onClick={nav.roman}>
              <i style={{ background: COLORS.roman }} />
              Roman latest
            </button>
            {data.imagery.products.length > 0 && (
              <button onClick={nav.imagery}>
                <i style={{ background: COLORS.imagery }} />
                Roman imagery
              </button>
            )}
            <button onClick={nav.sky}>Whole sky</button>
            <button onClick={toggleHide} aria-pressed={clean} title={clean ? 'Show the layers that were on before' : 'Hide all outlines, coverage maps, markers, the grid and the legend; the imagery stays'}>
              {clean ? 'Show layers' : 'Hide layers'}
            </button>
            <button onClick={() => setSky(!sky)} aria-pressed={!sky}>
              {sky ? 'Hide background sky' : 'Show background sky'}
            </button>
          </nav>
          {!clean && <Legend depth={layers.depth && !!data.depth} groups={layers.jwstFoot && layers.jwstGroup && !!data.jwstGroups} targetGroups={[...new Set(mapTargets.map((t) => t.group))]} candidates={mapCands.length > 0} />}
        </div>
        {renderMode != null && (
        <RenderBar
          api={api}
          mode={renderMode}
          cloudHealth={cloud}
          covers={renderMode === 'public' && localCells ? (b) => auth.publicCovered(localCells, b, renderFilters) : null}
          onHelp={startRenderTour}
          presets={presets}
          filterId={renderFilterId}
          setFilterId={setRenderFilterId}
          tel={renderTel}
          setTel={setRenderTel}
          jwstFilterId={jwstFilterId}
          setJwstFilterId={setJwstFilterId}
          mixText={mixText}
          setMixText={setMixText}
          getView={getView}
          profile={renderProfile}
          setProfile={setRenderProfile}
          fetchData={renderFetch}
          setFetchData={setRenderFetch}
          fov={fov}
          startView={startView}
          regionMode={regionMode}
          setRegionMode={setRegionMode}
          running={active.running}
          waiting={active.waiting}
          openRenders={openRenders}
        />
        )}
        {(region || regionMsg) && (
          <PlanCard
            region={region}
            message={regionMsg}
            tiles={planTiles}
            split={split}
            setSplit={setSplit}
            fetchData={renderFetch}
            filters={renderFilters}
            filterId={renderFilterId}
            setFilterId={setRenderFilterId}
            jwstFilters={jwstFilters}
            mixFilters={mixFilters}
            tel={renderTel}
            profile={renderProfile}
            start={startBatch}
            exportRegion={exportRegion}
            close={closePlan}
          />
        )}
        {compare && <CompareView pair={compare} close={() => setCompare(null)} />}
        {touring && <Tour key={touring} steps={touring === 'render' ? renderTourSteps : tourSteps} onClose={() => setTouring(false)} openTab={tourTab} goto={tourGoto} />}
        {sel && sel.kind !== 'target' && sel.kind !== 'candidate' && <SelectionCard sel={sel} close={() => setSel(null)} goto={goto} now={now} data={data} select={select} renderCell={renderCell} renderBox={startRender} filters={renderFilters} setFilterId={setRenderFilterId} fetchData={renderFetch} canRender={renderMode != null && !(renderMode === 'public' && cloud?.public !== 'open')} sharedCtl={sharedCtl} fitsMode={fitsMode} />}
      </main>
    </div>
  )
}

// ------------------------------------------------------------------ Member login and cloud jobs

/** The member line under the title: sign-in, or the member's e-mail and groups and sign-out. */
function AccountLine({ member, error }: { member: auth.Member | null; error: string | null }) {
  const [busy, setBusy] = useState(false)
  if (!auth.authConfigured) return null
  const go = (f: () => Promise<void>) => {
    setBusy(true)
    f().catch(() => setBusy(false)) // a redirect follows on success
  }
  return (
    <p className="sub account">
      {member ? (
        <>
          {member.email}
          {member.groups.length ? ` · ${member.groups.join(', ')}` : ' · no member group'}{' '}
          <button className="link-btn" onClick={() => go(auth.signOut)} disabled={busy}>
            Sign out
          </button>
        </>
      ) : (
        <button className="link-btn" onClick={() => go(auth.signIn)} disabled={busy}>
          Member sign-in
        </button>
      )}
      {error && <span className="warn"> Sign-in failed: {error}</span>}
    </p>
  )
}

const CLOUD_STATUS_TEXT: Record<string, string> = {
  queued: 'waiting in the queue',
  running: 'running',
  done: 'done',
  error: 'failed',
  cancelled: 'cancelled',
}

/** The member's tier and limits (GET /api/me) and cloud jobs (GET /api/jobs): cancel, and show a render on the map. */
function CloudJobs({ member, show, submitted }: { member: auth.Member; show: (j: auth.CloudJob) => void; submitted: number }) {
  const [jobs, setJobs] = useState<auth.CloudJob[] | null>(null)
  const [me, setMe] = useState<auth.CloudMe | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [seq, setSeq] = useState(0)
  useEffect(() => {
    const ac = new AbortController()
    auth.cloudMe(ac.signal).then(setMe, () => {})
    auth.myCloudJobs(ac.signal).then(
      (j) => {
        setJobs(j)
        setErr(null)
      },
      (e) => {
        if (ac.signal.aborted) return
        // a 403 from the API: no member group; a 403 from the WAF (text): the region block, shown as it is
        setErr(e instanceof auth.AuthError && e.status === 403 && e.fromApi ? 'Your account is not in a member group yet: ask the administrator.' : e instanceof Error ? e.message : String(e))
      },
    )
    return () => ac.abort()
  }, [seq, member.email, submitted])
  // while a job waits or runs, refresh the list every 10 s (a new job of this tab also starts that)
  const active = jobs?.some((j) => j.status === 'queued' || j.status === 'running') ?? false
  useEffect(() => {
    if (!active) return
    const t = setTimeout(() => setSeq((n) => n + 1), 10_000)
    return () => clearTimeout(t)
  }, [active, seq])
  return (
    <section className="block">
      <h2>Cloud jobs</h2>
      {me && (
        <p className="fine">
          {me.member && me.limits
            ? `Tier ${me.tier}: ${me.limits.jobs_per_day ?? '?'} jobs per day, ${me.limits.active_jobs ?? '?'} queued or running at a time, MAST downloads up to ${me.limits.max_budget_gb ?? '?'} GB per job${me.limits.max_export_side ? `, exports up to ${me.limits.max_export_side.toLocaleString()} px a side` : ''}.`
            : 'Your account is not in a member group yet: ask the administrator.'}
        </p>
      )}
      {err ? <p className="warn">{err}</p> : !jobs ? <p className="fine">Loading…</p> : !jobs.length ? <p className="fine">No cloud jobs yet.</p> : null}
      {jobs && jobs.length > 0 && (
        <ul className="list">
          {jobs.map((j) => (
            <li key={j.id} className="render-row">
              <div className="render-body">
                <span className="row-title">
                  {j.label || j.kind}{' '}
                  <span className={`count ${j.status === 'error' ? 'bad' : ''}`}>{CLOUD_STATUS_TEXT[j.status] ?? j.status}</span>
                </span>
                <span className="row-meta">
                  {j.kind} · {fmtUtc(new Date(j.created * 1000).toISOString())}
                  {j.elapsed_s != null ? ` · ${Math.round(j.elapsed_s)} s` : ''}
                  {j.result?.files?.length ? ` · ${j.result.files.length} files` : ''}
                  {j.cancel_requested ? ' · cancel requested' : ''}
                </span>
                {j.status === 'running' && j.progress && (j.progress.files_total || j.progress.bytes_total) ? (
                  <ProgressLine p={j.progress} />
                ) : (
                  j.status === 'running' && (j.stage || j.detail) && <span className="row-meta">{[j.stage, j.detail].filter(Boolean).join(': ')}</span>
                )}
                {j.status === 'queued' && j.queue_position ? <span className="row-meta">Number {j.queue_position} in the queue</span> : null}
                {j.error && <span className="row-meta warn">{j.error}</span>}
                <span className="render-actions">
                  {j.kind === 'skybox' && j.status === 'done' && (j.result as { wcs?: unknown } | undefined)?.wcs != null && (
                    <button className="link-btn" onClick={() => show(j)}>
                      Show on map
                    </button>
                  )}
                  {(j.status === 'queued' || j.status === 'running') && !j.cancel_requested && (
                    <button
                      className="link-btn"
                      onClick={() =>
                        auth.cancelCloudJob(j.id).then(
                          () => setSeq((n) => n + 1),
                          (e) => setErr(e instanceof Error ? e.message : String(e)),
                        )
                      }
                    >
                      Cancel
                    </button>
                  )}
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
      <button className="link-btn" onClick={() => setSeq((n) => n + 1)}>
        Refresh
      </button>
    </section>
  )
}

// ------------------------------------------------------------------ Render bar (on the map)

const RenderBar = memo(function RenderBar(p: {
  api: { ok: boolean; detail: string } | null
  /**
   * local: the C240 render API; member: the member's cloud jobs; public: anonymous cloud jobs (local data only, lower
   * priority). Region batches and the JWST check need the local API.
   */
  mode: 'local' | 'member' | 'public'
  cloudHealth: auth.CloudHealth | null
  /** Starts the rendering tour. */
  onHelp?: () => void
  /** Public mode: does local data cover a box (w, h in arcmin)? null: not known (the API still decides). */
  covers: ((b: { ra: number; dec: number; w: number; h: number }) => boolean) | null
  presets: skybox.ProfilePreset[]
  filterId: string
  setFilterId: (s: string) => void
  tel: batchLib.TelescopeSet
  setTel: (t: batchLib.TelescopeSet) => void
  jwstFilterId: string
  setJwstFilterId: (s: string) => void
  mixText: string
  setMixText: (s: string) => void
  getView: () => ViewState | null
  profile: string
  setProfile: (s: string) => void
  fetchData: boolean
  setFetchData: (b: boolean) => void
  fov: number
  startView: () => void
  regionMode: boolean
  setRegionMode: (b: boolean) => void
  running: number
  waiting: number
  openRenders: () => void
}) {
  const tooWide = p.fov > skybox.MAX_BOX_ARCMIN / 60
  const isCloud = p.mode !== 'local'
  // public rendering full (queue or daily total): the button waits
  const busy = p.mode === 'public' && p.cloudHealth?.public === 'busy'
  // public mode: the view has no local data (checked every second; a pan does not re-render the bar)
  const [outsideSeen, setOutside] = useState(false)
  const covers = p.covers
  const getView = p.getView
  // without a coverage check (local, member, or the file not loaded) nothing is outside
  const outside = covers != null && outsideSeen
  useEffect(() => {
    if (!covers) return
    const check = () => {
      const v = getView()
      if (v) setOutside(!covers({ ra: v.ra, dec: v.dec, w: Math.min(v.fovX * 60, skybox.MAX_BOX_ARCMIN), h: Math.min(v.fovY * 60, skybox.MAX_BOX_ARCMIN) }))
    }
    check()
    const t = setInterval(check, 1000)
    return () => clearInterval(t)
  }, [covers, getView])
  const down = (p.mode === 'local' && p.api != null && !p.api.ok) || busy || outside
  const worker = isCloud ? (p.cloudHealth?.worker ?? null) : null
  const names = p.presets.length ? p.presets.map((x) => x.name) : ['core', 'lens', 'ratio', 'lsb', 'detection']
  const doc = p.presets.find((x) => x.name === p.profile)?.doc
  const [cov, setCov] = useState<{ state: 'loading' | 'done' | 'error'; data?: skybox.JwstCoverage; error?: string; box?: string } | null>(null)
  const covAbort = useRef<AbortController | null>(null)
  const checkJwst = () => {
    const v = p.getView()
    if (!v) return
    const w = +Math.min(v.fovX * 60, skybox.MAX_BOX_ARCMIN).toFixed(2)
    const h = +Math.min(v.fovY * 60, skybox.MAX_BOX_ARCMIN).toFixed(2)
    covAbort.current?.abort()
    const ac = new AbortController()
    covAbort.current = ac
    const box = `${w}′ × ${h}′ at ${fmtRaDec(v.ra, v.dec)}`
    setCov({ state: 'loading', box })
    skybox.jwstCoverage(v.ra, v.dec, w, h, ac.signal).then(
      (data) => !ac.signal.aborted && setCov({ state: 'done', data, box }),
      (e) => !ac.signal.aborted && setCov({ state: 'error', error: e instanceof Error ? e.message : String(e), box }),
    )
  }
  const jwst = p.tel === 'jwst' || p.tel === 'both'
  const customJwst = !skybox.JWST_FILTER_CHOICES.some((c) => c.id === p.jwstFilterId)
  return (
    <div className="render-bar" role="toolbar" aria-label="Render Roman and JWST data">
      {cov && (
        <JwstCoveragePanel
          cov={cov}
          pick={(f) => {
            p.setJwstFilterId(f)
            if (p.tel === 'roman') p.setTel('jwst')
          }}
          close={() => {
            covAbort.current?.abort()
            setCov(null)
          }}
        />
      )}
      {p.mode !== 'public' && (
        <label>
          <span>Data</span>
          <select value={p.tel} onChange={(e) => p.setTel(e.target.value as batchLib.TelescopeSet)}>
            <option value="roman">Roman</option>
            <option value="jwst">JWST</option>
            <option value="both">Roman + JWST (pairs)</option>
            <option value="mix">Mixed filters</option>
          </select>
        </label>
      )}
      {p.tel === 'mix' && (
        <label title="Red, green, blue: each filter comes from its own telescope (by name)">
          <span>Filters</span>
          <input className="mix-input" value={p.mixText} onChange={(e) => p.setMixText(e.target.value)} spellCheck={false} />
        </label>
      )}
      {(p.tel === 'roman' || p.tel === 'both') && (
        <label data-tour="filters">
          <span>{jwst ? 'Roman' : 'Filters'}</span>
          <select value={p.filterId} onChange={(e) => p.setFilterId(e.target.value)}>
            {skybox.FILTER_CHOICES.map((c) => (
              <option key={c.id} value={c.id}>
                {skybox.choiceName(c)}
              </option>
            ))}
          </select>
        </label>
      )}
      {jwst && (
        <label title="Automatic: 3 broad near-infrared filters that cover the box (red first), else 1">
          <span>JWST</span>
          <select value={p.jwstFilterId} onChange={(e) => p.setJwstFilterId(e.target.value)}>
            {customJwst && <option value={p.jwstFilterId}>{p.jwstFilterId} only</option>}
            {skybox.JWST_FILTER_CHOICES.map((c) => (
              <option key={c.id} value={c.id}>
                {c.label}
              </option>
            ))}
          </select>
        </label>
      )}
      <label title={doc} data-tour="profile">
        <span>Profile</span>
        <select value={p.profile} onChange={(e) => p.setProfile(e.target.value)}>
          {names.map((n) => (
            <option key={n} value={n}>
              {n}
            </option>
          ))}
        </select>
      </label>
      {p.mode !== 'public' && (
        <label className="check" data-tour="mast" title={p.mode === 'member' ? 'Download coadds that are only in MAST (slower; within the MAST budget of your member tier, see the Renders tab)' : 'Download coadds that are only in MAST (slower; at most 60 coadds or 25 GB per render)'}>
          <input type="checkbox" checked={p.fetchData} onChange={() => p.setFetchData(!p.fetchData)} />
          MAST download
        </label>
      )}
      <span className="bar-sep" />
      <button
        data-tour="render"
        onClick={p.startView}
        disabled={tooWide || down}
        title={
          busy
            ? 'Public rendering is full now (queue or daily total): try again later'
            : outside
              ? 'No Roman data on the pipeline server in this view: move to a field with data (the Roman skycell layer shows them)'
              : down
              ? p.api!.detail
              : tooWide
                ? `Zoom in below ${skybox.MAX_BOX_ARCMIN / 60}° to render the view`
                : p.mode === 'public'
                  ? 'Render this view from the data on the pipeline server. Public renders wait for free time on the server; members sign in for priority.'
                  : 'Render the Roman coadds in this view'
        }
      >
        Render view
      </button>
      {!isCloud && (
        <button onClick={() => p.setRegionMode(!p.regionMode)} aria-pressed={p.regionMode} disabled={down} title="Drag a box on the map; each Roman skycell in it becomes one render">
          Select region
        </button>
      )}
      {!isCloud && (
        <button onClick={checkJwst} disabled={tooWide || down} title={tooWide ? `Zoom in below ${skybox.MAX_BOX_ARCMIN / 60}°` : 'List the public JWST images in this view (a new area takes 16 to 30 s)'}>
          JWST in view
        </button>
      )}
      {p.onHelp && (
        <button className="link-btn bar-help" onClick={p.onHelp} aria-label="How rendering works (tour)" title="How rendering works (tour)">
          ?
        </button>
      )}
      {isCloud && worker === 'offline' && <span className="bar-warn">The render server is offline: jobs wait in the queue.</span>}
      {busy && <span className="bar-warn">Public rendering is full now: try again later.</span>}
      {!busy && outside && <span className="bar-warn">No public data in this view.</span>}
      {(p.running > 0 || p.waiting > 0) && (
        <button className="bar-status" onClick={p.openRenders}>
          {p.running} running{p.waiting ? `, ${p.waiting} waiting` : ''}
        </button>
      )}
      {down && !busy && !outside && <span className="bar-warn">{p.api!.detail}</span>}
    </div>
  )
})

// ------------------------------------------------------------------ Region plan (on the map)

function PlanCard(p: {
  region: Region | null
  message: string | null
  tiles: Box[]
  split: SplitMode
  setSplit: (s: SplitMode) => void
  fetchData: boolean
  filters: string[]
  filterId: string
  setFilterId: (s: string) => void
  jwstFilters: string[]
  mixFilters: string[]
  tel: batchLib.TelescopeSet
  profile: string
  start: () => void
  exportRegion: (scale: number, fits: boolean) => void
  close: () => void
}) {
  const [exScale, setExScale] = useState(0.11)
  const [exFits, setExFits] = useState(false)
  const r = p.region
  const nTel = batchLib.telescopes(p.tel).length
  // one cell per footprint (the batch plan renders one tile per footprint), counted from each cell's filter list:
  // the counts follow a new filter choice at once
  const cells = useMemo(() => (r ? skybox.mergeFootprints(r.cells, []) : []), [r])
  const ready = cells.filter((c) => skybox.cellHasLocal(c, p.filters)).length
  const download = cells.filter((c) => !skybox.cellHasLocal(c, p.filters) && skybox.cellHas(c, p.filters)).length
  const other = cells.length - ready - download
  // the filter choices that render at least one skycell of the box: first those that render all of them
  const nCells = cells.length
  const fits = useMemo(() => skybox.choiceFits(cells), [cells])
  const avail = (x: skybox.ChoiceFit) => (p.fetchData ? x.known : x.local)
  const fitAll = fits.filter((x) => avail(x) === nCells)
  const fitSome = fits.filter((x) => avail(x) < nCells).sort((a, b) => avail(b) - avail(a) || b.known - a.known)
  const curFits = fits.some((x) => x.id === p.filterId)
  const fitText = (x: skybox.ChoiceFit) =>
    `${skybox.choiceName(x)} · ${avail(x)} of ${nCells}${!p.fetchData && x.known > x.local ? `, ${x.known} with MAST download` : ''}`
  const n = p.tiles.length
  const jobs = n * nTel
  const tooMany = jobs > batchLib.BATCH_MAX
  const px = n ? skybox.sidePx(skybox.requestForView(p.tiles[0].ra, p.tiles[0].dec, p.tiles[0].w / 60, p.tiles[0].h / 60, (p.tiles[0].w * 60) / skybox.NATIVE_SCALE, { profile: p.profile, fetch: p.fetchData })) : null
  const scale = n ? skybox.requestForView(p.tiles[0].ra, p.tiles[0].dec, p.tiles[0].w / 60, p.tiles[0].h / 60, (p.tiles[0].w * 60) / skybox.NATIVE_SCALE, { profile: p.profile, fetch: p.fetchData }).scale : 0
  // measured 2026-12-09: 4 ready skycells (2 in flight, no download) took 25 s, so about 6.3 s per skycell
  const secs = p.split === 'skycell' && !p.fetchData && p.tel === 'roman' ? n * 6.3 : null
  const eta = secs == null ? '' : secs < 90 ? ` About ${Math.max(10, Math.round(secs / 10) * 10)} s.` : ` About ${Math.round(secs / 60)} min.`
  return (
    <div className="plan" role="dialog" aria-label="Region render plan">
      <div className="sel-head">
        <h3>{r ? 'Render a region' : 'Region'}</h3>
        <button className="icon-btn" onClick={p.close} aria-label="Close">
          ×
        </button>
      </div>
      {!r ? (
        <p className="warn">{p.message}</p>
      ) : (
        <>
          {p.tel === 'jwst' ? (
            <p className="fine">JWST only: the tiles cover the whole box. Tiles without public JWST images end as "no data".</p>
          ) : (
          <p className="fine">
            {nCells ? (
              <>
                {nCells} skycells in the box: {ready} ready, {download} need a MAST download{other ? `, ${other} without all of ${p.filters.join(', ')}` : ''}.
              </>
            ) : (
              'No Roman skycell has its centre in the box.'
            )}
          </p>
          )}
          {(p.tel === 'roman' || p.tel === 'both') && nCells > 0 && (
            <label className="plan-split" title="Only the filter choices with data in this box. The number is the skycells that each choice renders.">
              Roman filters
              <select value={p.filterId} onChange={(e) => p.setFilterId(e.target.value)}>
                {!curFits && <option value={p.filterId}>{skybox.choiceName(skybox.FILTER_CHOICES.find((c) => c.id === p.filterId) ?? skybox.FILTER_CHOICES[0])} · no skycell</option>}
                {fitAll.length > 0 && (
                  <optgroup label={`All ${nCells} skycells`}>
                    {fitAll.map((x) => (
                      <option key={x.id} value={x.id}>
                        {fitText(x)}
                      </option>
                    ))}
                  </optgroup>
                )}
                {fitSome.length > 0 && (
                  <optgroup label="Some skycells">
                    {fitSome.map((x) => (
                      <option key={x.id} value={x.id}>
                        {fitText(x)}
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
            </label>
          )}
          <label className="plan-split">
            Split
            <select value={p.tel === 'jwst' && p.split === 'skycell' ? 'grid10' : p.split} onChange={(e) => p.setSplit(e.target.value as SplitMode)}>
              {batchLib.SPLIT_CHOICES.filter((c) => p.tel !== 'jwst' || c.id !== 'skycell').map((c) => (
                <option key={c.id} value={c.id}>
                  {c.label}
                </option>
              ))}
            </select>
          </label>
          {n > 0 && px && (
            <p className="fine">
              {n} {n === 1 ? 'tile' : 'tiles'}
              {nTel > 1 ? ` × Roman and JWST = ${jobs} renders` : ''}, {px[0].toLocaleString()} × {px[1].toLocaleString()} px each at {scale.toFixed(3)}″/px, {p.profile}
              {p.tel !== 'jwst' ? `, Roman ${p.filters.join(' / ')}` : ''}
              {p.tel === 'jwst' || p.tel === 'both' ? `, JWST ${p.jwstFilters.length ? p.jwstFilters.join(' / ') : 'automatic filters'}` : ''}
              {p.tel === 'mix' ? `, mixed ${p.mixFilters.join(' / ')}` : ''}.
              {eta}
              {p.fetchData && download && p.tel !== 'jwst' ? ` ${download} skycells download first, one job at a time.` : ''}
              {p.tel !== 'roman' ? ' A new JWST area takes about 40 s per tile, a cached one 3 to 5 s.' : ''}
            </p>
          )}
          {!p.fetchData && download > 0 && p.tel !== 'jwst' && <p className="fine">Turn on MAST download to include the {download} skycells that are only in MAST.</p>}
          {tooMany && <p className="warn">More than {batchLib.BATCH_MAX} renders ({jobs}). Select a smaller box or a larger grid.</p>}
          {n > 0 && (
            <div className="sel-actions">
              <button className="action" onClick={p.start} disabled={tooMany}>
                Start {jobs} renders
              </button>
            </div>
          )}
          <ExportBox region={r} scale={exScale} setScale={setExScale} fits={exFits} setFits={setExFits} both={p.tel === 'both'} start={() => p.exportRegion(exScale, exFits)} />
        </>
      )}
    </div>
  )
}

// ------------------------------------------------------------------ Now

const Now = memo(function Now({ data, now, goto, select }: { data: SkyData; now: number; goto: (ra: number | null, dec: number | null, f?: number) => void; select: (s: Selection) => void }) {
  const vs = data.schedule.visits
  const cur = vs.filter((v) => Date.parse(v.start) <= now && now < Date.parse(v.end))
  const next = vs.filter((v) => Date.parse(v.start) > now).slice(0, 6)
  const prev = [...vs].reverse().find((v) => Date.parse(v.end) <= now)
  const lr = data.meta.roman.latest_sky_visit
  const le = data.meta.roman.latest_exposure
  const lastSched = vs.length ? vs[vs.length - 1].end : null
  const stale = lastSched != null && Date.parse(lastSched) < now

  return (
    <section className="block">
      <h2>Pointing now</h2>
      <div className="card jwst">
        <div className="card-head">
          <span className="dot" style={{ background: COLORS.jwst }} /> JWST
          <span className="pill">{cur.length ? 'observing' : 'between visits'}</span>
        </div>
        {cur.map((v) => (
          <SchedRow key={v.visit_id + v.start} v={v} now={now} goto={goto} select={select} strong />
        ))}
        {!cur.length && prev && (
          <p className="muted">
            Last visit {prev.target} ended {fmtAge(prev.end, now)}. The schedule shows a slew or an unlisted activity now.
          </p>
        )}
        {stale && <p className="warn">The newest schedule file ends {fmtUtc(lastSched)}. Run the build again for the new week.</p>}
        <h3>Next on the schedule</h3>
        <ul className="list">
          {next.map((v) => (
            <li key={v.visit_id + v.start}>
              <SchedRow v={v} now={now} goto={goto} select={select} />
            </li>
          ))}
        </ul>
        <p className="fine">
          JWST in MAST: newest exposure {fmtUtc(data.meta.jwst.latest_exposure)} ({fmtAge(data.meta.jwst.latest_exposure, now)}).
        </p>
      </div>

      <div className="card roman">
        <div className="card-head">
          <span className="dot" style={{ background: COLORS.roman }} /> Roman
          <span className="pill">latest in MAST</span>
        </div>
        {lr && (
          <button className="row-btn" onClick={() => { select({ kind: 'roman', item: lr }); goto(lr.ra, lr.dec, 1.5) }}>
            <span className="row-title">{lr.title}</span>
            <span className="row-meta">
              Program {lr.program} · {lr.filters.join(' ')} · {fmtUtc(lr.t1)} ({fmtAge(lr.t1, now)})
            </span>
            <span className="row-meta mono">{fmtRaDec(lr.ra, lr.dec)}</span>
          </button>
        )}
        <p className="fine">
          Roman publishes no public observing schedule. The latest exposure in MAST is the best public proxy for its pointing. Newest
          exposure of any type: {le.exposure_type} {le.optical_element}, {fmtUtc(le.exposure_start_time)}.
        </p>
      </div>
    </section>
  )
})

function SchedRow({ v, now, goto, select, strong }: { v: ScheduleVisit; now: number; goto: (ra: number | null, dec: number | null, f?: number) => void; select: (s: Selection) => void; strong?: boolean }) {
  const s = Date.parse(v.start)
  const e = Date.parse(v.end)
  const when = now < s ? `starts in ${fmtDuration(s - now)}` : now < e ? `ends in ${fmtDuration(e - now)}` : `ended ${fmtAge(v.end, now)}`
  return (
    <button className={`row-btn ${strong ? 'strong' : ''}`} onClick={() => { select({ kind: 'schedule', item: v }); goto(v.ra, v.dec, 1) }}>
      <span className="row-title">{v.target || v.visit_type.toLowerCase()}</span>
      <span className="row-meta">
        {v.instrument} · {when}
      </span>
      <span className="row-meta mono">
        {v.visit_id} · {v.ra == null ? 'moving target, no position' : fmtRaDec(v.ra, v.dec)}
      </span>
    </button>
  )
}

// ------------------------------------------------------------------ Imagery

const Imagery = memo(function Imagery(p: {
  data: SkyData
  shown: string[]
  setShown: (ids: string[]) => void
  opacity: number
  setOpacity: (o: number) => void
  clean: boolean
  setClean: (c: boolean) => void
  enabled: boolean
  setEnabled: (on: boolean) => void
  dynList: skybox.DynamicLayer[]
  dynOn: boolean
  setDynOn: (on: boolean) => void
  dynLayer: string
  setDynLayer: (s: string) => void
  goto: (ra: number | null, dec: number | null, f?: number) => void
  select: (s: Selection) => void
}) {
  const im = p.data.imagery
  const toggle = (r: RomanProduct) =>
    p.setShown(p.shown.includes(r.id) ? p.shown.filter((x) => x !== r.id) : showOnly(p.shown, im.products, r))
  return (
    <section className="block">
      <h2>Roman imagery from the pipeline</h2>
      {im.error ? (
        <p className="fine">
          No product index. The app looks for <span className="mono">{im.base}index.json</span> ({im.error}). Run{' '}
          <span className="mono">python -m roman_pipeline.hips</span> on the C240 and serve <span className="mono">/tank/roman/products/hips</span> at that
          URL (see skymap/README.md).
        </p>
      ) : im.products.length === 0 ? (
        <p className="fine">The product index has no products yet.</p>
      ) : (
        <>
          <label className="toggle" htmlFor="imagery-on">
            <input id="imagery-on" type="checkbox" checked={p.enabled} onChange={() => p.setEnabled(!p.enabled)} />
            <span className="swatch" style={{ background: COLORS.imagery }} />
            Show pipeline imagery and outlines
          </label>
          {p.dynList.length > 0 && (
            <>
              <label className="toggle" htmlFor="dyn-on">
                <input id="dyn-on" type="checkbox" checked={p.dynOn} disabled={!p.enabled} onChange={() => p.setDynOn(!p.dynOn)} />
                Live tiles from all Roman data on the pipeline server
              </label>
              <div className="selects">
                <label htmlFor="dyn-layer">
                  Live tile profile
                  <select id="dyn-layer" value={p.dynLayer} disabled={!p.dynOn || !p.enabled} onChange={(e) => p.setDynLayer(e.target.value)}>
                    {p.dynList.map((d) => (
                      <option key={d.layer} value={d.layer}>
                        {d.profile}: {d.filters.join(', ')}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <p className="fine">
                Live tiles show below 10° and zoom to the native 0.055″ pixel. The first view of a field takes about half a minute; later tiles take
                less than a second. While they are on, the mosaics below are hidden.
              </p>
            </>
          )}
          <ul className="list">
            {im.products.map((r) => (
              <li key={r.id} className="product-row">
                <input
                  type="checkbox"
                  aria-label={`Show ${r.title}`}
                  checked={p.shown.includes(r.id)}
                  disabled={!p.enabled}
                  onChange={() => toggle(r)}
                />
                <button
                  className="row-btn"
                  onClick={() => {
                    p.select({ kind: 'product', item: r })
                    p.goto(r.ra, r.dec, r.fov_deg)
                  }}
                >
                  <span className="row-title">
                    {r.title} <span className="count">{r.area_deg2.toFixed(2)} deg²</span>
                  </span>
                  <span className="row-meta">
                    {r.rgb ? `RGB ${r.filters.join(' / ')}` : r.filters.join(' ')} · {r.image_pixel_arcsec.toFixed(3)}″/px · {r.tiles.toLocaleString()} tiles
                  </span>
                </button>
              </li>
            ))}
          </ul>
          <label className="slider" htmlFor="imagery-opacity">
            Opacity
            <input
              id="imagery-opacity"
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={p.opacity}
              disabled={!p.enabled}
              onChange={(e) => p.setOpacity(Number(e.target.value))}
            />
            <span className="mono">{Math.round(p.opacity * 100)}%</span>
          </label>
          <label className="toggle" htmlFor="imagery-clean">
            <input id="imagery-clean" type="checkbox" checked={p.clean} onChange={() => p.setClean(!p.clean)} />
            Hide coverage fills and skycell outlines over imagery below {CLEAN_FOV}°
          </label>
          <p className="fine">
            One image shows per region; tick another product of that region to switch. Index built {fmtUtc(im.generated)}. Colours are a display stretch (Lupton asinh; the band balance of each product is in its
            details), not photometric colours. Tiles are HiPS, so the image shows only where the pipeline mosaic has data.
          </p>
        </>
      )}
    </section>
  )
})

// ------------------------------------------------------------------ Object search

const ObjectSearch = memo(function ObjectSearch(p: { goto: (ra: number | null, dec: number | null, f?: number) => void; select: (s: Selection) => void }) {
  const [q, setQ] = useState('')
  const [res, setRes] = useState<cat.CatObject[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const pick = (o: cat.CatObject) => {
    p.select({ kind: 'object', item: o })
    p.goto(o.ra, o.dec, cat.objectFov(o))
  }
  const run = async () => {
    const t = q.trim()
    if (!t) return
    setBusy(true)
    setErr(null)
    try {
      const m = await cat.resolve(t)
      setRes(m)
      if (m.length === 1) pick(m[0])
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
      setRes(null)
    } finally {
      setBusy(false)
    }
  }
  return (
    <section className="block">
      <h2>Find an object</h2>
      <form
        className="search"
        onSubmit={(e) => {
          e.preventDefault()
          run()
        }}
      >
        <input
          type="search"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="NGC 1316, M42, Fornax A, 47 Tuc, HR 1713"
          aria-label="Object name"
        />
        <button className="action" type="submit" disabled={busy || !q.trim()}>
          {busy ? 'Searching…' : 'Find'}
        </button>
      </form>
      {err && <p className="warn">{err}</p>}
      {res && res.length === 0 && <p className="fine">No catalogued object with that name.</p>}
      {res && res.length > 1 && (
        <ul className="list">
          {res.map((o) => {
            const n = cat.skycellCount(o)
            return (
              <li key={o.id}>
                <button className="row-btn" onClick={() => pick(o)}>
                  <span className="row-title">
                    {o.name} <span className="row-sub">{cat.typeText(o.type)}</span>
                  </span>
                  <span className="row-meta">
                    {o.major_arcmin ? `${o.major_arcmin.toFixed(1)}′` : 'no size'} · {o.mag != null ? `mag ${o.mag}` : 'no magnitude'} ·{' '}
                    {n.all ? `${n.all} Roman skycells` : 'no Roman skycell'}
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
})

// ------------------------------------------------------------------ Recommended datasets

const DatasetsPanel = memo(function DatasetsPanel(p: { goto: (ra: number | null, dec: number | null, f?: number) => void }) {
  const [ix, setIx] = useState<cat.DatasetIndex | null>(null)
  const [err, setErr] = useState<string | null>(null)
  useEffect(() => {
    const ac = new AbortController()
    cat.datasets(ac.signal).then(setIx, (e) => {
      if (!ac.signal.aborted) setErr(e instanceof Error ? e.message : String(e)) // a cancelled request is not an error
    })
    return () => ac.abort()
  }, [])
  const groups = useMemo(() => {
    const m = new Map<string, cat.Dataset[]>()
    for (const d of ix?.datasets ?? []) {
      if (!m.has(d.category)) m.set(d.category, [])
      m.get(d.category)!.push(d)
    }
    return [...m.entries()]
  }, [ix])
  const FOV = 1.5 // degrees: a field and its surroundings; the live tiles show below 10 deg
  return (
    <section className="block">
      <h2>Recommended datasets</h2>
      {err && <p className="warn">The dataset list did not load: {err}</p>}
      {!ix && !err && <p className="fine">Loading…</p>}
      {groups.map(([category, ds]) => (
        <div key={category} className="ds-group">
          <h3>{category.charAt(0).toUpperCase() + category.slice(1)}</h3>
          <ul className="list">
            {ds.map((d) => (
              <li key={d.id}>
                {d.fields?.length ? (
                  <div className="row-static">
                    <span className="row-title">
                      {d.id} · {d.title}
                    </span>
                    <span className="ds-fields">
                      {d.fields.map((f) => (
                        <button key={f.name} className="link-btn" onClick={() => p.goto(f.ra, f.dec, FOV)}>
                          {f.name} ({f.program})
                        </button>
                      ))}
                    </span>
                  </div>
                ) : (
                  <button className="row-btn" disabled={d.ra == null} onClick={() => p.goto(d.ra, d.dec, FOV)}>
                    <span className="row-title">
                      {d.id} · {d.title}
                    </span>
                    <span className="row-meta">
                      Program {d.programs.join(', ')} · {d.filters.join(', ')}
                      {d.ra == null ? ' · several fields, no single position' : ''}
                    </span>
                  </button>
                )}
              </li>
            ))}
          </ul>
        </div>
      ))}
      {ix && (
        <p className="fine">
          {ix.note}{' '}
          <a href={ix.source} target="_blank" rel="noreferrer">
            STScI: Roman commissioning datasets
          </a>
          .
        </p>
      )}
    </section>
  )
})

// ------------------------------------------------------------------ Roman data you can render

const DataPanel = memo(function DataPanel(p: {
  fields: skybox.DataField[]
  index: skybox.RenderableIndex | null
  filters: string[]
  titles: Map<number, string>
  goto: (ra: number | null, dec: number | null, f?: number) => void
  publicMode: boolean
}) {
  const ix = p.index
  return (
    <section className="block">
      <h2>{p.publicMode ? 'Roman data in MAST' : 'Roman data you can render'}</h2>
      {!ix ? (
        <p className="fine">Loading the skycell list…</p>
      ) : ix.error ? (
        <p className="warn">The skycell list did not load: {ix.error}</p>
      ) : (
        <>
          <ul className="list">
            {p.fields.map((f) => {
              const others = f.cells.filter((c) => !c.renderable)
              // the filters those skycells do have (not the whole field's)
              const otherFilters = [...new Set(others.flatMap((c) => Object.keys(c.filters)))].sort()
              const state = p.publicMode
                ? [`filters ${[...new Set(f.cells.flatMap((c) => Object.keys(c.filters)))].sort().join(', ')}`]
                : [
                    f.ready ? `${f.ready} ready` : '',
                    f.download ? `${f.download} need a download` : '',
                    others.length ? `${others.length} with ${otherFilters.join(', ')} only` : '',
                  ].filter(Boolean)
              return (
                <li key={f.key}>
                  <button className="row-btn" onClick={() => p.goto(f.ra, f.dec, f.size)}>
                    <span className="row-title">
                      Roman {f.program}
                      {p.titles.get(f.program) ? <span className="row-sub"> · {p.titles.get(f.program)}</span> : null}
                    </span>
                    <span className="row-meta">
                      {f.cells.length} skycells: {state.join(', ')}
                    </span>
                  </button>
                </li>
              )
            })}
          </ul>
          {p.publicMode ? (
            <p className="fine">
              Roman L3 skycells in MAST, by program and field. The map shows them below 15°.
              {ix.inventory_refreshed?.[1] ? ` MAST inventory from ${fmtUtc(ix.inventory_refreshed[1])}.` : ''}
            </p>
          ) : (
            <p className="fine">
              Ready: all of {p.filters.join(', ')} are on the pipeline server; a render takes seconds. Need a download: some are only in MAST; a
              render first downloads them. The map shows these skycells in green (solid: ready, dashed: download) below 15°.
              {ix.inventory_refreshed?.[1] ? ` MAST inventory from ${fmtUtc(ix.inventory_refreshed[1])}.` : ' Skycells that are only in MAST are not listed yet.'}
            </p>
          )}
        </>
      )}
    </section>
  )
})

// ------------------------------------------------------------------ Skybox renders

/** Downloads shown in the Renders view: the newest transfers first, at most this many. */
const SERVER_DL_MAX = 5

/** The MAST transfers on the server (GET /downloads), polled every 2 s while a job of this browser runs. */
function ServerDownloads({ active }: { active: boolean }) {
  const [list, setList] = useState<skybox.ServerDownload[]>([])
  useEffect(() => {
    if (!active) return
    const ac = new AbortController()
    let t = 0
    const tick = () =>
      skybox.serverDownloads(ac.signal).then(
        (d) => {
          setList(d)
          t = window.setTimeout(tick, 2000)
        },
        () => {},
      )
    tick()
    return () => {
      ac.abort()
      window.clearTimeout(t)
      setList([])
    }
  }, [active])
  if (!list.length) return null
  const done = list.reduce((a, d) => a + d.bytes_done, 0)
  const rate = list.reduce((a, d) => a + (d.rate_bps || 0), 0)
  return (
    <div className="server-dl">
      <span className="row-meta">
        MAST transfers on the server: {list.length} · {skybox.fmtBytes(done)} so far{rate ? ` · ${skybox.fmtBytes(rate)}/s` : ''}
      </span>
      {list.slice(0, SERVER_DL_MAX).map((d) => (
        <span key={d.filename} className="row-meta" title={d.filename}>
          {d.filename.replace(/_coadd\.asdf$/, '')} · {d.kind === 'partial' ? 'partial read' : 'whole file'} · {skybox.fmtBytes(d.bytes_done)}
          {d.bytes_total ? ` of ${skybox.fmtBytes(d.bytes_total)}` : ''}
          {d.jobs.length > 1 ? ` · ${d.jobs.length} jobs wait for it` : ''}
        </span>
      ))}
      {list.length > SERVER_DL_MAX && <span className="row-meta">and {list.length - SERVER_DL_MAX} more</span>}
    </div>
  )
}

/** A progress bar (when the fraction is known) and its line of text. */
function ProgressLine({ p, label, barOnly = false }: { p: skybox.JobProgress; label?: string; barOnly?: boolean }) {
  const f = skybox.progressFraction(p)
  const text = barOnly ? '' : skybox.progressText(p)
  return (
    <>
      {f != null && (
        <div className="progress thin" role="progressbar" aria-label={label ?? 'Progress'} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(f * 100)}>
          <i style={{ width: `${(100 * f).toFixed(1)}%` }} />
        </div>
      )}
      {text && (
        <span className={`row-meta ${p.slow ? 'warn' : ''}`}>
          {label ? `${label}: ` : ''}
          {text}
          {p.slow ? ' · slow transfer from MAST' : ''}
        </span>
      )}
    </>
  )
}

/** The state of a job that has not ended: its queue place, its progress, or the API's detail text. */
function JobState({ r }: { r: RenderJob }) {
  if (r.stage === 'queued' && r.queuePosition) return <span className="row-meta">Number {r.queuePosition} in the queue</span>
  if (r.progress && (r.progress.files_total || r.progress.bytes_total)) return <ProgressLine p={r.progress} />
  return r.detail ? <span className="row-meta">{r.detail}</span> : null
}

/**
 * Saves finished renders as a zip (PNG, JSON and a manifest): this browser's finished renders (`renders`), or a
 * list that loads after the click (`source`). Shows the progress and a cancel button while it runs.
 */
function ZipButton({ label, renders, source, text }: { label: string; renders?: RenderJob[]; source?: () => Promise<zipdl.ZipItem[]>; text: string }) {
  const [st, setSt] = useState<{ ac?: AbortController; p?: zipdl.ZipProgress; err?: string; done?: string } | null>(null)
  const n = renders ? zipdl.zipRenders(renders).length : 1
  if (!n && !st) return null
  const go = () => {
    const ac = new AbortController()
    setSt({ ac })
    const onP = (q: zipdl.ZipProgress) => setSt({ ac, p: q })
    // straight from the click: the file picker needs it
    const run = source ? zipdl.saveZip(label, source, onP, ac.signal) : zipdl.saveRendersZip(label, renders ?? [], onP, ac.signal)
    run.then(
      (k) => setSt({ done: `${k} ${source ? (k === 1 ? 'item' : 'items') : k === 1 ? 'render' : 'renders'} saved` }),
      (e) => setSt(e instanceof DOMException && e.name === 'AbortError' ? null : { err: e instanceof Error ? e.message : String(e) }),
    )
  }
  if (st?.ac) {
    const p = st.p
    return (
      <>
        <span className="row-meta">
          {!p ? 'Zip: choose a file…' : !p.total ? 'Zip: loading the list…' : `Zip: ${p.done} of ${p.total}, ${skybox.fmtBytes(p.bytes)}${p.part ? `, part ${p.part}` : ''}`}
        </span>
        <button className="link-btn" onClick={() => st.ac!.abort()}>
          Cancel
        </button>
      </>
    )
  }
  const what = source ? 'each file of each item' : 'each PNG, its JSON (position and filters)'
  const how = zipdl.canStreamToDisk()
    ? `One zip file with ${what} and a manifest. You choose where to save it.`
    : `Zip files of up to ${zipdl.PART_BYTES / 1e9} GB each, with ${what} and a manifest.`
  return (
    <>
      <button className="link-btn" onClick={go} title={how}>
        {text}
      </button>
      {st?.done && <span className="row-meta">{st.done}</span>}
      {st?.err && <span className="row-meta warn">Zip: {st.err}</span>}
    </>
  )
}

const STORED_KIND_TEXT: Record<skybox.StoredKind, string> = { render: 'Render', composite: 'Composite', export: 'Export' }
const STORED_PAGE = 50

/** What the render API has stored (GET /renders): filters, pages, links, map and a zip of all that match. */
function StoredList({ renders, setRenders, goto }: { renders: RenderJob[]; setRenders: (f: (rs: RenderJob[]) => RenderJob[]) => void; goto: (ra: number | null, dec: number | null, f?: number) => void }) {
  const [open, setOpen] = useState(false)
  const [q, setQ] = useState<skybox.StoredQuery>({})
  const [cell, setCell] = useState('')
  // the list remembers its query: a filter change shows "Loading…" until the new first page arrives
  const [list, setList] = useState<{ q: skybox.StoredQuery; items: skybox.StoredItem[]; next: string | null; total: number } | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [adding, setAdding] = useState<string | null>(null)
  useEffect(() => {
    if (!open) return
    const ac = new AbortController()
    skybox.storedPage(q, null, STORED_PAGE, ac.signal).then(
      (pg) => setList({ q, items: pg.renders, next: pg.next, total: pg.total }),
      (e) => {
        if (!ac.signal.aborted) setErr(e instanceof Error ? e.message : String(e))
      },
    )
    return () => ac.abort()
  }, [open, q])
  const more = () => {
    if (!list?.next) return
    setBusy(true)
    skybox.storedPage(q, list.next, STORED_PAGE).then(
      (pg) => {
        setList((l) => (l ? { ...l, items: [...l.items, ...pg.renders], next: pg.next, total: pg.total } : l))
        setBusy(false)
      },
      (e) => {
        setErr(e instanceof Error ? e.message : String(e))
        setBusy(false)
      },
    )
  }
  const onMap = new Set(renders.map((r) => r.key).filter(Boolean))
  const show = (s: skybox.StoredItem) => {
    setAdding(s.key)
    skybox.storedAsRender(s).then(
      (r) => {
        setRenders((rs) => (rs.some((x) => x.key === r.key) ? rs : [...rs, r]))
        setAdding(null)
      },
      (e) => {
        setErr(e instanceof Error ? e.message : String(e))
        setAdding(null)
      },
    )
  }
  const set = (k: keyof skybox.StoredQuery, v: string) => {
    setErr(null)
    setQ((x) => ({ ...x, [k]: v || undefined }))
  }
  const loading = open && !err && list?.q !== q
  const applyCell = () => set('skycell', cell.trim())
  if (!open) {
    return (
      <div className="stored">
        <h3>On the server</h3>
        <button
          className="link-btn"
          onClick={() => {
            setErr(null)
            setOpen(true)
          }}
        >
          List stored renders and exports
        </button>
      </div>
    )
  }
  const fmtTime = (iso: string) => {
    const d = new Date(iso)
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
  }
  return (
    <div className="stored">
      <h3>On the server</h3>
      <div className="stored-filters">
        <select aria-label="Kind" value={q.kind ?? ''} onChange={(e) => set('kind', e.target.value)}>
          <option value="">All kinds</option>
          <option value="render">Renders</option>
          <option value="composite">Composites</option>
          <option value="export">Exports</option>
        </select>
        <select aria-label="Telescope" value={q.telescope ?? ''} onChange={(e) => set('telescope', e.target.value)}>
          <option value="">All telescopes</option>
          <option value="roman">Roman</option>
          <option value="jwst">JWST</option>
          <option value="mix">Mixed</option>
        </select>
        <input
          aria-label="Skycell"
          placeholder="Skycell"
          value={cell}
          onChange={(e) => setCell(e.target.value)}
          onBlur={applyCell}
          onKeyDown={(e) => e.key === 'Enter' && applyCell()}
        />
        <label className="stored-since">
          Since
          <input type="date" value={q.since ?? ''} onChange={(e) => set('since', e.target.value)} />
        </label>
      </div>
      {err && <p className="warn">{err}</p>}
      {list && (
        <div className="render-actions">
          <span className="row-meta">
            {list.total} {list.total === 1 ? 'item' : 'items'}
            {list.items.length < list.total ? `, ${list.items.length} shown` : ''}
          </span>
          {list.total > 0 && (
            <ZipButton
              label={['server', q.kind, q.telescope, q.skycell].filter(Boolean).join('_')}
              source={() => skybox.storedAll(q).then((xs) => xs.map(zipdl.storedItem))}
              text={`Download all as zip (${list.total})`}
            />
          )}
        </div>
      )}
      {list && list.items.length > 0 && (
        <ul className="list">
          {list.items.map((s) => {
            const { px, scale } = skybox.storedSize(s)
            const where = s.skycells?.length ? s.skycells[0] + (s.skycells.length > 1 ? ` +${s.skycells.length - 1}` : '') : null
            const tel = s.kind === 'composite' ? null : (skybox.TELESCOPE_TEXT[s.telescope as skybox.Telescope] ?? s.telescope)
            const fov = s.wcs && scale ? ((Math.max(...s.wcs.naxis) * scale) / 3600) * 1.3 : undefined
            return (
              <li key={`${s.kind}:${s.key}`} className="render-row">
                <div className="render-body">
                  <span className="row-title">{[STORED_KIND_TEXT[s.kind], tel, where, s.profile].filter(Boolean).join(' · ')}</span>
                  <span className="row-meta" title={s.skycells && s.skycells.length > 1 ? s.skycells.join(', ') : undefined}>
                    {[
                      px && `${px[0]} × ${px[1]} px${scale ? ` at ${scale.toFixed(3)}″/px` : ''}`,
                      s.filters?.length ? s.filters.join(' / ') : null,
                      fmtTime(s.created),
                      s.bytes ? skybox.fmtBytes(s.bytes) : null,
                      s.programs?.length ? `programs ${s.programs.join(', ')}` : null,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                  <span className="render-actions">
                    {s.wcs && (
                      <button className="link-btn" onClick={() => goto(s.wcs!.crval[0], s.wcs!.crval[1], fov)}>
                        Go to
                      </button>
                    )}
                    {s.kind === 'render' &&
                      s.wcs &&
                      (onMap.has(s.key) ? (
                        <span className="row-meta">In your renders</span>
                      ) : (
                        <button className="link-btn" onClick={() => show(s)} disabled={adding === s.key}>
                          {adding === s.key ? 'Adding…' : 'Show on map'}
                        </button>
                      ))}
                    {s.png_url && (
                      <a className="link-btn" href={skybox.fileUrl(s.png_url)} target="_blank" rel="noreferrer">
                        PNG
                      </a>
                    )}
                    {s.json_url && (
                      <a className="link-btn" href={skybox.fileUrl(s.json_url)} target="_blank" rel="noreferrer">
                        JSON
                      </a>
                    )}
                    {s.kind === 'render' && <FitsButton k={s.key} mode="local" />}
                    {s.kind === 'render' && <AnalyzeButton k={s.key} mode="local" />}
                    {Object.entries(s.files ?? {}).map(([name, f]) => (
                      <a key={name} className="link-btn" href={skybox.fileUrl(f.url)} target="_blank" rel="noreferrer" title={skybox.fmtBytes(f.bytes)}>
                        {name}
                      </a>
                    ))}
                  </span>
                  {s.kind === 'render' && <AnalysisPanel k={s.key} mode="local" />}
                </div>
              </li>
            )
          })}
        </ul>
      )}
      {list?.next && (
        <button className="link-btn" onClick={more} disabled={busy}>
          {busy ? 'Loading…' : `Show ${Math.min(STORED_PAGE, list.total - list.items.length)} more`}
        </button>
      )}
      {loading && <p className="fine">Loading…</p>}
    </div>
  )
}

/** Shared renders: how many rows the list shows before "Show more". */
const SHARED_PAGE = 20
const fmtWhen = (ms: number) => new Date(ms).toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
const sharedPx = (s: gallery.SharedRender) => `${Math.round((s.w * 60) / s.scale).toLocaleString()} × ${Math.round((s.h * 60) / s.scale).toLocaleString()} px at ${s.scale.toFixed(3)}″/px`
/** A view that holds the whole render box with some sky around it (degrees). */
const sharedFov = (s: gallery.SharedRender) => (Math.max(s.w, s.h) / 60) * 1.6

/** Controls of the shared renders, for the list and the selection card. */
interface SharedCtl {
  on: Record<string, RenderJob>
  busy: string | null
  err: { key: string; msg: string } | null
  toggle: (s: gallery.SharedRender) => void
}

const FITS_HINT = 'Float32 science values in MJy/sr on the pixel grid of the render, one image extension per filter, no display stretch; NaN where there is no data.'

/** FITS of one render: make it, then a link to the file. A cloud link is valid for 15 minutes; after 10 the button asks the job for a new one. */
function FitsButton({ k, mode, card }: { k: string; mode: fits.FitsMode | null; card?: boolean }) {
  const v = fits.useFits(k)
  const [, redraw] = useState(0)
  const cloudAt = v?.s === 'done' && v.job ? v.at : null
  useEffect(() => {
    if (cloudAt == null) return
    const t = setTimeout(() => redraw((n) => n + 1), Math.max(0, cloudAt + fits.CLOUD_URL_TTL_MS - Date.now()) + 50)
    return () => clearTimeout(t)
  }, [cloudAt])
  if (!mode) return null
  const cls = card ? 'action' : 'link-btn'
  if (v?.s === 'done' && fits.fresh(v))
    return (
      <a className={cls} href={v.url} target="_blank" rel="noreferrer" download={`${k}.fits`} title={FITS_HINT}>
        {v.bytes ? `FITS (${skybox.fmtBytes(v.bytes)})` : 'FITS file'}
      </a>
    )
  if (v?.s === 'working')
    return (
      <button className={cls} disabled>
        FITS: {v.text}…
      </button>
    )
  return (
    <>
      <button className={cls} onClick={() => fits.requestFits(k, mode)} title={FITS_HINT + (mode === 'member' && v?.s !== 'done' ? ' This is one cloud job: it counts toward your daily jobs.' : '')}>
        {v?.s === 'done' ? 'FITS: new link' : card ? 'FITS (science values)' : 'FITS'}
      </button>
      {v?.s === 'error' && <span className="row-meta warn">FITS: {v.msg}</span>}
    </>
  )
}

const ANALYZE_HINT = 'Background, noise from empty apertures, depth, a source list and a surface-brightness map, from the science values (FITS) of the render.'

/** MJy/sr: small values in e-notation, so that a range and a noise value read alike. */
const fmtI = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? 'none' : v === 0 ? '0' : Math.abs(v) < 0.01 ? v.toExponential(2) : v.toPrecision(4))
const fmtMag = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? 'none' : v.toFixed(2))

/** Analysis of one render: start it, then a toggle for the result panel (AnalysisPanel). */
function AnalyzeButton({ k, mode, card }: { k: string; mode: analysis.AnalysisMode | null; card?: boolean }) {
  const v = analysis.useAnalysis(k)
  const open = analysis.useOpen(k)
  if (!mode) return null
  const cls = card ? 'action' : 'link-btn'
  if (v?.s === 'working')
    return (
      <button className={cls} disabled>
        Analyze: {v.text}…
      </button>
    )
  if (v?.s === 'done')
    return (
      <button className={cls} onClick={() => analysis.setOpen(k, !open)} aria-expanded={open}>
        {open ? 'Hide analysis' : 'Analysis'}
      </button>
    )
  return (
    <>
      <button className={cls} onClick={() => analysis.requestAnalysis(k, mode)} title={ANALYZE_HINT + (mode === 'member' ? ' This is one cloud job: it counts toward your daily jobs.' : '')}>
        Analyze
      </button>
      {v?.s === 'error' && <span className="row-meta warn">Analyze: {v.msg}</span>}
    </>
  )
}

/** A number field that keeps the typed text until it is committed (blur or Enter). */
function NumField({ value, label, onCommit }: { value: number; label: string; onCommit: (v: number) => void }) {
  const [text, setText] = useState(value.toFixed(6))
  // a new value from outside (another field, an import) replaces the text (React's "adjust state on a prop change")
  const [seen, setSeen] = useState(value)
  if (seen !== value) {
    setSeen(value)
    setText(value.toFixed(6))
  }
  const commit = () => {
    const v = Number(text)
    if (Number.isFinite(v) && v !== value) onCommit(v)
    else setText(value.toFixed(6))
  }
  return (
    <input
      className="rg-num"
      type="text"
      inputMode="decimal"
      aria-label={label}
      title={label}
      value={text}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => e.key === 'Enter' && commit()}
    />
  )
}

/** A text field that commits on blur or Enter (a region name: the controls that name it follow). */
function NameField({ value, onCommit }: { value: string; onCommit: (v: string) => void }) {
  const [text, setText] = useState(value)
  const [seen, setSeen] = useState(value)
  if (seen !== value) {
    setSeen(value)
    setText(value)
  }
  const commit = () => (text !== value ? onCommit(text) : undefined)
  return <input className="rg-name" type="text" aria-label="Region name" maxLength={40} value={text} onChange={(e) => setText(e.target.value)} onBlur={commit} onKeyDown={(e) => e.key === 'Enter' && commit()} />
}

/** Regions of one render (phase 2): boxes with RA/Dec edges, drawn on the map or typed, with JSON import and export. */
function RegionEditor({ k, mode, busy }: { k: string; mode: analysis.AnalysisMode; busy?: string }) {
  const rs = regionsLib.useRegions(k)
  const mark = regionsLib.useMark(k)
  const drawing = regionsLib.useDrawFor()?.key === k
  const [wcs, setWcs] = useState<skybox.SkyboxWcs | null>(null)
  const [json, setJson] = useState<string | null>(null)
  const [jsonErr, setJsonErr] = useState<string | null>(null)
  useEffect(() => {
    let live = true
    analysis.renderWcs(k, mode).then(
      (w) => live && setWcs(w),
      () => {},
    )
    return () => {
      live = false
    }
  }, [k, mode])
  const problems = regionsLib.check(rs, wcs)
  const put = (next: regionsLib.Region[]) => regionsLib.setRegions(k, next)
  const patch = (i: number, f: (r: regionsLib.Region) => regionsLib.Region) => put(rs.map((r, j) => (j === i ? f(r) : r)))
  const rename = (i: number, name: string) => {
    const old = rs[i].name
    put(rs.map((r, j) => (j === i ? { ...r, name } : r.control === old ? { ...r, control: name } : r)))
  }
  const remove = (i: number) => {
    const old = rs[i].name
    put(rs.filter((_, j) => j !== i).map((r) => (r.control === old ? { ...r, control: null } : r)))
  }
  const addCentreBox = () => {
    if (!wcs) return
    // a box of a tenth of the render's smaller side, at the render centre
    const half = (Math.min(wcs.naxis[0], wcs.naxis[1]) * Math.abs(wcs.cdelt[1])) / 20
    const [ra, dec] = wcs.crval
    const dra = half / Math.max(0.01, Math.cos((dec * Math.PI) / 180))
    put([...rs, { name: regionsLib.newName(rs), poly: regionsLib.boxPoly(ra - dra, ra + dra, dec - half, dec + half), control: null, mask_sources: true }])
  }
  const full = rs.length >= regionsLib.UI_MAX_REGIONS
  const listProblem = problems.get('') ?? (mark && !mark.name ? mark.msg : null)
  return (
    <div className="rg">
      <h4>Regions</h4>
      <p className="fine">
        Boxes with RA and Dec edges in degrees, at most {regionsLib.UI_MAX_REGIONS}. The excess of a region is its mean over the sky median of the render; a
        control region gives the difference of the two.
      </p>
      {rs.map((r, i) => {
        const e = regionsLib.boxEdges(r.poly)
        const bad = (mark?.name === r.name ? mark.msg : null) ?? problems.get(r.name)
        const px = regionsLib.areaPx(r, wcs)
        return (
          <div key={i} className={`rg-row${bad ? ' bad' : ''}`}>
            <div className="rg-line">
              <NameField value={r.name} onCommit={(v) => rename(i, v)} />
              <label className="fine">
                control{' '}
                <select value={r.control ?? ''} onChange={(ev) => patch(i, (x) => ({ ...x, control: ev.target.value || null }))}>
                  <option value="">none</option>
                  {rs
                    .filter((o) => o.name !== r.name)
                    .map((o) => (
                      <option key={o.name} value={o.name}>
                        {o.name}
                      </option>
                    ))}
                </select>
              </label>
              <label className="fine" title="Mask compact sources inside the region (pixels more than 4 × the pixel noise above a 15 px median)">
                <input type="checkbox" checked={r.mask_sources} onChange={() => patch(i, (x) => ({ ...x, mask_sources: !x.mask_sources }))} /> mask sources
              </label>
              <button className="link-btn" onClick={() => remove(i)} aria-label={`Remove region ${r.name}`}>
                Remove
              </button>
            </div>
            {e ? (
              <div className="rg-line">
                <span className="fine">RA</span>
                <NumField value={e.raMin} label={`${r.name}: RA min (degrees)`} onCommit={(v) => patch(i, (x) => ({ ...x, poly: regionsLib.boxPoly(v, e.raMax, e.decMin, e.decMax) }))} />
                <NumField value={e.raMax} label={`${r.name}: RA max (degrees)`} onCommit={(v) => patch(i, (x) => ({ ...x, poly: regionsLib.boxPoly(e.raMin, v, e.decMin, e.decMax) }))} />
                <span className="fine">Dec</span>
                <NumField value={e.decMin} label={`${r.name}: Dec min (degrees)`} onCommit={(v) => patch(i, (x) => ({ ...x, poly: regionsLib.boxPoly(e.raMin, e.raMax, v, e.decMax) }))} />
                <NumField value={e.decMax} label={`${r.name}: Dec max (degrees)`} onCommit={(v) => patch(i, (x) => ({ ...x, poly: regionsLib.boxPoly(e.raMin, e.raMax, e.decMin, v) }))} />
              </div>
            ) : (
              <span className="fine">Polygon with {r.poly.length} vertices (edit it as JSON).</span>
            )}
            <span className="fine">{px != null ? `${Math.round(px).toLocaleString()} px on the render grid` : ''}</span>
            {bad && <span className="row-meta warn">{bad}</span>}
          </div>
        )
      })}
      {listProblem && <p className="warn">{listProblem}</p>}
      <span className="render-actions">
        <button className="link-btn" onClick={() => regionsLib.setDrawFor(drawing ? null : k)} aria-pressed={drawing} disabled={full}>
          {drawing ? 'Drawing: drag a box on the map (Esc stops)' : 'Draw a box'}
        </button>
        <button className="link-btn" onClick={addCentreBox} disabled={full || !wcs}>
          Add a box
        </button>
        <button
          className="link-btn"
          onClick={() => {
            setJsonErr(null)
            setJson(json == null ? JSON.stringify(regionsLib.specRegions(rs), null, 1) : null)
          }}
          aria-expanded={json != null}
        >
          JSON
        </button>
        {rs.length > 0 && (
          <button className="link-btn" onClick={() => put([])}>
            Remove all
          </button>
        )}
      </span>
      {json != null && (
        <div className="rg-json">
          <textarea aria-label="Regions as JSON" value={json} onChange={(e) => setJson(e.target.value)} rows={8} spellCheck={false} />
          <span className="render-actions">
            <button
              className="link-btn"
              onClick={() => {
                try {
                  put(regionsLib.parseRegions(json))
                  setJsonErr(null)
                } catch (e) {
                  setJsonErr(e instanceof Error ? e.message : String(e))
                }
              }}
            >
              Use this JSON
            </button>
            <span className="fine">The same list as the job spec ("regions").</span>
          </span>
          {jsonErr && <span className="row-meta warn">{jsonErr}</span>}
        </div>
      )}
      <span className="render-actions">
        <button className="action" onClick={() => analysis.requestAnalysis(k, mode, rs)} disabled={!rs.length || problems.size > 0 || !!busy || !wcs}>
          {busy ? `Measuring: ${busy}…` : `Measure ${rs.length === 1 ? 'the region' : `${rs.length} regions`}`}
        </button>
        {mode === 'member' && <span className="fine">One cloud job; it counts toward your daily jobs.</span>}
      </span>
    </div>
  )
}

/** 1e-4 MJy/sr, the unit of the region table. */
const e4 = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? 'none' : (v * 1e4).toFixed(1))

/** Phase-2 results: per band, one row per region; values in 1e-4 MJy/sr; the systematic error stays a separate column. */
function RegionTable({ a }: { a: analysis.Analysis }) {
  const rs = a.regions ?? []
  if (!rs.length) return null
  const bands = [...new Set(rs.flatMap((r) => Object.keys(r.bands)))]
  return (
    <>
      {bands.map((f) => {
        const models = [...new Set(rs.map((r) => r.bands[f]?.large_model).filter(Boolean))]
        const pairs = rs.filter((r) => r.bands[f]?.minus_control)
        return (
          <div key={f} className="rg-result">
            <h4>Regions{bands.length > 1 ? `, ${f}` : ` (${f})`}</h4>
            <div className="table-scroll">
              <table className="cov-table">
                <caption className="fine" style={{ textAlign: 'left' }}>
                  Excess over the sky median, in 10⁻⁴ MJy/sr: ± the statistical error; the background systematic is a separate number.
                </caption>
                <thead>
                  <tr>
                    <th>Region</th>
                    <th>Excess ± stat</th>
                    <th>± bkg</th>
                    <th>S/N</th>
                    <th>μ (mag/″²)</th>
                    <th>Local bkg</th>
                    <th>Pixels</th>
                  </tr>
                </thead>
                <tbody>
                  {rs.map((r) => {
                    const b = r.bands[f]
                    if (!b) return null
                    if (b.status !== 'ok')
                      return (
                        <tr key={r.name}>
                          <td>{r.name}</td>
                          <td colSpan={6} className="warn">
                            {b.status}
                          </td>
                        </tr>
                      )
                    return (
                      <tr key={r.name}>
                        <td>{r.name}</td>
                        <td>
                          {e4(b.excess)} ± {e4(b.error)}
                        </td>
                        <td title={b.excess_large != null ? `Excess over the large-scale background model: ${e4(b.excess_large)}` : undefined}>{e4(b.background_systematic)}</td>
                        <td>{b.snr != null ? b.snr.toFixed(1) : 'none'}</td>
                        <td>{fmtMag(b.mu)}</td>
                        <td>{e4(b.local_background)}</td>
                        <td title={`${b.n_masked ?? 0} masked; ${b.finite_fraction != null ? (b.finite_fraction * 100).toFixed(1) : '?'} % with data`}>{b.npix?.toLocaleString() ?? 'none'}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            {pairs.length > 0 && (
              <table className="cov-table">
                <caption className="fine" style={{ textAlign: 'left' }}>
                  Region minus its control, in 10⁻⁴ MJy/sr (the two statistical errors in quadrature)
                </caption>
                <thead>
                  <tr>
                    <th>Region − control</th>
                    <th>Difference ± error</th>
                    <th>S/N</th>
                  </tr>
                </thead>
                <tbody>
                  {pairs.map((r) => {
                    const m = r.bands[f].minus_control!
                    return (
                      <tr key={r.name}>
                        <td>
                          {r.name} − {r.control}
                        </td>
                        <td>
                          {e4(m.value)} ± {e4(m.error)}
                        </td>
                        <td>{m.snr.toFixed(1)}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}
            <p className="fine">
              {a.regions_method ? `${a.regions_method}${a.regions_method.endsWith('.') ? '' : '.'} ` : ''}
              {models.length ? `Large-scale background model for the systematic: ${models.join(', ')}. ` : ''}Local bkg: the mean of the phase-1 background map over the region,
              relative to the sky median (none: too few sky pixels under the region).
            </p>
          </div>
        )
      })}
    </>
  )
}

/**
 * Download links of an analysis result, in this order, when the result has the file. The SB map PNG is the map layer
 * (no labels); the SB figure has a colour bar, contour labels, scale bar, N/E arrows, title and region outlines.
 */
const ANALYSIS_FILES: [string, string][] = [
  ['sb_figure.png', 'SB figure (PNG)'],
  ['sb_map.png', 'SB map (overlay PNG)'],
  ['sources.ecsv', 'sources.ecsv'],
  ['segm.fits', 'segm.fits'],
  ['result.json', 'result.json'],
]

/** The result of an analysis: numbers with their units and methods, no verdicts (docs/analysis-design.md). */
function AnalysisPanel({ k, mode }: { k: string; mode: analysis.AnalysisMode | null }) {
  const v = analysis.useAnalysis(k)
  const open = analysis.useOpen(k)
  const onMap = analysis.useSbMap(k)
  const mapState = analysis.useSbMapBusy(k)
  if (!mode || v?.s !== 'done' || !open) return null
  const a = v.a
  const scale = a.grid?.scale_arcsec ?? null
  const bands = Object.entries(a.bands)
  const failed = Object.entries(a.status ?? {}).filter(([, s]) => s !== 'ok' && s !== 'not run')
  const fresh = analysis.linksFresh(v)
  const sb = a.sb_map
  return (
    <div className="analysis">
      {failed.map(([step, s]) => (
        <p key={step} className="warn">
          {step}: {s}
        </p>
      ))}
      {bands.map(([f, b]) => (
        <div key={f}>
          <h4>{bands.length > 1 ? `Analysis, ${f}` : `Analysis (${f})`}</h4>
          <dl>
            {b.background && (
              <div>
                <dt>Background</dt>
                <dd>
                  {fmtI(b.background.median)} MJy/sr{b.background.median_mu != null ? ` (${fmtMag(b.background.median_mu)} mag/arcsec²)` : ''}
                </dd>
              </div>
            )}
            {b.background?.range && (
              <div>
                <dt>Background range</dt>
                <dd>
                  {fmtI(b.background.range[0])} to {fmtI(b.background.range[1])} MJy/sr from the median{b.background.block_px ? `, in ${b.background.block_px} px blocks` : ''}
                </dd>
              </div>
            )}
            {b.noise && (
              <div>
                <dt>Pixel noise</dt>
                <dd>
                  {fmtI(b.noise.pixel_rms)} MJy/sr (robust RMS){b.noise.pixel_std != null ? `, ${fmtI(b.noise.pixel_std)} (standard deviation)` : ''}
                </dd>
              </div>
            )}
            {b.depth && (
              <div>
                <dt>Point source, 5σ</dt>
                <dd>
                  {fmtMag(b.depth.point_5sigma)} AB
                  {b.depth.point_aperture_px ? ` in a ${b.depth.point_aperture_px} px box${scale ? ` (${(b.depth.point_aperture_px * scale).toFixed(2)}″)` : ''}` : ''}; with the pixel noise only:{' '}
                  {fmtMag(b.depth.point_5sigma_white_noise)} AB
                </dd>
              </div>
            )}
            {b.depth?.sb_1sigma && (
              <div>
                <dt>Surface brightness, 1σ</dt>
                <dd>
                  {Object.entries(b.depth.sb_1sigma)
                    .map(([s, m]) => `${fmtMag(m)} (${s.replace('arcsec', '″')} scale)`)
                    .join(', ')}{' '}
                  mag/arcsec²
                </dd>
              </div>
            )}
            {b.sources && (
              <div>
                <dt>Sources</dt>
                <dd>{b.sources.n.toLocaleString()}</dd>
              </div>
            )}
            {b.finite_fraction != null && (
              <div>
                <dt>Pixels with data</dt>
                <dd>{(b.finite_fraction * 100).toFixed(1)} %</dd>
              </div>
            )}
          </dl>
          {!!b.noise?.empty_apertures?.length && (
            <table className="cov-table">
              <caption className="fine" style={{ textAlign: 'left' }}>
                Empty apertures: the scatter of the aperture means
              </caption>
              <thead>
                <tr>
                  <th>Box side</th>
                  <th>σ of the mean (MJy/sr)</th>
                  <th>Apertures</th>
                </tr>
              </thead>
              <tbody>
                {b.noise.empty_apertures.map((e) => (
                  <tr key={e.side_px}>
                    <td>
                      {e.side_px} px{scale ? ` (${(e.side_px * scale).toFixed(2)}″)` : ''}
                    </td>
                    <td>{fmtI(e.sigma_mean)}</td>
                    <td>{e.n.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ))}
      {!!a.colours?.pairs?.length && (
        <table className="cov-table">
          <caption className="fine" style={{ textAlign: 'left' }}>
            Colours of the sources (AB){a.colours.psf_matched === false ? '; the bands are not PSF-matched' : ''}
          </caption>
          <thead>
            <tr>
              <th>Colour</th>
              <th>Median</th>
              <th>Scatter</th>
              <th>Sources</th>
            </tr>
          </thead>
          <tbody>
            {a.colours.pairs.map((c) => (
              <tr key={c.colour}>
                <td>{c.colour}</td>
                <td>{fmtMag(c.median)}</td>
                <td>{fmtMag(c.scatter)}</td>
                <td>{c.n_good.toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <RegionTable a={a} />
      {sb && (
        <div className="sb-legend">
          <span>
            Surface-brightness map{sb.band ? ` (${sb.band})` : ''}: white at {sb.white_mu.toFixed(1)}, black at {sb.black_mu.toFixed(1)} mag/arcsec² <span className="ramp" aria-hidden="true" />
          </span>
          {sb.contours.map((c) => (
            <span key={c.mu}>
              <i style={{ borderColor: analysis.contourColour(c.colour) }} />
              {c.mu.toFixed(1)}
            </span>
          ))}
        </div>
      )}
      {typeof mapState === 'string' && <p className="warn">SB map: {mapState}</p>}
      <span className="render-actions">
        {v.files['sb_map.png'] && (
          <button className="link-btn" onClick={() => void analysis.toggleSbMap(k, mode)} disabled={mapState === null} aria-pressed={onMap}>
            {mapState === null ? 'Loading…' : onMap ? 'Hide SB map' : 'Show SB map'}
          </button>
        )}
        {fresh ? (
          ANALYSIS_FILES.map(
            ([n, label]) =>
              v.files[n] && (
                <a key={n} className="link-btn" href={v.files[n]} target="_blank" rel="noreferrer" download={`${k}-${n}`}>
                  {label}
                </a>
              ),
          )
        ) : (
          <button className="link-btn" onClick={() => analysis.requestAnalysis(k, mode)}>
            Files: new links
          </button>
        )}
      </span>
      <AttachToTarget k={k} mode={mode} analysisId={v.id} regionNames={(a.regions ?? []).map((r) => r.name)} />
      <RegionEditor k={k} mode={mode} busy={v.busy} />
      <details>
        <summary>Methods</summary>
        {bands.map(([f, b]) =>
          [b.background?.method && `Background: ${b.background.method}.`, b.noise?.method && `Noise: ${b.noise.method}.`, b.depth?.method && `Depth: ${b.depth.method}.`]
            .filter(Boolean)
            .map((t) => (
              <p key={`${f}${t}`}>
                {bands.length > 1 ? `${f}, ` : ''}
                {t}
              </p>
            )),
        )}
        {a.colours?.method && <p>Colours: {a.colours.method}.</p>}
        {a.versions && (
          <p>
            Versions: {Object.entries(a.versions)
              .map(([n, x]) => `${n} ${x}`)
              .join(', ')}
            .
          </p>
        )}
      </details>
    </div>
  )
}

function SharedImageButton({ s, ctl }: { s: gallery.SharedRender; ctl: SharedCtl }) {
  const on = !!ctl.on[s.key]
  return (
    <button className="link-btn" onClick={() => ctl.toggle(s)} disabled={ctl.busy === s.key} aria-pressed={on}>
      {ctl.busy === s.key ? 'Loading…' : on ? 'Hide image' : 'Show image'}
    </button>
  )
}

/** The site catalogue of all finished renders (members, public and admin), newest first. */
const SharedList = memo(function SharedList({ shared, ctl, goto, select, fitsMode }: { shared: gallery.SharedRender[]; ctl: SharedCtl; goto: (ra: number | null, dec: number | null, f?: number) => void; select: (s: Selection) => void; fitsMode: fits.FitsMode | null }) {
  const [n, setN] = useState(SHARED_PAGE)
  if (!shared.length) return null
  return (
    <section className="block">
      <h2>Shared renders</h2>
      <p className="fine">The finished renders of all visitors and members, newest first. Public renders stay for 30 days.</p>
      <ul className="list">
        {shared.slice(0, n).map((s) => (
          <li key={s.key} className="render-row">
            <div className="render-body">
              <button
                className="row-title link-btn"
                onClick={() => {
                  select({ kind: 'shared', item: s })
                  goto(s.ra, s.dec, sharedFov(s))
                }}
              >
                {gallery.sharedTitle(s)}
              </button>
              <span className="row-meta">
                {[sharedPx(s), fmtWhen(s.created * 1000), s.expires ? `kept until ${fmtWhen(s.expires * 1000)}` : null].filter(Boolean).join(' · ')}
              </span>
              {ctl.err?.key === s.key && <span className="row-meta warn">{ctl.err.msg}</span>}
              <span className="render-actions">
                <button className="link-btn" onClick={() => goto(s.ra, s.dec, sharedFov(s))}>
                  Go to
                </button>
                <SharedImageButton s={s} ctl={ctl} />
                <a className="link-btn" href={gallery.sharedUrl(s.png)} target="_blank" rel="noreferrer">
                  PNG
                </a>
                <a className="link-btn" href={gallery.sharedUrl(s.json)} target="_blank" rel="noreferrer">
                  JSON
                </a>
                <FitsButton k={s.key} mode={fitsMode} />
                <AnalyzeButton k={s.key} mode={fitsMode} />
              </span>
              <AnalysisPanel k={s.key} mode={fitsMode} />
            </div>
          </li>
        ))}
      </ul>
      {n < shared.length && (
        <button className="link-btn" onClick={() => setN(n + SHARED_PAGE)}>
          Show more ({shared.length - n})
        </button>
      )}
    </section>
  )
})

const RenderPanel = memo(function RenderPanel(p: {
  api: { ok: boolean; detail: string } | null
  /** Cloud mode: the renders are member jobs; no local API (no warning, no server list). */
  cloud: boolean
  /** A line under the title (public renders: what they use and how long they stay). */
  note?: string
  renders: RenderJob[]
  setRenders: (f: (rs: RenderJob[]) => RenderJob[]) => void
  batches: BatchInfo[]
  cancelBatch: (id: string) => void
  removeBatch: (id: string) => void
  stitchBatch: (b: BatchInfo) => void
  exports: ExportInfo[]
  showExport: (id: string, on: boolean) => void
  cancelExport: (id: string) => void
  removeExport: (id: string) => void
  openCompare: (pair: string) => void
  goto: (ra: number | null, dec: number | null, f?: number) => void
  /** A member is signed in: FITS of the member's cloud renders. */
  member: boolean
}) {
  // pairs whose Roman and JWST renders are both done: the compare view can open
  const pairsDone = new Set<string>()
  {
    const n = new Map<string, number>()
    for (const r of p.renders) if (r.pair && r.status === 'done') n.set(r.pair, (n.get(r.pair) ?? 0) + 1)
    for (const [k, v] of n) if (v >= 2) pairsDone.add(k)
  }
  const [now, setNow] = useState(() => Date.now())
  const singles = p.renders.filter((r) => !r.batch)
  const running = singles.some((r) => !skybox.isEnded(r.status))
  useEffect(() => {
    if (!running) return
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [running])
  const set = (id: string, f: (r: RenderJob) => RenderJob) => p.setRenders((rs) => rs.map((r) => (r.id === id ? f(r) : r)))
  return (
    <section className="block">
      <h2>Renders</h2>
      {!p.cloud && p.api && !p.api.ok && <p className="warn">{p.api.detail}</p>}
      {p.note && <p className="fine">{p.note}</p>}
      {!p.cloud && <ServerDownloads active={p.renders.some((r) => !skybox.isEnded(r.status) && r.status !== 'planned')} />}
      {zipdl.zipRenders(p.renders).length > 1 && (
        <div className="render-actions">
          <ZipButton label="renders" renders={p.renders} text={`Download all as zip (${zipdl.zipRenders(p.renders).length})`} />
        </div>
      )}
      {!p.renders.length && (
        <p className="fine">
          Use the bar at the bottom of the map: Render view renders the current view (below {skybox.MAX_BOX_ARCMIN / 60}°); Select region splits a box
          into one render per Roman skycell. A ready 8′ box takes about 5 s; a new field with downloads about 1 min.
        </p>
      )}
      {p.exports.map((e) => (
        <ExportRow key={e.id} e={e} show={p.showExport} cancel={p.cancelExport} remove={p.removeExport} />
      ))}
      {p.batches.map((b) => (
        <BatchRow
          key={b.id}
          b={b}
          tiles={p.renders.filter((r) => r.batch === b.id)}
          setRenders={p.setRenders}
          cancel={p.cancelBatch}
          remove={p.removeBatch}
          stitch={p.stitchBatch}
          goto={p.goto}
          pairsDone={pairsDone}
          openCompare={p.openCompare}
        />
      ))}
      {singles.length > 0 && (
        <ul className="list">
          {singles.map((r) => {
            const bx = skybox.renderedBox(r)
            const [W, H] = bx.px
            const asked = r.snapped
              ? ` · asked ${r.req.w.toFixed(1)}′ × ${r.req.h.toFixed(1)}′${Math.abs(r.req.scale - bx.scale) > 0.0005 ? ` at ${r.req.scale.toFixed(3)}″/px` : ''}`
              : ''
            const ended = skybox.isEnded(r.status)
            const secs = ended ? r.elapsedS : Math.round((now - r.started) / 1000)
            // FITS and analysis: the local API for local renders, a cloud job for a member's own cloud renders
            const rowMode: 'local' | 'member' | null = r.publicToken ? null : r.cloud ? (p.member ? 'member' : null) : p.cloud ? null : 'local'
            const rowKey = r.key ?? r.result?.key
            return (
              <li key={r.id} className="render-row">
                {r.status === 'done' && (
                  <input type="checkbox" aria-label="Show this render" checked={r.shown} onChange={() => set(r.id, (x) => ({ ...x, shown: !x.shown }))} />
                )}
                <div className="render-body">
                  <span className="row-title">
                    {[skybox.TELESCOPE_TEXT[skybox.telescopeOf(r.req)], r.skycell ?? `${bx.w.toFixed(1)}′ × ${bx.h.toFixed(1)}′`, r.req.profile].filter(Boolean).join(' · ')}{' '}
                    <span className={`count ${r.status === 'error' || r.status === 'empty' ? 'bad' : ''}`}>
                      {/* an ended job: the status is the truth (the API can leave stage at e.g. "select" for an empty box) */}
                      {ended ? (skybox.STAGE_TEXT[r.status] ?? r.status) : (skybox.STAGE_TEXT[r.stage] ?? r.stage)}
                    </span>
                  </span>
                  <span className="row-meta" title={asked ? 'The server renders on a fixed grid, a little larger than the box asked for, so that nearby renders reuse one image.' : undefined}>
                    {W} × {H} px at {bx.scale.toFixed(3)}″/px{asked} · {skybox.usedFilters(r).join(' / ') || 'automatic filters'}
                    {typeof secs === 'number' ? ` · ${secs.toFixed(ended ? 1 : 0)} s` : ''}
                    {r.result?.cached ? ' · from cache' : ''}
                    {r.result?.programs?.length ? ` · programs ${r.result.programs.join(', ')}` : ''}
                  </span>
                  {!ended && <JobState r={r} />}
                  {r.error && <span className="row-meta warn">{r.error}</span>}
                  <span className="render-actions">
                    {r.pair && skybox.telescopeOf(r.req) === 'roman' && pairsDone.has(r.pair) && (
                      <button className="link-btn" onClick={() => p.openCompare(r.pair!)}>
                        Compare with JWST
                      </button>
                    )}
                    <button className="link-btn" onClick={() => p.goto(bx.ra, bx.dec, (Math.max(bx.w, bx.h) / 60) * 1.3)}>
                      Go to
                    </button>
                    {r.pngUrl && (
                      <a className="link-btn" href={skybox.fileUrl(r.pngUrl)} target="_blank" rel="noreferrer">
                        PNG
                      </a>
                    )}
                    {r.pngUrl && (
                      <a className="link-btn" href={skybox.fileUrl(r.pngUrl.replace(/\.png$/, '.json'))} target="_blank" rel="noreferrer" title="Request, profile and WCS (provenance)">
                        JSON
                      </a>
                    )}
                    {r.status === 'done' && (r.key ?? r.result?.key) && (
                      <>
                        <FitsButton k={(r.key ?? r.result?.key)!} mode={rowMode} />
                        <AnalyzeButton k={(r.key ?? r.result?.key)!} mode={rowMode} />
                      </>
                    )}
                    {ended && (
                      <button className="link-btn" onClick={() => p.setRenders((rs) => rs.filter((x) => x.id !== r.id))}>
                        Remove
                      </button>
                    )}
                  </span>
                  {r.status === 'done' && rowKey && <AnalysisPanel k={rowKey} mode={rowMode} />}
                </div>
              </li>
            )
          })}
        </ul>
      )}
      {!p.cloud && <StoredList renders={p.renders} setRenders={p.setRenders} goto={p.goto} />}
    </section>
  )
})

/** Most images of one batch that "Show images" puts on the map: each is a full-resolution PNG in GPU memory. */
const BATCH_SHOW_MAX = 40

function BatchRow({ b, tiles, setRenders, cancel, remove, stitch, goto, pairsDone, openCompare }: {
  stitch: (b: BatchInfo) => void
  pairsDone: Set<string>
  openCompare: (pair: string) => void
  b: BatchInfo
  tiles: RenderJob[]
  setRenders: (f: (rs: RenderJob[]) => RenderJob[]) => void
  cancel: (id: string) => void
  remove: (id: string) => void
  goto: (ra: number | null, dec: number | null, f?: number) => void
}) {
  const [open, setOpen] = useState(false)
  const c: Record<string, number> = {}
  for (const t of tiles) c[t.status] = (c[t.status] ?? 0) + 1
  const done = c.done ?? 0
  const ended = tiles.filter((t) => skybox.isEnded(t.status)).length
  const waiting = (c.planned ?? 0) + (c.queued ?? 0)
  const running = tiles.length - ended - waiting
  const finished = ended === tiles.length
  const shownN = tiles.filter((t) => t.shown).length
  const parts = [
    done ? `${done} done` : '',
    c.empty ? `${c.empty} no data` : '',
    c.error ? `${c.error} failed` : '',
    c.cancelled ? `${c.cancelled} cancelled` : '',
    running ? `${running} running` : '',
    waiting ? `${waiting} waiting` : '',
  ].filter(Boolean)
  const req = tiles[0]?.req
  const downloadManifest = () => {
    const blob = batchLib.manifest(
      b.label,
      tiles.map((t) => ({
        box: { ra: t.req.ra, dec: t.req.dec, w: t.req.w, h: t.req.h, skycell: t.skycell },
        status: t.status,
        png: t.pngUrl ? skybox.fileUrl(t.pngUrl) : undefined,
        json: t.pngUrl ? skybox.fileUrl(t.pngUrl.replace(/\.png$/, '.json')) : undefined,
        error: t.error,
      })),
    )
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `${b.id}.json`
    a.click()
    setTimeout(() => URL.revokeObjectURL(a.href), 1000)
  }
  const [showErr, setShowErr] = useState<string | null>(null)
  const showImages = async (on: boolean) => {
    if (!on) {
      setRenders((rs) => rs.map((r) => (r.batch !== b.id ? r : { ...r, shown: false })))
      return
    }
    // batch jobs carry no WCS: read it from each render's JSON file (the first BATCH_SHOW_MAX finished tiles)
    const pick = tiles.filter((t) => t.status === 'done' && t.pngUrl).slice(0, BATCH_SHOW_MAX)
    try {
      const wcs = await Promise.all(pick.map((t) => (t.result?.wcs ? Promise.resolve(t.result.wcs) : skybox.renderWcs(t.pngUrl!))))
      const m = new Map(pick.map((t, i) => [t.id, wcs[i]]))
      setRenders((rs) =>
        rs.map((r) => (r.batch !== b.id ? r : m.has(r.id) ? { ...r, shown: true, result: { ...(r.result ?? { key: r.key ?? '', png: '' }), wcs: m.get(r.id)! } } : { ...r, shown: false })),
      )
      setShowErr(null)
    } catch (e) {
      setShowErr(e instanceof Error ? e.message : String(e))
    }
  }
  const serverDone = b.server.some((x) => x.status === 'done')
  const budget = b.server.find((x) => x.budgetReached)
  const serverErr = b.server.filter((x) => x.error)
  return (
    <div className="batch">
      <span className="row-title">{b.label}</span>
      <span className="row-meta">
        {req ? `${req.profile} · ${req.filters.join(' / ') || 'automatic filters'} · ${req.scale.toFixed(3)}″/px` : ''}
        {b.fetch ? ' · with MAST download' : ''}
      </span>
      <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={tiles.length} aria-valuenow={ended}>
        <i style={{ width: `${(100 * ended) / Math.max(1, tiles.length)}%` }} />
      </div>
      <span className="row-meta">{parts.join(', ')}</span>
      {b.server
        .filter((x) => x.queuePosition && x.status === 'queued')
        .map((x) => (
          <span key={`q-${x.tel}`} className="row-meta">
            {b.server.length > 1 ? `${skybox.TELESCOPE_TEXT[x.tel]}: ` : ''}Number {x.queuePosition} in the queue
          </span>
        ))}
      {b.server
        .filter((x) => x.download && (x.download.files_total || x.download.bytes_total))
        .map((x) => (
          <ProgressLine key={x.tel} p={x.download!} label={`${b.server.length > 1 ? `${skybox.TELESCOPE_TEXT[x.tel]} ` : ''}MAST download`} />
        ))}
      {budget && <span className="row-meta warn">The download budget is used up ({budget.downloadGb?.toFixed(1)} GB): the remaining tiles render from local data only.</span>}
      {serverErr.map((x) => (
        <span key={x.tel} className="row-meta warn">
          {b.server.length > 1 ? `${skybox.TELESCOPE_TEXT[x.tel]}: ` : ''}
          {x.error}
        </span>
      ))}
      {showErr && <span className="row-meta warn">{showErr}</span>}
      <span className="render-actions">
        <button className="link-btn" onClick={() => goto(b.ra, b.dec, b.fov)}>
          Go to
        </button>
        {done > 0 && (
          <button className="link-btn" onClick={() => showImages(shownN === 0)} title={`At most ${BATCH_SHOW_MAX} images; the live tiles show the same data`}>
            {shownN ? 'Hide images' : 'Show images'}
          </button>
        )}
        {done > 0 && (
          <button className="link-btn" onClick={downloadManifest} title="A JSON list of the tiles with their PNG and provenance URLs">
            File list
          </button>
        )}
        <ZipButton label={b.label} renders={tiles} text="Download zip" />
        <button className="link-btn" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? 'Hide tiles' : 'Tiles'}
        </button>
        {finished && serverDone && done > 0 && (
          <button className="link-btn" onClick={() => stitch(b)} title="One seamless image of the batch area: tiled TIFF, and PNG up to 16,384 px a side">
            Stitch
          </button>
        )}
        {!finished && waiting > 0 && (
          <button className="link-btn" onClick={() => cancel(b.id)} title="Running tiles finish; queued tiles stop">
            Cancel
          </button>
        )}
        {finished && (
          <button className="link-btn" onClick={() => remove(b.id)}>
            Remove
          </button>
        )}
      </span>
      {open && (
        <ul className="sublist batch-tiles">
          {tiles.map((t) => (
            <li key={t.id}>
              <button className="link-btn" onClick={() => goto(t.req.ra, t.req.dec, (Math.max(t.req.w, t.req.h) / 60) * 1.3)}>
                {t.skycell ?? `${t.req.ra.toFixed(3)} ${t.req.dec.toFixed(3)}`}
              </button>{' '}
              {t.pair && <span className="row-meta">{skybox.TELESCOPE_TEXT[skybox.telescopeOf(t.req)]} </span>}
              <span className={`row-meta ${t.status === 'error' ? 'warn' : ''}`}>
                {skybox.isEnded(t.status) ? (skybox.STAGE_TEXT[t.status] ?? t.status) : (skybox.STAGE_TEXT[t.stage] ?? t.stage)}
                {!skybox.isEnded(t.status) && t.progress ? ` · ${skybox.progressText(t.progress)}` : ''}
                {!skybox.isEnded(t.status) && t.stage === 'queued' && t.queuePosition ? ` · number ${t.queuePosition} in the queue` : ''}
                {t.error ? `: ${t.error}` : ''}
              </span>{' '}
              {t.pngUrl && (
                <a className="link-btn" href={skybox.fileUrl(t.pngUrl)} target="_blank" rel="noreferrer">
                  PNG
                </a>
              )}
              {t.pair && skybox.telescopeOf(t.req) === 'roman' && pairsDone.has(t.pair) && (
                <>
                  {' '}
                  <button className="link-btn" onClick={() => openCompare(t.pair!)}>
                    Compare
                  </button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

// ------------------------------------------------------------------ Export rows (Renders tab)

const EXPORT_FILE_TEXT: Record<string, string> = { 'image.tif': 'TIFF', 'image.png': 'PNG', 'image.fits': 'FITS', 'meta.json': 'meta' }

function ExportRow({ e, show, cancel, remove }: { e: ExportInfo; show: (id: string, on: boolean) => void; cancel: (id: string) => void; remove: (id: string) => void }) {
  const v = e.view
  const ended = ['done', 'error', 'cancelled'].includes(v.status) || !!e.error
  const files = Object.entries(v.files ?? {})
  return (
    <div className="batch">
      <span className="row-title">
        {e.label}{' '}
        <span className={`count ${v.status === 'error' || e.error ? 'bad' : ''}`}>{e.error ? 'failed' : v.status === 'done' ? 'done' : (v.stage ?? v.status)}</span>
      </span>
      <span className="row-meta">
        {v.size_px ? `${v.size_px[0].toLocaleString()} × ${v.size_px[1].toLocaleString()} px` : ''}
        {v.elapsed_s ? ` · ${Math.round(v.elapsed_s)} s` : ''}
        {!ended && v.detail ? ` · ${v.detail}` : ''}
      </span>
      {/* the detail text already gives the blocks and the time left */}
      {!ended && v.progress && <ProgressLine p={v.progress} label="Export" barOnly />}
      {(e.error || v.error) && <span className="row-meta warn">{e.error ?? v.error}</span>}
      <span className="render-actions">
        {files.map(([name, f]) => (
          <a key={name} className="link-btn" href={skybox.fileUrl(f.url)} target="_blank" rel="noreferrer" download title={`${name}, ${skybox.fmtBytes(f.bytes)}`}>
            {EXPORT_FILE_TEXT[name] ?? name} ({skybox.fmtBytes(f.bytes)})
          </a>
        ))}
        {v.meta_url && (
          <a className="link-btn" href={skybox.fileUrl(v.meta_url)} target="_blank" rel="noreferrer" title="Request, WCS and timing">
            meta
          </a>
        )}
        {v.files?.['image.png'] && v.id && (
          <button className="link-btn" onClick={() => show(e.id, !e.shown)}>
            {e.shown ? 'Hide on map' : 'Show on map'}
          </button>
        )}
        {!ended && v.id && (
          <button className="link-btn" onClick={() => cancel(e.id)}>
            Cancel
          </button>
        )}
        {ended && (
          <button className="link-btn" onClick={() => remove(e.id)}>
            Remove
          </button>
        )}
      </span>
    </div>
  )
}

// ------------------------------------------------------------------ One stitched image of the region

const EXPORT_SCALES = [0.055, 0.11, 0.22, 0.44, 0.88]

function ExportBox({ region, scale, setScale, fits, setFits, both, start }: {
  region: Region
  scale: number
  setScale: (s: number) => void
  fits: boolean
  setFits: (b: boolean) => void
  both: boolean
  start: () => void
}) {
  const box = batchLib.regionBox(region)
  const W = Math.round((box.w * 60) / scale)
  const H = Math.round((box.h * 60) / scale)
  const tooBig = Math.max(W, H) > skybox.EXPORT_MAX_SIDE || W * H > skybox.EXPORT_MAX_PX
  const pngOk = Math.max(W, H) <= skybox.EXPORT_PNG_MAX_SIDE
  return (
    <div className="export-box">
      <h4>One stitched image</h4>
      <div className="plan-split">
        Pixel
        <select value={scale} onChange={(e) => setScale(Number(e.target.value))}>
          {EXPORT_SCALES.map((x) => (
            <option key={x} value={x}>
              {x}″
            </option>
          ))}
        </select>
        <label className="toggle">
          <input type="checkbox" checked={fits} disabled={!pngOk} onChange={() => setFits(!fits)} />
          FITS too
        </label>
      </div>
      <p className="fine">
        {box.w.toFixed(1)}′ × {box.h.toFixed(1)}′ → {W.toLocaleString()} × {H.toLocaleString()} px ({(W * H) / 1e6 < 10 ? ((W * H) / 1e6).toFixed(1) : ((W * H) / 1e6).toFixed(0)} Mpx). Tiled TIFF
        {pngOk ? ', PNG' : ' only (PNG and FITS: at most 16,384 px a side)'}
        {pngOk && fits ? ', FITS (one extension per filter)' : ''}. No seams: one projection and one stretch for the whole box.
        {both ? ' Roman + JWST: JWST over Roman at 60 % opacity.' : ''}
      </p>
      {tooBig && <p className="warn">More than 65,536 px a side or 2.2 Gpx. Choose a larger pixel or a smaller box.</p>}
      <div className="sel-actions">
        <button className="action" onClick={start} disabled={tooBig}>
          Export one image
        </button>
      </div>
    </div>
  )
}

// ------------------------------------------------------------------ JWST images in the view

/** Filter number for sorting: F090W -> 90, F1500W -> 1500 (the wavelength in units of 10 nm). */
const filterNum = (f: string) => Number(f.match(/\d+/)?.[0] ?? 0)

function JwstCoveragePanel({ cov, pick, close }: {
  cov: { state: 'loading' | 'done' | 'error'; data?: skybox.JwstCoverage; error?: string; box?: string }
  pick: (filter: string) => void
  close: () => void
}) {
  const rows = cov.data ? Object.entries(cov.data.filters).sort((a, b) => filterNum(a[0]) - filterNum(b[0])) : []
  return (
    <div className="jwst-cov" role="dialog" aria-label="Public JWST images in the view">
      <div className="sel-head">
        <h3>JWST images in the view</h3>
        <button className="icon-btn" onClick={close} aria-label="Close">
          ×
        </button>
      </div>
      <p className="fine">{cov.box}</p>
      {cov.state === 'loading' && <p className="fine">Searching MAST. A new area takes 16 to 30 s.</p>}
      {cov.state === 'error' && <p className="warn">{cov.error}</p>}
      {cov.state === 'done' && cov.data && (
        <>
          {rows.length === 0 ? (
            <p className="fine">No public JWST L3 image overlaps the view.</p>
          ) : (
            <>
              <p className="fine">
                Automatic choice: {cov.data.auto_filters.join(' / ') || 'none'}.
                {cov.data.exclusive_access_products ? ` ${cov.data.exclusive_access_products} more products are still in exclusive access.` : ''} Click a filter to
                render it alone.
              </p>
              <table className="cov-table">
                <thead>
                  <tr>
                    <th>Filter</th>
                    <th>Covers</th>
                    <th>Images</th>
                    <th>Deepest</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map(([f, v]) => {
                    const deep = Math.max(0, ...v.products.map((x) => x.t_exptime || 0))
                    const instr = [...new Set(v.products.map((x) => x.instrument.split('/')[0]))].join(', ')
                    return (
                      <tr key={f}>
                        <td>
                          <button className="link-btn" onClick={() => pick(f)} title={instr}>
                            {f}
                          </button>
                        </td>
                        <td>{Math.round(v.coverage * 100)}%</td>
                        <td>
                          {v.products.length}
                          {v.products.some((x) => x.local) ? ' (on server)' : ''}
                        </td>
                        <td>{deep ? `${(deep / 3600).toFixed(1)} h` : ''}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </>
          )}
        </>
      )}
    </div>
  )
}

// ------------------------------------------------------------------ Roman and JWST compare view

type CompareMode = 'side' | 'blink' | 'swipe' | 'overlay'

function CompareView({ pair, close }: { pair: [RenderJob, RenderJob]; close: () => void }) {
  const [mode, setMode] = useState<CompareMode>('swipe')
  const [split, setSplit] = useState(50)
  const [showB, setShowB] = useState(false)
  const [opacity, setOpacity] = useState(0.7)
  const [comp, setComp] = useState<{ state: 'busy' | 'done' | 'error'; url?: string; error?: string } | null>(null)
  const saveComposite = () => {
    if (!pair[0].key || !pair[1].key) return
    setComp({ state: 'busy' })
    skybox.composite(pair[0].key, pair[1].key, opacity).then(
      (c) => setComp({ state: 'done', url: skybox.fileUrl(c.png_url) }),
      (e) => setComp({ state: 'error', error: e instanceof Error ? e.message : String(e) }),
    )
  }
  useEffect(() => {
    if (mode !== 'blink') return
    const t = setInterval(() => setShowB((x) => !x), 800)
    return () => clearInterval(t)
  }, [mode])
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [close])
  const [a, b] = pair
  const label = (r: RenderJob) => `${skybox.TELESCOPE_TEXT[skybox.telescopeOf(r.req)]} ${skybox.usedFilters(r).join(' / ')}`
  const src = (r: RenderJob) => skybox.fileUrl(r.pngUrl!)
  // the rendered grid (the API can snap the asked box to a larger one; both renders of a pair get the same grid)
  const bx = skybox.renderedBox(a)
  const [W, H] = bx.px
  return (
    <div className="compare" role="dialog" aria-label="Compare Roman and JWST">
      <div className="compare-head">
        <h3>
          {label(a)} and {label(b)}
        </h3>
        <div className="seg" role="radiogroup" aria-label="Compare mode">
          {(
            [
              ['swipe', 'Swipe'],
              ['overlay', 'Overlay'],
              ['blink', 'Blink'],
              ['side', 'Side by side'],
            ] as [CompareMode, string][]
          ).map(([m, t]) => (
            <button key={m} role="radio" aria-checked={mode === m} className={mode === m ? 'on' : ''} onClick={() => setMode(m)}>
              {t}
            </button>
          ))}
        </div>
        <button className="icon-btn" onClick={close} aria-label="Close">
          ×
        </button>
      </div>
      {mode === 'side' ? (
        <div className="compare-side">
          {[a, b].map((r) => (
            <figure key={r.id}>
              <img src={src(r)} alt={label(r)} />
              <figcaption>{label(r)}</figcaption>
            </figure>
          ))}
        </div>
      ) : (
        // both images fill the stage with object-fit: contain; equal sizes give the same placement, so they stay aligned
        <div className="compare-stage">
          <img src={src(a)} alt={label(a)} />
          {mode === 'swipe' ? (
            <img src={src(b)} alt={label(b)} style={{ clipPath: `inset(0 0 0 ${split}%)` }} />
          ) : mode === 'overlay' ? (
            <img src={src(b)} alt={label(b)} style={{ opacity }} />
          ) : (
            <img src={src(b)} alt={label(b)} style={{ opacity: showB ? 1 : 0 }} />
          )}
          {mode === 'swipe' && <i className="swipe-line" style={{ left: `${split}%` }} />}
          <span className="stage-label">
            {mode === 'blink' ? label(showB ? b : a) : mode === 'overlay' ? `${label(b)} over ${label(a)}, ${Math.round(opacity * 100)} %` : `${label(a)} | ${label(b)}`}
          </span>
        </div>
      )}
      {mode === 'swipe' && (
        <input className="swipe" type="range" min={0} max={100} value={split} onChange={(e) => setSplit(Number(e.target.value))} aria-label="Swipe position" />
      )}
      {mode === 'overlay' && (
        <div className="compare-tools">
          <label className="slider">
            JWST opacity
            <input type="range" min={0} max={1} step={0.05} value={opacity} onChange={(e) => setOpacity(Number(e.target.value))} />
            <span className="mono">{Math.round(opacity * 100)}%</span>
          </label>
          <button className="action" onClick={saveComposite} disabled={!a.key || !b.key || comp?.state === 'busy'} title="The server writes this overlay as one PNG on the same grid">
            {comp?.state === 'busy' ? 'Writing…' : 'Save as PNG'}
          </button>
          {comp?.state === 'done' && (
            <a className="link-btn" href={comp.url} target="_blank" rel="noreferrer">
              Composite PNG
            </a>
          )}
          {comp?.state === 'error' && <span className="warn">{comp.error}</span>}
        </div>
      )}
      <p className="fine">
        Same box and pixel grid: {W.toLocaleString()} × {H.toLocaleString()} px at {bx.scale.toFixed(3)}″/px, {fmtRaDec(bx.ra, bx.dec)}. JWST programs{' '}
        {b.result?.programs?.join(', ') || 'not listed'}. The JWST depth changes between programs, so shallow areas show noise in that filter's colour;
        NIRCam wisps and claws show at the core stretch. Both are display stretches, not photometric colours.
      </p>
    </div>
  )
}

// ------------------------------------------------------------------ Overlap

const OverlapSummary = memo(function OverlapSummary({ data, seq, goto, select }: { data: SkyData; seq: number; goto: (ra: number | null, dec: number | null, f?: number) => void; select: (s: Selection) => void }) {
  const o = data.meta.overlap
  const [open, setOpen] = useState<number | null>(null)
  const byRoman = useMemo(() => {
    const m = new Map<number, OverlapGroup[]>()
    for (const g of data.groups) {
      if (!m.has(g.roman_program)) m.set(g.roman_program, [])
      m.get(g.roman_program)!.push(g)
    }
    return [...m.entries()]
      .map(([p, gs]) => ({
        p,
        title: gs[0].roman_title,
        gs: gs.sort((a, b) => b.jwst_visits - a.jwst_visits),
        jwstVisits: gs.reduce((n, g) => n + g.jwst_visits, 0),
      }))
      .sort((a, b) => b.jwstVisits - a.jwstVisits)
    // seq: the overlap files came in (loadDeferred fills data.groups in place)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, seq])
  const bestRegion = (rp: number, jp: number) =>
    data.overlaps.find((r) => r.jwst_program === jp && r.roman_programs.includes(rp)) ?? null
  const fields = useMemo(() => (open == null ? [] : programFields(data, open)), [data, open])
  const showField = (f: ProgramField) => {
    select({ kind: 'roman', item: f.newest })
    goto(f.ra, f.dec, f.fov)
  }
  const openProgram = (p: number) => {
    if (open === p) {
      setOpen(null)
      return
    }
    setOpen(p)
    const f = programFields(data, p)[0]
    if (f) showField(f)
  }

  return (
    <section className="block">
      <h2>Do the footprints overlap?</h2>
      <p className="answer">
        {o.pairs > 0 ? (
          <>
            Yes. <b>{o.roman_visits.toLocaleString()}</b> of {data.meta.roman.sky_visits.toLocaleString()} Roman visits overlap{' '}
            <b>{o.jwst_visits.toLocaleString()}</b> JWST visits ({o.pairs.toLocaleString()} visit pairs). The shared sky is{' '}
            <b>{o.moc_area_deg2.toFixed(3)} deg²</b> ({Math.round(o.moc_area_deg2 * 3600).toLocaleString()} arcmin²).
          </>
        ) : (
          <>No. No Roman visit footprint intersects a JWST visit footprint in this data set.</>
        )}
      </p>
      <p className="fine">
        {o.roman_programs.length} Roman programs and {o.jwst_programs.length} JWST programs share sky. Roman coverage{' '}
        {data.meta.roman.moc_area_deg2.toFixed(1)} deg². JWST coverage in this data set {data.meta.jwst.moc_area_deg2.toFixed(2)} deg². Areas
        come from HEALPix order {data.meta.moc_depth} maps.
      </p>
      {!data.loaded.overlaps && <p className="fine">Loading the overlap list…</p>}
      <h3>Largest shared regions</h3>
      <ul className="list">
        {data.overlaps.slice(0, 6).map((r) => (
          <li key={r.id}>
            <button className="row-btn" onClick={() => { select({ kind: 'overlap', item: r }); goto(r.ra, r.dec, 0.5) }}>
              <span className="row-title">
                {r.jwst_target} <span className="count">{r.area_arcmin2.toFixed(1)} arcmin²</span>
              </span>
              <span className="row-meta">
                JWST {r.jwst_program} ({r.jwst_instruments.join(', ')}) · Roman {r.roman_programs.join(', ')}, {r.roman_visits} visits
              </span>
            </button>
          </li>
        ))}
      </ul>
      <h3>By Roman program</h3>
      <ul className="list">
        {byRoman.map(({ p, title, gs, jwstVisits }) => (
          <li key={p}>
            <button className="row-btn" onClick={() => openProgram(p)} aria-expanded={open === p}>
              <span className="row-title">
                Roman {p} <span className="count">{jwstVisits} JWST visits</span>
              </span>
              <span className="row-meta">{title}</span>
            </button>
            {open === p && (
              <ul className="sublist">
                {fields.map((f, i) => (
                  <li key={`field-${i}`}>
                    <button className="row-btn small" onClick={() => showField(f)}>
                      <span className="row-title roman-field">
                        Sky field {i + 1} <span className="count">{f.visits.length} visits</span>
                      </span>
                      <span className="row-meta mono">
                        {fmtRaDec(f.ra, f.dec)} · {f.fov.toFixed(1)}° view
                      </span>
                    </button>
                  </li>
                ))}
                {gs.map((g) => {
                  const r = bestRegion(p, g.jwst_program)
                  return (
                    <li key={g.jwst_program}>
                      <button
                        className="row-btn small"
                        onClick={() => {
                          if (r) {
                            select({ kind: 'overlap', item: r })
                            goto(r.ra, r.dec, 0.5)
                          }
                        }}
                      >
                        <span className="row-title">JWST {g.jwst_program}</span>
                        <span className="row-meta">{g.jwst_targets.slice(0, 4).join(', ')}</span>
                        <span className="row-meta">
                          {g.jwst_visits} JWST × {g.roman_visits} Roman visits · JWST {g.jwst_dates[0].slice(0, 10)} to {g.jwst_dates[1].slice(0, 10)}
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </section>
  )
})

// ------------------------------------------------------------------ Layers

function LayerControls(p: {
  depthAvailable: boolean
  groupsAvailable: boolean
  layers: Layers
  setLayers: (l: Layers) => void
  survey: string
  setSurvey: (s: string) => void
  blend: boolean
  setBlend: (b: boolean) => void
  sky: boolean
  setSky: (b: boolean) => void
  projection: string
  setProjection: (s: string) => void
  fov: number
}) {
  const t = (k: keyof Layers) => p.setLayers({ ...p.layers, [k]: !p.layers[k] })
  // quick views: built-in sets, and the user's saved ones (this browser)
  const [saved, setSaved] = useState<{ name: string; set: Partial<Layers> }[]>(() => {
    try {
      return JSON.parse(localStorage.getItem(VIEWS_KEY) ?? '[]') as { name: string; set: Partial<Layers> }[]
    } catch {
      return []
    }
  })
  const [naming, setNaming] = useState<string | null>(null)
  const keepSaved = (v: { name: string; set: Partial<Layers> }[]) => {
    setSaved(v)
    localStorage.setItem(VIEWS_KEY, JSON.stringify(v))
  }
  const apply = (set: Partial<Layers>) => p.setLayers({ ...p.layers, ...set })
  const saveView = () => {
    const name = (naming ?? '').trim().slice(0, 40)
    if (!name) return
    const set = Object.fromEntries(OVERLAY_KEYS.map((k) => [k, p.layers[k]])) as Partial<Layers>
    keepSaved([...saved.filter((x) => x.name !== name), { name, set }])
    setNaming(null)
  }
  const rows: [keyof Layers, string, string, string?][] = [
    ['romanMoc', 'Roman coverage map', COLORS.roman],
    [
      'depth',
      'Revisit depth (visits per position)',
      DEPTH_COLORS.roman[3],
      p.depthAvailable
        ? 'In place of the Roman and JWST coverage fills. A click lists the visits at that position.'
        : 'Not in this data build: run skymap/build_footprints.py --depth-only.',
    ],
    ['jwstMoc', 'JWST coverage map', COLORS.jwst],
    ['overlapMoc', 'Overlap coverage map', COLORS.overlap],
    ['romanFoot', 'Roman visit footprints', COLORS.roman],
    ['jwstFoot', 'JWST visit footprints', COLORS.jwst],
    [
      'jwstGroup',
      'Group JWST visits by program (colour: year)',
      groupYearColor(2026),
      p.groupsAvailable
        ? 'One outline per program and area; the newest program draws on top. A click lists the visits of the program.'
        : 'Not in this data build: run skymap/build_footprints.py --groups-only.',
    ],
    ['jwstAllTime', p.layers.jwstGroup && p.groupsAvailable ? 'Include JWST visits before 2026-09-01' : `Include JWST visits before 2026-09-01 (outlines below ${DENSE_FOV}°)`, COLORS.jwst],
    ['overlapFoot', `Overlap regions (outlines below ${DENSE_FOV}°)`, COLORS.overlap],
    ['schedule', 'JWST schedule markers', COLORS.now],
    ['constellations', 'Constellation lines and names', 'rgb(175, 195, 240)'],
    ['renderable', `Roman skycells you can render (outlines below ${CELL_LINE_FOV}°)`, COLORS.render, 'A click inside a cell selects it. Alt-click (Option-click on a Mac) selects the visit outline under the pointer.'],
    ['objects', 'Catalogued objects below 3° (OpenNGC, bright stars)', COLORS.object],
    ['shared', 'Shared renders (all visitors and members)', COLORS.shared, 'An outline per finished render; a click shows its details and a button for the image. The list is in the Renders tab.'],
  ]
  return (
    <section className="block">
      <h2>Layers</h2>
      <div className="quick-views" role="group" aria-label="Quick views">
        {QUICK_VIEWS.map((v) => (
          <button key={v.id} className="chip" aria-pressed={sameOverlays(p.layers, v.set)} title={v.hint} onClick={() => apply(v.set)}>
            {v.label}
          </button>
        ))}
        {saved.map((v) => (
          <span key={v.name} className="chip-pair">
            <button className="chip" aria-pressed={sameOverlays(p.layers, v.set)} title="Your saved view" onClick={() => apply(v.set)}>
              {v.name}
            </button>
            <button className="chip-x" aria-label={`Delete the view ${v.name}`} title="Delete this view" onClick={() => keepSaved(saved.filter((x) => x.name !== v.name))}>
              ×
            </button>
          </span>
        ))}
        {naming == null ? (
          <button className="link-btn" onClick={() => setNaming('')}>
            Save this view
          </button>
        ) : (
          <form
            className="save-view"
            onSubmit={(e) => {
              e.preventDefault()
              saveView()
            }}
          >
            <input autoFocus value={naming} maxLength={40} placeholder="Name" aria-label="Name of the view" onChange={(e) => setNaming(e.target.value)} />
            <button className="link-btn" type="submit" disabled={!naming.trim()}>
              Save
            </button>
            <button className="link-btn" type="button" onClick={() => setNaming(null)}>
              Cancel
            </button>
          </form>
        )}
      </div>
      <div className="toggles">
        {rows.map(([k, label, c, hint]) => (
          <label key={k} className="toggle" htmlFor={`layer-${k}`} title={hint}>
            <input id={`layer-${k}`} type="checkbox" checked={p.layers[k]} onChange={() => t(k)} disabled={(k === 'depth' && !p.depthAvailable) || (k === 'jwstGroup' && !p.groupsAvailable)} />
            <span className="swatch" style={{ background: c }} />
            {label}
          </label>
        ))}
      </div>
      <div className="selects">
        <label htmlFor="survey">
          Detail image
          <select id="survey" value={p.survey} onChange={(e) => p.setSurvey(e.target.value)}>
            {SURVEYS.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <label htmlFor="projection">
          Projection
          <select id="projection" value={p.projection} onChange={(e) => p.setProjection(e.target.value)}>
            {PROJECTIONS.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
      </div>
      <label className="toggle" htmlFor="sky">
        <input id="sky" type="checkbox" checked={p.sky} onChange={() => p.setSky(!p.sky)} />
        Background sky images
      </label>
      <label className="toggle" htmlFor="blend">
        <input id="blend" type="checkbox" checked={p.blend} disabled={!p.sky} onChange={() => p.setBlend(!p.blend)} />
        Wide-field sky when zoomed out
      </label>
      <p className="fine">
        Field of view {p.fov.toFixed(p.fov < 1 ? 2 : 1)}°.{' '}
        {!p.sky
          ? 'No background sky: only Roman imagery, outlines and markers show.'
          : p.blend
          ? p.fov >= 40
            ? 'The sky is the Mellinger all-sky photo mosaic.'
            : p.fov <= 8
              ? 'The sky is the detail image.'
              : 'The sky blends from the Mellinger mosaic to the detail image.'
          : 'The sky is the detail image at all scales.'}
      </p>
    </section>
  )
}

// ------------------------------------------------------------------ Selection

/** Visits listed in the revisit depth card, per telescope, newest first. */
const DEPTH_LIST_MAX = 25

function DepthVisits({ roman, jwst, select }: { roman: RomanVisit[]; jwst: JwstVisit[]; select: (s: Selection) => void }) {
  const [all, setAll] = useState(false)
  const n = all ? Infinity : DEPTH_LIST_MAX
  const day = (t: string) => fmtUtc(t).slice(0, 10)
  const more = Math.max(0, roman.length - DEPTH_LIST_MAX) + Math.max(0, jwst.length - DEPTH_LIST_MAX)
  return (
    <div className="sel-imagery depth-visits">
      {roman.slice(0, n).map((v) => (
        <button key={v.id} className="row-btn small" onClick={() => select({ kind: 'roman', item: v })}>
          <span className="row-meta">
            <i className="dot" style={{ background: COLORS.roman }} />
            {day(v.t0)} · Roman {v.program} · {v.filters.join(', ')}
          </span>
        </button>
      ))}
      {jwst.slice(0, n).map((v) => (
        <button key={v.id} className="row-btn small" onClick={() => select({ kind: 'jwst', item: v })}>
          <span className="row-meta">
            <i className="dot" style={{ background: COLORS.jwst }} />
            {day(v.t0)} · JWST {v.program}:{v.observation}:{v.visit} · {v.instruments.join(', ')}
          </span>
        </button>
      ))}
      {!all && more > 0 && (
        <button className="link-btn" onClick={() => setAll(true)}>
          Show {more} more
        </button>
      )}
    </div>
  )
}

/** The visits of a JWST group, newest first: a click selects one visit (its own outline and card). */
function GroupVisits({ ids, data, select }: { ids: string[]; data: SkyData; select: (s: Selection) => void }) {
  // the visit file loads at its first use; the app draws again when it is in
  useEffect(() => void loadDeferred(data, 'jwst'), [data])
  const jwst = data.jwst
  const byId = useMemo(() => new Map(jwst.map((v) => [v.id, v])), [jwst])
  if (!data.loaded.jwst) return <p className="fine">Loading the visits…</p>
  const visits = ids.map((id) => byId.get(id)).filter((v): v is JwstVisit => !!v)
  return <DepthVisits roman={[]} jwst={visits} select={select} />
}

function SelectionCard({ sel, close, goto, now, data, select, renderCell, renderBox, filters, setFilterId, fetchData, canRender, sharedCtl, fitsMode }: { sel: Exclude<NonNullable<Selection>, { kind: 'target' | 'candidate' }>; close: () => void; goto: (ra: number | null, dec: number | null, f?: number) => void; now: number; data: SkyData; select: (s: Selection) => void; renderCell: (c: skybox.RenderableCell) => void; renderBox: (b: { ra: number; dec: number; w: number; h: number }) => void; filters: string[]; setFilterId: (id: string) => void; fetchData: boolean; canRender: boolean; sharedCtl: SharedCtl; fitsMode: fits.FitsMode | null }) {
  // the catalogued objects of a selected skycell
  const [cellObjects, setCellObjects] = useState<cat.CatObject[] | null>(null)
  const cellName = sel.kind === 'skycell' ? sel.item.skycell : null
  useEffect(() => {
    setCellObjects(null)
    if (!cellName) return
    const ac = new AbortController()
    cat.skycellObjects(cellName, 12, ac.signal).then(setCellObjects, () => {
      if (!ac.signal.aborted) setCellObjects([])
    })
    return () => ac.abort()
  }, [cellName])
  let title = ''
  let rows: [string, string][] = []
  let pos: [number | null, number | null] = [null, null]
  let fovGo = sel.kind === 'overlap' ? 0.4 : 1.2
  let link: string | null = null
  if (sel.kind === 'shared') {
    const s = sel.item
    title = `Shared render: ${gallery.sharedTitle(s)}`
    pos = [s.ra, s.dec]
    fovGo = sharedFov(s)
    rows = [
      ['Image', sharedPx(s)],
      ['Box', `${s.w.toFixed(2)}′ × ${s.h.toFixed(2)}′`],
      ['Made', fmtWhen(s.created * 1000)],
      ...(s.expires ? [['Kept until', fmtWhen(s.expires * 1000)] as [string, string]] : []),
      ['Center', fmtRaDec(s.ra, s.dec)],
    ]
  } else if (sel.kind === 'product') {
    const p = sel.item
    title = p.title
    pos = [p.ra, p.dec]
    fovGo = p.fov_deg
    link = `${productUrl(data.imagery.base, p)}/properties`
    rows = [
      ['Program', String(p.program)],
      ['Bands', p.rgb ? `${p.filters.join(', ')} (red, green, blue)` : p.filters.join(', ')],
      ['Kind', `${p.kind}${p.n_cells ? `, ${p.n_cells} skycells` : ''}${p.binning ? `, binning ${p.binning}` : ''}`],
      ['Display', p.profile_name ? `profile ${p.profile_name}` : p.balance ? `balance ${p.balance}` : 'not recorded'],
      ['Image', `${p.image_shape[1].toLocaleString()} × ${p.image_shape[0].toLocaleString()} px at ${p.image_pixel_arcsec.toFixed(3)}″/px`],
      ['HiPS', `orders ${p.hips_order_min} to ${p.hips_order} (${p.hips_pixel_arcsec.toFixed(3)}″/px), ${p.tiles.toLocaleString()} ${p.format} tiles`],
      ['Coverage', `${p.area_deg2.toFixed(3)} deg² (written tiles)`],
      ['Built', fmtUtc(p.built)],
      ['Center', fmtRaDec(p.ra, p.dec)],
    ]
  } else if (sel.kind === 'object') {
    const o = sel.item
    const n = cat.skycellCount(o)
    title = o.name
    pos = [o.ra, o.dec]
    fovGo = cat.objectFov(o)
    const info = Object.entries(o.info ?? {})
      .filter(([k]) => ['Hubble', 'Redshift', 'Const', 'SpType'].includes(k))
      .map(([k, v]) => `${k} ${v}`)
    rows = [
      ['Type', cat.typeText(o.type)],
      ...(o.aliases?.length ? [['Also', [...new Set(o.aliases)].slice(0, 4).join(', ')] as [string, string]] : []),
      ...(o.major_arcmin ? [['Size', `${o.major_arcmin.toFixed(1)}′ × ${(o.minor_arcmin ?? o.major_arcmin).toFixed(1)}′${o.pa_deg != null ? `, PA ${o.pa_deg}°` : ''}`] as [string, string]] : []),
      ...(o.mag != null ? [['Magnitude', `${o.mag}${o.mag_band ? ` (${o.mag_band})` : ''}`] as [string, string]] : []),
      ...(info.length ? [['Data', info.join(', ')] as [string, string]] : []),
      ['Roman skycells', o.skycells ? (n.all ? `${n.all} overlap the catalogue ellipse${n.inside ? `, ${n.inside} ${n.inside === 1 ? 'contains' : 'contain'} the centre` : ''}` : 'none known') : 'see the list after a search'],
      ['Center', fmtRaDec(o.ra, o.dec)],
      ['Catalogue', o.catalog],
    ]
  } else if (sel.kind === 'skycell') {
    const c = sel.item
    const where: Record<string, string> = canRender
      ? { local: 'on the pipeline server', registered: 'in MAST (download)', mast: 'in MAST (download)' }
      : { local: 'in MAST, also on the pipeline server', registered: 'in MAST', mast: 'in MAST' }
    title = `Roman skycell ${c.skycell}`
    pos = [c.ra, c.dec]
    fovGo = 0.12
    rows = [
      ['Program', String(c.program)],
      ...Object.keys(c.filters)
        .sort()
        .map((f): [string, string] => [f, `${where[c.filters[f]] ?? c.filters[f]}${c.exptime?.[f] ? `, ${Math.round(c.exptime[f])} s` : ''}`]),
      // from the cell's filter list; no render row where this page cannot render (public mode)
      ...(canRender
        ? [
            [
              'Render',
              skybox.cellHasLocal(c, filters)
                ? `ready with ${filters.join(', ')}`
                : skybox.cellHas(c, filters)
                  ? `${filters.join(', ')} after a download${fetchData ? '' : ': turn on MAST download'}`
                  : `not with ${filters.join(', ')}; works with ${skybox.choiceFits([c]).map(skybox.choiceName).join(', ')}`,
            ] as [string, string],
          ]
        : []),
      [
        'Objects',
        cellObjects == null
          ? 'loading…'
          : cellObjects.length
            ? cellObjects.map((o) => `${o.name} (${cat.typeText(o.type)}${o.inside === false ? ', edge' : ''})`).join(', ')
            : 'no catalogued object',
      ],
      ['Center', fmtRaDec(c.ra, c.dec)],
    ]
  } else if (sel.kind === 'roman') {
    const v = sel.item
    title = `Roman visit ${v.id}`
    pos = [v.ra, v.dec]
    rows = [
      ['Program', `${v.program}: ${v.title}`],
      ['Elements', v.filters.join(', ')],
      ['Exposure types', v.types.join(', ')],
      ['Time', `${fmtUtc(v.t0)} to ${fmtUtc(v.t1)}`],
      ['Exposures', `${v.n_exp} (${v.n_det} detector images)`],
      ['Area', `${v.area_deg2.toFixed(3)} deg²`],
      ['Center', fmtRaDec(v.ra, v.dec)],
    ]
  } else if (sel.kind === 'jwst') {
    const v = sel.item
    title = `JWST visit ${v.program}:${v.observation}:${v.visit}`
    pos = [v.ra, v.dec]
    rows = [
      ['Target', v.target],
      ['Instruments', v.instruments.join(', ')],
      ['Elements', v.filters.join(', ') || 'none listed'],
      ['Time', `${fmtUtc(v.t0)} to ${fmtUtc(v.t1)}`],
      ['Exposures', String(v.n_exp)],
      ['Center', fmtRaDec(v.ra, v.dec)],
    ]
  } else if (sel.kind === 'jwstGroup') {
    const g = sel.item
    title = `JWST program ${g.program}`
    pos = [g.ra, g.dec]
    rows = [
      ['Title', g.title],
      ['Visits', `${g.n} in this area${g.rings.length > 1 ? ` (${g.rings.length} outlines)` : ''}`],
      ['Time', `${fmtUtc(g.t0)} to ${fmtUtc(g.t1)}`],
      ['Instruments', g.instruments.join(', ')],
      ['Targets', g.targets.join(', ') + (g.n > g.targets.length ? ', …' : '')],
      ['Center', fmtRaDec(g.ra, g.dec)],
    ]
  } else if (sel.kind === 'overlap') {
    const o = sel.item
    title = `Shared region: ${o.jwst_target}`
    pos = [o.ra, o.dec]
    rows = [
      ['JWST', `${o.jwst} (program ${o.jwst_program}, ${o.jwst_instruments.join(', ')}, ${fmtUtc(o.jwst_t0)})`],
      ['Roman', `programs ${o.roman_programs.join(', ')}; ${o.roman_visits} visits, ${fmtUtc(o.roman_t0)} to ${fmtUtc(o.roman_t1)}`],
      ['Roman elements', o.roman_filters.join(', ')],
      ['Newest Roman visit', o.roman_example],
      ['Area', `${o.area_arcmin2.toFixed(2)} arcmin²`],
      ['Center', fmtRaDec(o.ra, o.dec)],
    ]
  } else if (sel.kind === 'depth') {
    const { ra, dec, roman, jwst } = sel.item
    const span = (vs: { t0: string }[]) => (vs.length ? `${vs.length} ${vs.length === 1 ? 'visit' : 'visits'}, ${fmtUtc(vs[vs.length - 1].t0)} to ${fmtUtc(vs[0].t0)}` : 'none')
    title = 'Visits at this position'
    pos = [ra, dec]
    fovGo = 0.5
    rows = [
      ['Roman', span(roman)],
      ['JWST', span(jwst)],
      ['Position', fmtRaDec(ra, dec)],
    ]
  } else {
    const v = sel.item
    title = `JWST schedule ${v.visit_id}`
    pos = [v.ra, v.dec]
    rows = [
      ['Target', `${v.target} (${v.category})`],
      ['Instrument', v.instrument],
      ['Parallels', v.parallels.join('; ') || 'none'],
      ['Start', `${fmtUtc(v.start)} (${fmtAge(v.start, now)})`],
      ['Duration', fmtDuration(v.duration_s * 1000)],
      ['Position', `${fmtRaDec(v.ra, v.dec)} (source: ${v.coord_source || 'none'})`],
    ]
  }
  if ((sel.kind === 'roman' || sel.kind === 'jwst' || sel.kind === 'overlap') && sel.count && sel.count > 1) {
    rows.push(['Same outline', `${sel.count} ${sel.kind === 'overlap' ? 'regions' : 'visits'} share this outline; the newest shows here`])
  }
  const covering = sel.kind !== 'product' && pos[0] != null && pos[1] != null ? data.imagery.products.filter((p) => productContains(p, pos[0]!, pos[1]!)) : []
  return (
    <div className="selection" role="dialog" aria-label={title}>
      <div className="sel-head">
        <h3>{title}</h3>
        <button className="icon-btn" onClick={close} aria-label="Close">
          ×
        </button>
      </div>
      <dl>
        {rows.map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd>{v}</dd>
          </div>
        ))}
      </dl>
      {sel.kind === 'depth' && <DepthVisits roman={sel.item.roman} jwst={sel.item.jwst} select={select} />}
      {sel.kind === 'jwstGroup' && <GroupVisits ids={sel.item.visits} data={data} select={select} />}
      {sel.kind === 'shared' && sharedCtl.err?.key === sel.item.key && <p className="warn">{sharedCtl.err.msg}</p>}
      {sel.kind === 'shared' && fitsMode && <p className="fine">FITS: science values in MJy/sr, without the display stretch of the PNG.</p>}
      {covering.length > 0 && (
        <div className="sel-imagery">
          <span className="fine">Pipeline imagery at this position:</span>
          {covering.map((p) => (
            <button key={p.id} className="row-btn small" onClick={() => { select({ kind: 'product', item: p }); goto(p.ra, p.dec, p.fov_deg) }}>
              <span className="row-title">{p.title}</span>
            </button>
          ))}
        </div>
      )}
      <div className="sel-actions">
        {pos[0] != null && (
          <button className="action" onClick={() => goto(pos[0], pos[1], fovGo)}>
            Go to position
          </button>
        )}
        {canRender && sel.kind === 'object' && sel.item.skycells?.length !== 0 && (
          <button
            className="action"
            onClick={() => {
              // the catalogue extent with some sky around it; at least 2', at most the render limit
              const side = Math.min(skybox.MAX_BOX_ARCMIN, Math.max(2, (sel.item.major_arcmin ?? 1) * 1.6))
              renderBox({ ra: sel.item.ra, dec: sel.item.dec, w: side, h: side })
            }}
          >
            Render this object
          </button>
        )}
        {canRender && sel.kind === 'skycell' && skybox.cellHas(sel.item, filters) && (
          <button className="action" onClick={() => renderCell(sel.item)}>
            Render this skycell
          </button>
        )}
        {canRender &&
          sel.kind === 'skycell' &&
          !skybox.cellHas(sel.item, filters) &&
          skybox
            .choiceFits([sel.item])
            // on the C240 first, then the deepest exposure
            .sort((a, b) => b.local - a.local || (sel.item.exptime?.[b.filters[0]] ?? 0) - (sel.item.exptime?.[a.filters[0]] ?? 0))
            .slice(0, 3)
            .map((x) => (
            <button key={x.id} className="action" onClick={() => setFilterId(x.id)}>
              Use {skybox.choiceName(x)}
            </button>
          ))}
        {sel.kind === 'shared' && (
          <>
            <button className="action" onClick={() => sharedCtl.toggle(sel.item)} disabled={sharedCtl.busy === sel.item.key} aria-pressed={!!sharedCtl.on[sel.item.key]}>
              {sharedCtl.busy === sel.item.key ? 'Loading…' : sharedCtl.on[sel.item.key] ? 'Hide image' : 'Show image'}
            </button>
            <a className="action" href={gallery.sharedUrl(sel.item.png)} target="_blank" rel="noreferrer">
              PNG
            </a>
            <FitsButton k={sel.item.key} mode={fitsMode} card />
            <AnalyzeButton k={sel.item.key} mode={fitsMode} card />
          </>
        )}
        {link && (
          <a className="action" href={link} target="_blank" rel="noreferrer">
            HiPS properties
          </a>
        )}
      </div>
      {sel.kind === 'shared' && <AnalysisPanel k={sel.item.key} mode={fitsMode} />}
    </div>
  )
}

// ------------------------------------------------------------------ Legend and sources

const DEPTH_BAND_TEXT = ['1 visit', '2-5', '6-20', '21-100', 'more than 100']

function Legend({ depth, groups, targetGroups, candidates }: { depth: boolean; groups: boolean; targetGroups: targets.Group[]; candidates: boolean }) {
  const items: [string, string][] = [
    [COLORS.roman, 'Roman'],
    [COLORS.jwst, 'JWST'],
    [COLORS.overlap, 'Overlap'],
    [COLORS.now, 'JWST now'],
    [COLORS.next, 'JWST next'],
    [COLORS.imagery, 'Pipeline imagery'],
    [COLORS.render, 'Skybox render'],
    [COLORS.shared, 'Shared render'],
  ]
  return (
    <div className="legend">
      {items.map(([c, l]) => (
        <span key={l}>
          <i style={{ background: c }} />
          {l}
        </span>
      ))}
      {depth && (
        <>
          <span className="legend-head">Visits (Roman, JWST)</span>
          {DEPTH_BAND_TEXT.map((l, i) => (
            <span key={l}>
              <i style={{ background: DEPTH_COLORS.roman[i] }} />
              <i style={{ background: DEPTH_COLORS.jwst[i] }} />
              {l}
            </span>
          ))}
        </>
      )}
      {targetGroups.length > 0 && (
        <>
          <span className="legend-head">Targets (closed: dashed)</span>
          {targetGroups.map((g) => (
            <span key={g}>
              <i style={{ background: targets.GROUP_COLOR[g] }} />
              {targets.GROUP_TEXT[g]}
            </span>
          ))}
        </>
      )}
      {candidates && (
        <span>
          <i style={{ background: cands.COLOR }} />
          Candidates (not reviewed)
        </span>
      )}
      {groups && (
        <>
          <span className="legend-head">JWST programs, newest visit</span>
          {GROUP_YEARS.map((y, i) => (
            <span key={y}>
              <i style={{ background: groupYearColor(y) }} />
              {i === GROUP_YEARS.length - 1 ? `${y} and later` : i === 0 ? `${y} and earlier` : y}
            </span>
          ))}
        </>
      )}
    </div>
  )
}

/**
 * Credits of the CDS sky surveys, from each survey's HiPS properties file (obs_copyright, obs_copyright_url,
 * bib_reference_url, obs_ack; read 2026-12-10). The site caches and serves these tiles, so it shows them all.
 */
const SURVEY_CREDITS: { name: string; copyright: string; terms: string; ref: string; ack?: string }[] = [
  {
    name: 'Mellinger color (wide fields)',
    copyright: 'Copyright 2000-2017 Axel Mellinger. All rights reserved. HiPS by CDS',
    terms: 'http://www.milkywaysky.com/',
    ref: 'https://adsabs.harvard.edu/abs/2009PASP..121.1180M/abstract',
  },
  {
    name: 'DSS2 color',
    copyright: 'Digitized Sky Survey - STScI/NASA, colored and HEALPixed by CDS',
    terms: 'http://archive.stsci.edu/dss/copyright.html',
    ref: 'https://adsabs.harvard.edu/abs/1996ASPC..101...88L/abstract',
    ack:
      'The Digitized Sky Surveys were produced at the Space Telescope Science Institute under U.S. Government grant NAG W-2166. The images of these surveys are based on photographic data obtained using the Oschin Schmidt Telescope on Palomar Mountain and the UK Schmidt Telescope. The plates were processed into the present compressed digital form with the permission of these institutions. The National Geographic Society - Palomar Observatory Sky Atlas (POSS-I) was made by the California Institute of Technology with grants from the National Geographic Society. The Second Palomar Observatory Sky Survey (POSS-II) was made by the California Institute of Technology with funds from the National Science Foundation, the National Geographic Society, the Sloan Foundation, the Samuel Oschin Foundation, and the Eastman Kodak Corporation. The Oschin Schmidt Telescope is operated by the California Institute of Technology and Palomar Observatory. The UK Schmidt Telescope was operated by the Royal Observatory Edinburgh, with funding from the UK Science and Engineering Research Council (later the UK Particle Physics and Astronomy Research Council), until 1988 June, and thereafter by the Anglo-Australian Observatory. The blue plates of the southern Sky Atlas and its Equatorial Extension (together known as the SERC-J), as well as the Equatorial Red (ER), and the Second Epoch [red] Survey (SES) were all taken with the UK Schmidt. Supplemental funding for sky-survey work at the ST ScI is provided by the European Southern Observatory.',
  },
  {
    name: '2MASS color',
    copyright: 'University of Massachusetts and IPAC/Caltech. HiPS by CDS',
    terms: 'http://www.ipac.caltech.edu/2mass/',
    ref: 'https://ui.adsabs.harvard.edu/abs/2006AJ....131.1163S/abstract',
  },
  {
    name: 'Pan-STARRS DR1 color',
    copyright: 'PS1 Science Consortium; image data from MAST at STScI. HiPS by CDS',
    terms: 'http://panstarrs.stsci.edu/',
    ref: 'https://ui.adsabs.harvard.edu/abs/2016arXiv161205560C',
    ack: 'Images data retrieved from the Mikulski Archive for Space Telescopes (MAST) at STScI. Thanks to Clara Brasseur for her help.',
  },
  {
    name: 'AllWISE color',
    copyright: 'IPAC/NASA, HEALPixed by CDS',
    terms: 'http://wise2.ipac.caltech.edu/docs/release/allsky/',
    ref: 'http://adsabs.harvard.edu/abs/2010AJ....140.1868W',
    ack:
      'This Progressive Survey distribution makes use of data products from the Wide-field Infrared Survey Explorer, which is a joint project of the University of California, Los Angeles, and the Jet Propulsion Laboratory/California Institute of Technology, and NEOWISE, which is a project of the Jet Propulsion Laboratory/California Institute of Technology. WISE and NEOWISE are funded by the National Aeronautics and Space Administration.',
  },
]

/** Roman WFI filters: the name is the centre wavelength in hundredths of a micrometre (F146 is a wide band). */
const ROMAN_FILTERS: [string, string][] = [
  ['F062', '0.62 µm (red visible light)'],
  ['F087', '0.87 µm'],
  ['F106', '1.06 µm'],
  ['F129', '1.29 µm'],
  ['F146', 'wide band, about 0.93 to 2.0 µm'],
  ['F158', '1.58 µm'],
  ['F184', '1.84 µm'],
  ['F213', '2.13 µm (the longest)'],
]

/** The Help tab: topics that open one at a time; both tours start here. */
const Help = memo(function Help(p: {
  startTour: () => void
  startRenderTour: () => void
  renderMode: 'local' | 'member' | 'public' | null
  presets: skybox.ProfilePreset[]
}) {
  const mode = p.renderMode
  const canRender = mode != null
  return (
    <section className="block help">
      <h2>Help</h2>
      <span className="sel-actions">
        <button className="action" onClick={p.startTour}>
          Start the tour
        </button>
        {canRender && (
          <button className="action" onClick={p.startRenderTour}>
            Rendering tour
          </button>
        )}
      </span>
      <details>
        <summary>What the map shows</summary>
        <p>
          Where the Roman Space Telescope and the James Webb Space Telescope have observed. Orange is Roman, blue is JWST, and pink is sky that both
          have observed. At wide views the colours are coverage maps; zoomed in, each visit or program has its own outline.
        </p>
      </details>
      <details>
        <summary>Move and zoom</summary>
        <p>
          Drag to move the sky; scroll or pinch to zoom. The buttons at the top right go to JWST&apos;s pointing now, Roman&apos;s latest visit, the
          Roman imagery of the pipeline, or the whole sky. The address bar keeps the view, so a copied link opens the same place.
        </p>
      </details>
      <details>
        <summary>Find an object</summary>
        <p>
          Type a name in Find: NGC and IC numbers, Messier numbers, common names (Fornax A), globular clusters (47 Tuc) and bright stars (HR 1713). The
          card gives the type, the size, and the Roman skycells that cover the object.
        </p>
      </details>
      <details>
        <summary>Click for details</summary>
        <p>
          Click an outline or a coloured area: the card shows the Roman visit, the JWST program and its visits, the shared region, or the Roman skycell.
          With revisit depth on, a click lists all visits at that place.
        </p>
      </details>
      <details>
        <summary>Data in a skycell</summary>
        <p>
          A skycell is one square of the Roman L3 grid, 4.6′ on a side (5,000 × 5,000 pixels of 0.055″). Below 15° the map shows the skycells with
          data as green squares (solid: all chosen filters on the pipeline server; dashed: some only in MAST). Click a square: the card lists each
          filter, where its data are and the exposure time, the catalogued objects in it, and the filter choices that can render it.
        </p>
        <p>
          &quot;On the pipeline server&quot;: the data are here, and a render takes seconds.{' '}
          {mode === 'public' ? '"In MAST": the data exist, but public renders cannot use them (members can).' : '"In MAST (download)": a render first downloads them, which takes longer.'}
        </p>
      </details>
      <details>
        <summary>Layers and colours</summary>
        <p>
          The Layers tab turns outlines, coverage maps, the JWST schedule, constellations and catalogued objects on or off. Revisit depth colours each
          place by its number of visits. JWST programs have the colour of the year of their newest visit (dim: older, bright: newer).
        </p>
      </details>
      <details>
        <summary>Render a view: step by step</summary>
        {!canRender ? (
          <p>Rendering is not open now. Members can sign in to render views.</p>
        ) : (
          <ol>
            <li>Choose the filters and the profile in the bar at the bottom{mode === 'public' ? '' : ', and if missing data may be downloaded from MAST'}.</li>
            <li>Zoom in below 1°. The image covers the view: at most 60′ a side, one image pixel per screen pixel, never finer than 0.055″, at most 8,192 pixels a side.</li>
            <li>
              Click Render view.{mode === 'public' ? ' The button is off where the pipeline server has no data for the view.' : ''} A row in the Renders
              tab shows the stage: waiting in the queue, selecting skycells,{mode === 'public' ? '' : ' downloading from MAST,'} binning, and the GPU stretch.
            </li>
            <li>When it is done, the image shows on the map. The checkbox shows or hides it; Go to moves the map to it; PNG and JSON download it.</li>
            {mode !== 'local' && <li>Each finished render on this site is shared with all visitors (the shared renders).</li>}
          </ol>
        )}
        {canRender && (
          <p>
            The server renders on a fixed grid, so the image can be a little larger than the view, and nearby renders reuse one image. The JSON has the
            sky position of each pixel (WCS), the filters, the profile and where the data came from. A skycell or object card can render that skycell or
            object directly.{mode === 'local' ? ' Select region splits a box into one render per skycell (a batch).' : ''}
          </p>
        )}
      </details>
      <details>
        <summary>Filters</summary>
        <p>
          Roman&apos;s Wide Field Instrument has these imaging filters; the name gives the centre wavelength. The colour set F213, F158, F062 makes red,
          green and blue from the longest to the shortest wavelength. One filter makes a gray image.
        </p>
        <dl className="help-list">
          {ROMAN_FILTERS.map(([f, t]) => (
            <div key={f}>
              <dt>{f}</dt>
              <dd>{t}</dd>
            </div>
          ))}
        </dl>
      </details>
      <details>
        <summary>Colour profiles</summary>
        <p>A profile sets the colour and the stretch of an image. It does not change the data, and it is part of the image&apos;s JSON.</p>
        <dl className="help-list">
          {(p.presets.length ? p.presets : [{ name: 'core', mode: 'rgb', doc: 'High dynamic range for bright cores, dust lanes, bars, nuclei.' }]).map((x) => (
            <div key={x.name}>
              <dt>{x.name}</dt>
              <dd>
                {x.doc ?? ''}
                {x.mode === 'gray' ? ' (gray image)' : x.mode === 'chi' ? ' (gray detection image)' : ''}
              </dd>
            </div>
          ))}
        </dl>
      </details>
      {mode === 'public' && (
        <details>
          <summary>Public renders: limits</summary>
          <p>
            Public renders use only the Roman data that are on the pipeline server, Roman data only, and run when the server has free time: members go
            first. Each address can start 5 renders per hour; the site allows 1,000 per day and 20 waiting at a time; a render may take at most 5 minutes.
            Images stay for 30 days. When the queue is full, the bar says so.
          </p>
        </details>
      )}
      <details>
        <summary>Shared renders</summary>
        <p>
          The finished renders of all visitors and members are shared: each has a violet outline on the map (layer &quot;Shared renders&quot;), and the
          Renders tab lists them, newest first. A click on an outline or a row shows the details; Show image puts the image on the map, and PNG and
          JSON download it. The list has no names or accounts. Public renders stay for 30 days; then they leave the list.{mode === 'local' ? ' Renders made here directly on the pipeline server are not shared.' : ''}
        </p>
      </details>
      <details>
        <summary>FITS files (science values)</summary>
        <p>
          The PNG of a render has a display stretch. For measurements, the FITS button of a finished render makes a FITS file on the same pixel grid
          and WCS: float32 values in MJy/sr, one image extension per filter (EXTNAME is the filter), no stretch, NaN where there is no data. Row 0 is
          south (FITS order); the PNG is flipped. The header RENDKEY gives the render key.
          {mode === 'local'
            ? ' The file stays on the pipeline server; a second request gives it at once.'
            : ' Signed-in members get it as a cloud job, which counts toward the daily jobs; its download link works for 15 minutes, then the button gets a new link. Visitors who are not signed in cannot make FITS files.'}
        </p>
      </details>
      <details>
        <summary>Analysis of a render</summary>
        <p>
          Analyze measures the science values (the FITS) of a finished render: the background and its range, the pixel noise, the noise of empty
          apertures of several sizes (it includes the correlated noise of the resampled pixels), the 5σ depth for a point source and the 1σ
          surface-brightness limit, and a list of the sources. With more than one filter it also gives the colours of the sources. The values have
          their units and methods; the analysis does not classify objects.
        </p>
        <p>
          Show SB map puts a surface-brightness map on the map, on the pixels of the render: white at 21 and black at 28.5 mag/arcsec², with
          contours at 24, 25, 26 and 27 mag/arcsec². The files (source list, segmentation map, all values as JSON) download from the result.
          {mode === 'local'
            ? ' The result stays on the pipeline server; the same request gives it again at once.'
            : ' Analysis is for signed-in members: each analysis is a cloud job that counts toward the daily jobs, one at a time. The result of an analysis of a shared render is private to the member.'}
        </p>
        <p>
          Regions: under the result, add boxes (Draw a box on the map, Add a box, or JSON), at most 20. Each region gets its mean over the sky median of the
          render, ± the statistical error from the empty apertures, the background systematic as a separate number, S/N and the surface brightness. A
          control region gives the difference of the two. Compact sources inside a region are masked unless you turn the mask off. The regions of each
          render stay in this browser; the same regions give the stored result at once.
        </p>
      </details>
      <details>
        <summary>Targets</summary>
        <p>
          A target is a sky position or a small area that a member marked for a closer look. It has a class (the SIMBAD object types), up to three
          features (for example a tidal tail or a lens arc), a confidence, a status, notes, links to renders and analyses, archive checks, and a
          timeline of every change. A target is not peer reviewed, and its designation is internal, not an IAU name.
        </p>
        <p>
          In the Targets tab, Mark target and then click on the map for a point, or drag a box for an area. In an analysis result, Attach to target links
          the render and the analysis (or one of its regions) to a target in the render, or makes a new target from a region. Only the member who made a
          target changes its class and status; all members can add notes, links and checks. Targets are open data under the CC BY 4.0 licence: before the
          first change, a member accepts the licence once and then shows as an automatic contributor id, never by name or e-mail address.
        </p>
        <p>
          Signed-out visitors see all targets, read only, from a copy that the site publishes every 5 minutes: a change shows within about 6 minutes.
          The list has CSV and VOTable downloads with the licence and attribution lines.
        </p>
        <p>
          Candidates (the second view of the Targets tab) is an automatic ranking of unusual objects in the Roman images: not reviewed, and not a
          classification. Each release is made once from one run and does not change; a new run gives a new release, and the old ones stay readable. A
          candidate shows its two images, its marks (for example a blend or a nearby star) and catalogue labels with their source. Members can make a
          target from a candidate; the target records the release as its source.
        </p>
      </details>
      <details>
        <summary>Members and cloud jobs</summary>
        <p>
          Members sign in (password and an authenticator app; membership is by invitation). Their renders are cloud jobs: they go before public
          renders, can download data that are only in MAST, and show their progress in the row. The Renders tab lists the member&apos;s cloud jobs with
          their state; a finished image can go on the map again (Show on map), and a waiting or running job can be cancelled. The tier and its limits
          (jobs per day, jobs at a time, MAST download size) show at the top of the list.
        </p>
      </details>
      <details>
        <summary>Data and credits</summary>
        <p>The Layers tab lists the data sources, their limits and the credits of the sky surveys.</p>
      </details>
    </section>
  )
})

const Sources = memo(function Sources({ data }: { data: SkyData }) {
  return (
    <section className="block sources">
      <h2>Data sources and limits</h2>
      <ul>
        <li>
          Roman: MAST Roman mission search, {data.meta.roman.detector_rows.toLocaleString()} detector images, {data.meta.roman.programs} programs. Only sky
          exposures (WFI_IMAGE, WFI_SPECTRAL) make footprints. MAST adds L1 data within about 24 hours.
        </li>
        <li>
          JWST footprints: MAST JWST mission search. All visits since 2026-09-01, plus all-time visits within 30 arcmin of each Roman field.
        </li>
        <li>
          JWST schedule: STScI weekly observing schedule files. Coordinates come from the public APT files and, for moving targets, JPL Horizons
          (observer JWST). The schedule is a plan, not telemetry.
        </li>
        <li>
          Sky images: HiPS surveys of CDS (CNRS/Unistra, Strasbourg), shown with Aladin Lite v3. Wide fields use the Mellinger color mosaic; zoomed-in
          fields use the detail image you select. This site caches the tiles (CloudFront) and serves them from its own address.
          <ul className="credits">
            {SURVEY_CREDITS.map((c) => (
              <li key={c.name}>
                {c.name}: {c.copyright}.{' '}
                <a href={c.terms} target="_blank" rel="noreferrer">
                  Terms
                </a>
                {' · '}
                <a href={c.ref} target="_blank" rel="noreferrer">
                  Reference
                </a>
                {c.ack && (
                  <details>
                    <summary>Acknowledgement</summary>
                    {c.ack}
                  </details>
                )}
              </li>
            ))}
          </ul>
        </li>
        <li>
          Pipeline imagery: HiPS tile sets that src/roman_pipeline/hips.py makes from the local mosaics (STScI L3 coadds, stretched on the
          GPUs). {data.imagery.products.length} products in the index.
        </li>
        <li>
          Catalogued objects: OpenNGC (M. Verga, CC-BY-SA 4.0), the Yale Bright Star Catalogue (5th ed.) and the Harris (2010) globular cluster
          catalogue, matched to the Roman skycells by the pipeline. The extent is the catalogue ellipse, not the real outline.
        </li>
        <li>Constellation lines and names: d3-celestial data (O. Frohn, BSD-3-Clause).</li>
      </ul>
    </section>
  )
})
