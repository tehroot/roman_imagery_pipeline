// Colours of the revisit depth layer (SkyView map, App legend).

/**
 * Revisit depth, one ordinal ramp per telescope, dim to bright for the visit-count bands 1, 2-5, 6-20, 21-100, >100
 * (depth_moc.json). Validated on the app background #070b14 (dataviz validate_palette.js --ordinal --mode dark):
 * monotone lightness, visible steps, the dimmest step at 2.9:1 (Roman) and 2.7:1 (JWST).
 */
export const DEPTH_COLORS = {
  roman: ['#8a4a12', '#b8631a', '#e07f22', '#ffa640', '#ffd38a'],
  jwst: ['#135a86', '#1f7fb5', '#2ea3dd', '#4fc8ff', '#a8e6ff'],
}

/** JWST groups by the year of their newest visit: 2022 (dim) to 2026 and later (bright). The same validated JWST ramp. */
export const GROUP_YEARS = [2022, 2023, 2024, 2025, 2026]
export const groupYearColor = (year: number) => DEPTH_COLORS.jwst[Math.max(0, Math.min(GROUP_YEARS.length - 1, year - GROUP_YEARS[0]))]
