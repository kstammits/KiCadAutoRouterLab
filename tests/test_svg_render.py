"""Tests for the model -> SVG renderer."""

import math
import re
from pathlib import Path

import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.board_model import (
    BoardModel,
    Point,
    Track,
    Via,
    apply_deltas,
    board_model,
)
from kicad_autorouter.placement import (
    PlacementProposal,
    _footprint_courtyard_polygon,
)
from kicad_autorouter.sexpr import parse_file
from kicad_autorouter.svg_render import render_board_svg
from tests.helpers import make_fp

FIXTURES = Path(__file__).parent / "fixtures"


def _c11_uuid(m):
    return next(f.uuid for f in m.footprints if f.ref == "C11")


def _tube111_model():
    return board_model(parse_file(FIXTURES / "tube111.kicad_pcb"))


def _synthetic_model(fp):
    return BoardModel(
        footprints=(fp,),
        keepout_zones=(),
        nets={},
        by_ref={fp.ref: fp},
    )


def _courtyard_lines(svg: str, uuid: str):
    grp = re.search(
        rf'<g class="[^"]*" data-fp-uuid="{re.escape(uuid)}".*?</g>',
        svg, re.DOTALL,
    )
    assert grp, f"no SVG group for {uuid}"
    return [
        tuple(map(float, m.groups()))
        for m in re.finditer(
            r'<line x1="([\d.\-]+)" y1="([\d.\-]+)" '
            r'x2="([\d.\-]+)" y2="([\d.\-]+)"',
            grp.group(0),
        )
    ]


@pytest.mark.unit
def test_selected_and_movable_courtyards_differ():
    """Selection must read at a glance: only selected parts glow green.

    Movable-but-unselected courtyards render neutral dim; selected ones
    render bright green with a halo under-stroke so they stand out on a
    dense board. Pads keep their net colors either way.
    """
    fp = make_fp("U1", "uuid-u1", 0.0, 0.0, ("N1", "N2"), hw=2.0, hh=2.0)
    model = _synthetic_model(fp)
    plain = render_board_svg(model)
    assert 'stroke="#7ee0a0"' not in plain
    assert "sel-halo" not in plain
    sel = render_board_svg(model, selected_uuids={"uuid-u1"})
    assert "sel-halo" in sel
    assert sel.count('stroke="#7ee0a0"') >= 2


@pytest.mark.unit
def test_svg_renders_repaired_micro_gap_courtyard():
    """T1/T2-style 0.01mm gap renders the repaired collision polygon."""
    from dataclasses import replace

    fp = make_fp(
        "U1", "uuid-u1", 0.0, 0.0, ("N1", "N2"),
        hw=5.0, hh=5.0, pad_layers=("F.Cu",),
    )
    gapped = (
        (Point(-5, -5), Point(5, -5)),
        (Point(5, -5), Point(5, 5)),
        (Point(5, 5), Point(0.005, 5)),
        (Point(-0.005, 5), Point(-5, 5)),
        (Point(-5, 5), Point(-5, -5)),
    )
    fp = replace(fp, courtyard=gapped)
    model = _synthetic_model(fp)

    svg = render_board_svg(model)
    lines = _courtyard_lines(svg, fp.uuid)
    poly = _footprint_courtyard_polygon(fp)

    assert len(lines) == len(poly.exterior.coords) - 1
    assert len(lines) == len(fp.courtyard) + 1
    lengths = [
        math.hypot(x2 - x1, y2 - y1)
        for x1, y1, x2, y2 in lines
    ]
    assert any(abs(length - 0.01) < 5e-4 for length in lengths)
    xs = [x for x1, _, x2, _ in lines for x in (x1, x2)]
    ys = [y for _, y1, _, y2 in lines for y in (y1, y2)]
    assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx(
        poly.bounds, abs=2e-3
    )


