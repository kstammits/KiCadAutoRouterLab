# Jitter sweep — 80-run failure inventory

Date: 2026-12-20 (rev. 1, same day — supersedes the original §3–§5:
the residue attribution and the open decisions were resolved by strip
validation and the clearance inventory; this version states the current
truth inline, and the decisions live in ADRs 0047/0048)
Scope: full corpus run of `scripts/batch_seed_sweep.py` — tube111 and
DCCF.sved × seeds 31–70 (80 runs), 5 mm placement jitter, `run_seed`
pipeline (place → legalize → tidy → full `run_product_flow`, effort 2.0,
1000 sim iterations), kicad-cli v10.0.9 DRC on every shipped board.

History note: a first attempt (8 workers, output in `/tmp`) overloaded the
box into a crash; the reboot wiped `/tmp` and all 45 finished runs. The
numbers below are from the relaunched 2-worker sweep, which completed
80/80 with zero errors. The first DRC triage attributed *all*
routing-introduced clearance findings to failed-net residue; strip
validation disproved that for the clearance class — they are a genuine
healthy-net class (§3.4).

## 1. Run health

- Median 626 s/run, p90 749 s, max 1315 s; peak RSS ≤ 1 GB/worker.
- Placement legality: 63/80 runs ended legal. Legality does **not**
  predict routing failures (legal runs averaged 1.4 failed nets, illegal
  2.0 — both dominated by GND): failures are structural, not pose luck.
- Every run routed most nets: tube111 61/63 avg, dccf 48/50 avg.

## 2. Failure inventory — one net dominates everything

All 80 runs carry at least one failed net; 121 failure events total:

| net | runs affected | reason split |
|---|---|---|
| **GND** | **80/80 (both boards)** | splice disconnected ×50, budget exhausted ×24, no path ×6 |
| -12V (tube111) | 16/40 | no path ×10, budget ×6 |
| +12V (tube111) | 15/40 | budget ×10, no path ×5 |
| one-offs | 10 events | dangling-end/split/short audits, 1 each (incl. C1InCVLED short-to-GND) |

GND fails on **every seed of every board** — it is not board-specific.
The dominant mode is `splice disconnected: terminals outside routed
copper` (piecemeal splice stranding terminals of the giant ground net),
second is the 4M-expansion budget running out. Neither is a corridor/room
problem: it is the **large-net machinery**. One fix here cleans nearly all
failures on both boards.

The ±12V failures (31 events, tube111 only) corroborate the parked
rail-room todo (`docs/todos/rail-room-placement.md`). DCCF is otherwise
pristine: three one-off events across 40 runs.

## 3. DRC findings — attributed

Per shipped board (80-run averages): 312 raw violations, 115 actionable
(after `DEFAULT_IGNORED_TYPES`), 87 unconnected pads. Four classes:

### 3.1 Out of our control (fixture baseline)

| type | per run | fixture baseline |
|---|---|---|
| lib_footprint_mismatch | 38.8 | tube111 23 + dccf 53 (avg 38) — KiCad 10 lib drift |
| lib_footprint_issues | 12.0 | 7 + 17 (avg 12) |
| annular_width + padstack | 2.5 + 2.5 | tube111 5 + 5, dccf 0 (J6 zero-annular PTH) |

### 3.2 Placement-introduced (warning-level, cosmetic)

- `silk_overlap` 167/run vs fixture baseline 10–20 — jitter packing makes
  ref fields/graphics collide. Candidate: silkscreen-aware tidy halo.
- `courtyards_overlap` 4.0/run — actually *below* the fixture baseline
  (9.5 avg): placement improves the original designs here.

### 3.3 Routing-introduced dangling = failed-net residue (resolved)

`via_dangling` 11.7/run and `track_dangling` 3.0/run were failed-net
residue: the `via_dangling` count **equals the failed nets' via count
exactly in 77/80 runs** (the 3 mismatches have *fewer* dangling vias than
failed-net vias — some residue happens to stay connected on both
layers), and `track_dangling` tracks the same residue (e.g. a failed
C1InCVLED stub 0.157 mm from another net's via). Direct count: tube111
s31 GND failed yet shipped 23 segments + 15 vias; dccf s31 shipped 8 GND
vias with zero segments. The strip (ADR 0047) removes the class:
validation runs (tube111 s31/s33, dccf s43) zeroed both (`via_dangling`
15/22/9 → 0, `track_dangling` 2/2/6 → 0; unconnected 106→92 / 93→70 /
75→72 — the dangling vias had been counted as unconnected). The 87
unconnected pads/run are mostly GND + rail pads — an honest failure
signal, not noise. `hole_to_hole` stays rare (~1 run in 5: two same-net
vias 0.1 mm apart — duplicate via emission, needs a merge guard).

### 3.4 Routing-introduced clearance = a healthy-net class (the real discovery)

The `clearance` findings that survive the strip are **not** residue:
they are genuine healthy-net sub-cell encroachments. The engine's own
true-geometry audit (`measure_spark` per net at the 0.21 mm rule — 0.2
board rule + 0.01 safety; `inventory/inventory_clr.py`, all 80 after-
boards, 0 errors) found:

- **47/80 boards carry ≥1 genuine healthy-net flag** — systemic, not a
  one-off. 57 genuine flags: **44 real violations** (< 0.2 mm board
  rule), 13 in the engine's 0.20–0.21 mm safety band (pass kicad-cli,
  fail the engine's +0.01 rule). Plus 23 residue flags (failed-net
  copper — the strip removes them) and 4 artifacts (healthy net pressured
  only by failed-net residue — also removed).
