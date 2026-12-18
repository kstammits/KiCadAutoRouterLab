"""Staged routing service: trial -> refine relay -> local shove.

Orchestration contract (collaborators faked where noted): clean runs
cost one pass with no retry runs; refine adopts on a routed-count win,
or when carried trial-0 copper for nets refine refuses (protected or
over cap) makes the merged board win — the carry is vetted with the
shared short predicate, so adoption never destroys cleanly routed
copper; shove fixes splice into the tallies; cancellation propagates.
One end-to-end pass over a synthetic GND-walled board exercises all
three stages for real.
"""

import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.routing.retry import route_with_retry
from kicad_autorouter.routing.router import RoutingCancelled

from ._shove_boards import (
    easy_board as _easy_board,
    retry_wall_board as _wall_board,
    shove_params as _params,
    tree_for as _tree_for,
)


def _fake_result(routed, failed, reasons=None, tree=None, refused=None,
                 net_routes=None):
    from kicad_autorouter.routing.pipeline import RoutingResult
    return RoutingResult(
        tracks_added=0, vias_added=0, nets_routed=routed, nets_failed=failed,
        drc_clean=False, drc_violations=0, pcb_tree=tree,
        failed_reasons=dict(reasons or {}),
        refused=dict(refused or {}),
        net_routes=dict(net_routes or {}),
    )


def _carry_boards():
    """Carry-scenario board: net BIG's two pads with real copper between
    them in the trial tree; the refine-winner trees are either empty
    (clean carry) or crossed by foreign S3 copper (dirty carry)."""
    from dataclasses import replace as _rep

    from kicad_autorouter.board_model import BoardModel
    from .helpers import make_fp
    from .test_pour import _board, _track

    a1 = make_fp("A1", "uuid-a1", 0.0, 0.0, ("BIG",))
    a2 = make_fp("A2", "uuid-a2", 10.0, 0.0, ("BIG",))
    base: BoardModel = _board(fps=[a1, a2], edge=25.0)
    fps = [(a1, "Test:R_0805"), (a2, "Test:R_0805")]
    big = _track(0.0, 0.0, 10.0, 0.0, "BIG")
    cross = _track(5.0, -5.0, 5.0, 5.0, "S3")
    tree_trial = _tree_for(_rep(base, tracks=(big,)), fps)
    tree_clean = _tree_for(base, fps)
    tree_dirty = _tree_for(_rep(base, tracks=(cross,)), fps)
    return base, tree_trial, tree_clean, tree_dirty