@pytest.mark.unit
def test_svg_renders_broken_courtyard_segment_bbox():
    """Open courtyard renders the segment-bbox fallback placement uses."""
    from dataclasses import replace

    fp = make_fp(
        "U1", "uuid-u1", 0.0, 0.0, ("N1", "N2"),
        hw=1.0, hh=0.5, pad_layers=("F.Cu",),
    )
    fp = replace(fp, courtyard=(
        (Point(0, 0), Point(10, 0)),
        (Point(10, 0), Point(10, 6)),
    ))
    model = _synthetic_model(fp)

    svg = render_board_svg(model)
    lines = _courtyard_lines(svg, fp.uuid)

    assert len(lines) == 4
    xs = [x for x1, _, x2, _ in lines for x in (x1, x2)]
    ys = [y for _, y1, _, y2 in lines for y in (y1, y2)]
    assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx(
        (-0.1, -0.1, 10.1, 6.1), abs=2e-3
    )


@pytest.mark.dccf
def test_preview_matches_accept_with_rotation():
    """Preview footprint groups must equal the post-Accept render.

    Regression for the C11-on-DCCF bug: Step showed the part in one spot
    (group transform rotating about the courtyard centroid, SVG-clockwise)
    while Accept wrote it elsewhere (rotation about the footprint origin,
    board-CCW). Preview now renders apply_deltas() output, so every
    footprint group is byte-identical to rendering the accepted model.
    """
    m = board_model(parse_file(FIXTURES / "DCCF.sved.kicad_pcb"))
    c11 = next(f for f in m.footprints if f.ref == "C11")
    sw6 = next(f for f in m.footprints if f.ref == "SW6")  # 90-degree part
    deltas = {c11.uuid: (-1.58, -2.42, 25.45), sw6.uuid: (0.5, 1.0, -30.0)}
    prop = PlacementProposal(
        deltas=deltas, iterations=5, final_max_disp_mm=2.9,
        elapsed_s=0.0, params={},
    )
    preview = render_board_svg(m, proposal=prop)
    accepted = render_board_svg(apply_deltas(m, deltas))

    def groups(svg):
        return {
            mm[1]: mm[0] + mm[2]
            for mm in re.findall(
                r'<g class="([^"]*)" data-fp-uuid="([^"]+)"(.*?)</g>',
                svg, re.DOTALL,
            )
        }

    g_preview, g_accepted = groups(preview), groups(accepted)
    # Padless graphical parts (logos/art) are hidden from the SVG but stay
    # in the model — rendered groups equal footprints with pads.
    n_drawn = sum(1 for f in m.footprints if f.pads)
    assert len(g_preview) == len(g_accepted) == n_drawn
    assert [u for u in g_preview if g_preview[u] != g_accepted.get(u)] == []
    assert "translate(" not in preview


@pytest.mark.unit
def test_mirrored_labels_render_upright():
    """B-side mirrored labels read upright (gerber-verified).

    A B.SilkS reference stored at 180 with ``(justify mirror)`` plots
    pixel-identical to an unmirrored 0 (tube111 R2 gerber), so the viewer
    folds the flip bit instead of emitting rotate(180). Vertical mirrored
    labels keep their rotation; F-side text is untouched.
    """
    m = _tube111_model()
    s = render_board_svg(m)
    assert m.by_ref["R2"].label.mirrored is True
    assert m.by_ref["RV1"].label.mirrored is False
    r2 = re.search(
        r'<text x="([\d.]+)" y="([\d.]+)"[^>]*>R2</text>', s)
    assert r2 and "rotate(" not in r2.group(0)
    r16 = re.search(
        r'<text[^>]*>R16</text>', s)
    assert r16 and "rotate(90.000" in r16.group(0)


