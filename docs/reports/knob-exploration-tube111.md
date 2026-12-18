# Knob exploration — tube111 rail routability, seeds 31–36

Date: 2026-12-16
Scope: 47 valid probe runs (~24 distinct configs) over the six pre-placed
tube111 boards (`/tmp/stage2/base/tube111_placed_s31..s36.kicad_pcb`), on the
tree carrying ADR 0036 (emit-gate raw fallback) + the wire_mm units fix.
Metric: +12V/−12V rails and signal nets; **GND excluded** (pour-carried,
cosmetic). Win bar (Karl, 2026-12-16): 62/63 on every seed, GND the only
permitted failure. Harness: `/tmp/knob_probe/` (`route_probe.py`,
`wall_batch*.py`, per-run logs, `results/*.json`). This is a report, not a
decision-series entry.

## 1. Result matrix (base grid — the strongest single line)

| seed | base {} | best via any config | remaining wall |
|---|---|---|---|
| s31 | 61/63 | 62/63 (w64, or 0.15+cap24) | −12V region-1: budget→no-path at 8M; only w64 opens it |
| s32 | **62/63 ✓** | 62/63 | — (also wins: cong1.5+cap24, power0.4) |
| s33 | **62/63 ✓** | 62/63 | — |
| s34 | 60/63 | 61/63 — **never 62** | +12V/−12V corridor competition (§3) |
| s35 | 61/63 | 61/63 | +12V region-1 no-path; w64 fixes it but breaks −12V and splits C1InCV (→60) |
| s36 | **62/63 ✓** | 62/63 | — |

**No config in the explored space beats 3/6.** The 62/63-on-all-seeds bar is
unreachable through knobs — measured, not assumed.

## 2. Knob axes explored (11)

`grid_resolution_mm` 0.1/0.15 · `max_expansions_per_net` 4M/8M ·
`power_width_mm` 0.5/0.4 · `max_terminals_per_net` 16/24 ·
`congestion_weight` 0.5/1.0/1.25/1.5 · `fanout_margin_mm` 0/2.0 ·
`route_order` smallest_bbox/netlist · `window_margin_cells` 32/64 ·
`heuristic_weight` 3.0/1.5 · `corridor` on/off · `refine_seeds` 3/8 (cap).
`track_width_mm` was deliberately left at the 0.25 floor (Karl, 2026-12-16).

## 3. The three walls

### 3.1 s34 — monotonic congestion dial, rails mutually exclusive

| config | −12V | C1TubeOut | +12V | score |
|---|---|---|---|---|
| base / +b8M / +power0.4 | ✗ budget→no-path | ✗ emit 0.075 mm | ✓ | 60 |
| cong 1.0 + cap24 | ✗ budget | ✓ | ✓ | 61 |
| cong 1.25 + cap24 (+refine8, +corridor-off) | ✓ | ✓ | ✗ region-2 budget | 61 |
| cong 1.5 + cap24 (+b8M, +power0.4) | ✓ | ✓ | ✗ region-2 **no-path even at 8M** | 61 |
| corridor-off + cap24 | ✗ budget | ✓ | ✓ | 61 |
| 0.15 (+cap24) | ✗ cap / no-path | ✓ | ✓ | 61 |

cong < 1.25 keeps +12V alive but −12V/C1TubeOut die; cong ≥ 1.25 opens −12V
and kills +12V region-2 — 8M budget and 8 refine orderings prove it is true
path-absence under that landscape, not budget. Corridor-off fixes C1TubeOut
(the guidance mask was the 0.075 mm crosser) but is inert once congestion
engages (identical numbers to cong1.25 alone). No knob value satisfies both
rails.

### 3.2 w64 is a per-board lottery, not a shippable config

`window_margin_cells=64` fixed s31's −12V (62/63 ✓) and s35's +12V, but:
broke s32's +12V (dangling end), s34's +12V (**copper 0.708 mm past the board
edge** — final audit, verify.py `_audit_board_edge_overhang`), and s35's
−12V plus a C1InCV region split. The wide-window side effects are
board-dependent and point at engine behavior, not tuning: (a) emitted copper
escapes the outline where the early cell-level check (`_route_escapes_board`,
grid cells vs raster mask) passes but the final geometric audit fails;
(b) continuity artifacts (dangling/split) appear on routes the wide window
reshapes. **Resolved as a correctness bug (2026-12-17):** the escape was
Stage R spark relief — w64's reroute brings +12V's trunk closer to the east
edge, a relief move crosses the outline, and the adopt gate (shorts-only)
committed it. The gate now enforces outline containment (ADR 0038); full
evidence chain in `shove-outline-escape-s34.md`. w64cap_s34 re-route:
**61/63** — +12V ok, zero signal failures (−12V/GND budget unchanged).

