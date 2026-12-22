"""Terminal clearance audit + lateral refit (ADR 0045).

Structural: the refit mechanics on synthetic boards — pivot about a
terminal weld, mid-chain translate with exact neighbour extensions,
junction snapping between refit pieces, flag-and-revert paths, rigid
arc translation, arc-partner extension at moved junctions, untouched
clean boards.
Behavioral: the engineered violation board ships audit-clean copper.

The geometry mirrors the attributed DCCF misses (docs/reports/
dccf-refill-drc.md): a track passing a foreign pad at a sub-cell
deficit that every cell-grid gate let through.
"""
import pytest

from dataclasses import replace

from kicad_autorouter.board_model import NetConnection, board_model
from kicad_autorouter.io import rip_up_nets
from kicad_autorouter.routing.clearance_refit import run_terminal_clearance
from kicad_autorouter.routing.flow import (
    apply_routes_to_tree,
    run_product_flow,
)
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.shove_measure import measure_spark
from kicad_autorouter.routing.verify import (
    _net_dangling_ends,
    net_copper_islands,
    net_shorts,
)
from kicad_autorouter.sexpr import parse, to_sexpr

from ._shove_boards import shove_params, tree_for
from .helpers import make_fp
from .test_pour import _board as _model_board, _track

RULE = 0.21          # RoutingParams().clearance_mm


def _board(segments, footprints, arcs=(), nets=("A", "B")):
    """Synthetic two-net board.

    ``footprints``: (ref, fx, fy, [(pad_num, net, dx, dy, size), ...])
    with pad coords local to the footprint origin.
    ``segments``: ((sx, sy), (ex, ey), net).
    ``arcs``: ((sx, sy), (mx, my), (ex, ey), net).
    """
    lines = [
        "(kicad_pcb",
        '  (version 20240101) (generator "test")',
        '  (net 0 "")',
    ]
    lines += ['  (net %d "%s")' % (i + 1, n) for i, n in enumerate(nets)]
    for ref, fx, fy, pads in footprints:
        lines.append('  (footprint "test:%s"' % ref)
        lines.append('    (layer "F.Cu")')
        lines.append("    (at %g %g 0)" % (fx, fy))
        for num, net, dx, dy, size in pads:
            lines.append(
                '    (pad "%s" smd rect (at %g %g 0) (size %g %g)'
                ' (layers "F.Cu") (net "%s"))'
                % (num, dx, dy, size, size, net))
        lines.append("  )")
    for (sx, sy), (ex, ey), net in segments:
        lines.append(
            '  (segment (start %g %g) (end %g %g) (width 0.25)'
            ' (layer "F.Cu") (net "%s"))' % (sx, sy, ex, ey, net))
    for (sx, sy), (mx, my), (ex, ey), net in arcs:
        lines.append(
            '  (arc (start %g %g) (mid %g %g) (end %g %g) (width 0.25)'
            ' (layer "F.Cu") (net "%s"))'
            % (sx, sy, mx, my, ex, ey, net))
    lines.append(")")
    return parse("\n".join(lines))


def _segs_of(tree, net):
    """[(start, end)] float pairs of one net's segments, sorted."""
    out = []
    for s in tree.children("segment"):
        nm = [str(a.args[0]) for a in s.args
              if hasattr(a, "head") and a.head == "net"]
        if not nm or nm[0] != net:
            continue
        st, en = s.find("start"), s.find("end")
        a = [float(x) for x in st.args if not hasattr(x, "head")]
        b = [float(x) for x in en.args if not hasattr(x, "head")]
        out.append(((a[0], a[1]), (b[0], b[1])))
    return sorted(out)


def _arc_of(tree, net):
    for a in tree.children("arc"):
        nm = [str(x.args[0]) for x in a.args
              if hasattr(x, "head") and x.head == "net"]
        if nm and nm[0] != net:
            continue
        st, mid, en = a.find("start"), a.find("mid"), a.find("end")

        def _p(node):
            v = [float(x) for x in node.args if not hasattr(x, "head")]
            return (v[0], v[1])
        return _p(st), _p(mid), _p(en)
    return None


def _run(tree, nets=("A",)):
    model = board_model(tree)
    params = RoutingParams()
    return run_terminal_clearance(tree, model, list(nets), params)


# ---------------------------------------------------------------------
# Structural: mechanics
# ---------------------------------------------------------------------

