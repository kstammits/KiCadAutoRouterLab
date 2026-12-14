"""Proposal gallery rows: adopted -> before/candidate, else hits+reason."""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = [pytest.mark.structural, pytest.mark.unit]

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from shove_gallery import (  # noqa: E402
    _max_kink_deg,
    build_hit_rows,
    build_proposal_rows,
    proposal_pair_html,
)

from kicad_autorouter.board_model import Point, Track  # noqa: E402
from tests.helpers import make_board, make_fp  # noqa: E402


def _board_with_gap(gap_mm: float):
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(-5.0, gap_mm), end=Point(5.0, gap_mm),
               width_mm=0.25, layer="F.Cu", net_name="N2")
    return replace(model, tracks=(t1, t2))


def test_hit_rows_name_worst_neighbor():
    rows = build_hit_rows(_board_with_gap(0.3), ["N1"], 0.5)
    assert len(rows) == 1
    net, neighbor, hits, worst, stats = rows[0]
    assert (net, neighbor) == ("N1", "N2")
    assert len(hits) > 0
    assert worst.margin_mm == min(s.margin_mm for s in hits)


def test_proposal_rows_adopt_or_skip_with_reason():
    adopted = build_proposal_rows(_board_with_gap(0.3), ["N1"], 0.5)
    assert adopted[0][0] == "proposal"
    assert adopted[0][2]["adopted"] is True
    assert adopted[0][2]["margin_after_mm"] > adopted[0][2]["margin_before_mm"]

    skipped = build_proposal_rows(_board_with_gap(1.0), ["N1"], 0.5)
    assert skipped[0][0] == "hits"
    assert "pressured" in skipped[0][2][4]["note"]


def test_max_kink_deg_straight_vs_corner():
    straight = [
        Track(start=Point(-5.0, 0.0), end=Point(0.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(0.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
    ]
    assert _max_kink_deg(straight) == 0.0
    corner = straight + [
        Track(start=Point(5.0, 0.0), end=Point(5.0, 5.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
    ]
    assert _max_kink_deg(corner) == pytest.approx(90.0)
    assert _max_kink_deg([]) == 0.0


def test_proposal_html_shared_crop_and_labels():
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file

    model = board_model(
        parse_file(_REPO_ROOT / "tests" / "fixtures" / "tube111.kicad_pcb"))
    rows = build_proposal_rows(model, ["outcv_curr", "Net-(J1-Pad5)"], 0.5)
    assert [r[0] for r in rows] == ["proposal", "hits"]
    page = proposal_pair_html(model, rows, "t", "s", 0.5)
    assert "NOT WRITTEN" in page
    assert "skipped" in page
    # Shared crop on the proposal row: one viewBox reused twice.
    assert page.count("viewBox") == 4  # 2 proposal panels + 2 skip panels
