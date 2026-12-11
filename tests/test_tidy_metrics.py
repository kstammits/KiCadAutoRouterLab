"""Tidy-success metric floats: bounds, symmetry, monotonicity, gates."""

from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

from kicad_autorouter.board_model import Point, SilkLabel
from kicad_autorouter.board_model.model import BoardRegion
from kicad_autorouter.placement.tidy_metrics import (
    density_metrics,
    grid_scores,
    orientation_rows,
    orientation_score,
    tidy_summary,
)

from .helpers import make_board, make_fp


def _lab(text: str) -> SilkLabel:
    return SilkLabel(
        text=text,
        local_x_mm=0.0,
        local_y_mm=0.0,
        local_angle_deg=0.0,
        layer="F.SilkS",
        size_mm=(1.0, 1.0),
        thickness_mm=0.15,
        uuid=f"{text}-label",
    )


def _fp(ref: str, x: float, y: float = 0.0, ang: float = 0.0, **kw):
    return replace(make_fp(ref, f"u-{ref}", x, y, **kw),
                   angle_deg=ang, label=_lab(ref))


def _region(idx_half: float, uuid: str = "r0") -> BoardRegion:
    h = idx_half
    pts = (Point(-h, -h), Point(h, -h), Point(h, h), Point(-h, h))
    return BoardRegion(uuid=uuid, polygon=pts, bbox=(-h, h, -h, h))


def _regions_two() -> tuple:
    """Two side-by-side square regions (halves 12, centers -20 and +20)."""
    def sq(cx: float, h: float, uuid: str) -> BoardRegion:
        pts = (Point(cx - h, -h), Point(cx + h, -h),
               Point(cx + h, h), Point(cx - h, h))
        return BoardRegion(uuid=uuid, polygon=pts,
                           bbox=(cx - h, cx + h, -h, h))
    return (sq(-20.0, 12.0, "r0"), sq(20.0, 12.0, "r1"))


def _in_regions(model, mapping):
    return replace(model, footprint_region=mapping)


# --- orientation ---

def test_compass_modes_are_all_straight():
    m = make_board([_fp("A", 0, 0, 0.0), _fp("B", 5, 0, 90.0),
                    _fp("C", 10, 0, 180.0), _fp("D", 15, 0, -90.0)])
    assert orientation_score(m) == pytest.approx(1.0)


def test_45_deg_is_zero_and_symmetric():
    m = make_board([_fp("A", 0, 0, 45.0), _fp("B", 5, 0, -45.0),
                    _fp("C", 10, 0, 135.0)])
    assert orientation_score(m) == pytest.approx(0.0)
    rows = orientation_rows(m)
    assert all(r["axis_err_deg"] == pytest.approx(45.0) for r in rows)


def test_orientation_score_is_monotone_in_axis_error():
    straight = make_board([_fp("A", 0), _fp("B", 5), _fp("C", 10)])
    tilted = make_board([_fp("A", 0, 0, 5.0), _fp("B", 5, 0, 5.0),
                         _fp("C", 10, 0, 5.0)])
    worse = make_board([_fp("A", 0, 0, 30.0), _fp("B", 5, 0, 30.0),
                        _fp("C", 10, 0, 30.0)])
    assert orientation_score(straight) > orientation_score(tilted) \
        > orientation_score(worse)


def test_locked_parts_do_not_pad_the_score():
    # One tilted movable + many straight locked: the movable-only score
    # must read the tilt, not be diluted toward the filed baseline.
    m = make_board([_fp("A", 0, 0, 45.0),
                    _fp("B", 5, 0, 0.0), _fp("C", 10, 0, 0.0),
                    _fp("D", 15, 0, 0.0)])
    m = replace(m, footprints=tuple(
        replace(fp, locked=True) if fp.ref in "BCD" else fp
        for fp in m.footprints))
    assert orientation_score(m) == pytest.approx(0.0)


# --- grid ---

def test_uniform_row_scores_one_and_its_transpose_zero():
    m = make_board([_fp("A", 0), _fp("B", 5), _fp("C", 10), _fp("D", 15)])
    s = grid_scores(m)
    assert s["m_row"] == pytest.approx(1.0)
    assert s["m_col"] == pytest.approx(0.0)
    assert s["m_row_coverage"] == pytest.approx(1.0)


def test_uniform_column_scores_one_and_its_transpose_zero():
    m = make_board([_fp("A", 0, 0), _fp("B", 0, 5),
                    _fp("C", 0, 10), _fp("D", 0, 15)])
    s = grid_scores(m)
    assert s["m_col"] == pytest.approx(1.0)
    assert s["m_row"] == pytest.approx(0.0)


def test_uneven_pitch_scores_below_even_pitch():
    even = make_board([_fp("A", 0), _fp("B", 5), _fp("C", 10), _fp("D", 15)])
    lumpy = make_board([_fp("A", 0), _fp("B", 2),
                        _fp("C", 11), _fp("D", 13)])
    assert grid_scores(even)["m_row"] > grid_scores(lumpy)["m_row"]


def test_row_gate_needs_three_members():
    m = make_board([_fp("A", 0), _fp("B", 5)])
    assert grid_scores(m)["m_row"] == pytest.approx(0.0)


