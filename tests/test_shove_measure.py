"""Spark instrumentation pins (measurement only, no copper moves)."""

from dataclasses import replace

import pytest

from kicad_autorouter.board_model import ArcTrack, Point, Track, Via
from kicad_autorouter.routing import shove_measure as _sm
from kicad_autorouter.routing.shove_measure import (
    measure_spark,
    order_by_pressure,
    spark_path,
)

from tests.helpers import make_board, make_fp

pytestmark = [pytest.mark.structural, pytest.mark.unit]


def _board_with_parallel_tracks(gap_mm: float):
    """Two F.Cu tracks ``gap_mm`` apart (N1 spark vs N2 neighbor)."""
    model = make_board([make_fp("U1", "uuid-u1", 0.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(-5.0, gap_mm), end=Point(5.0, gap_mm),
               width_mm=0.25, layer="F.Cu", net_name="N2")
    return replace(model, tracks=(t1, t2))


def test_spark_path_flattens_tracks():
    model = _board_with_parallel_tracks(1.0)
    runs = spark_path(model, "N1")
    assert len(runs) == 1
    assert runs[0]["points"] == [(-5.0, 0.0), (5.0, 0.0)]
    assert measure_spark(model, "N1")["n_samples"] > 2


def test_parallel_gap_margin_matches_centerline_math():
    # 1.0mm center gap, 0.125 half-widths each side -> 0.75mm margin.
    model = _board_with_parallel_tracks(1.0)
    rep = measure_spark(model, "N1", clearance_mm=0.2)
    assert rep["min_margin_mm"] == pytest.approx(0.75, abs=0.02)
    assert rep["neighbors"] == []
    assert rep["worst_deficit_mm"] == 0.0
    assert {s.nearest_net for s in rep["samples"]} == {"N2"}


def test_close_neighbor_pressures_and_names_neighbor():
    # 0.3mm center gap -> 0.05mm margin, under the 0.2 rule.
    model = _board_with_parallel_tracks(0.3)
    rep = measure_spark(model, "N1", clearance_mm=0.2)
    assert rep["min_margin_mm"] == pytest.approx(0.05, abs=0.02)
    assert rep["neighbors"] == ["N2"]
    assert rep["pressure_len_mm"] > 0.0
    assert rep["worst_deficit_mm"] == pytest.approx(0.15, abs=0.03)


def test_cross_layer_neighbor_ignored():
    model = _board_with_parallel_tracks(0.3)
    other = replace(model.tracks[1], layer="B.Cu")
    model = replace(model, tracks=(model.tracks[0], other))
    rep = measure_spark(model, "N1", clearance_mm=0.2)
    assert rep["neighbors"] == []
    assert rep["min_margin_mm"] == float("inf")


def test_via_neighbor_registers_kind_and_net():
    model = _board_with_parallel_tracks(5.0)
    via = Via(position=Point(0.0, 0.4), size_mm=0.8, drill_mm=0.4,
              layers=("F.Cu", "B.Cu"), net_name="N3")
    model = replace(model, vias=(via,))
    rep = measure_spark(model, "N1", clearance_mm=0.2)
    assert "N3" in rep["neighbors"]
    kinds = {s.nearest_kind for s in rep["samples"] if s.nearest_net == "N3"}
    assert "via" in kinds


def test_order_by_pressure_worst_first():
    reports = [
        {"net": "A", "min_margin_mm": 0.5, "pressure_len_mm": 0.0, "sharps": 0},
        {"net": "B", "min_margin_mm": 0.05, "pressure_len_mm": 3.0, "sharps": 1},
        {"net": "C", "min_margin_mm": float("inf"), "pressure_len_mm": 0.0, "sharps": 0},
    ]
    assert order_by_pressure(reports) == ["B", "A", "C"]


def _symmetric_squeeze():
    """N1 exactly midway between equal N2/N3 rails: a true margin tie.

    The nearest shape is ambiguous by design — the linear scan breaks it
    by list order (N2 wins). The spatial index must agree, or the relief
    push vector flips and the tent moves the wrong way.
    """
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, 0.45), end=Point(5.0, 0.45),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
        Track(start=Point(-5.0, -0.45), end=Point(5.0, -0.45),
              width_mm=0.25, layer="F.Cu", net_name="N3"),
    ]
    return replace(model, tracks=tuple(tracks))


def _boards_for_parity():
    from tests.test_shove_propose import (
        _board_asymmetric_rails, _board_vbend, _board_with_gap)
    return [
        _board_with_gap(0.3), _board_with_gap(0.3, third_rail=True),
        _board_asymmetric_rails(), _board_vbend(), _symmetric_squeeze(),
    ]


def _full_report(model, net):
    rep = measure_spark(model, net, clearance_mm=0.5)
    return {
        "min": rep["min_margin_mm"], "pressured": rep["n_pressured"],
        "neighbors": rep["neighbors"],
        "worst": rep["worst_deficit_mm"],
        "samples": [(round(s.margin_mm, 9), s.nearest_net, s.nearest_kind,
                     round(s.push_ux, 9), round(s.push_uy, 9))
                    for s in rep["samples"]],
    }


def test_spatial_index_matches_linear_scan_exactly():
    # The index is a performance rewrite: every sample margin, net, kind
    # and push vector must be byte-identical to the linear scan it
    # replaced — including exact ties, which must break first-in-list.
    real = _sm._spark_index
    try:
        for model in _boards_for_parity():
            indexed = _full_report(model, "N1")
            _sm._spark_index = lambda *a, **k: None  # force linear
            linear = _full_report(model, "N1")
            _sm._spark_index = real
            assert indexed == linear
    finally:
        _sm._spark_index = real


def test_index_breaks_margin_tie_first_in_list():
    # Symmetric squeeze: N1 is equidistant to N2 (listed first) and N3.
    # Both the index and the scan must report N2, not an arbitrary winner.
    model = _symmetric_squeeze()
    rep = measure_spark(model, "N1", clearance_mm=0.5)
    near = {s.nearest_net for s in rep["samples"] if s.nearest_net}
    assert near == {"N2"}

