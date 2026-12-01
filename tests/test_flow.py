"""Product flow: one route -> polish pipeline for every caller.

Contract: the server route jobs and the headless CLI run the same copper
(``run_product_flow``); standalone re-polishing goes through
:func:`polish_board` (UI Polish button, harnesses) — never a shaping
stage directly. Gated-off polish leaves no payload key; refine winners
pass the same finishing stack as single trials.
"""

import pytest


pytestmark = pytest.mark.behavioral
import kicad_autorouter.routing.pipeline as pipeline
from kicad_autorouter.routing.flow import (
    polish_board,
    run_product_flow,
)
from kicad_autorouter.routing.pipeline import RoutingResult

from ._shove_boards import (
    easy_board as _easy_board,
    shove_params as _params,
)


def _routed_easy(**kw):
    from kicad_autorouter.routing.pipeline import route_nets
    model, tree = _easy_board()
    result, _, grid = route_nets(
        model, ["S"], set(), params=_params(**kw),
        original_pcb_tree=tree)
    assert result.nets_routed == 1, result.failed_reasons
    return result, grid


@pytest.mark.unit
class TestPolishBoard:
    def _polishable(self):
        model, tree = _easy_board()
        result, _, grid, _ = run_product_flow(
            model, tree, ["S"], set(), _params())
        assert result.nets_routed == 1
        return result

    def test_gated_off_leaves_tree_untouched(self):
        result = self._polishable()
        out, info = polish_board(
            result.pcb_tree, dict(result.net_routes),
            dict(result.width_map), _params(), [])
        assert info["polish_changed"] == []
        # Empty scope.
        out, info = polish_board(
            result.pcb_tree, dict(result.net_routes),
            dict(result.width_map), _params(), ["S"], effort=0.0)
        assert info["polish_changed"] == []
        assert info["polish_report"]["effort"] == 0.0

    def test_shared_writeback_splices_winners(self):
        result = self._polishable()
        out, info = polish_board(
            result.pcb_tree, dict(result.net_routes),
            dict(result.width_map), _params(), ["S"])
        assert set(info["polish_changed"]) <= {"S"}
        wb = info["polish_writeback"]
        assert set(wb.results) == {"S"}
        if info["polish_changed"]:
            # Replacement copper returned for rebase callers; the audit
            # rides along on standalone polish too.
            assert wb.tracks or wb.vias or wb.arcs
            assert out.pcb_tree is wb.tree
            assert set(out.net_routes) == {"S"}
            assert "connectivity_splits" in info
            assert "copper_shorts" in info
        else:
            assert out.pcb_tree is not None

    def test_stage_reports_survive_replace(self):
        # Stage reports set upstream (reflow) survive the polish
        # writeback's replace inside the full product flow.
        model, tree = _easy_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params())
        assert getattr(result, "reflow_report", None) is not None
        assert info["polish_report"] is not None


@pytest.mark.unit
class TestRunProductFlow:
    def test_direct_path_routes_and_polishes(self):
        model, tree = _easy_board()
        result, cost_grid, routing_grid, info = run_product_flow(
            model, tree, ["S"], set(), _params())
        assert result.nets_routed == 1
        assert result.pcb_tree is not None
        assert cost_grid is not None and routing_grid is not None
        assert info["refine_adopted"] is False
        # Auto-polish ran (or cleanly skipped): never a bare-missing key.
        assert "polish_report" in info and "polish_changed" in info

    def test_polish_opt_out_leaves_no_report(self):
        model, tree = _easy_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params(), polish=False)
        assert result.nets_routed == 1
        assert info["polish_report"] is None
        assert info["polish_changed"] == []

    def test_refine_winner_passes_finishing_stages(self, monkeypatch):
        """Adopted refine winners get reflow/viajog/lift, like trials."""
        from kicad_autorouter.routing.pipeline import refine_routing
        calls = []
        real_finish = pipeline._finish_with_stages

        def _spy(finished, routing_grid, params, **kw):
            calls.append(True)
            return real_finish(finished, routing_grid, params, **kw)

        monkeypatch.setattr(pipeline, "_finish_with_stages", _spy)
        model, tree = _easy_board()
        result, _, _ = refine_routing(
            model, ["S"], set(),
            params=_params(refine_seeds=2, refine_seed=0),
            original_pcb_tree=tree)
        assert result.nets_routed == 1
        assert len(calls) == 1  # winner staged exactly once


@pytest.mark.unit
def test_record_stage_trees_snapshots_routed_and_final():
    model, tree = _easy_board()
    params = _params(record_stage_trees=True)
    result, _, _, info = run_product_flow(
        model, tree, ["S"], set(), params)
    assert result.nets_routed == 1
    snaps = info.get("stage_trees", {})
    assert "routed" in snaps and "polished" in snaps
    assert snaps["polished"] is result.pcb_tree
    # Off by default: no snapshots key at all.
    _, _, _, info2 = run_product_flow(
        model, tree, ["S"], set(), _params())
    assert "stage_trees" not in info2
