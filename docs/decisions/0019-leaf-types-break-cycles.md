# 0019 — Leaf types break import cycles; copper lives in board_model


Date: 2026-12-07 (recorded 2026-12-13 from git add commit 444d25a)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
Three import cycles made correctness fragile: `pipeline <-> finish_routes`,
`pipeline <-> refine` (both via `RoutingResult` bound before submodule
imports), and the logical `smooth <-> biarc` loop (biarc imported walkability
through the `smooth` facade; `smooth_pass` re-imported biarc lazily with
"import would cycle" comments).

## Decision

- New leaf `routing/result.py` owns `RoutingResult`. `pipeline.py`
  re-exports it; `finish_routes`/`refine` import from `result` (refine gets
  `RawRoutes` from `route_raw`). `pipeline -> stages` is now one-way;
  `refine` reaches back only via call-time `from .pipeline import ...`
  for monkeypatching.
- `biarc.py` imports `_blocked_footprint_hit/_footprint_clear/_line_walkable`
  from `smooth_core` directly, not via the `smooth` facade.
- New leaf `board_model/copper.py` owns `pad_copper_polygon` /
  `pad_present_on_layer`. `placement/contact.py` re-exports both;
  `routing/{verify,groom,egress}` import from `board_model.copper`, so the
  emit gate no longer depends on placement.
- `_overlap_depth_mm` moves to `placement/contact.py` (wrapper over
  `_overlap_depth_along`). `force.py` re-exports it; `depenetrate.py`
  imports from `contact`, so the eject pass depends on geometry only.
- `svg_render.py` imports `PlacementProposal` from `placement.proposal`
  and `DEFAULT_IGNORED_TYPES` from `validate` (leaf owner); the courtyard
  helper is imported lazily inside `_courtyard_edges`.

`tests/test_layering.py` (structural) pins the identities and the
refine-without-pipeline import.

## Alternatives rejected

- Moving `_footprint_courtyard_polygon` to board_model too: it needs the
  rigid-fit helper from `placement.rigid`, which would pull placement
  back into board_model. Kept in contact with a lazy svg_render import.
- Merging `smooth`/`biarc` into one module: true but larger churn; the
  one-line import fix removes the top-level cycle with no behavior change.
