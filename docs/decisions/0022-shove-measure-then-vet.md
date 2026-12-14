# 0022 — Measure the step, then vet it (measure-then-vet)


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
Supersedes the ladder-order step choice (keep the ladder, change
what it tries first). The ladder's largest-first order adopted the
biggest rung that passed the gates — frequently a leapfrog to a
fresh squeeze on the far side, or a crawl of micro-steps when big
rungs overshot. On tube111 s1 `C1InCV` the filed top pinch (0.197mm
vs GND) adopted 0.05 while the static optimum sat near 0.4mm.

## Decision

- `_measure_room` probe-walks each run's tent field (one tent per
  0.05mm grid step to 1.0mm, blend following the step — exactly the
  shapes the ladder would use) and takes the argmax of the run's
  worst sample margin. Cost ≈ 20 steps × samples × 0.5ms per
  probe — ~0.1s per run, against ~0.2s per full vet.
- The ladder tries rungs at or below the measured optimum first,
  then above it as a completeness backstop (a rung can pass while a
  statically better one trips the neighbor-side vet). Gates, kink
  steering, fallback, and payload shape are untouched; the vet
  still decides.
- Static probes only see own-side geometry, so measurement can
  neither invent nor hide a veto: a rung that fails probes can never
  adopt, and anything it prunes was doomed. Worst case the ladder
  runs as before.

`tube111` s1 result: the top squeeze adopts 0.5/0.3-style steps
instead of crawling 0.05 → 0.3, and the bottom span's measured
0.5-step lands without the J2 tail squeeze the blind 0.5 created.
`test_propose_picks_measured_step_over_biggest_rung` pins it: a
0.86-center corridor adopts 0.75 (was 0.5), far side stays clean.

## Addendum: fallback clobber + emission merge

Two follow-on fixes to the shipped relief, both measured on
tube111 s1 R40-Pad1 (filed 0.274mm, kink 47°):

- **Fallback clobber.** The ladder's no-clean-rung fallback was
  last-write-wins across below-then-above rungs, so an above-t*
  rung (0.75, a sharper apex) overwrote the measured-optimum rung.
  Fallback now keeps below-t* rungs and never lets an above-t*
  overshoot clobber one. R40 ships 0.5/t* with margin 0.767 instead
  of overshooting 0.75.
- **Collinear-run collapse.** A dense resample of a moved chain
  emitted one chord per 0.2mm point even where perfectly straight
  (R40: 11→31 tracks). Maximal collinear runs now merge to single
  tracks; the curved blend shoulder keeps its chords. R40: 31→18.

A single-circle arc-fit of the blend shoulder was tried and
**reverted**: replacing the (already smooth) cosine chords with
`straight | arc | straight` broke tangent continuity and *raised*
shipped kink (74°→102°). Smoothing the blend into a fair curve
needs a tangent-continuous biarc — genuinely continuous post-shove
polish — which is a separate change, not a fit heuristic.
