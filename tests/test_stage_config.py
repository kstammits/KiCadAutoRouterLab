"""RoutingParams config grouping: wire contract + grouped stage configs.

The params object holds board-wide geometry flat and per-stage knobs in
grouped configs (`params.search`, `params.smoothing`, leaf types in
`routing/stage_config.py`). The UI posts flat param JSON and the galleries
save it, so the flat `to_dict`/`from_dict` key set is a shipped contract —
splitting the object must not move, rename, or drop a key.
"""

import dataclasses

import pytest

from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.stage_config import SearchCfg, SmoothingCfg

pytestmark = pytest.mark.unit

# Flat wire keys the UI posts and the gallery JSON stores (captured at the
# pre-grouping commit; the list is the contract, not an implementation detail).
WIRE_KEYS = {
    "allowed_layers", "arc_fillets", "arc_keep_min_radius_mm", "arc_max_radius_mm",
    "arc_min_leg_mm", "arc_min_radius_mm", "arc_sample_mm", "clearance_mm", "congestion_weight", "corridor",
    "debug", "egress_dist_mm", "egress_max_exits", "egress_wire_tolerance",
    "fanout_margin_mm", "fanout_plane_vias_max", "fanout_planes", "grid_resolution_mm",
    "heuristic_weight", "lift_dist_mm", "lift_include_ground", "lift_max_joints",
    "lift_wire_tolerance", "margin_mm", "max_attempts_per_net", "max_expansions",
    "max_expansions_per_net", "max_terminals_per_net", "merge_straightaways", "net_widths",
    "pad_entry_relax", "piecemeal_chunk_terminals", "polish_wire_tolerance",
    "pour_severance_weight", "power_width_mm",
    "refill_zones",
    "refine_seed", "refine_seeds", "reflow_max_nets", "reflow_mean_eps",
    "reflow_mean_hold", "reflow_wire_tolerance", "relief_expansions_per_net",
    "retry_stages", "route_order",
    "run_drc", "shove_passes", "shove_pressure_mm", "shove_relief", "smooth_effort",
    "stitch_bridge_max_mm", "stitch_bridge_width_mm", "stitch_bridges_max",
    "stitch_gnd_vias", "stitch_min_island_mm2", "stitch_vias_max",
    "strip_gnd_blockers", "track_width_mm", "trim_redundant_loops",
    "via_clearance_extra_mm", "via_cost_mm", "via_drill_mm", "via_size_mm",
    "viajog_max_nets", "viajog_min_deg", "viajog_window_mm", "viajog_wire_tolerance",
    "window_growth", "window_margin_cells", "window_retries",
}


def test_params_wire_keys_round_trip():
    payload = RoutingParams().to_dict()
    assert set(payload) == WIRE_KEYS, "routing param wire keys changed"
    assert RoutingParams.from_dict(payload).to_dict() == payload


def test_params_partial_post_round_trip():
    """`from_dict` drops unknown keys and accepts a partial post (UI contract)."""
    params = RoutingParams.from_dict({"clearance_mm": 0.3, "window_margin_cells": 64,
                                      "arc_max_radius_mm": 25.4, "not_a_param": 1})
    assert params.clearance_mm == 0.3
    assert params.window_margin_cells == 64 and params.search.window_margin_cells == 64
    assert params.arc_max_radius_mm == 25.4 and params.smoothing.arc_max_radius_mm == 25.4
    assert not hasattr(params, "not_a_param")


@pytest.mark.parametrize("key,value", [
    ("window_growth", 3.0), ("heuristic_weight", 1.5), ("smooth_effort", 3.0),
    ("arc_fillets", False), ("pad_entry_relax", False), ("max_expansions", 5_000),
])
def test_params_flat_keys_write_through_to_grouped_config(key, value):
    params = RoutingParams()
    setattr(params, key, value)
    grouped = params.search if key in {f.name for f in dataclasses.fields(SearchCfg)} else params.smoothing
    assert getattr(grouped, key) == value
    assert params.to_dict()[key] == value


@pytest.mark.structural
def test_grouped_configs_own_their_keys():
    search_keys = {f.name for f in dataclasses.fields(SearchCfg)}
    smoothing_keys = {f.name for f in dataclasses.fields(SmoothingCfg)}
    assert search_keys == {"heuristic_weight", "max_expansions", "max_expansions_per_net",
                           "max_attempts_per_net", "relief_expansions_per_net",
                           "window_margin_cells", "window_growth",
                           "window_retries"}
    assert smoothing_keys == {"arc_fillets", "arc_max_radius_mm", "arc_min_leg_mm",
                              "arc_min_radius_mm", "arc_sample_mm", "arc_keep_min_radius_mm",
                              "pad_entry_relax", "smooth_effort"}
    params = RoutingParams()
    assert isinstance(params.search, SearchCfg) and isinstance(params.smoothing, SmoothingCfg)
    params_keys = {f.name for f in dataclasses.fields(RoutingParams)}
    assert not params_keys & (search_keys | smoothing_keys), "grouped keys stayed flat"
    # Stage configs import nothing from routing: params may own them (ADR 0019).
    stage_src = (__import__("pathlib").Path(__file__).parent.parent
                 / "src" / "kicad_autorouter" / "routing" / "stage_config.py").read_text()
    assert "from ." not in stage_src and "import kicad_autorouter" not in stage_src


@pytest.mark.structural
def test_record_stage_trees_is_accepted_not_emitted():
    """Pre-existing wire asymmetry, pinned so a split can't change it silently.

    The UI can post `record_stage_trees`, and `from_dict` honours it, but
    `to_dict` does not emit it — a saved gallery payload drops the flag.
    """
    params = RoutingParams.from_dict({"record_stage_trees": True})
    assert params.record_stage_trees is True
    assert "record_stage_trees" not in params.to_dict()


@pytest.mark.structural
def test_params_rejects_unknown_key():
    with pytest.raises(TypeError):
        RoutingParams(not_a_param=1)
    # Corrupt client input is still rejected by the same validators.
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"smooth_effort": 9})
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"window_growth": 0})
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"window_retries": -1})
