# Automated classification: design

Status: DRAFT, revision 5 (2026-12-14). Revision 5: C6, the public candidate list (section 9.2). Revision 4.1: P1-9 decided (contrast 0.02, det-2.1), the star rule P1-10 (star-2), gate-2 accepted. Revision 4 (2026-12-13): pilot P0 and the pilot-scale P1 steps are done on 30 skycells (section 13.1); the owner decisions P1-1 to P1-9 (section 2); detection version det-2 with deblending (section 5); cutout spec cut-1 values (section 6); the encoder input and the ranking (section 7); the label gate (section 10.1). Revision 3: C1, C4, and the Roman reference set (section 10.1, K6). Revision 2: scope K5 (novel and interesting objects only; no general morphology). The sweep (P1 at survey scale) is not built. No session builds anything until the owner gives the go.

Related: `docs/targets-design.md` (the target registry: section 4.2 candidate catalog, section 5 vocabulary, section 5.4 classifier scores).

## 1. Goal and limits

The classifier finds novel and interesting objects in Roman WFI imagery automatically, as the survey data arrives (science operations from 2027-01-01). It gives each object a set of scores. People review the best candidates. A person makes a target from a candidate.

Limits:

- Scope (K5): no general galaxy morphology. Galaxy Zoo: Roman (launched 2026-12-08, NASA Roman Wide Field Imaging Team grant, Zoobot planned) does that. This classifier looks only for unusual objects, interacting systems, faint tidal structure, objects that the STScI catalogue misses, and artefacts (as false-positive filter).
- A score is not a classification by a person and not a confirmation. A candidate is at most `candidate` confidence (targets-design section 5.3) until a person or a measurement supports more.
- A score never changes a label that a person gave (targets-design section 5.4).
- Every finding keeps the address of its source data, so that the data can be fetched again for a detailed analysis (owner rule, K1).

## 2. Owner decisions

| # | Decision | Answer | Date |
|---|---|---|---|
| C2 | Compute | The RTX A4500 (20 GB) in big-dumb, used only for this, as a start | 2026-12-12 |
| C3 | Who vets candidates | The public is the goal (section 9) | 2026-12-12 |
| K1 | Data volume | Option A: fetch, classify, delete the coadd, on our own hardware. The cutout step stays a separate module, so that it can move later to a cutout job in AWS or to a MAST cutout service. Every object and every finding records its skycell and the product provenance. | 2026-12-12 |
| K2 | Object list | Our GPU detection (`rp gpu-detect`), with a per-object cross-match to the STScI L4 catalogue (section 5) | 2026-12-12 |
| K3 | Filters | F158 is the base input for every object (it is in every HLWAS tier). A colour head (F106/F129/F158) only where the 3 bands exist; its scores stay separate. | 2026-12-12 |
| K4 | Pilot | The normal `/tank/roman` path; 20–50 F158 skycells of program 1060 that are already on `tank` (section 13) | 2026-12-12 |
| K5 | Scope | Novel and interesting objects only. No Galaxy Zoo head and no general morphology; no use of Galaxy Zoo vote catalogues. | 2026-12-12 |
| C1 | Which classes first | In this order: anomalies, pairs and blends, tidal features (field track). Artefacts only as the false-positive filter. | 2026-12-12 |
| C4 | Candidate to target | Automatic targets only for a class whose purity the test set proves (for example above 90 % at a fixed score); all other candidates through person review. Automatic targets can be retracted (section 9.1). | 2026-12-12 |
| K6 | Reference set | A labelled Roman reference set from automatic coordinate cross-matches (Gaia DR4, SIMBAD/NED, spectroscopic surveys), plus reviewed labels and injected objects (section 10.1) | 2026-12-12 |
| C5 | Review platform | Two stages: (1) from P3, a "Candidates" list in the sky map for the owner and members; (2) a public Zooniverse project for the niche questions only if one release gives more candidates than the owner can review. Owner note: in practice the owner is the main user, so stage 2 may never be needed. | 2026-12-12 |
| P0 | Pilot go | Pilot on existing program 1060 F158 skycells; no archive deletes; nothing public; the encoder through `timm` only; GPUs by UUID | 2026-12-12 |
| P1-1 | Artefact filter before the ranking | Rule flags `edge`, `masked` (> 20 % of the box), `low_weight` (box median weight < 0.5 × the skycell median), `trail`, `saturated`; duplicates in skycell overlaps merged (section 6) | 2026-12-13 |
| P1-2 | Ranking | Stratified list: the same number of objects from each 1-mag bin (≤ 17 to 24), by anomaly percentile inside the bin. A robust z inside magnitude × size bins was tried first and failed (faint blobs fill the list). | 2026-12-13 |
| P1-3 | Overlapping sources | Our own detection with a segment map and deblending; split parents kept, children linked (section 5). Not the STScI segment maps (K2 stays). | 2026-12-13 |
| P1-4 | Labels in dense fields | Automatic gate (section 10.1); no point-like type on an extended object; person review only for the labels that remain. The gate runs for each 1-mag bin (gate-2, accepted 2026-12-14). | 2026-12-13 |
| P1-5 | Encoder input | Keep enc-1: 0–1 input, no ImageNet mean/std (section 7) | 2026-12-13 |
| P1-6 | Artefact additions | `saturated` flag and a trail search once for each skycell on a binned image (art-2) | 2026-12-13 |
| P1-7 | Known stars | Gaia DR4 stars and STScI point-like objects to AB 22 do not enter the anomaly list. Their rows and labels stay. | 2026-12-13 |
| P1-8 | Shallow areas | A soft `shallow` mark (box weight 0.5–0.75 × the skycell median), shown in the list; the objects are not removed | 2026-12-13 |
| P1-9 | Deblending contrast | A test of 0.005 / 0.01 / 0.02 / 0.05, scored by the STScI 1:1 match share and the fragment count inside large parents. Result on 30 skycells: STScI 1:1 share 85.7 / 85.2 / 84.6 / 83.3 %; children for each large parent (≥ 2,000 px) 8.5 / 5.7 / 3.6 / 1.8. **Decided: 0.02** (1.1 points less 1:1 share, 58 % fewer fragments in large parents); version det-2.1. | 2026-12-14 |
| C6 | Public candidate list | Public, read-only "Candidates" layer in the sky map from the first release, under 4 conditions: "not reviewed" text, fixed versioned releases addressed by position, credit to each catalogue, no public writes (section 9.2). Each release needs the owner's go. | 2026-12-14 |
| P1-10 | Stars that P1-7 misses (star-2) | Gaia DR4 (all sources within 6″) showed that the 5 spiked objects in the det-2 top 50 are galaxies, each with a star 4.8–7.5″ away: deblending put star and galaxy in one parent. An earlier sheet-based report called 2 of them star-centred; that was wrong. Rule: an object is a known star only when it is centred on a Gaia star, within r(G) = clip(0.5″ × 10^(0.2 (17 − G)), 0.5″, 8″); Gaia star = parallax or proper motion > 5σ, or G < 16. A soft `near_star` mark: a Gaia star with G < 20 within clip(8″ × 10^(0.2 (18 − G)), 5″, 20″); shown, never removed. All 5 objects stay ranked with `near_star`. Not chosen: removal of all objects within N px of a G < 17 star; neighbour masking in the cutouts (possible later test). Owner decision in the pipeline session. | 2026-12-14 |

