# Shove relief moved +12V copper past the board outline (s34, w64cap)

Date: 2026-12-16 · Status: **investigation complete, fix pending decision**
Board: `/tmp/stage2/base/tube111_placed_s34.kicad_pcb` · seed 34 ·
overrides `{"window_margin_cells": 64, "max_terminals_per_net": 24}` ·
effort 2.0 · deterministic (~8 min/run).

## Symptom

`run_product_flow` reports `+12V` failed:

> `+12V copper 0.708mm past the board edge on the final board — routed copper
> must stay inside the outline`

Six +12V B.Cu tracks (width 0.5) run 0.15–0.45 mm **outside** region 1's exact
east edge (x = 103.55; offenders at x = 103.7–104.0), buffered depth up to
0.708 mm. The copper ships in the tree anyway; only the sign-off audit marks
the net failed.

## Evidence chain (forensic re-run, `record_stage_trees=True`)

Per-stage snapshot scans of +12V copper vs the exact outline polygon
(`_board_outline`, buffered half-width per element):

| stage snapshot      | +12V elements | outside |
|---------------------|--------------:|--------:|
| routed              |           137 |       0 |
| egressed            |           137 |       0 |
| reflowed            |           137 |       0 |
| viajogged           |           137 |       0 |
| polish_routes       |           137 |       0 |
| **shoved**          |           118 |     **6** |
| trimmed → grazes_closed → final | 118–120 | 6 |

Supporting facts:

- All piece gates (`fitted_pieces_violate`) for +12V region 1 report
  `viol=0` and every gate bbox caps at **max_x = 103.0** — the outside
  geometry was never shown to any piece gate. After the last polish gate
  (t≈274 s) there are **zero** gate calls for +12V; the flow ends t≈487 s.
- `net_routes["+12V"]`: all 19 branches inside (`cells_outside=0`), all 152
  fitted arc pieces inside — net_routes is stale w.r.t. tree copper after
  shaping (flow.py:1748 comment), consistent with the offenders not being
  in the pieces.
- `info["shove_changed"]` includes `+12V`; the shove report shows sweep 0
  adopted 21 nets with `+12V` **second in pressure order**, sweep 1 skipped
  it ("already relieved this run"). One relief move produced all six
  violations and the 137→118 element restructure (move + biarc refit).
- Terminal merge is innocent: `straight_merge_report: null` (committed
  nothing) and the offenders are already present in the merge input.
- Region 1 is a **convex** rounded rect (68-vertex polygon, ~3 mm corners;
  no concave features board-wide) — a straight seg between two inside
  points cannot leave a convex polygon, so the offenders' endpoints were
  created by a mover, not by chord geometry.
- KiCad's own DRC reported `drc_edge_violations: []` (tube111 board setup
  carries no edge-clearance rule) — the geometric audit is the only net.

## Root cause

Stage R (`shove_relax_board`, flow.py:1212/1759) runs **last** on fully
shaped copper, `scope="all"` → `power_ok=True` (flow.py:1273) → +12V is an
eligible target. The +12V trunk (branch 9) had been routed legally along the
east edge (cells at x ≤ 103.0, band wall keeps centers ≥ ~0.45–0.5 mm
inside), then spark pressure against foreign copper triggered a lift-style
relief move: `propose_shove` displaces the pressured chain ~0.9–1.0 mm
east and biarc-refits it (ADR-0023 path). The moved/refit copper lands
outside the outline.

The adopt gate (flow.py:1363–1378) re-vets candidates for **shorts only**
(`net_shorts`); there is no island, spark, or **outline** check.
`shove_propose.py` contains no outline/board-edge awareness at all (no
`covers`/`inside_board`/outline references), and shove output never passes
`fitted_pieces_violate`. The shoved tree is committed directly as the shipped
tree (flow.py:1774). The only outline test in the entire pipeline is the
final sign-off `audit_routed_tree` (flow.py:2038) — which runs after
commitment and can only report: the net fails, the copper stays.

**Why w64cap_s34 only:** w64's wider search window reroutes the +12V trunk
closer to the east edge, creating the spark pressure; the relief move then
crosses the outline. Base (w32) s34 routes the trunk farther inside, so any
relief move stays in. Other w64 seeds failed differently (s32 dangling, s35
split) — same class, different geometry.

## Invariant tension

