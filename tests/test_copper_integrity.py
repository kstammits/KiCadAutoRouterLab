"""Behavioral coverage for the copper-integrity fixes (ADR-0027).

Two shipped outcomes:

1. Connectivity now measures *real copper contact*. A fillet arc that
   grazes a pad a few microns short is NOT one island, so the same
   strict rule at every adopt/commit site keeps gapped copper from
   being adopted or shipped as "connected."

2. A floating spur — a short signal track that touches no pad/via of
   its own net at either end — is pruned last, island-gated so a prune
   can never disconnect a terminal. Pad-entry connectors (a short
   track ending on a pad) are preserved.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.routing.flow import (  # noqa: E402
    align_copper_joints,
    attach_tht_terminals_to_center,
    close_terminal_gaps,
    prune_floating_stubs,
)
from kicad_autorouter.routing.verify import (  # noqa: E402
    _net_dangling_ends,
    audit_routed_tree,
    net_copper_islands,
    signoff_strip_failed,
)
from kicad_autorouter.sexpr import parse  # noqa: E402

pytestmark = pytest.mark.behavioral


def _tree(segments, pads=None, net="SIG"):
    lines = [
        "(kicad_pcb",
        "  (version 20240101) (generator \"test\")",
        "  (net 0 \"\")",
        "  (net 1 \"%s\")" % net,
    ]
    if pads:
        lines.append("  (footprint \"test:fp\"")
        lines.append("    (layer \"F.Cu\")")
        lines.append("    (at 0 0 0)")
        for (px, py), num in pads:
            lines.append(
                "    (pad \"%s\" smd rect (at %g %g 0)"
                " (size 0.5 0.5) (layers \"F.Cu\") (net \"%s\"))"
                % (num, px, py, net))
        lines.append("  )")
    for (sx, sy), (ex, ey) in segments:
        lines.append(
            "  (segment (start %g %g) (end %g %g)"
            " (width 0.25) (layer \"F.Cu\") (net \"%s\"))"
            % (sx, sy, ex, ey, net))
    lines.append(")")
    return "\n".join(lines)


def test_real_touch_is_one_island():
    # Buffered half-width 0.125mm each side -> 0.25 spacing yields copper
    # polygons exactly tangent (touching). Touch counts as connected.
    m = board_model(parse(_tree([((0, 0), (0.5, 0)), ((0.75, 0), (1.5, 0))])))
    assert len(net_copper_islands(m, "SIG")) == 1


def test_micron_graze_gap_is_split():
    # Buffered-copper gap ~5um (spacing 0.255 vs 2*half=0.25). Past the
    # strict-contact epsilon: real copper does not overlap, so two islands.
    m = board_model(parse(_tree([((0, 0), (0.5, 0)), ((0.755, 0), (1.5, 0))])))
    assert len(net_copper_islands(m, "SIG")) == 2


def test_floating_spur_pruned_pad_connector_kept():
    # Pad1 at (1,2), pad2 at (5,2).
    # Long connector (1,2)..(5,2) joins the pads.
    # Floating spur (3,2)..(3,2.2) touches no pad — must drop.
    # Pad-entry stub (1,2)..(1.2,2) starts on pad1 — must keep.
    segs = [((1, 2), (5, 2)), ((3, 2), (3, 2.2)), ((1, 2), (1.2, 2))]
    pads = [((1, 2), "1"), ((5, 2), "2")]
    tree = parse(_tree(segs, pads=pads))
    m = board_model(tree)
    assert len(m.tracks) == 3
    t2, changed, saved = prune_floating_stubs(tree, None, m, ["SIG"])
    m2 = board_model(t2)
    ends = [(float(tr.start.x_mm), float(tr.start.y_mm),
             float(tr.end.x_mm), float(tr.end.y_mm)) for tr in m2.tracks]
    assert (3.0, 2.0, 3.0, 2.2) not in ends, "floating spur must be pruned"
    assert any(a == 1.0 and c == 1.2 for (a, b, c, d) in ends), (
        "pad-entry connector must survive")
    assert "SIG" in changed
    # Pads remain one island.
    assert len(net_copper_islands(m2, "SIG")) == 1


_THT_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" thru_hole circle (at 10 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG"))
    (pad "2" thru_hole circle (at 20 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG")))
  (segment (start 9.0 10) (end 20 10) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def test_tht_terminal_ending_at_pad_boundary_is_driven_to_center():
    # pad1 center (10,10), r=0.85. The track's free end at (9.0,10) is
    # ~0.15mm outside the pad copper (a graze, like a relief-orphaned THT
    # terminal); pad2's end is already dead-center.
    tree = parse(_THT_BOARD)
    m = board_model(tree)
    before = min(abs(e[0] - 10.0) + abs(e[1] - 10.0)
                 for t in m.tracks for e in
                 ((t.start.x_mm, t.start.y_mm), (t.end.x_mm, t.end.y_mm)))
    assert before > 0.5  # nothing currently reaches pad1's center
    t2, changed, added = attach_tht_terminals_to_center(tree, None, m, ["SIG"])
    m2 = board_model(t2)
    assert "SIG" in changed and added >= 1
    # A feed now reaches pad1 center exactly.
    ends = [e for t in m2.tracks if t.net_name == "SIG"
            for e in ((t.start.x_mm, t.start.y_mm), (t.end.x_mm, t.end.y_mm))]
    assert any(abs(x - 10.0) <= 1e-6 and abs(y - 10.0) <= 1e-6
               for x, y in ends), "THT feed must land on the pad center"
    # Connectivity preserved, nothing shorted.
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_tht_terminal_already_centered_gets_no_feed():
    # Both track ends already land on pad centers -> no feeds added.
    tree = parse(_THT_BOARD.replace("(start 9.0 10)", "(start 10 10)"))
    m = board_model(tree)
    t2, changed, added = attach_tht_terminals_to_center(tree, None, m, ["SIG"])
    assert changed == [] and added == 0
    assert len(m.tracks) == 1 and len(board_model(t2).tracks) == 1


def test_tht_pad_with_landed_and_displaced_endpoint_feeds_displaced():
    # J10.7 relief break, reduced to one pad: one endpoint already lands at
    # the pad center (a stub branch), but relief displaced a second terminal
    # leg to just outside the pad copper. The center landing must NOT
    # suppress the feed for the displaced leg -- the old pad-wide guard did.
    board = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" thru_hole circle (at 10 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG")))
  (segment (start 10 10) (end 13 10) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 9 10) (end 7 10) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""
    tree = parse(board)
    m = board_model(tree)
    t2, changed, added = attach_tht_terminals_to_center(tree, None, m, ["SIG"])
    assert "SIG" in changed and added >= 1
    m2 = board_model(t2)
    ends = [e for t in m2.tracks if t.net_name == "SIG"
            for e in ((t.start.x_mm, t.start.y_mm), (t.end.x_mm, t.end.y_mm))]
    assert any(abs(x - 10.0) <= 1e-6 and abs(y - 10.0) <= 1e-6
               for x, y in ends), "displaced leg must be fed to pad center"
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_tht_pad_with_two_short_legs_on_two_layers_both_fed():
    # Karl's s31 review (2026-12-14): a THT pad carried a landing leg on
    # one layer plus a second leg stopping inside the pad / on its
    # boundary on the other. Feeding only the nearest leg left the second
    # reading as a missed pin. Every free leg attached but short of the
    # barrel now gets its own radial feed to the center; a chain-internal
    # joint near the pad is not a terminal and stays unfed (it is already
    # connected through the chain).
    board = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" thru_hole circle (at 10 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG")))
  (segment (start 9.3 10) (end 10.2 10) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 10.2 10) (end 12 10) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 10.85 10) (end 13 12) (width 0.25) (layer "B.Cu") (net "SIG"))
)
"""
    tree = parse(board)
    m = board_model(tree)
    t2, changed, added = attach_tht_terminals_to_center(tree, None, m, ["SIG"])
    assert "SIG" in changed and added == 2, (
        "both short legs fed; the (10.2,10) chain joint must NOT be fed")
    m2 = board_model(t2)
    assert len(m2.tracks) == 5  # 3 original + 2 radial feeds
    # Both feeds land exactly on the barrel center, one per layer.
    fed = {str(t.layer) for t in m2.tracks
           if abs(t.end.x_mm - 10.0) <= 1e-6
           and abs(t.end.y_mm - 10.0) <= 1e-6}
    assert fed == {"F.Cu", "B.Cu"}
    # Both feeds terminate at the shared barrel center: connectivity holds.
    assert len(net_copper_islands(m2, "SIG")) == 1


