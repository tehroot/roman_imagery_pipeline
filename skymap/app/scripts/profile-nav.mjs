#!/usr/bin/env node
// Navigation profiler for the sky map: wheel zoom and drag pan, with layer variants.
//
// Usage (the app must run; the dev server gives per-file CPU attribution):
//   npm run dev                                   # in another terminal
//   npm run profile -- [--url http://127.0.0.1:5174/] [--variants all,nopoly,nomoc,bare] [--only lmc-zoom-in,...]
//
// For each layer variant, the script opens a fresh page, then runs the scenarios in order. Per scenario:
// - frame intervals from requestAnimationFrame (p50, p95, max, share over 33 ms and over 50 ms),
// - long tasks (PerformanceObserver 'longtask', > 50 ms on the main thread),
// - a CPU profile (CDP Profiler, 1 ms sampling) split by source: aladin JS, aladin WASM, app, React/other JS,
//   GC, '(program)' (browser native work: style, paint, GPU command submission), idle.
// GPU execution time is not in the CPU profile; it shows only as longer frame intervals.
// Results: skymap/.profile/nav-<time>.json and a Markdown table on stdout.

import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import puppeteer from 'puppeteer-core'

const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, a, i, all) => (a.startsWith('--') ? [...acc, [a.slice(2), all[i + 1]]] : acc), []),
)
const URL0 = args.url ?? 'http://127.0.0.1:5174/'
const PROF = args.cpu !== 'off' // --cpu off: frames and long tasks only
const TRACE = args.trace === 'on' // --trace on: Chrome timeline trace per scenario, summary of what runs in long tasks
const CHROME = process.env.CHROME ?? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
const W = 1600
const H = 1000

// Layer variants: checkbox id -> wanted state. Ids are in App.tsx.
const POLY = ['layer-romanFoot', 'layer-jwstFoot', 'layer-overlapFoot']
const MOC = ['layer-romanMoc', 'layer-jwstMoc', 'layer-overlapMoc']
const VARIANTS = {
  all: {},
  nopoly: Object.fromEntries(POLY.map((k) => [k, false])),
  nomoc: Object.fromEntries(MOC.map((k) => [k, false])),
  bare: Object.fromEntries([...POLY, ...MOC, 'layer-schedule', 'layer-constellations', 'imagery-on'].map((k) => [k, false])),
  // all layers, with the outline handling from before 2026-12-09 (no merging, no view culling): see footprints.ts
  legacy: {},
}
const VARIANT_QUERY = { legacy: '?outlines=all' }

// Scenarios run in this order on one page. The first zoom below 25 deg builds the visit polygons (one time).
const SCENARIOS = [
  { id: 'wide-pan', label: 'Pan at 60° (coverage maps only)', ra: 80.4, dec: -69.5, fov: 60, pan: { dx: 500, dy: 150 } },
  { id: 'lmc-zoom-in', label: 'LMC zoom in 60° → 0.3° (dense: 864 visits of 1018)', ra: 80.4, dec: -69.5, fov: 60, zoomTo: 0.3 },
  { id: 'lmc-pan-2', label: 'LMC pan at 2°', ra: 80.4, dec: -69.5, fov: 2, pan: { dx: 600, dy: 200 } },
  { id: 'lmc-pan-10', label: 'LMC pan at 10°', ra: 80.4, dec: -69.5, fov: 10, pan: { dx: 600, dy: 200 } },
  { id: 'lmc-zoom-out', label: 'LMC zoom out 0.3° → 60°', ra: 80.4, dec: -69.5, fov: 0.3, zoomTo: 60 },
  { id: 'cosmos-zoom-in', label: 'COSMOS zoom in 30° → 0.2°', ra: 150.1, dec: 2.2, fov: 30, zoomTo: 0.2 },
  { id: 'img-zoom-in', label: 'Imagery 052m38 zoom in 3° → 0.03°', ra: 50.6738, dec: -37.2083, fov: 3, zoomTo: 0.03 },
  { id: 'img-pan', label: 'Imagery 052m38 pan at 0.2°', ra: 50.6738, dec: -37.2083, fov: 0.2, pan: { dx: 700, dy: 250 } },
]

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const pct = (a, q) => (a.length ? a[Math.min(a.length - 1, Math.floor(q * a.length))] : NaN)

