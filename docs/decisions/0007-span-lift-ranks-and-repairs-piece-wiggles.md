# 0007 — Span lift ranks and repairs piece-level wiggles only

Date: 2026-12-02 · Status: accepted

Context: span mode (Stage L, opt-in via `lift_max_spans`, default 0)
treated almost nothing on tube111/DCCF seed ladders (0/2/6/16/32/60
spans all behaved the same; +wire, +runtime, worst wiggles untouched),
which read as "the stage is broken". Forensics showed two real
defects, not a dead stage:

1. The ranker scored waypoint turning, so a window of already-smooth
   waypoints plus one real wiggle outranked genuinely wiggly runs
   (tube s12: 989-degree windows over copper holding 150 degrees of
   wiggle). Dose went to tenting smooth copper: +wire, new artifacts,
   residuals unchanged.
2. The tent dragged sharp (≥30-degree) corners along with the wiggle,
   and the refit re-laid them. In dense copper that manufactures
   wedges and new sharps, so the adoption gates vetoed the repair
   (VIN-br1 `trap`, D6-Pad1 `sharps` vetoes).

Decision: (a) rank windows by piece-level turning in the window
(`piece_deg`; qualification still requires covering a sub-sharp
piece joint, sharp-inclusive ordering preserved); (b) freeze
sharp-break waypoints through the tent and pin them in the refit so
the repair never moves joint-owned copper; (c) the pieces-grew gate
allows growth up to the pinned-sharp count in the window, since
preserved joints already paid for their boundaries.

Consequences: the replay tabulation (span attempts on final copper,
uncapped) showed dose landing on real wiggles (residual 8→4 / 20→14
windows, top 891/376-degree wiggles fixed, wire −2.1/+0.7mm). The
in-pipeline evaluation (ladder 3, sp6, final code) did NOT reproduce
this: wire −0.4/+3.4/±0/±0mm vs d0, runtime +7–49%, headline wiggles
persist in outputs, only 2–3 small-net fixes land per board. Root
cause of the gap: span runs on intermediate post-joint-lift copper
with a dose cap, so its ranking and gates differ from the final-copper
replay — replay overpromises. Lesson: evaluate span doses in-pipeline
only; offline replays are diagnostic, not decision-grade. Default
stays 0. A cap-6 replay on finished copper (Dec 2, `/tmp/span_cap6.py`)
adopted the headline 891/376-degree windows — proving stage position
causes the gap — but the adoptions were pieces-only (branch cells
unchanged, wire +0.01/+0.1mm): the metric improves, the copper does
not move. Only VR+-class fixes move copper, at +1.5mm-class wire cost.
So moving the stage post-polish would optimize the metric, not the
board: the stage stays where it is, default stays 0, no further dose
work without a new reason.

Final dose test (ladder 4, Dec 2, new lift-last order, d0 vs sp6 × 4
seeds): wire −0.1/−0.1/+2.1/+0.1mm, runtime +2–17s, audits identical,
qualifiers 7→6 / 15→15 / 21→19 / 13→11. But the cell diff convicts
the headline drops: only 1–2 small nets per board changed branch
cells (VR+, C1OutCVLED, −5V, D1-Pad1); the 376/696-degree residual
fixes are pieces-only, shipped paths unchanged. Per the pre-registered
rule (pieces-only scores zero) the dose fails: real copper moved is a
small-net tweak at neutral-to-positive wire, taxed on every run.
Default stays 0 permanently; the spans question is closed.