def _solo_fail_spy(trial):
    """route_nets spy: first call is trial 0, every later call (solo
    casualty repairs) fails so repair never masks the adoption outcome."""
    calls = {"n": 0}

    def spy(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return (trial, None, None)
        return (_fake_result(0, 1, {"BIG": "solo repair: no path"}, None),
                None, None)

    return spy


@pytest.mark.unit
class TestRouteWithRetry:
    @pytest.mark.parametrize("case", [
        # Real route, clean board: one pass, trial stands.
        dict(board="easy", nets=["S"], trial=None, params={}),
        # Real route, walled board, refine seeds on: refine gated off,
        # shove finds nothing, signal stage still runs for real.
        dict(board="wall", nets=["S"], trial=None,
             params={"refine_seeds": 1}, expect_failed=1,
             shove_runs=True, signal_runs=True),
        # Fake failing trial, stages off: trial returns as-is.
        dict(board="easy", nets=["S"], trial=(0, 1, {"S": "no path"}),
             params={"retry_stages": False}),
        # Fake clean trial: no refine, no repair, exactly one call.
        dict(board="easy", nets=["A", "B"], trial=(2, 0, {}), params={}),
    ])
    def test_no_retry_pass(self, case):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        board = _easy_board() if case["board"] == "easy" else _wall_board()
        model, tree = board
        params = _params(**case["params"])
        trial = None
        if case["trial"] is not None:
            trial = _fake_result(*case["trial"][:2],
                                 dict(case["trial"][2]), tree)
        calls = []
        real_route = retry_mod.route_nets

        def spy_route(**kw):
            calls.append(kw["net_names"])
            if trial is None:
                return real_route(**kw)
            return (trial, None, None)

        if case.get("shove_runs"):
            shove_patch = mock.patch.object(
                retry_mod, "retry_failed_with_shove",
                return_value=(model, tree, {}))
        else:
            shove_patch = mock.patch.object(
                retry_mod, "retry_failed_with_shove",
                side_effect=AssertionError("must not run"))
        # The gated case exercises the real signal stage; the rest forbid it.
        signal_patch = mock.patch.object(
            retry_mod, "retry_failed_with_signal_shove",
            side_effect=AssertionError("must not run"))
        if case.get("signal_runs"):
            signal_patch = mock.patch.object(
                retry_mod, "retry_failed_with_signal_shove",
                wraps=retry_mod.retry_failed_with_signal_shove)
        with mock.patch.object(retry_mod, "route_nets", spy_route):
            with mock.patch.object(
                    retry_mod, "refine_routing",
                    side_effect=AssertionError("must not run")):
                with shove_patch:
                    with signal_patch:
                        result, info = route_with_retry(
                            model, tree, case["nets"], set(), params=params)
        assert calls == [case["nets"]]
        assert info["refine_result"] is None
        assert info["refine_adopted"] is False
        assert info["repair_reports"] == {}
        assert info["shove_reports"] == {}
        if not case.get("signal_runs"):
            assert info["signal_shove_reports"] == {}
        if trial is None:
            assert result is info["trial_result"]
            assert result.nets_failed == case.get("expect_failed", 0)
        else:
            assert result is trial

    def test_refine_adopted_only_on_strict_win(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        model, tree = _easy_board()
        params = _params()
        trial = _fake_result(0, 1, {"S": "no path"}, tree)
        tie = _fake_result(0, 1, {"S": "still no path"}, tree)
        win = _fake_result(1, 0, {}, tree)
        with mock.patch.object(retry_mod, "route_nets",
                               return_value=(trial, None, None)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(tie, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                       return_value=(model, tree, {})):
                    result, info = route_with_retry(
                        model, tree, ["S"], set(), params=params)
                    assert result is trial
                    assert info["refine_adopted"] is False
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(win, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                       return_value=(model, tree, {})):
                    result, info = route_with_retry(
                        model, tree, ["S"], set(), params=params)
                    assert result is win
                    assert info["refine_adopted"] is True

    def test_refine_adoption_carries_refused_routed_copper(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod
        from kicad_autorouter.board_model import board_model

        model, tree_trial, tree_clean, _ = _carry_boards()
        params = _params()
        cap = ("2 pads over max_terminals_per_net (1) — shrink the set or "
               "raise the cap")
        trial = _fake_result(2, 2, {"S2": "no path", "S3": "no path"},
                             tree_trial, net_routes={"BIG": "route-BIG"})
        refine = _fake_result(3, 1, {"BIG": cap}, tree_clean,
                              refused={"BIG": cap},
                              net_routes={"S1": "route-S1"})
        with mock.patch.object(retry_mod, "route_nets",
                               return_value=(trial, None, None)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(refine, None, None)):
                result, info = route_with_retry(
                    model, tree_trial, ["BIG", "S1", "S2", "S3"], set(),
                    params=params)
        assert info["refine_adopted"] is True
        assert info["refine_carry"] == {"carried": ["BIG"], "vet": "clean"}
        assert result.nets_routed == 4
        assert result.nets_failed == 0
        assert "BIG" not in result.failed_reasons
        assert result.net_routes["BIG"] == "route-BIG"
        merged = board_model(result.pcb_tree)
        assert any(t.net_name == "BIG" for t in merged.tracks)

    def test_dirty_carry_adopts_winner_without_copper(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod
        from kicad_autorouter.board_model import board_model

        model, tree_trial, _, tree_dirty = _carry_boards()
        params = _params()
        cap = ("2 pads over max_terminals_per_net (1) — shrink the set or "
               "raise the cap")
        trial = _fake_result(2, 2, {"S2": "no path", "S3": "no path"},
                             tree_trial)
        refine = _fake_result(3, 1, {"BIG": cap}, tree_dirty,
                              refused={"BIG": cap})
        with mock.patch.object(retry_mod, "route_nets",
                               side_effect=_solo_fail_spy(trial)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(refine, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                       return_value=(model, tree_dirty, {})):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            return_value=(model, tree_dirty, {})):
                        result, info = route_with_retry(
                            model, tree_trial,
                            ["BIG", "S1", "S2", "S3"], set(),
                            params=params)
        assert info["refine_adopted"] is True
        assert info["refine_carry"] == {"carried": [], "vet": "dirty"}
        assert result.nets_routed == 3
        assert result.nets_failed == 1
        assert "BIG" in result.failed_reasons
        merged = board_model(result.pcb_tree)
        assert not any(t.net_name == "BIG" for t in merged.tracks)
        assert any(t.net_name == "S3" for t in merged.tracks)

    def test_carry_skips_refused_net_trial_zero_failed(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        model, tree_trial, tree_clean, _ = _carry_boards()
        params = _params()
        cap = ("2 pads over max_terminals_per_net (1) — shrink the set or "
               "raise the cap")
        trial = _fake_result(2, 2, {"BIG": "region 1 budget exhausted",
                                    "S3": "no path"}, tree_trial)
        refine = _fake_result(3, 2, {"BIG": cap, "S2": "no path"},
                              tree_clean, refused={"BIG": cap})
        with mock.patch.object(retry_mod, "route_nets",
                               side_effect=_solo_fail_spy(trial)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(refine, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                       return_value=(model, tree_clean, {})):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            return_value=(model, tree_clean, {})):
                        result, info = route_with_retry(
                            model, tree_trial,
                            ["BIG", "S1", "S2", "S3"], set(),
                            params=params)
        assert info["refine_adopted"] is True
        assert info["refine_carry"] == {"carried": [], "vet": "none"}
        assert result.nets_routed == 3
        assert result.failed_reasons["BIG"].startswith("2 pads over")

    def test_carry_flips_a_tie_when_the_merged_board_wins(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod
        from kicad_autorouter.board_model import board_model

        model, tree_trial, tree_clean, _ = _carry_boards()
        params = _params()
        cap = ("2 pads over max_terminals_per_net (1) — shrink the set or "
               "raise the cap")
        # Trial 0 routes BIG + S1; refine routes S1 + S2 (BIG refused).
        # Routing alone ties 2 = 2, but the merged board (S1, S2 + carried
        # BIG copper) wins 3 > 2 and must be adopted.
        trial = _fake_result(2, 2, {"S2": "no path", "S3": "no path"},
                             tree_trial)
        refine = _fake_result(2, 2, {"BIG": cap, "S3": "no path"},
                              tree_clean, refused={"BIG": cap})
        with mock.patch.object(retry_mod, "route_nets",
                               side_effect=_solo_fail_spy(trial)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(refine, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                       return_value=(model, tree_clean, {})):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            return_value=(model, tree_clean, {})):
                        result, info = route_with_retry(
                            model, tree_trial,
                            ["BIG", "S1", "S2", "S3"], set(),
                            params=params)
        assert info["refine_adopted"] is True
        assert info["refine_carry"] == {"carried": ["BIG"], "vet": "clean"}
        assert result.nets_routed == 3
        assert result.nets_failed == 1
        assert result.failed_reasons.get("S3", "").startswith("no path")
        merged = board_model(result.pcb_tree)
        assert any(t.net_name == "BIG" for t in merged.tracks)

    def test_shove_fix_spliced_into_tallies(self):
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod
        from kicad_autorouter.routing.shove import ShoveReport

        model, tree = _easy_board()
        params = _params()
        trial = _fake_result(0, 1, {"S": "no path"}, tree)
        trial.failed_diagnostics = {"S": {"attempts": []}}
        fixed_tree = tree
        with mock.patch.object(retry_mod, "route_nets",
                               return_value=(trial, None, None)):
            with mock.patch.object(retry_mod, "refine_routing",
                                   return_value=(trial, None, None)):
                rep = ShoveReport(net="S", routed=True, evicted=3, restored=2)
                with mock.patch.object(
                        retry_mod, "retry_failed_with_shove",
                        return_value=(model, fixed_tree, {"S": rep})):
                    result, info = route_with_retry(
                        model, tree, ["S"], set(), params=params)
        assert result.nets_routed == 1
        assert result.nets_failed == 0
        assert result.failed_reasons == {}
        assert result.failed_diagnostics == {}
        assert result.pcb_tree is fixed_tree
        assert info["shove_reports"]["S"].routed is True

    def test_repair_adopted_for_refine_casualty(self):
        # Trial routes A,B; the adopted refine winner routes A,C,D but
        # breaks B. One solo repair pass on the winner board fixes B.
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        model, tree = _easy_board()
        params = _params()
        trial = _fake_result(
            2, 2, {"C": "no path", "D": "no path"}, tree)
        winner = _fake_result(3, 1, {"B": "walled"}, tree)
        fixed = _fake_result(4, 0, {}, tree)

        def fake_route(**kw):
            if kw["net_names"] == ["A", "B", "C", "D"]:
                return (trial, None, None)
            assert kw["net_names"] == ["B"]
            return (fixed, None, None)

        with mock.patch.object(retry_mod, "route_nets", fake_route):
            with mock.patch.object(retry_mod, "refine_routing",
                                    return_value=(winner, None, None)):
                with mock.patch.object(
                        retry_mod, "retry_failed_with_shove",
                        side_effect=AssertionError("no failures left")):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            side_effect=AssertionError("no failures left")):
                        result, info = route_with_retry(
                            model, tree, ["A", "B", "C", "D"], set(),
                            params=params)
        assert info["refine_adopted"] is True
        assert info["repair_reports"]["B"].routed is True
        assert result.nets_routed == 4
        assert result.nets_failed == 0
        assert result.failed_reasons == {}
        assert result.pcb_tree is tree

    def test_repair_carries_solo_net_routes(self):
        # A casualty repair that adopts solo copper must also adopt the
        # solo NetRouteResult: copper in the tree with no net_routes
        # entry blinds shaping, census, and the connectivity audit
        # (tube +12V routed but invisible downstream).
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        model, tree = _easy_board()
        params = _params()
        trial = _fake_result(
            2, 2, {"C": "no path", "D": "no path"}, tree)
        winner = _fake_result(3, 1, {"B": "walled"}, tree)
        winner.net_routes = {"A": "ra", "C": "rc", "D": "rd"}
        fixed = _fake_result(4, 0, {}, tree)
        fixed.net_routes = {"B": "rb-solo"}

        def fake_route(**kw):
            if kw["net_names"] == ["A", "B", "C", "D"]:
                return (trial, None, None)
            assert kw["net_names"] == ["B"]
            return (fixed, None, None)

        with mock.patch.object(retry_mod, "route_nets", fake_route):
            with mock.patch.object(retry_mod, "refine_routing",
                                    return_value=(winner, None, None)):
                with mock.patch.object(
                        retry_mod, "retry_failed_with_shove",
                        side_effect=AssertionError("no failures left")):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            side_effect=AssertionError("no failures left")):
                        result, info = route_with_retry(
                            model, tree, ["A", "B", "C", "D"], set(),
                            params=params)
        assert info["repair_reports"]["B"].routed is True
        assert result.net_routes["B"] == "rb-solo"
        assert result.net_routes["A"] == "ra"
        assert result.nets_routed == 4
        assert result.nets_failed == 0

    def test_repair_failure_keeps_winner(self):
        # A casualty whose solo repair also fails stays failed; the
        # adopted winner is untouched and flows on to the shove stages.
        import unittest.mock as mock

        import kicad_autorouter.routing.retry as retry_mod

        model, tree = _easy_board()
        params = _params()
        trial = _fake_result(
            2, 2, {"C": "no path", "D": "no path"}, tree)
        winner = _fake_result(3, 1, {"B": "walled"}, tree)
        still_bad = _fake_result(0, 1, {"B": "still walled"}, tree)

        def fake_route(**kw):
            if kw["net_names"] == ["A", "B", "C", "D"]:
                return (trial, None, None)
            assert kw["net_names"] == ["B"]
            return (still_bad, None, None)

        with mock.patch.object(retry_mod, "route_nets", fake_route):
            with mock.patch.object(retry_mod, "refine_routing",
                                    return_value=(winner, None, None)):
                with mock.patch.object(retry_mod, "retry_failed_with_shove",
                                        return_value=(model, tree, {})):
                    with mock.patch.object(
                            retry_mod, "retry_failed_with_signal_shove",
                            return_value=(model, tree, {})):
                        result, info = route_with_retry(
                            model, tree, ["A", "B", "C", "D"], set(),
                            params=params)
        assert info["repair_reports"]["B"].routed is False
        assert result is winner
        assert result.nets_routed == 3
        assert result.nets_failed == 1
        assert result.failed_reasons == {"B": "walled"}

    def test_cancel_propagates(self):
        model, tree = _easy_board()
        with pytest.raises(RoutingCancelled):
            route_with_retry(model, tree, ["S"], set(), params=_params(),
                             should_cancel=lambda: True)

    def test_walled_board_end_to_end(self):
        # Trial 0 fails, refine ties (same single-net order), shove adopts.
        model, tree = _wall_board()
        result, info = route_with_retry(
            model, tree, ["S"], set(), params=_params(refine_seeds=2))
        assert info["trial_result"].nets_failed == 1
        assert info["refine_result"] is not None
        assert info["refine_adopted"] is False
        assert info["shove_reports"]["S"].routed is True
        assert result.nets_routed == 1
        assert result.nets_failed == 0
        assert result.failed_reasons == {}

    def test_walled_board_shove_carries_net_routes_for_real(self):
        # No mocks: the shove-adopted copper must land in net_routes too,
        # or shaping/census/connectivity audit go blind downstream.
        model, tree = _wall_board()
        result, info = route_with_retry(
            model, tree, ["S"], set(), params=_params(refine_seeds=2))
        assert info["shove_reports"]["S"].routed is True
        assert "S" in (result.net_routes or {})
        route = result.net_routes["S"]
        assert getattr(route, "success", True)
        assert len(getattr(route, "path", [(0, 0)])) >= 2
