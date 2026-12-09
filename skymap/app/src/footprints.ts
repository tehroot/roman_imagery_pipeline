// View culling and level of detail for the visit outlines.
//
// Aladin Lite 3.9.5 draws a graphic overlay on a 2D canvas. For EACH polygon in EACH frame it converts
// every vertex with aladin.world2pix (a call into WASM), with no bounding-box test first, and it strokes
// each polygon separately. Hover hit-testing on mouse move also loops over all polygons. The cost is
// therefore linear in the number of polygons in the overlays, on or off screen.
// Measured on 2026-12-09 (M2 Pro, 1600 x 1000): with all 120,000 polygons loaded (97,555 of them Roman
// detector outlines), a pan at 2 deg in the LMC took 133 ms per frame.
//
// So the overlays hold only the items near the view, and a Roman visit is one convex outline (hull of
// its detectors) unless the view is small enough for the detector outlines to matter.

import type { Ring } from './types'

/** Field of view (deg) at or below which Roman visits draw their detector outlines; above it, one hull each. */
export const DETAIL_FOV = 1.5
/** The overlays hold items within this multiple of the view radius, so small pans need no refresh. */
const COVER = 1.6

const D2R = Math.PI / 180

export function sepDeg(ra1: number, dec1: number, ra2: number, dec2: number): number {
  const c = Math.sin(dec1 * D2R) * Math.sin(dec2 * D2R) + Math.cos(dec1 * D2R) * Math.cos(dec2 * D2R) * Math.cos((ra1 - ra2) * D2R)
  return Math.acos(Math.min(1, Math.max(-1, c))) / D2R
}

/** Convex hull of all ring vertices, computed in the tangent plane at (ra0, dec0). Returns a closed ring in RA/Dec. */
export function hullRing(rings: Ring[], ra0: number, dec0: number): Ring {
  const a0 = ra0 * D2R
  const d0 = dec0 * D2R
  const pts: [number, number][] = []
  for (const r of rings) {
    for (const [ra, dec] of r) {
      const a = ra * D2R
      const d = dec * D2R
      const c = Math.sin(d0) * Math.sin(d) + Math.cos(d0) * Math.cos(d) * Math.cos(a - a0)
      if (c <= 0) continue
      pts.push([(Math.cos(d) * Math.sin(a - a0)) / c, (Math.cos(d0) * Math.sin(d) - Math.sin(d0) * Math.cos(d) * Math.cos(a - a0)) / c])
    }
  }
  if (pts.length < 3) return rings[0] ?? []
  pts.sort((p, q) => p[0] - q[0] || p[1] - q[1])
  const cross = (o: [number, number], a: [number, number], b: [number, number]) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
  const lower: [number, number][] = []
  for (const p of pts) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop()
    lower.push(p)
  }
  const upper: [number, number][] = []
  for (let i = pts.length - 1; i >= 0; i--) {
    const p = pts[i]
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop()
    upper.push(p)
  }
  const hull = lower.slice(0, -1).concat(upper.slice(0, -1))
  // inverse gnomonic projection
  return hull.map(([x, y]) => {
    const rho = Math.hypot(x, y)
    if (rho === 0) return [ra0, dec0] as [number, number]
    const c = Math.atan(rho)
    const dec = Math.asin(Math.cos(c) * Math.sin(d0) + (y * Math.sin(c) * Math.cos(d0)) / rho)
    const ra = a0 + Math.atan2(x * Math.sin(c), rho * Math.cos(d0) * Math.cos(c) - y * Math.sin(d0) * Math.sin(c))
    return [(((ra / D2R) % 360) + 360) % 360, dec / D2R] as [number, number]
  })
}

/**
 * One distinct outline on the sky. Repeat visits of a field share outlines: within 3 deg of the LMC, 30,591
 * Roman detector outlines are only 2,401 distinct ones at 5 arcsec. Each distinct outline is drawn once and
 * stands for all the entries (visits, regions) that have it.
 */
export interface Outline<S, P> {
  ring: Ring
  ra: number
  dec: number
  /** Max distance (deg) from (ra, dec) to a vertex. */
  radius: number
  /** Selections of the entries with this outline, newest first. */
  sels: S[]
  poly?: P
}

