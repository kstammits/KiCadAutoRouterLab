# Shaper-leak dangling class — handoff note

State as of 2026-12-25, on this branch (commits `794725d` → `657e84d`).
Full detail: `docs/reports/jitter-sweep-failure-inventory.md` rev. 2 (§3.5)
and ADR 0049 (`Status: proposed`).

## Done

- Joint-hygiene pass (3.6) "near-miss rest": a free tip overlapping a
  same-net span's interior splits the span at the projection (copper-identical)
  and is driven onto the rounded vertex, so the contact ships as a real graph
  node. Fail-closed guards: near-joint band (0.15 mm), sliver (0.05 mm), one
  rest per span, delta + strict dangling-shrink + clearance gates.
- Amendment (s40): projection/sliver/overlap use the span's **post-move** ends;
  in-flux spans are valid rest targets (the rebuild applies moves + splits
  together, so the driven tip lands exactly on the shipped chord).
- Validation: extended behavioral tier **381/381**. Full-pipeline re-test of
  the 7 shaper-leak seeds: s48/s61 flipped stripped → shipped
  (+42.3/+13.9 mm, DRC unconnected −2 each); s40 fixed by the amendment
  (instrumented replay: failed 3→2, split-and-drive at (97.139, 67.705),
  dangling=0, routed snapshot byte-identical across all runs); s33/s43/s46/s65
  unchanged, as pre-registered. Zero invalid copper shipped in any run.
- Survivor census (golden corpus, 80 after-boards): 40 → 37 dangling ends.
  The 37 are non-(3.6) classes, tabulated below — no under-catching.

## Awaiting Karl

| Item | Where |
|---|---|
| Ratify ADR 0047 / 0048 / 0049 (+ amendment) | `docs/decisions/` (0049 stays `proposed` until the line) |
| `PYTHONHASHSEED=0` pin for `batch_seed_sweep.py` | report §5 item 7 — evidence: re-test pinned, placement byte-identical to unpinned additive corpus |

## Remaining classes (need direction before code)

| Class | Size | Open question |
|---|---|---|
| Mechanism 2 — stranded fragments | 13 ends + s43 arc spurs | prune vs flag vs per-net reroute (stub-prune precedent: island-gated, <0.5 mm, but these are shaping-created breaks) |
| Near-coincident joints | 23 ends, 0.15–0.25 mm from a same-net endpoint, copper overlapping | widen `_JOINT_SNAP_MM` for track–track only (widens what star-only must refuse) vs a coalesce rung extending a span end onto a near endpoint; no pass owns them today |
| Refit foldback | s65 `Net-(R16-Pad1)` | clearance refit reshapes an arc → foldback island-split; refit guard or refit-order review; pre-strip capture preserved in `jitter_sweep_additive` |

## Artifacts (this workstation)

- Corpora: `/home/karl/jitter_sweep` (golden), `/home/karl/jitter_sweep_additive`,
  `/home/karl/jitter_sweep_retest` — each with `NOTES.md` provenance;
  per-seed `RUN_NOTE.md` in every seed dir. Retest corpus was built by
  pre-amendment code; the amendment's effect is gated by the extended tier +
  s40 replay, not by a re-sweep.
- Scratch (`/tmp/opencode/`, reproducible — described in report §6): s40
  stage-snapshot tracer (`s40_instrumented.py` + `s40_stage_analysis.py`),
  survivor classifier (`classify_remaining_dangling.py`), corpus comparison
  (`retest_compare.py`), detached-launcher patterns (`retest_run.sh`).
- Optional: fresh 80-run corpus under the amended code (~7 h detached,
  2 workers) for a clean golden baseline — not required to ship the fix.

## House rules reminder

- Sweeps: ≤2 workers; long runs detached (Popen `start_new_session=True`) with
  per-run log + DONE marker; poll, don't block.
- Keep+report policy for clearance-flagged nets (never strip); no invalid
  copper ships, ever.
- New ADRs stay `Status: proposed` until Karl's ratification line.