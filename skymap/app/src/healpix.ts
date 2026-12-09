// HEALPix NESTED pixel numbers in the browser, for coverage maps (MOCs) that change at run time, such as the
// skycell render states. The algorithm is loc2pix/xyf2nest of healpix_base (Gorski et al. 2005).
// Checked against astropy_healpix (lonlat_to_healpix, order='nested') on 2026-12-09.

import type { Ring } from './types'

const D2R = Math.PI / 180

/** Interleave the bits of v (up to 13 bits) with zeros: abc -> 0a0b0c. A table: ang2pixNest runs millions of times. */
const SPREAD = (() => {
  const t = new Int32Array(1 << 13)
  for (let v = 0; v < t.length; v++) {
    let r = 0
    for (let b = 0; v >> b; b++) r |= ((v >> b) & 1) << (2 * b)
    t[v] = r
  }
  return t
})()
const spread = (v: number) => SPREAD[v]

/** NESTED pixel of (ra, dec) in degrees at HEALPix order `order` (at most 13). */
export function ang2pixNest(order: number, ra: number, dec: number): number {
  const nside = 1 << order
  const z = Math.sin(dec * D2R)
  const za = Math.abs(z)
  let tt = (((ra % 360) + 360) % 360) / 90 // in [0, 4)
  if (tt >= 4) tt = 0
  let face: number
  let ix: number
  let iy: number
  if (za <= 2 / 3) {
    const t1 = nside * (0.5 + tt)
    const t2 = nside * (z * 0.75)
    const jp = Math.floor(t1 - t2)
    const jm = Math.floor(t1 + t2)
    const ifp = jp >> order
    const ifm = jm >> order
    face = ifp === ifm ? ifp | 4 : ifp < ifm ? ifp : ifm + 8
    ix = jm & (nside - 1)
    iy = nside - (jp & (nside - 1)) - 1
  } else {
    const ntt = Math.min(3, Math.floor(tt))
    const tp = tt - ntt
    const tmp = nside * Math.sqrt(3 * (1 - za))
    const jp = Math.min(nside - 1, Math.floor(tp * tmp))
    const jm = Math.min(nside - 1, Math.floor((1 - tp) * tmp))
    if (z >= 0) {
      face = ntt
      ix = nside - jm - 1
      iy = nside - jp - 1
    } else {
      face = ntt + 8
      ix = jp
      iy = jm
    }
  }
  return face * nside * nside + spread(ix) + 2 * spread(iy)
}

/** Edge of one pixel (degrees) at an order: about 58.6 deg / 2^order. */
const pixDeg = (order: number) => 58.6 / (1 << order)

/** Gnomonic projection about (ra0, dec0), in degrees; null on the far side. */
function project(ra0: number, dec0: number, ra: number, dec: number): [number, number] | null {
  const a0 = ra0 * D2R
  const d0 = dec0 * D2R
  const a = ra * D2R
  const d = dec * D2R
  const c = Math.sin(d0) * Math.sin(d) + Math.cos(d0) * Math.cos(d) * Math.cos(a - a0)
  if (c <= 0) return null
  return [(Math.cos(d) * Math.sin(a - a0)) / c / D2R, (Math.cos(d0) * Math.sin(d) - Math.sin(d0) * Math.cos(d) * Math.cos(a - a0)) / c / D2R]
}

/** Is the point (x, y) inside the polygon pts (tangent-plane coordinates)? Even-odd rule. */
export function inPolygon(x: number, y: number, pts: [number, number][]): boolean {
  let inside = false
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i]
    const [xj, yj] = pts[j]
    if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside
  }
  return inside
}

/** Is the sky point (ra, dec) inside a ring (corners in degrees)? The test runs in the tangent plane at the point. */
export function ringContains(ring: Ring, ra: number, dec: number): boolean {
  const pts: [number, number][] = []
  for (const [a, d] of ring) {
    const p = project(ra, dec, a, d)
    if (!p) return false
    pts.push(p)
  }
  return inPolygon(0, 0, pts)
}

