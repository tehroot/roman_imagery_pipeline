// Regions of a render analysis, phase 2 (docs/analysis-design.md section 4). A region is an ICRS polygon; the app makes
// boxes with RA/Dec edges (drawn on the map or typed), and imports or exports the same "regions" array as the job spec.
// The checks here are the server's (src/roman_pipeline/cloud/regions.py) plus the UI limit of 20 regions, so that a
// bad list is refused before it is sent. The regions of each render key stay in localStorage: the same list after a
// reload gives the same parameter hash on the server, so the stored result.

import { useSyncExternalStore } from 'react'
import type { SkyboxWcs } from './skybox'

export interface Region {
  name: string
  poly: [number, number][]
  control: string | null
  mask_sources: boolean
}

/** The UI limit (owner decision 2026-12-11; the backend accepts 50). */
export const UI_MAX_REGIONS = 20
export const MAX_VERTICES = 64
export const MIN_AREA_PX = 100
const NAME_RE = /^[A-Za-z0-9_ -]{1,40}$/
const STORE = 'skymap.regions.v1.'

// ---- the store: the regions of each render key; the region the server named in an error

const lists = new Map<string, Region[]>()
const marks = new Map<string, { name: string; msg: string } | null>()
const subs = new Set<() => void>()
const changed = () => {
  for (const f of subs) f()
}
const subscribe = (f: () => void) => {
  subs.add(f)
  return () => void subs.delete(f)
}
const EMPTY: Region[] = []

function load(key: string): Region[] {
  if (lists.has(key)) return lists.get(key)!
  let rs: Region[] = EMPTY
  try {
    const raw = localStorage.getItem(STORE + key)
    if (raw) rs = parseRegions(raw)
  } catch {
    rs = EMPTY
  }
  lists.set(key, rs)
  return rs
}

export const getRegions = (key: string) => load(key)
export const useRegions = (key: string) => useSyncExternalStore(subscribe, () => load(key))
/** The region that the server refused, with its text (cleared by the next change of the list). */
export const useMark = (key: string) => useSyncExternalStore(subscribe, () => marks.get(key) ?? null)
export const getMark = (key: string) => marks.get(key) ?? null
export function setMark(key: string, m: { name: string; msg: string } | null) {
  marks.set(key, m)
  changed()
}

export function setRegions(key: string, rs: Region[]) {
  lists.set(key, rs)
  marks.delete(key)
  try {
    if (rs.length) localStorage.setItem(STORE + key, JSON.stringify(rs))
    else localStorage.removeItem(STORE + key)
  } catch {
    // private mode or a full store: the list stays for this tab
  }
  changed()
}

/** All render keys with regions in this tab, for the map outlines. */
export const useAllRegions = () => useSyncExternalStore(subscribe, () => allSnapshot())
let allCache: { key: string; regions: Region[] }[] = []
function allSnapshot() {
  const entries = [...lists].filter(([, v]) => v.length)
  if (entries.length !== allCache.length || entries.some(([k, v], i) => allCache[i].key !== k || allCache[i].regions !== v))
    allCache = entries.map(([key, regions]) => ({ key, regions }))
  return allCache
}

// ---- the map tool: the render key whose next drawn box becomes a region (null: the tool is off)

let drawFor: { key: string } | null = null
export const useDrawFor = () => useSyncExternalStore(subscribe, () => drawFor)
export function setDrawFor(key: string | null) {
  drawFor = key ? { key } : null
  changed()
}

// ---- geometry

const round6 = (v: number) => Math.round(v * 1e6) / 1e6

/** A box with RA/Dec edges, in the vertex order of the test regions: (RA max, Dec max), (RA min, Dec max), (RA min, Dec min), (RA max, Dec min). */
export function boxPoly(raMin: number, raMax: number, decMin: number, decMax: number): [number, number][] {
  const [a, b] = [round6(Math.min(raMin, raMax)), round6(Math.max(raMin, raMax))]
  const [c, d] = [round6(Math.min(decMin, decMax)), round6(Math.max(decMin, decMax))]
  return [
    [b, d],
    [a, d],
    [a, c],
    [b, c],
  ]
}

