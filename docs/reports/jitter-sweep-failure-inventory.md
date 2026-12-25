# Jitter sweep — 80-run failure inventory

Date: 2026-12-24 (rev. 2 — supersedes §3.3's "resolved" closure and adds
§3.5: the shaper-leak dangling class, its two mechanisms, the ADR-0049
fix + amendment, and the full-pipeline re-test of the 7 affected seeds.
Rev. 1 below stands for everything else; decisions live in ADRs
0047/0048/0049.)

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

### 3.3 Routing-introduced dangling = failed-net residue (resolved — but not the whole class; see §3.5)

Rev. 2 caveat: the residue attribution below holds for the kicad-cli
`via_dangling`/`track_dangling` **counts**, but the engine's own sign-off
continuity audit later found a second, shaping-created dangling class
(7 nets) that the strip contains without resolving — §3.5.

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

### 3.5 The shaper-leak dangling class (rev. 2)

The sign-off continuity audit (`_net_dangling_ends`: every shipped
endpoint must land on own-terminal copper or a shared endpoint within
1 µm) flagged **7 nets across the 80-run corpus** with a dangling end on
the *final* board. Routed boards are clean in all 7 — the break is
**created by shaping**, then the strip (0047) deletes the whole net.
Containment works (zero invalid copper ships; the additive corpus's
after-boards carry 0 dangling ends); the class is **net loss**, not
board damage.

**Mechanisms** (diagnosed on shipped trees + a captured pre-strip tree):

- **Mechanism 1 — near-miss rests** (dccf s33 `Net-(C2-Pad1)`, tube111
  s40 `Net-(D3-Pad2)`, s48 `C1InCV`, s61 `grid_cv`): a track tip rests
  0.032–0.166 mm off another same-net span's centerline — copper overlaps
  (half-widths sum 0.25+), so the island audit reads the net connected,
  but no graph node exists and the tip reads as a stub. `straight_merge`
  builds the geometry: it collapses the fragments around a junction into
  one chord and the incoming fragment's end floats off the chord's
  interior (s40: 0.033 mm, stage-snapshot traced).
- **Mechanism 2 — disconnected ends** (dccf s43 `VR+` dangling arc spur,
  tube111 s46 `C1TubeOut` stranded fragment): nothing splittable in
  reach — prune/flag class, deliberately out of the snap fix's scope.
- **Refit foldback** (tube111 s65 `Net-(R16-Pad1)`): router emitted an
  arc-vs-segment near-short (−0.247 mm); clearance refit reshaped the
  arc, dropped a segment, and emitted a foldback that split the net into
  two islands. Its own class (pre-strip capture preserved).

**Fix — ADR 0049 (proposed) + amendment**: joint-hygiene pass (3.6),
"near-miss rest": a free tip with no vertex target that overlaps a
same-net span's interior splits the span at the tip's projection
(copper-identical) and is driven onto the rounded vertex, so the contact
ships as a real node. Guards fail-closed (near-joint 0.15 mm band,
sliver 0.05 mm, one rest per span, delta + strict dangling-shrink +
clearance gates). The **amendment** (post-move projection) came from the
re-test: (3.6) originally skipped spans whose ends carried moves from
the same pass's coalesce sub-passes — on s40 that skip refused the only
eligible target (coalesce had just nudged the chord 0.141/0.100 mm), and
a raw-geometry projection would have landed the tip ~0.03 mm off the
moved chord anyway. Projection now uses the span's post-move ends;
in-flux spans are valid targets.

