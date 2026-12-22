# Architecture map — where things live and what runs in what order

Navigation aid for the engine. The *rules* live in `docs/decisions/` (ADRs)
and as one-liners in `AGENTS.md`; this map is the "what touches what" view.
Open an ADR only when you change that area.

## Packages

| Package | Role |
| --- | --- |
| `board_model/` | `.kicad_pcb` S-expressions → `BoardModel`; `Track`/`Arc`/`Via`/`Point`; net/pad queries; `copper.py` pad geometry (shared leaf) |
| `placement/` | Force-spring simulation: `runner.run_placement`, `region` per-region sim, `force`, `contact` (wall law + pad copper), `depenetrate`, `align`, `legality`, `params` |
| `routing/` | Grid A* routing pipeline (~60 modules; family map below) |
| Top-level | `io.py` (tree I/O), `sexpr.py` (parse/serialize), `drc.py` + `validate.py` (kicad-cli checks), `svg_render.py`, `mass.py`, `ghost.py`, `strategy.py` (two-/four-layer mode presets) |
| `ui/` | Browser workflow: `server.py` dispatch over `server_state`/`server_jobs` + `handlers/`; `app-*.js` (shared globals) |
| `scripts/` | CLI drivers: `route_board`, `place_board`, `seed_gallery`, `batch_seed_sweep`, `shove_gallery`, `sweep_params`, `benchmark_*` |
| `tests/` | 944 tests, tiered by markers (`behavioral structural unit …`) |

## Control points — who enters the engine where

`run_product_flow` is the single product entry point; everything else is a
narrower tool around it. Shaping stages are internal — no caller reaches
them directly, and the flow owns their order (AGENTS.md invariants).

| Control point | Entry | Notes |
| --- | --- | --- |
| GUI **Route** | `_run_routing_job` → `run_product_flow` | recovery on/off per job flag / `retry_stages` |
| GUI **Refine Order** | same job, `refine=True` | order-space search *inside* the product flow; the winner ships shaped copper exactly like a Route's |
| GUI **Pipeline** (0044) | `_run_pipeline_placement_job` | placement chain → review gate → `/api/pipeline/continue` routes the unprotected nets → DRC |
| GUI **Polish** | `_run_polish_job` → `polish_board` | re-polishes stashed routes; never the product flow |
| GUI **Shove** | `_run_shove_job` → `shove_relax_board` | relief on the *current* board copper; adopt-or-rollback per net; no product flow |
| `scripts/route_board.py` | `run_product_flow` | same copper the GUI Route produces |
| `scripts/seed_gallery.py` | `run_seed` | place + `run_product_flow` — the headless product path |
| `scripts/batch_seed_sweep.py` | `run_seed` in a fork pool | parallel seeded sweeps |
| `scripts/sweep_params.py` | `run_product_flow` | parameter variants over a fixture |

## The pipeline — `routing/flow.py::run_product_flow`

One entry point; returns `(result, cost_grid, routing_grid, info)`. `info`
is the diagnostics bundle (see *Diagnostics* below). The routing phase is a
three-way selector; the shaping tail is fixed order, and no tail stage can
fail the route (each never-fails block keeps the incoming copper).

