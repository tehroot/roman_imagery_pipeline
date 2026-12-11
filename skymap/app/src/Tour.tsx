// Guided tour: a few short steps, each with a ring around one part of the app and a card beside it. Some steps open a
// panel tab or move the map. A step whose part is not on the page (for example the render bar while public renders
// are closed) is left out. No library: the steps are data, the placement is a few lines.

import { useEffect, useLayoutEffect, useRef, useState } from 'react'

export interface TourStep {
  /** CSS selector of the part the step is about; null: the card shows in the middle of the map. */
  target: string | null
  title: string
  text: string
  /** Before the step: open this panel tab, move the map. */
  tab?: string
  view?: { ra: number; dec: number; fov: number }
  /** Leave the step out when this is false at the start of the tour. */
  when?: boolean
}

interface Box {
  top: number
  left: number
  width: number
  height: number
}

const CARD_W = 320
const GAP = 12

/** Card position beside the target: right, left, below or above, the first that fits; clamped to the window. */
function place(t: Box | null, cardH: number): { top: number; left: number } {
  const W = window.innerWidth
  const H = window.innerHeight
  const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, v))
  if (!t) return { top: clamp(H / 2 - cardH / 2, 8, H - cardH - 8), left: clamp(W / 2 - CARD_W / 2 + 200, 8, W - CARD_W - 8) }
  const midY = clamp(t.top + t.height / 2 - cardH / 2, 8, H - cardH - 8)
  const midX = clamp(t.left + t.width / 2 - CARD_W / 2, 8, W - CARD_W - 8)
  if (t.left + t.width + GAP + CARD_W <= W - 8) return { top: midY, left: t.left + t.width + GAP }
  if (t.left - GAP - CARD_W >= 8) return { top: midY, left: t.left - GAP - CARD_W }
  if (t.top + t.height + GAP + cardH <= H - 8) return { top: t.top + t.height + GAP, left: midX }
  return { top: clamp(t.top - GAP - cardH, 8, H - cardH - 8), left: midX }
}

export function Tour({ steps, onClose, openTab, goto }: { steps: TourStep[]; onClose: () => void; openTab: (tab: string) => void; goto: (ra: number, dec: number, fov: number) => void }) {
  // the steps of this run: fixed at the start (a part that appears later does not change the count)
  const [list] = useState(() => steps.filter((s) => s.when !== false))
  const [i, setI] = useState(0)
  const [box, setBox] = useState<Box | null>(null)
  const [cardH, setCardH] = useState(180)
  const card = useRef<HTMLDivElement>(null)
  const step = list[i]

  // the step's tab and map view, then the target's box (after the tab has drawn)
  useEffect(() => {
    if (!step) return
    if (step.tab) openTab(step.tab)
    if (step.view) goto(step.view.ra, step.view.dec, step.view.fov)
    const read = () => {
      const el = step.target ? document.querySelector(step.target) : null
      if (!el) return setBox(null)
      const r = el.getBoundingClientRect()
      setBox({ top: r.top, left: r.left, width: r.width, height: r.height })
    }
    // bring the part into view first (the panel can be scrolled), then measure it
    let f = requestAnimationFrame(() => {
      const el = step.target ? document.querySelector(step.target) : null
      el?.scrollIntoView?.({ block: 'nearest' })
      f = requestAnimationFrame(read)
    })
    window.addEventListener('resize', read)
    return () => {
      cancelAnimationFrame(f)
      window.removeEventListener('resize', read)
    }
  }, [step, openTab, goto])

  useLayoutEffect(() => {
    if (card.current) setCardH(card.current.offsetHeight)
  }, [i, box])

  useEffect(() => {
    card.current?.focus()
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
      else if (e.key === 'ArrowRight') setI((n) => Math.min(list.length - 1, n + 1))
      else if (e.key === 'ArrowLeft') setI((n) => Math.max(0, n - 1))
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [list.length, onClose])

  if (!step) return null
  const pos = place(box, cardH)
  const last = i === list.length - 1
  return (
    <>
      {box && <div className="tour-ring" style={{ top: box.top - 4, left: box.left - 4, width: box.width + 8, height: box.height + 8 }} aria-hidden="true" />}
      <div ref={card} className="tour-card" role="dialog" aria-modal="false" aria-label={`Tour, step ${i + 1} of ${list.length}: ${step.title}`} tabIndex={-1} style={{ top: pos.top, left: pos.left, width: CARD_W }}>
        <div className="sel-head">
          <h3>{step.title}</h3>
          <button className="icon-btn" onClick={onClose} aria-label="Close the tour">
            ×
          </button>
        </div>
        <p>{step.text}</p>
        <div className="tour-foot">
          <span className="fine">
            {i + 1} of {list.length}
          </span>
          <span className="sel-actions">
            {i > 0 && (
              <button className="action" onClick={() => setI(i - 1)}>
                Back
              </button>
            )}
            <button className="action" onClick={() => (last ? onClose() : setI(i + 1))}>
              {last ? 'Done' : 'Next'}
            </button>
          </span>
        </div>
      </div>
    </>
  )
}
