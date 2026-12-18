"""Routing result carrier (leaf module, no internal imports).

Split from pipeline.py so stage B/C modules can import the result type
without creating a pipeline <-> finish_routes/refine import cycle.
pipeline.py re-exports this name for backward compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class RoutingResult:
    """Complete routing result."""
    tracks_added: int
    vias_added: int
    nets_routed: int
    nets_failed: int
    drc_clean: bool
    drc_violations: int
    drc_result: Optional[object] = None  # Modified PCB tree after routing
    pcb_tree: Optional = None  # Modified PCB tree after routing
    stitch_vias_added: int = 0
    stitch_tracks_added: int = 0
    gnd_islands_before: int = 0
    gnd_islands_after: int = 0
    gnd_stripped: int = 0  # GND vias+tracks evicted as blockers (rebuilt by stitcher)
    cancelled: bool = False  # True when should_cancel fired mid-run
    expansions: int = 0  # Total A* node expansions across all pair-searches
    timings: Dict[str, float] = field(default_factory=dict)  # Stage seconds + grid cells
    refill_zones_done: bool = False  # True if copper pour refill was executed
    fanout_vias_added: int = 0  # Plane-tap stubs (four-layer strategy; additive, never folded into vias_added inputs)
    fanout_tracks_added: int = 0  # Stub tracks accompanying plane-tap vias
    failed_reasons: Dict[str, str] = field(default_factory=dict)  # net -> explicit failure reason
    failed_diagnostics: Dict[str, dict] = field(default_factory=dict)  # net -> chunk failure record (pins, seed, windows tried, retry hints)
    refused: Dict[str, str] = field(default_factory=dict)  # net -> reason refine skipped re-routing it (protected / over max_terminals_per_net); adoption carries trial-0 copper for these
    partial_tracks: Tuple = ()  # Display-only copper from failed nets' routed chunks (never written back)
    partial_vias: Tuple = ()  # Display-only vias from failed nets' routed chunks (never written back)
    partial_arcs: Tuple = ()  # Display-only arcs ditto (overlay ignores them for now)
    arcs_added: int = 0  # KiCad (arc) bends emitted by the biarc post-pass
    total_wire_mm: float = 0.0  # Raw route wire: tracks + arc chord-sums
    # (stitch bridges excluded so candidates compare on routing alone)
    candidates: Tuple[dict, ...] = ()  # refine_routing order trials
    winner_seed: int = 0  # Shuffle seed of the winning refine candidate
    # (-1 = kept pre-refine copper without re-routing)
    net_routes: Dict[str, object] = field(default_factory=dict)  # net -> NetRouteResult (server-side only: feeds Polish; never serialized)
    width_map: Dict[str, float] = field(default_factory=dict)  # net -> emitted track width (route-time resolution; feeds Polish)
    net_stats: Dict[str, dict] = field(default_factory=dict)  # net -> per-net cost attribution {ok, expansions, wall_s, timings} (route_raw; benchmarks)
    stage_trees: Dict[str, object] = field(default_factory=dict)  # opt-in intermediate copper (stage name -> pcb tree); see record_stage_trees
    egress_report: Dict[str, object] = field(default_factory=dict)  # Stage F pad-exit report (survives replace; read by flow info)