```
        ┌─ routing phase (exactly one) ──────────────────────────────────────┐
        │                                                                    │
 refine │  refine_routing — order-space search over the ripped nets; the     │
=True ──►  winner passes the same finishing stack as a single trial; the     │
        │  recovery chain does not apply (its relay already re-routes)       │
        │                                                                    │
recovery│  route_with_retry — trial 0 route_nets, then on failure:           │
        │  refine relay → casualty repair → GND shove → signal shove;        │
(retry_ │  every rung adopt-or-rollback; grids rebuild over adopted copper   │
stages) │                                                                    │
        │                                                                    │
 else ──►  route_nets — single A* pass per net on the caller's grids         │
        └────────────────────────────────┬───────────────────────────────────┘
                                         ▼
        ┌─ shaping tail (marks = info["stage_times"] keys) ──────────────────┐
        │                                                                    │
        │  polish       apply_polished — re-smooth routed nets in-thread,    │
        │               keep-only-if-better; gate: polish arg + effort > 0   │
        │               + routed nets + grid; on error the route stands      │
        │  lift         lift_and_rewrite (stage L); gate: lift_max_joints>0  │
        │  groom_tail   apply_groom_tail — finishing trim over polish+lift;  │
        │               runs only when polish ran                            │
        │  relief_shove shove_relax_board (stage R) — spark relief on fully  │
        │               shaped copper; gate: shove_relief + shove_passes     │
        │  trim         trim_redundant_signal_loops — signal-only, island-   │
        │               gated, arc-anchored; gate: trim_redundant_loops      │
        │  stub_prune   prune_floating_stubs (0027) — dead spurs touching    │
        │               no terminal; island-gated; always                    │
        │  tht_attach   attach_tht_terminals_to_center (0028) — feeds driven │
        │               to barrel centers; always                            │
        │  graze        close_terminal_gaps — grazes fed onto pad copper;    │
        │               always                                               │
        │  straight_merge  apply_straight_merges (0031) — chords at emission;│
        │               gate: merge_straightaways                            │
        │  joint_hygiene   align_copper_joints (0039) — joints as graph      │
        │               nodes, audit-gated per net; always                   │
        │  clearance_refit  terminal true-geometry clearance audit + lateral │
        │               refit escalation ladder (0045/0048); flagged nets    │
        │               keep copper (keep+report); always                    │
        │  refill_drc   _refill_and_drc_shipped — pour refill + kicad-cli    │
        │               DRC; only when a terminal stage changed copper       │
        │  signoff      audit_routed_tree + signoff_strip_failed (0047) —    │
        │               failed nets' copper never ships; always              │
        └────────────────────────────────┬───────────────────────────────────┘
                                         ▼
                    (result, cost_grid, routing_grid, info)
```

Two contracts that cross the whole tail:

- **Writeback fold** — every tail stage that changes copper re-derives
  `info["polish_writeback"]` from the final tree (only when polish built
  one). The server rebases onto the writeback instead of assigning
  `result.pcb_tree` wholesale, so shared-state callers never revert
  tree-level nudges (relief, trim, prune, attach, graze, merge, joints,
  clearance refit all fold).
- **Stage snapshots** — `record_stage_trees=True` freezes each stage's
  copper under `info["stage_trees"]` (sign-off refreshes `polished` to
  the tree that actually ships). Opt-in, for review; never shipped.

Net order comes from the caller (0012); the tree is the shipped truth (0001)
and emitted copper is measured from `Track`/`Arc` objects, never in-memory
fields (0016).

## The routing module families

Dependency direction is one-way and pinned by `tests/test_layering.py`:

- **Apex** — `flow.py` (orchestrator), `pipeline.py` (`route_nets` entry),
  `retry.py` (recovery ladder). Stages are imported *by* these; nothing
  downstream imports `flow`.
- **Router** — `router.py` + `router_diag` / `router_neighbors` /
  `router_ripup` / `router_via` / `router_windows` (A* search internals).
- **Shove family** — `shove.py` (facade) re-exports the commit paths:
  `shove_evict` + `shove_reconnect`, which re-route via `pipeline` (and
  reconnect builds on evict). `shove_propose` — move proposals for relief,
  called by `flow.shove_relax_board` and `scripts/shove_gallery.py` — sits on
  the `shove_measure` measurement leaf. Measurement never feeds the commit
  paths; there are no back edges.
- **Stages** — `stage_chunks` / `stage_grid` / `stage_config` / `stage_flight`
  / `stage_smooth`.
- **Smoothing** — `smooth.py` / `smooth_core.py` / `smooth_pass.py` +
  `biarc.py` (shares helpers through `smooth_core`).
- **Shared leaves** — `result.py` (`RoutingResult`), `verify.py`
  (connectivity predicate `net_copper_islands` / `net_shorts`, shared by
  every adopt/commit path), `board_model/copper.py` (pad geometry).

## Diagnostics

`run_product_flow` already computes the full diagnostic bundle — the `info`
dict plus `RoutingResult` fields (`failed_reasons`, `failed_diagnostics`,
`net_stats`, timings). Drivers historically persisted only `failed_reasons`
and counts, then dropped the rest, so debugging a failed run meant
reconstructing state with ad-hoc scripts.

`routing/diagnostics.py` flattens that bundle into a JSON-safe per-net
failure dossier (reason, chunk diagnostics, recovery-ladder trace, terminal
actions, audit verdicts, per-net stats) plus a board summary and evidence
block. `scripts/route_board.py` writes `<out>.diagnostics.json` next to the
copper by default (`--no-diagnostics` to suppress). The artifact is metadata,
never copper: live route objects and stage trees are dropped, never
serialized (0016).