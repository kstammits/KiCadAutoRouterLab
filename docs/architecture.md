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
| Top-level | `io.py` (tree I/O), `sexpr.py` (parse/serialize), `drc.py` + `validate.py` (kicad-cli checks), `svg_render.py`, `mass.py`, `ghost.py`, `strategy.py` (net order) |
| `ui/` | Browser workflow: `server.py` dispatch over `server_state`/`server_jobs` + `handlers/`; `app-*.js` (shared globals) |
| `scripts/` | CLI drivers: `route_board`, `place_board`, `seed_gallery`, `sweep_params`, `benchmark_*` |
| `tests/` | 935 tests, tiered by markers (`behavioral structural unit …`) |

## The pipeline — `routing/flow.py::run_product_flow`

One entry point; returns `(result, cost_grid, routing_grid, info)`. `info`
is the diagnostics bundle (see *Diagnostics* below). Stage order:

1. **Trial route** — `route_nets`: single A* pass per net.
2. **Recovery ladder** (on failure, `retry_stages`) — `retry.py`: refine
   relay (candidate orderings → winner seed) → casualty repair → GND-sever
   shove → signal-sever shove. Each adopt-or-rollback; grids rebuild over
   adopted copper.
3. **Polish** — `apply_polished`: re-smooth just-routed nets, keep only if
   better (never fails the route).
4. **Lift** — `lift.lift_and_rewrite` (stage L).
5. **Relief** — `flow.shove_relax_board` (stage R): spark relief on
   fully-shaped copper.
6. **Trim** — `trim_redundant_signal_loops`: signal-only redundant loops
   (island-gated, arc-anchored, never drops arcs).
7. **Stub prune** — `prune_floating_stubs`: floating signal stubs (tree-level).
8. **THT attach** — `attach_tht_terminals_to_center`: feed legs to barrel
   centers (a multi-layer pad lands on every layer it is touched).
9. **Graze close** — `close_terminal_gaps`: SMD/via/joint grazes fed onto
   pad copper (additive; the connectivity predicate is never loosened).
10. **Straight merge** — `apply_straight_merges`: human-scale straight runs
    merge into long chords at emission.
11. **Pour refill + DRC** — `_refill_and_drc_shipped`: only when a terminal
    stage actually changed copper.
12. **Audit sign-off** — `verify.audit_routed_tree`: connectivity / shorts /
    edge / dangling. Split or shorted nets fail loud; copper stays in the
    tree for review.

## The routing module families

Dependency direction is one-way and pinned by `tests/test_layering.py`:

- **Apex** — `flow.py` (orchestrator), `pipeline.py` (`route_nets` entry),
  `retry.py` (recovery ladder). Stages are imported *by* these; nothing
  downstream imports `flow`.
- **Router** — `router.py` + `router_diag` / `router_neighbors` /
  `router_ripup` / `router_via` / `router_windows` (A* search internals).
- **Shove family** — `shove.py` (facade) → `shove_propose` + `shove_measure`
  (measurement leaves) and `shove_evict` + `shove_reconnect` (commit paths,
  which re-route via `pipeline`). Measurement sits *below* commit; there are
  no back edges.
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