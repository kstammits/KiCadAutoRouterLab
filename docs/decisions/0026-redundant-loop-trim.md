# ADR-0026: redundant-loop trim is a tree-level, island-gated cycle break

Date: 2026-12-11
Status: proposed (awaiting Karl's line)
Pinned by: `tests/test_flow.py::TestReliefShove` (behavioral)
Implements: AGENTS.md "Stage order ... relief is the terminal stage, tree-level,
last" (trim rides the same terminal shaping tail after relief);
docs/decisions/0016 (measure emitted copper); docs/decisions/0024 (relief in the
product flow)

## Context

Relief and polish emit fillet arcs. A biarc whose curve sweeps through an
intermediate pad carries that pad along the arc, so the copper graph already has
edge pad1—pad2 (the arc) *and* edge pad1—pad2 (a separate straight chord to the
same pad) — a cycle where the chord is a duplicate connection, not needed for
connectivity. `Net-(R32-Pad1)` (tube111 s1) is the concrete case: one arc from
R34 to U3 curves through R32's pad interior (sagitta 4.4 mm, chord 4.6 mm, sweep
>180°), yet a 2.48 mm straight chord to R32 stayed.

Why it survived the groom: `groom._drop_redundant_segments` finds chord/chain
pairs and drops the chord only when it is the whole leg. Here the leg is a
via/branch carrying a fitted arc, and the surgery guards
(`groom.py:771` arc-anchor, `groom.py:784` via-anchor) refuse to cut a branch
that holds an arc or a via — correctly, since dropping the leg would drop the
arc. The route-object groom is structurally blind to "a track inside a leg is
redundant because an arc in the same net already joins its endpoints." A
route-object connectivity model that treats pad-on-arc as connected was tried
and did not reach this leg (the via/arc guards still blocked it), so the fix
belongs after emit, on the final copper.

## Decision

- Add `trim_redundant_signal_loops(tree, params, model, nets, extra_power=())`
  as a terminal shaping stage in `run_product_flow`, **after relief**, before the
  final sign-off. It runs on the final tree, so it cleans redundant legs
  regardless of whether relief, polish, or the base router created them.
- For each **signal** net that **owns an arc**, greedily drop the **longest
  tracks** whose removal leaves the net's `net_copper_islands` count unchanged
  (the exact connectivity the shipped audit uses). Arcs are never dropped —
  they are the connection the chord duplicates.
- Ground and power nets are skipped entirely: their loops are intentional
  pour/stitch redundancy (a GND ring or a power mesh is a cycle by design, and
  trimming it would thin the plane, not clean a mistake).
- Tracks shorter than `_TRIM_MIN_LEN_MM` (0.5 mm) are never candidates: a
  sub-half-millimetre stub is a pad-entry connector, cheap in copper, not the
  redundant chord the trim targets. The drop loop tests only long tracks but
  re-emits **all** non-dropped copper (stubs included) so they are kept, not
  lost.
- No margin or short re-check: removing copper can only widen clearance, so
  island-count equality is the whole safety guarantee. It is verified per trial
  against the shipped `net_copper_islands` helper, so the trim can never split a
  net. This is the one shaping stage that does not need a margin veto — it only
  takes copper away.
- Gated by `RoutingParams.trim_redundant_loops` (default True), round-tripped in
  `to_dict`/`from_dict`, validated as bool. Trimmed nets are folded into
  `polish_writeback` from the final tree (same ADR-0024 rebasing contract), and
  the intermediate copper is snapshotted as a `trimmed` stage tree.

## Consequences

- R32-Pad1 ships as a clean "arc + one leg" fan-out: the 2.48 mm chord is gone,
  the arc and the needed leg to the third pad remain, islands stay 1.
- Every routed board pays a post-emit pass over signal nets that own arcs. It is
  bounded (candidate tracks × island checks) and only touches arc-bearing nets;
  boards with no fillet arcs skip the inner loop.
- A redundant leg that is a clean straight chord with no arc/via anchor is *also*
  caught here (the groom already had those); the trim is the backstop that also
  reaches arc-hidden cycles. It is intentionally not wired into the groom.
- The trim can only remove copper, so it cannot introduce shorts or DRC
  regressions — the invariant tests assert island counts and `net_shorts` stay
  clean across the pass.

## Discriminative tests

`tests/test_flow.py::TestReliefShove::test_loop_trim_drops_only_redundant_chords`
builds a 3-pad signal net (arc A→M + needed leg M→B + redundant chord A→M) with
no routing. It asserts the chord is dropped, the leg and arc survive, and the
island count stays 1. Removing the island-equality gate makes the trim blind-drop
the leg too (islands split) and the test fails — the only reason it passes is the
connectivity check. `test_loop_trim_skips_ground` proves the ground skip (same
geometry on GND must be left intact); breaking the skip fails it.
