"""Tests for the pure-Python pcb+sch pair read/modify/write pass (io + sexpr).

The no-op edit is ``nudge_footprint`` with zero deltas, per io.py's docstring.
kicad-cli-dependent checks skip cleanly when it is not installed.
"""

from dataclasses import replace
from pathlib import Path

import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.io import (
    find_footprint,
    find_footprint_by_uuid,
    load_pair,
    nudge_footprint,
    nudge_footprint_by_uuid,
    reset_label_anchors,
    save_pair,
)
from kicad_autorouter.sexpr import SExpr, Symbol, parse, parse_file, to_sexpr, tokenize
from kicad_autorouter.validate import (
    KicadCliNotFound,
    find_kicad_cli,
    validate_pcb,
    validate_sch,
)

FIXTURES = Path(__file__).parent / "fixtures"
PCB_FIXTURE = FIXTURES / "minimal.kicad_pcb"
SCH_FIXTURE = FIXTURES / "minimal.kicad_sch"
MH1_UUID = "5c0af984-49c4-40a0-95aa-bb612ff4098b"


@pytest.mark.minimal
def test_nudge_moves_only_target_footprint():
    tree = parse_file(PCB_FIXTURE)
    moved = nudge_footprint(tree, "MH1", 1.0, 2.0)
    at = find_footprint(moved, "MH1").find("at")
    assert (float(at.args[0]), float(at.args[1])) == pytest.approx((59.57, 52.55))
    orig_mh2 = find_footprint(tree, "MH2").find("at")
    new_mh2 = find_footprint(moved, "MH2").find("at")
    assert list(new_mh2.args) == list(orig_mh2.args)


@pytest.mark.minimal
def test_nudge_by_uuid_moves_only_target_footprint():
    tree = parse_file(PCB_FIXTURE)
    moved = nudge_footprint_by_uuid(tree, MH1_UUID, 1.0, 2.0)
    at = find_footprint(moved, "MH1").find("at")
    assert (float(at.args[0]), float(at.args[1])) == pytest.approx((59.57, 52.55))
    orig_mh4 = find_footprint(tree, "MH4").find("at")
    new_mh4 = find_footprint(moved, "MH4").find("at")
    assert list(new_mh4.args) == list(orig_mh4.args)


# --- pour-fill lifecycle (rip the stale cache when parts move) ---------

_ZONE_BOARD = """(kicad_pcb (version 20240101)
  (net 0 "")
  (net 1 "GND")
  (footprint "test:U1" (layer "F.Cu") (at 10 10 0) (uuid "u1")
    (pad "1" smd rect (at 0 0 0) (size 1 1) (layers "F.Cu") (net "GND")))
  (zone (net "GND") (layers "F.Cu" "B.Cu") (uuid "z1")
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 20)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 20)))
  )
)"""


def _zone_fills(tree):
    z = next(c for c in tree.args if getattr(c, "head", None) == "zone")
    return [a for a in z.args if getattr(a, "head", None) == "filled_polygon"]


def _zone_outline(tree):
    z = next(c for c in tree.args if getattr(c, "head", None) == "zone")
    return z.find("polygon")


@pytest.mark.behavioral
def test_footprint_move_rips_stale_zone_fills():
    """Product outcome: moving a part leaves no obsolete pour copper.

    The cached fill reflects pre-move part positions and reads as phantom
    DRC copper; after the move the zone is empty — but the pour outline
    survives, so a later refill re-anchors the same geometry.
    """
    tree = parse(_ZONE_BOARD)
    outline_before = to_sexpr(_zone_outline(tree))
    moved = nudge_footprint_by_uuid(tree, "u1", 1.0, 0.0, 0.0)
    assert _zone_fills(moved) == []
    assert to_sexpr(_zone_outline(moved)) == outline_before
    # the footprint actually moved
    at = find_footprint_by_uuid(moved, "u1").find("at")
    assert (float(at.args[0]), float(at.args[1])) == pytest.approx((11.0, 10.0))


@pytest.mark.behavioral
def test_label_only_move_keeps_zone_fills():
    """A label orbit does not move copper, so a valid fill stays valid."""
    tree = parse(_ZONE_BOARD)
    drifted = nudge_footprint_by_uuid(
        tree, "u1", 0.0, 0.0, 0.0, label_dx_mm=1.0, label_dy_mm=0.5)
    assert len(_zone_fills(drifted)) == 2
    # zero delta is the exact no-op (fills untouched, tree unchanged)
    assert to_sexpr(nudge_footprint_by_uuid(tree, "u1")) == to_sexpr(tree)