/** The RA/Dec edges of a 4-vertex polygon whose edges are (within 2e-6 degree) along RA and Dec; else null. */
export function boxEdges(poly: [number, number][]): { raMin: number; raMax: number; decMin: number; decMax: number } | null {
  if (poly.length !== 4) return null
  const ras = poly.map((p) => p[0])
  const decs = poly.map((p) => p[1])
  const raMin = Math.min(...ras)
  const raMax = Math.max(...ras)
  const decMin = Math.min(...decs)
  const decMax = Math.max(...decs)
  const near = (v: number, a: number, b: number) => Math.abs(v - a) < 2e-6 || Math.abs(v - b) < 2e-6
  if (raMax - raMin > 180) return null
  if (!poly.every(([r, d]) => near(r, raMin, raMax) && near(d, decMin, decMax))) return null
  return { raMin, raMax, decMin, decMax }
}

/** A drawn screen box (its 4 sky corners) as a box with RA/Dec edges: the RA and Dec extent of the corners. */
export function boxFromCorners(corners: [number, number][]): [number, number][] {
  // RA near 0/360: unwrap around the first corner
  const r0 = corners[0][0]
  const ras = corners.map(([r]) => (r - r0 > 180 ? r - 360 : r - r0 < -180 ? r + 360 : r))
  const decs = corners.map(([, d]) => d)
  const norm = (r: number) => ((r % 360) + 360) % 360
  return boxPoly(norm(Math.min(...ras)), norm(Math.max(...ras)), Math.min(...decs), Math.max(...decs))
}

/** ICRS degrees -> 0-based FITS pixel (x, y; row 0 = south) of a render's TAN WCS (as the server's sky_to_pixel). */
export function skyToPixel(ra: number, dec: number, w: SkyboxWcs): [number, number] | null {
  const rad = Math.PI / 180
  const [ra0, dec0] = [w.crval[0] * rad, w.crval[1] * rad]
  const [a, d] = [ra * rad, dec * rad]
  const cosc = Math.sin(dec0) * Math.sin(d) + Math.cos(dec0) * Math.cos(d) * Math.cos(a - ra0)
  if (cosc <= 0) return null
  const xi = (Math.cos(d) * Math.sin(a - ra0)) / cosc / rad
  const eta = (Math.cos(dec0) * Math.sin(d) - Math.sin(dec0) * Math.cos(d) * Math.cos(a - ra0)) / cosc / rad
  const { pc, crpix } = w
  if (!pc || !crpix) return null
  const [c1, c2] = w.cdelt
  const [m11, m12, m21, m22] = [pc[0][0] * c1, pc[0][1] * c2, pc[1][0] * c1, pc[1][1] * c2]
  const det = m11 * m22 - m12 * m21
  const dx = (m22 * xi - m12 * eta) / det
  const dy = (-m21 * xi + m11 * eta) / det
  return [dx + crpix[0] - 1, dy + crpix[1] - 1]
}

function segmentsCross(p1: number[], p2: number[], p3: number[], p4: number[]) {
  const orient = (a: number[], b: number[], c: number[]) => {
    const v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return Math.abs(v) < 1e-12 ? 0 : v > 0 ? 1 : -1
  }
  const [o1, o2, o3, o4] = [orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)]
  return o1 !== o2 && o3 !== o4 && ![o1, o2, o3, o4].includes(0)
}
function simple(pts: number[][]) {
  const n = pts.length
  for (let i = 0; i < n; i++)
    for (let j = i + 1; j < n; j++) {
      if (j === i + 1 || (i === 0 && j === n - 1)) continue
      if (segmentsCross(pts[i], pts[(i + 1) % n], pts[j], pts[(j + 1) % n])) return false
    }
  return true
}
const area = (pts: number[][]) => Math.abs(pts.reduce((s, p, i) => s + p[0] * pts[(i + 1) % pts.length][1] - pts[(i + 1) % pts.length][0] * p[1], 0)) / 2

// ---- checks

