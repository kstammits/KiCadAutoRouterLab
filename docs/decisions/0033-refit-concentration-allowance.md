# 0033 — Relief refit adoption sees concentration, not just the worst joint

Date: 2026-12-14
Status: proposed (awaiting Karl's line; unit tests and the s32 board review are in)
Implements: `routing/shove_propose.py` (`_SHOVE_CONCENTRATION_GAIN_DIV`,
`_refit_no_worsen_tol`, and the sharper-joint gate in `_polish_payload`).
Pinned by: `tests/test_shove_propose.py::test_refit_no_worsen_tol_sees_concentration`
(structural; the file is tracked). The concentration geometry does not reproduce
on the existing unit boards, so the fan-collapse product outcome is validated by
board review — tube111 s32, C1InCVLED 73 tracks + 2 arcs -> 8 tracks + 2 arcs —
not by a committed behavioral test.
Supersedes: nothing. Refines: 0023/0025 (relief refit through the biarc fitter,
smoothed on the vetted centerline), 0028 (relief refits collapse per chain and
protect only relief the chords achieved), 0031 (minimum curve size).
Alternatives rejected: veto only when roughness did not improve — redundant, the
roughness guard already demands a strict drop, so the sharper-joint gate would be
dead code; a blunt tolerance bump (flat +5 deg) — it does not "see" concentration
and would admit small-gain refits that sharpen a joint for no real gain;
position-aware joint matching (compare the joint at the same spot) — heavier, and
concentration is exactly the case where the joint merges and moves, so position
matching misses it.

## Context

Karl's copper-defect inventory, item 2 (sub-floor chord fans). On tube111 s32,
C1InCVLED shipped a 0.2 mm chord fan — 69 track joints — spread across a
distributed bend. The relief refit (ADR-0023/0025, RDP skeleton + biarc fit)
exists and is enabled in the product flow, but its adoption gate vetoed the
cleanup: `shove-debug refit vetoed [C1InCVLED]: sharper joint 53.4>50.6`.
Forensics (SHOVE_DEBUG joint dump): the chord candidate carries 69 track joints,
worst turn 50.6 deg at (88.110, 44.395), roughness ~148 deg; the refit candidate
collapses the fan into 3 joints (53.4, 12.1, 9.1 deg), roughness 74.6 deg. The
refit is strictly smoother — fewer joints, about half the roughness — but its
single worst joint reads 2.8 deg sharper at the same spot, because the bend the
chords spread across many small steps is concentrated into one joint. The old
gate compared only the worst joint (+1.0 deg cell-rounding tolerance), so it
vetoed a genuine cleanup. 11 of 18 refit decisions on s32 were vetoed this way.

## Decision

The sharper-joint no-worsen tolerance widens by the roughness gain the refit
earned: `tol = 1.0 + max(0, chord_rough - refit_rough) /
_SHOVE_CONCENTRATION_GAIN_DIV`, with `_SHOVE_CONCENTRATION_GAIN_DIV = 8.0` (one
degree of slack per eight degrees of gain). A refit that earns a real roughness
drop may concentrate a distributed bend into a slightly sharper joint and still
be adopted; a small-gain refit that sharpens a joint is still vetoed. The
roughness guard (strict drop, `_ROUGHNESS_GAIN_DEG`) and the re-shove guard are
unchanged.

## Consequences

More cleanups adopt (s32: C1InCVLED went from 73 tracks + 2 arcs to 8 tracks +
2 arcs; adoptions rose 7 -> 11). The gate still protects: a refit that sharpens
a joint without earning roughness (C2InCV, `147.5>69.2`, tol 1.0) is still
vetoed. `_SHOVE_CONCENTRATION_GAIN_DIV` is a calibration constant; the safe range
is roughly (0.9, 45) — below it concentration cleanups are vetoed again, above it
small-gain sharpening starts to slip through.