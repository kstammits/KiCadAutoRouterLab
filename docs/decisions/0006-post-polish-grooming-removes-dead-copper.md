# 0006 — Post-polish grooming removes dead copper

Date: 2026-12-01 · Status: accepted

Context: routed copper carries pad-scale dust the shapers never
remove — entry stubs buried inside own pads, same-pad exit/re-entry
doublebacks (search stub retries, polish's roomiest bows), and
branch-joint overshoots that read as hairpins only across the joint
(C1InCV's blue doubleback, C1TubeOut's J1 cluster, J1-Pad4's F.Cu
excursion). Shaping only rewrites open-board copper; nobody owns the
pad-adjacent leftovers, so they ship as segments and spikes.

Decision: a final grooming stage (`routing/groom.py`, via
`flow.apply_groomed`) runs after the polish writeback in both
`run_product_flow` and `polish_board`, with three removal-only rules —
buried-trim (sub-segments strictly inside own-terminal pads),
pad re-entry shortcut (exit and re-enter the same pad), hairpin
shortcut (near-180-degree jogs, pad-adjacent entry jogs, sub-cell
nubs). Branch joints are merged first so cross-joint doublebacks are
visible; layer transitions, own-via anchors, fitted-arc branches, and
joints shared with other branches are never touched.

Safety is threefold and ordered: every single drop is vetted against
the run's original own-pad contacts (a trim that abandons a terminal
pad is undone on the spot — this caught the C1InCV diagonal that
would have orphaned R14); adoption needs strictly fewer shipped
tracks or strictly less exposed wire with neither regressing; and the
writeback commits through the final-copper audit (`commit_shaped_copper`
reverts splits/shorts). Worst case a net keeps its incoming copper.

Consequences: seed-13 tube111 ships 37 improved nets, 0 regressed,
-26mm wire, audits clean. Grooming never adds copper and never moves
transitions/vias, so DRC posture only improves. The roomiest-wire
tradeoff (polish bows) is deliberately untouched — a separate
behavior-change proposal, not cleanup.