@pytest.mark.unit
def test_tube111_back_footprints_inside_region_in_svg():
    """D6/D7 courtyards must render inside board region 2 (not mirrored out).

    B.Cu local coordinates are not mirrored: mirroring local X puts D6 out
    the left edge (112.34 < 115.55) and D7 out the right edge
    (149.56 > 143.55), which disagrees with pcbnew.
    """
    m = _tube111_model()
    region = m.board_regions[2]
    min_x, max_x, min_y, max_y = region.bbox
    s = render_board_svg(m)
    for ref, uuid_suffix in (("D6", "61efabca"), ("D7", "61efabe9")):
        fp = next(
            f for f in m.footprints
            if f.ref == ref and f.uuid.endswith(uuid_suffix)
        )
        # Extract this footprint's group and its courtyard line coords.
        grp = re.search(
            rf'<g class="[^"]*" data-fp-uuid="{re.escape(fp.uuid)}".*?</g>',
            s, re.DOTALL,
        )
        assert grp, f"no SVG group for {ref}"
        xs, ys = [], []
        for ln in re.finditer(
            r'<line x1="([\d.]+)" y1="([\d.]+)" '
            r'x2="([\d.]+)" y2="([\d.]+)"', grp.group(0),
        ):
            xs += [float(ln.group(1)), float(ln.group(3))]
            ys += [float(ln.group(2)), float(ln.group(4))]
        assert xs, f"no courtyard lines for {ref}"
        assert min(xs) >= min_x - 1e-6 and max(xs) <= max_x + 1e-6
        assert min(ys) >= min_y - 1e-6 and max(ys) <= max_y + 1e-6


@pytest.mark.unit
def test_tube111_back_pad_rect_uses_effective_angle():
    """Q1 (B.Cu, fp 90, pads file-angle 90) renders pads rotated 90.

    The file stores each pad's effective board orientation, so the renderer
    must use it directly instead of combining it with the footprint angle
    (which double-counts and draws the rect unrotated). Board geometry is
    R(-angle) numerically while SVG rotate() is R(+angle), so the file
    angle is negated for display: 90 -> 270, visually identical for these
    180-symmetric rects.
    """
    m = _tube111_model()
    s = render_board_svg(m)
    q1 = m.by_ref["Q1"]
    grp = re.search(
        rf'<g class="[^"]*" data-fp-uuid="{re.escape(q1.uuid)}".*?</g>',
        s, re.DOTALL,
    )
    assert grp
    # Pad 1 is a 1.05 x 0.8 rect at board (130.63, 94.345); effective
    # orientation 90 must appear as rotate(270 ...) in the SVG.
    assert 'rotate(270.000 130.630 94.345)' in grp.group(0)


@pytest.mark.dccf
def test_preview_rotates_square_pads_with_part():
    """DCCF Q1 pad 1 (rect 1.7x1.7, file-angle 270) advances by da in preview.

    apply_deltas must update pad angles with the footprint, and copper must
    rotate the same way as the pad row — board geometry is R(-angle) while
    SVG rotate() is R(+angle), so the file angle is negated for display
    (270 -> 90 idle, 295 -> 65 after da=25).
    """
    m = board_model(parse_file(FIXTURES / "DCCF.sved.kicad_pcb"))
    q1 = m.by_ref["Q1"]
    assert q1.pads[0].angle_deg == 270.0
    prop = PlacementProposal(
        deltas={q1.uuid: (1.5, -2.25, 25.0)}, iterations=5,
        final_max_disp_mm=2.7, elapsed_s=0.0, params={},
    )
    preview = render_board_svg(m, proposal=prop)
    accepted = render_board_svg(apply_deltas(m, prop.deltas))
    grp_preview = re.search(
        rf'<g class="[^"]*" data-fp-uuid="{re.escape(q1.uuid)}".*?</g>',
        preview, re.DOTALL,
    ).group(0)
    grp_accepted = re.search(
        rf'<g class="[^"]*" data-fp-uuid="{re.escape(q1.uuid)}".*?</g>',
        accepted, re.DOTALL,
    ).group(0)
    # File 270 + 25 = 295 -> SVG (-295) % 360 = 65 must appear identically
    # in both (not stale idle-orientation 90).
    assert "rotate(65.000" in grp_preview
    # The reference text keeps its filed literal angle (90): KiCad renders
    # footprint text angles literally, so the parent rotation turns pads
    # and copper but never the glyphs.
    assert "rotate(90.000" in grp_preview
    assert grp_preview == grp_accepted
    # Rigid body: pad row and copper tilt together (both -25 for da=+25).
    moved = apply_deltas(m, prop.deltas).by_ref["Q1"]
    p1o, p2o = q1.pads[0].position, q1.pads[1].position
    p1n, p2n = moved.pads[0].position, moved.pads[1].position
    row_da = (
        math.degrees(math.atan2(p2n.y_mm - p1n.y_mm, p2n.x_mm - p1n.x_mm))
        - math.degrees(math.atan2(p2o.y_mm - p1o.y_mm, p2o.x_mm - p1o.x_mm))
    )
    assert row_da == pytest.approx(-25.0)
    copper_da = 65.0 - 90.0
    assert copper_da == pytest.approx(row_da)


