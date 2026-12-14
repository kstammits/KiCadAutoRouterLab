# 0024 — Relief shove ships inside the product flow, tree is the writeback truth


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
ADRs 0020–0023 built `propose_shove`/`shove_relax_board` as a standalone
relief engine (UI Shove button, study galleries). Nothing in the shipped
pipeline used it: `run_product_flow` routed → polished → lifted → groomed
→ audited, so every GUI route and seed gallery carried the original
tight-but-legal squeezes. This wires relief into the product path and
records where it sits and why.

## Decision

- Relief is a **terminal shaping stage** inside `run_product_flow`, after
  the polish/lift/groom tail and before the final sign-off audit. It runs
  *last* on purpose: relief is tree-level (it re-emits copper through
  `apply_routes_to_tree(rip_up_nets(...))` and never writes back into
  `net_routes`), so placing it before polish/lift would let those stages
  rebuild from stale routes and eat the relief. ADR-0023 gave each adopted
  proposal its own biarc refit, so relief no longer *needs* a downstream
  polisher — it ships smoothed.
- Gated on `RoutingParams.shove_relief` (default **True**) independent of
  the polish gate, so users who skip smoothing still get relief from base
  routing. Knobs: `shove_passes` (default 2, validated 0–4, 0 disables)
  and `shove_pressure_mm` (default 0.5 — the spark relief rule, distinct
  from `clearance_mm`, the DRC floor). Scope is `all`: power/ground squeeze
  nets move too, not just signals.
- **The tree is the single source of truth for the writeback.** The GUI
  server does not trust `result.pcb_tree` wholesale: it rebases onto
  `polish_writeback.tracks/vias/arcs` under a lock (a placement edit can
  move footprints mid-route). That writeback is normally re-derived from
  `net_routes` via `routes_to_tracks_vias`. Relief-changed nets are stale
  in `net_routes`, so a naive integration reverts relief copper on rebase.
  Fix: after relief, fold relief-changed nets into the union writeback by
  converting their copper from the **final tree** through
  `model_copper_for_nets(board_model(result.pcb_tree), union)` — one tree
  projection for polish/lift/groom/relief together. Without a polish
  writeback (polish skipped) the relieved `result.pcb_tree` ships directly.
- `shove_relax_board`'s per-net model→output conversion was extracted into
  the shared `model_copper_for_nets` helper so the standalone path and the
  flow fold use one implementation.

## Notes

- The final `audit_routed_tree` iterates `net_routes` for net *names* but
  reads copper from the tree, so stale relief-era route geometry is inert
  there — it verifies what actually ships. No route rebuild needed for the
  sign-off.
- tube111 seeds 1/3/20/21: relief relieves 17–20 nets each (the CV/tube
  signal squeezes — C1InCV, C2TubeIn, R40-Pad1, R16-Pad1), all boards ship
  audit-clean, wire +9–14 mm (~1%). Residual pressure sits on wide power
  pours (±12V) and GND, bounded by their width and fixed anchors — relief
  buys what room the geometry allows.
- `last_polishable` still holds `result.net_routes`, which is stale for
  relieved nets (lift/groom update routes, relief does not). A manual
  Polish *after* an auto-relieved route can therefore rebuild a relieved
  net from pre-relief coords. Pre-existing shape of the polish cache;
  revisit if the Polish button proves to undo relief in practice.
- Deferred: a worst-N cap on relief candidates. Today relief is all
  pressured nets × `shove_passes` grid rebuilds, which is the main
  wall-time add on dense boards. If the A/B shows relief dominating route
  time for the GUI, cap by spark pressure (matching the gallery's top-12)
  rather than dropping the default.

## Follow-up — the cost was the probe scan, not the grid (0024a)

The first in-flow A/B (seed 1) put relief at ~626s (253s → 879s, 2.5×).
The hypothesis was the per-net occupancy-grid build. Profiling a single
`propose_shove` killed that: 88% of the time was `measure_spark` →
`_probe_point`, a linear `O(samples × shapes)` shapely scan over every
foreign pad/via/track per centerline sample; the grid build never placed.

Fix is a per-net spatial index (`shove_measure._SparkIndex`): foreign
pads/vias/lines get one `STRtree` each, reused across all of the net's
samples (`O(samples × log shapes)`). Tracks/arcs are indexed by a
`seg.buffer(half)` capsule because margin is `raw_centerline_dist −
own_half − half`, and minimising capsule distance is exactly minimising
margin — a raw-geometry nearest would mis-pick when foreign widths
differ. Two exactness traps, both pinned:

- **Margin arithmetic**: the winner is selected by capsule but its number
  is re-derived with the scan's own `project→interpolate→distance`, not
  GEOS-exact distance — the ladder's strict `>`/`<=1e-9` rung gates flip
  on a last-bit change.
- **Ties**: `STRtree` returns an arbitrary winner among equal-distance
  shapes; the scan keeps first-in-list. `buffer` rounding also breaks a
  true raw tie (e.g. a net equidistant between two equal rails → the push
  vector would flip and the tent moves the wrong way). Candidate set is
  widened by a small box so every shape the raw margin could tie is a
  candidate, then first-in-list breaks it identically.

Result: 3.6× on the eight largest tube111 nets, byte-identical relief
decisions. `test_spatial_index_matches_linear_scan_exactly` and
`test_index_breaks_margin_tie_first_in_list` pin parity; the deferred
worst-N cap is now optional headroom, not required for the GUI default.

`tests/test_flow.py::TestReliefShove` pins: off leaves no relief record;
roomy boards are inert; a squeezed board ships relieved and the writeback
survives the exact server rebase (fails if the fold is skipped).
