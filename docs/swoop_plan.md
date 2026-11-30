# Swoopy THT routing — branch plan

Goal: hand-made swoopy look (large-radius curves, S-sweeps, tangential pad
entries, river bundling) from the current 4-dir Manhattan A* + shortcut +
fillet router. Routing-only scope; placement untouched.

Reference: `~/Desktop/912662162_1187914420576505_7124105002284607051_n.jpg`
(single-sided green THT board, all flowing curves, concentric rivers).

## Where we are (2026-11-21)

- `feature/swoop-metrics` (ruler): `routing/swoop.py` read-only scorer
  (`arc_fraction`, min/mean radius, `sharp_joints>=30°`, `max_kink`,
  wire); `score_tracks_arcs` (unordered copper); benchmark shape track
  (`summarize()` gains `arcs_added`, `total_wire_mm`, net-filtered shape
  over routed nets only — fixtures carry hand copper) + `--svg` dumps.
- Branch A `feature/swoop-big-fillet`: chain sweep spans, pad-entry
  relax, 10° joint gate (`biarc.py`).
- Branch B `feature/swoop-spline`: clearance-gated Laplacian relax
  (`routing/spline.py`) before arc fitting; tube111 full-route A/B gave
  arcs 17→24, mean radius 1.6→6.5mm, wire +4% confounded by net-set
  churn (+1 net routed 50→51), spline cost 0.09s of ~48s.
- Each branch: independent, off `metrics`, default-off params, UI
  untouched (API-only A/B).

## Constraints (user-set)

- Safe post-processing only — no A* search surgery (`router_neighbors.py`
  nb/py mirrors stay exact; no direction-augmented state).
- Full river bundling is too complex; instead a scoped **pair-joiner**:
  find sets of >1 track with common runs and work them together.
- Same keep-test pattern per branch: wire within 5%, shape strictly
  better, fast loop green (`minimal or unit or (dccf and not slow)`),
  params-off = byte-identical.

## W1 — Pad tangents + octilinear snap (`feature/swoop-tangent`)

- Tangent stubs: generalize `_terminal_exit_stubs`
  (legacy crowded-sibling-only copy in `stage_flight.py`, since removed)
  into direction-aware stubs for all terminals — direction from pad long
  axis (`pad_geom.py`) or away-from-footprint-center, length to clear the
  halo, walkability-gated, added to the pinned set so the pull starts at
  the stub end. Param: `tangent_stubs`. (Done: `tangent.tangent_exit_stubs`.)
- Octilinear snap: new pass in `smooth_pass.py` between `_smooth_run` /
  relax and `fit_branch_arcs_with_sweeps` — quantize run headings to 45°
  multiples, each snapped segment clearance-gated, reject falls back to
  the unsnapped run. Param: `octilinear_snap`.
- Tests (`tests/test_swoop_tangent.py`): stub direction on axis-aligned
  pads; snap headings ⊆ 45° multiples; gate blocks illegal stubs/snaps;
  off-parity seam.
- Why first: smallest, most visible hand-cue, zero interaction with W2–W4.

## W2 — G1 sweep fitting (`feature/swoop-g1`)

**Outcome (measured 2026-11-21): implemented, tested, parked
default-off — the pair precondition never holds on real boards.**

- `biarc.py`: `_forced_tangent_arc` (forced-tangent fillet math) +
  `g1_pair_for_corners` (join on middle stub, room/radius/walkability/
  pin/wire guards) + tiling + stitch, threaded via `g1_sweeps` param,
  `resolve_config`, `_smooth_result`, polish, `--g1` bench flag.
- On synthetic S-bends it works exactly as designed: two R=10 fillets
  become a tangent-continuous R=15 biarc pair sharing the stub tangent
  (join dot = 1.0), middle stub gone, wire 61.4 → 57.1.
- On tube111 AND DCCF full-board A/B the output is byte-identical
  (wire/arcs/shape equal to 3 decimals): consecutive filleted corners
  never reach the fitter — the puller emits sparse chains and tight
  corridors gate all but isolated fillets, so there is nothing to merge.
  `tests/test_swoop_g1.py` (19 tests) pins both the synthetic behavior
  and the board identity (no-regression guard).
- Fixed while here: sign error in arc2's incoming leg; per-pair wire
  gate is a 1.5x + 30-cell cap, not strict non-growth (broader arcs
  cost wire on sharp corners; board A/B decides).
- Lesson: fillet-merging needs a precondition real boards don't
  provide. S-sweeps must come from elsewhere (W4 pair-joiner works
  across nets, not within one chain).

## W3 — Shape reflow, polish-style (`feature/swoop-reflow`)

