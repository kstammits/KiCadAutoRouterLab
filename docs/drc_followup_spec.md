# DRC follow-up spec — routing-caused remainder on DCCF.sved

Product flow, seeded apples-to-apples (`PYTHONHASHSEED=0`, route all
nets at defaults → auto-polish → write → `kicad-cli pcb drc
--refill-zones --save-board`):

| check | baseline (`full_dbase`) | with dummy-nets (`full_dunnett`) | + viajog hop fix (`exp1_H`) |
|---|---|---|---|
| total violations | 130 | **121** | **109** |
| shorting_items | 2 | **0** | 1 (VR+ arc vs GND, lift — see R6) |
| hole_clearance | 2 | **0** | 0 |
| solder_mask_bridge | 2 | **0** | 0 |
| tracks_crossing | 0 | 0 | 0 |
| unconnected pads (separate count) | 16 | **11** | **1** (GND pour island only) |
| track_dangling | 11 | **7** | **0** |
| via_dangling | 7 | 6 | **0** |
| clearance (< 0.2mm rule) | 10 | 12 | **8** |
| hole_to_hole | 2 | 2 | 4 (Q1 pair + new O2 site — see R7) |
| lib / silk / courtyard (fixture noise) | 104 | 104 | 104 |

Comparisons are only meaningful seeded; unseeded runs vary a few
entries run to run. Always compare full flows (route+polish), never
route-only numbers: polish changes the copper the DRC sees.
Counts are filtered (`DEFAULT_IGNORED_TYPES` in `drc.py`): lib
mismatch, silk, and courtyard noise never enter an A/B — same lens
the GUI slot and `drc_clean` use.

## Resolved by the dummy-net work — guard, do not regress

The RV4 mounting-hole cluster is gone: 2× short (`<no net>` vs O3,
pad MP at 257.87,150.10 vs O3 via at 257.15,151.45, actual 0.000),
2× hole_clearance and 2× solder_mask_bridge on the same pair.
Root cause was the net-blind THT free-hop (`ok |= tht_via_mask`);
fix was per-pad dummy-net identity plus via-mask gating that excludes
un-netted drills. Follow-up acceptance must keep zero mentions of any
mounting-hole drill overlap; `tests/test_unnetted_pads.py` covers it.

## Resolved by the viajog hop fix — guard, do not regress

All of R2 (dangling) and nearly all of R3 (unconnected) traced to one
root cause in `viajog.py`: `_dedup_consecutive` compared only (c, r),
so a proper same-cell via hop `(c,r,F)→(c,r,B)` collapsed to a single
node — a cross-layer teleport. Emission turns that edge into a midpoint
via with copper on neither side; and `_touchback_splice` dropped the
B-side hop node outright (its own test blessed the teleport).
Evidence chain (all seeded, `/tmp/exp1_*.kicad_pcb` + `_drc.txt`):
route-only B is clean (1 island, 0 dangling, 0 clearance); arcs-off D
is clean; C (route-smooth, no polish) has 14 unconnected + 13 dangling;
O4's adopted branches join on-grid while the board shows gaps; O4's
emitted vias sit exactly on O3/GND via sites; branch diff 132→129
waypoints = the two hop nodes + 1 interior, deleted by the splice.
Fix: full-triple compare in `_dedup_consecutive`, keep the hop pair in
`_touchback_splice`; tests updated + `test_splice_outputs_never_teleport_across_layers`.
Result: unconnected 11→1, dangling 13→0 (only the GND pour island
self-pair remains — a zone artifact, not a net).
`tests/test_viajog.py` covers it.

## Product-flow hazard (found during the trace — worth a guard)

`kicad-cli pcb drc --refill-zones --save-board` **silently deletes**
duplicate-site vias: two nets' vias at identical coordinates lose one
with no DRC flag (proven synthetically: re-inserted O4 duplicates
removed on save, zero mentions in the report). Any future coincident
transition therefore degrades from "would-be short flag" to "mystery
disconnect". Cheap guard for a follow-up: after `routes_to_tracks_vias`,
report cross-net coincident vias as loud diagnostics (report-only,
no geometry changes).

## Remaining inventory (scope of the follow-up session)

