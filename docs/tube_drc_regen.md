# Tube regen DRC notes — 4 jitter seeds, standard GUI workflow

Goal: the basic GUI workflow (place → legalize → tidy → route → polish → DRC)
should produce good clean results on tube111. This is the working note for
the next session: what the current code produces, what is noise, and what
is real and actionable.

Companion doc: `docs/drc_followup_spec.md` (DCCF remainder — R1/R4–R7
still open there; R2/R3 resolved by the viajog hop fix).

## Method (exact repro)

```
# placement: jitter 1.0mm, seeds 1-4, classic 3 stages + legalize-until-clean
.venv/bin/python scripts/place_board.py --board tube111 --jitter-mm 1.0 \
  --seed $S --extra-passes 3 --out-dir /tmp/tube_regen_$S
# route: the shared product flow (scripts/route_board.py — same copper the
# GUI Route button produces), seeded
PYTHONHASHSEED=0 .venv/bin/python scripts/route_board.py \
  /tmp/tube_regen/tube111_placed_s$S.kicad_pcb \
  --out /tmp/tube_regen/tube111_routed_s$S.kicad_pcb
# DRC: refilled zones, board saved
kicad-cli pcb drc --refill-zones --save-board \
  -o /tmp/tube_regen/tube111_s${S}_drc.txt \
  /tmp/tube_regen/tube111_routed_s$S.kicad_pcb
```

Artifacts: `/tmp/tube_regen/` (boards, per-seed DRC, `regen_summary.json`).
Code state: post-viajog-hop-fix (`_dedup_consecutive` full-triple,
`_touchback_splice` keeps the hop pair), post dummy-nets.

## Board-level results

| Seed | Routed | Failed | Polish changed | DRC total / unconn |
|---|---|---|---|---|
| 1 | 61/63 | -12V, GND (over 16-terminal cap) | C2InCVLED, C2OutCVLED | 365 / 24 |
| 2 | 61/63 | -12V, GND (cap) | C2InCVLED, Net-(J2-Pad1) | 348 / 21 |
| 3 | 60/63 | +12V, -12V, GND (cap) | none | 357 / 41 |
| 4 | 60/63 | C2OutCVLED, Net-(R40-Pad1), grid_cv (no path) | GND, D2-Pad2, J2-Pad1, R16-Pad2, incv_curr | 322 / 15 |

Placement: all 4 seeds audit clean after extra passes (0 overlaps,
0 wall violations; tidy leaves 1 wall on s2/s4, separate passes clear it).

Routing-caused DRC (fixture noise excluded: silk ~110–170, silk-over-copper
~50–70, lib footprints 92, courtyards 7 per seed):

| Seed | shorts | crossing | unconn | dangling (t+v) | clearance | holes |
|---|---|---|---|---|---|---|
| 1 | 2 | 1 | 24 | 1+3 | 11 | 2 hole_to_hole |
| 2 | 1 | 0 | 21 | 0+0 | 2 | 2 hole_to_hole, 1 solder-mask |
| 3 | 0 | 0 | 41 | 2+0 | 0 | 0 |
| 4 | 0 | 0 | 15 | 2+6 | 5 | 1 hole_clearance, 4 hole_to_hole |

## Findings

### Unconnected: dominated by refused/failing nets, joins healthy otherwise
- s1/s2/s3 unconnected items are exclusively massive-rail pads/zones
  (GND 69 pads, ±12V 17–21 pads — refused at the 16-terminal cap) plus
  the GND pour island. No small-net orphans: the viajog hop fix holds
  on tube (dangling totals 0–8 vs double digits before).
- s4 is the mixed, interesting seed: failed nets leave real orphans
  (grid_cv ×4 pads, C2OutCVLED ×3 pads+tracks, R40-Pad1 ×2) plus
  fragments (+12V ×3, GND ×2, tube_signal_out, R28-Pad1 tracks+via).
  This is the seed to work from for orphan triage.

### R8 (new): placeholder-net pads are not keepout — s2 short
- Symptom: `Pad 9 [unconnected-(U3-Pad9)]` (SMD, B.Cu) shorted by a
  0.7mm GND stub at (131.8, 92.0) — flagged twice (short +
  solder_mask_bridge on the same pair).
