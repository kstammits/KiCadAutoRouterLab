# 0040 — The terminal merge converts vias at the boundary; emit takes both copper shapes

Date: 2026-12-17
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/flow.py` — `apply_straight_merges` converts each
clean net's model vias to output copper (`_OutVia`, the
`model_copper_for_nets` shape) before the final `apply_routes_to_tree`
commit; `routing/output.py` — the `_emit_tree` via branch tolerates model
`Via` (Point positions) exactly like it tolerates model arcs, and
`apply_routes_to_tree`'s docstring documents the dual shapes.
Pinned by: `tests/test_output_taps.py::test_merge_with_vias_commits_and_keeps_them`
and `::test_emit_accepts_model_style_via` (structural; the ladder+via
commit contract and the emit duality) and
`tests/test_straight_merge.py::test_real_board_straightaways_collapse_with_clean_audits`
(behavioral; the terminal merge report is non-null on tube111 — pre-fix it
was silently null on every routed seed). Product outcome = w64cap_s32
re-route, verified by hand.
Supersedes: nothing. Refines: 0031 — the terminal merge stage now actually
commits on boards whose merged nets carry vias (it never did: the commit
crashed and the caller's `except Exception: pass` swallowed it); 0003/0022
— gate semantics unchanged (the candidate already carried the tree's
original vias, and `rip_up_nets` rips vias, so the re-emit is exactly-once).

## Context

The ADR-0031 terminal merge re-emits each clean net's copper with
`apply_routes_to_tree`, re-adding the net's arcs (dual-format tolerant in
`_emit_tree`) and vias. The via branch subscripted `v.position[0]` — but
model `Via` carries a `Point` position (not subscriptable; output `Via`
carries a tuple). On any board where a merged net had a via, the final
commit raised `TypeError: 'Point' object is not subscriptable`, and the
caller's `except Exception: pass` swallowed it: `straight_merge_report`
stayed null and the stage shipped nothing. This was live, not latent:
reproduced on the tube111 fixture (487 tracks → 381 merged, 93 vias —
crash) and the w64cap_s32 shipped board (957 → 457, 74 vias — crash).
ADR-0038's "merge exonerated (committed nothing)" note on s34 was a masked
crash, not exoneration — the merge stage had never committed on tube111.
Every other `apply_routes_to_tree` call site converts model copper first
(`model_copper_for_nets`, `_OutVia` at the shave/polish sites); the merge
stage was the only exception.

Measured blast radius of the fix (s32 shipped board): 51 nets have merge
candidates, 34 pass the existing gates (spark@`shove_pressure_mm`, shorts,
single-island) and commit 183→88 tracks (−95, chords bridging voids) with
13 vias re-added exactly once.

## Decision

1. **Convert at the boundary.** `apply_straight_merges` builds `keep_vias`
   as output copper (`_OutVia`, tuple positions), mirroring
   `model_copper_for_nets` — the established model→output convention in
   flow.py.
2. **Emit tolerates both shapes.** The `_emit_tree` via branch accepts a
   model `Via` (Point position) exactly like a model arc, and the dual
   shapes are documented on `apply_routes_to_tree`. The arc duality in the
   same function was the precedent; this closes the crash class for future
   call sites.
3. **No gate change.** The candidate model at the commit probe already
   carried the tree's original vias (`rip_up_nets(tree, set(), set())` is a
   no-op — the `[]` only means "no extra vias"); the final commit rips up
   clean nets' copper including vias and re-adds them exactly once. The
   gates (spark/shorts/islands) see the same copper as pre-fix.

Alternatives rejected: convert at the call site only (leaves the emit
brittle for the next model-copper caller); emit-tolerance only (the
boundary conversion is the flow.py convention and the merge stage's intent
should be explicit); switching the merge gate to `clearance_mm` instead of
`shove_pressure_mm` (a separate behavioral change — more nets would commit;
noted for Karl, not this fix); per-net early bail instead of the global
`len(merged) >= len(tracks)` (ADR-0039 splits inflate the merged count, so
a rest-heavy board could silently no-op the stage — no observed effect on
tube111; noted for follow-up).

## Consequences

The tube111 behavioral test now asserts the terminal merge commits (report
non-null with changed nets) — pre-fix that assertion failed silently
behind the null report. w64cap_s32 re-route (`mergefix_s32`, wall 511 s):
**62/63, GND-only failure holds**; `straight_merge_report` non-null for the
first time — 32 nets committed, `added_mm` −2.059 (chords bridge the
sub-width voids and drop drift slivers; the merge is net-copper-negative
here), sign-off audits clean (`copper_dangling`, `connectivity_splits`,
`copper_shorts` all empty), search fingerprint identical (wire 1426.1,
exp 2532060). The joint census confirms ADR-0039 end-to-end: `rests_
remaining` 0 (the tap-aware merge emission splits rests before hygiene
sees them; its own `splits` is 0), C1TubeOut the only rejected net.
Shipped copper changes board-wide on tube111 (the merge now commits where
it previously crashed): the mergefix battery that re-validated s31-s36
also exposed two copper-loss shapes the union-based gates cannot see —
fold erosion and bridge-orphaned joints (0041) — and the guardfix battery
is the final re-validation. ADR-0038's "merge exonerated" note is
corrected by this record; 0038's relief-gate conclusions are unaffected
(the offenders were in the merge input regardless).