# Colour and stretch profiles

The reference implementation is `src/roman_pipeline/profile_core.py`
(numpy and CuPy, one code). The A100 render daemon uses it for the skybox PNGs.
A WebGL2 shader in the sky-map app must use the formulas below, so that the
live preview and the server export agree. Tests: `tests/test_profiles.py`.

## Purpose

A profile is a display transform. It does not change the data. Measurements
use the calibrated arrays. Use fixed presets for scientific inspection; a
saved view must store its profile JSON.

| Preset | Mode | Use |
|---|---|---|
| `ratio` | rgb | Physical colour: f_nu ratios (MJy/sr), one common scale. Green-yellow for old stars. |
| `lens` | rgb | Fixed white point (NGC 1316 light is neutral), saturation 1.6, PSF-matched: blue arcs against red early-type galaxies. |
| `core` | rgb | Fixed white point, high dynamic range (q 30, normalised at the 99.995th percentile), PSF-matched: cores, dust lanes, bars, nuclei. |
| `lsb` | gray | Inverse-variance sum of the bands, Gaussian smoothing 2 px, deep asinh: shells, streams, faint dwarfs, intracluster light. |
| `detection` | chi | Chi detection image over the bands. |

Mode rgb takes 3 filters or 1 filter. With 1 filter the three channels are equal:
a gray image with the black point and asinh stretch of the preset (for example a
JWST box where only one filter has data).

`GET /profiles?filters=F213,F158,F062` returns the presets with resolved
weights and the PSF table.

## API

- `GET /skybox?...&profile=<preset>` or `&profile_json=<url-encoded JSON>`.
  A JSON profile can name a base preset: `{"base": "lens", "saturation": 2.0}`.
- `&bands=true`: the result also has `bands_url` (`/files/<key>_bands.bin`) and
  `result.bands` (metadata below). The PNG uses the same bands.
- The profile is part of the cache key.

## Band data for the shader

`<key>_bands.bin`: little-endian float16, shape `[n_bands, H, W]` as in
`result.bands.shape`, band order = `result.bands.filters` (red, green, blue for
3 bands). Row 0 = north, column 0 = east (left). NaN = no data. Units MJy/sr.
The bands are sky-matched between skycells, small holes are filled, and they
are PSF-matched when the profile has `psf_match: true` (then a profile change
of `psf_match` needs a new server request).

`result.bands.stats` = `[[sky_k, sigma_k], ...]` per band: the median and
standard deviation after 5 iterations of 3-sigma clipping, computed by the
server on these display bands. The shader uses these values; it does not
compute its own.

Size: 3 bands at 2560 x 1440 = 22 MB. Request a box whose pixel size matches the
viewport (`scale = width_arcmin * 60 / viewport_px`).

## Formulas

Notation: b_k = band value, (s_k, sigma_k) = stats, k over bands in the order
given. All operations per pixel unless stated.

### Mode rgb (3 bands)

1. Weights: w_k = profile.weights[filter_k] (default 1); then w_k = w_k / mean(w).
2. ref = median(sigma_0, sigma_1, sigma_2) (for 3 values: the middle one).
3. x_k = w_k * (b_k - s_k - black_sigma * sigma_k) / ref.
4. Partial pixels: if some x_k are NaN and some are finite, each NaN x_k
   becomes max(finite x_k). Then every remaining NaN becomes 0.
5. I = (x_0 + x_1 + x_2) / 3.
6. If I <= 0: y_k = 0. Else F = asinh(q * I / stretch_sigma) / (q * I);
   y_k = x_k * F.
7. If `max_percentile` is set: Ip = that percentile of I over the pixels with
   I > 0 (the server uses up to 4 million samples; the shader may compute Ip in
   JS from a subsample); Bp = asinh(q * Ip / stretch_sigma) / q;
   y_k = y_k / Bp.
8. m = max(y_0, y_1, y_2); if m > 1: y_k = y_k / m.
9. If saturation != 1: L = mean(y); y_k = L + saturation * (y_k - L).
10. y_k = clamp(y_k, 0, 1).
11. If gamma != 1: y_k = y_k ^ (1 / gamma).
12. Output = round(255 * y_k). Alpha = 255 where any band has data, else 0.

### Mode gray

1. iv_k = 1 / sigma_k^2.
2. G = sum_k (b_k - s_k) * iv_k / sum_k (iv_k where b_k is finite); NaN if no band.
3. If smooth_px > 0: NaN-aware Gaussian (normalised convolution) with sigma =
   smooth_px output pixels, truncated at 4 sigma.
4. (s_G, sigma_G) = clipped stats of G (as above), lo = s_G + black_sigma * sigma_G,
   soft = softening_sigma * sigma_G, hi = percentile max_percentile of G.
5. v = asinh((G - lo) / soft) / asinh((hi - lo) / soft), clamp to [0, 1], NaN -> 0.
6. Gamma as in rgb; output v in R, G and B.

Note: steps 3–4 need the whole image. The shader can do the smoothing as a
two-pass separable blur; it must get s_G, sigma_G and hi from a JS pass over a
subsample, or ask the server (to do: a `gray_stats` field in `result.bands`).

### Mode chi

1. t_k = max(b_k - s_k, 0) / sigma_k (NaN where b_k is NaN).
2. C = sqrt(sum_k t_k^2) over finite t_k; NaN if none.
3. lo = black_sigma (sigma units), soft = softening_sigma, hi = percentile
   max_percentile of C; then as gray step 5.

## PSF matching

Gaussian kernels to the PSF of the reddest band in use. Core FWHM on L3
coadds, measured 2026-12-08 on program 1060 (Gaussian fits to 48, 62, 78
stars): F062 0.158", F158 0.183", F213 0.212". Other filters are interpolated
in wavelength and are not measured. Kernel sigma (output px) =
sqrt(target^2 - own^2) / 2.3548 / scale. The kernels match the core width only;
wings and diffraction spikes are not matched.

## Limits

- Band stats come from the box. In a box filled by a large galaxy, "sky" is
  the halo level, so the brightness scale changes with the box. The colour
  weights are fixed, so colours stay comparable.
- The white point (NGC 1316 light in program 1060) is one choice. It is
  documented in `profile_core._WHITE_NGC1316`. It applies to Roman bands only.
  JWST bands (`profile_core.JWST_FILTER_WL`) use a flat f_nu white point (all
  weights 1): the NGC 1316 light, extended to 4.4 um, makes every galaxy at
  z > 0.5 red. JWST PSF widths come from the JDox tables (`_PSF_JWST`), not
  from measurements.
- GPU mosaics (`rp mosaic --gpu --profile <preset>`) use the same profiles. The
  worker works in blocks of rows; the global values (band stats after PSF
  matching, the rgb normalisation intensity, the gray/chi limits) come from a
  first pass over sampled blocks, so they agree with a whole-image render to
  within the sampling.
