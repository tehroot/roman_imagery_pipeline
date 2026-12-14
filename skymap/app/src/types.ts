import type { CatObject } from './objects'
import type { SharedRender } from './gallery'
import type { RenderableCell } from './skybox'

export type Ring = [number, number][]

export interface RomanVisit {
  id: string
  program: number
  title: string
  filters: string[]
  types: string[]
  t0: string
  t1: string
  n_exp: number
  n_det: number
  area_deg2: number
  ra: number
  dec: number
  /** Convex hull of all detector outlines (data builds since 2026-12-11). */
  hull?: Ring
  /** Detector outlines: in older data builds, or after loadRomanRings (roman_rings.json). */
  rings?: Ring[]
}

export interface JwstVisit {
  id: string
  program: number
  observation: number
  visit: number
  target: string
  title: string
  instruments: string[]
  filters: string[]
  t0: string
  t1: string
  n_exp: number
  area_deg2: number
  ra: number
  dec: number
  recent: boolean
  rings: Ring[]
}

/** JWST visits of one program in one area (centres linked within link_deg), drawn as one union outline. */
export interface JwstGroup {
  id: string
  program: number
  title: string
  /** Visits in the group. */
  n: number
  t0: string
  /** The newest visit end: the draw order and the colour (year) follow it. */
  t1: string
  year: number
  recent: boolean
  instruments: string[]
  targets: string[]
  ra: number
  dec: number
  /** Visit ids, newest first. */
  visits: string[]
  rings: Ring[]
}

/** jwst_groups.json: groups of all visits, and of the visits since 2026-09-01 only; each list oldest first. */
export interface JwstGroupData {
  generated: string
  link_deg: number
  all: JwstGroup[]
  recent: JwstGroup[]
}

/** The part of one JWST visit that Roman visits of one field cluster cover. */
export interface Overlap {
  id: string
  jwst: string
  jwst_program: number
  jwst_target: string
  jwst_instruments: string[]
  jwst_t0: string
  roman_programs: number[]
  roman_visits: number
  roman_example: string
  roman_filters: string[]
  roman_t0: string
  roman_t1: string
  area_arcmin2: number
  ra: number
  dec: number
  rings: Ring[]
}

export interface OverlapGroup {
  roman_program: number
  roman_title: string
  jwst_program: number
  jwst_targets: string[]
  pairs: number
  roman_visits: number
  jwst_visits: number
  roman_dates: [string, string]
  jwst_dates: [string, string]
}

export interface ScheduleVisit {
  visit_id: string
  program: number
  observation: number
  visit: number
  pcs_mode: string
  visit_type: string
  start: string
  end: string
  duration_s: number
  instrument: string
  parallels: string[]
  target: string
  category: string
  keywords: string
  ra: number | null
  dec: number | null
  coord_source: string
}

export interface Schedule {
  generated: string
  source_files: string[]
  visits: ScheduleVisit[]
}

export interface Meta {
  generated: string
  roman: {
    detector_rows: number
    sky_visits: number
    programs: number
    latest_exposure: {
      fileSetName: string
      program: number
      program_title: string
      exposure_type: string
      optical_element: string
      exposure_start_time: string
    }
    latest_sky_visit: RomanVisit | null
    moc_area_deg2: number
  }
  jwst: {
    rows_recent: number
    rows_near_roman: number
    visits: number
    visits_recent: number
    latest_exposure: string | null
    moc_area_deg2: number
  }
  overlap: {
    pairs: number
    roman_visits: number
    jwst_visits: number
    regions: number
    program_pairs: number
    roman_programs: number[]
    jwst_programs: number[]
    moc_area_deg2: number
  }
  jwst_rows_without_footprint: number
  sources: Record<string, unknown>
  moc_depth: number
}