## 3. What exists

| Part | State |
|---|---|
| MAST search and fetch | `rp search`, `rp fetch`; manifest `/tank/roman/state/manifest.sqlite` |
| Skycell inventory | Manifest table `inventory`: all Roman L3 skycell datasets known in MAST |
| Stage records | Manifest table `stages` (stage, input, output, status, host, seconds, info), primary key (stage, input) |
| GPU detection | `rp gpu-detect` (`gpu.py`, `gpu_worker.py`, CuPy on big-dumb): clipped-mesh background (box 128), Gaussian matched filter at the image FWHM, threshold 1.5σ, at least 5 pixels. Output `_gpucat.parquet`: x, y, ra, dec, flux, area, peak, FWHM, ellipticity, AB magnitude. Optional segment map (`save_maps`, off by default). GPUs selected by UUID. |
| STScI comparison | `analysis.py:crossmatch()` (CPU path only): match at 0.2″; keeps summary numbers only. The pilot code does the per-object cross-match. |
| Pilot code | `classify_p0.py`, `classify_encode.py`, `classify_p1.py`, `classify_p1e.py`, `classify_det2.py` (commits 6733c82, d124740, 0125a6c). Pilot scale only: no `classify` stage and no sweep. |
| Storage | `tank` ONLINE (resilver 2026-12-11, 0 errors); `tank/roman` quota 5 TB, 660 GB used (2026-12-12). big-dumb `/srv_big`: 96 % used, 43 GB free. |
| GPUs on big-dumb | 2 × A100 80 GB (unlocked CMP 170HX), 1 × RTX A4500 20 GB. `roman-render-daemon.service` holds about 0.9 GB on the A4500 and some memory on one A100 (section 11). |
| Registry | Live (T1, T1b, T2). The candidate catalog of targets-design section 4.2 is not built. |

## 4. Unit of work and the sweep

- The unit of work is one L3 skycell (4.6′ × 4.6′, 5000 × 5000 pixels at 0.055″/pixel) in F158.
- A new manifest stage `classify`. Its key is `(skycell, filter set, detection version, cutout spec version, encoder version)`.
- The sweep: a scheduled job reads `inventory`, selects the skycells with F158 coverage and no `classify` row for the current versions, and processes them in order. It can stop and continue. A done row is never processed twice.
- New data: `rp search` adds new skycells to `inventory`. The next sweep takes them.
- A new head version does not re-queue skycells (section 7: heads run on stored embeddings). A new detection, cutout, or encoder version re-queues all skycells. That is planned and rare.