### 3.3 s31/s35 region-1 search walls

−12V (s31) and +12V (s35) die "region 1 expansion budget exhausted" at base
and flip to "no path found" at 8M — the search genuinely exhausts the region
under the base landscape. Only landscape changes move them (w64, 0.15 grid),
and both carry the §3.2 side effects.

## 4. Dead ends (measured, do not retry)

- `fanout_margin_mm=2.0`: catastrophic — 39/63 on s34, 21 signals "no path"
  (soft halo seals the board). Default 0 is calibrated.
- `window64 + heuristic_weight=1.5`: +12V edge escape on s34 (later isolated:
  the escape is w64's, not hw's — hw1.5 alone untested but window64 alone
  reproduces the identical 0.708 mm).
- `route_order=netlist`: the "worse search on s34" verdict was a
  misdiagnosis — trial-0's rails route fine on an empty board (the
  land-grab kills signals instead: s34 six). What killed the rails was
  refine adoption: the stamp-free winner ships without the refused
  over-cap nets' copper, so 17/21-pad rails died with cap-gate reasons
  (ADR-0042). The carry fix measures inert here — the vet correctly
  rejects the carry because the winner's signals flood the rail
  corridors (11-12 net shorts). cap24 stays tube111-only tuning.
- `max_expansions_per_net=8M` alone: budget→no-path flips; never finds the
  missing path.
- The 0.15 grid line: won s31 only (1/6); broke s32 (region-2 no-path ×2),
  s33, s36; made s34 worse under congestion.
- `refine_seeds=8` on s34: all 8 relay orderings fail the +12V region-2 wall.
- `corridor=false` combined with cong≥1.25: inert (identical wire/exp).

## 5. Conclusion & next steps

The bar is not a knob problem. The walls are engine-shaped:
1. **Outline escape under wide windows** — correctness bug, under
   investigation first (Karl, 2026-12-16): why does routing emit copper past
   Edge.Cuts when the cell-level early check passes, and why does the wide
   window correlate with it? → **Resolved 2026-12-17 — see §6.**
2. **s34's corridor competition** — region-1/region-2 corridor allocation
   makes the rails mutually exclusive under any congestion weight.
3. **w64's continuity artifacts** (dangling ends, region splits) — likely the
   same reshaping root cause as (1). → **Partially confirmed — see §6**:
   s34's dangling resolved with ADR-0038; s32's dangling and s35's split are
   bit-identical on 0.5.19 (not the escape mechanism).

## 6. Re-evaluation on 0.5.19 code (2026-12-17)

After ADR-0036/0037/0038 landed (emit-gate raw fallback, wire mm units,
relief outline containment), the full battery re-ran on the updated code:
base + w64cap × s31–s36, plus the two remaining configs that flagged the
outline escape on s34 (`search` = w64+hw1.5, `w64cong` = w64+cong1.25+cap24).
14 jobs, all rc=0; results `/tmp/knob_probe/results/{base2,w64cap2,search2,
w64cong2}_*.json`, driver log `logs/rerun_battery.log`.

| Config | Seed | Old record | 0.5.19 re-run | Verdict |
|---|---|---|---|---|
| base | s31 | 61/63 (−12V, GND) | 61/63 bit-identical | unchanged |
| base | s32 | 61/63 (+12V emit-gate, GND) | **62/63 (GND only)** | improved — 0036/0037 |
| base | s33 | 62/63 (GND) | 62/63 bit-identical | unchanged |
| base | s34 | 60/63 (C1TubeOut emit-gate, −12V, GND) | **61/63 (−12V, GND)** | improved — C1TubeOut cleared |
| base | s35 | 61/63 (+12V no path, GND) | 61/63 bit-identical | unchanged (known wall) |
| base | s36 | 62/63 (GND) | 62/63 bit-identical | unchanged |
| w64cap | s31 | 62/63 (GND) ✓ | 62/63 ✓ | bar met |
| w64cap | s32 | 62/63 (+12V dangling) | 62/63 bit-identical | artifact persists (continuity class) |
| w64cap | s33 | — | 62/63 (GND) | bar met (new data) |
| w64cap | s34 | 60/63 (+12V escape 0.708 mm, C1TubeOut dangling, −12V) | **61/63 (−12V, GND)** | escape + dangling cleared — 0038 |
| w64cap | s35 | 60/63 (−12V, C1InCV split) | 60/63 bit-identical | artifact persists (split class) |
| w64cap | s36 | — | 62/63 (GND) | bar met (new data) |
| w64+hw1.5 | s34 | 60/63 (+12V escape, dangling, −12V) | **61/63 (−12V, GND)** | escape cleared — 0038 |
| w64+cong1.25 | s34 | 60/63 (+12V escape 0.306 mm, dangling, −12V) | **61/63 (−12V, GND)** | escape cleared — 0038 |

