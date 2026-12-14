# 0025 — Relief refits its fan to an on-path skeleton, smoothed at the rule


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
ADR-0024 shipped relief in the product flow, but the shove-then-refit
output was rough: the tent displaces copper along a smooth cosine blend
that is **resampled at the 0.2 mm spark step** before emission, so a
curved shoulder ships as a fan of ~40 tiny chords. On tube111 s21 the
relieved nets gained dozens of brand-new 18–26° joints (C1InCV +45,
C2InCVLED +25) that were not in the routed copper — visible squiggles.

## Diagnosis

The fan survives both simplifiers in the relief path:

- `_emit_chain_copper._track_run` merges only *exactly* collinear dense
  steps (cross ≤ 1e-6); a curve never qualifies.
- `collapse_noisy_windows` collapses *jagged* or *dusty* runs; a smooth
  uniform fan is neither, so the biarc refit treats it as a clean chain.

Profiling a single big-net refit gave 43,360 broad-arc attempts and **2
adopted** — the smoother is not idle, it is clearance-starved: the
displaced shoulder hugs the narrow free corridor, so a wider arc or a
straighter chord re-enters a blocked cell. The old refit also capped arc
radius at ~1 mm (`max_radius_cells=10`) and gated every span with a 1-cell
corridor, far stricter than the rest of the board's fillets.

## Decision

Smooth the fan **on the already-vetted centerline**, never by relaxing the
clearance the relief bought:

- **Coarser on-path skeleton before fitting** (`_refit_chain_copper`):
  collapse the dense `moved_pts` with a Ramer-Douglas-Peucker pass at a
  small **mm-space** sagitta (`_SHOVE_REFIT_SAGITTA_MM = 0.12`, grid-
  resolution independent so a coarse 0.5 mm test grid is not over-
  simplified). RDP keeps the endpoints, so the single-frame weld holds; a
  merged chord deviates from the vetted path by well under the relief
  margin, and `fit_branch_runs` re-gates every span, so an over-merged
  chord that would open a squeeze is rejected and the chords stand.
- **Real arc radii** at the fit: broad corner fillets up to
  `_SHOVE_REFIT_MAX_R_MM = 4.0` (was ~1 mm), `moved=None` (gate all
  proposed copper — fail closed), grid still built at the relief rule.
- **Adoption by total roughness, not the single worst joint**
  (`_polish_payload`): the old gate compared only `_candidate_max_turn`, so
  a refit that left the 90° pad exit intact but kept a 16-step fan read
  as "not sharper" and was reported adopted while shipping rough. New gate
  compares `_candidate_roughness` (sum of every joint turn) and requires a
  strict drop (`_ROUGHNESS_GAIN_DEG`) plus a non-sharper worst joint. The
  hard `if not refit_arcs: return False` is gone — a pure chord reduction
  counts, since it removes the fan too.
- **Never un-relieve to stay put**: the refit may trade a rounding hair of
  margin, but is vetoed if it pulls a net the chords cleared to ≥ the rule
  back **under** the rule — that is what would make the next sweep re-shove
  it (the oscillation the author flagged). Nets already corridor-bound under
  the rule refit freely (nothing to give back).
- **Multi-sweep churn guard** (`shove_relax_board`): a net relieved on one
  sweep is not re-proposed on a later one. Re-shoving smoothed copper
  re-fans it (measured: a net went 22→58 tracks on sweep 2 for no gain the
  corridor could give). Sweep ≥2 still retries nets that *failed* relief.

## Notes

- Net effect on s21 (relief-only small-angle joints): C1InCV 47→6,
  C2InCVLED 28→5, C2InCV 11→2; tracks 70→19, 48→21, 18→11. Wire cost
  unchanged (~+11 mm, ~1%).
- Genuinely pinned squeezes stay rough and that is correct: `Net-(R40-Pad1)`
  keeps ~10 small joints because it is anchored at both ends (vias/pads),
  so no broad arc fits without breaking a joint — the same refusal ADR-0023
  documented. Roughness there is the shape of the only legal path.
- Deferred: option (b) from ADR-0023 (inflate the fit's blocked mask to the
  relief floor so arcs stop attempting to re-enter the band). The RDP
  skeleton + max-radius bump made most fans collapse without it; revisit if
  a smooth-but-blocked shoulder survives.

`tests/test_shove_propose.py::test_rdp_collapses_smooth_arc_endpoints_kept`,
`test_refit_reduces_total_roughness_and_holds_relief`, and
`test_refit_declines_when_it_would_unrelieve` pin the refit;
`tests/test_flow.py::TestReliefShove::test_churn_guard_never_refans_a_relieved_net`
pins the sweep guard.
