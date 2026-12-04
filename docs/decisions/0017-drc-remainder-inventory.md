# 0017 — DRC remainder inventory (DCCF + tube regen)

Archived from `docs/drc_followup_spec.md` + `docs/tube_drc_regen.md`
(working notes, deleted). The viajog hop-teleport fix stays guarded
by `tests/test_viajog.py` (`test_splice_outputs_never_teleport_across_layers`).
The mounting-hole dummy-net fix lost its dedicated guard when
`tests/test_unnetted_pads.py` was culled (Dec 2026 helper-pin cull);
coverage is indirect via product-flow tests — re-add a pin if it
regresses. Seeded full-flow A/B only (`PYTHONHASHSEED=0`,
route+polish, item-level diff).

## Open

- **Sub-raster clearance grazes (DCCF R1, tube s4 0.02 pair).**
  Emit gate + verify rasterize at 0.1mm; (0.1, 0.2) passes the hard
  gate. `gate_touch_margin` ranks but never vetoes. Direction:
  vector-accurate margin floor in adopt (reject below rule minus
  epsilon, or require margin non-decreasing). M, medium risk.
- **Lift exact-overlap shorts (DCCF R4/R6, tube s1).** Lift emits
  copper its own `fitted_pieces_violate` gate passes — arc sampling
  vs stale obstacle grid across sequential per-net lifts. Diagnose
  first (S–M after).
- **O2 drill-crowding via (DCCF R5).** Hop search-sited under the
  own-net THT carve-out, drill-overlapping. Fix in via siting
  (drill-vs-drill for own-net pads), not join logic. S.
- **Placeholder-net keepout (tube R8).** `unconnected-(...)`
  1-pad nets slip past the dummy-singleton scheme; routed copper
  can land on them (s2 short, s4 J4 track-over-drill). Map to
  dummies or hard-obstacle their pads. S.
- **s1 crossing.** Single genuine search separation failure
  (C2OutCVLED vs +12V). Diagnose windows/budget vs shove. S.
- **s4 orphan triage.** C2OutCVLED / R40 / grid_cv "no path found" —
  replay with debug, classify sealed vs budget vs gate. M.
- **Product-flow hazard.** `kicad-cli --refill-zones --save-board`
  silently deletes duplicate-site vias. Cheap guard: report
  cross-net coincident vias as loud diagnostics (report-only).

## Accepted as noise

- Same-net `hole_to_hole` (Q1, J2/J6, C2InCVLED own pad/via).
- Dense-row graze band in 2.54mm THT rows (0.94mm gaps cannot
  hold 0.2mm clearance); matches DCCF audit baselines.
- Fixture/library noise (silk/lib/courtyard, ~100–300/seed) —
  outside `DEFAULT_IGNORED_TYPES` lens.
- 16-terminal cap refusals (GND/±12V unconnected) — capacity
  track, expected until chunking work happens.