function frameStats(times) {
  const d = []
  for (let i = 1; i < times.length; i++) d.push(times[i] - times[i - 1])
  const s = [...d].sort((a, b) => a - b)
  return {
    frames: d.length,
    p50: +pct(s, 0.5).toFixed(1),
    p95: +pct(s, 0.95).toFixed(1),
    max: +(s.at(-1) ?? NaN).toFixed(1),
    over33: +((100 * d.filter((x) => x > 33.4).length) / Math.max(1, d.length)).toFixed(1),
    over50: +((100 * d.filter((x) => x > 50).length) / Math.max(1, d.length)).toFixed(1),
    fps: +((1000 * d.length) / Math.max(1, times.at(-1) - times[0])).toFixed(1),
  }
}

function category(cf) {
  const u = cf.url || ''
  const f = cf.functionName || ''
  if (f === '(idle)') return 'idle'
  if (f === '(garbage collector)') return 'gc'
  if (f === '(program)') return 'native'
  if (u.startsWith('wasm://') || /^wasm-function|^\$/.test(f)) return 'aladin_wasm'
  if (u.includes('aladin')) return 'aladin_js'
  if (u.includes('/src/')) return 'app'
  return 'other_js'
}

function cpuSummary(profile) {
  const byId = new Map(profile.nodes.map((n) => [n.id, n]))
  const self = new Map()
  for (let i = 0; i < profile.samples.length; i++) {
    const dt = (profile.timeDeltas[i] ?? 0) / 1000
    self.set(profile.samples[i], (self.get(profile.samples[i]) ?? 0) + dt)
  }
  const cats = {}
  const fns = new Map()
  for (const [id, ms] of self) {
    const cf = byId.get(id).callFrame
    const c = category(cf)
    cats[c] = (cats[c] ?? 0) + ms
    if (c === 'idle') continue
    const key = `${cf.functionName || '(anonymous)'} @ ${(cf.url || '').split('/').pop()}:${cf.lineNumber + 1}`
    fns.set(key, (fns.get(key) ?? 0) + ms)
  }
  const total = Object.entries(cats).filter(([k]) => k !== 'idle').reduce((s, [, v]) => s + v, 0)
  return {
    busy_ms: Math.round(total),
    by_category_ms: Object.fromEntries(Object.entries(cats).map(([k, v]) => [k, Math.round(v)])),
    top: [...fns.entries()].sort((a, b) => b[1] - a[1]).slice(0, 12).map(([k, v]) => [k, Math.round(v)]),
  }
}

/** What runs inside main-thread tasks over 50 ms: direct children by name (+ function, event type), summed. */
function traceSummary(ev) {
  const x = ev.filter((e) => e.ph === 'X' && e.dur)
  const tasks = x.filter((e) => (e.name === 'RunTask' || e.name === 'ThreadControllerImpl::RunTask') && e.dur > 50000)
  const agg = new Map()
  let longMs = 0
  for (const t of tasks) {
    longMs += t.dur / 1000
    for (const e of x) {
      if (e === t || e.tid !== t.tid || e.ts < t.ts || e.ts + e.dur > t.ts + t.dur || e.dur < 2000) continue
      if (!['FunctionCall', 'FireAnimationFrame', 'EventDispatch', 'TimerFire', 'GPUTask', 'MajorGC', 'MinorGC', 'Decode Image', 'Paint', 'Layout', 'ParseHTML', 'EvaluateScript', 'v8.compile', 'ResourceReceivedData', 'Commit', 'RasterTask'].includes(e.name)) continue
      const d = e.args?.data ?? {}
      const k = `${e.name}${d.type ? ' ' + d.type : ''}${d.functionName ? ' ' + d.functionName + ' @' + (d.url || '').split('/').pop().split('?')[0] + ':' + d.lineNumber : ''}`
      agg.set(k, (agg.get(k) ?? 0) + e.dur / 1000)
    }
  }
  // the longest task: its events over 5 ms, in time order (what blocked the page longest)
  const worst = tasks.sort((a, b) => b.dur - a.dur)[0]
  const worstEvents = worst
    ? x
        .filter((e) => e !== worst && e.tid === worst.tid && e.ts >= worst.ts && e.ts + e.dur <= worst.ts + worst.dur && e.dur > 5000)
        .sort((a, b) => a.ts - b.ts)
        .slice(0, 25)
        .map((e) => [Math.round((e.ts - worst.ts) / 1000), Math.round(e.dur / 1000), e.name, e.args?.data?.functionName ?? '', `${(e.args?.data?.url ?? '').split('/').pop().split('?')[0]}:${e.args?.data?.lineNumber ?? ''}`])
    : []
  return {
    long_tasks: tasks.length,
    long_ms: Math.round(longMs),
    inside: [...agg].sort((a, b) => b[1] - a[1]).slice(0, 10).map(([k, v]) => [k, Math.round(v)]),
    worst_ms: worst ? Math.round(worst.dur / 1000) : 0,
    worst_events: worstEvents, // [start ms in task, duration ms, name, function, file:line]
  }
}