@pytest.mark.structural
def test_pivot_about_terminal_weld_keeps_terminal_landed():
    """One-end-welded violators pivot; the welded terminals do not move.

    Mirrors O2: each segment pivots about its pad weld, the violator
    point clears the foreign pad, and the two refit free ends — which
    shared a junction and tilt apart under independent push averaging —
    snap back onto one mean point, so the joint is coincident (0027),
    not merely cap-overlapping.
    """
    tree = _board(
        segments=[((0, 0), (2.5, 0), "A"), ((2.5, 0), (5, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 5, 0, 0.5)]),
            ("U2", 2.5, 0.5, [("1", "B", 0, 0, 0.5)]),
        ])
    # sanity: the board starts in violation (margin 0.125 < rule)
    assert measure_spark(board_model(tree), "A",
                         clearance_mm=RULE)["n_pressured"] > 0

    new_tree, changed, failed, report = _run(tree)
    assert changed == ["A"] and failed == []
    assert report["nets"]["A"]["status"] == "adopted"

    after = _segs_of(new_tree, "A")
    assert len(after) == 2
    # terminal welds untouched (exact — the pivot keeps them)
    assert after[0][0] == (0.0, 0.0)
    assert after[1][1] == (5.0, 0.0)
    # both segments moved away from the foreign pad (-y)...
    assert after[0][1][1] < -1e-6
    assert after[1][0][1] < -1e-6
    # ...and the shared junction snapped shut: both moved ends sit on
    # the same mean point, exactly coincident.
    assert after[0][1] == pytest.approx(after[1][0], abs=1e-9)
    m = board_model(new_tree)
    assert len(net_copper_islands(m, "A")) == 1
    assert not net_shorts(m, "A")
    assert not _net_dangling_ends(m, ["A"], {}).get("A")
    assert measure_spark(m, "A", clearance_mm=RULE)["n_pressured"] == 0


@pytest.mark.structural
def test_midchain_translate_extends_neighbours_to_meet_exactly():
    """Both-ends-free violator translates; neighbours extend to coincide.

    The extension is exact, not capped: a residual gap is not a joint
    (0027), however the round caps overlap, and the terminal audit's
    dangling check fails it.
    """
    tree = _board(
        segments=[((0, 0), (2, 0), "A"), ((2, 0), (4, 0), "A"),
                  ((4, 0), (6, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 6, 0, 0.5)]),
            ("U2", 3, 0.5, [("1", "B", 0, 0, 0.5)]),
        ])
    assert measure_spark(board_model(tree), "A",
                         clearance_mm=RULE)["n_pressured"] > 0

    new_tree, changed, failed, _report = _run(tree)
    assert changed == ["A"] and failed == []

    segs = _segs_of(new_tree, "A")
    assert len(segs) == 3
    first, mid, last = segs
    # middle segment translated exactly by nudge = deficit + margin:
    # deficit = 0.21 - 0.125 = 0.085 -> nudge 0.105 in -y.
    assert mid[0] == pytest.approx((2.0, -0.105), abs=1e-9)
    assert mid[1] == pytest.approx((4.0, -0.105), abs=1e-9)
    # neighbours extended to the moved junction exactly — endpoint
    # coincidence, so no dangling end can appear at either joint.
    assert first[0] == (0.0, 0.0)          # terminal stays landed
    assert first[1] == pytest.approx((2.0, -0.105), abs=1e-9)
    assert last[0] == pytest.approx((4.0, -0.105), abs=1e-9)
    assert last[1] == (6.0, 0.0)           # terminal stays landed
    m = board_model(new_tree)
    assert len(net_copper_islands(m, "A")) == 1
    assert not _net_dangling_ends(m, ["A"], {}).get("A")
    assert measure_spark(m, "A", clearance_mm=RULE)["n_pressured"] == 0


@pytest.mark.structural
def test_both_ends_welded_flags_and_reverts():
    """A pad-to-pad violator cannot move rigidly: revert + flag."""
    tree = _board(
        segments=[((0, 0), (3, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 3, 0, 0.5)]),
            ("U2", 1.5, 0.45, [("1", "B", 0, 0, 0.5)]),
        ])
    before = to_sexpr(tree)
    new_tree, changed, failed, report = _run(tree)
    assert changed == [] and failed == ["A"]
    assert to_sexpr(new_tree) == before
    assert "both ends" in report["nets"]["A"].get("reason", "")


