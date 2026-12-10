// Region batches: the user selects a box on the map; the app splits it into render tiles (one per Roman
// skycell, or a grid) and sends them as one POST /batch per telescope. The server owns the queue (2 tiles in
// parallel, a per-file download lock, a download budget per batch).

import { cellHas, cellHasLocal, mergeFootprints, type RenderableCell } from './skybox'

/** One render box: centre in degrees, sides in arcmin. */
export interface Box {
  ra: number
  dec: number
  w: number
  h: number
  /** Skycell name when the tile is one skycell. */
  skycell?: string
}

/** The region the user drew: its corners [ra, dec] (screen order) and the skycells whose centres are inside. */
export interface Region {
  corners: [number, number][]
  center: [number, number]
  cells: RenderableCell[]
}

export type SplitMode = 'skycell' | 'grid10' | 'grid20' | 'grid30'

export const SPLIT_CHOICES: { id: SplitMode; label: string }[] = [
  { id: 'skycell', label: 'One render per skycell' },
  { id: 'grid10', label: "10′ grid" },
  { id: 'grid20', label: "20′ grid" },
  { id: 'grid30', label: "30′ grid" },
]

/** Most tiles in one batch. The planned POST /batch accepts 400. */
export const BATCH_MAX = 400

/** What a render covers: Roman only, JWST only, or both as pixel-aligned pairs. */
export type TelescopeSet = 'roman' | 'jwst' | 'both' | 'mix'
export const telescopes = (t: TelescopeSet): ('roman' | 'jwst' | 'mix')[] => (t === 'both' ? ['roman', 'jwst'] : [t])

/** A skycell is about 5000 x 5000 native pixels (4.6'); its s_region can be a little larger. */
const SKYCELL_ARCMIN = 4.6

const d2r = Math.PI / 180

/** The box of one skycell: the extent of its corners, at most 7.4' a side. */
export function cellBox(c: RenderableCell): Box {
  const r = c.s_region ?? []
  const w = r.length ? Math.max(...r.map(([a]) => Math.abs(((a - c.ra + 540) % 360) - 180))) * 2 * Math.cos(c.dec * d2r) * 60 : SKYCELL_ARCMIN
  const h = r.length ? Math.max(...r.map(([, d]) => Math.abs(d - c.dec))) * 2 * 60 : SKYCELL_ARCMIN
  return { ra: c.ra, dec: c.dec, w: Math.min(w, 7.4), h: Math.min(h, 7.4), skycell: c.skycell }
}

/** Gnomonic projection about (ra0, dec0): [xi, eta] in degrees, xi positive to the east. */
function project(ra0: number, dec0: number, ra: number, dec: number): [number, number] | null {
  const a0 = ra0 * d2r
  const d0 = dec0 * d2r
  const a = ra * d2r
  const d = dec * d2r
  const c = Math.sin(d0) * Math.sin(d) + Math.cos(d0) * Math.cos(d) * Math.cos(a - a0)
  if (c <= 0) return null
  return [(Math.cos(d) * Math.sin(a - a0)) / c / d2r, (Math.cos(d0) * Math.sin(d) - Math.sin(d0) * Math.cos(d) * Math.cos(a - a0)) / c / d2r]
}

function unproject(ra0: number, dec0: number, xi: number, eta: number): [number, number] {
  const x = xi * d2r
  const y = eta * d2r
  const d0 = dec0 * d2r
  const rho = Math.hypot(x, y)
  if (rho === 0) return [ra0, dec0]
  const c = Math.atan(rho)
  const dec = Math.asin(Math.cos(c) * Math.sin(d0) + (y * Math.sin(c) * Math.cos(d0)) / rho)
  const ra = ra0 * d2r + Math.atan2(x * Math.sin(c), rho * Math.cos(d0) * Math.cos(c) - y * Math.sin(d0) * Math.sin(c))
  return [(((ra / d2r) % 360) + 360) % 360, dec / d2r]
}

/**
 * The cells a batch renders for `filters`: all cells with every filter known, or without MAST downloads only the cells
 * with every filter on the C240. Read from each cell's filter list, so a change of the filter choice applies at once.
 */
export const usableCells = (r: Region, fetch: boolean, filters: string[]) =>
  r.cells.filter((c) => (fetch ? cellHas(c, filters) : cellHasLocal(c, filters)))

/**
 * Tiles for a region. Skycell mode: one tile per usable skycell. Grid mode: square tiles of `side` arcmin on the
 * tangent plane at the region centre, over the extent of the usable skycells; only tiles that touch one are kept.
 */
