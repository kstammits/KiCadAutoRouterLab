# ADR-0030: tidy snap deadband 5°; legalization repulsion stays 2e-9

Date: 2026-12-11
Status: accepted (ratified by Karl 2026-12-11)
Pinned by: none named (preset tuning; evidence is reproducible via
  `scripts/sweep_placement.py --combos coarse|fine|legal12`, seeds 31+,
  jitter 4 mm, placement-only scoring through `tidy_metrics`)
Implements: `scripts/place_board.py` TIDY mirror, `ui/app-params.js`
  REGIME_PRESETS.tidy, `src/kicad_autorouter/placement/align.py` row
  deadband constants
Supersedes: nothing.
Alternatives rejected: legalize `repulsion_k_N_m2` 0.75/1e-9 (prize
  unproven at n=12, price proven); tidy attraction, tidy repulsion, tidy
  `align_radius_m` variations (all inside seed noise); repulsion 4e-9
  (collapses legality 2/6 with 4 wall violations).

## Context

The tidy-success metric program (`m_orient / m_row / m_col / fill / m_gap`)
steered an OFAT knob sweep over the legalize and tidy regimes on tube111
(seeds 31-42, 4 mm jitter, placement-only, paired per seed so basin noise
cancels). Findings that outlive the sweep:

- **Tidy deadband 5° is the clean win**: `m_orient` +0.046 on all 6 seeds
  with every other float neutral. A 10° stop band under-snapstraightened
  neighborhoods that were consensus-eligible for a tighter target.
- **Row structure is not tunable at these knob surfaces.** `m_row` moved
  ±0.01 (seed noise) under tidy attraction ×0.5/×2, tidy repulsion,
  neighborhood radius {10,20,30} mm, and the row-hold tolerance constants.
  The flatness is structural: legalize's unjam hops scramble consensus,
  and tidy's consensus gating rebuilds nothing. Row-building needs a
  mechanism change, not a constant change.
- **The row-hold deadband halving (1.0/1.5 → 0.5/0.75) measured as a
  no-op** on 6 seeds (m_row baseline 0.281 unchanged). Kept as a tighter
  slot definition — it makes tidy aim higher at zero observed cost.
- **Legality is a binary per seed and n=6-12 cannot rank a ~16% effect.**
  The repulsion ladder produced non-monotonic legality (6/6 at 1e-9, 3/6
  at 1.25e-9, 6/6 again at 2e-9-adjacent points) — basin lottery, not
  physics. Low repulsion reproducibly pays `m_col` −0.02…−0.04 (18
  seed-runs) for a legality delta of paired net +2/12 (p ≈ 0.5).

## Decision

1. Tidy preset `align_deadband_deg` 10 → **5** (place_board mirror +
   REGIME_PRESETS). Engine default and cluster/legalize presets stay 10.
2. Legalize `repulsion_k_N_m2` stays **2e-9**: the low candidates'
   legality prize needs n ≈ 50 to be proven; their column price is
   proven. Do not spend columns on an unproven prize.
3. Row-hold constants stay halved (0.5/0.75) — no measured effect, kept
   as the tighter aim.

## Reopening rule

A repulsion preset change requires a ≥50-seed paired legality test with
`m_col` tracked (the harness: `--combos legal12 --n-seeds 50`). A
`m_row`-lifting change requires a mechanism (consensus rebuild after
unjam, row-target memory in legalize), not a new constant sweep.
