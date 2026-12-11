// Entry: start the footprint data download at once, then load the app code. Before 2026-12-11 the data download
// started only after the whole app code (about 3 MB) had loaded; on a 5 Mbit/s link that was 2.8 s later.
// Fonts from the build (SIL Open Font License), not from a font CDN: no third-party request, and the CSP needs no font host.
import '@fontsource/inter/400.css'
import '@fontsource/inter/500.css'
import '@fontsource/inter/600.css'
import '@fontsource/space-grotesk/500.css'
import '@fontsource/space-grotesk/600.css'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import './index.css'
import { completeCallback, isCallback } from './auth'
import { loadSkyData } from './data'

loadSkyData().catch(() => {}) // the app shows the error when it takes the same promise
// A return from the member login pages (?code=…&state=…): finish it first, so the app reads the restored view
// (#ra=…) and a clean address. Other loads start the app at once.
if (isCallback()) void completeCallback().finally(() => import('./boot.tsx'))
else import('./boot.tsx')
