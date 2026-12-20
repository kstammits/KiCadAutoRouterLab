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

from kicad_autorouter.board_model import board_model
from kicad_autorouter.routing.clearance_refit import run_terminal_clearance
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.shove_measure import measure_spark
from kicad_autorouter.routing.verify import (
    _net_dangling_ends,
    net_copper_islands,
    net_shorts,
)
from kicad_autorouter.sexpr import parse, to_sexpr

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