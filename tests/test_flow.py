"""Product flow: one route -> polish pipeline for every caller.

Contract: the server route jobs and the headless CLI run the same copper
(``run_product_flow``); standalone re-polishing goes through
:func:`polish_board` (UI Polish button, harnesses) — never a shaping
stage directly. Gated-off polish leaves no payload key; refine winners
pass the same finishing stack as single trials, and the refine job
runs the full tail, so Refine ships shaped copper like Route does.
"""

import pytest


pytestmark = pytest.mark.behavioral
from dataclasses import replace

import kicad_autorouter.routing.pipeline as pipeline
from kicad_autorouter.board_model import Point, Track, board_model
from kicad_autorouter.io import rip_up_nets
from kicad_autorouter.routing.flow import (
    apply_routes_to_tree,
    polish_board,
    run_product_flow,
    shove_relax_board,
    trim_redundant_signal_loops,
)
from kicad_autorouter.routing.pipeline import RoutingResult
from kicad_autorouter.routing.shove_measure import measure_spark
from kicad_autorouter.routing.verify import net_copper_islands, net_shorts

from ._shove_boards import (
    corner_board as _corner_board,
    easy_board as _easy_board,
    shove_params as _params,
    tree_for as _tree_for,
    wall_board as _wall_board,
)
from .helpers import make_board, make_fp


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

    def test_joint_hygiene_report_always_present(self):
        # ADR-0043: standalone polish gets the pipeline's terminal joint
        # pass over its scope; the report key ships on every scope,
        # empty included, and the writeback stays spliced to the result.
        result = self._polishable()
        out, info = polish_board(
            result.pcb_tree, dict(result.net_routes),
            dict(result.width_map), _params(), [])
        assert isinstance(info["polish_joint_report"], dict)
        out, info = polish_board(
            result.pcb_tree, dict(result.net_routes),
            dict(result.width_map), _params(), ["S"])
        jr = info["polish_joint_report"]
        assert {"arc_cuts", "tip_snaps"} <= set(jr)
        assert out.pcb_tree is info["polish_writeback"].tree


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

    def test_info_carries_stage_times(self):
        model, tree = _easy_board()
        _, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params())
        st = info.get("stage_times")
        assert isinstance(st, dict)
        # Unconditional marks: every phase boundary records even when
        # its stage is gated off (gated stages sit at ~0.0).
        assert {"route", "polish", "lift", "groom_tail", "trim",
                "stub_prune", "tht_attach", "graze", "straight_merge",
                "joint_hygiene", "clearance_refit", "refill_drc",
                "signoff"} <= set(st)
        assert all(isinstance(v, (int, float)) and v >= 0.0
                   for v in st.values())
        # The total anchors the flow entry (marks reset their own
        # running clock only), so it must be positive and cover the
        # summed stage spans.
        assert info["stage_total_s"] > 0.0
        assert info["stage_total_s"] >= sum(st.values()) - 0.02

    def test_polish_opt_out_leaves_no_report(self):
        model, tree = _easy_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params(), polish=False)
        assert result.nets_routed == 1
        assert info["polish_report"] is None
        assert info["polish_changed"] == []

    def test_refine_winner_passes_finishing_stages(self, monkeypatch):
        """Adopted refine winners get reflow/viajog, like trials.

        Lift moved out of the finishing stack: it runs once downstream
        in the product flow, after polish, so trials compare pre-lift
        copper and lift's smoothing survives to the shipped tree.
        """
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


def _net_segs(model, net):
    """Sorted ((start, end), ...) float pairs of one net's tracks."""
    return sorted(
        ((t.start.x_mm, t.start.y_mm), (t.end.x_mm, t.end.y_mm))
        for t in model.tracks if str(t.net_name) == net)


def test_refine_job_ships_shaped_copper():
    """The Refine action ships shaped copper, never the raw winner.

    The refine job replaces only the routing phase of the product
    flow: the winner passes the same shaping tail (polish and every
    stage downstream) as a normal route, and the writeback union
    carries it through the server rebase. The direct ``refine_routing``
    winner is visibly less shaped (unmerged corner path), so the
    difference between the two proves the tail ran — the GUI sees
    fully shaped copper after Refine, exactly like after Route.
    """
    from kicad_autorouter.routing.pipeline import refine_routing

    model, tree = _corner_board()
    params = _params(refine_seeds=2)
    result, _, _, info = run_product_flow(
        model, tree, ["S"], set(), params, refine=True)
    assert result.nets_routed == 1
    assert result.winner_seed != -1
    assert info["refine_adopted"] is True

    # The tail ran: polish adopted, and a writeback exists to rebase.
    assert info["polish_changed"]
    wb = info["polish_writeback"]
    assert wb is not None

    # The rebase ships clean copper.
    rebased = apply_routes_to_tree(
        rip_up_nets(result.pcb_tree, set(wb.changed), set()),
        wb.tracks, wb.vias, wb.arcs)
    shipped = board_model(rebased)
    assert measure_spark(shipped, "S",
                         clearance_mm=0.21)["n_pressured"] == 0
    assert net_shorts(shipped, "S") == []
    assert len(net_copper_islands(shipped, "S")) == 1

    # And it is not the raw winner's copper: the tail shaped it.
    raw, _, _ = refine_routing(
        model, ["S"], set(), params=params, original_pcb_tree=tree)
    assert (_net_segs(shipped, "S")
            != _net_segs(board_model(raw.pcb_tree), "S"))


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


