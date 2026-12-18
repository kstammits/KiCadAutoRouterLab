# 0039 — Shipped copper is graph-clean: rest splits and a terminal joint-hygiene pass

Date: 2026-12-17
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/output.py` — `split_tracks_at_contacts`, called at the
end of `merge_straight_tracks` and in `routes_to_tracks_vias` after
`_merge_collinear_tracks`, so every emitted chord carries its interior
contacts as real vertices; `routing/flow.py` — `align_copper_joints`, a
terminal product stage wired into `run_product_flow` between straight-merge
and refill/sign-off (rest splits, star-only sub-grid snap ≤ 0.15 mm, THT
landing center-drive, per-net delta-gated candidate commits, joint census).
Pinned by: `tests/test_copper_integrity.py` (behavioral; rest split creates
a shared vertex, an arc-tip rest splits its trunk, THT landings are driven
to pad center, an attach-fed landing is not re-driven, sub-grid ends
coalesce, a chained cluster is left alone, a dirty net keeps its input
copper, graph connectivity matches the shipped copper) and
`tests/test_output_taps.py` (structural; helper tap mechanics). Product
outcome = w64cap_s32 re-route, verified by hand.
Supersedes: nothing. Refines: 0016 (honest emitted copper — a rest contact
is now a graph node, not an overlap), 0027 (connectivity joins on real
contact — the split makes the contact a vertex the graph reader sees), 0028
(THT terminals driven to pad center — the hygiene census enforces it at the
terminal; the attach stage keeps feed-path ownership), 0031 (the merge
stage is tap-aware — a chained chord no longer eats the shared node it
passes through).

## Context

w64cap_s32 signed off 62/63 with +12V failing as a dangling end: an F.Cu
arc tip at (135.6, 89.2) rested mid-span on the chord
(135.6, 85.1)→(135.6, 91.7). Copper contact existed (buffered overlap), but
no track vertex did — `_merge_collinear_tracks` only merges collinear
shared-endpoint pairs, and a chained chord passes through a spoke node
without splitting it. pcbnew's graph reader sees an unterminated stub; our
own dangling audit agreed. The same board carried two more shapes of the
disease: THT legs landing 0.049–0.400 mm short of pad center (C1 pad 1),
and sub-grid endpoints resting on joints without a shared vertex. The
attach stage feeds multi-layer barrels to the center but does not
re-center same-layer legs that already landed; merge, graze, and polish
never split a resting track. The board's accepted state also showed the
census floor: poured GND carries ~90 track islands and +12V two, all
pre-existing — any gate that counts absolute copper defects rejects the
board's own baseline, not this change's copper.

## Decision

1. **Emission is tap-aware.** `split_tracks_at_contacts` cuts a track at
   every strictly-interior same-net contact on its span (track endpoints and
   arc tips, keyed by layer+net, rounded to 3 decimals); it never cuts a
   track's own ends and never cuts an arc. The split is copper-identical:
   halves share exact vertices and total length is preserved. Both emission
   paths call it, so chords ship with their interior nodes.
2. **Joint hygiene is a terminal product stage.** `align_copper_joints`
   runs after straight-merge and before refill/sign-off, per net, in
   deterministic order: (a) rest splits via the shared emission helper;
   (b) per-layer endpoint clusters union-found within 0.15 mm; (c) THT
   center-drive — a cluster wholly on one own THT pad's copper, no arc tip
   coincident, and no centered end already on that layer (feed guard,
   preserving 0028 ownership) drives every member to the exact pad center;
   (d) star-only sub-grid snap — every cluster member within 0.15 mm of the
   representative moves to `min(positions)` rounded to 4 decimals; chained
   and fan clusters are left alone (collapse is deferred, not approximated);
   (e) rebuild, dropping zero-length tracks.
3. **Gates enforce, not optimize.** Per-net candidate plus an assembled-tree
   re-audit: shorts absolute; islands, spark, and edge-overhang delta-gated
   against the input copper (`cand ≤ orig` island count, pressured-spark
   count at the shipped clearance — `clearance_mm`, default 0.21 — and worst
   edge overhang not worsened). Everything fails closed; a dirty net keeps
   its input copper. Spark is measured only when ends actually move
   (split-only candidates are copper-identical and resampling flips counts
   by noise).
4. **The census is report-only for one gallery cycle.** `joint_report`
   ships in `info` with `rests_remaining`, `tht_off_center_remaining`,
   `smd_off_center`, and `near_pairs_remaining`; SMD landings are reported,
   never moved. The gate line for promoting census defects to failures is
   Karl's, after a cycle of boards.
5. **Refill follows hygiene.** `_joint_nets` joins the refill trigger;
   joint_hygiene gets its own stage snapshot and polish-writeback rebuild,
   the same shape as merge/graze/attach.

Alternatives rejected: a post-pass teleport or rewire outside a gate
(0003/0022 — shaping commits only audit-clean copper; the delta gate is the
commit point); tightening the attach stage's tolerance to re-center legs
(that is the feed-path contract — re-centering same-layer landed legs is a
separate concern and would muddy 0028/0035 ownership); gating on
`shove_pressure_mm` (a shove-planning knob; at 0.5 it rejects the board's
pre-existing legal margins — the rule is the shipped clearance); fixing the
latent `apply_straight_merges` via crash inside this change (model vias with
`Point` positions reach `_emit_tree`, the TypeError is swallowed by the
caller's `try/except`, and the merge stage silently ships nothing whenever a
merged net has a via — real bug, needs its own validation and a
copper-changing blast-radius review; reported separately).

## Consequences

w64cap_s32 re-route (`jointfix_s32`, wall 437 s, effort 2.0): **62/63 —
+12V `ok=true`**, `signal_failed` empty, GND the only failure (budget
exhaustion, the one permitted under the bar). The search fingerprint is
identical to the pre-fix deterministic re-run (wire 1426.1 mm — the raw
route metric, not re-measured after terminal stages — expansions 2532060),
confirming the hygiene pass is purely post-search. Standalone validation of
the same search output (the shipped board, final gate code) committed 56
nets and rejected 1 (C1TubeOut keeps its input copper): the +12V chord is
split at the arc tip (135.6, 89.2), both C1 pad-1 legs land exactly at pad
center (125.351, 60.897), `rests_remaining` is 0, arcs (50) and vias (74)
keep identity, and the track count is exact (957 + 8 splits − 217
zero-length drops = 748). The census stays report-only for one gallery
cycle; SMD landings are reported, never moved.