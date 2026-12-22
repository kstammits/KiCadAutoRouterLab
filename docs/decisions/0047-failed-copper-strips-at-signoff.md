# 0047 — Failed-net copper is stripped at sign-off, never shipped

Date: 2026-12-20
Status: proposed
Implements: `routing/verify.py` (`signoff_strip_failed`), `routing/flow.py`
(sign-off block), `scripts/seed_gallery.py` (`stripped_nets` metric).
Pinned by: `tests/test_copper_integrity.py` (behavioral).

**Problem.** The 80-run jitter sweep
(`docs/reports/jitter-sweep-failure-inventory.md`) traced every
`via_dangling` (11.7/run), `track_dangling` (3.0/run), and `clearance`
finding to failed-net residue: sign-off recorded failed nets but left
their copper in the shipped tree ("fail loudly; copper stays in the tree
for review"). tube111 s31 shipped 15 GND vias for a net that had failed,
and a *detected* short (C1InCVLED touching GND) shipped anyway — invalid
`.kicad_pcb` files on disk and several copies of state (routed snapshot,
shipped tree, routes.pkl) for every run. Karl: auto-removal is better
than review copies — "I'd rather NOT have various copies of state floating
around and not have any invalid pcb files created either."

**Decision.** Sign-off strips every failed net's copper before anything
ships. The router's failure list and the final-copper audit verdicts
(splits, shorts, edge overhang, dangling ends) merge; for every net in
the merged list, `rip_up_nets` removes its segments/arcs/vias, the net is
dropped from `net_routes` (no in-memory route outlives its copper), and
stale zone fills are ripped (copper removed from under a fill leaves the
cached polygon reading as phantom violations). Zones/pours and pads are
never touched — a ground pour is the real connection, not residue, and
both fixtures' GND zones make stripping GND track residue safe. The
stripped tree is re-audited to prove clean (`info["post_strip_audit"]`);
counts adjust so an audit-failed net loses routed credit while a
router-failed net was never credited. The attempt stays on record through
`failed_reasons`, `info["stripped_nets"]`, and the `routed` stage
snapshot — never through invalid copper. Always-on, no knob: this is
enforcement of the 0045 invariant, not a preference. Non-field stage
reports (reflow_report et al.) are carried across the replace, same
pattern as the polish writeback.

**Alternatives rejected.** Opt-out knob or "copper stays for review"
(scatters state copies; invalid files; Karl's call was auto-removal).
GUI surfacing of failed-attempt copper (users won't do much with it —
the failure list is the record). Strip-and-retry in the same change
("back out an inch and go another way"): fixes are secondary — the corpus
cleans first; the audit's witness coordinates plus the solo-retry ladder
in `retry.py` are the building blocks for a later local back-off re-route
pass, measured against the clean baseline.