export function planTiles(r: Region, mode: SplitMode, fetch: boolean, filters: string[], tel: TelescopeSet = 'roman'): Box[] {
  const [ra0, dec0] = r.center
  if (tel === 'jwst') return gridOverBox(r, mode === 'skycell' ? 10 : { grid10: 10, grid20: 20, grid30: 30 }[mode])
  // one tile per footprint: a footprint has one row per program, and some footprints have two skycell names
  const cells = mergeFootprints(r.cells, filters).filter((c) => (fetch ? cellHas(c, filters) : cellHasLocal(c, filters)))
  if (mode === 'skycell') return cells.map(cellBox)
  const side = { grid10: 10, grid20: 20, grid30: 30 }[mode]
  const pts = cells.map((c) => project(ra0, dec0, c.ra, c.dec)).filter((p): p is [number, number] => !!p)
  if (!pts.length) return []
  const s = side / 60
  const half = SKYCELL_ARCMIN / 120 // a cell centre within this of a tile edge still touches it
  const x0 = Math.min(...pts.map((p) => p[0])) - half
  const x1 = Math.max(...pts.map((p) => p[0])) + half
  const y0 = Math.min(...pts.map((p) => p[1])) - half
  const y1 = Math.max(...pts.map((p) => p[1])) + half
  const nx = Math.max(1, Math.ceil((x1 - x0) / s))
  const ny = Math.max(1, Math.ceil((y1 - y0) / s))
  // centre the grid on the extent
  const ox = (x0 + x1) / 2 - (nx * s) / 2
  const oy = (y0 + y1) / 2 - (ny * s) / 2
  const out: Box[] = []
  for (let j = ny - 1; j >= 0; j--)
    for (let i = nx - 1; i >= 0; i--) {
      const cx = ox + (i + 0.5) * s
      const cy = oy + (j + 0.5) * s
      if (!pts.some(([x, y]) => Math.abs(x - cx) <= s / 2 + half && Math.abs(y - cy) <= s / 2 + half)) continue
      const [ra, dec] = unproject(ra0, dec0, cx, cy)
      out.push({ ra, dec, w: side, h: side })
    }
  return out
}

/**
 * JWST only: the Roman skycells do not apply, so the tiles cover the drawn box itself (square tiles of `side`
 * arcmin on the tangent plane at the box centre). Tiles without public JWST data end as "empty".
 */
function gridOverBox(r: Region, side: number): Box[] {
  const [ra0, dec0] = r.center
  const pts = r.corners.map(([a, d]) => project(ra0, dec0, a, d)).filter((p): p is [number, number] => !!p)
  if (pts.length < 3) return []
  const s = side / 60
  const x0 = Math.min(...pts.map((p) => p[0]))
  const x1 = Math.max(...pts.map((p) => p[0]))
  const y0 = Math.min(...pts.map((p) => p[1]))
  const y1 = Math.max(...pts.map((p) => p[1]))
  const nx = Math.max(1, Math.ceil((x1 - x0) / s - 1e-9))
  const ny = Math.max(1, Math.ceil((y1 - y0) / s - 1e-9))
  // a box smaller than one tile gives one tile of the box size
  const sx = nx === 1 ? x1 - x0 : s
  const sy = ny === 1 ? y1 - y0 : s
  const ox = (x0 + x1) / 2 - (nx * sx) / 2
  const oy = (y0 + y1) / 2 - (ny * sy) / 2
  const out: Box[] = []
  for (let j = ny - 1; j >= 0; j--)
    for (let i = nx - 1; i >= 0; i--) {
      const [ra, dec] = unproject(ra0, dec0, ox + (i + 0.5) * sx, oy + (j + 0.5) * sy)
      out.push({ ra, dec, w: +(sx * 60).toFixed(3), h: +(sy * 60).toFixed(3) })
    }
  return out
}

/** The drawn box as one render box: its centre and its extent on the tangent plane there (arcmin). */
export function regionBox(r: Region): { ra: number; dec: number; w: number; h: number } {
  const [ra, dec] = r.center
  const pts = r.corners.map(([a, d]) => project(ra, dec, a, d)).filter((p): p is [number, number] => !!p)
  const w = (Math.max(...pts.map((p) => p[0])) - Math.min(...pts.map((p) => p[0]))) * 60
  const h = (Math.max(...pts.map((p) => p[1])) - Math.min(...pts.map((p) => p[1]))) * 60
  return { ra, dec, w: +w.toFixed(3), h: +h.toFixed(3) }
}

/** A JSON manifest of a finished batch: one entry per tile with its request, PNG and provenance URLs. */
export function manifest(label: string, rows: { box: Box; status: string; png?: string; json?: string; error?: string }[]): Blob {
  return new Blob([JSON.stringify({ label, written: new Date().toISOString(), tiles: rows }, null, 1)], { type: 'application/json' })
}