class TestReliefShove:
    """Stage R: spark-relief shove folded into the product flow.

    Asserts shipped outcomes only: the tree that goes out (and, because
    the GUI server rebases onto ``polish_writeback`` rather than
    ``result.pcb_tree`` directly, the tree that survives a rebase) must
    be the relieved copper, with audits still clean. Default-on relief
    must never disturb a board that has no squeeze to fix.
    """

    def _spark(self, tree, net, rule):
        return measure_spark(board_model(tree), net, clearance_mm=rule)

    def test_off_leaves_no_relief_record(self):
        model, tree = _wall_board()
        _, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params(shove_relief=False))
        assert "shove_report" not in info
        assert "shove_changed" not in info

    def test_on_is_inert_when_board_is_roomy(self):
        # Default pressure rule (0.5) clears these synthetic boards: relief
        # runs, finds nothing pressured, and ships the copper untouched
        # (so a clean seed costs nothing and changes nothing).
        for name, mk in (("easy", _easy_board), ("wall", _wall_board)):
            model, tree = mk()
            _, _, _, info = run_product_flow(
                model, tree, ["S"], set(), _params())
            assert info.get("shove_changed") == [], name
            assert info["shove_report"]["adopted"] == 0, name

    def test_on_relieves_a_squeeze_and_ships_the_room(self):
        rule = 3.5
        base = _params(shove_relief=False)
        model, tree = _wall_board()
        off_result, _, _, _ = run_product_flow(
            model, tree, ["S"], set(), base)
        off_spark = self._spark(off_result.pcb_tree, "S", rule)
        assert off_spark["n_pressured"] > 0, "fixture must start squeezed"

        model, tree = _wall_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(),
            _params(shove_relief=True, shove_pressure_mm=rule))
        assert info.get("shove_changed") == ["S"]
        on_spark = self._spark(result.pcb_tree, "S", rule)
        assert on_spark["n_pressured"] == 0
        assert on_spark["min_margin_mm"] >= rule

    def test_relief_survives_the_server_rebase(self):
        # The route job splices ``polish_writeback`` copper onto the
        # current tree under lock instead of trusting ``result.pcb_tree``.
        # Relief is tree-level (never in net_routes), so a writeback
        # re-derived from stale routes would revert it; the fold must
        # carry the relieved tracks so the rebase ships the room.
        rule = 3.5
        model, tree = _wall_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(),
            _params(shove_relief=True, shove_pressure_mm=rule))
        wb = info["polish_writeback"]
        assert "S" in wb.changed
        rebased = apply_routes_to_tree(
            rip_up_nets(result.pcb_tree, set(wb.changed), set()),
            wb.tracks, wb.vias, wb.arcs)
        spark = self._spark(rebased, "S", rule)
        assert spark["n_pressured"] == 0
        assert spark["min_margin_mm"] >= rule

    def test_relief_keeps_audits_clean(self):
        rule = 3.5
        model, tree = _wall_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(),
            _params(shove_relief=True, shove_pressure_mm=rule))
        model_final = board_model(result.pcb_tree)
        assert net_shorts(model_final, "S") == []
        assert info.get("copper_shorts", {}).get("S") is None
        assert info.get("connectivity_splits", {}).get("S") is None
        assert len(net_copper_islands(model_final, "S")) == 1

    def test_loop_trim_never_splits_a_net(self):
        # The tree-level loop trim is island-count gated: whatever it
        # removes, every signal net keeps its exact island count and
        # stays short-free. (wall_board has no arc-through-pad loop, so
        # it should be a clean no-op; the guarantee is the invariant.)
        from kicad_autorouter.routing.params import RoutingParams
        model, tree = _wall_board()
        result, _, _, info = run_product_flow(
            model, tree, ["S"], set(), _params(shove_relief=True))
        m0 = board_model(result.pcb_tree)
        before = {n: len(net_copper_islands(m0, n))
                  for n in {t.net_name for t in m0.tracks if t.net_name}}
        tree2, changed, saved = trim_redundant_signal_loops(
            result.pcb_tree, RoutingParams(), m0, list(before))
        m1 = board_model(tree2)
        for n, k in before.items():
            assert len(net_copper_islands(m1, n)) == k, n
            assert not net_shorts(m1, n), n

    def test_trim_flag_defaults_on_and_roundtrips(self):
        from kicad_autorouter.routing.params import RoutingParams
        assert RoutingParams().trim_redundant_loops is True
        d = RoutingParams().to_dict()
        assert d["trim_redundant_loops"] is True
        assert RoutingParams.from_dict(
            {"trim_redundant_loops": False}).trim_redundant_loops is False
        with pytest.raises(ValueError):
            RoutingParams.from_dict({"trim_redundant_loops": "yes"})

    def test_loop_trim_drops_only_redundant_chords(self):
        # Three signal pads in a line: an arc A->M (covers A and M), a
        # needed leg M->B, and a redundant chord A->M duplicating the arc.
        # The trim drops exactly the chord, keeps the leg that reaches B,
        # and never changes the island count. No routing — deterministic.
        from dataclasses import replace
        from kicad_autorouter.board_model import NetConnection
        from kicad_autorouter.routing.flow import apply_routes_to_tree
        from kicad_autorouter.routing.output import Arc, Track
        from kicad_autorouter.routing.params import RoutingParams
        from tests._shove_boards import tree_for
        from tests.helpers import make_fp
        from tests.test_pour import _board
        net = "SIG"
        fa = make_fp("A", "ua", 3.0, 6.0, (net,), hw=0.25, hh=0.25)
        fm = make_fp("M", "um", 10.0, 6.0, (net,), hw=0.25, hh=0.25)
        fb = make_fp("B", "ub", 17.0, 6.0, (net,), hw=0.25, hh=0.25)
        model = replace(
            _board(fps=[fa, fm, fb], edge=25.0),
            nets={net: (NetConnection("A", "1"), NetConnection("M", "1"),
                        NetConnection("B", "1"))})
        tree = tree_for(model, [(f, "Test:R_0805") for f in (fa, fm, fb)])
        arc = Arc((3.0, 6.0), (6.5, 9.0), (10.0, 6.0), 0.25, "F.Cu", net)
        leg = Track((10.0, 6.0), (17.0, 6.0), 0.25, "F.Cu", net)
        chord = Track((3.0, 6.0), (10.0, 6.0), 0.25, "F.Cu", net)
        tree = apply_routes_to_tree(tree, [leg, chord], [], [arc])
        model = board_model(tree)
        assert len(net_copper_islands(model, net)) == 1  # baseline
        out, changed, saved = trim_redundant_signal_loops(
            tree, RoutingParams(), model, [net])
        m2 = board_model(out)
        assert changed == [net] and saved == pytest.approx(7.0, abs=0.2)
        assert len(net_copper_islands(m2, net)) == 1     # never splits
        # The chord is gone; the leg reaching B and the arc remain.
        kept = [t for t in m2.tracks if t.net_name == net]
        assert all(not (abs(t.start.x_mm - 3.0) < 1e-6
                        and abs(t.end.x_mm - 10.0) < 1e-6)
                   for t in kept), "redundant chord survived"
        assert len([a for a in m2.arcs if a.net_name == net]) == 1

    def test_loop_trim_skips_ground(self):
        # Identical arc+chord geometry on GND is intentional redundancy
        # (pour/stitch loops) and must be left untouched.
        from dataclasses import replace
        from kicad_autorouter.board_model import NetConnection
        from kicad_autorouter.routing.flow import apply_routes_to_tree
        from kicad_autorouter.routing.output import Arc, Track
        from kicad_autorouter.routing.params import RoutingParams
        from tests._shove_boards import tree_for
        from tests.helpers import make_fp
        from tests.test_pour import _board
        net = "GND"
        fa = make_fp("A", "ua", 3.0, 6.0, (net,), hw=0.25, hh=0.25)
        fb = make_fp("B", "ub", 17.0, 6.0, (net,), hw=0.25, hh=0.25)
        model = replace(
            _board(fps=[fa, fb], edge=25.0),
            nets={net: (NetConnection("A", "1"), NetConnection("B", "1"))})
        tree = tree_for(model, [(f, "Test:R_0805") for f in (fa, fb)])
        arc = Arc((3.0, 6.0), (10.0, 10.0), (17.0, 6.0), 0.25, "F.Cu", net)
        chord = Track((3.0, 6.0), (17.0, 6.0), 0.25, "F.Cu", net)
        tree = apply_routes_to_tree(tree, [chord], [], [arc])
        out, changed, saved = trim_redundant_signal_loops(
            tree, RoutingParams(), board_model(tree), [net])
        assert changed == [] and saved == 0.0
        assert len([t for t in board_model(out).tracks
                    if t.net_name == net]) == 1



    def test_churn_guard_never_refans_a_relieved_net(self, monkeypatch):
        # A net relieved+smoothed on one sweep must not be re-proposed on
        # the next (observed: re-shoving smoothed copper re-fans it, e.g.
        # C2InCVLED 22->58 tracks). Drive the guard directly: adopt S on
        # the first sweep while it stays pressured, then confirm the next
        # sweep skips it instead of shoving again.
        rule = 3.6  # wall_board S starts ~3.375 (pressured), relief ~3.53 (still under)
        # Route once (relief off) to get a tree with real S copper present.
        model, tree = _wall_board()
        r0, _, _, _ = run_product_flow(
            model, tree, ["S"], set(), _params(shove_relief=False))

        def fake_propose(scratch, net, *, clearance_mm, params):
            # Adopt without moving copper: S enters ``changed`` and stays
            # pressured, so a naive sweep 2 would re-propose (and re-fan)
            # it. The churn guard must skip it instead.
            return {"adopted": True, "candidate_model": scratch,
                    "reason": "vetted", "refit": True, "step_mm": 0.1,
                    "margin_before_mm": 3.375, "margin_after_mm": 3.53,
                    "wire_before_mm": 1.0, "wire_after_mm": 1.0}

        monkeypatch.setattr(
            "kicad_autorouter.routing.shove_propose.propose_shove",
            fake_propose)
        _, info = shove_relax_board(
            r0.pcb_tree, _params(shove_pressure_mm=rule), ["S"],
            passes=2, pressure_mm=rule, scope="all")
        passes = info["shove_report"]["passes"]
        # Sweep 0 adopts S; the second pass never adopts S a second time.
        assert "S" in passes[0].get("adopted", [])
        later = [p for p in passes if p["sweep"] >= 1]
        for p in later:
            assert "S" not in (p.get("adopted") or [])
        assert any(
            (p.get("skipped") or {}).get("S") == "already relieved this run"
            for p in later)

    def _edge_hug_board(self, n1_x, n2_x):
        """Bare vertical tracks near the east cut: N1 (the relief target)
        hugs the outline, N2 runs parallel just west (0.3 gap -> N1 is
        pressured, push direction east). Relief would move N1 past the
        cuts. U1 sits far outside the board so pads never touch the
        copper under test."""
        fp = make_fp("U1", "uuid-u1", 50.0, nets=("N1",))
        model = make_board([fp], edge=25.0)
        model = replace(model, tracks=(
            Track(start=Point(n2_x, -2.0), end=Point(n2_x, 2.0),
                  width_mm=0.25, layer="F.Cu", net_name="N2"),
            Track(start=Point(n1_x, -5.0), end=Point(n1_x, 5.0),
                  width_mm=0.25, layer="F.Cu", net_name="N1"),
        ))
        return _tree_for(model, [(fp, "Test:R_0805")])

    def test_relief_never_ships_copper_past_the_outline(self):
        # Relief is outline-blind (propose carries no board knowledge):
        # the east-hugging N1 gets proposed east, past the cuts. Sign-off
        # audits edges but only reports -- the adopt gate must refuse the
        # move (0003/0022: shaping commits only audit-clean copper), so
        # N1 ships at its original position instead of dirty copper.
        tree = self._edge_hug_board(24.6, 24.3)
        res, info = shove_relax_board(
            tree, _params(), ["N1"], passes=1, pressure_mm=0.5,
            scope="all")
        rep = info["shove_report"]
        assert rep["adopted"] == 0
        assert info["shove_changed"] == []
        assert rep["passes"][0]["skipped"]["N1"] == (
            "shove would move copper past the board outline")
        xs = [t.end.x_mm for t in board_model(res.pcb_tree).tracks
              if t.net_name == "N1"]
        assert max(xs) == pytest.approx(24.6)  # copper never moved

    def test_relief_adopts_an_interior_move(self):
        # Same squeeze away from the edge: the gate lets the move through
        # and the relieved copper ships (the refusal above is containment,
        # not a blanket veto).
        tree = self._edge_hug_board(20.0, 19.7)
        res, info = shove_relax_board(
            tree, _params(), ["N1"], passes=1, pressure_mm=0.5,
            scope="all")
        assert info["shove_changed"] == ["N1"]
        xs = [t.end.x_mm for t in board_model(res.pcb_tree).tracks
              if t.net_name == "N1"]
        assert max(xs) > 20.5  # copper actually moved east