def _ref_texts(tree, ref):
    """(property Reference at-args, fp_text user at-args) for a footprint."""
    fp = find_footprint(tree, ref)
    prop = next(
        c for c in fp.args
        if getattr(c, "head", None) == "property" and c.args[1] == ref
    )
    mirror = next(
        c for c in fp.args
        if getattr(c, "head", None) == "fp_text" and c.args[1] == "${REFERENCE}"
    )
    return prop, mirror


@pytest.mark.unit
@pytest.mark.minimal
def test_reset_label_anchors_restores_filed_positions():
    tree = parse_file(PCB_FIXTURE)
    drifted = nudge_footprint_by_uuid(
        tree, MH1_UUID, 0.0, 0.0, 0.0, label_dx_mm=2.0, label_dy_mm=-1.0)
    prop0, mirr0 = _ref_texts(tree, "MH1")
    prop1, mirr1 = _ref_texts(drifted, "MH1")
    assert float(prop1.find("at").args[0]) == pytest.approx(
        float(prop0.find("at").args[0]) + 2.0)
    fixed, n = reset_label_anchors(drifted, tree)
    assert n > 0
    prop2, mirr2 = _ref_texts(fixed, "MH1")
    assert list(prop2.find("at").args) == pytest.approx(
        list(prop0.find("at").args))
    assert list(mirr2.find("at").args) == pytest.approx(
        list(mirr0.find("at").args))
    # Value text is not a label anchor: untouched throughout.
    value = next(
        c for c in find_footprint(fixed, "MH1").args
        if getattr(c, "head", None) == "property" and c.args[0] == "Value")
    assert list(value.find("at").args)[:2] == [0, 3.35]
    # Idempotent: already-filed input changes nothing.
    _, n2 = reset_label_anchors(fixed, tree)
    assert n2 == 0


@pytest.mark.minimal
def test_fixture_sch_round_trip_tree_equality():
    tree = parse_file(SCH_FIXTURE)
    assert parse(to_sexpr(tree)) == tree


def _zero_nudge_roundtrip(out_dir: Path):
    """Load the fixture pair, apply the zero-delta no-op edit, write new files."""
    pair = load_pair(PCB_FIXTURE, SCH_FIXTURE)
    edited = nudge_footprint(pair.pcb, "MH1", 0.0, 0.0)
    return save_pair(
        replace(pair, pcb=edited),
        out_dir / "minimal_no_op.kicad_pcb",
        out_dir / "minimal_no_op.kicad_sch",
    )


@pytest.mark.minimal
def test_zero_nudge_roundtrip_preserves_trees(tmp_path):
    out_pcb, out_sch = _zero_nudge_roundtrip(tmp_path)
    pair = load_pair(PCB_FIXTURE, SCH_FIXTURE)
    assert parse_file(out_pcb) == pair.pcb
    assert parse_file(out_sch) == pair.sch


# --- kicad-cli checks --------------------------------------------------------


@pytest.fixture(scope="module")
def cli() -> str:
    try:
        return find_kicad_cli()
    except KicadCliNotFound:
        pytest.skip("kicad-cli not installed")


@pytest.mark.cli
def test_roundtripped_pair_passes_drc_and_erc(cli, tmp_path):
    out_pcb, out_sch = _zero_nudge_roundtrip(tmp_path)
    assert validate_pcb(out_pcb, cli=cli).ok
    assert validate_sch(out_sch, cli=cli).ok


@pytest.mark.cli
def test_valid_pcb_passes_drc(cli):
    report = validate_pcb(PCB_FIXTURE, cli=cli)
    assert report.loaded
    assert report.error is None
    assert report.violations == []
    assert report.ok


@pytest.mark.cli
def test_valid_sch_passes_erc(cli):
    report = validate_sch(SCH_FIXTURE, cli=cli)
    assert report.loaded
    assert report.error is None
    assert report.violations == []
    assert report.ok


# ---------------------------------------------------------------------------
# S-expression layer: parse / serialize round-trips.
#
# (Moved from test_sexpr.py: the sexpr codec is the IO layer's foundation.)


@pytest.mark.minimal
def test_fixture_serialize_reparse_stable():
    board = parse_file(PCB_FIXTURE)
    once = to_sexpr(board)
    assert to_sexpr(parse(once)) == once