Steps for one skycell:

```
C240: rp fetch F158 _coadd + _cat.parquet → /tank/roman/archive
  → big-dumb (10GbE): GPU detection (A100) → STScI cross-match
  → cutouts (section 6) → encoder + heads on the A4500 (section 7)
  → object rows + skycell summary row (section 8) → C240
  → delete the coadd (K1); keep the catalogue files and the outputs
```

## 5. Object list (K2)

Our GPU detection gives the objects. A per-object cross-match to the STScI L4 catalogue of the same skycell (match radius 0.2″) adds the external id:

| Class | Record | Use |
|---|---|---|
| Matched | our id + `stsci_id` | The STScI id is the address that other astronomers use |
| Ours only | our id, flag `ours_only` | Faint or diffuse objects that STScI missed, or false detections |
| STScI only | `stsci_id`, flag `stsci_only` | Objects that we missed. They are classified too, so that the coverage is complete. |
| Blend | 2 or more STScI sources inside one of our segments: flag `blend` | A cheap pair-candidate signal |
| Parent and child (det-2) | A split segment keeps its parent row; each child has `parent_id` | The parent keeps the pair signal; the children are the single objects |

- The cross-match moves from the summary numbers of `analysis.py` to a per-object result.
- The detection settings (threshold, minimum pixels, background box, worker version) are fixed for the sweep. They make the detection version.
- A size and brightness cut selects the objects that get a cutout: area ≥ 20 pixels and AB ≤ 24.5 (pilot).
- The top list shows one object for each family: a parent and its dominant child look alike.

Detection versions:

| Version | Rule |
|---|---|
| det-1 | `rp gpu-detect` at 1.5σ, 5 pixels, background box 128. No segment map: a segment is the circle of the same area. No deblending. A repeat run gives the same objects (1e-11 px). |
| det-2 | det-1 plus its segment map, then photutils `deblend_sources` on the matched-filter image for segments ≥ 200 pixels (32 levels, contrast 0.005). On the 30 pilot skycells: 58,910 split parents, 292,707 children; STScI matches 510k (det-1: 383k); STScI-only 74k (det-1: 173k). At contrast 0.005, large spirals split into arm and knot fragments; the contrast is now 0.02 (P1-9). |

## 6. Cutout spec, version 1

The spec is fixed and versioned. Every object row records the spec version.

| Item | Rule |
|---|---|
| Band | F158 |
| Size on the sky | Side = clip(8 r, 32, 384) native pixels, r = the radius of the circle with the segment area. The same rule for all objects, STScI-only objects included (they use the STScI size, converted to the same measure). |
| Pixels | Resampled to 224 × 224, 8-bit |
| Stretch | A **fixed** asinh stretch in MJy/sr, the same for every cutout: y = clip(asinh((I − sky)/0.01) / asinh(10/0.01), 0, 1), with one sky value (clipped median) for each skycell. No automatic stretch for each image: it makes a score depend on the neighbours. |
| Masks | NaN and pixels with weight ≤ 0 set to zero; the fraction of masked pixels goes into the row |
| Edge | A cutout that crosses the skycell edge gets the flag `edge`. The overlap with the next skycell can give a second cutout of the same object. Duplicate rule (dup-1): an object in another skycell within 0.3″ is the same object; the primary is the one in the skycell with the nearest centre. Both rows stay; the duplicate does not enter the ranking. |
| Storage | Not stored, except for candidates above the review threshold (section 9). A cutout can be made again from the coadd. |

Field track (later phase): overlapping tiles over the whole skycell, binned 4–8×, with a stretch that keeps faint light. For tidal features, cirrus and artefacts, which have no catalogue entry.

## 7. Model

```
cutout ──► encoder (pretrained, frozen) ──► embedding (stored)
                                           ├─► anomaly score
                                           ├─► heads: pairs/blends, tidal, artefact (C1)
                                           └─► nearest neighbours (similarity search)
```