@pytest.mark.structural
def test_violator_too_close_to_weld_flags_and_reverts():
    """Pivot lever arm below the floor: revert + flag, copper untouched."""
    tree = _board(
        segments=[((0, 0), (4, 0), "A"), ((4, 0), (6, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 6, 0, 0.5)]),
            ("U2", 0.6, 0.45, [("1", "B", 0, 0, 0.5)]),
        ])
    before = to_sexpr(tree)
    new_tree, changed, failed, report = _run(tree)
    assert changed == [] and failed == ["A"]
    assert to_sexpr(new_tree) == before
    assert "too close to weld" in report["nets"]["A"].get("reason", "")


@pytest.mark.structural
def test_arc_translates_rigidly():
    """A violating arc moves start/mid/end by one vector; welds hold."""
    tree = _board(
        segments=[((0, 0), (1, 0), "A"), ((3, 0), (4, 0), "A")],
        arcs=[((1, 0), (2, 0.45), (3, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 4, 0, 0.5)]),
            ("U2", 2, 0.9, [("1", "B", 0, 0, 0.5)]),
        ])
    assert measure_spark(board_model(tree), "A",
                         clearance_mm=RULE)["n_pressured"] > 0
    a0 = _arc_of(tree, "A")

    new_tree, changed, failed, _report = _run(tree)
    assert changed == ["A"] and failed == []
    a1 = _arc_of(new_tree, "A")
    # rigid translation: all three points move by the same vector
    v0 = (a1[0][0] - a0[0][0], a1[0][1] - a0[0][1])
    v1 = (a1[1][0] - a0[1][0], a1[1][1] - a0[1][1])
    v2 = (a1[2][0] - a0[2][0], a1[2][1] - a0[2][1])
    assert v0 == pytest.approx(v1, abs=1e-9)
    assert v0 == pytest.approx(v2, abs=1e-9)
    assert v0[1] < -1e-6  # away from the foreign pad above
    # the straight legs' pad ends stay landed
    segs = _segs_of(new_tree, "A")
    assert segs[0][0] == (0.0, 0.0)
    assert segs[-1][1] == (4.0, 0.0)
    m = board_model(new_tree)
    assert len(net_copper_islands(m, "A")) == 1
    assert measure_spark(m, "A", clearance_mm=RULE)["n_pressured"] == 0


@pytest.mark.structural
def test_arc_partner_extended_to_moved_end():
    """A moved end whose junction partner is an arc: the arc's end is
    replaced to meet it exactly — midpoint and the arc's terminal-welded
    end untouched — so the joint closes and the net adopts. A gap left
    inside cap overlap would pass the island check but fail the
    sign-off's 1 µm dangling check."""
    tree = _board(
        segments=[((0, 0), (2.5, 0), "A")],
        arcs=[((2.5, 0), (3.5, 0.5), (4.5, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 4.5, 0, 0.5)]),
            ("U2", 1.25, 0.52, [("1", "B", 0, 0, 0.5)]),
        ])
    assert measure_spark(board_model(tree), "A",
                         clearance_mm=RULE)["n_pressured"] > 0
    new_tree, changed, failed, report = _run(tree)
    assert changed == ["A"] and failed == []
    assert report["nets"]["A"]["status"] == "adopted"

    shipped = board_model(new_tree)
    seg = [t for t in shipped.tracks if str(t.net_name) == "A"][0]
    arc = shipped.arcs[0]
    # The pivot kept the welded terminal landed; the free end moved.
    assert (seg.start.x_mm, seg.start.y_mm) == pytest.approx(
        (0.0, 0.0), abs=1e-9)
    # The junction closes exactly: segment free end == arc start.
    assert (arc.start.x_mm, arc.start.y_mm) == pytest.approx(
        (seg.end.x_mm, seg.end.y_mm), abs=1e-9)
    # The arc's midpoint and terminal-welded end are untouched.
    assert (arc.mid.x_mm, arc.mid.y_mm) == pytest.approx(
        (3.5, 0.5), abs=1e-9)
    assert (arc.end.x_mm, arc.end.y_mm) == pytest.approx(
        (4.5, 0.0), abs=1e-9)
    # Shipped copper passes every sign-off predicate.
    assert measure_spark(shipped, "A",
                         clearance_mm=RULE)["n_pressured"] == 0
    assert not net_shorts(shipped, "A")
    assert len(net_copper_islands(shipped, "A")) == 1
    assert not _net_dangling_ends(shipped, ["A"], {}).get("A")


@pytest.mark.structural
def test_clean_board_untouched():
    """No violators: the tree ships byte-identical, report says so."""
    tree = _board(
        segments=[((0, 0), (2, 0), "A"), ((2, 0), (4, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 4, 0, 0.5)]),
            ("U2", 2, 1.5, [("1", "B", 0, 0, 0.5)]),
        ])
    before = to_sexpr(tree)
    new_tree, changed, failed, report = _run(tree)
    assert changed == [] and failed == []
    assert to_sexpr(new_tree) == before
    assert report["scanned"] == 1 and report["pressured"] == []