@pytest.mark.dccf
def test_forces_overlay_per_cause_arrows():
    """Each force cause gets its own colored arrow + marker."""
    m = board_model(parse_file(FIXTURES / "DCCF.sved.kicad_pcb"))
    uuid = _c11_uuid(m)
    prop = PlacementProposal(
        deltas={}, iterations=0, final_max_disp_mm=0.0, elapsed_s=0.0,
        params={},
        forces={uuid: (6.0, 0.0)},
        force_components={uuid: {
            "repulsion": (10.0, 0.0),
            "attraction": (-4.0, 0.0),
            "rigid": (0.0, 0.0),
            "ghost": (0.0, 0.0),
            "courtyard": (0.0, 3.0),
            "tangential": (3.0, 0.0),
            "boundary": (0.0, 0.0),
        }},
    )
    s = render_board_svg(m, proposal=prop, show_forces=True)
    for cause in ("repulsion", "attraction", "courtyard", "tangential"):
        assert f"url(#force-{cause})" in s
        assert f'id="force-{cause}"' in s
    # Negligible rigid/ghost contributions are hidden, as are unknown
    # causes (e.g. the retired "boundary" key).
    assert "url(#force-rigid)" not in s
    assert "url(#force-ghost)" not in s
    assert "url(#force-boundary)" not in s


@pytest.mark.dccf
def test_forces_overlay_falls_back_to_total():
    """Proposals without a breakdown use one total-force arrow."""
    m = board_model(parse_file(FIXTURES / "DCCF.sved.kicad_pcb"))
    uuid = _c11_uuid(m)
    prop = PlacementProposal(
        deltas={}, iterations=0, final_max_disp_mm=0.0, elapsed_s=0.0,
        params={},
        forces={uuid: (10.0, 0.0)},
    )
    s = render_board_svg(m, proposal=prop, show_forces=True)
    assert "url(#move-arrow)" in s
    assert "url(#force-" not in s


@pytest.mark.unit
def test_zone_fills_render_without_stroke():
    """Cached fills draw fill-only: KiCad's single-ring islands join
    clearance cutouts with zero-width out-and-back slits, which a stroke
    would draw twice as spurious internal lines."""
    from kicad_autorouter.board_model import FilledPolygon, Zone

    outline = (Point(0, 0), Point(10, 0), Point(10, 6), Point(0, 6))
    # Island ring with a horizontal slit out to a cutout and back.
    island = (
        Point(1, 1), Point(9, 1), Point(9, 5), Point(6, 5),
        Point(6, 3), Point(4, 3), Point(6, 3), Point(6, 5),
        Point(1, 5),
    )
    zone = Zone(
        uuid="zone-1", layers=("F.Cu",), polygon=outline, net_name="GND",
        filled_polygons=(FilledPolygon(layer="F.Cu", polygon=island),),
    )
    model = BoardModel(
        footprints=(), keepout_zones=(), nets={}, by_ref={}, zones=(zone,),
    )
    fills = render_board_svg(model, show_fills=True)
    m = re.search(r'<polygon class="zone-fill"[^>]*>', fills)
    assert m, "no zone-fill polygon rendered"
    assert 'stroke="none"' in m.group(0)
    assert "stroke-width" not in m.group(0)
    # Outline wash (no cached fills / fills off) keeps its stroke.
    wash = render_board_svg(model, show_fills=False)
    assert 'stroke="none"' not in wash


