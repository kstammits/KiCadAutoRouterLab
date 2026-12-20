# DCCF batch under KiCad DRC: refill lens, two clearance misses, arc-pour residue

Date: 2026-12-18 (updated 2026-12-19) · Status: **refill analysis
complete; clearance misses attributed (root cause: cell-quantized
gates); ADR 0045 gate implemented — DCCF product suite 5/5 (all
pressured nets adopted, shipped copper kicad-clean); battery re-run
pending**
(Karl: "we can't be laying any invalid copper into the tree")
Boards: dccf18 battery — 18 seeds (s31–s48 as `refine_seed`) over
`tests/fixtures/DCCF.sved.kicad_pcb`, base config, merged main (copper-
integrity session, ADR 0036–0043), probe = `run_product_flow`, routing-only
(no placement stage ran).

## Method

All 18 seeds produced byte-identical routing metrics (49 nets, 2036.2 mm
wire, 9.10M expansions, zero signal failures, rails +5V/−5V/VIN all pass,
audits clean) but collapsed to **two unique copper variants** (11 + 7
seeds; the file difference is the `+5V` route near U2 pad 14). DCCF
routing is otherwise seed-invariant. Both variants were DRC'd with
`kicad-cli pcb drc` (KiCad 10.0.7) **before and after** `--refill-zones`
(no `--save-board` — boards untouched), alongside the original fixture as
the attribution baseline. The engine's own `validate.refill_zones` wraps
the same kicad-cli call, and `RoutingParams.refill_zones` (default
`False`) already gates refill+DRC in `_refill_and_drc_shipped` — the probe
ran without it, which is why the stale pour showed up at all.

## Findings

| Class | Pre-refill | Post-refill | Attribution |
|---|---|---|---|
| Zone clearance | ~453 + 32 hole | **22** | stale GND pour; refill carves segment tracks, **not arcs** |
| Track-pad clearance | 1–2 (masked) | **2** | real engine defect, deterministic (see below) |
| solder_mask_bridge | 1 | 0 | stale-pour artifact; refill fixes |
| Unconnected | 0 | 0 | ✓ |
| Silk (43), lib noise (41), courtyards (10), starved_thermal (1) | identical to fixture | identical | pre-existing board design / noise |

The **original fixture DRCs copper-clean post-refill** (0 violations), so
everything actionable in the `_after` boards is engine-attributable.

1. **Two U2 clearance misses** (rule 0.200 mm): `O2` F.Cu track (20.89 mm)
   vs U2 pad 1 `Net-(D2-Pad2)` at **0.1737 mm**, and `+5V` B.Cu track
   (1.50 mm) vs U2 pad 14 `Net-(D1-Pad2)` at **0.1926 mm**. Pre-refill the
   stale pour *masked* the `+5V` miss on the 7-seed variant (track uuids
   differ per board; both boards violate post-refill) — so both are
   deterministic across all 18 seeds, not seed-jittered. Under investigation:
   router pad-obstacle geometry vs KiCad's, and whether a post-routing
   stage moved copper after clearance was last verified.

2. **Arcs vs the GND pour: 22 residual zone violations**, all
   `Track (arc)` at 0.0000 mm, identical on both variants (e.g. a 33.9 mm
   `Net-(RV4-Pad2)` F.Cu arc). KiCad's refill re-anchors the pour around
   segment tracks but does not subtract arc copper — an open question
   (KiCad fill limitation vs our arcs landing where a pour cannot be
   carved). Arcs are shipped copper (ADRs 0023/0031), so this needs a
   decision, not silence.

3. **Silkscreen: 43 violations on engine boards = 43 on the fixture**
   (23 `silk_over_copper`, 20 `silk_overlap`) — **zero engine-caused**.
   The probe never ran placement, so placement-caused silk is untested;
   the natural pass is the placement chain over DCCF, then re-DRC.

## Attribution: where the two misses are born (complete)