"Bit-identical" = same wire totals and expansion counts (the search did not
change; only where a fix landed does behavior differ).

Bar status (62/63, GND-only failure): w64cap meets it on s31/s32/s33/s36
(s32 since ADR-0039 joint hygiene — the +12V dangling rest is split at the
arc tip); s34 is 61/63 (−12V wall); s35 falls short on the pre-existing
C1InCV split artifact. Base meets it on s32/s33/s36. The §3.2 "not
shippable" verdict is refined: w64cap's escape taint is gone; what remains
are the known −12V wall (s34/s35) and one unexplained continuity artifact
(s35 split) — the only engine-side items left on this board.

**s32's +12V dangling — identified (2026-12-17).** Dump:
`/tmp/knob_probe/results/w64cap_s32_after.kicad_pcb` (final board),
`w64cap_s32_dump.json` (report + per-stage trace), `w64cap_s32_stages/`
(stage snapshots); deterministic re-run (wire 1426.1, exp 2532060 —
identical fingerprints). The raw router already leaves **3** +12V dangling
ends at `routed`; `terminal_attached` fixes one, `grazes_closed` fixes
another, and the survivor is the F.Cu arc `(135.6,89.2)→(138.6,88.3)`
(w0.5): the east end is a real joint onto the vertical run
`(138.6,88.3)→(138.6,98.6)` (to via (138.6,98.6)); the **west end rests
mid-span on the F.Cu trunk `(135.6,85.1)→(135.6,91.7)`** — same-net copper
touching, but no shared endpoint, so the 0032 dangling contract (endpoint
must land on a terminal or a joint) flags it. At `routed` it was the
straight stub `(135.6,89.2)→(138.3,89.2)`; the shaping refit (arc first
appears in `shoved`) recurved it keeping the west end dangling. No cleanup
can reach it: trim/stub-prune are signal-only (+12V is power), the nearest
pad is 9.4 mm away (no terminal feed), nothing to graze within 1.5 mm.
**Resolved (2026-12-17, ADR-0039):** emission is now tap-aware
(`split_tracks_at_contacts` splits chords at interior same-net contacts),
and the terminal `align_copper_joints` stage splits rests, star-coalesces
sub-grid joints, and drives THT landings to pad center — delta-gated,
fail-closed. `jointfix_s32` re-route: 62/63, +12V ok (GND-only failure),
search fingerprint identical (wire 1426.1, exp 2532060). (s35's C1InCV
split is a separate artifact, still unidentified.)

**Terminal straight-merge re-enabled (2026-12-17, ADR-0040/0041).** The
merge stage had never actually committed: `apply_straight_merges` passed
model `Via`s (Point positions) into `_emit_tree`, which subscripts them as
tuples → `TypeError` swallowed by the caller's `except Exception: pass`.
0040 converts vias at the boundary and makes emit accept both copper
shapes. The first live battery (mergefix) then exposed two copper-loss
shapes the union-based gates cannot see (they measure tree + chords,
where the originals are still present): a void-bridge chord skipping a
drift-jog track and orphaning both of its endpoints (base s31/s33, w64cap
s33 — "2 dangling ends"; the tap split only cuts on-line contacts), and a
near-collinear 180° fold chaining into a chord that skips the outbound
leg (5.05 mm erosion, unit level). 0041 guards both: chains refuse to
regress along their own axis; void bridges refuse to span unused same-net
endpoints within one track width. Guardfix battery (12 product runs, both
configs, all seeds): **w64cap 4/6 at the bar** (s31/s32/s33/s36 — s32
improved vs pre-merge code, whose +12V dangling was the 0039 artifact),
**base 3/6** (s32/s33/s36 — the same set as pre-merge code; the mergefix
regressions are gone). Zero dangling audits, shorts, or rests on all 12
boards; the merge commits 32-45 nets per board and *removes* 1.6-3.1 mm
of copper. Remaining misses are all pre-merge artifacts: the −12V wall
(s34 both configs, s35 w64cap), the C1InCV split (s35 w64cap), +12V no
path (s35 base). Results `/tmp/knob_probe/results/guardfix_*.json`,
`guardfixbase_*.json`; driver log `logs/guardfix_battery.log`.