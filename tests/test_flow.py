"""Product flow: one route -> polish pipeline for every caller.

Contract: the server route jobs and the headless CLI run the same copper
(``run_product_flow``); polish writeback (``apply_polished``) is shared by
the server, the Polish button, and the harnesses. Gated-off polish leaves
no payload key; refine winners pass the same finishing stack as single
trials.
"""

import pytest


pytestmark = pytest.mark.behavioral
import kicad_autorouter.routing.pipeline as pipeline
from kicad_autorouter.routing.flow import (
    apply_polished,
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
class TestApplyPolished:
    def test_gated_off_leaves_tree_untouched(self):
        result, grid = _routed_easy()
        params = _params()
        # Empty scope.
        wb = apply_polished(result, grid, params, [])
        assert wb.changed == [] and wb.tree is result.pcb_tree
        # Slider opt-out.
        wb = apply_polished(result, grid, params, ["S"], effort=0.0)
        assert wb.changed == [] and wb.tree is result.pcb_tree
        assert wb.report["effort"] == 0.0

    def test_shared_writeback_splices_winners(self):
        result, grid = _routed_easy()
        params = _params()
        wb = apply_polished(result, grid, params, ["S"])
        assert set(wb.changed) <= {"S"}
        assert set(wb.results) == {"S"}
        if wb.changed:
            # Replacement copper returned for rebase callers; tallies and
            # the route map follow the polished copper.
            assert wb.tracks or wb.vias or wb.arcs
            assert wb.result.pcb_tree is wb.tree
            assert set(wb.result.net_routes) == {"S"}
        else:
            assert wb.result is result

    def test_stage_reports_survive_replace(self):
        result, grid = _routed_easy()
        result.reflow_report = {"nets": {}}  # type: ignore[attr-defined]
        wb = apply_polished(result, grid, _params(), ["S"])
        assert getattr(wb.result, "reflow_report", None) == {"nets": {}}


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
