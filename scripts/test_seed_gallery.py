"""Gallery assembly: one shared master pair, panels reference via <use>.

Each net panel used to embed a full ~400KB board SVG (124 copies = ~49MB
per gallery); now the before/after boards render once as hidden masters
and panels clone them with <use href="#..."> in the same crop viewBox.
Formatting-level assembly, so structural — not a behavioral copper claim.
"""

import re
import sys
from pathlib import Path

import pytest


pytestmark = [pytest.mark.structural, pytest.mark.unit]

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from seed_gallery import _master_svg, _namespace_ids, net_pair_html  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def test_namespace_ids_prefixes_ids_and_refs_only():
    """ID prefixing must cover url(#...) refs without touching data-* attrs."""
    inner = ('<g id="layer-F.Cu-tracks" data-fp-uuid="abc">'
             '<line marker-end="url(#move-arrow)"/></g>'
             '<defs><marker id="move-arrow"/></defs>')
    out = _namespace_ids(inner, "gal-before-")
    assert 'id="gal-before-layer-F.Cu-tracks"' in out
    assert 'id="gal-before-move-arrow"' in out
    assert 'url(#gal-before-move-arrow)' in out
    assert 'data-fp-uuid="abc"' in out
    assert re.search(r'\bid="(?!gal-before-)', out) is None


def test_gallery_page_shares_one_master_pair():
    """net_pair_html emits 2 masters + 2 <use> refs per pick, no dup ids."""
    pre = str(FIXTURES / "minimal.kicad_pcb")
    page = net_pair_html(
        pre, pre,
        [("N1", "N1 [same]", (0.0, 0.0, 10.0, 10.0))],
        "title", "subtitle",
    )
    assert page.count('<g id="gal-before">') == 1
    assert page.count('<g id="gal-after">') == 1
    assert page.count('<use href="#gal-before"') == 1
    assert page.count('<use href="#gal-after"') == 1
    # Masters hide in <defs> (never display:none: that kills <use>).
    assert "display:none" not in page
    assert page.count("<defs><g id=\"gal-") == 2
    # No bare duplicate-prone ids survive outside the namespaced masters.
    bare = [m for m in re.findall(r'\bid="([^"]+)"', page)
            if not m.startswith("gal-")]
    assert bare == [], f"unprefixed ids leak: {bare}"
    # Crop viewBox still applied per panel (masters carry none).
    assert page.count('viewBox="') == 2  # before + after panel
    assert 'width="490"' in page


def test_master_svg_wraps_full_board_content():
    """Master keeps the whole board (courtyards, pads, refs) verbatim."""
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file
    from kicad_autorouter.svg_render import render_board_svg

    model = board_model(parse_file(FIXTURES / "minimal.kicad_pcb"))
    full = render_board_svg(model)
    master = _master_svg(full, "gal-before")
    inner = full[full.find(">") + 1:full.rfind("</svg>")]
    for needle in re.findall(r'data-fp-uuid="[^"]+"', inner):
        assert needle in master
