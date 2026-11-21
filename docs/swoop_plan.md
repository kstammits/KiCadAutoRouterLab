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
  (`stage_flight.py:287`, today only fires for crowded sibling pads)
  into direction-aware stubs for all terminals — direction from pad long
  axis (`pad_geom.py`) or away-from-footprint-center, length to clear the
  halo, walkability-gated, added to the pinned set so the pull starts at
  the stub end. Param: `tangent_stubs`.
- Octilinear snap: new pass in `smooth_pass.py` between `_smooth_run` /
  relax and `fit_branch_arcs_with_sweeps` — quantize run headings to 45°
  multiples, each snapped segment clearance-gated, reject falls back to
  the unsnapped run. Param: `octilinear_snap`.
- Tests (`tests/test_swoop_tangent.py`): stub direction on axis-aligned
  pads; snap headings ⊆ 45° multiples; gate blocks illegal stubs/snaps;
  off-parity seam.
- Why first: smallest, most visible hand-cue, zero interaction with W2–W4.

## W2 — G1 sweep fitting (`feature/swoop-g1`)

- Extend `fit_branch_arcs_with_sweeps` (`biarc.py:497`) with a third stage
  after broad-collapse + single fillets: replace runs of 2–3 consecutive
  filleted corners with one tangent-continuous biarc pair (true S-curves)
  through the *existing* tangent points, so sweeps can never overlap
  straight segs. Same `_arc_walkable` gate + wire-never-grows + radius
  floor. Params: `g1_sweeps`, `sweep_max_corners`.
- Tests (`tests/test_swoop_g1.py`): S-bend fixture → one biarc pair;
  tangent-continuity assertion (end-tangent mismatch < ε); wire
  non-growing; off-parity.
- Note: W1's 45° chains are ideal sweep inputs — test W1×W2 together at
  merge time; branches stay independent now.

## W3 — Shape reflow, polish-style (`feature/swoop-reflow`)

- Rip-up + re-route without touching search: mirror the proven
  `polish_routes` pattern (`polish.py:60` — lift one net's copper from a
  matrix holding everyone else's, keep iff gate-clean and better). Rank
  routed nets by the swoop scorer (worst `sharp_joints` / `max_kink`
  first, bounded by `reflow_max_nets`), re-run the existing smooth+fit
  ladder per net with wider-corridor / spline / G1 rungs, accept on
  **shape** (fewer sharps, larger mean radius) within the 1.10
  wire-tolerance idiom. Vias/pins never move; unimprovable nets keep
  their copper — reflow never fails a routed net.
- Tests (`tests/test_swoop_reflow.py`): worst-net ranking; on-mode never
  regresses routability nor breaches wire tolerance; off-parity;
  benchmark A/B flag (same `--spline` pattern).

## W4 — Pair-joiner (`feature/swoop-pair`)

- (a) Detect: sample per-net smoothed runs (samplers in `swoop.py`;
  `_seg_dist_mm` in `stitch.py`) and find pairs running parallel inside
  a spacing band for ≥ `L_min`. (b) Join: fit both nets' arcs to a
  shared spine (clearance-weighted average, or the roomier run) at fixed
  track-to-track spacing, gating every moved piece; keep iff *both* nets
  gate-clean and within wire tolerance. Pins/vias frozen, pairs only, no
  global solve. Params: `pair_join`, min shared length, spacing target.
- Tests (`tests/test_swoop_pair.py`): synthetic parallel-pair fixture →
  uniform joined spacing; non-parallel nets untouched; gate veto keeps
  originals; off-parity.
- Riskiest of the four (touches two nets' copper) — strict keep-tests are
  the mitigation; build last so it reuses W1–W3's gates.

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

- [ ] W1 tangent + snap
- [ ] W2 G1 sweeps
- [ ] W3 reflow
- [ ] W4 pair-joiner
- [ ] Merge / A/B decision across branches