@pytest.mark.structural
def test_escalation_ladder_tries_every_rung_and_reports_them():
    """A structural dead-end runs the whole ladder, then flags with the rungs tried.

    A pad-to-pad violator cannot move rigidly under any buffer: every
    rung flags identically, the copper ships untouched, and the report
    records each rung's outcome (ADR 0048 keep+report).
    """
    tree = _board(
        segments=[((0, 0), (3, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 3, 0, 0.5)]),
            ("U2", 1.5, 0.45, [("1", "B", 0, 0, 0.5)]),
        ])
    before = to_sexpr(tree)
    new_tree, changed, failed, report = _run(tree)
    assert changed == [] and failed == ["A"]
    assert to_sexpr(new_tree) == before
    d = report["nets"]["A"]
    assert "both ends" in d.get("reason", "")
    assert len(d["tried"]) == 3
    assert all("both ends" in t for t in d["tried"])
    assert d["tried"][0].startswith("1x:")
    assert d["tried"][-1].startswith("0.5x:")


@pytest.mark.behavioral
def test_gentler_rung_adopts_when_the_classic_buffer_overshoots():
    """A hair's deficit where the classic nudge overshoots into a neighbour.

    The violator sits 0.01 mm under the rule against pad B (margin
    0.20); pad C waits 0.23 mm below the line. The classic rung moves
    the track far enough to clear B but presses into C — re-scan still
    pressured — and 0.75x still overshoots by a hair. The gentlest
    rung (deficit + 0.01) clears B with less travel and stays clear of
    C: the ladder adopts, and the shipped copper passes every sign-off
    predicate (ADR 0048).
    """
    tree = _board(
        segments=[((0, 0), (2, 0), "A"), ((2, 0), (4, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 4, 0, 0.5)]),
            ("U2", 2, 0.575, [("1", "B", 0, 0, 0.5)]),
            ("U3", 2.5, -0.605, [("1", "B", 0, 0, 0.5)]),
        ])
    rep0 = measure_spark(board_model(tree), "A", clearance_mm=RULE)
    assert rep0["n_pressured"] > 0
    assert rep0["min_margin_mm"] == pytest.approx(0.20, abs=1e-6)

    new_tree, changed, failed, report = _run(tree)
    assert changed == ["A"] and failed == []
    d = report["nets"]["A"]
    assert d["status"] == "adopted"
    assert d["margin_mult"] == pytest.approx(0.5)
    assert d["tried"][:2] == ["1x: re-scan still pressured",
                              "0.75x: re-scan still pressured"]
    assert d["tried"][2].startswith("0.5x:")

    segs = _segs_of(new_tree, "A")
    assert len(segs) == 2
    # welds hold; the shared junction moved down by nudge/frac, at the
    # 1 µm emission precision the output layer rounds to (output.py).
    assert segs[0][0] == (0.0, 0.0)
    assert segs[1][1] == (4.0, 0.0)
    nudge = 0.01 + 0.02 * 0.5
    assert segs[0][1] == pytest.approx(
        (2.0, round(-nudge / 0.9, 3)), abs=1e-9)
    assert segs[1][0] == pytest.approx(segs[0][1], abs=1e-9)

    shipped = board_model(new_tree)
    assert measure_spark(shipped, "A", clearance_mm=RULE)["n_pressured"] == 0
    assert not net_shorts(shipped, "A")
    assert len(net_copper_islands(shipped, "A")) == 1
    assert not _net_dangling_ends(shipped, ["A"], {}).get("A")


# ---------------------------------------------------------------------
# Behavioral: shipped copper outcome
# ---------------------------------------------------------------------

@pytest.mark.behavioral
def test_engineered_violation_ships_audit_clean():
    """The product outcome: after the gate, the shipped tree is clean.

    Every net's copper passes the true-geometry scan and the shared
    connectivity predicates — no invalid copper ships (Karl, ADR 0045).
    """
    tree = _board(
        segments=[((0, 0), (2, 0), "A"), ((2, 0), (4, 0), "A"),
                  ((4, 0), (6, 0), "A")],
        footprints=[
            ("U1", 0, 0, [("1", "A", 0, 0, 0.5), ("2", "A", 6, 0, 0.5)]),
            ("U2", 3, 0.5, [("1", "B", 0, 0, 0.5)]),
        ])
    model = board_model(tree)
    assert measure_spark(model, "A", clearance_mm=RULE)["n_pressured"] > 0

    new_tree, changed, failed, _report = _run(tree)
    assert failed == [] and changed == ["A"]

    shipped = board_model(new_tree)
    for net in ("A", "B"):
        rep = measure_spark(shipped, net, clearance_mm=RULE)
        assert rep["n_pressured"] == 0, net
    assert not net_shorts(shipped, "A")
    assert len(net_copper_islands(shipped, "A")) == 1
    assert not _net_dangling_ends(shipped, ["A"], {}).get("A")