def _chain_tree(segments, pads, net="SIG"):
    """Tree with a chain of segments plus pads at the given positions."""
    lines = [
        "(kicad_pcb",
        "  (version 20240101) (generator \"test\")",
        "  (net 0 \"\")",
        "  (net 1 \"%s\")" % net,
        "  (footprint \"test:fp\"",
        "    (layer \"F.Cu\")",
        "    (at 0 0 0)",
    ]
    for (px, py), num in pads:
        lines.append(
            "    (pad \"%s\" smd rect (at %g %g 0)"
            " (size 0.5 0.5) (layers \"F.Cu\") (net \"%s\"))"
            % (num, px, py, net))
    lines.append("  )")
    for (sx, sy), (ex, ey) in segments:
        lines.append(
            "  (segment (start %g %g) (end %g %g)"
            " (width 0.25) (layer \"F.Cu\") (net \"%s\"))"
            % (sx, sy, ex, ey, net))
    lines.append(")")
    return parse("\n".join(lines))


def test_stub_prune_keeps_connected_fan_together():
    # A relief-like fan of sub-stub tracks chained pad-to-pad. Every
    # interior joint is shared with a neighbour, so dropping any of them
    # would strand dangling ends. Stub prune must keep the whole chain.
    segs = [((0, 0), (0.2, 0)), ((0.2, 0), (0.4, 0)), ((0.4, 0), (0.6, 0)),
            ((0.6, 0), (0.8, 0)), ((0.8, 0), (1.0, 0))]
    pads = [((0, 0), "1"), ((1.0, 0), "2")]
    tree = _chain_tree(segs, pads)
    m = board_model(tree)
    assert len(m.tracks) == 5
    t2, changed, saved = prune_floating_stubs(tree, None, m, ["SIG"])
    m2 = board_model(t2)
    assert len(m2.tracks) == 5, (
        "stub prune must not break a connected fan into dangling ends")
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_stub_prune_still_drops_true_floating_stub():
    # Same chain, but a short spur sticks off a joint with a dead end.
    # The spur must still be pruned; the chain stays intact.
    segs = [((0, 0), (0.2, 0)), ((0.2, 0), (0.4, 0)), ((0.4, 0), (0.6, 0)),
            ((0.6, 0), (0.8, 0)), ((0.8, 0), (1.0, 0)),
            ((0.4, 0), (0.4, 0.2))]
    pads = [((0, 0), "1"), ((1.0, 0), "2")]
    tree = _chain_tree(segs, pads)
    m = board_model(tree)
    assert len(m.tracks) == 6
    t2, changed, saved = prune_floating_stubs(tree, None, m, ["SIG"])
    m2 = board_model(t2)
    assert len(m2.tracks) == 5, "the floating spur must be pruned"
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_audit_flags_centerline_gap_as_dangling():
    # A track ending mid-air (no pad, no via, no neighbour) is not
    # continuous. The cap-buffered island predicate bridges such gaps,
    # so only the dangling-end audit catches it.
    tree = _chain_tree([((0, 0), (0.5, 0))], [], net="GAP")
    m = board_model(tree)
    audit = audit_routed_tree(tree, {"GAP": object()})
    assert "GAP" in audit["failed_reasons"]
    assert audit["copper_dangling"]["GAP"] == 2


