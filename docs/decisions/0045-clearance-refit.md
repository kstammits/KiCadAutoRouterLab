# 0045 — No invalid copper ships: terminal true-geometry clearance audit + lateral refit

Date: 2026-12-19
Status: proposed
Implements: `routing/clearance_refit.py` (new leaf module) — the terminal
clearance gate and its remediation, wired into `run_product_flow` after
joint hygiene and before the refill+DRC sign-off.

**Problem (attributed, `docs/reports/dccf-refill-drc.md`).** Every
clearance check in the engine is cell-grid based (0.1 mm), so
sub-cell encroachments into foreign-pad clearance — below the cell
half-diagonal (0.0707 mm) — pass every stage gate. On DCCF seed 31 both
shipped misses are this scale: `O2` born in router-internal smoothing
(0.041 mm deficit at the `routed` snapshot, organic 171.44° chord), `+5V`
born in shove (0.007 mm deficit). The terminal merge gate
(`measure_spark`, true geometry) only vets the merge's own delta — both
chords predate it — and `audit_routed_tree` carries no design-rule
clearance rule. kicad-cli DRC sees everything but is advisory and off by
default. Karl: "We can't be laying any invalid copper into the tree."

**Decision.**

1. **Terminal true-geometry audit.** After joint hygiene, scan every
   routed net's shipped copper with `measure_spark` at `params.clearance_mm`
   (true pad-polygon / via-disc / foreign-line distances; zones excluded,
   pour clearance is parked as a KiCad-refill question). A net with
   `n_pressured > 0` needs remediation.

2. **Lateral refit** (Karl's mechanics), per violating segment:
   - **Nudge** the run laterally away from the offending foreign shape by
     `deficit + margin`; direction = the spark push vector (unit, away
     from nearest foreign copper).
   - **Pad/via-welded end (terminal):** pivot about the welded end — the
     terminal stays landed (0028 contract); the far end takes the nudge,
     scaled by the fraction of segment length between pivot and the
     violating sample (capped; beyond the cap the net reverts).
   - **Mid-chain end:** translate the end by the nudge vector. Every end
     that leaves its original spot is recorded; refit pieces that shared
     a junction snap to one mean point (per-piece push averaging would
     tilt them apart), and each standing same-net track neighbour
     sharing the junction is extended to meet the moved ends exactly —
     endpoint coincidence is the joint predicate (0027): a residual gap
     is not a joint however the round caps overlap, and the terminal
     audit's dangling check (1 µm contact epsilon) fails it. Two moved
     ends pulling one neighbour end meet at the midpoint compromise. An
     arc partner is extended by end replacement — midpoint and any
     terminal-welded end untouched — and the dangling gate stays as the
     final safety net.
   - **Arcs:** rigid translate (start/mid/end). An arc at a terminal weld
     is not refit — it flags.

3. **Adopt-on-clean, else revert.** The refitted net is adopted only if
   (a) the re-scan shows zero pressured samples for that net — the nudge
   must not have encroached on the other side ("measure the distance on
   the other side again") — and (b) the per-net connectivity audit passes
   (single island, no shorts, no new dangling — the dangling check runs
   the sign-off's own predicate over the candidate's zone outlines,
   1 µm contact epsilon, 0027).
   Otherwise the net's pre-refit copper stands and the net is flagged.

4. **Reporting, not silence.** Remediated/flagged nets land in
   `info["clearance_report"]`; `clearance_clean` reflects whether any
   net still ships pressured copper. Remediation joins the
   terminal-changed-copper set, so refill+DRC re-runs over the refitted
   tree. The stage is **always-on** in the product flow — a gate, not an
   advisory (0003/0022: shaping commits only audit-clean copper; this
    extends "audit-clean" to design-rule clearance). Margin and weld
    epsilon are module constants; no config knob.

5. **Failures are visible, not fatal.** A net that cannot be refit clean
   (deficit too large to weld, arc at a weld, re-scan still dirty, shorts
   or islands, dangling ends) keeps
   its copper, is flagged in `clearance_report`, and marks the run
   `clearance_clean=False`. Escalation to a hard run failure is Karl's
   call once battery numbers exist — the flag makes the case measurable.

Pinned by: `tests/test_clearance_refit.py` (structural: nudge/pivot
geometry, junction snap + exact neighbour extension, terminal stays
landed, adopt-on-clean,    revert-on-dirty-rescan, arc-partner extension (end replacement;
   terminal stays landed), arc rigid translate; behavioral: an engineered
sub-cell violation on a small board remediates to a clean shipped tree)
+ nightly `needs_cli slow` (DCCF s31 full flow ships kicad-DRC
track-pad clean — the two attributed misses gone). Product outcome =
the DCCF battery re-run with zero track-pad clearance violations.

Supersedes: nothing. Refines: 0003/0022 (audit-clean copper now includes
true-geometry clearance), 0027 (weld gaps stay real contact; connectivity
predicates shared), 0028 (terminal-weld contract preserved by the pivot).