Method: seed 31 re-run with `record_stage_trees=True` (722.6 s, same config)
capturing 12 stage snapshots in true pipeline order (refine records
`routed → egressed → reflowed → viajogged`; flow records `polish_routes →
[lifted] → shoved → trimmed → stub_pruned → terminal_attached →
straight_merged → joint_hygiene → final`). Each snapshot DRC'd with
kicad-cli **after stripping zones** (see nondeterminism note below); the
stripped run is internally consistent and `final` reproduces the shipped
board's violation set exactly.

| Stage | track-pad viols | Note |
|---|---|---|
| routed | **7** | router-internal smoothing already emits violations |
| egressed / reflowed | 7 | untouched |
| viajogged | 6 | D1-Pad1 repaired |
| polish_routes | 7 | polish re-smooths; D1-Pad1 returns, O2 lengths shift |
| shoved | **2** | 5 fixed incidentally; **+5V born here** |
| trimmed → straight_merged | 2 | O2 chord passes the merge gate **unchanged** |
| joint_hygiene | 2 | O2 → 20.8938 mm / 0.1737 |
| final | **2** | = shipped board ✓ |

**Root cause: every clearance check in the engine is cell-grid based
(0.1 mm), so sub-cell encroachments into foreign-pad clearance pass all
gates.** Both shipped misses are sub-cell deficits — O2 **0.041 mm** short
(0.1586 edge-to-edge at birth), +5V **0.007 mm** short — below the cell
half-diagonal (0.0707 mm).

- **O2 vs U2 pad 1**: born in **router-internal smoothing** — a single
  19.87 mm segment at organic angle 171.44° already in the `routed`
  snapshot (raw A* cannot emit that). Survived every stage; lengths/angle
  drifted through polish (20.83), shove (20.93), joint hygiene (20.8938 →
  0.1737). All 7 `routed`-stage violations are sub-cell deficits
  (0.002–0.07 mm); shove's fix of 5 of them was luck, not design.
- **+5V vs U2 pad 14**: born in **shove** — 1.5033 mm at organic 86.19°,
  first present in `shoved`. Not lift: lift threw (the `lifted` snapshot
  is missing; the handler rolls copper back to `_pre_lift`, flow.py:2282),
  so shove is the only stage between `polish_routes` and `shoved`.
- The terminal merge gate (`measure_spark`, true geometry, reverts a
  pressured merge) never saw either: both chords **predate the merge**
  (O2 20.9308 unchanged from `shoved` through `straight_merged`). The gate
  only vets the merge's own delta.
- The terminal audit (`audit_routed_tree`: shorts/splits/dangling/edge)
  carries **no design-rule clearance rule**; in-flow kicad DRC is advisory
  and off by default. Nothing in the commit path checks true clearance.

**Nondeterminism finding (kicad-cli 10.0.7):** two byte-identical boards
DRC'd to different violation sets (55 vs 56 of 627; different track-pad
violations surfaced), concentrated in zone-vs-track clearance over
stale/unfilled pours. `--refill-zones` quiets that class, but it does
**not** make the report stable either: re-refilling the battery's own
`dccf_s31_after.kicad_pcb` hours later flipped `unconnected_items`
0 → 1 (`PTH pad 1 [GND] of H2` ↔ the GND zone — a borderline
pad-to-pour connection that flips per run). Track-pad violations, by
contrast, are stable (24 = 22 arc-pour + 2 U2 on the battery file, both
sessions). The engine's in-flow DRC lens inherits both instabilities —
the tube111 refill sweep should use `--refill-zones` and treat
`unconnected_items` on pour-connected pads as jitter. Stripping zones
is the reliable lens for copper attribution (used above).

## Fix options (decided: option 1 — ADR 0045)

1. **Terminal true-geometry clearance audit + surgical remediation.** Scan
   all shipped copper with `measure_spark` at the netclass rule (true
   pad/via/foreign-line distances); remediate violators (local jog /
   re-route with tightened stamp). Fast, engine-side, existing machinery;
   remediation logic is new. Crux: O2 has no clean prior version to
   revert to (violating from birth) — jog/re-route vs reject.
