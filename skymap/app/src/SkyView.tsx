import A from 'aladin-lite'
import { useEffect, useRef, useState, type MutableRefObject, type PointerEvent as RPointerEvent } from 'react'
import { loadDeferred, loadRomanRings, onDeferred, romanHull as romanHullRing, romanRings, type DeferredPart } from './data'
import { buildOutlines, needRefresh, selectOutlines, sepDeg, type CoverState, type Outline } from './footprints'
import { DEPTH_COLORS, groupYearColor } from './depth'
import { packRings, ringContains } from './healpix'
import { ellipseRing, objectsNear, typeText, type CatObject } from './objects'
import { aladinWcs, boxCorners, fileUrl, type DataField, type RenderableCell, type RenderJob, type SkyboxWcs } from './skybox'
import type { Box, Region } from './batch'
import type { SharedRender } from './gallery'
import type { Region as AnalysisRegion } from './regions'
import { COLOR as CAND_COLOR } from './candidates'
import { GROUP_COLOR, GROUP_SHAPE, type Group, type Pos } from './targets'
import type { Layers, Ring, RomanProduct, Selection, SkyData, ScheduleVisit } from './types'

export const COLORS = {
  roman: '#ffb347',
  jwst: '#4fc8ff',
  overlap: '#ff4fa3',
  now: '#ffffff',
  next: '#9be7ff',
  past: '#5d7591',
  imagery: '#ffe9a8',
  render: '#7dffb0',
  /** The shared renders of all visitors (catalogue). */
  shared: '#d9b8ff',
  /** Regions of a render analysis (cyan, as in the SB figure). */
  region: '#3ee6e6',
  object: '#d7dcea',
}

/**
 * Below this field of view (degrees), when a shown pipeline image is in the view, the coverage
 * fills (MOCs) hide so they do not tint the image. Visit outlines always stay.
 */
export const CLEAN_FOV = 3

/**
 * A product's HiPS layer is active only when the product is in or near the view and the field of view is below
 * this value (degrees). Above it, the outline and the marker show the product. Without this rule Aladin requests
 * tiles of every shown product at every scale, and the tiles outside the coverage return 404.
 */
const IMAGERY_MAX_FOV = 30

/** Catalogued objects in the view load and show at and below this field of view (degrees). */
const OBJ_MAX_FOV = 3

/** Dynamic Roman tiles show below this field of view (degrees); their coarsest order is 4 (3.7 deg tiles). */
const DYN_MAX_FOV = 10

/** Skycell render states show at and below this field of view (degrees); above it, one marker per field. */
const CELL_MAX_FOV = 15

/**
 * Dense outline layers (the overlap regions, the JWST visits before 2026-09-01) draw their outlines only at and
 * below this field of view (degrees). Above it, their coverage maps (WebGL) show them. Aladin draws outlines on a
 * 2D canvas, at about 10 ms per 1,000 outlines on screen (measured 2026-12-09, LMC at 10 deg: 4,666 outlines,
 * 47 ms per frame; one batched path was not faster). With 5 deg the LMC still drew 4,560 outlines at 39-49 ms;
 * with 3 deg, 3-6 ms above it and 15 ms at 2.5 deg. A click still finds the item from the app data.
 */
export const DENSE_FOV = 3

/**
 * Skycell outlines show at and below this field of view (degrees); from there to CELL_MAX_FOV, one state map per
 * render state. Not DENSE_FOV: below CLEAN_FOV the outlines hide over the live tiles (on by default), so with
 * 3 deg they would not show at all.
 */
export const CELL_LINE_FOV = 5

/**
 * HEALPix order of the skycell state maps: 1.7' pixels, about 9 px at 5 deg on 1600 px. Order 12 took 3.3 times
 * longer to build (1.4 s in Node for the 53,158 skycells) and gave Aladin 4 times more pixels to read.
 */
const CELL_MOC_ORDER = 11

/** Smallest field of view (degrees): 10 arcsec, about 6 screen pixels per 0.055 arcsec coadd pixel on 1200 px. */
const MIN_FOV = 10 / 3600

export { sepDeg } from './footprints'

/** Aladin image-layer name of one pipeline product. */
const layerName = (p: RomanProduct) => `roman:${p.id}`

/** Product directory URL. The index gives a path relative to the HiPS root. */
export function productUrl(base: string, p: RomanProduct): string {
  const u = new URL(p.path.replace(/\/?$/, ''), new URL(base, window.location.href))
  return u.toString()
}

/** Field of view (degrees) above which the detailed polygons hide; the WebGL MOC layers stay. */
const POLY_MAX_FOV = 25

/** Wide-field base sky. Mellinger: an all-sky optical photo mosaic, about 26 arcsec per pixel. */
export const WIDE_SURVEY = 'P/Mellinger/color'

/**
 * Direct HiPS URLs of the surveys (from the CDS MocServer records, 2026-12-09). With a bare ID such as
 * 'P/DSS2/color', Aladin first asks a MocServer mirror for the URL; one of its two mirrors
 * (alaskybis.cds.unistra.fr) does not answer from this network, and then the survey does not load
 * ("does not refer to a found CDS ID", NetworkError). A direct URL needs no lookup.
 */
/**
 * Where the CDS tiles come from: by default ./hips-cds/ on the app's own server. On the public site CloudFront
 * caches alasky.cds.unistra.fr there (each tile from Strasbourg took about 760 ms, a cached one about 80 ms, and
 * the visitor's browser does not contact a third party); the dev and preview servers proxy the same path.
 * VITE_CDS_HIPS_URL (build time) sets another base, for example https://alasky.cds.unistra.fr for a server
 * without that path. An absolute URL: Aladin takes a string without a scheme as a survey ID.
 */
const CDS_HIPS = ((import.meta.env.VITE_CDS_HIPS_URL as string | undefined) ?? new URL(`${import.meta.env.BASE_URL}hips-cds`, window.location.href).toString()).replace(/\/$/, '')
const SURVEY_HIPS: Record<string, { url: string; name: string; maxOrder: number; cooFrame: 'ICRS' | 'galactic' }> = {
  'P/Mellinger/color': { url: `${CDS_HIPS}/MellingerRGB`, name: 'Mellinger color', maxOrder: 4, cooFrame: 'galactic' },
  'P/DSS2/color': { url: `${CDS_HIPS}/DSS/DSSColor`, name: 'DSS2 color', maxOrder: 9, cooFrame: 'ICRS' },
  'P/2MASS/color': { url: `${CDS_HIPS}/2MASS/Color`, name: '2MASS color', maxOrder: 9, cooFrame: 'ICRS' },
  'P/PanSTARRS/DR1/color-z-zg-g': { url: `${CDS_HIPS}/Pan-STARRS/DR1/color-z-zg-g`, name: 'Pan-STARRS DR1 color', maxOrder: 11, cooFrame: 'ICRS' },
  'P/allWISE/color': { url: `${CDS_HIPS}/AllWISE/RGB-W4-W2-W1`, name: 'AllWISE color', maxOrder: 8, cooFrame: 'ICRS' },
}

/** An Aladin image layer for a survey ID; unknown IDs fall back to Aladin's own lookup. */
function surveyLayer(id: string): Any {
  const s = SURVEY_HIPS[id]
  return s ? A.HiPS(s.url, { name: s.name, imgFormat: 'jpeg', maxOrder: s.maxOrder, cooFrame: s.cooFrame }) : A.HiPS(id)
}

/** Opacity of the detail survey over the wide-field sky, by field of view (degrees). */
export function detailOpacity(fov: number): number {
  const hi = 40 // at or above: wide-field sky only
  const lo = 8 // at or below: detail survey only
  if (fov >= hi) return 0
  if (fov <= lo) return 1
  return Math.log(hi / fov) / Math.log(hi / lo)
}

export interface GotoTarget {
  ra: number
  dec: number
  fov: number
  seq: number
  frame?: 'ICRS' | 'galactic'
}

export interface ViewState {
  ra: number
  dec: number
  fovX: number
  fovY: number
  /** Width of the sky canvas in CSS pixels. */
  widthPx: number
}

export interface InitialView {
  ra: number
  dec: number
  fov: number
}