- Encoder for F158: `mwalmsley/zoobot-encoder-greyscale-convnext_nano` (Hugging Face). It takes 1 channel (weight shape of `stem.0.weight`: 80, 1, 4, 4), 224 × 224 pixels, and gives a 640-value embedding. Weights: Apache-2.0. Its `config.json` says `input_size [3,224,224]`; that value comes from timm and is wrong for this model. A `-convnext_pico` variant is smaller. The encoder runs once for each object. Its output, the embedding, is stored.
- This method (a frozen pretrained encoder with a linear head) is the method of the Euclid Q1 morphology catalogue (Euclid Collaboration: Walmsley et al. 2026).
- Licence: the Zoobot code is GPL-3.0; most encoder weights are Apache-2.0. The classifier loads the weights through `timm` and does not import the Zoobot package, so that the GPL does not apply to this repo. Owner to confirm (section 15).
- Heads: small models on the embeddings. They train in minutes on the A4500. A new or retrained head scores the whole catalogue again without any image read.
- Anomaly score (primary output): from the embeddings, for objects that are not like the others. Ranked lists of the most unusual objects for each data release; review labels feed back, as in Astronomaly (Lochner & Bassett 2021). Known artefacts are removed by the artefact head before the ranking.
- Pair and blend head: starts from the `blend` flag (section 5) and close neighbours, and learns from the review labels.
- The encoder was pretrained on Galaxy Zoo labels. Here it is only a feature extractor; no Galaxy Zoo output is used.
- Encoder input (enc-1, P1-5): the cut-1 cutout as values 0–1, no ImageNet mean/std. The galaxy-datasets transforms that Zoobot uses have `normalize=False` by default; the configuration of the training run was not found. Test on 999 pilot objects: star/galaxy purity of the 10 nearest neighbours 96.6 % (0–1), 95.6 % (ImageNet mean/std), 96.3 % (Galaxy-Zoo-like stretch for each image). No variant is better.
- Anomaly score: anom-1 = standardised embeddings, 32 whitened principal components, mean distance to the 10 nearest neighbours. anom-2 = anom-1 on the clean set (no artefact flag, no duplicate, no known star), then the stratified list of P1-2.
- Before the ranking, the rule flags of P1-1, P1-6 and P1-7 remove artefacts and known stars. A trained artefact head (C1) can replace the rules later.
- Similarity search: the nearest neighbours of any object or target in embedding space. The input test shows that the anomaly ranks are stable (Spearman 0.88–0.92 between the 3 inputs) but the 10-nearest-neighbour lists are not (only about one third shared). A similarity result must therefore name its encoder and cutout versions.
- Colour head (K3): only where F106/F129/F158 exist. A 3-channel encoder (for example `mwalmsley/zoobot-encoder-euclid`, ConvNeXt nano, Apache-2.0). Its own embeddings and scores, with a `bands` field. Never mixed with the F158 scores.
- Later: fine-tune the encoder on Roman cutouts (first self-supervised on unlabelled cutouts, then with the review labels). A new encoder version embeds all objects again.
- Field track model (P4): self-supervised representations found tidal features in HSC-SSP Ultradeep images with 96 % completeness at 22 % contamination (Desmons, Brough & Lanusse 2024). That is the reference method for P4.

## 8. Records

Object row (Parquet, one file for each skycell, then a HATS catalog partitioned by HEALPix):

| Field group | Fields |
|---|---|
| Address | skycell, program, filter, MAST product file name, file size, calibration software version (from the file header) |
| Object | our id, `stsci_id`, STScI catalogue file name, flags (`ours_only`, `stsci_only`, `blend`, `edge`), RA, Dec, pixel x, y, size, flux, AB magnitude, masked fraction |
| Versions | detection version, cutout spec version, encoder version |
| Scores | one column group for each head: head name, head version, scores |

Embeddings: a separate file for each skycell, keyed by object id and encoder version.

Skycell summary row (manifest; never deleted): skycell, filter, time, all versions, depth (exposure time or median weight), object counts for each class of section 5, candidates above threshold for each head. Use:

- a list of skycells of interest, sorted by candidate counts, for detailed work;
- a coverage record: what is done, with which versions, and where the gaps are.

Depth matters: the Deep tier is about 1.2 mag deeper than the Medium tier, so it shows fainter features. A comparison of skycells must use the depth.

Going back to a skycell: candidate or target → skycell and file name → `rp fetch` the same file (a warning if the version changed) → full-resolution render, analysis, or the field track.

## 9. Review loop (C3, C5)

```
candidate catalog → highest scores for each head, in batches
                  + a random sample of all objects
                  + known answers (artefact targets, SIMBAD-confirmed objects)
  → review platform → votes → one vote score for each candidate
      ├─ accepted → a member or admin makes a target (source: classifier, skycell)
      ├─ all votes → training labels for the next head version (active learning)
      └─ results → purity at each threshold; the random sample gives completeness
```

- Proposed platform: a Zooniverse project (Project Builder). Before the review, a project can be public without review: anyone with the URL can use it, it shows a permanent "not reviewed" banner, and only our own links bring volunteers to it. A launched project is listed on Zooniverse and gets the Zooniverse volunteer community.
- Tools: subject upload with `panoptes-client` (Apache-2.0); vote combination with `panoptes_aggregation` (Apache-2.0). Volunteer accounts, moderation and vote storage are on Zooniverse; no cost to us for each vote. A public launch needs the Zooniverse review: an internal review and a volunteer beta test. One guide gives 8–16 weeks from application to launch. Each user can upload 10,000 subjects by default; Zooniverse raises the limit on request.
- Votes do not write to the registry. A member or an admin makes the target (targets-design D2).
- Registry additions for this phase (backend session): a `skycell` field in the target `source` record, a link kind `skycell`, and the items of section 9.1.