2. **True-geometry validation of shaping acceptance.** Every stage that
   moves copper vets candidate moves against true pad/foreign geometry
   before commit (cell grid as cheap pre-filter, `_SparkIndex` for
   near-pad candidates). Matches 0003/0022 ("commits only audit-clean
   copper") at the source; most invasive (smooth/reflow/shove/merge/
   hygiene), per-candidate cost.
3. **Terminal kicad-cli DRC gate.** Refill + DRC the final tree, diff vs
   the input-board baseline, reject/remediate nets with new violations.
   Authoritative; heavier (subprocess + refill ~10–30 s); violation→net
   mapping exists (items carry net names).
4. **Tighter cell stamps** (halo +1 cell). Cheap mitigation, still
   approximate, over-blocks; not a guarantee.

## Deferred decisions (Karl chose analysis-only)

- The server DRC endpoint does not refill: GUI users would see the ~450
  phantom pour violations. `params.refill_zones` / `--refill-zones` in the
  DRC lens is the known fix, deliberately not taken yet.
- tube111 boards carry 6 zones each — the same phantom class almost
  certainly saturates main18's DRC; a refill-DRC sweep is queued.

## Follow-ups

- [x] Root-cause the two U2 clearance misses — **done**: cell-quantized
      gates leak sub-cell (0.041 / 0.007 mm) deficits; O2 born in
      router-internal smoothing, +5V in shove; no true-geometry gate in
      the commit path. Fix design pending decision (options above).
- [x] Decide the fix; implement so no invalid copper ships — **done
      pending battery**: ADR 0045 (proposed), `routing/clearance_refit.py`
      wired after joint hygiene. Smoke on the seed-31 final tree: O2 /
      +5V / -5V refit and adopted (O2 pivots about its R11.1 weld —
      terminal unmoved, junction neighbours snapped and extended to
      exact coincidence), kicad track-pad violations 2 → 0, engine
      deterministic (identical hash across runs). DCCF product suite:
      the first post-fix run passed routes + audit-clean, but the
      gate's engine flag caught `+5V` reverted — its track↔arc
      junction at (229.05, 84.55) B.Cu left a 0.035 mm gap because v1
      extended only track neighbours (probe report: O2 adopted, -5V
      adopted, +5V "dangling ends"). v1.1 extends arc partners by end
      replacement (midpoint + terminal-welded end untouched), pinned by
      `test_arc_partner_extended_to_moved_end`. Suite re-run: **5/5
      passed** — all three pressured nets adopted, `clearance_clean`
      True, shipped copper kicad-track-pad clean. Battery re-run
      remains the product outcome.
- [ ] Battery re-run (18 seeds) with the clearance gate on: expect 0
      track-pad violations everywhere; watch `unconnected_items` as
      refill jitter (H2 pad 1 ↔ GND zone flips per run).
- [x] Stale-pour hygiene: the engine now rips zone fill caches when a
      part moves through a zone (`io.rip_zone_fills`, wired into
      `_shift_at`; label-only orbits and zero-delta no-ops keep valid
      fills), so placement no longer ships pour caches carved against
      old poses. Pinned by `tests/test_io.py`. (The probe's ~453
      phantoms are the refill-lens class — routing on top of the
      fixture's unrefilled fills — unchanged by this.)
- [x] H2 mounting hole: already immovable — ground-only footprints are
      skipped by the pad collector, so placement never moves them.
      Parse-time `locked=True` was tried and rejected: it breaks the
      `locked` = file-token semantics (`test_board_model.py`) and the
      model/tree rotation-agreement test (a locked part is skipped by
      `apply_deltas` but still nudged by `nudge_footprint_by_uuid`).
      The H2 pad ↔ GND zone unconnected jitter stays a refill-lens
      artifact (nondeterminism finding above).
- [ ] Investigate lift's silent failure in the seed-31 run (exception
      swallowed, copper rolled back; `lift_report` would say why).
- [x] Arc-vs-pour: **parked (Karl, 2026-12-19)** — KiCad's refill does
      not carve arc copper; a KiCad-side question, not engine work.
- [ ] tube111 refill-DRC sweep (actionable numbers on 1.4 MB boards).
- [ ] DCCF placement-chain + re-DRC pass for silk attribution.