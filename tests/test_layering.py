"""Layering pins: shared types live in leaf modules.

Guards the small-hygiene cleanup (ADRs 0001/0019): routing stages must not
import the pipeline entry point at top level, pad copper must come from
board_model, overlap depth from contact, and svg_render must not pull the
heavy placement/drc packages at import time.
"""

import pytest

pytestmark = [pytest.mark.structural, pytest.mark.unit]


def test_result_leaf_identity():
    from kicad_autorouter.routing import pipeline
    from kicad_autorouter.routing.result import RoutingResult

    assert pipeline.RoutingResult is RoutingResult


def test_refine_and_finish_import_leaf_types():
    from pathlib import Path

    import kicad_autorouter.routing.finish_routes as fr
    import kicad_autorouter.routing.refine as rf
    from kicad_autorouter.routing.result import RoutingResult
    from kicad_autorouter.routing.route_raw import RawRoutes

    assert fr.RoutingResult is RoutingResult
    assert rf.RoutingResult is RoutingResult
    assert rf.RawRoutes is RawRoutes
    # No top-level pipeline import (call-time imports for monkeypatching
    # are fine); pipeline -> stages stays one-way.
    for name in ("refine.py", "finish_routes.py"):
        src = (Path(__file__).parent.parent / "src" / "kicad_autorouter" / "routing" / name).read_text()
        top_level_pipeline_imports = [
            line
            for line in src.splitlines()
            if line.startswith("from .pipeline import")
            or line.startswith("from kicad_autorouter.routing.pipeline import")
            or line.startswith("import kicad_autorouter.routing.pipeline")
            or line == "from . import pipeline"
        ]
        assert top_level_pipeline_imports == [], (name, top_level_pipeline_imports)


def test_biarc_uses_smooth_core():
    import kicad_autorouter.routing.biarc as biarc
    import kicad_autorouter.routing.smooth_core as core

    assert biarc._blocked_footprint_hit is core._blocked_footprint_hit
    assert biarc._footprint_clear is core._footprint_clear
    assert biarc._line_walkable is core._line_walkable


def test_pad_copper_lives_in_board_model():
    from kicad_autorouter.board_model import copper as cu
    from kicad_autorouter.placement import contact

    assert contact.pad_copper_polygon is cu.pad_copper_polygon
    assert contact.pad_present_on_layer is cu.pad_present_on_layer


def test_overlap_depth_lives_in_contact():
    from kicad_autorouter.placement import contact
    from kicad_autorouter.placement import force

    assert force._overlap_depth_mm is contact._overlap_depth_mm


def test_svg_render_leaf_deps():
    import kicad_autorouter.svg_render as svg
    from kicad_autorouter.validate import DEFAULT_IGNORED_TYPES

    assert svg.DEFAULT_IGNORED_TYPES is DEFAULT_IGNORED_TYPES
