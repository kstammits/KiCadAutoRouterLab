# 0031 — Shipped copper respects a minimum curve size

Date: 2026-12-13
Status: proposed (awaiting Karl's line — he ratifies after the in-flight run's tests and board review)
Implements: `routing/stage_config.py` (`SmoothingCfg.arc_min_radius_mm`, default 1.0),
`routing/params.py` (delegating property + wire key + key lists), `routing/smooth_core.py`
(`min_radius_mm`), `routing/smooth_pass.py` (`corner_min_radius_cells`), `routing/biarc.py`
(`_arc_radius_cells` + the fit-branch/_with_sweeps rejects), `routing/shove_propose.py`,
`routing/route_raw.py`, and the threading in `stage_flight.py`, `stage_smooth.py`, `polish.py`,
`reflow.py`, `lift.py`, `egress.py`, `viajog.py`. Straight-run merge: `routing/output.py`
(`merge_straight_tracks`, `_merge_collinear_tracks`, `_MERGE_COMMIT_CLEARANCE_MM`).
Pinned by: `tests/test_curve_floor.py::test_shipped_arcs_respect_the_curve_floor` (behavioral);
`tests/test_straight_merge.py` (`test_straight_run_ships_as_long_chords`,
`test_merged_run_stays_connected_and_clean`, behavioral). Both files were untracked when this ADR
was written, so per AGENTS.md nothing here counts as pinned until they are committed.
Supersedes: nothing. Refines: 0016 (measure emitted copper), 0023/0025 (relief refit + smoothing
on the vetted centerline), 0026 (arcs are anchors for the loop trim).
Alternatives rejected: a cap alone (`arc_max_radius_mm`) — it bounds big curves and says nothing
about micro-fillets; a finer smoothing grid — a sweep shorter than the grid step can never collapse,
so resolution changes the ladder, not the floor; merge-only without a floor — merges straight runs
but leaves a sub-floor arc at the joint.

## Context

Karl's call, 2026-12-12 22:57, on the s31 gallery: *"that straightaway should have been one segment!
We cant be shoving hundreds of micro-fillets into every net. This calls for a minimum curve size of
maybe a whole millimeter."* Forensics behind it: a net that is geometrically a straight run shipped as
a chain of ~0.2–0.24 mm chords with ±15° direction swing, and C1TubeIn read as "rounded blobs like
sausage links" — the fillets emitted by the fitter were legal but smaller than the smoothing step, so
each one survived, and every one of them is a piece, a joint to vet, and a thing to look at in the
gallery.

## Decision

1. **Floor on emitted curves.** A fillet/sweep arc whose fitted radius is below
   `SmoothingCfg.arc_min_radius_mm` (1.0 mm, default) is not emitted. A corner that cannot afford a
   floor-sized curve keeps its sharp joint — the sharp joint is the cheaper outcome, and it is what
   the gates already vet.
2. **One knob, one place.** The floor lives in `SmoothingCfg` and reaches the fitters through the
   delegating property and `min_radius_mm`, not as a per-stage constant. Every call site that
   smooths, refits, or emits fillets reads the same value: polish, reflow, lift, egress, viajog,
   stage_flight, stage_smooth, the relief refit (0023/0025), and shove proposals.
3. **Straight runs merge at emission.** A human-scale straight run collapses into long chords at
   tree emission (`merge_straight_tracks`), and the shaping commit gate keeps its clearance
   (`_MERGE_COMMIT_CLEARANCE_MM`). Legality is unchanged: connectivity, shorts, and the gates are
   measured on merged copper exactly as on unmerged (0016, 0003, 0027).

## Consequences

Fewer pieces, fewer joints, fewer per-net arcs to review; the gallery shows straightaways. The floor
shifts piece counts and joint legality, so the tier that decides is `behavioral`
(`-m "behavioral"`, pre-push), not the fast loop. `corner_min_radius_cells` and `_arc_radius_cells`
are named by no test of their own — the pins above assert on shipped copper, which is the bar.

Ratification note: Karl ratifies with tests and a board review after the in-flight run. Until then
`Status: proposed` and the floor is an uncommitted default in his working tree.