async function setVariant(page, want) {
  for (const [id, on] of Object.entries(want)) {
    const cur = await page.$eval(`#${id}`, (e) => e.checked).catch(() => null)
    // element.click(): the check boxes can be in a hidden sidebar tab, where a mouse click cannot reach them
    if (cur !== null && cur !== on) await page.$eval(`#${id}`, (e) => e.click())
  }
  await sleep(300)
}

async function view(page) {
  return page.evaluate(() => ({ fov: window.aladin.getFov()[0], radec: window.aladin.getRaDec() }))
}

async function runScenario(page, cdp, sc) {
  await page.evaluate(({ ra, dec, fov }) => {
    window.aladin.gotoRaDec(ra, dec)
    window.aladin.setFoV(fov)
  }, sc)
  await sleep(2500) // tiles of the start view load and settle
  await page.evaluate(() => {
    window.__prof = { frames: [], long: [], run: true }
    const f = (t) => {
      if (!window.__prof.run) return
      window.__prof.frames.push(t)
      requestAnimationFrame(f)
    }
    requestAnimationFrame(f)
    window.__profObs?.disconnect()
    window.__profObs = new PerformanceObserver((l) => {
      for (const e of l.getEntries()) window.__prof.long.push(Math.round(e.duration))
    })
    window.__profObs.observe({ type: 'longtask' })
  })
  const traceFile = join(tmpdir(), `skymap-trace-${process.pid}.json`)
  if (TRACE) await page.tracing.start({ path: traceFile, categories: ['devtools.timeline', 'v8.execute', 'disabled-by-default-devtools.timeline'] })
  if (PROF) await cdp.send('Profiler.start')
  const t0 = Date.now()
  const cx = 400 + (W - 400) / 2 // the panel is 400 px wide; the sky is to its right
  const cy = H / 2
  await page.mouse.move(cx, cy)
  let steps = 0
  if (sc.zoomTo) {
    // trackpad-like wheel: small deltas every frame, as a pinch or a fast two-finger scroll
    const zin = sc.zoomTo < sc.fov
    for (; steps < 600; steps++) {
      await page.mouse.wheel({ deltaY: zin ? -40 : 40 })
      await sleep(16)
      if (steps % 10 === 9) {
        const { fov } = await view(page)
        if (zin ? fov <= sc.zoomTo : fov >= sc.zoomTo) break
      }
    }
  } else if (sc.pan) {
    await page.mouse.down()
    const n = 90
    for (; steps < n; steps++) {
      await page.mouse.move(cx - (sc.pan.dx * (steps + 1)) / n, cy - (sc.pan.dy * (steps + 1)) / n)
      await sleep(16)
    }
    await page.mouse.up()
  }
  const t_input = Date.now() - t0
  await sleep(1200) // inertia and tile loads after the last input
  const t_stop = Date.now()
  const profile = PROF ? (await cdp.send('Profiler.stop')).profile : { nodes: [], samples: [], timeDeltas: [] }
  const stop_ms = Date.now() - t_stop
  const res = await page.evaluate(() => {
    window.__prof.run = false
    return { frames: window.__prof.frames, long: window.__prof.long }
  })
  const end = await view(page)
  let trace = null
  if (TRACE) {
    await page.tracing.stop()
    trace = traceSummary(JSON.parse(readFileSync(traceFile, 'utf8')).traceEvents ?? [])
    rmSync(traceFile, { force: true })
  }
  return {
    id: sc.id,
    label: sc.label,
    input_ms: t_input,
    profiler_stop_ms: stop_ms,
    input_events: steps,
    end_fov: +end.fov.toFixed(3),
    ...frameStats(res.frames),
    long_tasks: res.long.length,
    long_ms: res.long.reduce((a, b) => a + b, 0),
    long_max: Math.max(0, ...res.long),
    cpu: cpuSummary(profile),
    ...(trace ? { trace } : {}),
    polys: await page.evaluate(() => { const l = window.__skyPolysLog ?? []; window.__skyPolysLog = []; return l }),
  }
}