/** Outlines are the same if every vertex matches within this tolerance (deg). */
const SAME_DEG = 5 / 3600

/**
 * Debug switch for profiling: ?outlines=all in the page URL loads every outline with no merging and no
 * view culling, as the app did before 2026-12-09. `npm run profile -- --variants legacy` uses it.
 */
export const LEGACY_OUTLINES = new URLSearchParams(window.location.search).get('outlines') === 'all'

function ringCentre(ring: Ring): [number, number] {
  let x = 0
  let y = 0
  let z = 0
  for (const [a, d] of ring) {
    x += Math.cos(d * D2R) * Math.cos(a * D2R)
    y += Math.cos(d * D2R) * Math.sin(a * D2R)
    z += Math.sin(d * D2R)
  }
  return [(((Math.atan2(y, x) / D2R) % 360) + 360) % 360, Math.atan2(z, Math.hypot(x, y)) / D2R]
}

function ringKey(ring: Ring): string {
  // vertex order and start point differ between files: sort the rounded vertices
  return ring
    .map(([a, d]) => `${Math.round(a / SAME_DEG)},${Math.round(d / SAME_DEG)}`)
    .sort()
    .join(';')
}

/**
 * Distinct outlines of a set of entries. `rings(e)` gives the rings to draw for an entry (detector rings,
 * or one hull). `time(e)` orders the entries sharing an outline, newest first.
 */
export function buildOutlines<E, S, P>(entries: E[], rings: (e: E) => Ring[], sel: (e: E) => S, time: (e: E) => string): Outline<S, P>[] {
  const byKey = new Map<string, { o: Outline<S, P>; t: string[] }>()
  for (const e of entries) {
    for (const ring of rings(e)) {
      if (ring.length < 3) continue
      const k = LEGACY_OUTLINES ? String(byKey.size) : ringKey(ring)
      let g = byKey.get(k)
      if (!g) {
        const [ra, dec] = ringCentre(ring)
        let radius = 0
        for (const [a, d] of ring) radius = Math.max(radius, sepDeg(ra, dec, a, d))
        g = { o: { ring, ra, dec, radius, sels: [] }, t: [] }
        byKey.set(k, g)
      }
      g.o.sels.push(sel(e))
      g.t.push(time(e))
    }
  }
  const out: Outline<S, P>[] = []
  for (const { o, t } of byKey.values()) {
    const idx = o.sels.map((_, i) => i).sort((i, j) => (t[j] > t[i] ? 1 : t[j] < t[i] ? -1 : 0))
    o.sels = idx.map((i) => o.sels[i])
    out.push(o)
  }
  return out
}

/** The state of the last refresh, to skip refreshes the view does not need. */
export interface CoverState {
  ra: number
  dec: number
  coverR: number
  viewR: number
  detail: boolean
}

/**
 * Decide if the overlay contents must change for a view centre (ra, dec), half-diagonal viewR and
 * field of view fov. Returns the new cover state, or null if the last one still covers the view.
 */
export function needRefresh(last: CoverState | null, ra: number, dec: number, viewR: number, fov: number): CoverState | null {
  const detail = LEGACY_OUTLINES || fov <= DETAIL_FOV
  if (LEGACY_OUTLINES) return last ? null : { ra, dec, viewR, coverR: 360, detail }
  if (
    last &&
    last.detail === detail &&
    sepDeg(ra, dec, last.ra, last.dec) + viewR <= last.coverR && // still inside the covered circle
    viewR >= last.viewR / 1.5 // not zoomed in so far that many loaded items are off screen (each costs draw time)
  )
    return null
  return { ra, dec, viewR, coverR: viewR * COVER, detail }
}

/** Aladin polygons of the outlines near the view; `make` runs once per outline, on first need. */
export function selectOutlines<S, P>(outlines: Outline<S, P>[], st: CoverState, make: (o: Outline<S, P>) => P): P[] {
  const out: P[] = []
  for (const o of outlines) if (sepDeg(st.ra, st.dec, o.ra, o.dec) < st.coverR + o.radius) out.push((o.poly ??= make(o)))
  return out
}