### R1. Sub-raster clearance grazes — the adopt gate is blind below 0.1mm
- Symptom: the 0.1092 U2-pin3/GND-via site is gone with the hop fix
  (O2's copper reshaped). Standing band is now 7 sub-0.2 entries
  (0.1221/0.1485/0.1494/0.1502/0.1535/0.1799/0.1870) plus the 0.4289
  zone-pour graze.
- Root cause: emit gate and `verify` rasterize at 0.1mm, so anything in
  (0.1, 0.2) passes the hard gate. `gate_touch_margin` already computes
  true vector margins, but today it only *ranks* candidates — nothing
  vetoes on it.
- Fix direction: vector-accurate margin floor in adopt
  (`polish_routes` adopt + route retry adopt): reject candidates whose
  true margin is below rule (minus a small epsilon for raster
  dust), or require margin non-decreasing vs current.
- Estimate: **M**. Risk: **medium** — changes adopt outcomes, needs a
  sweep re-baseline; a too-strict floor could veto currently-accepted
  wins (mitigate with a tolerance band, e.g. adopt if shorter AND
  margin not worse).
- Acceptance: clearance list ⊆ current fanout set (no new entries);
  suite green; rescore reviewed.

### R2. Dangling micro-copper — RESOLVED by the viajog hop fix
- 13 dangling items → 0. Standing stock was never pre-existing; it was
- all hop-eating fallout (see Resolved section above).
- (Historical symptom, kept for the record: O3 via at (251.0,145.6),
- O4 1.1mm B.Cu stub at (260.05,147.35), relocated VR- stub.)

### R3. Unconnected orphans — RESOLVED except the pour island
- 11 → 1. Remaining item is the GND pour island self-pair at
- (290.45,248.5) — a zone artifact, not a net. All pad orphans
- (R10/D3, U3/D3-pin14, U3/O4, U4/O6, U2/O2) now join.
- (Historical symptom, kept for the record: fixed pads were U3 pin 12
- (O3), U4 pin 1 (D6), R14 pin 1 (D1).)

### R4. Lift exact-overlap shorts — gate fidelity (new, needs diagnosis)
- Symptom: with lift on and viajog off (`exp1_F`), 7 shorts incl.
  exact 0.0000 overlaps (VR+ arc vs GND track at 184.6,134.2 is one);
  with the hop fix (`exp1_H`), 1 remains (same VR+ pair). Without
  lift (`exp1_E/G`): zero shorts. So lift introduces copper that its
  own `fitted_pieces_violate` gate passes — either sub-raster
  sampling of fitted arcs or a stale obstacle grid across sequential
  per-net lifts.
- Fix direction: TBD after diagnosis (bounded: check whether the
  shorted copper is arc-sampled between gate samples, or moved after
  the gate by a later lift).
- Estimate: **S–M** after diagnosis. Acceptance: zero shorts.

### R5. O2 drill-crowding via — search siting vs post-stage (new)
- Symptom (only in the fixed full flow `exp1_H`): O2 via at
  (232.95,93.75) overlaps the U2-pin3 drill (`hole_to_hole`, actual
  0.000). Absent with either stage off, so it needs the
  viajog-then-lift chain (or polish on fixed copper).
- Leading hypothesis: the hop is search-sited under the own-net
  THT carve-out (O2 via on O2 pad copper is mask-legal but
  drill-overlapping), previously masked because the old viajog ate
  the via. If so the fix belongs in via siting (drill-vs-drill rule
  for own-net pads), not in the join logic.
- Estimate: **S** after attribution. Acceptance: no new
  `hole_to_hole` vs the `full_dunnett` baseline (2, Q1 pair).

### R6. Stitcher/via siting near holes — accept (recommended)
- Symptom: 2× `hole_to_hole` Q1 GND pad vs GND via, actual 0.000.
  Same net on both sides: harmless, pure DRC noise. The stitcher
  already enforces hole clearance against foreign drills.
- Fix direction if pursued: extend the keep-away to same-net drills.
  Estimate: **S**. Recommendation: accept as noise; optionally
  silence via rule config, not code.

### R7. Dense-row graze band 0.12–0.19 — accept (recommended)
- Symptom: 7 sub-0.2 entries in the fixed report
  (0.1221/0.1485/0.1494/0.1502/0.1535/0.1799/0.1870) plus the 0.4289
  zone-pour graze — the standing dense-row band around THT rows and
  rails (±5V/VIN, RV1/RV5, D-row).
- These match the DCCF audit baselines for pre-existing squeezes in
  2.54mm THT rows (0.94mm gaps physically cannot hold full 0.2mm
  clearance). No code action; optional future experiment is
  congestion-weight tuning on a separate track.

## Explicit non-goals
- Fixture/library noise (~104 entries: 41 footprint mismatches,
  43 silk, 10 courtyards) — board data, not router output.
- The resolved mounting-hole cluster (guard only, per above).
- Route-only DRC numbers — the product flow includes auto-polish;
  compare full flows only.

## Verification protocol for the follow-up session
1. `export PYTHONHASHSEED=0` (comparisons are meaningless otherwise).
2. Route all DCCF nets at defaults → auto-polish → write → DRC with
   `--refill-zones --save-board`, tagged output files.
3. Acceptance gates, all required: (a) no NEW entries in any
   routing-caused category vs the current fanout baseline file list
   (item-level diff, not just counts); (b) full suite green;
   (c) sweep rescore delta reviewed, no unexplained shape regressions.
4. Keep this doc's inventory current: move fixed items to Resolved
   with the same evidence bar (seeded A/B + item diff).

## Open questions for the follow-up session
- Tolerance policy for sub-raster grazes: veto everything below
  rule, or allow down to X with a warning?
- R6 diagnosis first: is the lift short an arc-sampling blind spot
  or a stale obstacle grid across sequential lifts?
- R7 attribution: search-sited (own-net drill carve-out) or
  post-stage moved? Decides whether the fix is a siting rule or an
  adopt-time drill check.