interface Props {
  data: SkyData
  layers: Layers
  survey: string
  blend: boolean
  /** Background survey images (wide-field sky and detail survey) on or off. */
  sky: boolean
  projection: string
  initial: InitialView
  target: GotoTarget | null
  nowMs: number
  /** Ids of the pipeline products whose HiPS show. */
  imageryShown: string[]
  imageryOpacity: number
  /** Hide the coverage fills and Roman outlines when zoomed in on shown imagery. */
  imageryClean: boolean
  /** "Hide layers": no coordinate grid and no render boxes (the overlay layers are off in `layers`). */
  clean?: boolean
  /** Dynamic HiPS layer of the render API to show (null: off); it replaces the static mosaics. */
  dynUrl: string | null
  /** The object chosen in the search or on the map: its catalogue ellipse is drawn. */
  selectedObject: CatObject | null
  /** The selected skycell: its edge stays highlighted. */
  selectedCell: RenderableCell | null
  /** Skybox renders of this session: a dashed box per render, an image layer per shown finished render. */
  renders: RenderJob[]
  /** The shared renders (site catalogue): an outline and a marker each; a click selects one. */
  shared: SharedRender[]
  /** Roman L3 skycells known to the render API, and their fields (for the labelled markers). */
  cells: RenderableCell[]
  fields: DataField[]
  /** SkyView fills this with a function that returns the current view (for render requests). */
  viewRef: MutableRefObject<(() => ViewState) | null>
  /** Region tool on: a drag on the map draws a box instead of moving the view. */
  regionMode: boolean
  /** The analysis box tool: a drag gives its 4 sky corners (onBox), not a batch region. */
  boxTool: boolean
  onBox: (corners: [number, number][] | null, why?: string) => void
  /** The regions of the open analysis panels: outlines with names (controls dashed). */
  analysisRegions: { key: string; regions: AnalysisRegion[] }[]
  /** Registry targets: a marker per target (colour and shape by group), the polygon outline if any; closed ones dashed. */
  targets: { id: string; label: string; position: Pos; polygon: Pos[] | null; group: Group; closed: boolean }[]
  /** The rows of the candidate release on show (automatic ranking, not reviewed). */
  candidates: { release: string; rank: number; position: Pos; label: string }[]
  /** The "Mark target" tool: a click gives a point, a drag gives a box polygon (onMark). */
  markTool: boolean
  onMark: (m: { position?: Pos; polygon?: Pos[] } | null, why?: string) => void
  /** A finished drag: the region, or null and the reason. */
  onRegion: (r: Region | null, why?: string) => void
  /** The selected region and its planned tiles (drawn until the batch starts or the plan closes). */
  region: Region | null
  planTiles: Box[]
  /** Stitched export PNGs with their WCS (from meta.json); `shown` puts the image on the map. */
  exportImages: { id: string; url: string; wcs: SkyboxWcs; shown: boolean; name?: string }[]
  onSelect: (s: Selection) => void
  onFov: (fov: number) => void
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Any = any
const sameRing = (a: Ring | null, b: Ring | null) =>
  a === b || (!!a && !!b && a.length === b.length && a.every(([ra, dec], i) => ra === b[i][0] && dec === b[i][1]))
/** An item under the pointer: what a click selects, and the edge that the hover highlights. */
type Pick = { sel: NonNullable<Selection>; ring: Ring | null }

/** Start-up timing, readable in the console as window.__skyPerf (milliseconds). */
const perf: Record<string, number> = {}
let perfLast = 0
function mark(name: string) {
  const t = performance.now()
  perf[name] = Math.round(t - (perfLast || t))
  perfLast = t
  ;(window as unknown as { __skyPerf: typeof perf }).__skyPerf = perf
}

/**
 * Aladin Lite 3.9.5 hit-tests every graphic overlay on mouse move (View.closestObjects) and checks only each
 * polygon's own isShowing, not the overlay's. Polygons of a hidden overlay therefore still highlighted on
 * hover and took clicks. So hiding an overlay also hides its polygons, and polygons added to a hidden overlay
 * (view culling) start hidden.
 */
function setItemsShowing(overlay: { overlayItems?: { isShowing: boolean }[] } | null | undefined, on: boolean) {
  for (const f of overlay?.overlayItems ?? []) f.isShowing = on
}

function hexToRgba(hex: string, a: number): string {
  const n = parseInt(hex.slice(1), 16)
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`
}

function scheduleState(v: ScheduleVisit, now: number): 'now' | 'next' | 'past' {
  const s = Date.parse(v.start)
  const e = Date.parse(v.end)
  if (s <= now && now < e) return 'now'
  return s > now ? 'next' : 'past'
}

/** How many times each image layer key was added: the URL of the next add (README: no URL is added twice). */
const layerAdds = new Map<string, number>()
function versionedUrl(url: string, adds: Map<string, number>, key: string): string {
  const n = adds.get(key) ?? 0
  adds.set(key, n + 1)
  if (n === 0) return url
  // a data: URL (an SB map from a signed link) takes the count as a media type parameter
  if (url.startsWith('data:')) return url.replace(/^data:([^;,]*)/, `data:$1;v=${n}`)
  return `${url}${url.includes('?') ? '&' : '?'}v=${n}`
}
/** Image layers on a WCS (renders, shown shared renders, stitched exports, SB maps of analyses). */
const isImageLayer = (name: string) => /^(skybox|export):/.test(name)
/**
 * A survey layer (HiPS) added after an image layer would draw over it: Aladin draws the overlay layers in the order
 * of addition. This moves the new survey below the image layers, as soon as Aladin has added it (its properties load
 * first). Seen 2026-12-11: an SB map shown at a wide view was hidden by the detail survey of a later zoom-in.
 */
function surveyBelowImages(aladin: Any, name: string) {
  const v = aladin.view
  let tries = 0
  const step = () => {
    const l = v.imageLayers?.get(name)
    if (!l) return
    if (!l.added) {
      if (tries++ < 900) requestAnimationFrame(step)
      return
    }
    try {
      let i = v.overlayLayers.indexOf(name)
      while (i > 0 && isImageLayer(v.overlayLayers[i - 1])) {
        v.swapLayers(v.overlayLayers[i - 1], name)
        i--
      }
    } catch {
      // the order stays as Aladin made it
    }
  }
  requestAnimationFrame(step)
}
/** Remove an image layer by its layer name. (aladin.removeLayer removes only graphic overlays and catalogues.) */
function dropImageLayer(aladin: Any, name: string) {
  aladin.removeImageLayer(name)
}

export default function SkyView({ data, layers, survey, blend, sky, projection, initial, target, nowMs, imageryShown, imageryOpacity, imageryClean, clean, renders, shared, cells, fields, dynUrl, selectedObject, selectedCell, viewRef, regionMode, boxTool, onBox, analysisRegions, targets, candidates, markTool, onMark, onRegion, region, planTiles, exportImages, onSelect, onFov }: Props) {
  const divRef = useRef<HTMLDivElement>(null)
  const al = useRef<Any>(null)
  const objs = useRef<Record<string, Any>>({})
  const shown = useRef<Record<string, boolean>>({})
  const hipsLayers = useRef<Record<string, Any>>({}) // pipeline products: id -> Aladin HiPS layer
  const buildPolygons = useRef<(() => void) | null>(null)
  const refreshPolys = useRef<((force?: boolean) => void) | null>(null)
  const refreshCells = useRef<((force?: boolean) => void) | null>(null)
  const applyLayers = useRef<() => void>(() => {})
  const cellWorker = useRef<Worker | null>(null)
  const cellMocReq = useRef(0)
  // Lookup from the app data: the skycell under the pointer (inside, not only on the edge), and the dense-layer item
  // where that layer shows only as a map. Click and hover use the same lookup, so the highlighted edge is the item
  // that a click selects.
  const pickCell = useRef<(ra: number, dec: number) => Pick | null>(() => null)
  const pickDense = useRef<(ra: number, dec: number) => Pick | null>(() => null)
  const pickGroup = useRef<(ra: number, dec: number) => Pick | null>(() => null)
  const onRomanRings = useRef<() => void>(() => {})
  const cellsActive = useRef(false) // skycell outlines or state maps are shown
  // The pointer is inside a shown skycell and Alt is not held: the visit and overlap outlines take no hover or click,
  // so the cell gets them (Alt + click selects the outline under the pointer). Set before Aladin's own handlers run.
  const outlinesYield = useRef(false)
  const hoverRing = useRef<Ring | null>(null)
  const selCellRef = useRef<RenderableCell | null>(selectedCell)
  const drawHighlight = useRef<() => void>(() => {})
  // catalogued objects in the view: fetched 400 ms after the view stops moving
  const [viewObjects, setViewObjects] = useState<CatObject[]>([])
  const objTimer = useRef<number | undefined>(undefined)
  const objAbort = useRef<AbortController | null>(null)
  const objectsOnRef = useRef(layers.objects)
  objectsOnRef.current = layers.objects
  const layersRef = useRef(layers)
  layersRef.current = layers
  const scheduleObjects = useRef(() => {})
  scheduleObjects.current = () => {
    window.clearTimeout(objTimer.current)
    objTimer.current = window.setTimeout(() => {
      const a = al.current
      if (!a || !objectsOnRef.current) return
      const [ra, dec] = a.getRaDec()
      const [fx, fy] = a.getFov()
      if (fx > OBJ_MAX_FOV) return
      objAbort.current?.abort()
      const ac = new AbortController()
      objAbort.current = ac
      objectsNear(ra, dec, 0.5 * Math.hypot(fx, fy), 40, ac.signal).then(
        (os) => {
          if (!ac.signal.aborted) setViewObjects(os)
        },
        () => {},
      )
    }, 400)
  }
  // window.__skyPolys in the console: polygons in the overlays now, last refresh time, LOD
  const polyStats = useRef<{ polygons: number; refreshed?: number; refreshMs: number; detail: boolean; refreshes: number; fov?: number; stepMs?: Record<string, number>; buildMs?: Record<string, number> }>({
    polygons: 0,
    refreshMs: 0,
    detail: false,
    refreshes: 0,
  })
  const [ready, setReady] = useState(false)
  const [fov, setFov] = useState(initial.fov)
  const [building, setBuilding] = useState(false)
  const selectRef = useRef(onSelect)
  selectRef.current = onSelect
  const fovRef = useRef(onFov)
  fovRef.current = onFov
  // Is a shown pipeline image in the view? Updated on pan and zoom; React skips equal values.
  // Shown products in or near the view, as sorted ids joined by '|' (a string, so React skips equal values)
  const [visibleIds, setVisibleIds] = useState('')
  const imageryInView = visibleIds !== ''
  const shownIdsRef = useRef(imageryShown)
  shownIdsRef.current = imageryShown
  const checkInView = useRef(() => {})
  checkInView.current = () => {
    const a = al.current
    if (!a) return
    const [ra, dec] = a.getRaDec()
    const f = a.getFov()[0]
    const ids = shownIdsRef.current
    // circle test: view half-diagonal against the product half-size
    const vis = f > IMAGERY_MAX_FOV ? [] : data.imagery.products.filter((p) => ids.includes(p.id) && sepDeg(ra, dec, p.ra, p.dec) < f * 0.75 + p.fov_deg / 2)
    setVisibleIds(vis.map((p) => p.id).sort().join('|'))
  }

  // ---- init once (guards React StrictMode double effects)
  useEffect(() => {
    let cancelled = false
    A.init.then(() => {
      if (cancelled || !divRef.current || al.current) return
      mark('start')
      const aladin = A.aladin(divRef.current, {
        survey: SURVEY_HIPS[WIDE_SURVEY].url, // a URL: no MocServer lookup (see SURVEY_HIPS)
        // no usage record to CDS: Aladin sends the page URL (with the view position) and the referrer at start
        log: false,
        fov: initial.fov,
        target: `${initial.ra} ${initial.dec}`,
        projection,
        cooFrame: 'ICRS',
        showCooGrid: true,
        showCooGridControl: true,
        showProjectionControl: false,
        showFullscreenControl: false,
        showLayersControl: false, // the panel has the layer controls; the Aladin stack menu rebuilds on every added layer
        // off: it queries SIMBAD servers that the CSP does not allow; the panel's object search covers the use
        showSimbadPointerControl: false,
        showReticle: false,
        showContextMenu: true,
        showFrame: true,
        showZoomControl: true,
      })
      al.current = aladin
      aladin.setFoVRange(MIN_FOV)
      viewRef.current = () => {
        const [ra, dec] = aladin.getRaDec()
        const [fovX, fovY] = aladin.getFov()
        return { ra, dec, fovX, fovY, widthPx: divRef.current?.clientWidth ?? 1000 }
      }
      mark('aladin')
      // a quiet grid: the default magenta competes with the overlap color
      aladin.setCooGrid({ color: 'rgb(130, 150, 190)', opacity: 0.22, labelSize: 10 })
      ;(window as unknown as { aladin: unknown }).aladin = aladin // console access for users

      // Detail survey on top of the wide-field sky; its opacity follows the field of view.
      const baseLayer = surveyLayer(WIDE_SURVEY)
      aladin.setBaseImageLayer(baseLayer)
      objs.current.base = baseLayer
      objs.current.baseKind = 'sky'
      // The detail survey is added at the first view that shows it (see showDetail): Aladin loads the tiles of
      // a layer at opacity 0 too, so at a wide start view it cost about 20 tile requests (3 MB) for nothing.

      // Constellation lines and names (d3-celestial data, BSD-3-Clause): orientation at wide fields.
      const cl = A.graphicOverlay({ name: 'Constellation lines', color: 'rgba(175, 195, 240, 0.55)', lineWidth: 1 })
      aladin.addOverlay(cl)
      cl.addFootprints(data.constellations.lines.map((l) => A.polyline(l)))
      const cn = A.catalog({
        name: 'Constellation names',
        color: 'rgba(0, 0, 0, 0)', // the marker is invisible; only the label shows
        sourceSize: 4, // a size below 3 gives Aladin a negative circle radius
        shape: 'circle',
        displayLabel: true,
        labelColumn: 'name',
        labelColor: 'rgba(205, 218, 245, 0.85)',
        labelFont: '12px Inter, system-ui, sans-serif',
      })
      aladin.addCatalog(cn)
      cn.addSources(data.constellations.names.map((c) => A.source(c.ra, c.dec, { name: c.name })))
      Object.assign(objs.current, { constLines: cl, constNames: cn })
      mark('constellations')

      const mk = (json: object, color: string, name: string, opacity: number) => {
        if (!json || Object.keys(json).length === 0) return null
        // the success callback (3rd argument): the layer state skips a MOC until it is ready (see applyLayers)
        const moc = A.MOCFromJSON(json, { color, opacity, lineWidth: 1, fill: true, edge: true, name }, () => applyLayers.current())
        aladin.addMOC(moc)
        return moc
      }
      objs.current.jwstMoc = mk(data.mocs.jwst, COLORS.jwst, 'JWST coverage (MOC)', 0.28)
      objs.current.romanMoc = mk(data.mocs.roman, COLORS.roman, 'Roman coverage (MOC)', 0.35)
      mark('moc_roman_jwst')
      objs.current.overlapMoc = mk(data.mocs.overlap, COLORS.overlap, 'Overlap (MOC)', 0.7)

      // Outline sets (merging and hulls, see footprints.ts). They build in idle time after start-up, one set
      // per idle callback, so the first zoom below POLY_MAX_FOV does not wait for them. A set that is
      // needed before its idle turn builds on demand.
      type Sel = NonNullable<Selection>
      type O = Outline<Sel, Any>
      const buildMs: Record<string, number> = {}
      ;(window as unknown as { __skyOutlineBuildMs: unknown }).__skyOutlineBuildMs = buildMs // console: build time per outline set
      // `part`: the set needs a file that loads at its first use (loadDeferred); until it is in, the set is empty
      // (not cached), and its first call starts the load. reset() drops the cache when the file arrives.
      const lazy = (f: () => O[], name: string, part?: DeferredPart) => {
        let v: O[] | null = null
        const get = () => {
          if (part && !data.loaded[part]) {
            void loadDeferred(data, part)
            return []
          }
          if (!v) {
            const t = performance.now()
            v = f()
            buildMs[name] = Math.round(performance.now() - t)
          }
          return v
        }
        get.reset = () => {
          v = null
        }
        return get
      }
      const romanSel = (v: (typeof data.roman)[number]): Sel => ({ kind: 'roman', item: v })
      const jwstSel = (v: (typeof data.jwst)[number]): Sel => ({ kind: 'jwst', item: v })
      const romanHull = lazy(() => buildOutlines(data.roman, (v) => [romanHullRing(v)], romanSel, (v) => v.t1), 'roman_hull')
      // Detector outlines: roman_rings.json loads at the first need (a zoom below DETAIL_FOV); until then the
      // hulls stand in, and the outlines refresh when the file is in.
      const romanDetailBuilt = lazy(() => buildOutlines(data.roman, (v) => romanRings(v), romanSel, (v) => v.t1), 'roman_detail')
      let ringsIn = data.roman.every((v) => v.rings)
      const romanDetail = () => {
        if (ringsIn) return romanDetailBuilt()
        loadRomanRings(data.roman).then((ok) => {
          if (!ok || ringsIn) return
          ringsIn = true
          onRomanRings.current()
        })
        return romanHull()
      }
      const jr = lazy(() => buildOutlines(data.jwst.filter((v) => v.recent), (v) => v.rings, jwstSel, (v) => v.t1), 'jwst_recent', 'jwst')
      const ja = lazy(() => buildOutlines(data.jwst.filter((v) => !v.recent), (v) => v.rings, jwstSel, (v) => v.t1), 'jwst_all', 'jwst')
      const ov = lazy(() => buildOutlines(data.overlaps, (o) => o.rings, (o): Sel => ({ kind: 'overlap', item: o }), (o) => o.jwst_t0), 'overlap', 'overlaps')
      // JWST groups (program and area): the files list them oldest first, so the newest draw on top
      const groupSel = (g: NonNullable<SkyData['jwstGroups']>['all'][number]): Sel => ({ kind: 'jwstGroup', item: g })
      const jgAll = lazy(() => buildOutlines(data.jwstGroups?.all ?? [], (g) => g.rings, groupSel, (g) => g.t1), 'jwst_groups_all')
      const jgRecent = lazy(() => buildOutlines(data.jwstGroups?.recent ?? [], (g) => g.rings, groupSel, (g) => g.t1), 'jwst_groups_recent')
      const idle = (f: () => void) =>
        typeof window.requestIdleCallback === 'function' ? window.requestIdleCallback(f, { timeout: 4000 }) : window.setTimeout(f, 200)
      // the detector outlines are not prewarmed: they need a second file (roman_rings.json), loaded on a deep zoom
      // the JWST visit and overlap sets are not prewarmed either: their files load at their first use
      const prewarm = [romanHull, ...(ringsIn ? [romanDetailBuilt] : []), ...(data.jwstGroups ? [jgAll, jgRecent] : [])]
      const next = () => {
        const f = prewarm.shift()
        if (!f) return
        f()
        idle(next)
      }
      idle(next)

      // The visit outlines are canvas overlays (see footprints.ts for the cost model). They are prepared on
      // the first zoom below POLY_MAX_FOV, so the start view (coverage maps only) opens fast. After that,
      // refreshPolys keeps only the items near the view in the overlays.
      buildPolygons.current = () => {
        const overlay = (name: string, color: string, lw = 1) => {
          const o = A.graphicOverlay({ name, color, lineWidth: lw })
          aladin.addOverlay(o)
          return o
        }
        const poly = (color: string, fill = false, opacity = 0.9) => (o: O) => {
          const p = A.polygon(o.ring, {
            color,
            lineWidth: fill ? 2 : 1,
            // globalAlpha applies to stroke and fill together, so the fill carries its own alpha
            fillColor: fill ? hexToRgba(color, 0.12) : undefined, // regions stack in deep fields; the overlap MOC carries the solid fill
            opacity,
            hoverColor: '#ffffff',
            selectionColor: '#ffffff',
          })
          p.__sel = { ...o.sels[0], count: o.sels.length }
          // Aladin's hover and click test (an edge hit): off while the pointer is inside a shown skycell (outlinesYield)
          const hit = Object.getPrototypeOf(p).isInStroke
          p.isInStroke = function (this: Any, ...a: unknown[]) {
            return !outlinesYield.current && hit.apply(this, a)
          }
          return p
        }
        perfLast = performance.now()
        // Draw order is add order: Roman (many large fields) at the bottom, JWST above it.
        // Roman repeats many fields hundreds of times: thin outlines keep the stack readable.
        // Each group keeps its own cover state: a hidden group (for example the overlap above DENSE_FOV) is not
        // refreshed, and it refreshes when it shows again.
        const groups: Record<string, { overlay: Any; make: (o: O) => Any; coarse: () => O[]; detail: () => O[]; cover?: CoverState | null }> = {}
        groups.roman = {
          overlay: overlay('Roman visits', COLORS.roman),
          make: poly(COLORS.roman, false, 0.3),
          coarse: romanHull,
          detail: romanDetail,
        }
        groups.jwstRecent = { overlay: overlay('JWST visits since 2026-09-01', COLORS.jwst), make: poly(COLORS.jwst), coarse: jr, detail: jr }
        groups.jwstAll = { overlay: overlay('JWST visits, all time, near Roman', COLORS.jwst), make: poly(COLORS.jwst), coarse: ja, detail: ja }
        // grouped JWST outlines: the colour is the year of the newest visit of the group
        const groupMake = (o: O) => poly(groupYearColor((o.sels[0] as Extract<Sel, { kind: 'jwstGroup' }>).item.year))(o)
        groups.jwstGroupsRecent = { overlay: overlay('JWST programs since 2026-09-01', COLORS.jwst), make: groupMake, coarse: jgRecent, detail: jgRecent }
        groups.jwstGroupsAll = { overlay: overlay('JWST programs, all time', COLORS.jwst), make: groupMake, coarse: jgAll, detail: jgAll }
        groups.overlap = { overlay: overlay('Roman x JWST overlap', COLORS.overlap, 2), make: poly(COLORS.overlap, true), coarse: ov, detail: ov }
        // the detector outlines are in: the Roman group draws them at its next refresh
        onRomanRings.current = () => {
          groups.roman.cover = null
          refreshPolys.current?.()
        }
        // a deferred file is in: rebuild its outline sets at the next refresh
        onDeferred((part) => {
          if (part === 'jwst') {
            jr.reset()
            ja.reset()
            groups.jwstRecent.cover = groups.jwstAll.cover = null
          } else {
            ov.reset()
            groups.overlap.cover = null
          }
          refreshPolys.current?.()
        })
        // the overlap outlines show below DENSE_FOV and their areas take clicks above it: load them now
        if (layersRef.current.overlapFoot) void loadDeferred(data, 'overlaps')
        mark('poly_prepare')
        refreshPolys.current = (force = false) => {
          const [ra, dec] = aladin.getRaDec()
          const [fx, fy] = aladin.getFov()
          if (fx > POLY_MAX_FOV && !force) return // outlines are hidden there; keep the last contents
          const t = performance.now()
          let n = 0
          let any: CoverState | null = null
          const stepMs: Record<string, number> = {}
          for (const [name, g] of Object.entries(groups)) {
            if (!(shown.current[name] ?? true)) continue
            // the zoom event comes before the layer effect hides the dense groups: do not fill them above their limit
            if ((name === 'overlap' || name === 'jwstAll') && fx > DENSE_FOV) continue
            const next = needRefresh(force ? null : (g.cover ?? null), ra, dec, 0.5 * Math.hypot(fx, fy), fx)
            if (!next) continue
            any = next
            const t1 = performance.now()
            const os = next.detail ? g.detail() : g.coarse()
            const t2 = performance.now()
            const ps = selectOutlines(os, next, g.make)
            const t3 = performance.now()
            n += ps.length
            g.overlay.removeAll()
            g.overlay.addFootprints(ps) // one call per overlay: each call redraws it
            setItemsShowing(g.overlay, shown.current[name] ?? true) // cached polygons keep an old hidden state
            stepMs[name] = Math.round(performance.now() - t1)
            stepMs[`${name}_select`] = Math.round(t3 - t2)
            stepMs[`${name}_add`] = Math.round(performance.now() - t3)
            g.cover = next
          }
          if (!any) return
          const next = any
          // outlines in the shown overlays now (the refreshed groups plus the unchanged ones)
          let total = 0
          for (const [name, g] of Object.entries(groups)) if (shown.current[name] ?? true) total += g.overlay.overlayItems?.length ?? 0
          polyStats.current = {
            polygons: total,
            refreshed: n,
            refreshMs: Math.round(performance.now() - t),
            detail: next.detail,
            refreshes: polyStats.current.refreshes + 1,
            fov: +fx.toFixed(3),
            stepMs,
            buildMs: { ...buildMs },
          }
          const w = window as unknown as { __skyPolys: unknown; __skyPolysLog?: unknown[] }
          w.__skyPolys = polyStats.current
          ;(w.__skyPolysLog ??= []).push(polyStats.current) // every refresh, for the profiler
          if (w.__skyPolysLog.length > 100) w.__skyPolysLog.shift()
        }
        Object.assign(objs.current, {
          jwstRecent: groups.jwstRecent.overlay,
          jwstAll: groups.jwstAll.overlay,
          jwstGroupsRecent: groups.jwstGroupsRecent.overlay,
          jwstGroupsAll: groups.jwstGroupsAll.overlay,
          roman: groups.roman.overlay,
          overlap: groups.overlap.overlay,
        })
        for (const k of ['jwstRecent', 'jwstAll', 'jwstGroupsRecent', 'jwstGroupsAll', 'roman', 'overlap']) shown.current[k] = true
        // click lookup above DENSE_FOV: the overlap first (it draws on top), then the JWST visits before 2026-09-01
        pickDense.current = (ra: number, dec: number) => {
          const L = layersRef.current
          const pools = [L.overlapFoot ? ov() : [], L.jwstFoot && L.jwstAllTime && !(L.jwstGroup && data.jwstGroups) ? ja() : []]
          for (const pool of pools) {
            let best: O | null = null
            for (const x of pool) if (sepDeg(ra, dec, x.ra, x.dec) < x.radius && (!best || x.radius < best.radius) && ringContains(x.ring, ra, dec)) best = x
            if (best) return { sel: { ...best.sels[0], count: best.sels.length } as NonNullable<Selection>, ring: best.ring }
          }
          return null
        }
        // a click inside a JWST group (Aladin hits only edges): the newest group that contains the position, as drawn
        pickGroup.current = (ra: number, dec: number) => {
          const L = layersRef.current
          if (!L.jwstFoot || !L.jwstGroup || !data.jwstGroups) return null
          const pool = L.jwstAllTime ? jgAll() : jgRecent()
          for (let i = pool.length - 1; i >= 0; i--) {
            const x = pool[i]
            if (sepDeg(ra, dec, x.ra, x.dec) < x.radius && ringContains(x.ring, ra, dec)) return { sel: { ...x.sels[0], count: x.sels.length } as NonNullable<Selection>, ring: x.ring }
          }
          return null
        }
        // The dense groups start empty above DENSE_FOV; the layer effect shows and fills them below it. The JWST
        // overlays of the mode that is off start hidden too: the first refresh must not fill (and load) them.
        const startGrouped = layersRef.current.jwstGroup && !!data.jwstGroups
        const startHidden = [
          ...(aladin.getFov()[0] > DENSE_FOV ? ['jwstAll', 'overlap'] : []),
          ...(startGrouped ? ['jwstRecent', 'jwstAll'] : ['jwstGroupsRecent', 'jwstGroupsAll']),
        ]
        for (const k of new Set(startHidden)) {
          groups[k].overlay.hide()
          shown.current[k] = false
        }
        refreshPolys.current(true)
        mark('poly_refresh')
      }
      mark('moc_overlap')

      const cat = (name: string, color: string, size: number, shape: string, label = false) => {
        const c = A.catalog({
          name,
          color,
          sourceSize: size,
          shape,
          ...(label ? { displayLabel: true, labelColumn: 'label', labelColor: color, labelFont: '600 13px Inter, system-ui, sans-serif' } : {}),
        })
        aladin.addCatalog(c)
        return c
      }
      objs.current.schedPast = cat('JWST schedule: earlier this week', COLORS.past, 9, 'circle')
      objs.current.schedNext = cat('JWST schedule: next visits', COLORS.next, 12, 'circle')
      objs.current.schedNow = cat('JWST schedule: now', COLORS.now, 26, 'circle', true)
      objs.current.schedFirstNext = cat('JWST schedule: next visit', COLORS.next, 22, 'circle', true)
      objs.current.romanLatest = cat('Roman: latest sky visit', COLORS.roman, 26, 'plus', true)

      // Pipeline imagery: an outline per product (all scales) and a labelled marker (wide fields).
      const prods = data.imagery.products
      const io = A.graphicOverlay({ name: 'Pipeline imagery outlines', color: COLORS.imagery, lineWidth: 2 })
      aladin.addOverlay(io)
      io.addFootprints(
        prods.map((p) => {
          const g = A.polygon(p.corners, { color: COLORS.imagery, lineWidth: 2, hoverColor: '#ffffff', selectionColor: '#ffffff' })
          g.__sel = { kind: 'product', item: p }
          return g
        }),
      )
      const im = cat('Pipeline imagery', COLORS.imagery, 14, 'square', true)
      im.addSources(prods.map((p) => A.source(p.ra, p.dec, { name: p.id, label: `Roman ${p.program} image`, __sel: { kind: 'product', item: p } })))
      Object.assign(objs.current, { imageryOutline: io, imageryMarks: im })

      // Shared renders (site catalogue): an outline per render and a marker (filled from the `shared` prop)
      const so = A.graphicOverlay({ name: 'Shared renders', color: COLORS.shared, lineWidth: 1.5 })
      aladin.addOverlay(so)
      const sm = cat('Shared renders: markers', COLORS.shared, 11, 'triangle')
      Object.assign(objs.current, { sharedOutline: so, sharedMarks: sm })

      // Analysis regions of the open result panels: measured regions solid, control regions dashed, names as labels
      const ar = A.graphicOverlay({ name: 'Analysis regions', color: COLORS.region, lineWidth: 2 })
      aladin.addOverlay(ar)
      const ac = A.graphicOverlay({ name: 'Analysis control regions', color: COLORS.region, lineWidth: 1.5, lineDash: [5, 4] })
      aladin.addOverlay(ac)
      const an = A.catalog({ name: 'Analysis region names', color: COLORS.region, sourceSize: 6, shape: 'circle', displayLabel: true, labelColumn: 'label', labelColor: COLORS.region, labelFont: '600 12px Inter, system-ui, sans-serif' })
      aladin.addCatalog(an)
      Object.assign(objs.current, { regionOutline: ar, regionControl: ac, regionNames: an })

      // Registry targets: one marker catalogue per group (its own colour and shape), outlines solid, closed ones dashed
      const tOpen = A.graphicOverlay({ name: 'Targets: outlines', lineWidth: 2 })
      aladin.addOverlay(tOpen)
      const tClosed = A.graphicOverlay({ name: 'Targets: closed outlines', lineWidth: 1.5, lineDash: [4, 4] })
      aladin.addOverlay(tClosed)
      const tMarks = Object.fromEntries(
        (Object.keys(GROUP_COLOR) as Group[]).map((g) => {
          const c = A.catalog({ name: `Targets: ${g}`, color: GROUP_COLOR[g], sourceSize: 13, shape: GROUP_SHAPE[g], displayLabel: true, labelColumn: 'label', labelColor: GROUP_COLOR[g], labelFont: '600 12px Inter, system-ui, sans-serif' })
          aladin.addCatalog(c)
          return [g, c]
        }),
      )
      Object.assign(objs.current, { targetOpen: tOpen, targetClosed: tClosed, targetMarks: tMarks })
      // Candidate releases: one marker catalogue (a triangle, its own colour)
      const cm = A.catalog({ name: 'Candidates (automatic ranking)', color: CAND_COLOR, sourceSize: 11, shape: 'triangle', displayLabel: true, labelColumn: 'label', labelColor: CAND_COLOR, labelFont: '600 11px Inter, system-ui, sans-serif' })
      aladin.addCatalog(cm)
      objs.current.candMarks = cm

      // Skybox renders: a dashed box per request (running or finished)
      const rb = A.graphicOverlay({ name: 'Skybox render boxes', color: COLORS.render, lineWidth: 2, lineDash: [6, 4] })
      aladin.addOverlay(rb)
      objs.current.renderBoxes = rb

      let hitAt = -1e9 // time of the last click on a drawn outline or marker
      aladin.on('footprintClicked', (f: Any) => {
        hitAt = performance.now()
        const s = f?.__sel ?? f?.shapes?.[0]?.__sel ?? f?.source?.__sel
        if (s) selectRef.current(s)
      })
      aladin.on('objectClicked', (o: Any) => {
        const s = o?.data?.__sel
        if (s) {
          hitAt = performance.now()
          selectRef.current(s)
        }
      })
      // The item under the pointer from the app data, for areas, not edges: Aladin hits a polygon only on its edge.
      // - skycells: the whole cell, while its outlines or state maps show (Aladin does not test their edges)
      // - overlap regions and older JWST visits above DENSE_FOV, where they show only as maps
      // Where the skycell outlines show, a skycell comes first; where both show as maps, the dense layer comes first.
      // A click on a drawn outline or marker (Aladin's events above) wins over both.
      // The visits whose outlines contain (ra, dec), newest first: the click list of the revisit depth layer.
      // About 10,000 visits: a distance test, then the rings of the near ones (each visit's radius is made once).
      let visitRadius: { roman: number[]; jwst: number[]; jwstOf: unknown } | null = null
      const radiusOf = (v: { ra: number; dec: number }, rings: Ring[]) => {
        let r = 0
        for (const ring of rings) for (const [a, d] of ring) r = Math.max(r, sepDeg(v.ra, v.dec, a, d))
        return r
      }
      const pickDepth = (ra: number, dec: number): Pick | null => {
        // the hull and the detector outlines have the same outermost corners, so one radius serves both
        // (the JWST radii again when the JWST visit file has come in: the array is then another one)
        if (!visitRadius || visitRadius.jwstOf !== data.jwst)
          visitRadius = { roman: visitRadius?.roman ?? data.roman.map((v) => radiusOf(v, [romanHullRing(v)])), jwst: data.jwst.map((v) => radiusOf(v, v.rings)), jwstOf: data.jwst }
        // Roman: the detector outlines when loaded (the first click starts the load), else the hull; JWST: the
        // visit file loads at the first click (the depth layer switch also starts it)
        void loadRomanRings(data.roman)
        void loadDeferred(data, 'jwst')
        const hits = <V extends { ra: number; dec: number; t0: string }>(vs: V[], rad: number[], ringsOf: (v: V) => Ring[]) =>
          vs
            .filter((v, i) => sepDeg(ra, dec, v.ra, v.dec) <= rad[i] && ringsOf(v).some((r) => ringContains(r, ra, dec)))
            .sort((x, y) => y.t0.localeCompare(x.t0))
        const roman = hits(data.roman, visitRadius.roman, romanRings)
        const jwst = hits(data.jwst, visitRadius.jwst, (v) => v.rings)
        return roman.length || jwst.length ? { sel: { kind: 'depth', item: { ra, dec, roman, jwst } }, ring: null } : null
      }
      // - with the revisit depth layer on and a click (not hover: it tests every visit): above DENSE_FOV the visits
      //   at the position come first; at and below it the outlines show, so the depth list is the last choice
      const pickAt = (ra: number, dec: number, click = false): Pick | null => {
        const f = aladin.getFov()[0]
        const depth = () => (click && layersRef.current.depth ? pickDepth(ra, dec) : null)
        if (f > POLY_MAX_FOV) return depth()
        const cell = () => (cellsActive.current ? pickCell.current(ra, dec) : null)
        const dense = () => (f > DENSE_FOV ? pickDense.current(ra, dec) : null)
        const group = () => pickGroup.current(ra, dec)
        if (f > DENSE_FOV && click && layersRef.current.depth) return depth() ?? dense() ?? group() ?? cell()
        return (f <= CELL_LINE_FOV ? (cell() ?? dense() ?? group()) : (dense() ?? group() ?? cell())) ?? depth()
      }
      // debug and test hook (as window.__skyPolys): the item that a click at (ra, dec) selects
      ;(window as unknown as { __skyPick: unknown }).__skyPick = (ra: number, dec: number) => {
        const p = pickAt(ra, dec)
        return p && { kind: p.sel.kind, cellsActive: cellsActive.current }
      }
      aladin.on('click', (e: { ra: number; dec: number; isDragging?: boolean }) => {
        if (e?.isDragging || e?.ra == null) return
        const t = performance.now()
        window.setTimeout(() => {
          if (Math.abs(hitAt - t) < 50) return
          const p = pickAt(e.ra, e.dec, true)
          if (p) selectRef.current(p.sel)
        }, 0)
      })
      // Hover: highlight the edge of the item that a click would select (at most once per frame).
      let hoverAt: { ra: number | null; dec: number | null } | null = null
      let hoverFrame = 0
      const setHover = (ring: Ring | null) => {
        if (ring === hoverRing.current) return
        hoverRing.current = ring
        drawHighlight.current()
      }
      aladin.on('mouseMove', (e: { ra: number | null; dec: number | null }) => {
        hoverAt = e
        if (hoverFrame) return
        hoverFrame = requestAnimationFrame(() => {
          hoverFrame = 0
          // Aladin has a drawn outline or marker under the pointer (its hover list): a click selects that item instead
          const aladinHover = !!aladin.view.lastHoveredObject?.length
          const p = !aladinHover && hoverAt?.ra != null && hoverAt.dec != null ? pickAt(hoverAt.ra, hoverAt.dec) : null
          setHover(p?.ring ?? null)
          // Aladin sets the cursor to "default" on each move with no drawn item under it
          if (p) aladin.view.setCursor('pointer')
        })
      })
      divRef.current?.addEventListener('mouseleave', () => setHover(null))
      // Capture phase on the map container: runs before Aladin's handlers on its canvas, which test the edges.
      const canvas = aladin.view.catalogCanvas as HTMLCanvasElement
      const setYield = (e: MouseEvent) => {
        if (e.type === 'mousemove' && e.buttons) return // a drag moves the view
        let inCell = false
        if (!e.altKey && cellsActive.current) {
          const r = canvas.getBoundingClientRect()
          const w = aladin.pix2world(e.clientX - r.left, e.clientY - r.top)
          inCell = !!w && !!pickCell.current(w[0], w[1])
        }
        outlinesYield.current = inCell
      }
      for (const t of ['mousemove', 'mousedown', 'mouseup']) divRef.current?.addEventListener(t, setYield as EventListener, { capture: true })
      // The panel shows the field of view; it re-renders at most every 200 ms, plus once at the end of a zoom.
      let fovSent = 0
      let fovTimer: number | undefined
      const sendFov = (z: number) => {
        window.clearTimeout(fovTimer)
        const t = performance.now()
        if (t - fovSent > 200) {
          fovSent = t
          fovRef.current(z)
        } else {
          fovTimer = window.setTimeout(() => {
            fovSent = performance.now()
            fovRef.current(z)
          }, 200)
        }
      }
      aladin.on('zoomChanged', (z: number) => {
        setFov(z)
        sendFov(z)
        checkInView.current()
        refreshPolys.current?.()
        refreshCells.current?.()
        scheduleObjects.current()
      })
      aladin.on('positionChanged', () => {
        refreshCells.current?.()
        scheduleObjects.current()
        checkInView.current()
        refreshPolys.current?.()
      })
      mark('catalogs')
      setReady(true)
      // the start view can come from the URL (#ra=..&fov=0.5): the panel and the render bar need its scale now,
      // not at the first zoom
      fovRef.current(aladin.getFov()[0])
    })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // ---- schedule markers follow the clock
  useEffect(() => {
    if (!ready) return
    perfLast = performance.now()
    const o = objs.current
    for (const k of ['schedPast', 'schedNext', 'schedNow', 'schedFirstNext', 'romanLatest']) o[k].removeAll()
    const nowV = data.schedule.visits.filter((v) => v.ra != null && scheduleState(v, nowMs) === 'now')
    const nextV = data.schedule.visits.filter((v) => v.ra != null && scheduleState(v, nowMs) === 'next')
    const pastV = data.schedule.visits.filter((v) => v.ra != null && scheduleState(v, nowMs) === 'past')
    const src = (v: ScheduleVisit, label = '') => A.source(v.ra, v.dec, { name: v.target, label, __sel: { kind: 'schedule', item: v } })
    o.schedPast.addSources(pastV.map((v) => src(v)))
    o.schedNext.addSources(nextV.slice(1, 8).map((v) => src(v)))
    o.schedNow.addSources(nowV.map((v) => src(v, `JWST now: ${v.target}`)))
    // label the next visit only when JWST is between visits, so one label marks the pointing
    if (!nowV.length && nextV[0]) o.schedFirstNext.addSources([src(nextV[0], `JWST next: ${nextV[0].target}`)])
    else if (nextV[0]) o.schedNext.addSources([src(nextV[0])])
    const lr = data.meta.roman.latest_sky_visit
    if (lr) o.romanLatest.addSources([A.source(lr.ra, lr.dec, { name: lr.id, label: 'Roman latest', __sel: { kind: 'roman', item: lr } })])
    mark('effect_markers')
  }, [ready, nowMs, data])

  // ---- layer visibility (polygons only below POLY_MAX_FOV)
  useEffect(() => {
    if (!ready) return
    perfLast = performance.now()
    const detail = fov <= POLY_MAX_FOV
    const wantPolys = detail && (layers.romanFoot || layers.jwstFoot || layers.overlapFoot)
    if (wantPolys && !objs.current.roman && buildPolygons.current) {
      // Building about 16,000 polygons blocks the page for 1 to 3 s. Paint a message first.
      if (!building) {
        setBuilding(true)
        setTimeout(() => {
          buildPolygons.current?.()
          setBuilding(false)
        }, 50)
      }
      return
    }
    // a function in a ref: the skycell state maps are made later (idle time) and apply it when they are added
    applyLayers.current = () => {
      const o = objs.current
      // Over shown imagery at small fields, the coverage fills would tint the image: hide them.
      const clean = imageryClean && layers.imagery && (imageryInView || !!dynUrl) && fov < CLEAN_FOV
      // show()/hide() only on a change: each call makes Aladin process the whole layer again
      const vis = (k: string, on: boolean) => {
        const x = o[k]
        // A MOC is ready only after a promise step of addMOC. show()/hide() before that sends parameters for a MOC
        // the WASM core does not have yet: the core panics and every later Aladin call fails ("recursive use of an
        // object", seen 2026-12-09). Such a MOC applies the layer state from its successCallback.
        if (!x || x.ready === false) return
        const cur = shown.current[k] ?? true
        if (cur === on) return
        if (on) x.show()
        else x.hide()
        if (x.overlayItems) setItemsShowing(x, on) // graphic overlays only; catalogs check their own state
        shown.current[k] = on
      }
      // revisit depth: its band maps take the place of the plain coverage fill of each telescope (made on first use)
      const depthOn = layers.depth && !!data.depth
      // the depth list names the visits at a position: start the JWST visit and Roman detector files now
      if (depthOn) {
        void loadDeferred(data, 'jwst')
        void loadRomanRings(data.roman)
      }
      if (depthOn && !o.depthMade) {
        o.depthMade = true
        for (const tel of ['roman', 'jwst'] as const) {
          const name = tel === 'roman' ? 'Roman' : 'JWST'
          data.depth![tel].bands.forEach((b, i) => {
            const k = `depth_${tel}_${i}`
            if (!b.moc || !Object.keys(b.moc).length) return
            const range = b.max == null ? `more than ${b.min - 1}` : b.min === b.max ? `${b.min}` : `${b.min}-${b.max}`
            const m = A.MOCFromJSON(
              b.moc,
              { color: DEPTH_COLORS[tel][i], opacity: tel === 'roman' ? 0.55 : 0.75, lineWidth: 1, fill: true, edge: false, name: `${name} revisit depth: ${range} visits` },
              () => applyLayers.current(),
            )
            o[k] = m
            // a new MOC starts shown: record it so the first vis() call can hide it
            shown.current[k] = true
            al.current.addMOC(m)
          })
        }
      }
      vis('romanMoc', layers.romanMoc && !clean && !depthOn)
      vis('jwstMoc', layers.jwstMoc && !clean && !depthOn)
      for (const tel of ['roman', 'jwst'] as const)
        for (let i = 0; i < DEPTH_COLORS[tel].length; i++) vis(`depth_${tel}_${i}`, depthOn && !clean && (tel === 'roman' ? layers.romanMoc : layers.jwstMoc))
      vis('overlapMoc', layers.overlapMoc && !clean)
      vis('roman', layers.romanFoot && detail)
      // grouped: one outline per program and area (few enough for all zooms with outlines); else each visit
      const grouped = layers.jwstGroup && !!data.jwstGroups
      vis('jwstRecent', layers.jwstFoot && detail && !grouped)
      // dense layers: outlines only at and below DENSE_FOV; above it the JWST and overlap coverage maps show them
      vis('jwstAll', layers.jwstFoot && layers.jwstAllTime && fov <= DENSE_FOV && !grouped)
      vis('jwstGroupsRecent', layers.jwstFoot && detail && grouped && !layers.jwstAllTime)
      vis('jwstGroupsAll', layers.jwstFoot && detail && grouped && layers.jwstAllTime)
      vis('overlap', layers.overlapFoot && fov <= DENSE_FOV)
      for (const k of ['schedPast', 'schedNext', 'schedNow', 'schedFirstNext']) vis(k, layers.schedule)
      // constellation figures help at wide fields; below 3 degrees they only add lines
      vis('constLines', layers.constellations && fov > 3)
      vis('constNames', layers.constellations && fov > 3)
      vis('imageryOutline', layers.imagery)
      vis('imageryMarks', layers.imagery && fov > 2)
      // a render is a few arcmin: the marker finds it at wide fields; below 0.25° it would cover the image
      vis('sharedOutline', layers.shared)
      vis('sharedMarks', layers.shared && fov > 0.25)
      // over a shown pipeline image the skycell outlines would cover it: the same rule as the coverage fills
      // skycells: outlines at and below CELL_LINE_FOV, state maps (WebGL) from there to CELL_MAX_FOV
      const cellLines = layers.renderable && fov <= CELL_LINE_FOV && !clean
      const cellMaps = layers.renderable && fov > CELL_LINE_FOV && fov <= CELL_MAX_FOV && !clean
      for (const k of ['cellReady', 'cellDownload', 'cellOther']) vis(k, cellLines)
      for (const k of ['cellMocReady', 'cellMocDownload', 'cellMocOther']) vis(k, cellMaps)
      cellsActive.current = cellLines || cellMaps
      // the view changed: the hovered item can be another one; the next mouse move finds it
      hoverRing.current = null
      drawHighlight.current()
      vis('fieldMarks', layers.renderable && fov > 3)
      vis('objMarks', layers.objects && fov <= OBJ_MAX_FOV)
      vis('objEllipses', layers.objects && fov <= OBJ_MAX_FOV)
      // a group that just turned on can hold the outlines of an old view: refresh (no-op when they still cover it)
      refreshPolys.current?.()
      refreshCells.current?.()
    }
    applyLayers.current()
    mark('effect_layers')
  }, [ready, layers, fov, building, imageryInView, imageryClean, dynUrl, data])

  useEffect(() => {
    if (ready) checkInView.current()
  }, [ready, imageryShown])

  // ---- pipeline imagery: one HiPS image layer per shown product, above the detail survey
  useEffect(() => {
    if (!ready) return
    const aladin = al.current
    // the dynamic layer, when on, replaces the static mosaics (same data, one rendering everywhere)
    const on = new Set(layers.imagery && visibleIds && !dynUrl ? visibleIds.split('|') : [])
    const have = hipsLayers.current
    for (const p of data.imagery.products) {
      const name = layerName(p)
      // A layer, once made, stays: hidden means opacity 0 (Aladin skips such layers). Aladin Lite 3.9.5 breaks
      // when a HiPS layer is removed and later added again with the same URL: the re-added layer draws the
      // empty parts of its tiles as transparent holes through the background survey (measured 2026-12-09:
      // 44.6 % of a 1.4 deg view for the re-added URL, 2.8 % for the same files under a new URL).
      if (on.has(p.id) && !have[p.id]) {
        // Only name and format: Aladin reads orders, frame and the sky fraction from the HiPS properties. With
        // maxOrder/minOrder/cooFrame given here, Aladin 3.9.5 left skyFraction unset, treated the layer as all-sky
        // and erased the survey below around the image (36 % of a 1.4 deg view; 0 % with these options).
        const h = A.HiPS(productUrl(data.imagery.base, p), { name: p.title, imgFormat: p.format || 'webp' })
        aladin.setOverlayImageLayer(h, name)
        surveyBelowImages(aladin, name)
        have[p.id] = h
      }
      have[p.id]?.setOpacity(on.has(p.id) ? imageryOpacity : 0)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, visibleIds, layers.imagery, data, imageryOpacity, dynUrl])

  // ---- dynamic Roman tiles: one layer per profile URL, made once, hidden by opacity (as the mosaics)
  const dynLayers = useRef<Record<string, Any>>({})
  useEffect(() => {
    if (!ready) return
    if (dynUrl && !dynLayers.current[dynUrl]) {
      // only name and format: see the comment at the mosaic layers (Aladin reads the rest from properties)
      const h = A.HiPS(dynUrl, { name: `Roman live tiles ${dynUrl.split('/').pop()}`, imgFormat: 'webp' })
      al.current.setOverlayImageLayer(h, `dyn:${dynUrl}`)
      surveyBelowImages(al.current, `dyn:${dynUrl}`)
      dynLayers.current[dynUrl] = h
    }
    for (const [u, h] of Object.entries(dynLayers.current)) h.setOpacity(u === dynUrl && layers.imagery && fov < DYN_MAX_FOV ? imageryOpacity : 0)
  }, [ready, dynUrl, layers.imagery, fov, imageryOpacity])

  // ---- Roman L3 skycells the render API knows: outlines by render state (culled to the view, as the visit
  // outlines; the MAST inventory will make tens of thousands), and one labelled marker per field
  useEffect(() => {
    if (!ready) return
    const aladin = al.current
    const o = objs.current
    if (!o.cellReady) {
      const ov = (name: string, color: string, lineWidth: number, lineDash?: number[]) => {
        const x = A.graphicOverlay({ name, color, lineWidth, ...(lineDash ? { lineDash } : {}) })
        aladin.addOverlay(x)
        return x
      }
      o.cellOther = ov('Roman skycells: other filters', 'rgba(170, 180, 200, 0.55)', 1)
      o.cellDownload = ov('Roman skycells: download needed', COLORS.render, 1.5, [5, 4])
      o.cellReady = ov('Roman skycells: ready', COLORS.render, 2)
      o.fieldMarks = A.catalog({
        name: 'Roman data fields',
        color: COLORS.render,
        sourceSize: 12,
        shape: 'square',
        displayLabel: true,
        labelColumn: 'label',
        labelColor: COLORS.render,
        labelFont: '600 12px Inter, system-ui, sans-serif',
      })
      aladin.addCatalog(o.fieldMarks)
    }
    type O = Outline<NonNullable<Selection>, Any>
    const toOutline = (c: RenderableCell): O | null => {
      const ring = c.s_region
      if (!ring || ring.length < 3) return null
      let radius = 0
      for (const [a, d] of ring) radius = Math.max(radius, sepDeg(c.ra, c.dec, a, d))
      return { ring, ra: c.ra, dec: c.dec, radius, sels: [{ kind: 'skycell', item: c }] }
    }
    const sets = {
      cellReady: cells.filter((c) => c.ready).map(toOutline).filter((x): x is O => !!x),
      cellDownload: cells.filter((c) => !c.ready && c.renderable).map(toOutline).filter((x): x is O => !!x),
      cellOther: cells.filter((c) => !c.renderable).map(toOutline).filter((x): x is O => !!x),
    }
    const style: Record<keyof typeof sets, { color: string; lineWidth: number }> = {
      cellReady: { color: COLORS.render, lineWidth: 2 },
      cellDownload: { color: COLORS.render, lineWidth: 1.5 },
      cellOther: { color: 'rgba(170, 180, 200, 0.55)', lineWidth: 1 },
    }
    // Aladin hits a polygon only on its edge, and it tests every polygon on each mouse move. The skycells take
    // clicks and hover from pickCell (the whole cell) instead, so Aladin skips them.
    const make = (k: keyof typeof sets) => (x: O) => {
      const p = A.polygon(x.ring, style[k])
      p.isInStroke = () => false
      return p
    }
    let cover: CoverState | null = null
    refreshCells.current = (force = false) => {
      const [ra, dec] = aladin.getRaDec()
      const [fx, fy] = aladin.getFov()
      // outlines only at and below CELL_LINE_FOV (the state maps show the cells above it)
      if (fx > CELL_LINE_FOV || !(shown.current.cellReady ?? true)) {
        if (force) cover = null // new cell lists: fill at the next zoom below CELL_LINE_FOV
        return
      }
      const next = needRefresh(force ? null : cover, ra, dec, 0.5 * Math.hypot(fx, fy), fx)
      if (!next) return
      for (const k of Object.keys(sets) as (keyof typeof sets)[]) {
        o[k].removeAll()
        o[k].addFootprints(selectOutlines(sets[k], next, make(k)))
        setItemsShowing(o[k], shown.current[k] ?? true)
      }
      cover = next
    }
    refreshCells.current(true)
    // State maps for CELL_LINE_FOV..CELL_MAX_FOV: one coverage map (MOC, WebGL) per state, made in a worker (the
    // 53,158 skycells took 8.3 s on the main thread). A new cell list (after a MAST download) replaces them.
    const mocStyle: Record<string, { set: O[]; color: string; opacity: number; name: string }> = {
      cellMocOther: { set: sets.cellOther, color: 'rgb(170, 180, 200)', opacity: 0.18, name: 'Roman skycells: other filters (map)' },
      cellMocDownload: { set: sets.cellDownload, color: COLORS.render, opacity: 0.22, name: 'Roman skycells: download needed (map)' },
      cellMocReady: { set: sets.cellReady, color: COLORS.render, opacity: 0.55, name: 'Roman skycells: ready (map)' },
    }
    // the worker answers with the maps of the newest request only
    const id = ++cellMocReq.current
    const worker = (cellWorker.current ??= new Worker(new URL('./cellMoc.worker.ts', import.meta.url), { type: 'module' }))
    const t0 = performance.now()
    const sets2 = Object.fromEntries(Object.entries(mocStyle).map(([k, st]) => [k, packRings(st.set)]))
    worker.onmessage = (e: MessageEvent<{ id: number; ms: number; mocs: Record<string, Record<string, number[]>> }>) => {
      if (e.data.id !== cellMocReq.current) return
      const t1 = performance.now()
      for (const [k, st] of Object.entries(mocStyle)) {
        const old = o[k]
        // remove an old map only when Aladin has it (see the MOC note in applyLayers)
        if (old?.ready === false) old.successCallback = () => aladin.removeLayer(old)
        else if (old) aladin.removeLayer(old)
        o[k] = null
        delete shown.current[k]
        const json = e.data.mocs[k]
        if (!json || !Object.keys(json).length) continue
        const m = A.MOCFromJSON(
          json,
          { color: st.color, opacity: st.opacity, lineWidth: 1, fill: true, edge: true, name: st.name },
          // success callback: the new map starts shown; apply the layer state (hidden outside
          // CELL_LINE_FOV..CELL_MAX_FOV) once Aladin has it
          () => {
            if (o[k] !== m) return
            ;(window as unknown as { __skyCellMoc: unknown }).__skyCellMoc = { workerMs: e.data.ms, mainMs, totalMs: Math.round(performance.now() - t0) }
            applyLayers.current()
          },
        )
        o[k] = m
        aladin.addMOC(m)
      }
      const mainMs = Math.round(performance.now() - t1)
    }
    worker.postMessage({ id, order: CELL_MOC_ORDER, sets: sets2 }, Object.values(sets2).map((b) => b.buffer))
    o.fieldMarks.removeAll()
    o.fieldMarks.addSources(
      fields.map((f) => A.source(f.ra, f.dec, { label: `Roman ${f.program}`, __sel: { kind: 'skycell', item: [...f.cells].sort((a, b) => Number(b.ready) - Number(a.ready))[0] } })),
    )
    // Skycell under a point, for click and hover: a 1-degree grid of the cells (hover runs it once per frame).
    // Where cells overlap, the first state wins: ready, then download needed, then other filters.
    const grid = new Map<number, O[]>()
    const polar: O[] = [] // cells near a pole: the RA span of a grid row is too wide there
    const key = (ri: number, di: number) => di * 360 + (((ri % 360) + 360) % 360)
    for (const set of [sets.cellReady, sets.cellDownload, sets.cellOther])
      for (const x of set) {
        if (Math.abs(x.dec) + x.radius > 85) {
          polar.push(x)
          continue
        }
        const dr = x.radius / Math.cos((Math.abs(x.dec) + x.radius) * (Math.PI / 180))
        for (let di = Math.floor(x.dec - x.radius); di <= Math.floor(x.dec + x.radius); di++)
          for (let ri = Math.floor(x.ra - dr); ri <= Math.floor(x.ra + dr); ri++) {
            const k = key(ri, di)
            const b = grid.get(k)
            if (b) b.push(x)
            else grid.set(k, [x])
          }
      }
    pickCell.current = (ra: number, dec: number) => {
      for (const pool of [grid.get(key(Math.floor(ra), Math.floor(dec))) ?? [], polar])
        for (const x of pool) if (sepDeg(ra, dec, x.ra, x.dec) < x.radius && ringContains(x.ring, ra, dec)) return { sel: x.sels[0], ring: x.ring }
      return null
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, cells, fields])

  // ---- highlight: the edge of the item under the pointer and of the selected skycell, in one overlay over the others
  useEffect(() => {
    if (!ready) return
    const aladin = al.current
    const o = objs.current
    selCellRef.current = selectedCell
    // what the overlay holds now (kept on the overlay record: this effect runs again for each new selection)
    o.highlightState ??= { sel: null, hov: null }
    const last = o.highlightState as { sel: Ring | null; hov: Ring | null }
    drawHighlight.current = () => {
      const sel = cellsActive.current ? (selCellRef.current?.s_region ?? null) : null
      const hov = hoverRing.current
      // the selected cell can be another object for the same cell (a reloaded cell list): compare the corners
      if (sameRing(sel, last.sel) && sameRing(hov, last.hov)) return
      last.sel = sel
      last.hov = hov
      if (!o.highlight) {
        o.highlight = A.graphicOverlay({ name: 'Highlight', color: '#ffffff', lineWidth: 2 })
        aladin.addOverlay(o.highlight)
      }
      o.highlight.removeAll()
      const polys: Any[] = []
      if (sel) polys.push(A.polygon(sel, { color: '#ffffff', lineWidth: 3 }))
      if (hov && !sameRing(hov, sel)) polys.push(A.polygon(hov, { color: 'rgba(255, 255, 255, 0.85)', lineWidth: 2 }))
      for (const p of polys) p.isInStroke = () => false // the highlight takes no clicks: the item under it does
      if (polys.length) o.highlight.addFootprints(polys)
    }
    drawHighlight.current()
  }, [ready, selectedCell])

  // ---- catalogued objects: labelled markers and catalogue ellipses for the view; the selected object's ellipse
  useEffect(() => {
    if (!ready) return
    const aladin = al.current
    const o = objs.current
    if (!o.objMarks) {
      o.objEllipses = A.graphicOverlay({ name: 'Catalogued objects: extent', color: COLORS.object, lineWidth: 1 })
      aladin.addOverlay(o.objEllipses)
      o.objMarks = A.catalog({
        name: 'Catalogued objects',
        color: COLORS.object,
        sourceSize: 8,
        shape: 'circle',
        displayLabel: true,
        labelColumn: 'label',
        labelColor: COLORS.object,
        labelFont: '12px Inter, system-ui, sans-serif',
      })
      aladin.addCatalog(o.objMarks)
      o.objSelected = A.graphicOverlay({ name: 'Selected object', color: '#ffffff', lineWidth: 2, lineDash: [4, 3] })
      aladin.addOverlay(o.objSelected)
    }
    o.objMarks.removeAll()
    o.objMarks.addSources(viewObjects.map((x) => A.source(x.ra, x.dec, { label: x.name, type: typeText(x.type), __sel: { kind: 'object', item: x } })))
    o.objEllipses.removeAll()
    o.objEllipses.addFootprints(
      viewObjects
        .map((x) => {
          const ring = ellipseRing(x)
          if (!ring || (x.major_arcmin ?? 0) < 0.3) return null
          const p = A.polygon(ring, { color: COLORS.object, lineWidth: 1, opacity: 0.6, hoverColor: '#ffffff' })
          p.__sel = { kind: 'object', item: x }
          return p
        })
        .filter(Boolean),
    )
    setItemsShowing(o.objEllipses, shown.current.objEllipses ?? true)
  }, [ready, viewObjects])

  useEffect(() => {
    if (!ready) return
    const o = objs.current
    if (!o.objSelected) return
    o.objSelected.removeAll()
    const ring = selectedObject ? ellipseRing(selectedObject) : null
    if (ring) o.objSelected.addFootprints([A.polygon(ring, { color: '#ffffff', lineWidth: 2 })])
  }, [ready, selectedObject, viewObjects])

  useEffect(() => {
    if (ready) scheduleObjects.current()
  }, [ready, layers.objects])

  // ---- skybox renders: boxes, and one image layer per shown finished render (above the HiPS layers)
  const renderLayers = useRef<Record<string, Any>>({})
  useEffect(() => {
    if (!ready) return
    const aladin = al.current
    const rb = objs.current.renderBoxes
    // job status updates arrive often (a batch has hundreds of tiles): redraw the boxes only when they change
    const boxKey = renders.map((r) => `${r.id}${r.result?.wcs ? '+' : ''}${r.status === 'cancelled' ? 'x' : ''}`).join('|')
    if (objs.current.renderBoxKey !== boxKey) {
      objs.current.renderBoxKey = boxKey
      rb.removeAll()
      rb.addFootprints(
        renders
          .filter((r) => r.status !== 'cancelled')
          // JWST renders in the JWST colour; a pair draws two boxes on the same place
          .map((r) =>
            A.polygon(r.result?.wcs?.corners_display_order ?? boxCorners(r.req), { color: r.req.telescope === 'jwst' ? COLORS.jwst : COLORS.render, lineWidth: r.batch ? 1 : 2 }),
          ),
      )
    }
    const want = new Set(renders.filter((r) => r.shown && r.pngUrl && r.result?.wcs).map((r) => r.id))
    // A hidden render gives its layer back (each full-size PNG holds about 18 MB of browser memory). Aladin 3.9.5
    // draws holes when the same URL is added again after a remove (README), so each new layer of a render gets
    // its own URL (?v=n); the file server ignores the query.
    for (const id of Object.keys(renderLayers.current)) {
      if (want.has(id)) continue
      dropImageLayer(aladin, `skybox:${id}`)
      delete renderLayers.current[id]
    }
    for (const r of renders) {
      if (want.has(r.id) && !renderLayers.current[r.id]) {
        const img = A.image(versionedUrl(fileUrl(r.pngUrl!), layerAdds, `skybox:${r.id}`), {
          name: `${r.req.telescope === 'jwst' ? 'JWST' : 'Roman'} skybox ${r.req.profile} ${r.id}`,
          // the API WCS as delivered: Aladin takes PNG row 0 as the top (checked, see skybox.ts aladinWcs)
          wcs: aladinWcs(r.result!.wcs, false),
          imgFormat: 'png',
        })
        aladin.setOverlayImageLayer(img, `skybox:${r.id}`)
        renderLayers.current[r.id] = img
      }
    }
  }, [ready, renders])

  // ---- shared renders: an outline (the box) and a marker at the centre; both select the render
  useEffect(() => {
    if (!ready) return
    const { sharedOutline: so, sharedMarks: sm } = objs.current
    so.removeAll()
    sm.removeAll()
    so.addFootprints(
      shared.map((s) => {
        const g = A.polygon(boxCorners(s), { color: COLORS.shared, lineWidth: 1.5, hoverColor: '#ffffff', selectionColor: '#ffffff' })
        g.__sel = { kind: 'shared', item: s }
        return g
      }),
    )
    sm.addSources(shared.map((s) => A.source(s.ra, s.dec, { name: s.key, __sel: { kind: 'shared', item: s } })))
  }, [ready, shared])

  // ---- analysis regions (phase 2): the regions of the open result panels
  useEffect(() => {
    if (!ready) return
    const { regionOutline: ar, regionControl: ac, regionNames: an } = objs.current
    ar.removeAll()
    ac.removeAll()
    an.removeAll()
    for (const { regions } of analysisRegions) {
      const controls = new Set(regions.map((r) => r.control).filter(Boolean))
      for (const r of regions) {
        const p = A.polygon(r.poly, { color: COLORS.region, lineWidth: controls.has(r.name) ? 1.5 : 2 })
        ;(controls.has(r.name) ? ac : ar).addFootprints([p])
      }
      // the label at the first vertex (RA max, Dec max: the top left of a box, north up)
      an.addSources(regions.map((r) => A.source(r.poly[0][0], r.poly[0][1], { label: r.name })))
    }
  }, [ready, analysisRegions])

  // ---- registry targets
  useEffect(() => {
    if (!ready) return
    const { targetOpen: to, targetClosed: tc, targetMarks: tm } = objs.current
    to.removeAll()
    tc.removeAll()
    for (const c of Object.values(tm as Record<string, Any>)) c.removeAll()
    for (const t of targets) {
      const sel = { kind: 'target', item: { id: t.id } }
      if (t.polygon) {
        const g = A.polygon(t.polygon, { color: GROUP_COLOR[t.group], lineWidth: t.closed ? 1.5 : 2, hoverColor: '#ffffff', selectionColor: '#ffffff' })
        g.__sel = sel
        ;(t.closed ? tc : to).addFootprints([g])
      }
      tm[t.group].addSources([A.source(t.position[0], t.position[1], { label: t.label, __sel: sel })])
    }
  }, [ready, targets])

  // ---- candidate release rows
  useEffect(() => {
    if (!ready) return
    const cm = objs.current.candMarks
    cm.removeAll()
    cm.addSources(candidates.map((c) => A.source(c.position[0], c.position[1], { label: c.label, __sel: { kind: 'candidate', item: { release: c.release, rank: c.rank } } })))
  }, [ready, candidates])

  // ---- stitched exports: one image layer per shown export PNG; a hidden export gives its layer back (as the renders)
  const exportLayers = useRef<Record<string, Any>>({})
  useEffect(() => {
    if (!ready) return
    const on = new Set(exportImages.filter((e) => e.shown).map((e) => e.id))
    for (const id of Object.keys(exportLayers.current)) {
      if (on.has(id)) continue
      dropImageLayer(al.current, `export:${id}`)
      delete exportLayers.current[id]
    }
    for (const e of exportImages) {
      if (e.shown && !exportLayers.current[e.id]) {
        // the export WCS has the skybox convention (FITS rows): the same call as a render (see skybox.ts aladinWcs)
        const img = A.image(versionedUrl(e.url, layerAdds, `export:${e.id}`), { name: e.name ?? `Stitched export ${e.id}`, wcs: aladinWcs(e.wcs, false), imgFormat: 'png' })
        al.current.setOverlayImageLayer(img, `export:${e.id}`)
        exportLayers.current[e.id] = img
      }
    }
  }, [ready, exportImages])

  // ---- "Hide layers": the coordinate grid and the render boxes go too; they come back with the layers
  useEffect(() => {
    if (!ready) return
    const a = al.current
    if (clean) a.hideCooGrid?.()
    else a.showCooGrid?.()
    const rb = objs.current.renderBoxes
    if (rb && clean) rb.hide()
    else if (rb) rb.show()
  }, [ready, clean])

  // ---- the selected region and its planned tiles
  useEffect(() => {
    if (!ready) return
    const o = objs.current
    if (!o.region) {
      o.region = A.graphicOverlay({ name: 'Selected region', color: '#ffffff', lineWidth: 2, lineDash: [8, 5] })
      al.current.addOverlay(o.region)
      o.plan = A.graphicOverlay({ name: 'Planned renders', color: 'rgba(255, 255, 255, 0.75)', lineWidth: 1, lineDash: [3, 3] })
      al.current.addOverlay(o.plan)
    }
    o.region.removeAll()
    o.plan.removeAll()
    if (region) o.region.addFootprints([A.polygon(region.corners, { color: '#ffffff', lineWidth: 2 })])
    if (planTiles.length) o.plan.addFootprints(planTiles.map((b) => A.polygon(boxCorners(b), { color: 'rgba(255, 255, 255, 0.75)', lineWidth: 1 })))
  }, [ready, region, planTiles])

  // ---- region tool: the drag box in screen pixels; on release, its corners on the sky and the skycells inside
  const [drag, setDrag] = useState<{ x0: number; y0: number; x1: number; y1: number } | null>(null)
  const finishRegion = (d: { x0: number; y0: number; x1: number; y1: number }) => {
    const a = al.current
    const xa = Math.min(d.x0, d.x1)
    const xb = Math.max(d.x0, d.x1)
    const ya = Math.min(d.y0, d.y1)
    const yb = Math.max(d.y0, d.y1)
    const fail = (why: string) => (markTool ? onMark(null, why) : boxTool ? onBox(null, why) : onRegion(null, why))
    const small = xb - xa < 8 || yb - ya < 8
    if (small && !markTool) return fail('The box is too small. Drag a larger box.')
    const w2p = (x: number, y: number): [number, number] | null => {
      try {
        const v = a.pix2world(x, y, 'icrs')
        return v && Number.isFinite(v[0]) && Number.isFinite(v[1]) ? [v[0], v[1]] : null
      } catch {
        return null
      }
    }
    const corners = [w2p(xa, ya), w2p(xb, ya), w2p(xb, yb), w2p(xa, yb)]
    const center = w2p((xa + xb) / 2, (ya + yb) / 2)
    if (markTool) {
      // a click (or a very small drag) is a point target at the release position
      if (small) {
        const p = w2p(d.x1, d.y1)
        return p ? onMark({ position: p }) : fail('Click on the sky.')
      }
      if (!center || corners.some((c) => !c)) return fail('All of the box must be on the sky.')
      return onMark({ polygon: corners as Pos[] })
    }
    if (!center || corners.some((c) => !c)) return fail('All of the box must be on the sky.')
    if (boxTool) return onBox(corners as [number, number][])
    const radius = Math.max(...corners.map((c) => sepDeg(center[0], center[1], c![0], c![1]))) + 0.1
    const inside = cells.filter((c) => {
      if (sepDeg(center[0], center[1], c.ra, c.dec) > radius) return false
      try {
        const p = a.world2pix(c.ra, c.dec, 'icrs')
        return !!p && p[0] >= xa && p[0] <= xb && p[1] >= ya && p[1] <= yb
      } catch {
        return false
      }
    })
    onRegion({ corners: corners as [number, number][], center, cells: inside })
  }
  const pos = (e: RPointerEvent<HTMLDivElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    return { x: e.clientX - r.left, y: e.clientY - r.top }
  }

  // Detail survey: added when a view first shows it (sky on, and below 40° with the blend), and replaced when the
  // choice changes. Once added it stays (at opacity 0 above 40°): Aladin draws holes when a removed survey URL is
  // added again (README).
  useEffect(() => {
    if (!ready) return
    const opacity = sky ? (blend ? detailOpacity(fov) : 1) : 0
    const o = objs.current
    if (opacity > 0 && (!o.detail || o.detailId !== survey)) {
      const l = surveyLayer(survey)
      al.current.setOverlayImageLayer(l, 'detail')
      surveyBelowImages(al.current, 'detail')
      o.detail = l
      o.detailId = survey
    }
    // Sky off: the base layer becomes a uniform black survey (public/data/sky/black-hips), and the detail
    // survey hides. Setting the survey opacities to 0 instead left Aladin with no opaque layer under the Roman
    // images: the canvas then showed transparent and grey tile-shaped bands around them (checked 2026-12-09).
    o.detail?.setOpacity(opacity)
    // Aladin fills sky without survey tiles with its background colour (default grey): black when the sky is off
    al.current.setBackgroundColor(sky ? 'rgb(60, 60, 60)' : 'rgb(0, 0, 0)')
    if (objs.current.baseKind !== (sky ? 'sky' : 'black')) {
      const layer = sky
        ? surveyLayer(WIDE_SURVEY)
        : A.HiPS(new URL(`${import.meta.env.BASE_URL}data/sky/black-hips`, window.location.href).toString(), {
            name: 'Black sky',
            imgFormat: 'jpeg',
            maxOrder: 0,
            cooFrame: 'ICRS',
          })
      al.current.setBaseImageLayer(layer)
      objs.current.base = layer
      objs.current.baseKind = sky ? 'sky' : 'black'
    }
  }, [ready, fov, blend, sky, survey])

  useEffect(() => {
    if (ready) al.current.setProjection(projection)
  }, [ready, projection])

  useEffect(() => {
    if (ready && target) {
      if (target.frame) al.current.setFrame(target.frame)
      al.current.gotoRaDec(target.ra, target.dec)
      al.current.setFoV(target.fov)
    }
  }, [ready, target])

  return (
    // sky off: black behind the canvas. Aladin 3.9.5 leaves parts of the canvas transparent around Roman
    // images (an Aladin compositing problem, see README); with a black ground they read as the black sky.
    <div className="sky" style={sky ? undefined : { background: '#000' }}>
      <div ref={divRef} className="aladin" />
      {(regionMode || boxTool || markTool) && (
        <div
          className="region-capture"
          onPointerDown={(e) => {
            e.currentTarget.setPointerCapture(e.pointerId)
            const p = pos(e)
            setDrag({ x0: p.x, y0: p.y, x1: p.x, y1: p.y })
          }}
          onPointerMove={(e) => {
            if (!drag) return
            const p = pos(e)
            setDrag({ ...drag, x1: p.x, y1: p.y })
          }}
          onPointerUp={(e) => {
            // the end point comes from this event: the last pointermove can be newer than the `drag` state of this render
            if (drag) {
              const p = pos(e)
              finishRegion({ ...drag, x1: p.x, y1: p.y })
            }
            setDrag(null)
          }}
        >
          {drag && (
            <div
              className="region-rect"
              style={{ left: Math.min(drag.x0, drag.x1), top: Math.min(drag.y0, drag.y1), width: Math.abs(drag.x1 - drag.x0), height: Math.abs(drag.y1 - drag.y0) }}
            />
          )}
        </div>
      )}
      {!ready && <div className="sky-loading">Loading the WebGL sky view…</div>}
      {building && <div className="sky-loading">Loading visit footprints…</div>}
      {regionMode ? (
        <div className="sky-hint">Drag a box over the Roman skycells. Esc cancels.</div>
      ) : boxTool ? (
        <div className="sky-hint">Drag a box for an analysis region. Each box becomes a region with RA and Dec edges. Esc stops.</div>
      ) : markTool ? (
        <div className="sky-hint">Click to mark a point target, or drag a box to mark an area. Esc cancels.</div>
      ) : ready && fov > POLY_MAX_FOV && (
        <div className="sky-hint">
          Coverage maps show at this scale. Zoom in below {POLY_MAX_FOV}° to see each visit footprint.
        </div>
      )}
    </div>
  )
}
