# 0018 — In-loop unjam hop for locked-trapped parts


Date: 2026-12-05 (recorded 2026-12-13 from git add commit 1aa97cd)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
Seeded high-jitter placements (`scripts/place_board.py --jitter-mm`) drop
movables into locked pockets where local forces equilibrate at nonzero
overlap: the run reports `stalled` + illegal and extra legalize passes
re-enter the same basin.

## Decision

Fix inside the dynamics, in the legalize flow — not as a post-pass
teleport. Two hooks share one per-part test, both on the full
stall-window cadence: (1) at each window boundary, every movable whose
own window-mean went quiet is offered a hop mid-run, so a lone trapped
part is rescued while the rest of the board is still settling (a global
verdict alone never fires when 99% of the board is still moving);
(2) at a loaded global stall verdict, a last-chance pass before
declaring stalled. A part qualifies only when loaded (contact + pull
above the settle bars) AND truly overlapping a locked same-layer body
(penetration area, never halo proximity) — blocker-perp biased toward
the pull side plus half a blocker step out, 1 mm (2 mm from trip 3).
Both escape sides are candidate landings scored by locked overlap +
wall depth (same audit math); the first landing that grows neither
wins, otherwise the part stays put and the veto consumes no trip — and
the run continues on a fresh verdict. Vises read the single
most-opposing normal. Determinism is structural: fixed candidate order
over deterministic geometry, so the same board replays byte-identically
with no RNG. Per-part trips capped (`unjam_max_trips`, 3),
run total capped (3x), then honest `stalled`.

## Scope

Legalize only (`unjam_enabled` in the legalize preset + headless
`LEGALIZE` dict). Cluster keeps grouping without
hops; tidy keeps polishing without hops. `stall_window=0` disables the
verdict, the boundaries, and the hops with it.

## Two lessons from the seed sweep (tube111, jitter 2 mm, 6 seeds)

- Force-only gates over-fire: contact + pull + stalled mean is the
  normal state of a legal halo equilibrium, so ~30 parts per board each
  burned all 3 trips and hopped legal standoffs apart (edge parts
  hopped 1.6 mm+ off the board). Fixed by requiring true geometric
  overlap with a locked body; trips fell to 0–3 per board with zero
  damage (on-seeds match off-seeds everywhere).
- Short-window detection is blind to limit cycles: the sealed-box trap
  chatters with a ~50-iter period, so no 25-iter window is ever quiet.
  Fixed by evaluating on the full-window cadence.
- Verdict-only hooks miss budget runs: the trap that matters sits in a
  board that is otherwise still settling, so no global stall ever
  fires. Fixed with the per-part boundary hook (same cadence); the
  stall-verdict hook stays as backstop. `test_unjam_rescues_trap_during_budget_run`
  pins it: off ends budget+illegal, on hops mid-run and finishes legal.
- Hops must be landing-vetted: an unvetted hop out of a locked overlap
  can land past the board edge (seed 6: D5 escaped a J2 overlap and
  stopped 0.7 mm outside the wall — worse than the trap). Fixed by
  scoring both escape sides and vetoing any landing that grows the
  locked overlap or the wall protrusion; vetoes consume no trips.

## Alternatives rejected

- Post-pass teleport/search: moves parts after dynamics stopped, outside
  wall vetting; leaves the same basin problem one pass later.
- Blind extra budget / `extra_passes` alone: same basin, and longer
  budgets can deepen attraction traps (see `si_force_laws.md` residual).
- Per-step random kicks: non-convergent churn; gated hop-only-on-trap
  keeps clean trajectories untouched (`test_placement_unjam.py` pins
  on==off with zero trips on standoff and clean boards).