**Full-pipeline re-test** (7 seeds, fresh outdir
`/home/karl/jitter_sweep_retest`, `PYTHONHASHSEED=0`; placement
byte-identical to the additive baseline — verified before launch, so any
copper difference is the code's): **s48/s61 flipped stripped → shipped**
(42.3 mm / 13.9 mm of signal copper recovered, zero dangling, DRC
unconnected −2 each); **s33/s43/s46/s65 unchanged** (fail-closed,
Mechanism 2, foldback — as pre-registered); **s40** stayed dangling
pre-amendment, diagnosed at stage level; the amendment fixes it,
**verified green**: extended behavioral tier **381/381** (33 min,
incl. tube111+slow); instrumented s40 re-run post-amendment ships
`Net-(D3-Pad2)` (failed 3→2; stripped = GND + D6-Pad2 only), joint-
hygiene snapshot shows the chord split at (97.139, 67.705) with the tip
driven onto the shared vertex, dangling=0. The routed snapshot is
byte-identical (sha256 `a6357e9a…`) across the pre-amendment run, the
post run, and the sweep — routing untouched; the amendment acts only
in the joint passes. Note: `align_copper_joints` runs **twice** (the
polish-internal joint pass + the joint-hygiene stage), so the polish
snapshot shifts slightly too — (3.6) fired earlier on another net's
rest and the downstream merges absorbed it (straight_merged byte-
identical).

**Survivor census** (golden corpus, 80 after-boards, (3.6) applied
live: 40 dangling ends → 37): the three Mechanism-1 nets on s40/s48/s61
resolve; the 37 survivors are other classes — **23 near-coincident
joints** (tip 0.15–0.25 mm from a same-net endpoint, copper overlapping,
projection lands on an end: just outside the coalesce snap band —
s43/s46 live here, refining their old "nothing in reach" label), **13
stranded** (true Mechanism 2, nothing within reach), **1 s33**
(fail-closed; post-amendment its path becomes "attempted → clearance
gate rejects", same shipped outcome). No under-catching: (3.6) fires on
everything in its own class.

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

### 4.1 Since rev. 1 (Dec 21–24)

- **Additive steep-halo stamp** (`build_fanout_cost`): A* detours around
  corridors too narrow instead of stamping a soft cost. 80-run additive
  re-validation (`/home/karl/jitter_sweep_additive`): genuine healthy-net
  clearance flags **57 → 37 (−35%)**, zero invalid copper shipped. (The
  37 here are clearance flags — unrelated to the 37 dangling-end
  survivors in §3.5; same number, different class.)
- **Refine ships shaped copper** (order-space search inside the product
  flow) + strip/refit-ladder commits (0047/0048) + batch sweep launcher.
- **ADR 0049 + amendment** (§3.5): near-miss rests, split-and-drive,
  post-move projection. Fast behavioral gate 339 → **340**; extended
  tier + s40 re-run gating the commit.
- **Re-test infra**: per-corpus `NOTES.md` provenance notes (golden /
  additive / retest), dangling gallery (`dangling_gallery/`), s40
  stage-snapshot tracer (`record_stage_trees` replay), survivor
  classifier (`classify_remaining_dangling.py`).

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
7. Paperwork: bless 0047 + 0048 + **0049 (incl. amendment)** (AGENTS.md
   invariant line for 0047); `PYTHONHASHSEED=0` pin decision for the
   batch launcher — rev. 2 evidence softens the caveat: the re-test ran
   pinned and produced placement **byte-identical** to the unpinned
   additive corpus (jitter RNG is seeded and consumed in list order), and
   routed copper matched across golden/additive/re-test on s40's before
   board. Pinning is comparability-safe; Karl's call stands.
8. **Mechanism-2 prune/flag spec** (§3.5): 13 stranded fragments + the
   s43-style arc spurs — no copper in reach to snap to. Decide prune vs
   flag vs reroute-per-net; the stub-prune precedent (island-gated,
   <0.5 mm) is the starting point, but these are shaped-copper breaks,
   not router residue.
9. **Near-coincident joint class** (§3.5 census): 23 dangling ends sit
   0.15–0.25 mm from a same-net endpoint with copper overlapping — just
   outside the coalesce snap band, so no pass owns them. Options: widen
   `_JOINT_SNAP_MM` for track-track pairs only (the star-only scope
   exists to prevent fan-collapse; widening the band widens what star-only
   must refuse), or a coalesce rung that extends a span end onto a near
   endpoint. Not (3.6)'s class — its projections land on ends, not
   interiors.
10. **Refit foldback** (s65 class): clearance refit reshaping an arc into
    a foldback island split. Needs its own guard or refit-order review;
    pre-strip capture preserved at
    `/home/karl/jitter_sweep_additive/s65_prestrip.kicad_pcb`.

## 6. Artifacts

- `/home/karl/jitter_sweep/` — the corpus: `<board>_s<seed>/` (placed /
  before / after `.kicad_pcb`, metrics JSON, DRC sidecars), `index.json`,
  `sweep.log`.
- `/home/karl/jitter_sweep/inventory/` — `inventory_clr.py` + per-run
  `*_clr.json` + `summary.json` (the §3.4 audit); `ladder_measure.py` +
  `ladder_measure.json` (the §4 ladder measurement).
- `/home/karl/jitter_sweep/flags/tube111_s31_clearance/` — the specimen
  board + README (violation geometry, probe verdict, policy).
- `/home/karl/jitter_sweep_additive/` — the 80-run additive re-validation
  corpus (§4.1) + investigation artifacts: `dangling_gallery/` (the 7
  shaper-leak cases rendered with gap facts), `s65_prestrip.kicad_pcb` +
  `capture_s65.py` (the only copy of s65's pre-strip break),
  `gallery_dangling.py`, `compare_corpus.py`.
- `/home/karl/jitter_sweep_retest/` — the full-pipeline re-test of the 7
  shaper-leak seeds under ADR-0049 + amendment (§3.5), with per-corpus
  provenance `NOTES.md` in all three sweep dirs and per-seed `RUN_NOTE.md`.
- `/tmp/opencode/` (scratch, reproducible): `s40_instrumented.py` +
  `s40_stage_analysis.py` (stage-snapshot replay/tracer for the s40
  diagnosis), `classify_remaining_dangling.py` (survivor census),
  `retest_compare.py`, `corpus_dangling_check.py` (the old end-applied
  proxy).