**Outcome (measured 2026-11-21): implemented, tested, parked
default-off — neutral on both full boards.**

- `routing/reflow.py`: `reflow_routes` mirrors `polish_routes` (rip
  targets from the model, rebuild occupancy, stamp others, per-net
  `_smooth_result` ladder, keep iff gate-clean) but ranks candidates
  worst-first by the swoop scorer and accepts on SHAPE: fewer sharps
  with a mean-radius veto (broad-for-tight trades rejected; perfectly
  straight nets always accepted), wire within `reflow_wire_tolerance`
  (default 1.10, polish idiom). Rungs: radius cap x (1, 2, 4) times
  corner-keep (0, 0.5mm). Vias/pins frozen; never fails a routed net.
- Hooked into `route_nets` (Stage E, strictly gated on
  `reflow_max_nets > 0`), writeback via rip-up + apply (server
  auto-polish idiom), counts/wire/timings/DRC follow; `reflow_s`
  recorded; `--reflow` bench flag (= 8 nets).
- Single-net empty-board probe wins (C1OutCVLED: sharps 1 -> 0, wire
  -0.3, adopted). Full-board tube111 AND DCCF A/B are byte-identical
  (50/13 + 50/0, same wire/arcs/shape): the finished matrix is
  crowded, so roomier rungs find nothing gate-clean and the keep rung's
  one DCCF adoption (GND sharps 32 -> 27) was vetoed for shrinking the
  mean radius 4.82 -> 3.28. ghost_test (2 nets) also neutral.
- Lesson (3-for-3 with snap/G1): post-fitter geometry ideals assume
  room the finished board doesn't have. Reflow's real value is
  infrastructure: `reflow_and_rewrite` is the writeback W4 reuses.
- `tests/test_swoop_reflow.py` (16 tests): ranking, shape-key truth
  table incl. veto + straight-exception, params, off-parity, on-mode
  no-regression, disabled-smoothing skip.

## W4 — Pair-joiner (`feature/swoop-pair`)

**Outcome (measured 2026-11-22): SHIPS — first real-board shape win.**

- `routing/pair.py`: `find_pairs` (sustained parallel spans ≥
  `pair_min_length_mm` inside a pitch band, heading-aligned, strictly
  interior, each net in at most one pair) + `_join_attempt`
  (re-seat span at target pitch with tapered blend, endpoints/vias
  frozen, fit-only through the canonical biarc gate — no re-pull
  drift) + rung ladder (detected side at 1.0/0.7/1.5× pitch, then the
  flipped side; DRC pitch floor skips hopeless rungs). Adoption needs
  gate-clean joiner, true uniformity (dev ≤ 0.25mm), wire within
  `pair_wire_tolerance`, and no new sharps. Hooked into `route_nets`
  as gated Stage F + `--pair` bench flag (= 8 pairs).
- DCCF full-board: O2 → +5V, 8.5mm span, dev 0.34 → 0.04 (8× more
  uniform), wire +0.23mm (+0.007%), routed 50/50, arcs +1 (one
  gate-clean micro-fillet — ruler min/mean dip is that single arc's
  noise). tube111 full-board: byte-identical (only candidate vetoed:
  the corridor is shared with third-party copper at 0.0–0.5mm).
