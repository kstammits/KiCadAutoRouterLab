import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MINIMAL_PCB = FIXTURES / "minimal.kicad_pcb"
DCCF_PCB = FIXTURES / "DCCF.sved.kicad_pcb"


@pytest.fixture(scope="module")
def minimal_model():
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file
    return board_model(parse_file(MINIMAL_PCB))


@pytest.fixture(scope="module")
def dccf_model():
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file
    return board_model(parse_file(DCCF_PCB))


@pytest.fixture
def grid(minimal_model):
    from kicad_autorouter.routing.grid import create_grid_from_model
    return create_grid_from_model(minimal_model, resolution_mm=0.1, margin_mm=2.0)


@pytest.fixture
def cost_grid(grid, minimal_model):
    from kicad_autorouter.routing.obstacles import build_occupancy_grid
    return build_occupancy_grid(minimal_model, grid, default_clearance_mm=0.2)


# ---------------------------------------------------------------------------
# Test categorization: orthogonal marker axes.
#
# Tier (file-level, via module `pytestmark` in each test module):
#   behavioral  product contracts, run in the default loop
#   structural  implementation-detail pins, opt-in via `-m structural`
# Fixture (test-level, applied by the hook below):
#   tube111     parses tests/fixtures/tube111.kicad_pcb (1.4MB panels)
#   needs_cli   requires the kicad-cli binary (skips when absent)
# Cost/topic (inline decorators): slow, dccf, minimal, physics, server, ...
#
# tube111/needs_cli are applied here instead of inline because they cut
# across individual tests inside otherwise behavioral/structural files;
# file-level marks would over-exclude the neighboring tests.
# ---------------------------------------------------------------------------

#: Tests that load tube111 without "tube111" in the node id and without a
#: tube111 fixture (direct parse_file/_load/_route-helper calls).
_TUBE111_NODE_PREFIXES = (
    "tests/test_analytical_contact.py::test_classify_shape_on_real_footprints",
    "tests/test_congestion.py::test_empty_future_is_zeros",
    "tests/test_congestion.py::test_only_future_nets_stamped_own_excluded",
    "tests/test_congestion.py::test_routed_nets_not_stamped",
    "tests/test_congestion.py::test_explicit_default_matches_default",
    "tests/test_label_placement.py::test_parse_prefers_silk_property_over_fab_mirror",
    "tests/test_label_placement.py::test_nudge_shifts_property_reference_with_label",
    "tests/test_nets_table.py::test_lengths_cost_invariant_and_failed_roundtrip",
    "tests/test_nets_table.py::test_multi_region_bridge_flags",
    "tests/test_routing_mask_cache.py::test_cache_rip_and_add_update_matches_fresh",
    "tests/test_routing_mask_cache.py::test_cache_via_ok_matches_full",
    "tests/test_routing_mask_cache.py::test_cache_end_to_end_routing_parity",
    "tests/test_server.py::test_accept_report_counts_ripped_arcs",
    "tests/test_svg_render.py::test_mirrored_labels_render_upright",
    "tests/test_swoop.py::test_benchmark_shape_scores_filters_to_routed_nets",
    "tests/test_swoop_reflow.py::test_off_parity_proves_hook_is_gated",
    "tests/test_swoop_reflow.py::test_on_mode_never_regresses_routability",
    "tests/test_swoop_reflow.py::test_smoothing_disabled_skips_without_touching_results",
)

_TUBE111_FIXTURES = ("tube111_model", "_tube111_model", "tube111_tree")

#: Tests that shell out to kicad-cli (all skip cleanly when it is absent).
_NEEDS_CLI_NODE_PREFIXES = (
    "tests/test_collapse.py::test_collapsed_grafted_board_loads_in_kicad",
    "tests/test_drc_routing.py::test_magnet_placement_then_route_drc_clean",
    "tests/test_io.py::test_roundtripped_pair_passes_drc_and_erc",
    "tests/test_io.py::test_valid_pcb_passes_drc",
    "tests/test_io.py::test_valid_sch_passes_erc",
)


def _param_uses_tube111(item):
    callspec = getattr(item, "callspec", None)
    params = getattr(callspec, "params", None) or {}
    return any("tube111" in str(v).lower() for v in params.values())


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    """Attach tube111/needs_cli marks before `-m` filtering runs.

    Prefix lists are rename-fragile, so the hook also sniffs the test
    source for direct tube111/kicad-cli references: a rename no longer
    silently re-enters the fast loop. Prefer explicit inline marks for
    new tests; this hook is the safety net.
    """
    import inspect
    for item in items:
        nodeid = item.nodeid
        lowered = nodeid.lower()
        fixturenames = getattr(item, "fixturenames", ())
        src_hit = ""
        try:
            src_hit = inspect.getsource(item.function).lower()
        except Exception:
            pass
        if (
            "tube111" in lowered
            or any(f in fixturenames for f in _TUBE111_FIXTURES)
            or _param_uses_tube111(item)
            or any(nodeid.startswith(p) for p in _TUBE111_NODE_PREFIXES)
            or ("tube111" in src_hit and "parse_file" in src_hit)
            or "tube111.kicad_pcb" in src_hit
        ):
            item.add_marker(pytest.mark.tube111)
        if (
            any(nodeid.startswith(p) for p in _NEEDS_CLI_NODE_PREFIXES)
            or "kicad-cli" in src_hit
            or "kicad_cli" in src_hit
        ):
            item.add_marker(pytest.mark.needs_cli)


@pytest.fixture
def routing_setup(minimal_model):
    """Create grid, cost_grid, and router for testing."""
    from kicad_autorouter.routing.grid import create_grid_from_model
    from kicad_autorouter.routing.obstacles import build_occupancy_grid
    from kicad_autorouter.routing.router import CostMap, SingleNetRouter
    grid = create_grid_from_model(minimal_model, resolution_mm=0.1, margin_mm=2.0)
    cost_grid = build_occupancy_grid(minimal_model, grid, default_clearance_mm=0.2)
    cost_map = CostMap()
    router = SingleNetRouter(grid, cost_grid, cost_map)
    return grid, cost_grid, router