- Root cause class: tube's unconnected pads carry file-given net names
  `(net "unconnected-(U3-Pad9)")` with `pintype output+no_connect`
  (10 occurrences in the fixture: J2–J6-Pad2, SW1-Pad3, U3-Pad2/8/9/15).
  The DCCF dummy-net scheme keys on pads with *no* net, so these slip
  through: 1-pad "nets" skipped for routing but not enforced as
  keepout (routed GND copper and/or stitch bridges can land on them).
- Fix direction: map `unconnected-(...)` placeholder nets to the dummy
  singleton scheme (or hard-obstacle their pads). Estimate **S**.
  Acceptance: zero mentions of `unconnected-(` in any routing-caused
  DRC entry; s2 short gone.
- Note the s4 cousin: GND track over J4 `<no net>` PTH drill
  (`hole_clearance`, (81.55,118.5)). Same family, track form: copper
  over an unnetted drill. The via-mask fix stops *hops* onto drills;
  nothing stops *tracks* crossing them — the gate should, if it sees
  drill copper as foreign (check whether `<no net>` drills enter the
  blocked mask at all).

### Shorts, other (lift class — shared with DCCF R6)
- s1: `Net-(R18-Pad2)` track vs `+12V` **arc** on B.Cu
  (90.73,119.18). Fitted-arc copper overlapping a foreign track with
  actual 0 — same signature as the lift exact-overlaps on DCCF.
- s1 crossing: C2OutCVLED track vs +12V track (138.4,127.2). A genuine
  search separation failure on two routed nets (single instance —
  diagnose which windows/budget; check whether shove should have
  caught it).

### Clearance: s4 has a tighter band than DCCF
- s1: 0.097–0.19 band (7 entries). s2: 2× 0.1741. s3: clean.
- s4: **0.0200×2, 0.0214×2** — sub-0.1 grazes, below the raster gate's
  floor (same blind spot as DCCF R1, but tighter). Plus 0.1596, 0.19,
  0.1965×2. The 0.02 pair wants one look: if it is fitted-arc copper,
  it is more evidence for the R6 gate-fidelity diagnosis (arc sampling
  vs rasterization); if it is a stub retry, the lenient-gate fallback
  is the suspect (it already produced DCCF's 0.1092 the same way —
  since fixed there by reshaped copper, not by the gate).

### Holes: mostly same-net noise
- s1/s2: C2InCVLED J7 pad vs its own via (actual 0.000, same net —
  a routed/polished via landing on its own pad drill; harmless,
  DRC noise, but worth noting the via *moved* onto the drill).
- s4: J2/J6 GND pad vs GND via (same-net noise). The J4 `<no net>`
  entry is the real one (see R8 note above).

### Explicit non-goals
- Fixture/library noise (~300/seed: silk, lib footprint mismatches,
  courtyards) — board data, not router output. The tool lens is
  `DEFAULT_IGNORED_TYPES` (`src/kicad_autorouter/drc.py`): the GUI
  DRC slot and `drc_clean` carry the *filtered* view (actionable
  findings only), so all A/B comparisons in this note use filtered
  counts. Headless talk about final boards uses the same lens via
  `validate_pcb(path).filtered_*` (`src/kicad_autorouter/validate.py`).
  The 92 `lib_footprint_mismatch` entries per seed are the
  old-file/new-library drift and never touch routing — the engine
  reads placed geometry, never resolves library links.
- The 16-terminal cap refusals (GND/±12V) — capacity limit, separate
  track (piecemeal/chunking); the DRC unconnected counts they produce
  are expected until that work happens.
- s3's 41 unconnected are *entirely* cap refusals — that seed is
  otherwise the cleanest board in the set (0 shorts, 0 clearance).

## For next time (priority order)
1. **R8 placeholder-net keepout** (S): map `unconnected-(...)` to
   dummies; verify s2 short + s4 J4 entry gone. Cheapest real fix.
2. **s1 crossing** (S): one instance, diagnose windows/budget vs
   shove coverage.
3. **Lift shorts/grazes** (shared with DCCF R6 + s4 0.02 pair): one
   diagnosis covering both boards — arc sampling vs stale grid.
4. **s4 orphan triage** (M): C2OutCVLED boxed-in? R40? grid_cv? Each
   failed "no path found" — replay with debug to classify (sealed vs
   budget vs gate), then decide reconnect-vs-accept per net.
5. Re-run this regen after each fix; acceptance per item above, plus
   no-new-entries vs the `/tmp/tube_regen/*_drc.txt` baselines in this
   note (item-level diff, seeded, full flows only).