- Veto telemetry (`vetoed: [{joiner, ref, stage, length}]`) names the
  gate that bites per pair: corridor occupancy (tube111), blend sharps
  (DCCF D2 pair), pre-existing grazes (fixed by dropping the bogus ref
  re-verify — ref-vs-third-party is join-independent; joiner-vs-ref is
  covered by the joiner's own gate).
- Lesson (breaks the W1–W3 pattern): uniformity is a *relative*
  property — two runs can share one corridor without asking either for
  room the board doesn't have. Single-net post-processing assumes
  room; cross-net work does not.
- `tests/test_swoop_pair.py` (24 tests): geometry units, ranking,
  params, off-parity, no-regression seams, DCCF adoption
  (`dccf`+`slow`: joined ≥ 1, dev_after ≤ tol, wire ≤ 1.01×).

## Parked (need search surgery — revisit only if post-processing plateaus)

- 8-direction / any-angle search (`router_neighbors.py`).
- Curvature-penalized A* (direction-augmented state, ~×5 expansions).

## Verification spine (every branch)

1. `tests/test_swoop_<w>.py`: unit + seam tests.
2. Fast loop green: `.venv/bin/python -m pytest tests/ -q
   -m "minimal or unit or (dccf and not slow)"`.
3. Single-net probes, then full tube111 `--<flag>` benchmark A/B (arcs,
   mean radius, wire, routed count).
4. One commit per branch.

## Status

- [x] W1 tangent (gate-retry-generalization ships) + snap (parked default-off, neutral)
- [x] W2 G1 sweeps (implemented + tested, parked default-off — precondition never fires on real boards)
- [x] W3 reflow (implemented + tested, parked default-off — neutral on full boards; writeback reused by W4)
- [x] W4 pair-joiner (SHIPS: DCCF river join dev 0.34→0.04, wire +0.007%; tube111 neutral)
- [x] Merge / A-B decision across branches (see below)

## Merge (2026-11-22, `swoop-merge` -> main)

Merged: metrics ruler + audit pins, W1 retry (stub-only tangent.py;
snap stays parked — verified independent, no snap-helper use),
Branch A pad relax (end_leg_scale hunks only; chain sweep stays
parked — never fires on either board), Branch B spline (default-off),
W4 pair-joiner (default-off). Parked on their branches (not merged):
snap, chain sweep, G1, reflow.

Branch A audit correction: chain sweeps (sweep_chain_span=4) are
byte-identical on tube111 AND DCCF (no chainable elbow pairs reach the
fitter); pad_entry_relax alone gives tube111 arcs 17→29 and DCCF
37→46 with wire slightly down. Branch B audit: DCCF same-net-set
spline A/B is a clean win (arcs 37→39, wire -2.57, mean R
4.82→5.47); the tube111 +4% wire was net-set churn (spline rescues
J1-Pad4 + grid_cv, loses J1-Pad2).

Combination A/B (tube111 / DCCF full, same params): relax alone,
spline alone, pair alone, and all-on compose (tube111 all-on: arcs
17→37, mean R 1.62→4.40; DCCF all-on: arcs 37→45, wire -2.58).

Defaults: pad_entry_relax flipped True (same-net wins both boards,
zero routability churn, fast loop green). Spline stays opt-in (tube111
net churn -1/+2 fails the no-regression bar for a default). Pair stays
opt-in (2–8 s cost, board-dependent benefit). W1 retry is
unconditional (safe-by-construction rescue-only).

## Stage R — regional river redraw (2026-11-24, parked default-off)

**Outcome (measured): mechanism works, precondition too rare to
ship.** Relaxed the pair precondition (sustained parallel spans) to
shared entry/exit windows — any bend/fanout/approach qualifies, no
parallelism required. `routing/rivers.py`: disc-anchored window
finder (either flow direction), most-central run holds still as the
reference spine, joiners re-seat at k*pitch through the canonical
Stage-F gate (fit-only, pinned matrix, uniformity on final copper,
1.20 wire cap, per-window funnel report). 11 unit tests pin the
window math; off-path byte-identical (`river_max_windows=0`).

- tube111-10: 1 window (+12V x C1TubeOut), +20.07 (2 sharps gone,
  wire -0.15mm). The one real river both boards ever offered.
- tube111 full: 1 window (C1TubeOut x Net-(D3-Pad2)), vetoed at
  `sharps` — the redraw adds a kink without halving non-uniformity,
  so even `river_max_sharp_gain=1` (hot parity) refuses the trade.
- DCCF (10-net and full): zero windows at every strictness up to
  W15/E5 — split-rail point-to-point audio genuinely shares no
  corridors. Bigger discs destroy matches rather than create them.

Lesson (same as G1): the finder is specific, not noisy — when
windows exist it finds exactly the right ones — but full boards
offer ~1 window each and the single trade is bad. Parked with
evidence; tests stand as the no-regression guard.

## Gallery preset (2026-11-24, infrastructure banked)

**Motive:** a dozen default-off mechanisms and no way to see what
they do together. `GALLERY_PRESET` (in `routing/sweep.py`, one
definition shared by `--gallery` and the `gallery` sweep candidate):
every avenue on at once (spline16, effort 3.0, pair 8, reflow 8,
G1, chain 4, snap, splfit 4, hot-retry 4, viajog 8, rivers 8) with
taste gates relaxed (all wire caps 1.50, sharp gains 2, uniform tol
1.0). Clearance + routed-count parity stay hard. `gallery_score`
re-ranks shape-only (wire authorized, not charged) for every row,
post-hoc and recomputable.

**First gallery run (full-net both boards):** the combination is NOT
compositional. tube111 gallery: +87 sharps (!), -11 jogs, wire
*down* 34mm. DCCF: +10 sharps, -7 jogs, wire down 36mm. Reported
stages barely fired (pair 0, rivers 0, reflow 3, viajog 5-6) — the
sharp factory is the uninstrumented smoothing core
(spline/effort-3/snap/chain/G1 have no per-stage funnel). And the
1.50 wire authorization bought nothing: no mechanism is wire-hungry,
all are wire-shy by construction. Next: minus-one gallery variants
to attribute the core, and/or a funnel for smooth-level avenues.

## spline_16 verdict (2026-11-24, from museum inventory)

The sharp factory was already on the shelf: `spline_16` scored
-790 (79 added sharps, tube111-10) in `sweep_2026-11-22_ofat10.json`
and nobody read the row. Minus-one gallery attribution + add-back
screen confirm iters=16 is the poison (default-iters spline is only
-170; iters-16 at effort 2.0 is already -790 — not an interaction).
Over-relaxation injects wiggle the fitter can't absorb. The
spline-free gallery (`gallery_m_spline`) is the best tube111
full-board product to date (+375.55: 23 sharps + 11 jogs gone, +1
net rescued, wire flat). Spline stays opt-in; iters>8 need a
wiggle guard before any promotion.

## Stage L — corner-lift for radius (2026-11-24, SHIPS as opt-in)

**First wire-hungry mechanism: spends copper, buys shape.**
Tent-displaces a window around each sharp piece-joint outward along
the exterior bisector, refits with forced spanning (chain 4 + G1 —
the tent manufactures the room spans need), adopts on corner-gone +
gate-clean + wire cap + no-new-sharps. Two design corrections from
the funnel: (1) flat windows translate rigidly and keep the kink —
tent must peak at the apex; waypoint angles are the wrong verdict
level (mm fields are locally rigid) — adoption is piece-level.
(2) fitted pieces are cell-space, not mm — an affine bug that ate
a full sweep round-trip before the funnel caught it.

- DCCF full: lift_8 +182.44 (6 joints, 14 sharps + 3 jogs gone,
  17.9mm spent across 0.3–7.3mm/joint). Best DCCF full-board ever.
- tube111 full: +38.43 (1 joint, 2 sharps + 1 jog). Sharpest joints
  (135°) gate on room — honest capacity limit, not the knob.

## Where this is going (2026-11-24)

Note: this program is developing new routing technologies, not
tuning the current router. The museum — 13 opt-in avenues, the
gallery preset, shape-only re-ranking — exists so that some day in
the future we can revise the scoring weights and pick an optimal
router plan (or two) for integration into the UX/GUI. Until that
day: no defaults change without the flip gauntlet (same net-set,
routed-count parity, DRC clean, bounded wire, fast loop green),
and every score stays recomputable from saved features so that
re-weighting never requires re-routing.

## Lift vs tube111's resistant joints (2026-11-24, capacity limit documented)

Pushed Stage L at the five identical 63.4° tube111 corners plus the
gated 69-135° ones: leg-relative rungs, apex-drop, unpinned span,
forced spanning refit (chain 4 + G1 + chain deg 30), tent -> cosine
-> quarter-sine profiles, leg-scaled bump radius. Verdict: all still
veto (kink/gate). The funnel diagnosis is the finding:

- Displacing quantized waypoints recreates sharps at raster angles
  (26.6° = (2,1) steps, 63.4° = (1,2) steps) — the refit staircases
  the bump instead of bridging it, because 1-cell micro-legs sit
  below every min-leg floor and no sweeper spans a 26° staircase.
- The residual sharp sits at the tent edge (~R from the apex), i.e.
  the repair *moves* the corner instead of opening it.
- DCCF adopts the same machinery (+182.44 full-board) — where room
  exists, the lift works; where the board is a raster staircase
  with no clearance behind it, no post-pass can span it.

This is the post-processing wall again (same as G1/rivers): the
corner that needs room has none to manufacture. Parked as a
documented limit; the stage itself ships opt-in on its DCCF record.

## Seed ladder — re-placed views of tube111 (2026-11-24, knob banked)

Placement is a deterministic sim from filed positions, so "another
view" needs a perturbed input: `place_board.py` grew `--jitter-mm`
+ `--seed` (seeded uniform xy perturbation before stage 1; ghosts
untouched; 0 = byte-identical to before; same seed = identical file,
verified by hash). Seeds 1-3 at 1.0mm all finish legal and route
MORE nets than filed (53/53/55 vs 50, wire flat) — every jittered
equilibrium connects better than the filed positions.

Full-net per seed (baseline / gallery_m_spline / lift_8 / viajog_8,
deltas vs same-seed baseline — never cross-seed):

- s1: gallery +172 (9 sharps+8 jogs), viajog +132, lift +20 (1 joint).
- s2: gallery +555 (50 sharps, +1 net), viajog +377 (28 sharps+10
  jogs), lift flat (8 gates). The single best routing view so far.
- s3: gallery +112 ≈ viajog +112, lift flat (5 gates + 3 kinks).

The worst corners move with the basin (filed maxkink 135° ->
83-98° across seeds) and winner rankings reorder per view, but the
gate wall follows density, not equilibrium: seeds 2/3 gate every
lift candidate. Resistant corners are intrinsic to netlist +
footprints, not to one equilibrium — placement gives better views,
not a different wall. DCCF ladder left as follow-up.

## Full-aspect matrix on clean boards (2026-11-24, all avenues × 4 boards)

`place_board.py` grew `--extra-passes` (re-legalize at 2000 iters
until the geometric audit is clean; default 0 = classic pipeline).
That audit caught a real bug the proposal legality hid: the jitter
block moved LOCKED footprints in the tree while `apply_deltas`
correctly skipped them in the model (tree/model divergence —
`_apply_stage` now skips locked/uuid-less exactly like the model,
and the jitter block never touches them). Locked parts are now
bit-stationary; all three seeds audit fully clean (0 overlaps,
0 walls — strictly cleaner than the filed fixture, which carries
D4/D5 1.15mm² + D4/SW1 0.20mm² + 2 wall violations).

Full-net, 29 candidates (all non-ladder avenues + gallery family),
per board, deltas vs same-board baseline:

| candidate | filed (50/63) | s1 (62/63) | s2 (55/63) | s3 (54/63) |
|---|---|---|---|---|
| gallery_m_spline | +376 | REJECTED | +466 | -367 |
| effort_3.0 | +147 | REJECTED | -75 | -469 |
| viajog_8 | +126 | +163 | +189 | +72 |
| viajog_4 | +60 | +75 | +112 | +54 |
| reflow_tol1.4 | +34 | 0 | +166 | 0 |
| lift_8 | +38 | +29 | +20 | 0 |
| snap_hotcaps | +84 | -110 | +10 | -30 |
| pair/polish/g1/chain/retry/splfit/river | 0 | 0 | 0 | 0 |
| spline_16 / gal_spl_only / hot_full | -828..-1683 everywhere | — | — | — |
| gallery == viajog_hotcombo bit-for-bit, all 4 boards | — | — | — | — |

Universals: via-jog wins everywhere (the only avenue positive on
all 4 boards); spline_16 and everything containing it is
catastrophic everywhere (poison confirmed universal, -148 worst
board to -1683); pair/polish/g1/chain/reflow-base/retry/splfit/
rivers are flat zeros on all 4 views. Board-fragile: gallery_m_spline
(+466 to REJECTED), effort_3.0 (+147 to REJECTED), snap_hotcaps
(+84 to -110). gallery's non-viajog, non-spline components
contribute nothing anywhere (bit-identity with viajog_hotcombo).

## Lift hardening reverted (2026-11-24, bisection)

The piece-level local verdict + quarter-sine/apex-drop hardening
(4e9a188) regressed full-net lift: DCCF +182.44 -> +18, filed
+38.43 -> 0, s1 +29 -> 0. Bisected by swapping in the 6b90dbf
lift.py: +182.44 reproduced bit-for-bit, so the verdict change is
the sole cause. Mechanism: the new bar demands zero sharp pieces
within lift_dist of the corner AND no net-wide increase — but the
score (piece-derived `sharp_joints`, clearance-gated) already IS
the board-level piece verdict, and a repair that net-removes
sharps while leaving a small residual kink nearby fails the local
bar while improving the objective. `lift.py` reverted to the 6b90dbf
record; the funnel's valid residue (waypoint bookkeeping can
mislead) is moot against a piece-derived score. Salvageable idea
kept as future work: use piece-joint stats for joint RANKING,
never for veto.