def test_smd_graze_endpoint_is_fed_onto_pad_copper():
    # Two SMD pads; a track lands on pad1 but stops 0.35mm short of pad2's
    # copper -- a relief-style graze the THT-only attach stage never closed.
    # The terminal pass feeds the graze back onto pad2's copper.
    tree = parse(_tree([((5, 5), (9.4, 5))],
                       pads=[((5, 5), "1"), ((10, 5), "2")]))
    m = board_model(tree)
    assert len(net_copper_islands(m, "SIG")) == 2
    t2, changed, added = close_terminal_gaps(tree, None, m, ["SIG"])
    assert "SIG" in changed and added >= 1
    m2 = board_model(t2)
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_joint_void_is_bridged_with_one_feed():
    # pad1 -- track -- [0.3mm void] -- track -- pad2: a relief-style joint
    # void between two legs of the same net. The pass bridges it with exactly
    # one feed, not one per leg.
    tree = parse(_tree([((0, 0), (4.85, 0)), ((5.15, 0), (10, 0))],
                       pads=[((0, 0), "1"), ((10, 0), "2")]))
    m = board_model(tree)
    assert len(net_copper_islands(m, "SIG")) == 2
    t2, changed, added = close_terminal_gaps(tree, None, m, ["SIG"])
    assert "SIG" in changed and added == 1
    m2 = board_model(t2)
    assert len(net_copper_islands(m2, "SIG")) == 1
    assert len(m2.tracks) == 3


def test_attached_net_gets_no_terminal_feeds():
    # Both track ends already land on pad copper -> nothing to close.
    tree = parse(_tree([((5, 5), (10, 5))],
                       pads=[((5, 5), "1"), ((10, 5), "2")]))
    m = board_model(tree)
    t2, changed, added = close_terminal_gaps(tree, None, m, ["SIG"])
    assert changed == [] and added == 0
    assert len(board_model(t2).tracks) == len(m.tracks)