- **Patterns**: tube111 flags cluster on the ±12V rails through the J1
  tube-socket corridor (neighbors C1TubeOut / C2TubeIn / J1 pads /
  grid_cv); DCCF flags sit on the ±5V rails against pot wipers (RV1-Pad2),
  diodes, and outputs. Power rails dominate; worst single flag: tube111
  s36 +12V at 0.072 mm. The specimen board is preserved at
  `flags/tube111_s31_clearance/`: a healthy -12V track at 0.130 mm from
  J1 pin 1, identical pre- and post-shaping — router-emitted below the
  0.1 mm cell diagonal, caught by the ADR 0045 terminal gate, and kept
  under the keep+report policy when the lateral refit could not fix it.
- **Authority cross-check** (kicad-cli sidecars vs engine scan): 38/80
  runs match exactly (delta 0); **no run has a negative delta** —
  kicad-cli never sees fewer. Positive deltas (kicad-cli counts more)
  are pair-vs-net granularity, the excluded residue-net flags, and the
  parked zone/pour clearance class. The engine scan is a valid authority.

## 4. What shipped since (same day)

- **Strip** (ADR 0047, proposed): sign-off rips every failed net's
  copper before anything ships, and the stripped tree re-audits clean —
  including the detected-but-shipped C1InCVLED short case that helped
  motivate it. Validation in §3.3.
- **Visibility**: `clearance_clean` / `clearance_flagged` (reason + min
  margin per net) now travel with every run's metrics, printed per-run
  and in the batch summary — the gate's flag is no longer report-only.
- **Escalation ladder** (ADR 0048, proposed): the 0045 terminal refit
  sweeps nudge buffers `(1.0, 0.75, 0.5)`, classic first; every rung
  faces the identical adoption gate (re-scan + shorts + islands +
  dangling, at emission precision); the first clean candidate wins, else
  keep+report (flagged nets keep their copper; flags never feed the
  strip). Measured over all 57 genuine-flag nets
  (`inventory/ladder_measure.py`, read-only): **18/57 adopted (32%), 39
  flagged, 0 errors**. Every adoption won on a gentle rung (0.75×: 12,
  0.5×: 6); wider rungs (1.5×, 2.0×) won zero over 57 nets and were
  pruned. All adoptions are DCCF (18/30); **tube111 adopted 0/27** — the
  deep J1 corridor flags are wedged with no lateral room.
- Tests: `tests/test_clearance_refit.py` 15/15 (ladder mechanics
  structural + overshoot adoption behavioral); fast behavioral gate 338.

## 5. Open items

1. **GND large-net fix** — splice-terminal repair and/or budget scaling
   by net size; biggest win, both boards, 80/80 seeds affected.
2. **A* reroute rung** for the 33 re-scan-wedged nets — no lateral room
   in the push direction; depth does not predict fixability (DCCF's
   shallow 0.19 mm rails wedge against each other just as deep tube111
   corridors do). Design input: reroute the pressured piece with the
   offending pad expanded by deficit + margin, adopt only on full
   gate-chain pass. The measurement names the target list.
3. **Islands investigation** — 5 tube111 rails where the refit breaks
   connectivity at every buffer (gate reverts safely; a fixability gap,
   not a shipping risk). Junction/extension edge case of its own.
4. **Rail-room placement** for tube111 ±12V (parked todo, 31 failing
   seeds of evidence).
5. One pad-to-pad welded flag (dccf_s33 O2) — structural; only the A*
   rung or a manual fix, never a lateral one.
6. Optional/later: silkscreen-aware placement halo (167/run silk
   overlaps); duplicate-via merge guard (`hole_to_hole`); fixture library
   refresh for the KiCad 10 drift (maintenance, not a router fix).
7. Paperwork: bless 0047 + 0048 (AGENTS.md invariant line for 0047);
   `PYTHONHASHSEED=0` pin decision for the batch launcher (caveat: new
   sweeps then differ from this corpus's reproducibility).

## 6. Artifacts

- `/home/karl/jitter_sweep/` — the corpus: `<board>_s<seed>/` (placed /
  before / after `.kicad_pcb`, metrics JSON, DRC sidecars), `index.json`,
  `sweep.log`.
- `/home/karl/jitter_sweep/inventory/` — `inventory_clr.py` + per-run
  `*_clr.json` + `summary.json` (the §3.4 audit); `ladder_measure.py` +
  `ladder_measure.json` (the §4 ladder measurement).
- `/home/karl/jitter_sweep/flags/tube111_s31_clearance/` — the specimen
  board + README (violation geometry, probe verdict, policy).