## Weight review Phase 1 — stability edges (2026-11-24, `scripts/rescore.py`)

Score is linear in weights, so per-axis each candidate is a line and
rankings change only at pairwise crossings — computed exactly, never
sampled. `default_score` grew `veto=False` analysis mode (lost nets
priced at bounty each instead of -inf; harness default True,
behavior identical). All banked rows recomputed; wire excess maxes at
0.9–3.1% over baseline, so the wire price NEVER flips any board
(the caps do the work, not the weight — the gallery wire=0 shadow
scheme is moot too).

Robust (top holds at current point, all 64 plausible-box corners, and
wide axis intervals):
- s1: viajog_8 top everywhere (64/64 corners; bounty axis unflippable).
- filed/s2: gallery_m_spline top (56/64, 54/64 corners).
- spline poison and all flat zeros are structural (0·w = 0; bounty
  can't lift them — routed_delta is 0 too).

Fragile, with exact break-even prices:
- s3: viajog_8 top, but gallery_m_spline (+1 net, shape -417) takes
  the board iff a rescued net is worth >= 489 (~49 sharps).
- filed: gallery_m_spline loses only to effort_3.0 via arcs-weight
  (> 24.88) or 8/64 corners.
- s2: gallery_m_spline loses via jog-weight > 375 (moot) or arcs
  outside [-120, 73]; corners 54/8/2 (gmspline/effort/snap).
- DCCF: lift top (lift_8/far tie); gallery_m_spline takes 20/64
  corners, gallery 8; loses via arcs-weight > 9.79 or sharps < 1.76.
- effort_3.0 tops 8 corners on filed/s3 without ever deserving trust
  (REJECTED on s1, -469 on s3 at current weights).

Veto-off revelation (the veto decision input): s1's best shape is
gallery_m_spline at 280 AFTER paying -50 for its lost net (vs
viajog_8's 163) — the veto buries the best-shaped s1 final. s3's
veto-off ranking equals veto-on (no rejected rows). Filed/s2 veto-off
tops match veto-on.

## Weight review Phase 2 — blind fit (2026-11-24, `scripts/fit_weights.py`)

19 frontier finals rendered (`scripts/render_frontier.py`, exact
candidate overrides, no flag drift), shuffled blind, 13 pairs voted:
8 ties, 5 decisive (P2 s3-gmspline, P3 filed-viajog, P4 s2-viajog,
P5 s2-reflow, P11 dccf-gmspline). LP fit over the 5 inequalities
(exact, scipy HiGHS) + per-weight feasible intervals + drop-one
sensitivity. Current scheme (10/10/50) reproduces ONE of five (P11).

Eye-conformant region (all 5 held): sharps [0, 0.10], jogs [0, 0.08],
bounty [0, 1.13], radius/arcs carry (separating center: radius 10 —
box ceiling — arcs 1.8, everything else 0). P3/P4/P5 margins 0.02–0.03:
reproducible but knife-edge; P11 alone is robust (1.24). Drop-P3
changes nothing (P5 binds); drop-P5 relaxes to comfortable slack with
sharps [0, 1.05], jogs [0, 5], bounty [0, 20] — same qualitative
verdict. Wire is unidentified by votes AND data (free everywhere);
radius unpinned (free in-box, wants out).

Load-bearing consequence: the votes cap rescued-net value at ~1–20,
not hundreds — P2's +1-net winner is carried by its radius/arcs, and
any bounty above ~1.1 breaks P3. Either nets are worth ~1 point (hard
to square with "room for congested nets"), P3 is noise, or net value
is net-identity-dependent (nonlinear — out of scope, recorded).
Guiding purpose recorded: base routing is good; beautify to free room
for congested nets. Implied future feature (congestion headroom
freed, first-class) parked.

## Weight review Phase 3 — ratified single scheme (2026-11-24)

Decision (bounty-by-purpose): weights UNCHANGED (10/10/2/2/30/50),
veto SOFTENED to a linear price (-50 per lost net, no -inf), P3
accepted as noise. `default_score` is now a single code path with
provenance tags per weight; `veto=True` keeps the legacy hard gate
for back-comparison only. Banked tracked JSONs rescored in place
(`rescore.py --rewrite`): only the two s1 REJECTED rows changed
(effort_3.0 -> +143.5, gallery_m_spline -> +279.8 — the veto had
buried s1's best shape). `gallery_score` remains a wire=0 lens, not
a rival scheme; `rescore.py`/`fit_weights.py` stay as the audit
trail (explicit-veto analysis unaffected).

Recorded residuals (eye vs scheme): P3/P4/P5 contradicted at any
purpose-held bounty (reproducing them requires counts ~0.1 and
bounty ~1 — rejected); P2/P11 reproduced. The scheme bets that P3
is noise and rescued nets are worth 50. If a future blind round
reproduces P3/P4/P5, the counts come down, not the bounty up.

## Mechanism excision (2026-11-24, rollback: branch/tag pre-excision)

Weight review + full-aspect matrix decided what stays. Excised in
phases (80102e4 / 3a75b60 / 4bfc536 / e4afcde), ~99 tests removed
(1013 -> 914 collected), full suite green, spot checks bit-identical
(DCCF lift_8 +182.44, s2 viajog_8 +188.93, s2 reflow +165.77):

- KEEP opt-in: viajog (universal +), lift (DCCF +182/filed +38),
  reflow (fragile wins + the only pro-mechanism eye vote).
- EXCISED stages: hot_retry, rivers, pair-join (helpers stay for
  lift), spline-pass (spline.py gone; smooth_pass keeps no relax).
- EXCISED smoother internals: g1/chain/snap/splfit code paths from
  biarc fitter + smooth core/pass + all refit call sites; tangent
  snap section gone. Shared helpers kept (noisy sweeps, joint
  gate, tangent fillets/stubs, _chain_joints_ok).
- EXCISED presets/flags/candidates: hot preset + --hot, --pair,
  --spline, --g1/--chain/--snap/--splfit/--rivers/--hot-retry flags,
  40+ dead candidates. Gallery rebuilt over survivors (viajog +
  reflow + lift): s2 probe gallery +275.8, viajog contributing
  ~123, reflow ~90, lift ~0 in composition.
- PARKED (nothing to excise): refine/effort/polish core params.
- One live bug caught by the audit: a Phase C edit dropped
  lift's refit call out of its loop scope (NameError, caught as
  error:8 vetoes) — fixed, verified bit-identical before commit.
  The per-phase commits + pre-excision branch exist for rollback.

## Productization: finishing smoothers into the standard flow (2026-11-24)

Jargon out, good stages in. The gallery preset is dissolved (no
combined preset; smoothers stay individually addressable), the
shape-only lens is `shape_score`, and `museum` is gone from code
(f968c78). History keeps its names: banked JSONs, ballot labels,
and the sections above are the log.

Wire-in: `viajog_max_nets` 0->8, `lift_max_joints` 0->8,
`reflow_max_nets` 0->8 with `reflow_wire_tolerance` 1.10->1.40
(the winner pair; base reflow_8 was flat). Pipeline stages
already gate on >0, so no pipeline edits; 0 remains the off
switch for all three. Full suite 914 green — triage was two
default-pinning assertions (lift/reflow) updated to the new
defaults, plus one reflow on-vs-off test re-isolated (its `off`
leg now disables all three smoothers explicitly).

Spot checks (new-default baseline rescored vs banked baselines,
routed parity held in all): DCCF +270.1 (was lift_8 +182.44),
s2 +374.7 (was viajog_8 +188.93 / reflow +165.77). Combined
smoothers beat each single stage; worst case on any board
measured is a no-op, never a regression. Legacy byte-identical
defaults are intentionally gone — the standard flow now finishes
what it routes.

## Space awareness, Phase 0: the prize (2026-11-24)

Raw-copper order probe (`route_raw` under 5 seeded tangle-group
orders, filed boards, no finishers): tube111 routes 50-51 of 63 per
trial with **20 order victims** (routed in some trials, failed in
others) and 3 never-routed (intrinsic — out of scope); union ever
routed is 60. DCCF routes 50/50 in all trials (prize there is wire:
3425-3603 spread, ~5%). Benchmark for the track: shrink tube111's
disagreement set; score everything with the ratified balanced
weights (bounty 50/net still outranks shape noise).
Per-trial table banked at `/tmp/phase0_orders.json` (scratch).

## Space awareness, Phase 1: congestion ships default-on (2026-11-24)

Correction to the earlier verdict: the balanced scores are a rough
guide, not a judge. `congestion_weight` prices not-yet-routed nets'
breakout aprons as soft A* cost (max-combined into the per-net
secondary, far below the hard gate — steers, never traps).
tube111 filed: 50 -> 57 routed (+7: C2InCV, J1-Pad4, Q1-Pad2,
R28/R30/R32-Pad1, incv_curr, outcv_curr; D3-Pad2 newly fails).
DCCF: 50/50 both ways. The DCCF shape cost (more corners on the
same 50 nets) is accepted: connected nets outrank pretty traces,
and the gates held throughout (one w20 overprice caught loudly by
the emit gate, never written). DRC marginals over pristine boards
(tube111 171 / DCCF 212 pre-existing, mostly footprint+s/oil):
congestion adds ~135/~77 KiCad clearance flags from detour copper
running closer to our clearance model — review in the app's DRC
overlay, same as the pre-existing pile. Before/after SVGs for the
eye at /tmp/congestion_eye/ (tube111-before/after, dccf-before/
after). Full suite 919 green. Dose stays 0.5 (w025 connects
fewer, w10+ adds corners faster than it connects); 0 remains the
off switch.

## Heavy finishing doses: lift 32, viajog 16 default-on (2026-11-24)

Full heavy sweep (16/32 + one tolerance step each, 5 boards):
16 is the knee for via-jog (all 32s identical, all 9 tol-ups flat);
lift_32 wins on filed (+3.5) and DCCF (+42.9: 12 fewer sharps, 26
more arcs); reflow saturates at 8 everywhere; s2 flat everywhere.
Routed counts flat on every rung (no losses). Cost ~5s per heavy
candidate. Defaults now lift_max_joints 32, viajog_max_nets 16.
Combined-defaults spot check vs banked baselines: DCCF +76.3,
filed tube111 +366.4 (routed +7 from congestion era), parity held.
Full suite 920 green. One flag: the 10-candidate single-process s3
run hung past 30 min while the same candidates finished in small
batches (~45s each) — cause unknown; run heavy boards in batches.

## KiCad DRC on product boards (2026-11-24, kicad-cli 10.0.7)

Routed filed tube111 + DCCF with current defaults, proper `kicad-cli
pcb drc` before/after refill. Refill matters enormously: stale zone
fills explain ~550 tube111 / ~480 DCCF flags (clearance + hole
clearance collapse to ~0 after refill). Refilled marginals vs
pristine (tube111 167 / DCCF 104, mostly footprint+silk):
clearance +14/+10, dangling tracks/vias present, unconnected DCCF
108->14 but tube111 4->25 (rip-up removed filed copper; 6 failed
nets + partial branches never restored it).
SERIOUS, on the clean DCCF board where all copper is ours: ~24
shorting + ~8 tracks_crossing, including a measured 0.1mm hard
overlap (B.Cu VIN track vs O6 via at 231.5,208.25 — both emitted,
no filed copper to blame). Hypothesis: stitch-then-move (finishers
drag tracks onto stitch vias placed earlier) and/or a via-site gate
escape; repro data in /tmp/drc_eval (boards + reports + uuids).
Product gaps: (1) failed/partial nets should keep filed copper
(do-no-harm); (2) emitted shorts need a debug session from the
repro. Boards: /tmp/drc_eval/*_routed*.kicad_pcb.

## Via keep-away knob + product DRC (2026-11-25)

`via_clearance_extra_mm` (default 0.0) threaded through every via
halo: pad_geom formula, marking, occupancy builders, obstacle cache
(keyed), route/search gates, finishers, emit carve-outs, stitch
siting + verify. 920 tests green. Dosage (0.05/0.10) started:
tube111 holds 57/63 at both (+34/+39 sharps, accepted shape cost);
DCCF dosage run ground on a saturated box (orphaned workers ate the
machine — process hygiene: kill strays after tool timeouts, verify
with ps before concluding a hang).
DRC evaluation (kicad-cli 10.0.7, refilled): refill removes ~500
phantom flags per board. Remaining marginals trace to a structural
asymmetry, verified in code: foreign THT-pad hard rings stop at
copper+trackhalf+guard (NO clearance; clearance is toll-only), so
KiCad flags band grazes by design. The knob closes exactly that
gap. Separately: one hard overlap (DCCF O6 via on VIN track, 0.1mm)
is a genuine gate escape with banked repro — needs its own debug
session, not a margin tweak.
Fresh s4 placement (seed 4, legal) routed 58/63, DRC: 0 crossings,
3 marginal shorts (2 share one GND stitch via) — the placement
pipeline + current defaults is the clean product path.

## Via keep-away default 0.05 (2026-11-25)

Dosage (new weights): tube111 holds 57/63 at 0.05 and 0.10
(+34/+39 sharps — accepted shape cost); DCCF holds 50/50 at 0.05
(+7% time, +21% expansions, +14/+9 shape). KiCad DRC at 0.05 vs 0:
156 vs 159 violations, shorts 24->19, clearance 18->16,
crossings ~7->4, unconnected 14->17 (noise). Smallest effective
dose ships: default 0.05. Full suite 924 green. (0.10 DCCF run not
needed: tube111 shows it doubles shape cost for the same routed
count; the dose curve is flat-to-worse past 0.05.)

DCCF 0.10 closes the dosage (same-baseline: -67.6 = 30 sharps,
9 jogs, +95.7mm wire vs 0.05's -32.5). Routed 50/50 at all doses.
0.10 doubles the price for nothing — 0.05 stands as the default.

DCCF 0.20 closes the via_keep-away dosage: routed 49/50 (O4 fails,
expansion budget exhausted — bigger halos cost search room until a
net can't fit at all). 0.20 vs same-baseline: -111 (-50 bounty,
-26 sharps, -9 jogs); vs 0.05: -78.6. Dose ladder complete:
0.0 hold / 0.05 holds + DRC improves / 0.10 holds at double shape
cost / 0.20 loses a net. Default 0.05 confirmed (already shipped).