def _fold_board():
    """Product-flow board with a protected, pre-routed violator net.

    V1's pre-routed copper passes a foreign pad at (12.5, 0.75) with a
    0.125 mm margin (< RULE), so V reaches the terminal gate pressured
    and the refit adopts a nudge. S is a routable corner net so polish
    adopts copper and a writeback exists to rebase onto. T is the
    foreign pad's net (single pad, never routed).
    """
    fa = make_fp("A", "uuid-a", 3.0, 6.0, ("S",), hw=0.25, hh=0.25)
    fb = make_fp("B", "uuid-b", 17.0, 16.0, ("S",), hw=0.25, hh=0.25)
    fv = make_fp("V1", "uuid-v", 12.5, 0.0, ("V", "V"),
                 hw=0.25, hh=0.25, pad_dx=2.5)
    fd = make_fp("D", "uuid-d", 12.5, 0.75, ("T",), hw=0.25, hh=0.25)
    model = _model_board(
        fps=[fa, fb, fv, fd],
        tracks=[_track(10.0, 0.0, 12.5, 0.0, "V"),
                _track(12.5, 0.0, 15.0, 0.0, "V")],
        edge=25.0)
    model = replace(model, nets={
        "S": (NetConnection("A", "1"), NetConnection("B", "1")),
        "V": (NetConnection("V1", "1"), NetConnection("V1", "2")),
        "T": (NetConnection("D", "1"),),
    })
    tree = tree_for(model, [(fp, "Test:R_0805")
                            for fp in (fa, fb, fv, fd)])
    return model, tree


@pytest.mark.behavioral
def test_clearance_refit_survives_the_server_rebase():
    """The refit fold carries the nudged net through the server rebase.

    The route job splices ``polish_writeback`` copper onto its shared
    tree under lock instead of trusting ``result.pcb_tree``. The refit
    is tree-level (never in net_routes), so a writeback missing the
    refit net would revert the nudge on the shared tree (ADR 0045).
    The fold unions refit nets into the writeback scope; this runs the
    full product flow on a protected, pre-routed violator and asserts
    the rebase ships the adopted, audit-clean copper — not the
    pressured pre-refit tracks.
    """
    model, tree = _fold_board()
    # Sanity: the violator starts pressured (the gate has work to do).
    assert measure_spark(board_model(tree), "V",
                         clearance_mm=RULE)["n_pressured"] > 0

    result, _, _, info = run_product_flow(
        model, tree, ["S", "V"], {"V"}, shove_params())
    assert result.nets_routed == 2 and result.nets_failed == 0

    # The terminal gate fired on the protected net and adopted.
    assert info["clearance_report"]["nets"]["V"]["status"] == "adopted"
    assert info["clearance_clean"] is True

    # The fold unions the refit net into the writeback scope.
    wb = info["polish_writeback"]
    assert wb is not None
    assert "V" in info["polish_changed"]
    assert "V" in wb.changed

    # The server rebase reproduces the final copper for both nets.
    rebased = apply_routes_to_tree(
        rip_up_nets(result.pcb_tree, set(wb.changed), set()),
        wb.tracks, wb.vias, wb.arcs)
    assert _segs_of(rebased, "V") == _segs_of(result.pcb_tree, "V")
    assert _segs_of(rebased, "S") == _segs_of(result.pcb_tree, "S")

    # What ships is clean copper: the pre-refit tracks were pressured,
    # so a reverted rebase would pressure again.
    shipped = board_model(rebased)
    assert measure_spark(shipped, "V",
                         clearance_mm=RULE)["n_pressured"] == 0
    assert not net_shorts(shipped, "V")
    assert len(net_copper_islands(shipped, "V")) == 1
    assert not _net_dangling_ends(shipped, ["V"], {}).get("V")
    # The flow's own sign-off audits are empty.
    assert info["connectivity_splits"] == {}
    assert info["copper_shorts"] == {}