# ---------------------------------------------------------------------------
# Joint hygiene (ADR-0039): every same-net joint on shipped copper is a
# real graph node — rests split at their tip, off-center THT landings
# driven to the barrel, sub-grid ends coalesced — each gated so a dirty
# net keeps its input copper.
# ---------------------------------------------------------------------------

_THT_OFFCENTER_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" thru_hole circle (at 10 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG")))
  (segment (start 0 10) (end 10.05 10) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 0 11) (end 10.4 10.2) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def _endpoints(m, net=None):
    return [p
            for t in m.tracks if net is None or str(t.net_name) == net
            for p in ((round(float(t.start.x_mm), 3),
                       round(float(t.start.y_mm), 3)),
                      (round(float(t.end.x_mm), 3),
                       round(float(t.end.y_mm), 3)))]


def _graph_reach(m, from_key):
    """pcbnew-style connectivity: exact shared vertices only, no copper
    overlap merging. A tip resting mid-span is a break to this graph."""
    def key(p):
        if hasattr(p, "x_mm"):
            return (round(float(p.x_mm), 3), round(float(p.y_mm), 3))
        return (round(float(p[0]), 3), round(float(p[1]), 3))
    adj = {}
    for t in m.tracks:
        a, b = key(t.start), key(t.end)
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    for a in m.arcs:
        s, e = key(a.start), key(a.end)
        adj.setdefault(s, set()).add(e)
        adj.setdefault(e, set()).add(s)
    for fp in m.footprints:
        for pad in fp.pads:
            adj.setdefault(key((pad.position.x_mm, pad.position.y_mm)),
                           set())
    seen, stack = {from_key}, [from_key]
    while stack:
        cur = stack.pop()
        for nxt in adj.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def test_rest_split_creates_shared_vertex():
    # Spoke tip (5,0) rests inside the trunk span (0,0)-(10,0): copper
    # contact, but no node — the dangling audit and pcbnew's graph both
    # read the tip as an unterminated stub. The split makes the vertex
    # exact and copper-identical.
    tree = parse(_tree([((0, 0), (10, 0)), ((5, 0), (5, 2))], net="SIG"))
    m = board_model(tree)
    assert len(m.tracks) == 2
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["splits"] == 1 and report["rests_remaining"] == 0
    m2 = board_model(out)
    assert len(m2.tracks) == 3
    assert sum(1 for p in _endpoints(m2) if p == (5.0, 0.0)) == 3
    # Copper identity: the two halves still span 0..10 on y=0 (plus the
    # spoke's own start at (5,0)).
    spans = sorted((p[0], p[1]) for p in _endpoints(m2) if p[1] == 0.0)
    assert spans == [(0.0, 0.0), (5.0, 0.0), (5.0, 0.0), (5.0, 0.0),
                     (10.0, 0.0)]


