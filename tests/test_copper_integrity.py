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

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.routing.flow import (  # noqa: E402
    attach_tht_terminals_to_center,
    close_terminal_gaps,
    prune_floating_stubs,
)
from kicad_autorouter.routing.verify import (  # noqa: E402
    audit_routed_tree,
    net_copper_islands,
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