@pytest.mark.unit
def test_layer_color_mode_colors_copper_by_layer():
    """In routing (layer) mode tracks/arcs/vias/pads read solid by copper
    layer while net identity stays in data-net / <title>."""
    from dataclasses import replace

    fp = make_fp("U1", "uuid-u1", 0.0, 0.0, ("VCC", "GND"), layer="F.Cu")
    model = BoardModel(
        footprints=(fp,),
        keepout_zones=(),
        nets={"VCC": None, "GND": None},
        by_ref={"U1": fp},
        tracks=(
            Track(start=Point(0, 0), end=Point(10, 0), width_mm=0.25,
                  layer="F.Cu", net_name="VCC"),
            Track(start=Point(0, 1), end=Point(10, 1), width_mm=0.25,
                  layer="B.Cu", net_name="VCC"),
            Track(start=Point(0, 2), end=Point(10, 2), width_mm=0.25,
                  layer="In1.Cu", net_name="VCC"),
        ),
        vias=(
            Via(position=Point(5, 5), size_mm=0.8, drill_mm=0.4,
                layers=("F.Cu", "B.Cu"), net_name="VCC"),  # through -> neutral
        ),
    )

    net_mode = render_board_svg(model)
    layer_mode = render_board_svg(model, color_mode="layer")

    # Default (net mode) is unchanged by the new param.
    assert net_mode == render_board_svg(model, color_mode="net")

    # Layer mode: solid layer colors on F / B / In1 tracks, no hatching.
    assert re.search(
        r'<line class="track"[^>]*data-net="VCC"[^>]*data-layer="F\.Cu"[^>]*stroke="#e74c3c"',
        layer_mode,
    ), "F.Cu track should be solid red (#e74c3c) in layer mode"
    assert re.search(
        r'<line class="track"[^>]*data-net="VCC"[^>]*data-layer="B\.Cu"[^>]*stroke="#2ecc71"',
        layer_mode,
    ), "B.Cu track should be solid green (#2ecc71) in layer mode"
    assert re.search(
        r'<line class="track"[^>]*data-net="VCC"[^>]*data-layer="In1\.Cu"[^>]*stroke="#2dd4bf"',
        layer_mode,
    ), "In1.Cu track should be solid teal (#2dd4bf) in layer mode"

    # No hatching in layer mode: every track group is solid, full opacity.
    assert 'stroke-dasharray="3 2"' not in layer_mode
    assert 'opacity="1.0"' in layer_mode

    # Net identity survives: data-net + title still name the net.
    assert 'data-net="VCC"' in layer_mode
    assert "<title>VCC · F.Cu · 0.25mm</title>" in layer_mode

    # Net mode is per-net (VCC is power -> amber), never the layer red.
    assert 'stroke="#e74c3c"' not in net_mode
    assert net_mode != layer_mode

    # Through via (F.Cu+B.Cu) reads neutral, not net-colored, in layer mode.
    assert re.search(
        r'<g class="via"[^>]*data-net="VCC"[^>]*data-layers="F\.Cu B\.Cu">.*?stroke="#e8edf2"',
        layer_mode, re.DOTALL,
    ), "through via should be neutral (#e8edf2) in layer mode"

    # Pads read by footprint side (F.Cu -> red) in layer mode.
    assert 'fill="#e74c3c"' in layer_mode, "F-side pads red in layer mode"