def test_arc_tip_rest_splits_trunk():
    # The s32 survivor shape: an F.Cu arc tip resting mid-span on a
    # chord. The chord splits at the tip; the arc itself never moves.
    board = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "SIG"))
  (arc (start 5 0) (mid 6.2 0.6) (end 7 2) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""
    tree = parse(board)
    m = board_model(tree)
    assert len(m.arcs) == 1
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["splits"] == 1 and report["rests_remaining"] == 0
    m2 = board_model(out)
    assert len(m2.tracks) == 2 and len(m2.arcs) == 1
    # The two trunk halves share the tip vertex (the arc tip itself is
    # arc geometry, not a track endpoint).
    assert sum(1 for p in _endpoints(m2) if p == (5.0, 0.0)) == 2
    a = m2.arcs[0]
    assert (round(float(a.start.x_mm), 3), round(float(a.start.y_mm), 3)) \
        == (5.0, 0.0)  # the arc is untouched


def test_tht_landings_driven_to_pad_center():
    # The C1 shape: two track ends land inside the THT pad's copper but
    # off center (0.05 and ~0.45 from the barrel). Both are driven to the
    # exact center, so the pad's legs coalesce onto the barrel.
    tree = parse(_THT_OFFCENTER_BOARD)
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["driven"] == 2
    assert report["tht_off_center_remaining"] == 0
    m2 = board_model(out)
    ends = _endpoints(m2)
    assert ends.count((10.0, 10.0)) == 2  # both legs land on the barrel
    assert len(net_copper_islands(m2, "SIG")) == 1


def test_attach_fed_landing_is_not_redriven():
    # Feed guard: the attach stage (ADR-0028) already fed a boundary leg
    # to the center. The hygiene pass must not re-drive the pad's other
    # ends there — that would only duplicate the feed's copper.
    board = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" thru_hole circle (at 10 10 0) (size 1.7 1.7) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net "SIG")))
  (segment (start 5 10) (end 9.15 10) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 9.15 10) (end 10 10) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""
    tree = parse(board)
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == []
    assert report["driven"] == 0
    m2 = board_model(out)
    ends = _endpoints(m2)
    assert (9.15, 10.0) in ends        # the leg still stops at the boundary
    assert (5.0, 10.0) in ends         # and was not stretched to center


def test_subgrid_ends_coalesce():
    # Two same-net ends 0.098mm apart (not coincident, star cluster):
    # they coalesce onto the deterministic representative, so the pair
    # ships a shared node instead of a sub-cell overlap.
    tree = parse(_tree([((0, 0), (5, 0)), ((0, 1), (5.09, 0.04))],
                       net="SIG"))
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["snapped"] == 1
    assert report["near_pairs_remaining"] == 0
    m2 = board_model(out)
    ends = _endpoints(m2)
    assert ends.count((5.0, 0.0)) == 2  # both tracks now end on one vertex


def test_chained_cluster_is_left_alone():
    # Star-only scope: A-B 0.141, B-C 0.141 chain (A-C 0.283 — over the
    # band). Coalescing would move an end farther than a sub-grid nudge
    # allows (that is fan collapse, deliberately out of scope), so the
    # cluster keeps its geometry.
    tree = parse(_tree([((0, 0), (5, 0)),
                        ((0, 1), (5.14, 0.02)),
                        ((0, 2), (5.28, 0.04))], net="SIG"))
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == []
    assert report["snapped"] == 0
    m2 = board_model(out)
    ends = sorted(_endpoints(m2))
    assert (5.14, 0.02) in ends and (5.28, 0.04) in ends  # untouched


def test_dirty_net_keeps_input_copper(monkeypatch):
    # The gate: a net whose candidate shorts keeps its input copper.
    # The census still reports what remains (the rest stays resting).
    import kicad_autorouter.routing.verify as verify
    monkeypatch.setattr(verify, "net_shorts",
                        lambda model, net: [{"fake": True}])
    tree = parse(_tree([((0, 0), (10, 0)), ((5, 0), (5, 2))], net="SIG"))
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == []
    assert report["rejected"] == ["SIG"]
    assert report["rests_remaining"] == 1   # the rest was not fixed
    m2 = board_model(out)
    assert len(m2.tracks) == 2              # copper untouched


def test_graph_connectivity_matches_copper_after_hygiene():
    # The ADR-0039 contract: after the pass, a pcbnew-style graph over
    # exact shared vertices reaches every pad — the graph and the copper
    # island audit agree. Before the pass they disagree: the resting tip
    # is a break to the graph while the copper touches.
    tree = parse(_tree([((0, 0), (10, 0)), ((5, 0), (5, 2))],
                       pads=[((0, 0), "1"), ((10, 0), "2")], net="SIG"))
    m = board_model(tree)
    assert len(net_copper_islands(m, "SIG")) == 1  # copper touches...
    assert (5.0, 2.0) not in _graph_reach(m, (0.0, 0.0))  # ...graph breaks
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    m2 = board_model(out)
    assert len(net_copper_islands(m2, "SIG")) == 1  # the two agree now
    reach = _graph_reach(m2, (0.0, 0.0))
    assert (5.0, 2.0) in reach and (10.0, 0.0) in reach


# --- Arc-tip cuts and dangling-tip snaps (ADR-0043) ---------------------
# A free tip — sharing no vertex, landing on no own-terminal copper —
# that already overlaps same-net copper is a dangling end to the graph
# audit even though the copper touches. The hygiene pass fixes it two
# ways: cut the arc where a tip rides its centerline, and retarget a
# free tip onto the shared vertex it already overlaps.


_S48_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" smd rect (at 136 119.9 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "2" smd rect (at 128 121 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "3" smd rect (at 132 120.5 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG")))
  (segment (start 136 119.9) (end 135 119.9) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 133.6 119.9) (end 133 120.5) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 133 120.5) (end 132 120.5) (width 0.25) (layer "F.Cu") (net "SIG"))
  (arc (start 135 119.9) (mid 133.5 119.9) (end 128 121) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def test_arc_tip_contact_cut_makes_vertex():
    # The s48 shape: a track tip (133.6,119.9) rides the arc's centerline
    # 4um off its nearest endpoint — copper contact, no node, dangling.
    # The pass cuts the arc at the contact and snaps the tip onto the cut
    # vertex; the net ships graph-clean with the same copper curve.
    m = board_model(parse(_S48_BOARD))
    assert _net_dangling_ends(m, {"SIG"}, {}) == {"SIG": [(133.6, 119.9)]}
    assert len(net_copper_islands(m, "SIG")) == 1  # copper already touched
    out, changed, report = align_copper_joints(
        parse(_S48_BOARD), None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["arc_cuts"] == 1 and report["tip_snaps"] == 1
    assert report["splits"] == 0
    m2 = board_model(out)
    assert len(m2.arcs) == 2  # the arc was cut, not moved
    assert _net_dangling_ends(m2, {"SIG"}, {}) == {}
    assert len(net_copper_islands(m2, "SIG")) == 1


_S38_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" smd rect (at 136 92 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "2" smd rect (at 138 91.5 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "3" smd rect (at 137.9 92.6 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG")))
  (segment (start 136 92) (end 137.1 92.6) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 137.1 92.6) (end 138 91.5) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 137.3 92.6) (end 137.9 92.6) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def test_free_tip_snaps_across_snap_band():
    # The s38 shape: a stub tip 0.2mm from a shared vertex — past the
    # sub-grid snap band, so pass (3) leaves it, but its copper overlaps
    # the vertex's. The dangling-tip snap retargets it; the vertex side
    # never moves.
    tree = parse(_S38_BOARD)
    m = board_model(tree)
    assert _net_dangling_ends(m, {"SIG"}, {}) == {"SIG": [(137.3, 92.6)]}
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["tip_snaps"] == 1 and report["snapped"] == 0
    m2 = board_model(out)
    assert _net_dangling_ends(m2, {"SIG"}, {}) == {}
    assert len(net_copper_islands(m2, "SIG")) == 1
    ends = _endpoints(m2)
    assert (137.1, 92.6) in ends          # the stub tip retargeted
    assert (137.3, 92.6) not in ends      # the free tip is gone
    assert ends.count((137.9, 92.6)) == 1  # its pad end never moved


