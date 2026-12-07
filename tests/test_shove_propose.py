"""Lift-style shove proposals: vetted relief moves, never committed."""

from dataclasses import replace

import pytest

from kicad_autorouter.board_model import ArcTrack, Point, Track, Via
from kicad_autorouter.routing.shove_propose import _frozen_vertices, propose_shove
from kicad_autorouter.routing.verify import net_copper_islands, net_shorts

from tests.helpers import make_board, make_fp

pytestmark = [pytest.mark.structural, pytest.mark.unit]


def _board_with_gap(gap_mm: float, third_rail: bool = False):
    """Two (or three) parallel F.Cu tracks ``gap_mm`` apart."""
    # Footprint parked far off the tracks: own pads must not touch the
    # copper under test (moving off a pad would sever contact and veto).
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, gap_mm), end=Point(5.0, gap_mm),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    if third_rail:
        tracks.append(
            Track(start=Point(-5.0, -gap_mm), end=Point(5.0, -gap_mm),
                  width_mm=0.25, layer="F.Cu", net_name="N3"))
    return replace(model, tracks=tuple(tracks))


def test_propose_relieve_tight_pair():
    model = _board_with_gap(0.3)
    before = len(net_copper_islands(model, "N1"))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]
    assert p["force_after"] < p["force_before"]
    assert p["friction_mm2"] > 0.0
    assert p["kink_after_deg"] <= 30.0
    assert p["wire_after_mm"] <= p["wire_before_mm"] * 1.10
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before


def test_propose_clean_net_skipped():
    model = _board_with_gap(1.0)
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False
    assert "pressured" in p["reason"]


def test_propose_sandwich_skipped():
    # N1 squeezed from both sides: no single direction relieves it.
    model = _board_with_gap(0.3, third_rail=True)
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False


def test_propose_net_without_tracks_skipped():
    model = make_board([make_fp("U1", "uuid-u1", 0.0, nets=("N1",))])
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False


def test_propose_ignores_arc_chains_but_moves_track_ones():
    # Mixed net: arc elsewhere must not veto a track-chain relief.
    model = _board_with_gap(0.3)
    arc = ArcTrack(start=Point(-50.0, 0.0), mid=Point(-45.0, 0.5),
                   end=Point(-40.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    model = replace(model, arcs=(arc,))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]


def test_propose_skips_secondary_site_when_worst_on_arcs():
    # Deep squeeze on arc copper, shallow one on a movable track: the
    # track relief would grab the wrong section — skip instead.
    model = _board_with_gap(0.3)
    arc = ArcTrack(start=Point(-50.0, 0.0), mid=Point(-45.0, 0.1),
                   end=Point(-40.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    foreign = Track(start=Point(-50.0, 0.1), end=Point(-40.0, 0.1),
                    width_mm=0.25, layer="F.Cu", net_name="N3")
    model = replace(model, arcs=(arc,),
                    tracks=tuple(model.tracks) + (foreign,))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False
    assert "worst pressure outside relief window" in p["reason"]


def test_propose_arc_only_pressure_skipped():
    # Pressure sits on arc copper: v1 reports, never adjusts arcs.
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    arc = ArcTrack(start=Point(-5.0, 0.0), mid=Point(0.0, 0.5),
                   end=Point(5.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    foreign = Track(start=Point(-5.0, 0.3), end=Point(5.0, 0.3),
                    width_mm=0.25, layer="F.Cu", net_name="N2")
    model = replace(model, tracks=(foreign,), arcs=(arc,))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False
    assert "has_arcs" in p["reason"]


def test_frozen_vertices_pin_vias_not_dead_ends():
    # Dead ends in free copper ride the move; anchors freeze.
    model = _board_with_gap(0.3)
    from kicad_autorouter.routing.shove_propose import _chain_tracks
    chains, _ = _chain_tracks(model, "N1")
    assert len(chains) == 1
    assert len(chains[0]["points"]) == 2
    assert _frozen_vertices(model, "N1", chains) == [set()]
    # ...but an end sitting on its own pad stays pinned.
    model = make_board([make_fp("U1", "uuid-u1", -5.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    model = replace(model, tracks=(t1,))
    chains, _ = _chain_tracks(model, "N1")
    frozen = _frozen_vertices(model, "N1", chains)
    assert frozen[0] == {0}


def test_frozen_vertices_pin_via_midpoints():
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(0.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(0.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    via = Via(position=Point(0.0, 0.0), size_mm=0.8, drill_mm=0.4,
              layers=("F.Cu", "B.Cu"), net_name="N1")
    model = replace(model, tracks=(t1, t2), vias=(via,))
    from kicad_autorouter.routing.shove_propose import _chain_tracks
    chains, _ = _chain_tracks(model, "N1")
    assert len(chains) == 1
    assert len(chains[0]["points"]) == 3
    frozen = _frozen_vertices(model, "N1", chains)
    assert frozen[0] == {1}