/**
 * Rings packed in one Float64Array, to send to a worker without a copy: per ring [ra, dec, n, ra1, dec1, ...].
 * (ra, dec) is a point inside the ring (its centre).
 */
export function packRings(rings: { ring: Ring; ra: number; dec: number }[]): Float64Array {
  let n = 0
  for (const r of rings) n += 3 + 2 * r.ring.length
  const out = new Float64Array(n)
  let i = 0
  for (const r of rings) {
    out[i++] = r.ra
    out[i++] = r.dec
    out[i++] = r.ring.length
    for (const [a, d] of r.ring) {
      out[i++] = a
      out[i++] = d
    }
  }
  return out
}

/**
 * MOC JSON ({ "<order>": [pixels] }) for packed rings (packRings). Each ring is sampled on a grid with a step of
 * 0.7 pixel edge, so every pixel inside the ring gets at least one sample; pixels on the edge can be missed.
 * The grid is flat around the ring centre (RA offsets scaled by cos dec): for rings of a few arcmin the error is
 * far below one pixel. Rings within 1 deg of a pole are skipped.
 * Measured 2026-12-09: the 53,158 Roman skycells took 8.3 s with exact sampling at 0.5 pixel; this is for a worker.
 */
export function ringsMocPacked(buf: Float64Array, order: number): Record<string, number[]> {
  const step = 0.7 * pixDeg(order)
  const set = new Set<number>()
  const xs: number[] = []
  const ys: number[] = []
  for (let i = 0; i < buf.length; ) {
    const ra0 = buf[i]
    const dec0 = buf[i + 1]
    const n = buf[i + 2]
    i += 3
    const cosd = Math.cos(dec0 * D2R)
    xs.length = 0
    ys.length = 0
    let x0 = Infinity
    let x1 = -Infinity
    let y0 = Infinity
    let y1 = -Infinity
    for (let k = 0; k < n; k++, i += 2) {
      const x = ((((buf[i] - ra0 + 540) % 360) - 180) * cosd) // degrees on the sky, east positive
      const y = buf[i + 1] - dec0
      xs.push(x)
      ys.push(y)
      if (x < x0) x0 = x
      if (x > x1) x1 = x
      if (y < y0) y0 = y
      if (y > y1) y1 = y
    }
    if (n < 3 || Math.abs(dec0) > 89) continue
    for (let x = x0 + step / 2; x < x1; x += step)
      for (let y = y0 + step / 2; y < y1; y += step) {
        let inside = false
        for (let a = 0, b = n - 1; a < n; b = a++)
          if (ys[a] > y !== ys[b] > y && x < ((xs[b] - xs[a]) * (y - ys[a])) / (ys[b] - ys[a]) + xs[a]) inside = !inside
        if (inside) set.add(ang2pixNest(order, ra0 + x / cosd, dec0 + y))
      }
  }
  return normalizeMoc(set, order)
}

/**
 * A MOC in its short form: where all 4 children of a pixel are in the set, the parent stands for them (repeated
 * up the orders). The map shows the same area with fewer cells for Aladin to read.
 */
export function normalizeMoc(pixels: Set<number>, order: number): Record<string, number[]> {
  const out: Record<string, number[]> = {}
  let cur = [...pixels].sort((a, b) => a - b)
  for (let o = order; o > 0 && cur.length; o--) {
    const keep: number[] = []
    const up: number[] = []
    for (let i = 0; i < cur.length; ) {
      const p = cur[i]
      if ((p & 3) === 0 && cur[i + 1] === p + 1 && cur[i + 2] === p + 2 && cur[i + 3] === p + 3) {
        up.push(p >> 2)
        i += 4
      } else {
        keep.push(p)
        i++
      }
    }
    if (keep.length) out[o] = keep
    cur = up
  }
  if (cur.length) out[0] = cur
  return out
}