"Shaping commits only audit-clean copper; gates never relax to make a step
fit" (0003/0022). Stage R's notion of audit-clean is shorts-only, while
sign-off also tests edge overhang — so Stage R commits copper the sign-off
audit rejects. The invariant's intent (shaping never ships dirty copper) is
violated; the merge stage has the same gate shape (shorts/islands/spark, no
outline) but did not fire here.

## Fix options

- **A (recommended): outline check in the shove adopt gate.** Extend the
  flow.py:1366–1377 dirty check with a per-net edge-overhang test on the
  candidate model (reuse `_audit_board_edge_overhang(model, {net})` or a
  light per-element `covers` test); reject the move on violation. Matches
  0003/0022 ("audit-clean" = what sign-off audits), minimal blast radius:
  a pressured net whose only relief crosses the outline keeps its pressure
  (pressure is not a sign-off failure; an outline violation is).
- **B: outline-aware proposal.** Clamp/forbid displacements in
  `propose_shove` that would leave the outline. Preserves partial relief but
  complicates the proposal geometry; unnecessary if A lands.
- **C: shared tree-level commit audit.** One helper (shorts + islands +
  spark + **edge**) run at every shaping commit point (shove, merge,
  relief, attach, graze). Most faithful to the invariant, largest change.

Test plan for A: structural/unit — synthetic edge-hug pressured net,
propose_shove → adopt rejected, copper stays inside, net ships; behavioral —
w64cap_s34 re-run → +12V passes sign-off (expected 61/63: −12V budget and
C1TubeOut dangling unchanged). ADR 0038 proposed if Karl picks a direction.

## Secondary observations (not chased)

- Reflow/polish gates flagged +12V with viol=41/43 on *inside* chords along
  x=101.80, y≈79.4–80.2 ("crosses hard exclusion") while the flight gate saw
  the same geometry clean — mask divergence between stages; the reflowed
  snapshot is outline-clean and sign-off flagged no shorts/splits, so this
  is a courtyard-class difference, not the escape mechanism.
- The 3×3 own-pad band carve-out (stage_flight.py:232–234) and region
  terminal restoration (stage_flight.py:337–346) are legal escape hatches
  from the edge band; no +12V pad is near the edge here, so neither fired.

## Repro

Scratch (ephemeral, /tmp): `/tmp/knob_probe/outline_forensics{,2,3}.py` +
`run_outline_forensics*.sh` (detached pattern), results in
`/tmp/knob_probe/results/outline_forensics_s34_v{1,2,3}.json`, logs in
`/tmp/knob_probe/logs/`. v3 (stage snapshots) is the decisive one.

## Resolution (2026-12-17)

Option A implemented. The Stage R adopt gate (`flow.py`) now re-vets each
shove candidate with `_audit_board_edge_overhang(cand, {net})` before the
tree is committed, fail-closed like the shorts revet; a refused net is
skipped with the reason `"shove would move copper past the board outline"`
and ships its original legal copper. `propose_shove` is unchanged — it stays
outline-blind by design; the gate is the enforcement point (sign-off stays
report-only).

- Pinned by `tests/test_flow.py::TestReliefShove` (behavioral):
  `test_relief_never_ships_copper_past_the_outline` — the real propose
  adopts the past-outline move (model-level candidate lands at x=25.3–25.65
  against the ±25 cuts; the model-level audit can't see it because
  `make_board` leaves `board_regions` empty — the outline only exists at
  flow level via the tree's edge cuts), the gate refuses it, and the tree
  ships unchanged copper (max x = 24.6).
  `test_relief_adopts_an_interior_move` — control: the same squeeze at
  x=20.0/19.7 is adopted and the relieved copper ships (max x ≈ 21.0),
  proving the refusal is containment, not a blanket veto.
- Tiers: fast behavioral 299 passed (+2 new), structural 510 passed.
- ADR: `docs/decisions/0038-relief-outline-containment.md` (proposed).
- Product re-run (`w64cap_s34_postfix`, exact original config, seed 34,
  detached, wall 571 s): **61/63** (was 60/63; base s34 is 60/63).
  +12V `ok=true` at the identical search (382567 expansions, total wire
  1236.1 mm unchanged) — the illegal shove was refused and the legal
  routed copper shipped. `signal_failed` empty (the C1TubeOut dangling
  end is gone too). −12V budget and GND budget failures unchanged (both
  fail on base s34 as well). Result:
  `/tmp/knob_probe/results/w64cap_s34_postfix.json`.