def test_band_split_breaks_long_rows():
    # Two rows 10 mm apart (band tolerance 3): each 3-member row is
    # detected on its own; no cross-band chain.
    m = make_board([_fp("A", 0, 0), _fp("B", 5, 0), _fp("C", 10, 0),
                    _fp("D", 0, 10), _fp("E", 5, 10), _fp("F", 10, 10)])
    s = grid_scores(m)
    assert s["m_row_detected"] == 2
    assert s["m_row"] == pytest.approx(1.0)


def test_layers_never_share_a_row():
    # The F pair alone is a 2-member chain — below the 3-member row
    # gate — so a layer-mixed line detects nothing.
    m = make_board([_fp("A", 0, 0, layer="F.Cu"),
                    _fp("B", 5, 0, layer="F.Cu"),
                    _fp("C", 10, 0, layer="B.Cu")])
    s = grid_scores(m)
    assert s["m_row_detected"] == 0
    assert s["m_row"] == pytest.approx(0.0)


# --- density: fill ---

def test_fill_grows_when_the_board_shrinks():
    fps = [_fp("A", -5, -5), _fp("B", 5, 5)]
    big = make_board(fps, regions=[_region(20.0)])
    small = make_board(fps, regions=[_region(10.0)])
    assert density_metrics(small)["fill"] > density_metrics(big)["fill"]


def test_density_floats_stay_bounded():
    m = make_board([_fp("A", 0), _fp("B", 6)], regions=[_region(1.0)])
    d = density_metrics(m)
    assert 0.0 <= d["fill"] <= 1.0
    assert 0.0 <= d["m_gap"] <= 1.0


# --- density: m_gap (clearance uniformity) ---

def test_uniform_gaps_score_one():
    # Courtyards 3 mm wide at pitch 6: every nearest-neighbor edge gap
    # is exactly 3.0 — zero dispersion.
    m = make_board([_fp("A", -9), _fp("B", -3), _fp("C", 3), _fp("D", 9)],
                   regions=[_region(12.0)])
    assert density_metrics(m)["m_gap"] == pytest.approx(1.0)


def test_alternating_gaps_score_below_uniform():
    # Nearest-neighbor gaps 0/0/4/4: a squeeze next to even spacing —
    # the metric prices the irregularity, not the spread.
    uniform = make_board([_fp("A", -9), _fp("B", -3), _fp("C", 3), _fp("D", 9)],
                         regions=[_region(12.0)])
    messy = make_board([_fp("A", -10), _fp("B", -8),
                        _fp("C", 0), _fp("D", 8)],
                       regions=[_region(12.0)])
    gu = density_metrics(uniform)["m_gap"]
    gm = density_metrics(messy)["m_gap"]
    assert gm < gu


def test_m_gap_scores_regions_separately():
    # Two sub-boards: the uniform region keeps 1.0, the alternating
    # region drops — and the area-weighted summary sits between them.
    fps = [_fp("A", -27), _fp("B", -21), _fp("C", -15),
           _fp("D", 10), _fp("E", 14), _fp("F", 22), _fp("G", 30)]
    m = _in_regions(make_board(fps, regions=list(_regions_two())),
                    {"u-A": 0, "u-B": 0, "u-C": 0,
                     "u-D": 1, "u-E": 1, "u-F": 1, "u-G": 1})
    d = density_metrics(m)
    assert d["m_gap_by_region"][0] == pytest.approx(1.0)
    assert d["m_gap_by_region"][1] == pytest.approx(1.0 - 2.0 / 3.0)
    assert d["m_gap_by_region"][1] < d["m_gap"] < 1.0


def test_m_gap_needs_two_neighbors():
    m = make_board([_fp("A", 0)], regions=[_region(12.0)])
    d = density_metrics(m)
    assert d["m_gap"] == 0.0
    assert d["m_gap_median_mm"] == 0.0


def test_m_gap_diagnostics_report_gap_scale():
    m = make_board([_fp("A", -9), _fp("B", -3), _fp("C", 3), _fp("D", 9)],
                   regions=[_region(12.0)])
    d = density_metrics(m)
    assert d["m_gap_median_mm"] == pytest.approx(3.0)
    assert d["m_gap_mad_mm"] == pytest.approx(0.0)


# --- summary shape ---

def test_tidy_summary_shape_and_bounds():
    m = make_board([_fp("A", -9), _fp("B", -3), _fp("C", 3), _fp("D", 9)],
                   regions=[_region(12.0)])
    s = tidy_summary(m)
    assert set(s) == {"m_orient", "m_row", "m_col", "fill", "m_gap"}
    assert all(0.0 <= v <= 1.0 for v in s.values())


@pytest.mark.behavioral
def test_filed_tube111_is_the_alignment_reference():
    """The shipped scorer over the real fixture: filed tube111 is the
    reference pose — perfectly straight, real rows and columns, a real
    courtyard fill, mid-scale clearance uniformity (the MAD scale has
    headroom on a real schematic board). Tidy-success sweeps steer
    toward this reading."""
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file
    fixture = Path(__file__).parent / "fixtures" / "tube111.kicad_pcb"
    s = tidy_summary(board_model(parse_file(str(fixture))))
    assert s["m_orient"] == pytest.approx(1.0)
    assert s["m_row"] > 0.05 and s["m_col"] > 0.05
    assert 0.05 < s["fill"] <= 1.0
    assert 0.15 < s["m_gap"] < 0.60
