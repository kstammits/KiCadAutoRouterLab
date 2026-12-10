# ADR-0027: connectivity is real copper contact; floating spurs get pruned last

Date: 2026-12-11
Status: proposed (awaiting Karl's line)
Pinned by: `tests/test_copper_integrity.py` (behavioral)
Implements: AGENTS.md "Measure emitted copper from `Track`/`Arc` objects,
never in-memory fields" (0016); refines "the redundant-loop trim ... keeps
<0.5 mm stubs" (0026) — sub-half-millimetre pieces that touch no terminal
are now dropped by a separate island-gated prune.
Supersedes: nothing. Refines the shared touch epsilon in `verify.py`.

## Context

On a 4 mm-jitter tube111 (seed 26), `C2TubeIn` shipped with a fillet arc
whose flank grazed a U2 pad by **7.7 µm** while its tip sat 0.29 mm in the
air — visibly unconnected, yet the product audit reported
`connectivity_splits {}`. Root cause: `net_copper_islands` buffered every
shape by `_TOUCH_EPS_MM = 0.01 mm` on both sides and unioned on `intersects`,
so any two pieces a hair over 0.02 µm apart joined. Every adopt/commit site
that trusts that predicate inherits the false connection:

- `commit_shaped_copper` (`verify.py`) — the shaping writeback revert.
- `audit_routed_tree` (`verify.py`) — the final shipped-copper sign-off.
- `shove_propose.py` relief adoption (`== base_islands`).
- `flow.py` redundant-loop trim (`== base`).
- `groom.py` — already strict (`_touched_mm` uses `intersects`/`distance 0`),
  so the loose epsilon never protected groom anyway.

The width buffer on tracks/arcs/pads already forgives real geometry up to a
trace width, so no extra slack is needed for genuine joints. The 10 µm
epsilon was there because *shorts* wanted to be conservative; connectivity
should not be.

Separately, 4 mm-jitter runs left floating nubs: a 0.1 mm spur track with
neither end on a pad/via, grazing an arc mid-board. `trim_redundant_signal_loops`
(ADR-0026) deliberately keeps sub-0.5 mm stubs because they are usually
pad-entry connectors — a blanket short-stub drop would violate that. The
right cut is narrower: a short track whose neither endpoint touches its
net's own pad/via is not a connector and can be pruned island-gated.

## Decision

- **Split the connectivity epsilon from the shorts epsilon.** Keep
  `_TOUCH_EPS_MM = 0.01` for shorts (over-reports, safe). Add
  `_CONTACT_EPS_MM = 1e-6` (float noise only) used by
  `net_copper_islands`'s union buffer. A real overlap or a shared exact
  endpoint still joins; a µm-scale gap correctly splits, matching what
  KiCad considers connected and what the eye sees as broken.
- **Prune floating stubs last.** Add
  `prune_floating_stubs(tree, params, model, nets, extra_power)` running in
  `run_product_flow` after trim (and therefore after relief and polish):
  for each **signal** net, greedily drop short tracks (`< _STUB_MAX_MM =
  0.5`) when (a) neither endpoint lies on the net's own pad or via copper
  (real-contact test at `_CONTACT_EPS_MM`) and (b) removal leaves the
  `net_copper_islands` count unchanged. Ground/power are skipped (stubs
  are pour/stitch intent). The prune never disconnects a terminal because
  the island check is the shipped-audit helper itself. Unconditional; no
  new params field, no wire-key change.
- **No new emit-gate connectivity check.** The graze is sub-grid-resolution
  (µm), invisible to the grid-level `_resolve_gate_trip`. All mm-level
  adopt/commit paths already share `net_copper_islands`, so tightening that
  predicate propagates the fix everywhere the mm copper exists. Reverting
  the offending net's shaping falls back to already-connected incoming
  copper (a per-net revert, not a global fail), so the pipeline terminates
  without a waste-forever loop.

## Consequences

- Shaped copper that would disconnect a terminal is reverted per-net at
  commit rather than shipped; the smoother's work on that net is discarded
  but only that net's. This is the cheap fallback; the follow-up (pin pad
  contact so fillets keep it) is out of scope.
- Ground/power stubs remain (intentional); signal spurs vanish on every
  shaping run, saving wire and cleaning the visual gallery.
- Existing boards that "passed" under the loose epsilon may now report
  splits. That is correct: they were unconnected. The commit gate reverts
  them to connected copper at run time.

## Rejected alternatives

- Add an mm-level connectivity check to `_resolve_gate_trip`: cost per net
  in the hot smoothing loop; duplicates what commit already does; the
  predicate would still share `net_copper_islands`, so no new coverage.
- Widen or split shorts and edge rules independently: shorts are already
  conservative on purpose; the leak was purely the connectivity union.
- Prune every short track: violates ADR-0026's pad-entry-connector
  protection; would strip real pad stubs.
