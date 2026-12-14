# 0023 — Relief-shove refits its own tent through the biarc fitter


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
The relief tent manufactures clearance but ships the shoulder as a fan
of dense chords (tube111 s1 `Net-(R40-Pad1)`: 11→31 track pieces, a
visible zigzag). ADR-0022's measure-then-vet chose the step; this
fixes the shape.

## Decision

- Reuse the pipeline's biarc fitter, not a bespoke fit. `arc_pieces`
  are **grid-float** (sub-cell continuous), so the grid is a unit
  system, not a snapping lattice — the relief's continuous geometry
  round-trips through it. The fitter entry is the same one lift uses
  after its own tent (`fit_branch_runs(..., exempt_ends=False,
  moved=changed)`), which collapses noisy windows to broad tangent
  sweeps and gates every span against a foreign-copper cost grid.
- `_polish_payload` runs **post-vet**: the chord candidate is already
  fully vetted, then the refit replaces it only if it (a) produces at
  least one arc, (b) is no sharper at the worst joint than the chords
  (+1 deg for cell rounding), and (c) re-passes shorts, island count,
  and the both-sides spark clearance floor. Otherwise the vetted
  chords stand. The refit can therefore only improve, never regress,
  shipped copper.
- Rounding a branch to cell centres shifts its ends by up to half a
  cell; the first and last emitted points are snapped back to the
  exact moved-chain terminals so refitted copper still welds to
  neighbouring chains (single-frame guarantee holds; without it the
  island audit would see spurious splits).
- The cost grid is built per net with the net's own copper ripped
  (its old centreline must not veto the arc) and foreign copper kept
  at the pressure rule. `propose_shove` takes an optional `params`;
  the product path (`shove_relax_board`) supplies it, unit tests and
  the single-proposal gallery pass `None` and get chords unchanged.

## Notes

- A pinned apex (vias/pads at both ends of the pressured run) is
  genuinely un-arcable in the clearances available; the fitter returns
  no adoptable arc and chords ship. `Net-(R40-Pad1)` is this case —
  correct refusal, not a miss. On s1 seven of the ten worst nets adopt
  a smoother refit (e.g. `C1InCV` shoulder → arc); near-straight
  reliefs produce no arc and keep chords.
- Deferred (user: "not sure about b"): inflating the fitter's blocked
  mask to the relief floor so arcs never *try* to re-enter the band.
  The post-refit spark veto catches it instead (coarser, all-or-nothing
  per chain — chords fall back). Fine while refit adoption is high.
- Reverted approach: a hand-rolled 3-point circumcircle fit of the
  shoulder *raised* shipped kink (74→102 deg) by breaking tangent
  continuity at the straight|arc seams. The biarc fitter is tangent-
  continuous and is the right primitive; do not reintroduce a naive fit.

`test_refit_adopts_arc_when_clear_and_legal` and
`test_refit_declines_when_nothing_to_smooth` pin both outcomes.
