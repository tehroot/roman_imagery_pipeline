// Builds the skycell state maps (MOC JSON) off the main thread. In: { id, order, sets: { name: packed rings } }.
// Out: { id, ms, mocs: { name: MOC JSON } }.
import { ringsMocPacked } from './healpix'

self.onmessage = (e: MessageEvent<{ id: number; order: number; sets: Record<string, Float64Array> }>) => {
  const t = performance.now()
  const mocs: Record<string, Record<string, number[]>> = {}
  for (const [k, buf] of Object.entries(e.data.sets)) mocs[k] = ringsMocPacked(buf, e.data.order)
  self.postMessage({ id: e.data.id, ms: Math.round(performance.now() - t), mocs })
}