/** One HiPS tile set made by the local pipeline (src/roman_pipeline/hips.py, record hips.json). */
export interface RomanProduct {
  id: string
  title: string
  /** Directory of the HiPS, relative to the products base URL. */
  path: string
  kind: string
  program: number
  filters: string[]
  rgb: boolean
  balance?: string | null
  /** Display profile of the mosaic (pipeline docs/profiles.md), e.g. core, lsb. */
  profile_name?: string
  binning?: number
  region?: string
  n_cells?: number
  ra: number
  dec: number
  fov_deg: number
  /** Image corners (RA, Dec), order: south-east, south-west, north-west, north-east of the unflipped array. */
  corners: [number, number][]
  hips_order: number
  hips_order_min: number
  hips_pixel_arcsec: number
  image_pixel_arcsec: number
  image_shape: [number, number]
  tiles: number
  area_deg2: number
  format: string
  built: string
  description?: string
}

export interface ProductIndex {
  /** Absolute or page-relative URL of the HiPS root (index.json and one directory per product). */
  base: string
  generated: string | null
  products: RomanProduct[]
  /** Why the index did not load, if it did not. */
  error: string | null
}

export interface SkyData {
  meta: Meta
  roman: RomanVisit[]
  jwst: JwstVisit[]
  overlaps: Overlap[]
  groups: OverlapGroup[]
  schedule: Schedule
  mocs: { roman: object; jwst: object; overlap: object }
  /** Revisit depth maps (depth_moc.json); null when the file is missing (older data builds). */
  depth: DepthData | null
  /** JWST visits grouped by program and area (jwst_groups.json); null when the file is missing. */
  jwstGroups: JwstGroupData | null
  /**
   * Files that load at their first use (loadDeferred in data.ts): `jwst` (jwst_visits.json) and `overlaps`
   * (overlaps.json, overlap_groups.json). Until then their arrays are empty.
   */
  loaded: { jwst: boolean; overlaps: boolean }
  imagery: ProductIndex
  constellations: { lines: [number, number][][]; names: { id: string; name: string; rank: number; ra: number; dec: number }[] }
}

/** count: entries that share the clicked outline (repeat visits of one field); item is the newest. */
/** One visit-count band of the revisit depth: a MOC of the cells with min..max visits (max null: no upper end). */
export interface DepthBand {
  min: number
  max: number | null
  cells: number
  moc: object
}
export interface DepthSet {
  order: number
  cells: number
  max: number
  bands: DepthBand[]
}
export interface DepthData {
  generated: string
  rule: string
  roman: DepthSet
  jwst: DepthSet
}

export type Selection =
  | { kind: 'roman'; item: RomanVisit; count?: number }
  | { kind: 'jwst'; item: JwstVisit; count?: number }
  | { kind: 'jwstGroup'; item: JwstGroup; count?: number }
  | { kind: 'overlap'; item: Overlap; count?: number }
  | { kind: 'schedule'; item: ScheduleVisit }
  | { kind: 'product'; item: RomanProduct }
  | { kind: 'skycell'; item: RenderableCell }
  | { kind: 'object'; item: CatObject }
  /** A render from the shared catalogue (/data/catalog/renders.json). */
  | { kind: 'shared'; item: SharedRender }
  /** The visits whose outlines contain a clicked position (revisit depth layer), newest first. */
  | { kind: 'depth'; item: { ra: number; dec: number; roman: RomanVisit[]; jwst: JwstVisit[] } }
  /** A registry target (src/targets.ts): opens the target panel, not the selection card. */
  | { kind: 'target'; item: { id: string } }
  /** A row of a candidate release (src/candidates.ts): opens the candidate panel. */
  | { kind: 'candidate'; item: { release: string; rank: number } }
  | null

export interface Layers {
  romanMoc: boolean
  jwstMoc: boolean
  overlapMoc: boolean
  romanFoot: boolean
  jwstFoot: boolean
  overlapFoot: boolean
  schedule: boolean
  jwstAllTime: boolean
  /** JWST visits as one outline per program and area, coloured by year, the newest on top. */
  jwstGroup: boolean
  constellations: boolean
  /** Pipeline imagery (HiPS) layers and their outlines. */
  imagery: boolean
  /** Roman L3 skycells that the render API knows, coloured by render state. */
  renderable: boolean
  /** Catalogued objects (OpenNGC, bright stars) in the view, below OBJ_MAX_FOV. */
  objects: boolean
  /** Revisit depth: visit-count bands in place of the Roman and JWST coverage fills. */
  depth: boolean
  /** The shared renders of all visitors and members: an outline and a marker each. */
  shared: boolean
}
