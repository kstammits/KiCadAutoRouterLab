"""Emission helpers (ADR-0039/0040/0043): tap-aware splits, via duality,
and arc-tip cuts.

Structural coverage for the output-layer helpers. The shipped-copper
contract (rests become real vertices; a merge with vias commits and keeps
them; a tip riding an arc's centerline ships a real joint) is asserted
behaviorally in test_copper_integrity.py and test_straight_merge.py;
these pin the helper mechanics the emission and straight-merge call
sites rely on.
"""

import math

import pytest

pytestmark = pytest.mark.structural

from kicad_autorouter.routing.output import (  # noqa: E402
    Arc,
    Track,
    cut_arcs_at_tip_contacts,
    merge_straight_tracks,
    split_tracks_at_contacts,
)


def test_split_at_interior_contact():
    # Spoke tip (5,0) strictly inside the trunk span: the trunk splits,
    # the spoke is untouched, and both tracks share the exact vertex.
    trunk = Track((0, 0), (10, 0), 0.25, "F.Cu", "N")
    spoke = Track((5, 0), (5, 2), 0.25, "F.Cu", "N")
    out = split_tracks_at_contacts([trunk, spoke])
    assert len(out) == 3
    assert sum(1 for t in out
               for p in (t.start, t.end) if p == (5.0, 0.0)) == 3
    # Copper identity: the halves still span 0..10 on y=0.
    assert sum(t.end[0] - t.start[0] for t in out if t.start[1] == 0.0) == 10.0


def test_no_split_at_own_end_or_foreign_net():
    # An end-shared joint and a foreign-net tip are not rests.
    trunk = Track((0, 0), (10, 0), 0.25, "F.Cu", "N")
    joint = Track((10, 0), (10, 2), 0.25, "F.Cu", "N")   # shares trunk's end
    other = Track((5, 0), (5, 2), 0.25, "F.Cu", "M")      # different net
    out = split_tracks_at_contacts([trunk, joint, other])
    assert len(out) == 3


def test_arc_tip_is_a_contact_source():
    # An arc tip resting mid-span splits the track; the arc is never cut.
    trunk = Track((0, 0), (10, 0), 0.25, "F.Cu", "N")
    arc = (  # output-style tuple: (start, mid, end, width, layer, net)
        (5.0, 0.0), (6.2, 0.6), (7.0, 2.0), 0.25, "F.Cu", "N")
    out = split_tracks_at_contacts([trunk], [arc])
    assert len(out) == 2
    # Both halves carry the tip vertex (the arc tip is arc geometry).
    assert sum(1 for t in out
               for p in (t.start, t.end) if p == (5.0, 0.0)) == 2


def test_merge_is_tap_aware():
    # A grid ladder chains to one chord; a spoke tip interior to the
    # chord splits it, so the node survives emission (ADR-0039).
    ladder = [Track((i, 0), (i + 2, 0), 0.25, "F.Cu", "N")
              for i in (0, 2, 4)]
    spoke = Track((3, 0), (3, 1), 0.25, "F.Cu", "N")
    out = merge_straight_tracks(ladder + [spoke])
    verts = [p for t in out for p in (t.start, t.end)]
    assert verts.count((3.0, 0.0)) == 3
    # Copper identity: chord 6mm + spoke 1mm.
    total = sum(abs(t.end[0] - t.start[0]) + abs(t.end[1] - t.start[1])
                for t in out)
    assert abs(total - 7.0) < 1e-6


