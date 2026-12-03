# 0011 — Twin-start roots push goal-layer-first

Date: 2026-12-03 · Status: accepted

Context: tube111 seed 1 Net-(J1-Pad2) exits its through-hole pin on red
for 2.5mm, then hops to blue to reach blue pads — though the barrel
joins both layers and blue is clear. The stub's red and blue tolls tie
cell-for-cell (THT stamps hit both layers; future J1-Pad3 congestion
lands on both), and the old layer-0-first root order handed every tie
to red, spending a via to win a tie blue could have walked for free.

Decision: `_a_star` pushes twin roots goal-layer-first instead of
layer-0-first. Order still never overrides f: a genuinely cheaper
off-layer route wins by arriving with the lower total. No toll, weight,
or halo constant changes.

Consequences: the pin exit is blue now (verified in shipped copper);
the (90, 73.5) hop and everything south are unchanged — that stretch
is a genuine optimum, not ties (blue carries ~+480 future-breakout
congestion from R10-Pad1 and grid_cv against ~0 on red, plus the
R10/R11 pad wall; the corridor was tried and not found, recovery is
innocent). Scope is deliberately tie-break hygiene only; the southern
red is working as designed and untouched by this change. Fast suite
250 green; extended 276 green with the one pre-existing
`tube111_c2tubeout_stays_inside_outline` failure (fails identically
without this change, verified by stash).
