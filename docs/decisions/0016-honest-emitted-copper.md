# 0016 — Honest emitted-copper accounting; egress escapes; late lift off

Date: 2026-12-03
Status: accepted

## Context

Seed-2 tube111 shaping produced visibly awkward copper that every stage
gate approved: `Net-(J2-Pad1)` +36% wire with a 134-degree hairpin,
`Net-(Q2-Pad1)` +66%, `Net-(R32-Pad1)` a 15-degree needle past its
southern pad, `C1TubeIn` +49% with three new sharp corners. Routed
copper was clean in all four cases; the damage appeared between the
`viajogged` and `polished` stage snapshots, and polish's own report
showed `wire_before_mm == wire_after_mm` to 15 decimals.

## Investigation

Stage-by-stage snapshots (`record_stage_trees`) first blamed lift's
outward tent, but md5-identical reruns with lift on and off proved
`apply_polished` authors byte-identical damage either way; lift's only
adoptions on that board were `R40-Pad1`/`C1Output`. The mechanism is
shared machinery, not one stage: refits lengthen the *emitted* copper
while the *measured* quantity stands still —

- smoother/piece wire (`_smooth_result`, `_cand_wire_mm`) scores
  branches and fitted pieces; emission (`routes_to_tracks_vias`) draws
  branch-by-branch from the same objects, so small divergences
  (waypoints moved but wire carried, chords vs arcs, arc-length
  approximations) compound into approvals of copper the metric never
  saw;
- every adoption gate compares relative counts (`sharps_after <=
  sharps_before`), so replacing five staircase joints with one hairpin
  reads as an improvement; no gate scores the final `Track`/`Arc`
  objects or the tree.

## Decision

1. **Measure what ships** (`routing/measure.py`): per-net emitted
   wire (true arc lengths), straight-seg sharps/traps (swoop
   convention), small arcs (radius bar), arc-involved G1 tangent
   breaks, worst turn — rebuilt from emitted `Track`/`Arc` objects,
   never from in-memory fields. Full-board measure is sub-millisecond
   on tube111; no caching needed.
2. **Polish keep-if-better compares emitted copper** (`polish_routes`
   adoption): convert each candidate exactly as the writeback would,
   measure it, adopt on strictly-shorter shipped wire or, within
   tolerance, a Pareto shape improvement (no curvature metric
   regresses, at least one improves). Report `wire_before/after_mm`
   are now emitted lengths, plus per-net `emitted_before/after`.
3. **Stage F egress** (`routing/egress.py`, pre-reflow): nudge the
   first interior waypoint of each pad exit onto the pad long axis
   (broadside exits for heat flow, no acute etch wedges), capped at
   1 mm, tight wire cap, same fitted-copper gates as the other
   stages. 10 exits fixed on the seed-2 board (e.g. Feedback 90°→0°
   for +0.002 mm), 6 vetoed, zero copper lost.
4. **Late lift off by default** (`lift_max_joints` 32→0; stage code
   and params stay for experiments).
5. **Report-only emitted keys** (`report["emitted"]` per-net
   before/after) on the lift/egress/reflow/viajog writebacks, built
   from the already-converted track lists — visibility without
   adoption changes.

## Consequences

- s2j5nt scorecard: the four nets ship exactly their routed copper
  (lengths and corners unchanged through every stage); board totals
  1259→1263 mm (+0.3%) with sharps 246→217, traps 132→105.
- Fast tier 253 passed, structural 446 passed (incl. new
  `test_measure.py` / `test_egress.py`).
- Deliberately NOT done (gates come later): no new vetoes anywhere;
  stages that spend wire/curve report it honestly, adoption keeps the
  existing keep-if-better shape with honest inputs.

## Follow-ups

- Polish's internal wire vs emitted wire can still diverge mid-refit;
  the adoption now measures the output, so the divergence no longer
  ships — but the smoother's own accounting deserves the same
  treatment if it misleads rung selection.
- `tangent_exit_stubs` (polish-internal exit repair) overlaps egress;
  consolidate if egress proves sufficient.