def test_snap_never_targets_its_own_end():
    # The real s38 shape: a 0.1 mm stub whose start coincides with an
    # arc tip (arc-anchored, so pass 3 skips the cluster) and whose free
    # tip overlaps an external vertex 0.2 mm away — while its OWN other
    # end is a shared vertex only 0.1 mm away. Snapping onto the own end
    # would collapse the stub and leave the arc tip dangling; the
    # exclusion makes the snap take the external vertex instead.
    board = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" smd rect (at 131.5 105.5 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "2" smd rect (at 136 92 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "3" smd rect (at 138 91.5 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG")))
  (segment (start 136 92) (end 137.1 92.6) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 137.1 92.6) (end 138 91.5) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 137.3 92.7) (end 137.3 92.6) (width 0.25) (layer "F.Cu") (net "SIG"))
  (arc (start 131.5 105.5) (mid 138.1 105.0) (end 137.3 92.7) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""
    tree = parse(board)
    m = board_model(tree)
    assert _net_dangling_ends(m, {"SIG"}, {}) == {"SIG": [(137.3, 92.6)]}
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["tip_snaps"] == 1 and report["snapped"] == 0
    assert report["dropped"] == 0  # the stub survives
    m2 = board_model(out)
    assert _net_dangling_ends(m2, {"SIG"}, {}) == {}
    assert len(m2.arcs) == 1  # the arc is untouched
    ends = _endpoints(m2)
    assert (137.1, 92.6) in ends        # snapped onto the external vertex
    assert (137.3, 92.6) not in ends    # the free tip is gone


def test_snap_without_dangling_reduction_is_rejected(monkeypatch):
    # The fail-closed gate: a snap that does not actually shrink the
    # net's dangling set keeps the input copper.
    import kicad_autorouter.routing.verify as verify
    monkeypatch.setattr(verify, "_net_dangling_ends",
                        lambda model, nets, zones: {})
    tree = parse(_S38_BOARD)
    m = board_model(tree)
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == []
    assert report["rejected"] == ["SIG"]
    m2 = board_model(out)
    ends = _endpoints(m2)
    assert (137.3, 92.6) in ends  # the free tip was not moved


# --- Near-miss rests (shaper-leak class) ---------------------------------
# A tip the shaper left off a span's centerline but still within copper
# overlap. The exact-contact split (defect 1) skips it (dev > eps) and the
# shared-vertex snap (3.5) finds no vertex mid-span, so the old pass shipped
# it dangling. The near-miss rest (3.6) splits the spanned track at the tip's
# projection (copper-identical) and drives the tip onto it — same gates as
# every move, so a wedged tip that would squeeze fails closed and keeps its
# input copper.


_NEARMISS_REST_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" smd rect (at 0 0 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "2" smd rect (at 10 0 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "3" smd rect (at 5 2 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG")))
  (segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 5 2) (end 5 0.1) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def test_near_miss_rest_splits_span_and_drives_tip():
    # The s40/s61 shape: the spoke tip (5,0.1) rests 0.1mm off the trunk's
    # centerline — copper overlaps (half-widths sum 0.25) but no vertex
    # exists, so the graph audit reads the tip as a dangling stub. The
    # near-miss rest splits the trunk at the projection (5,0) and drives the
    # tip onto it; the net ships graph-clean with the same copper.
    tree = parse(_NEARMISS_REST_BOARD)
    m = board_model(tree)
    assert _net_dangling_ends(m, {"SIG"}, {}) == {"SIG": [(5.0, 0.1)]}
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"]
    assert report["tip_snaps"] == 1 and report["splits"] == 0
    m2 = board_model(out)
    assert _net_dangling_ends(m2, {"SIG"}, {}) == {}
    assert len(net_copper_islands(m2, "SIG")) == 1
    assert len(m2.tracks) == 3  # trunk split into two halves + the spoke
    ends = _endpoints(m2)
    assert ends.count((5.0, 0.0)) == 3  # the driven tip is now a real node
    # The spoke now reaches the trunk through the shared vertex.
    reach = _graph_reach(m2, (5.0, 2.0))
    assert (5.0, 0.0) in reach
    assert (0.0, 0.0) in reach and (10.0, 0.0) in reach


