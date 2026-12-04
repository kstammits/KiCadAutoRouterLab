"""Detector/gate internals: overlap reporting, joint splitting, edge cover.

Structural coverage for the helpers the behavioral copper tests rely
on: these assert helper return values (not shipped copper), so they
live apart from the behavioral tier per the test bar.
"""

import pytest

from tests.test_routing_groom import _BoardGrid


pytestmark = [pytest.mark.structural, pytest.mark.unit]


def test_split_inserts_shared_joint_for_overlap():
    # Overlapping branches need the shared joint the deleter removes
    # through: exact anti-parallel overlap must split both branches
    # at the shared cell (one joint owned by both sides).
    from kicad_autorouter.routing.groom import _split_at_crossings
    grid = _BoardGrid()
    branches = [[(605, 383, 1), (605, 385, 1)],
                [(605, 386, 1), (605, 382, 1)]]
    new_branches, inserted = _split_at_crossings(
        branches, [(), ()], grid, overlap_cells=2.5)
    assert inserted != set()
    flat = [tuple(v) for b in new_branches for v in b]
    assert len(flat) > 4
    for cell in inserted:
        assert sum(1 for b in new_branches if tuple(cell) in
                   [tuple(v) for v in b]) == 2


def test_emitted_crossings_reports_overlap():
    # Collinear copper sharing a run is not a Point crossing, so the
    # detector reports it as overlap ("o"): exact centerline overlap,
    # and near-parallel touch once the track width is known.
    from kicad_autorouter.routing.verify import emitted_crossings
    branches = [[(605, 383, 1), (605, 385, 1)],
                [(605, 386, 1), (605, 382, 1)]]
    found = emitted_crossings(branches, ())
    assert [f for f in found if f[5] == "o"] != []
    # Near-parallel copper sharing copper along a run (centerlines a
    # fraction of a track width apart) reports too once the width is
    # known — without it, offset doublebacks stay invisible.
    branches = [[(605, 385, 1), (604, 386, 1)],
                [(604, 387, 1), (605, 386, 1)]]
    assert [f for f in emitted_crossings(branches, ())
            if f[5] == "o"] == []
    assert [f for f in emitted_crossings(branches, (), overlap_cells=5.0)
            if f[5] == "o"] != []


def test_emit_inside_board_checks_copper_not_centerline():
    # Centerline-vs-copper gate: a centerline-only cover test passes
    # copper hanging over the outline. Buffered by half width it fails;
    # the legacy default (0, 0) preserves the old verdict.
    from kicad_autorouter.routing.verify import _emit_inside_board
    from types import SimpleNamespace
    west = SimpleNamespace(
        polygon=(SimpleNamespace(x_mm=0, y_mm=0),
                 SimpleNamespace(x_mm=10, y_mm=0),
                 SimpleNamespace(x_mm=10, y_mm=10),
                 SimpleNamespace(x_mm=0, y_mm=10),
                 SimpleNamespace(x_mm=0, y_mm=0)))
    model = SimpleNamespace(board_regions=(west,))
    grid = SimpleNamespace(origin_mm=(0.0, 0.0), resolution_mm=0.1)
    branches = [[(99, 50, 0), (99, 60, 0)]]
    assert _emit_inside_board(branches, (), grid, model) is True
    assert _emit_inside_board(branches, (), grid, model, 0.25) is False
    assert _emit_inside_board(branches, (), grid, model, 0.0, 0.0) is True
