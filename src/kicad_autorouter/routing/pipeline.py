"""Pipeline entry point: route → finish → refine.

Public entry points (:func:`route_nets`, :func:`refine_routing`,
:class:`RoutingResult`); re-exports stage-A/B/C helpers importable from
``kicad_autorouter.routing.pipeline``.

Stage A (raw routing) lives in :mod:`routing.route_raw`, stage B
(stitch/writeback/refill/DRC) in :mod:`routing.finish_routes`, stage C
(order-space refinement) in :mod:`routing.refine`. :class:`RoutingResult`
lives in the leaf :mod:`routing.result` so stages import it without a
pipeline <-> stage cycle; it is re-exported here for compatibility.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Collection, Dict, List, Optional, Set, Tuple

import numpy as np

from ..board_model import BoardModel
from .params import (
    MAX_GRID_CELLS_TOTAL,
    RoutingParams,
    _validate_routing_params,
    resolve_clearance,
    resolve_track_width,
)
from .grid import RoutingGrid, create_grid_from_model
from .result import RoutingResult
from .router import RoutingCancelled

__all__ = ["RoutingResult", "route_nets", "refine_routing"]


from .route_raw import RawRoutes, route_raw
from .stage_grid import (
    _resolve_grid_layers,
    _disallowed_terminal_layers,
    _width_cells,
    _inner_plane_layers_for_net,
    _plan_plane_stubs,
    _tht_sites_by_net,
)
from .stage_chunks import (
    _terminals_for_net,
    terminals_for_net,
    _group_terminals_by_region,
    _branch_paths,
    _apply_route_to_grid,
    _chunk_terminals,
    _merge_chunk_results,
    _branch_cells,
    _check_chunk_coverage,
    _resume_progress,
    _rip_up_nets_from_model,
    _strip_gnd_blockers_from_model,
    _mark_line_blocked,
    _stamp_fitted_pieces,
)
from .stage_smooth import _smooth_result, _route_escapes_board
from .stage_flight import _route_chunk
from .obstacles import (
    _build_tht_via_mask,
    track_corridor_radius_cells,
    via_halo_radius_cells,
)
from .finish_routes import finish_routes
from .egress import egress_and_rewrite
from .reflow import reflow_and_rewrite
from .refine import refine_routing, _tangle_groups, _refine_order
from .viajog import viajog_and_rewrite


def route_nets(
    model: BoardModel,
    net_names: List[str],
    protected_nets: Set[str],
    cost_grid: Optional[np.ndarray] = None,
    routing_grid: Optional[RoutingGrid] = None,
    obstacle_cache=None,
    params: Optional[RoutingParams] = None,
    original_pcb_tree: Optional = None,
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, pairs_done, pairs_total, expansions) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets/attempts/pairs
) -> Tuple[RoutingResult, np.ndarray, RoutingGrid]:
    """Route a specific list of nets.

    This function supports incremental routing by accepting and returning
    the cost_grid and routing_grid, allowing them to be persisted between calls.

    Args:
        model: BoardModel with footprints, nets, tracks, vias
        net_names: List of net names to route (in priority order)
        protected_nets: Set of net names that are protected from rip-up
        cost_grid: Pre-built occupancy grid (optional, will be built if None)
        routing_grid: Pre-built routing grid (optional, will be built if None)
        obstacle_cache: Optional ``obstacles.ObstacleCache`` for incremental
            mask re-raster (optional, legacy full rebuilds if None)
        params: RoutingParams configuration (optional, uses defaults if None)
        original_pcb_tree: Original PCB S-expression tree for writeback
        extra_power_nets: User-marked power membership (app nets table,
            seeded from power-named KiCad netclasses on load). Marked nets
            route first with wide tracks and join the protected family via
            the caller's protected set.
        progress_cb: Optional per-pair progress hook for job UIs. Called as
            ``progress_cb(net_name, pairs_done, pairs_total, expansions)``.
            Exceptions are swallowed (reporting must never break routing).
        should_cancel: Optional cooperative-cancel predicate. Checked
            between nets, between retry attempts, and inside A* (every 4096
            expansions). Firing sets ``RoutingResult.cancelled`` and stops
            with partial results — already-routed nets are kept.

    Returns:
        Tuple of (RoutingResult, updated_cost_grid, routing_grid)
    """
    raw, cost_grid, routing_grid = route_raw(
        model=model,
        net_names=net_names,
        protected_nets=protected_nets,
        cost_grid=cost_grid,
        routing_grid=routing_grid,
        obstacle_cache=obstacle_cache,
        params=params,
        original_pcb_tree=original_pcb_tree,
        extra_power_nets=extra_power_nets,
        progress_cb=progress_cb,
        should_cancel=should_cancel,
    )
    if params is None:
        params = RoutingParams()
    finished, cost_grid, routing_grid = finish_routes(raw, params)
    finished = _finish_with_stages(
        finished, routing_grid, params,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    return finished, cost_grid, routing_grid


def _finish_with_stages(
    finished: RoutingResult,
    routing_grid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,  # fn() -> bool — cooperative cancel
) -> RoutingResult:
    """Apply shape-finishing stages F (egress), E (reflow), H (viajog).

    The same stage stack for single trials and refine winners: finishing
    is a property of the result, not of the trial that found it. Each
    stage splices improved copper back into the tree and never fails
    the route — any error keeps the incoming copper; a cancel marks the
    result cancelled instead.

    Stage L (lift) runs once in the product flow after polish, where it
    sees polished copper — not here, so trials compare pre-lift copper
    and lift's smoothing survives to the shipped tree.

    With ``params.record_stage_trees`` set, each stage snapshots its
    output tree into ``result.stage_trees`` ("routed", "egressed",
    "reflowed", "viajogged") for before/after review.
    """
    record = bool(getattr(params, "record_stage_trees", False))
    if record and finished.pcb_tree is not None:
        try:
            finished = replace(finished, stage_trees={
                **dict(getattr(finished, "stage_trees", None) or {}),
                "routed": finished.pcb_tree})
        except Exception:
            pass
    if (
        int(getattr(params, "egress_max_exits", 0) or 0) > 0
        and finished.pcb_tree is not None
        and getattr(finished, "net_routes", None)
    ):
        # Stage F (broadside pad-exit egress): straighten pad exits
        # onto the pad long axis and splice improved copper back
        # into the tree.
        try:
            finished = egress_and_rewrite(
                finished, routing_grid, params,
                extra_power_nets=extra_power_nets,
                should_cancel=should_cancel,
            )
            if record and finished.pcb_tree is not None:
                try:
                    finished = replace(finished, stage_trees={
                        **dict(getattr(finished, "stage_trees", None) or {}),
                        "egressed": finished.pcb_tree})
                except Exception:
                    pass
        except RoutingCancelled:
            finished = replace(finished, cancelled=True)
        except Exception:  # noqa: BLE001 — route stands, egress skipped
            pass
    if (
        int(getattr(params, "reflow_max_nets", 0) or 0) > 0
        and finished.pcb_tree is not None
        and getattr(finished, "net_routes", None)
    ):
        # Stage E (shape reflow): re-smooth the worst-shaped nets
        # against the pinned final matrix and splice improved copper
        # back into the tree.
        try:
            finished = reflow_and_rewrite(
                finished, routing_grid, params,
                extra_power_nets=extra_power_nets,
                should_cancel=should_cancel,
            )
            if record and finished.pcb_tree is not None:
                try:
                    finished = replace(finished, stage_trees={
                        **dict(getattr(finished, "stage_trees", None) or {}),
                        "reflowed": finished.pcb_tree})
                except Exception:
                    pass
        except RoutingCancelled:
            finished = replace(finished, cancelled=True)
        except Exception:  # noqa: BLE001 — route stands, reflow skipped
            pass
    if (
        int(getattr(params, "viajog_max_nets", 0) or 0) > 0
        and finished.pcb_tree is not None
        and getattr(finished, "net_routes", None)
    ):
        # Stage H (via-jog elimination): repair hidden kinks
        # across via layer changes and splice improved copper back
        # into the tree.
        try:
            finished = viajog_and_rewrite(
                finished, routing_grid, params,
                extra_power_nets=extra_power_nets,
                should_cancel=should_cancel,
            )
            if record and finished.pcb_tree is not None:
                try:
                    finished = replace(finished, stage_trees={
                        **dict(getattr(finished, "stage_trees", None) or {}),
                        "viajogged": finished.pcb_tree})
                except Exception:
                    pass
        except RoutingCancelled:
            finished = replace(finished, cancelled=True)
        except Exception:  # noqa: BLE001 — route stands, viajog skipped
            pass
    return finished
