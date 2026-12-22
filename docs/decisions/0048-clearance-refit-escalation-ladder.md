# 0048 — Clearance refit escalates through buffer sizes; flags record the rungs

Date: 2026-12-20
Status: proposed
Implements: `routing/clearance_refit.py` (`refit_net` ladder,
`_ESCALATION_STEPS`), `scripts/seed_gallery.py` + `scripts/batch_seed_sweep.py`
(clearance verdict in run metrics).
Pinned by: `tests/test_clearance_refit.py` (structural ladder mechanics +
behavioral overshoot adoption).

**Problem.** The 80-run jitter inventory (report §3.4) found 47/80 boards
carrying ≥1 genuine healthy-net clearance flag — 57 flags, 44 real
violations under the 0.2 mm board rule. The 0045 single-shot lateral refit
fixes what one nudge can fix and flags the rest — and the flag was
invisible downstream (report-only, never in run metrics). Karl's policy:
keep+report (flagged nets keep their copper — they route, land, and
connect), with the intent to fix. A single buffer size is wrong in both
directions: the classic `deficit + 0.02` nudge overshoots into neighbours
in tight corridors (re-scan still pressured), while hair's deficits leave
snap/extension residuals the same nudge cannot clear.

**Decision.** The refit is an **escalation ladder** over nudge-buffer
multipliers `(1.0, 0.75, 0.5)`: classic first, then progressively
gentler rungs (hair's deficits where the classic buffer's travel
overshoots into a neighbour). Every rung rebuilds the candidate from the
original geometry and faces the identical adoption gate — re-scan,
shorts, islands, dangling, at emission precision (the gate rescans the
emitted tree, so it judges exactly what ships); the first clean
candidate wins. On failure the pre-refit copper stands and the net is
flagged — keep+report unchanged, flags never feed the strip (0047). The
report's per-net `tried` list records every rung's outcome, so the
sweep is prunable against measured adoption data
(`/home/karl/jitter_sweep/inventory/ladder_measure.py`). The verdict
(`clearance_clean`, `clearance_flagged` with reason + min margin)
travels with every run's metrics next to kicad-cli's DRC sidecar — no
more silent class.

**Measurement** (57-net corpus run, 2026-12-20). 18/57 adopted, every
one on the gentle rungs (0.75×: 12, 0.5×: 6); wider rungs (1.5×, 2.0×)
won zero and failed identically to 1× everywhere — pruned (re-add only
with board evidence of the snap-residual class). Residuals, three
classes: **33 re-scan-wedged** — no lateral room in the push direction;
depth does not predict it (tube111's deep corridor flags, median
margin 0.142 mm, and DCCF's shallow 0.19 mm rails wedged against each
other alike); **5 islands** — the refit breaks connectivity at every
buffer (gate reverts safely; a fixability gap, separate investigation);
**1 pad-to-pad welded** — structural, unrefit-able. The wedged class is
the A* reroute rung's design input: those nets need a different path,
not a different buffer.

**Alternatives rejected.** Direction variants (mean vs worst push): on a
pressurized piece every sample's push points away from the violator, so
mean ≈ worst; a piece pressed by two opposing shapes is wedged under any
nudge — direction is not the lever. Iterative micro-nudge inside a rung:
the adoption gate is already the convergence predicate; discrete rungs
express the same sweep more cheaply. Deeper fixes — A* reroute of the
pressured piece with the foreign pad expanded by the deficit, and
router-level sub-cell cost awareness — are deferred to the residual
profile: the ladder measurement names the nets no lateral rung can fix,
and the wedge design follows that data, not guesses.