async function main() {
  const variants = (args.variants ?? 'legacy,all,nopoly,nomoc,bare').split(',')
  const only = args.only ? new Set(args.only.split(',')) : null
  const browser = await puppeteer.launch({
    executablePath: CHROME,
    headless: true,
    protocolTimeout: 600000,
    args: ['--use-angle=metal', '--ignore-gpu-blocklist', `--window-size=${W},${H}`],
  })
  const out = { url: URL0, date: new Date().toISOString(), viewport: [W, H], variants: {} }
  for (const v of variants) {
    const page = await browser.newPage()
    await page.setViewport({ width: W, height: H })
    const gl = await page.evaluate(() => {
      const g = document.createElement('canvas').getContext('webgl2')
      return g.getParameter(g.getExtension('WEBGL_debug_renderer_info').UNMASKED_RENDERER_WEBGL)
    })
    out.renderer = gl
    const cdp = await page.createCDPSession()
    if (PROF) {
      await cdp.send('Profiler.enable')
      await cdp.send('Profiler.setSamplingInterval', { interval: 1000 })
    }
    const tLoad = Date.now()
    const u = new URL(URL0)
    if (VARIANT_QUERY[v]) u.search = VARIANT_QUERY[v]
    await page.goto(u.toString(), { waitUntil: 'domcontentloaded' })
    await page.waitForFunction(() => window.aladin && window.__skyPerf?.catalogs !== undefined, { timeout: 60000 })
    const load_ms = Date.now() - tLoad
    await setVariant(page, VARIANTS[v])
    const rows = []
    for (const sc of SCENARIOS) {
      if (only && !only.has(sc.id)) continue
      const r = await runScenario(page, cdp, sc)
      rows.push(r)
      process.stderr.write(`${v.padEnd(7)} ${r.id.padEnd(15)} p50 ${r.p50} p95 ${r.p95} max ${r.max} >33ms ${r.over33}% long ${r.long_ms} ms busy ${r.cpu.busy_ms} ms polys ${(r.polys ?? []).map((p) => `${p.fov}°:${p.polygons}`).join(' ')}\n`)
    }
    const skyPerf = await page.evaluate(() => window.__skyPerf)
    out.variants[v] = { load_ms, skyPerf, scenarios: rows }
    await page.close()
  }
  await browser.close()

  const dir = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '.profile')
  mkdirSync(dir, { recursive: true })
  const file = join(dir, `nav-${out.date.replace(/[:.]/g, '-')}.json`)
  writeFileSync(file, JSON.stringify(out, null, 1))

  console.log(`Renderer: ${out.renderer}. Viewport ${W} x ${H}. ${URL0}\n`)
  console.log('| Variant | Scenario | Frames | p50 ms | p95 ms | max ms | >33 ms | >50 ms | Long tasks (ms, max) | CPU busy ms | WASM | Aladin JS | App | Other JS | GC | Native |')
  console.log('|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|')
  for (const [v, d] of Object.entries(out.variants)) {
    for (const r of d.scenarios) {
      const c = r.cpu.by_category_ms
      console.log(`| ${v} | ${r.id} | ${r.frames} | ${r.p50} | ${r.p95} | ${r.max} | ${r.over33}% | ${r.over50}% | ${r.long_tasks} (${r.long_ms}, ${r.long_max}) | ${r.cpu.busy_ms} | ${c.aladin_wasm ?? 0} | ${c.aladin_js ?? 0} | ${c.app ?? 0} | ${c.other_js ?? 0} | ${c.gc ?? 0} | ${c.native ?? 0} |`)
    }
  }
  console.log(`\nFull results with the top functions per scenario: ${file}`)
}

main().catch((e) => {
  console.error(e)
  process.exit(1)
})