_LADDER_VIA_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "") (net 1 "S") (net 2 "T")
  (segment (start 0 0) (end 2 0) (width 0.25) (layer "F.Cu") (net "S"))
  (segment (start 2 0) (end 4 0) (width 0.25) (layer "F.Cu") (net "S"))
  (segment (start 4 0) (end 6 0) (width 0.25) (layer "F.Cu") (net "S"))
  (segment (start 6 0) (end 8 0) (width 0.25) (layer "F.Cu") (net "S"))
  (via (at 4 0) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "S"))
  (segment (start 0 10) (end 2 10) (width 0.25) (layer "F.Cu") (net "T"))
)
"""


def test_bridge_never_orphans_a_joint():
    # The s33 C1TubeIn shape: a drift jog between two collinear runs.
    # The void bridge (gap <= width) would span the jog and leave both
    # of its endpoints sharing nothing (the tap split only cuts on-line
    # contacts) — the dangling audit flags them. The bridge is refused;
    # the jog chains with its far neighbour instead and every joint
    # stays a shared vertex.
    t1 = Track((3.5, 0.1), (2.3, 0.1), 0.25, "B.Cu", "N")
    t2 = Track((2.3, 0.1), (2.1, 0.0), 0.25, "B.Cu", "N")
    t3 = Track((2.1, 0.0), (0.0, 0.0), 0.25, "B.Cu", "N")
    out = merge_straight_tracks([t1, t2, t3])
    ends = [p for t in out for p in (t.start, t.end)]
    terminals = {(3.5, 0.1), (0.0, 0.0)}
    for i, p in enumerate(ends):
        shared = sum(1 for j2, q in enumerate(ends)
                     if j2 != i and abs(q[0] - p[0]) < 1e-9
                     and abs(q[1] - p[1]) < 1e-9)
        assert shared or p in terminals, "orphaned end %s" % (p,)
    # The merge still happened: 3 tracks in, 2 chords out.
    assert len(out) == 2


def test_near_fold_never_erodes_the_outbound_leg():
    # A near-collinear 180 fold must not chain: deviation is
    # perpendicular-only, so the fold would chain and the emitted chord
    # (tail->head) would skip the outbound leg — copper erosion the
    # union-based gates cannot see. The segments stay distinct, and the
    # tap-aware split turns the crossing into a real joint.
    a = Track((0, 0), (5, 0), 0.25, "F.Cu", "N")
    b = Track((5, 0), (-0.05, 0), 0.25, "F.Cu", "N")
    out = merge_straight_tracks([a, b])
    verts = {p for t in out for p in (t.start, t.end)}
    assert (0.0, 0.0) in verts and (5.0, 0.0) in verts
    xs = [x for t in out for x in (t.start[0], t.end[0])]
    assert max(xs) >= 5.0 - 1e-9, "the outbound leg's copper vanished"
    # a stays whole; b splits at the (0,0) crossing (tap-aware).
    assert len(out) == 3
    # Copper identity: 5 + 5 + 0.05 == the input's 5 + 5.05.
    total = sum(abs(t.end[0] - t.start[0]) for t in out)
    assert abs(total - 10.05) < 1e-6


def test_merge_with_vias_commits_and_keeps_them():
    # ADR-0040: the terminal merge re-emits each clean net's vias. Model
    # vias carry Point positions; pre-fix the emit crashed on them, the
    # caller's try/except swallowed it, and the merge shipped nothing on
    # any board whose merged nets had vias (every routed tube111 seed).
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.flow import apply_straight_merges
    from kicad_autorouter.routing.params import RoutingParams
    from kicad_autorouter.sexpr import parse

    tree = parse(_LADDER_VIA_BOARD)
    m = board_model(tree)
    out, changed, _added = apply_straight_merges(
        tree, RoutingParams(), m, ["S"])
    assert changed == ["S"]
    m2 = board_model(out)
    s_tracks = [t for t in m2.tracks if str(t.net_name) == "S"]
    assert len(s_tracks) == 1, "ladder did not collapse to one chord"
    assert (float(s_tracks[0].start.x_mm), float(s_tracks[0].start.y_mm)) \
        == (0.0, 0.0)
    assert (float(s_tracks[0].end.x_mm), float(s_tracks[0].end.y_mm)) \
        == (8.0, 0.0)
    s_vias = [v for v in m2.vias if str(v.net_name) == "S"]
    assert len(s_vias) == 1, "via lost or duplicated by the re-emit"
    assert (round(float(s_vias[0].position.x_mm), 3),
            round(float(s_vias[0].position.y_mm), 3)) == (4.0, 0.0)
    # The untouched net keeps its copper.
    assert len([t for t in m2.tracks if str(t.net_name) == "T"]) == 1


def test_emit_accepts_model_style_via():
    # _emit_tree's via branch tolerates Point positions exactly like arcs
    # (ADR-0040): both copper shapes emit identical sexpr.
    from kicad_autorouter.board_model.model import Point
    from kicad_autorouter.board_model.model import Via as ModelVia
    from kicad_autorouter.routing.output import Via as OutVia
    from kicad_autorouter.routing.output import apply_routes_to_tree
    from kicad_autorouter.sexpr import SExpr, to_sexpr

    tree = SExpr("kicad_pcb", ())
    out_v = apply_routes_to_tree(tree, [], [OutVia(
        position=(1.5, 2.5), size_mm=0.8, drill_mm=0.4,
        layers=("F.Cu", "B.Cu"), net_name="N")], [])
    model_v = apply_routes_to_tree(tree, [], [ModelVia(
        position=Point(1.5, 2.5), size_mm=0.8, drill_mm=0.4,
        layers=("F.Cu", "B.Cu"), net_name="N")], [])
    assert to_sexpr(model_v) == to_sexpr(out_v)
    at = model_v.find("via").find("at")
    assert (float(at.args[0]), float(at.args[1])) == (1.5, 2.5)

# --- cut_arcs_at_tip_contacts (ADR-0043) -------------------------------
# The s48 shape: an F.Cu arc whose centerline passes under a same-net
# track tip — copper contact without a graph node.

_S48_ARC = Arc((135.0, 119.9), (133.5, 119.9), (128.0, 121.0),
               0.25, "F.Cu", "N")


def _circumcircle(arc):
    (sx, sy), (mx, my), (ex, ey) = arc.start, arc.mid, arc.end
    den = 2.0 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    cx = ((sx ** 2 + sy ** 2) * (my - ey) + (mx ** 2 + my ** 2) * (ey - sy)
          + (ex ** 2 + ey ** 2) * (sy - my)) / den
    cy = ((sx ** 2 + sy ** 2) * (ex - mx) + (mx ** 2 + my ** 2) * (sx - ex)
          + (ex ** 2 + ey ** 2) * (mx - sx)) / den
    return cx, cy, math.hypot(sx - cx, sy - cy)


def test_cut_splits_arc_at_tip_contact():
    # The tip (133.6,119.9) rides the arc's centerline: the arc splits at
    # the projection into two pieces on the same circle, and the track is
    # never touched.
    track = Track((133.6, 119.9), (134.0, 120.5), 0.25, "F.Cu", "N")
    tracks = [track]
    out = cut_arcs_at_tip_contacts(tracks, [_S48_ARC])
    assert len(out) == 2
    assert len(tracks) == 1  # tracks never modified
    cx, cy, r = _circumcircle(_S48_ARC)
    for a in out:
        for p in (a.start, a.mid, a.end):
            # Copper identity: every piece point sits on the original
            # circle (3-decimal emission rounding tolerated).
            assert abs(math.hypot(p[0] - cx, p[1] - cy) - r) < 0.002
    # The pieces chain through the contact and keep the outer ends.
    assert out[0].start == (135.0, 119.9)
    assert out[0].end == out[1].start
    assert out[1].end == (128.0, 121.0)


def test_cut_refusals_keep_arc_whole():
    # Fail-closed refusals, each keeping the arc's single node: a
    # degenerate (collinear) circle, a projection outside the arc's span,
    # and a piece below the minimum arc length.
    degen = Arc((0.0, 0.0), (5.0, 0.0), (10.0, 0.0), 0.25, "F.Cu", "N")
    t_degen = Track((5.0, 0.1), (5.0, 1.0), 0.25, "F.Cu", "N")
    assert len(cut_arcs_at_tip_contacts([t_degen], [degen])) == 1

    cx, cy, r = _circumcircle(_S48_ARC)
    th_s = math.atan2(_S48_ARC.start[1] - cy, _S48_ARC.start[0] - cx)
    for dth in (0.05, -0.001):
        p = (cx + r * math.cos(th_s + dth), cy + r * math.sin(th_s + dth))
        t = Track(p, (p[0] + 0.5, p[1] + 0.5), 0.25, "F.Cu", "N")
        # dth=+0.05: on the circle but angularly past the start — outside
        # the span. dth=-0.001: inside the span, but the first piece is
        # ~0.018mm of arc — under the 0.02mm floor.
        assert len(cut_arcs_at_tip_contacts([t], [_S48_ARC])) == 1


def test_cut_accepts_model_style_arc():
    # Model ArcTrack input (Point-ish .x_mm/.y_mm members) cuts exactly
    # like output-style Arc input; the result is always output-style.
    class _Pt:
        def __init__(self, x, y):
            self.x_mm, self.y_mm = x, y

    class _ModelArc:
        start = _Pt(135.0, 119.9)
        mid = _Pt(133.5, 119.9)
        end = _Pt(128.0, 121.0)
        width_mm = 0.25
        layer = "F.Cu"
        net_name = "N"

    track = Track((133.6, 119.9), (134.0, 120.5), 0.25, "F.Cu", "N")
    out = cut_arcs_at_tip_contacts([track], [_ModelArc()])
    assert len(out) == 2
    assert all(isinstance(a, Arc) for a in out)
