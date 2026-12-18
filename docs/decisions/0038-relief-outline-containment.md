# 0038 — Relief adoption is gated by outline containment

Date: 2026-12-17
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/flow.py` — the Stage R adopt gate re-vets each relief
candidate against the board outline (per-net edge-overhang audit) before the
shoved tree is committed; a candidate that would move copper past the cuts is
refused, fail-closed like the shorts revet.
Pinned by: `tests/test_flow.py::TestReliefShove::test_relief_never_ships_copper_past_the_outline`
(behavioral; edge-hug N1 is proposed east past the cuts, the gate refuses it,
the tree ships the original copper) and
`test_relief_adopts_an_interior_move` (control: the same squeeze away from the
edge is adopted — the refusal is containment, not a blanket veto). Product
outcome = w64cap_s34 re-route, verified by hand.
Supersedes: nothing. Refines: 0003/0022 — "shaping commits only audit-clean
copper" now includes the sign-off's edge test at the Stage R adopt point;
before this, "audit-clean" for relief meant shorts + islands only.
Alternatives rejected: board-awareness inside `propose_shove` (the proposer is
net-local and carries no board knowledge; coupling it to geometry would still
need the gate to re-vet, so the check belongs at adoption); a post-pass that
retracts or re-routes escaped copper after commit (teleport-after-commit
violates the dynamics contract and the tree-is-truth ordering — the fix must
prevent the commit, not undo it); relaxing the sign-off edge audit (the audit
is the product contract; sign-off stays report-only, the gate enforces).

## Context

w64cap_s34 (window_margin_cells 64, max_terminals_per_net 24, effort 2.0)
failed +12V at sign-off with 0.708 mm of copper past the east region edge.
Per-stage snapshots put the escape on Stage R: `routed` through
`polish_routes` carry 137 +12V elements, none outside the exact polygon; the
`shoved` snapshot carries 118, six outside (0.40–0.71 mm deep), and the same
six persist to the final tree. The wider window reroutes the +12V trunk
closer to the east edge (legally — the per-net band wall caps it at x ≤ 103.0,
edge at 103.55); the trunk's spark pressure makes relief propose moving it
east, and the adopt gate — which re-vets `net_shorts` only — adopted the
candidate. `shove_propose` has no outline, `covers`, or `inside_board`
awareness at all, and no edge audit runs after the polish gate, so the moved
copper was committed straight into the shipped tree; sign-off then reported
the overhang but could not un-ship it, failing the net anyway. Merge was
exonerated (`straight_merge_report: null`, committed nothing; the offenders
were already in the merge input).

## Decision

1. **The adopt gate enforces containment.** Before a shoved candidate is
   committed, its per-net edge overhang is audited against the board outline
   (`_audit_board_edge_overhang(cand, {net})`); a hit refuses the adoption.
   The check fails closed like the shorts revet: an exception marks the
   candidate dirty.
2. **A refused net keeps its pressure and ships its legal copper.** The skip
   is recorded with an explicit reason ("shove would move copper past the
   board outline") in the sweep report. Relief is an optimization, never a
   license to dirty copper: an edge-hugging net stays pressured (the spark
   report still flags it) and ships the position routing legally gave it.
   The real fix for such a net is a route that never hugged the edge — the
   search's job, not relief's.
3. **Sign-off stays report-only.** The audit at the end of the pipeline
   remains the product contract and a diagnostic; enforcement lives at the
   adopt point, where copper is still a candidate.

## Consequences

w64cap_s34 re-route (postfix, wall 571 s): 61/63 (was 60/63) — +12V
`ok=true` at the identical search (382567 expansions; total wire 1236.1 mm
unchanged), `signal_failed` empty (the C1TubeOut dangling end is gone too);
−12V and GND budget failures unchanged (both fail on base s34 as well).
`apply_straight_merges` carries the same gate shape
(shorts + islands + spark, no outline) — exonerated on s34 (it committed
nothing) and left untouched here; if a merge ever moves copper past the cuts,
the same one-line pattern applies. Legacy boards without regions are
unaffected: the audit is unconstrained without an outline, exactly as before.