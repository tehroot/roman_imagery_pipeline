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