# The s40 shape: straight_merge builds a rest whose target chord the
# coalesce sub-pass of the SAME align_copper_joints call then nudges
# (sub-grid, ≤0.15 mm) — the span's ends are in `moves` when (3.6) scans.
# The old in-flux skip refused the only eligible rest target and the tip
# shipped dangling; (3.6) must instead project onto the span's POST-MOVE
# geometry (a raw-geometry projection lands the tip ~0.03 mm off the moved
# chord — contact inexact, still dangling) and let the rebuild apply moves
# and splits together.


_NEARMISS_INFLUX_BOARD = """\
(kicad_pcb
  (version 20240101) (generator "test")
  (net 0 "")
  (net 1 "SIG")
  (footprint "test:fp"
    (layer "F.Cu") (at 0 0 0)
    (pad "1" smd rect (at 0 0 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "2" smd rect (at 10 0 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "3" smd rect (at 5 2 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG"))
    (pad "4" smd rect (at 0 1 0) (size 0.5 0.5) (layers "F.Cu") (net "SIG")))
  (segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start -0.1 -0.05) (end 0 1) (width 0.25) (layer "F.Cu") (net "SIG"))
  (segment (start 5 2) (end 5 0.1) (width 0.25) (layer "F.Cu") (net "SIG"))
)
"""


def test_near_miss_rest_targets_influx_span_post_move():
    # Trunk (0,0)->(10,0); its start clusters with the leg's start
    # (-0.1,-0.05) inside the 0.15 snap band, so coalesce drives the trunk
    # start to (-0.1,-0.05) — the trunk is in flux when (3.6) scans. The
    # spoke tip (5,0.1) rests ~0.12 mm off the MOVED chord (raw-geometry
    # projection would differ): the rest must still fire, on post-move
    # geometry, and the net ships graph-clean.
    tree = parse(_NEARMISS_INFLUX_BOARD)
    m = board_model(tree)
    assert _net_dangling_ends(m, {"SIG"}, {}) == {"SIG": [(5.0, 0.1)]}
    out, changed, report = align_copper_joints(tree, None, m, ["SIG"])
    assert changed == ["SIG"], report.get("rejected")
    assert report["tip_snaps"] == 1          # the rest fired despite flux
    assert report["snapped"] == 1            # coalesce moved the trunk start
    assert report["rejected"] == []
    m2 = board_model(out)
    assert _net_dangling_ends(m2, {"SIG"}, {}) == {}
    assert len(net_copper_islands(m2, "SIG")) == 1
    assert len(m2.tracks) == 4  # trunk split in two halves + leg + spoke
    ends = _endpoints(m2)
    # The driven tip is a real node: three endpoints share its vertex,
    # within rounding of the post-move projection (~5.0, -0.025).
    node = min(set(ends), key=lambda p: math.hypot(p[0] - 5.0, p[1] + 0.025))
    assert math.hypot(node[0] - 5.0, node[1] + 0.025) < 0.01
    assert ends.count(node) == 3
    reach = _graph_reach(m2, (5.0, 2.0))
    assert node in reach
    assert (10.0, 0.0) in reach and (-0.1, -0.05) in reach


