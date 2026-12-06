"""Label self/other metric: x = anchor to own centroid, y = text bbox
to nearest other same-side courtyard."""

import math
from dataclasses import replace

import pytest

pytestmark = pytest.mark.structural

from kicad_autorouter.board_model import SilkLabel
from kicad_autorouter.placement.label_metrics import label_self_other_mm

from .helpers import make_board, make_fp


def _lab(layer: str, lx: float, ly: float = 0.0, text: str = "A") -> SilkLabel:
    return SilkLabel(
        text=text,
        local_x_mm=lx,
        local_y_mm=ly,
        local_angle_deg=0.0,
        layer=layer,
        size_mm=(1.0, 1.0),
        thickness_mm=0.15,
        uuid=f"{text}-label",
    )


def test_home_label_has_zero_self_and_no_other():
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2")),
        label=_lab("F.SilkS", 0.0),
    )
    rows = label_self_other_mm(make_board([fa]))
    assert len(rows) == 1
    row = rows[0]
    assert row["uuid"] == "uuid-a"
    assert row["x_self_mm"] == pytest.approx(0.0)
    assert row["y_other_mm"] == math.inf
    assert row["nearest_other_uuid"] == ""


def test_label_inside_wrong_courtyard_reads_zero_other():
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                hw=1.5, hh=1.0),
        label=_lab("F.SilkS", 3.6, text="A"),
    )
    fb = replace(
        make_fp("B", "uuid-b", 3.6, 0.0, ("N3", "N4"),
                layer="F.Cu", hw=1.5, hh=1.0),
        label=_lab("F.SilkS", 0.0, text="B"),
    )
    rows = label_self_other_mm(make_board([fa, fb]))
    row = next(r for r in rows if r["uuid"] == "uuid-a")
    assert row["x_self_mm"] == pytest.approx(3.6)
    assert row["y_other_mm"] == 0.0
    assert row["nearest_other_uuid"] == "uuid-b"
    assert row["wrong_overlap_mm2"] > 0.0


def test_opposite_side_courtyard_is_not_other():
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                hw=1.5, hh=1.0),
        label=_lab("F.SilkS", 3.6, text="A"),
    )
    fb = replace(
        make_fp("B", "uuid-b", 3.6, 0.0, ("N3", "N4"),
                layer="B.Cu", hw=1.5, hh=1.0),
        label=_lab("B.SilkS", 0.0, text="B"),
    )
    rows = label_self_other_mm(make_board([fa, fb]))
    row = next(r for r in rows if r["uuid"] == "uuid-a")
    assert row["y_other_mm"] == math.inf
    assert row["nearest_other_uuid"] == ""


def test_parent_locked_flag_marks_welded_labels():
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2")),
        label=_lab("F.SilkS", 0.0),
    )
    fb = replace(
        make_fp("B", "uuid-b", 8.0, 0.0, ("N3", "N4"), locked=True),
        label=_lab("F.SilkS", 0.0, text="B"),
    )
    rows = label_self_other_mm(make_board([fa, fb]))
    by_uuid = {r["uuid"]: r for r in rows}
    assert by_uuid["uuid-a"]["parent_locked"] is False
    assert by_uuid["uuid-b"]["parent_locked"] is True
    movable = [r for r in rows if not r["parent_locked"]]
    assert [r["uuid"] for r in movable] == ["uuid-a"]