/** The problems of a list: one text per region name (or "" for the list). Empty: the list can be sent. */
export function check(rs: Region[], wcs: SkyboxWcs | null): Map<string, string> {
  const bad = new Map<string, string>()
  const put = (name: string, msg: string) => {
    if (!bad.has(name)) bad.set(name, msg)
  }
  if (rs.length > UI_MAX_REGIONS) put(rs[UI_MAX_REGIONS].name, `at most ${UI_MAX_REGIONS} regions in one analysis`)
  const names = new Set<string>()
  for (const r of rs) {
    if (!NAME_RE.test(r.name)) put(r.name, 'name: 1 to 40 characters from letters, digits, space, _ and -')
    else if (names.has(r.name)) put(r.name, 'names must be unique')
    names.add(r.name)
    if (r.poly.length < 3 || r.poly.length > MAX_VERTICES) put(r.name, `3 to ${MAX_VERTICES} vertices`)
    if (!r.poly.every(([a, d]) => Number.isFinite(a) && Number.isFinite(d) && a >= 0 && a < 360 && d >= -90 && d <= 90)) put(r.name, 'vertices: RA 0 to 360, Dec −90 to 90 degrees')
  }
  for (const r of rs) if (r.control != null && (r.control === r.name || !names.has(r.control))) put(r.name, 'the control must be another region in the list')
  const naxis = wcs?.naxis
  if (wcs && naxis)
    for (const r of rs) {
      if (bad.has(r.name)) continue
      const px = r.poly.map(([a, d]) => skyToPixel(a, d, wcs))
      if (px.some((p) => !p)) {
        put(r.name, 'the region is not inside the render')
        continue
      }
      const pts = px as [number, number][]
      if (!pts.every(([x, y]) => x >= -0.5 && x <= naxis[0] - 0.5 && y >= -0.5 && y <= naxis[1] - 0.5)) put(r.name, 'the region is not inside the render')
      else if (!simple(pts)) put(r.name, 'the polygon crosses itself')
      else if (area(pts) < MIN_AREA_PX) put(r.name, `the region is smaller than ${MIN_AREA_PX} pixels`)
    }
  return bad
}

/** The pixel area of a region on the render grid (null without a WCS). */
export function areaPx(r: Region, wcs: SkyboxWcs | null): number | null {
  if (!wcs) return null
  const px = r.poly.map(([a, d]) => skyToPixel(a, d, wcs))
  return px.every(Boolean) ? area(px as number[][]) : null
}

/** Regions from JSON text: a "regions" array, or an object with "regions". Throws with a readable text. */
export function parseRegions(text: string): Region[] {
  let j: unknown
  try {
    j = JSON.parse(text)
  } catch {
    throw new Error('the text is not JSON')
  }
  const arr = Array.isArray(j) ? j : j && typeof j === 'object' && Array.isArray((j as { regions?: unknown }).regions) ? (j as { regions: unknown[] }).regions : null
  if (!arr) throw new Error('give a JSON list of regions, or an object with "regions"')
  return arr.map((x, i) => {
    if (!x || typeof x !== 'object') throw new Error(`region ${i + 1} is not an object`)
    const o = x as Record<string, unknown>
    const extra = Object.keys(o).filter((k) => !['name', 'poly', 'control', 'mask_sources'].includes(k))
    if (extra.length) throw new Error(`region ${i + 1}: unknown keys ${extra.join(', ')}`)
    if (typeof o.name !== 'string') throw new Error(`region ${i + 1}: no name`)
    if (!Array.isArray(o.poly) || !o.poly.every((v) => Array.isArray(v) && v.length === 2 && v.every((n) => typeof n === 'number'))) throw new Error(`region "${o.name}": poly must be a list of [ra, dec]`)
    if (o.control != null && typeof o.control !== 'string') throw new Error(`region "${o.name}": control must be a name or null`)
    if (o.mask_sources != null && typeof o.mask_sources !== 'boolean') throw new Error(`region "${o.name}": mask_sources must be true or false`)
    return { name: o.name, poly: o.poly as [number, number][], control: (o.control as string | null) ?? null, mask_sources: (o.mask_sources as boolean | undefined) ?? true }
  })
}

/** The list as the job spec and the export use it (fixed key order). */
export const specRegions = (rs: Region[]) => rs.map((r) => ({ name: r.name, poly: r.poly, control: r.control, mask_sources: r.mask_sources }))

/** A new name: "region 1", "region 2", … that is not in the list. */
export function newName(rs: Region[]): string {
  const have = new Set(rs.map((r) => r.name))
  for (let i = rs.length + 1; ; i++) if (!have.has(`region ${i}`)) return `region ${i}`
}
