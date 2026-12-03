# 0013 — Polish fanout stubs adopt on wire/sharps only

Date: 2026-12-03 · Status: accepted

Context: seed 21 shipped orthogonal stubs at pad exits that read as
noise (C1Output, C2OutCV, two on C2OutCVLED) while the same feature
reads clean on C2TubeOut. Stage-tree diffs attribute all five to one
stage: polish's `tangent_exit_stubs` row-fanout/crowded-sibling repair
(`viajogged -> polish_routes`), adopted through the fanout exit-repair
fallback. Measured adoption paths: the four bad stubs adopted on
terminal-kink/revisit tallies with emitted sharps unchanged and wire
up or flat; the good C2TubeOut stub adopted on emitted sharps 3->2
with wire flat. Foreign-copper proximity does not discriminate (the
good stub sits mid-range of the bad ones), so pressure-gating is out.

Decision: remove the `ta < tb` exit-repair fallback in
`polish_routes` adoption. A stubbed chain still competes and adopts
on strictly less wire or strictly fewer emitted sharps; reshuffling
terminal tallies without improving the emitted shape no longer
adopts. No firing change, no new machinery, no threshold tuning.

Consequences: the four s21 warts keep routed copper (verified via
stage diffs); C2TubeOut keeps its stub (sa 3->2). s1 62/63 wire
1363.8->1356.6, s2 62/63 wire 1345.1->1341.3, DCCF 49/50 wire
1907.1->1898.6 — routability unchanged, wire neutral-to-down.
Fast 250 green; extended 276 with the one pre-existing
`tube111_c2tubeout_stays_inside_outline` failure.