def _signoff_strip_tree():
    """GOOD (pad-track-pad, clean) plus BAD and SPLICE (stub + via each).

    BAD/SPLICE carry the copper the strip must remove; GOOD's endpoints
    land on pads so the post-strip re-audit is clean by construction.
    """
    lines = [
        "(kicad_pcb",
        '  (version 20240101) (generator "test")',
        '  (net 0 "")',
        '  (net 1 "GOOD")',
        '  (net 2 "BAD")',
        '  (net 3 "SPLICE")',
        '  (footprint "test:fp1" (layer "F.Cu") (at 0 0 0)',
        '    (pad "1" smd rect (at 0 0 0) (size 0.5 0.5)'
        ' (layers "F.Cu") (net "GOOD"))',
        '    (pad "2" smd rect (at 2 0 0) (size 0.5 0.5)'
        ' (layers "F.Cu") (net "GOOD")))',
        '  (footprint "test:fp2" (layer "F.Cu") (at 0 0 0)',
        '    (pad "1" smd rect (at 0 5 0) (size 0.5 0.5)'
        ' (layers "F.Cu") (net "BAD")))',
        '  (footprint "test:fp3" (layer "F.Cu") (at 0 0 0)',
        '    (pad "1" smd rect (at 0 10 0) (size 0.5 0.5)'
        ' (layers "F.Cu") (net "SPLICE")))',
        '  (segment (start 0 0) (end 2 0) (width 0.25)'
        ' (layer "F.Cu") (net "GOOD"))',
        '  (segment (start 0 5) (end 1 5) (width 0.25)'
        ' (layer "F.Cu") (net "BAD"))',
        '  (segment (start 0 10) (end 1 10) (width 0.25)'
        ' (layer "F.Cu") (net "SPLICE"))',
        '  (via (at 1 5) (size 0.8) (drill 0.4)'
        ' (layers "F.Cu" "B.Cu") (net "BAD"))',
        '  (via (at 1 10) (size 0.8) (drill 0.4)'
        ' (layers "F.Cu" "B.Cu") (net "SPLICE"))',
        ")",
    ]
    return "\n".join(lines)


def test_signoff_strips_failed_net_copper_before_ship():
    """Sign-off enforcement: a failed net's copper never ships.

    The 80-run jitter sweep (docs/reports/jitter-sweep-failure-inventory.md)
    traced every via_dangling/track_dangling/clearance finding to
    failed-net residue — tube111 s31 shipped 15 GND vias for a net that
    had failed, and even a detected short (C1InCVLED) shipped. Sign-off
    now rips every failed net's copper: both audit verdicts (short here)
    and router verdicts whose residue the audit never flagged (SPLICE —
    the GND splice pattern). Pours/zones and pads are untouched; the
    stripped tree re-audits clean; the attempt is on record through
    failed_reasons / stripped_nets / the routed snapshot only.
    """
    from kicad_autorouter.routing.result import RoutingResult

    tree = parse(_signoff_strip_tree())
    result = RoutingResult(
        tracks_added=3, vias_added=2, nets_routed=2, nets_failed=1,
        drc_clean=False, drc_violations=0,
        pcb_tree=tree,
        net_routes={"GOOD": object(), "BAD": object(),
                    "SPLICE": object()},
        failed_reasons={"SPLICE": "SPLICE piecemeal splice disconnected: "
                                  "2 terminal(s) outside routed copper"},
    )
    info = {"stage_trees": {"routed": tree, "polished": tree}}
    audit = {
        "failed_reasons": {"BAD": "BAD copper touches GND on the final "
                                  "board — routed net must not short"},
        "connectivity_splits": {}, "copper_shorts": {}, "copper_edge": {},
    }
    out = signoff_strip_failed(result, info, audit)

    shipped = board_model(out.pcb_tree)
    # No copper of any failed net ships — audit-flagged (BAD) or
    # router-failed residue (SPLICE), tracks, vias, all of it.
    assert [t for t in shipped.tracks
            if t.net_name in ("BAD", "SPLICE")] == []
    assert [v for v in shipped.vias if v.net_name in ("BAD", "SPLICE")] == []
    # The healthy net's copper ships intact; pads are never copper.
    assert len([t for t in shipped.tracks if t.net_name == "GOOD"]) == 1
    assert len(shipped.footprints) == 3
    # No in-memory route outlives its copper.
    assert set(out.net_routes) == {"GOOD"}
    # Counting: BAD loses routed credit; SPLICE was never credited.
    assert out.nets_routed == 1 and out.nets_failed == 2
    # The attempt is on record, not on the board.
    assert set(info["stripped_nets"]) == {"BAD", "SPLICE"}
    assert set(out.failed_reasons) == {"BAD", "SPLICE"}
    assert info["post_strip_audit"]["failed_reasons"] == {}
    # The review copy (routed snapshot) keeps the attempt; the polished
    # snapshot is refreshed to the tree that actually ships.
    assert info["stage_trees"]["routed"] is tree
    assert info["stage_trees"]["polished"] is out.pcb_tree