### 9.1 Automatic targets and retraction (C4)

| # | Rule |
|---|---|
| 1 | Owner: a system contributor for each model version (for example `classifier-anomaly-v1`), with `source.kind = classifier`. The public view shows that no person made the target. |
| 2 | Removal is "retract", not delete. A retracted target leaves the map, the default list and the default snapshot. It stays in the table, the event log and the full export, with a reason (for example `artefact`, `not_unusual`). A retracted target is a labelled negative example for training. |
| 3 | Retract is possible only while no person has used the target. After a member adds a note, a link or a label, it is a normal target. |
| 4 | Ids and designations are never used again after a retraction. Public snapshot copies (CC BY) must not point to a different object later. |
| 5 | Who: the owner and admins retract; members can flag a target for retraction. |

Automatic creation starts for a class only after its test set (section 10) shows the purity threshold. Registry changes (status `retracted`, reasons, system contributors, the "no person has used it" check, a snapshot filter) are for the backend session at P3.

### 9.2 Public candidate list (C6)

The ranked candidate list is public and read-only, in the sky map, from the first release. This is stage 1 of C5, earlier than P3. It replaces the pilot rule "nothing public" for the released lists only (section 13).

Conditions (owner, 2026-12-14):

| # | Condition | Rule |
|---|---|---|
| 1 | Not reviewed | Every view of the list shows: "Automatic ranking, not reviewed, not a classification." It also shows the release name and the versions. A score or a rank is never called a discovery or a classification. |
| 2 | Fixed, versioned releases | A release (`cand-r1`, `cand-r2`, …) is made once from one finished run and never changes. A new run gives a new release; the old releases stay readable. Each object is addressed by RA/Dec (ICRS, degrees), skycell and MAST file name; the internal object id is shown only as a version-bound detail, because it changes with the detection version. |
| 3 | Credit | Each label shows its source catalogue and tier. The list page gives the acknowledgements for Roman data (STScI/MAST), Gaia DR4 (ESA/Gaia/DPAC), NED (NASA/IPAC) and SIMBAD (CDS, Harvard mirror). Licence for each part (owner, 2026-12-14): our ranks, marks and images are CC BY 4.0, as targets-design D2. Gaia-derived fields are "ESA/Gaia/DPAC, CC BY-NC 3.0 IGO" (https://www.cosmos.esa.int/web/gaia-users/license; non-commercial). NED data are public domain, with the NED acknowledgement sentence. SIMBAD labels are included with the "CDS/SIMBAD" citation; the CDS dataset terms (Open Licence, ODbL or CC BY by dataset) were not readable on 2026-12-14, and the owner accepted that open point. `index.json` field `label_terms` gives the terms of each label source. |
| 4 | No public writes | Visitors only view. "Make target" is a member action through the existing registry (targets-design); the new target records its source as `{"kind": "candidate", "release", "ra", "dec", "skycell", "mast_file"}` (a new source kind; the API accepts only `person` today, `cloud/targets.py`). The person who makes the target stays its owner. The list itself never writes to the registry. |

Release content (one folder for each release; static files, the same pattern as the target snapshot):

| File | Content |
|---|---|
| `index.json` | Release name, date, versions (detection, cutout, encoder, anomaly, artefact, star rule, label gate), input skycells, the not-reviewed text, credits, licence, and one row for each candidate |
| Candidate row | rank, magnitude bin, percentile in the bin, RA, Dec, skycell, MAST file name, AB magnitude, radius (px and arcsec), marks (`blend`, `shallow`, `near_star`, `ours_only`, `stsci_only`, parent/child), gated labels (source, type, tier, separation), image paths |
| `candidates.csv` | The same rows as a table |
| `img/` | For each candidate: the encoder cutout (224 × 224 PNG) and the full-resolution crop (PNG; side 6 × r, 160–1200 native px; asinh for each crop), as in the pilot gallery |
| `releases.json` | One level up: the list of releases, each with `name`, `date`, `status` (`current`, `superseded`, `withdrawn`) and `reason` (text; required for `withdrawn`). At most one release is `current`. If none is `current`, the layer shows the selector and the reasons, with no default markers. |

- Location: S3 `data/catalog/candidates/<release>/`, served by the existing `/data/catalog/*` CloudFront route. No new route and no Lambda.
- Size: about 100 images (a few MB) for each release of 50 candidates.
- Withdrawal: a release with a serious fault gets status `withdrawn` and a reason in `releases.json`; its files stay. Single candidates are not edited inside a release; the next release corrects them.
- Each release is published only after the owner's go for that release. The builder (pipeline session) makes the folder on the C240 first, for review.
- UI (sky map session): a "Candidates" layer with a release selector (default: `current`), markers, and a panel with the two images, the marks, the labels with their source, the not-reviewed text and the versions. Signed-out visitors see it. Members also see "Make target".
- First release: the det-2.1 run, after its label gate is done (Gaia and NED were unavailable on 2026-12-14).

## 10. Evaluation standard

For each model version (encoder + head), before its scores are used:

- A fixed, versioned test set from Roman data, never used in training. Seeds: SIMBAD objects with our primary classes in the covered skycells, published lens catalogues, our artefact targets, and later the review votes.
- Known answers in the review: Space Warps puts simulated lenses and real images without lenses among the subjects, to give feedback to volunteers and to calibrate a model of each volunteer's skill (Marshall et al. 2016). The same method applies here with SIMBAD-confirmed objects and artefact targets.
- Completeness and purity at the chosen threshold, with the threshold recorded.
- Calibration: a reliability diagram. A score of 0.8 must be right about 80 % of the time on the test set.
- The scores of the previous version stay in the catalog. A new version adds columns; it does not overwrite.

### 10.1 Roman reference set (K6)

A labelled set of objects in the processed Roman skycells. Most labels come from automatic coordinate cross-matches; people label only what no catalogue knows.

| Class | Label source | Tier |
|---|---|---|
| Stars | Gaia DR4 (released 2026-12-02; 2.8 billion sources to G ≈ 23): significant parallax or proper motion | confirmed |
| Galaxies | Spectroscopic redshifts of existing surveys where a field overlaps (the fields so far are southern: check field by field) | confirmed |
| Galaxies, quasars | Gaia DR4 galaxy candidates (8 million) and quasar candidates (5 million) | catalogue |
| Faint point and extended sources | Roman resolution only, where no catalogue reaches | catalogue (lower), marked |
| Known rare objects | SIMBAD and NED types with references (lenses, rings, interacting systems, LSB galaxies) | catalogue |
| Anomalies, faint pairs, tidal features | Review votes; injected simulated objects | reviewed / injected |
| Artefacts | Pipeline `dq` flags, artefact targets, reviewed artefacts | mixed |

Cross-match method (automatic, for each skycell footprint from its WCS):

| Effect | Fix |
|---|---|
| Position accuracy differs by catalogue | A match radius for each catalogue, from its stated position errors |
| Stars move | Move each Gaia DR4 position from its reference epoch J2017.5 to the date of the Roman exposure with its proper motion (DR3 used J2016.0) |
| Galaxies are extended | Match "catalogue position inside our segment", not "nearest centre" |
| Chance matches | Repeat the match with all positions shifted (for example by 1′); report the false-match rate |
| Depth | Most faint Roman objects have no counterpart. Report all results by magnitude bin. |
| Wrong old labels | The tier of each label |

- The match also runs the other way: known objects inside the footprint with no detection of ours give the completeness of our detection.
- Tools in the pilot: Gaia archive TAP (`gaiadr4.gaia_source`, galaxy and quasar candidate tables) with a CIRCLE query and a local cut to the footprint (a DR4 POLYGON query timed out); SIMBAD TAP on the Harvard mirror; NED TAP. CDS XMatch was not used: a CDS outage in December 2026. Only the sources inside each footprint are read; the DR4 epoch tables (62 TB) are not needed.
- Egress: the LAB allow-list got the Gaia archive, SIMBAD mirror and NED hosts (firewall change 2026-12-12, owner go).
- Label gate (P1-4): for each catalogue, each skycell and each 1-mag bin, the shifted match (1′) gives the chance-match rate. Labels are kept only where that rate is below 5 %. A point-like type (globular cluster, planetary nebula and similar) never labels an extended object (STScI `is_extended`). A rule by FWHM alone was tried and dropped 416 real Gaia stars, because the moment FWHM of a bright star includes the PSF wings. First result with the gate for each skycell only (det-2): Gaia 531 of 585 labels kept, SIMBAD 11 of 157, NED 1,318 of 11,019. Gate-2 (accepted, P1-4): the 5 % test for each catalogue and each 1-mag bin, pooled over the skycells. Kept: Gaia 561 of 585, NED 4,900 of 11,019 (shift rate 0.7–2.3 % at AB 15–21, 3.8 % at 22, 9.7 % at 23, 25 % at 24), SIMBAD 6 of 157 (it passes only at AB 15–16 in this dense field).
- Rules: each label records its source and tier; the test area is whole skycells or HEALPix cells kept aside (no split by object, because neighbours share depth, background and artefacts); each release of the set has a version, and every test result names it.
- The set is published as open data (CC BY, targets-design D2).

## 11. GPU allocation

- Select GPUs by UUID, not by index. The CUDA device order can differ from the `nvidia-smi` order. On 2026-12-12 the render daemon (`--device 0 --fallback-device 1`) held memory on the A4500 and on one A100, and `rp gpu-detect` uses devices `[0, 1]`. One of those indexes is therefore the A4500.
- The classifier uses only the A4500 (C2). Detection and the render daemon move to the A100 UUIDs before the full sweep. For the pilot, the render daemon can stay: it uses about 0.9 GB of 20 GB.

## 12. Volume

Rough numbers, to check against the real survey plan:

| Item | Value |
|---|---|
| F158 area in HLWAS (Wide + Medium) | about 5,100 deg² |
| Skycells | about 170 for each deg² → about 870,000 |
| Data | at about 200 MB for each coadd (commissioning sizes, 27–400 MB), about 170 TB |
| Time at 100 MB/s | about 20 days |
| Time at 10 MB/s | about 200 days |

The survey takes several years. The sweep must keep up with each data release, not with the total at once. Coadds are deleted after classification (K1), so the disk use stays flat.

## 13. Pilot (K4)

- Input: 20–50 F158 skycells of program 1060 that are already on `/tank/roman`. Include areas with SIMBAD-classified objects.
- Steps: section 4, with the encoder, the anomaly score and the `blend` flag. No trained heads.
- Output to inspect: the top 50 anomalies and all blends of the pilot skycells.
- Measurements: time for each step (fetch, detection, cross-match, cutouts, inference); objects for each second on the A4500; counts of matched, ours-only, STScI-only and blend objects; output size for each skycell; scores of the SIMBAD-known objects.
- Reference set: the share of each pilot skycell that Gaia DR4, SIMBAD/NED and spectroscopic labels cover, by magnitude bin; the false-match rate; whether the C240 reaches the CDS and Gaia hosts.
- It sets: the size and brightness cut (section 5), the cutout size rule and the stretch values (section 6).
- Nothing public: no candidate goes to the registry, to the site, or to a review platform. Changed by C6 (2026-12-14): a released candidate list is public and read-only under the conditions of section 9.2. Everything else from the pilot stays private.

### 13.1 Pilot results (2026-12-13)

Input: 30 F158 skycells of program 1060, the NGC 1316 / Fornax A field (RA 50.1–51.3°, Dec −37.8° to −36.7°): the NGC 1316 skycell, 14 skycells with the most SIMBAD non-star objects, 15 spread in exposure time (1129–5591 s). Reports and data (private, on the C240): `/tank/roman/products/classify/p0/`, `p1/`, `p1e/`, `p0-det2/`, `p1-det2/`.

| Item | Result |
|---|---|
| Times (det-1) | Detection of 30 coadds 42 s (GPU 11 s); for each skycell: load 2.0 s, cross-match 3.9 s, cutouts 16.8 s (8 processes); encoder 3,177–3,208 objects/s on the A4500 (fp16, batch 512, peak 3.5 GB); anomaly score 0.9 s |
| Times (det-2) | Detection 161 s, deblending 70 s (about 9 s for each skycell) |
| Objects (det-1) | 1,765,735: ours 1,592,514 (matched 383,420, ours-only 1,209,094, mostly faint: about 0.9 detections for each arcsec² at 1.5σ in deep skycells), STScI-only 173,221; 95,090 with a cutout |
| Objects (det-2) | 1,885,221; 130,528 with a cutout; 118,482 clean |
| Artefact filter (det-1) | 5,799 of 95,090 flagged; 3,104 duplicates; 87,325 clean |
| Size for each skycell | Object rows median 6.2 MB, embeddings median 2.4 MB (det-1) |
| Reference set (det-1, before the gate) | False-match rate: Gaia DR4 1.1 %, NED 9.6 %, SIMBAD 64 % (globular clusters and planetary nebulae of the NGC 1316 halo). Gaia stars G < 20 detected and matched: 72 %. Labelled share of classified objects: 93 % at AB 16–17, 52 % at 20–21, 10 % at 23–24, 1.3 % at 24–25. |
| Top 50 (P0, anom-1) | Mostly the largest, brightest spirals and edge-on galaxies (rare in the field, not unusual), about 6 pairs, about 10 artefacts |
| Top 50 (P1, anom-2) | Spiral and edge-on galaxies at every magnitude, about 10 pairs or close groups, 3 odd shapes; residual faults fixed by P1-6 |
| Top 50 (det-2) | About 7 bright stars with spikes (P1-7 removed 1,680 known stars; the rest: P1-10), 4 shallow grainy backgrounds (P1-8), about 6 deblending fragments of large spirals (P1-9) |
| Not found | NGC 1316 is in no top list: its halo merged into very large segments with det-1 |

## 14. Phases

| Phase | Content | Depends on |
|---|---|---|
| P0 | Pilot (section 13), with the reference-set cross-match on the pilot skycells. **Done 2026-12-13.** | Owner go |
| P1 | Sweep: `classify` stage, per-object cross-match, reference-set cross-match, records, embeddings, HATS catalog. **Pilot-scale steps done 2026-12-13** (artefact filter, duplicates, ranking, det-2, label gate, encoder input test); the sweep, the stage and HATS are not built. | P0 results |
| P2 | Heads for the classes of C1; test set; evaluation (section 10) | P1, C1 |
| P3 | Review loop (section 9); registry additions | P2, C4, C5 |
| P4 | Field track (tidal features, cirrus, artefacts) | P1 |
| P5 | Encoder fine-tune on Roman data | P3 labels |

## 15. Open items

- The pilot run again with det-2.1 and star-2 (in work 2026-12-14). Its code waits for the owner's go.
- The SIMBAD dataset terms: confirm when the CDS pages are back (section 9.2).
- The render daemon move to the A100s (section 11).
- Done: the encoder loads through `timm` with no import of the GPL-3.0 Zoobot package (P0 constraint). `gpu.py` selects GPUs by UUID.
- More disk on big-dumb for the full sweep (action item 4.3: a 2–4 TB NVMe).

## 16. Sources

Checked 2026-12-12 against Crossref, arXiv, the SIMBAD reference table, Hugging Face, GitHub/PyPI and the official documentation. A bibcode is given only where SIMBAD or ADS confirmed it.

Survey:

- HLWAS tiers and filters: IPAC, https://roman.ipac.caltech.edu/page/hlwas; STScI, https://roman-docs.stsci.edu/roman-community-defined-surveys/high-latitude-wide-area-survey; ROTAC final report, arXiv:2505.10574. STScI states that minor details can still change.

Models and training:

- Zoobot: Walmsley et al. 2023, JOSS 8(85), 5312, doi:10.21105/joss.05312. Models: https://huggingface.co/mwalmsley (greyscale encoders from Zoobot v2.0.1; Euclid collection `mwalmsley/euclid-67cf5a80e2a93f09e6e4df2c`).
- Galaxy Zoo: Roman (scope boundary, K5): https://blog.galaxyzoo.org/2026/12/08/introducing-galaxy-zoo-roman/.
- Euclid Q1 morphology: Euclid Collaboration: Walmsley, Huertas-Company et al. 2026, A&A 711, A9, doi:10.1051/0004-6361/202555140, arXiv:2503.15310.
- Euclid Q1 strong lensing discovery engine A: Euclid Collaboration: Walmsley, Holloway et al. 2026, A&A 711, A26, doi:10.1051/0004-6361/202555141, arXiv:2503.15324. Deep-learning sweep, then Space Warps volunteers, expert vetting, and modelling. Papers B–E: arXiv:2503.15325 to 2503.15328.
- Tidal features with self-supervised learning: Desmons, Brough & Lanusse 2024, MNRAS 531, 4070, doi:10.1093/mnras/stae1402 (2024MNRAS.531.4070D).
- Anomaly detection with active learning (Astronomaly): Lochner & Bassett 2021, Astronomy and Computing 36, 100481, doi:10.1016/j.ascom.2021.100481.

Reference set:

- Gaia DR4: Gaia Collaboration, "Gaia Data Release 4. Content and properties", arXiv:2612.06191 (submitted 2026-12-03); astrometric solution, arXiv:2612.03167. Counts from the abstract; table names to be checked in the Gaia archive documentation.

Review:

- Space Warps: Marshall et al. 2016, MNRAS 455, 1171, doi:10.1093/mnras/stv2009 (2016MNRAS.455.1171M); More et al. 2016, MNRAS 455, 1191, doi:10.1093/mnras/stv1965 (2016MNRAS.455.1191M).
- Zooniverse policies and review: https://help.zooniverse.org/getting-started/lab-policies/; https://zooniverse.freshdesk.com/support/solutions/articles/44002648210-the-beta-review-process; https://help.zooniverse.org/transcription-project-guide/project-launch/.
- Zooniverse tools: https://github.com/zooniverse/panoptes-python-client; https://github.com/zooniverse/aggregation-for-caesar.

Data and tools:

- HATS and LSDB: Caplar et al. 2025, ADASS XXXIV, arXiv:2501.02103; https://hats.readthedocs.io; https://docs.lsdb.io.
- Deblending (photutils `deblend_sources`: multithresholding and watershed; parameter `n_levels`, default 32): https://docs.astropy.org/projects/photutils/en/stable/api/photutils.segmentation.deblend_sources.html.
- Astrocut (Roman ASDF cutouts): https://astrocut.readthedocs.io/en/latest/astrocut/index.html. MAST cutout service for WFI: stated as future work, https://roman-docs.stsci.edu/data-handbook/accessing-wfi-data.
