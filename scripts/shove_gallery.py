"""Hits-vs-neighbor gallery: pressure sites under review (dev only).

Left panel = spark net's filed copper with pressured samples dotted.
Right panel = the neighbor net that would need to yield, in context
around the squeeze (does it have somewhere to go?).

Both panels render filed DRC-clean copper — nothing is moved, mutated,
or proposed as copper here. The "luxurious room" judgment is the
reviewer's eye on the right panel. Output goes to /tmp (gitignored);
this script lives on the spark-shove branch only.
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.routing.shove_measure import (  # noqa: E402
    measure_spark,
    order_by_pressure,
)
from kicad_autorouter.sexpr import parse_file  # noqa: E402
from kicad_autorouter.svg_render import render_board_svg  # noqa: E402
from scripts.seed_gallery import (  # noqa: E402
    _master_svg,
    _net_items,
    _panel_svg,
)

_HIT = "#ff5252"
_HIT_WORST = "#e74c3c"


def _hits_svg(points, worst=None, r=0.18):
    """Dot layer for pressured samples (worst hit ringed)."""
    els = []
    for x, y in points:
        els.append('<circle cx="%.3f" cy="%.3f" r="%.3f" fill="%s" opacity="0.9"/>'
                   % (x, y, r, _HIT))
    if worst is not None:
        x, y = worst
        els.append('<circle cx="%.3f" cy="%.3f" r="%.3f" fill="none" '
                   'stroke="%s" stroke-width="0.12"/>' % (x, y, r * 2.2, _HIT_WORST))
    return "".join(els)


def _vb(points, pad):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    wdt, hgt = (x1 - x0) + 2 * pad, (y1 - y0) + 2 * pad
    return ("%.3f %.3f %.3f %.3f" % (x0 - pad, y0 - pad, wdt, hgt), wdt, hgt)


def hits_pair_html(model, rows, title, subtitle, clearance_mm):
    """One page: per row, hits left vs neighbor context right."""
    bg = render_board_svg(model)
    parts = ['<html><head><meta charset="utf-8"><title>%s</title></head>'
             '<body style="background:#0d1118;color:#ddd;font-family:sans-serif;max-width:1040px">'
             '<h1>%s</h1><p>%s</p>' % (html.escape(title), html.escape(title), subtitle)]
    parts.append(_master_svg(bg, "gal-hits"))
    for row in rows:
        net, neighbor, hits, worst, stats = row
        spark_items = _net_items(model, net)
        nbr_items = _net_items(model, neighbor)
        dots = _hits_svg([(s.x_mm, s.y_mm) for s in hits],
                          (worst.x_mm, worst.y_mm) if worst else None)
        spark_with_dots = spark_items + [(("hit",), dots, [])]
        vb_left, wl, hl = _vb([(s.x_mm, s.y_mm) for s in hits], 1.5)
        context = [(s.x_mm, s.y_mm) for s in hits]
        for _, _, pts in nbr_items:
            context.extend(pts)
        vb_right, wr, hr = _vb(context, 4.0)
        disp_w = 490

        def _size(w, h):
            return int(min(640, max(140, disp_w * h / max(w, 1e-6))))

        cap = ("min margin %.2fmm · pressure %.1fmm · force %.3f · "
               "tight-but-clean &lt; %.2fmm (DRC 0.21)" % (
                   stats["min_margin_mm"], stats["pressure_len_mm"],
                   stats["force"], clearance_mm))
        parts.append("<h2>%s — %s</h2>" % (html.escape(net), cap))
        parts.append('<div style="display:flex;gap:8px">')
        parts.append("<div>hits (%d, worst ringed)<br>%s</div>"
                     % (len(hits), _panel_svg("gal-hits", spark_with_dots,
                                              vb_left, disp_w, _size(wl, hl))))
        parts.append("<div>neighbor %s in context<br>%s</div>"
                     % (html.escape(neighbor or "?"),
                        _panel_svg("gal-hits", nbr_items,
                                   vb_right, disp_w, _size(wr, hr))))
        parts.append("</div>")
        print("  %s vs %s: %d hits, min %.3f" %
              (net, neighbor, len(hits), stats["min_margin_mm"]), flush=True)
    parts.append("</body></html>")
    return "\n".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default="tests/fixtures/tube111.kicad_pcb")
    ap.add_argument("--nets", nargs="*", default=None,
                    help="spark nets (default: worst 3 by pressure)")
    ap.add_argument("--clearance-mm", type=float, default=0.5,
                    help="display threshold: tight-but-clean band (not DRC)")
    ap.add_argument("--out", default="/tmp/shove_hits.html")
    args = ap.parse_args()

    model = board_model(parse_file(args.board))
    if args.nets:
        nets = list(args.nets)
    else:
        nets = [t.net_name for t in model.tracks if t.net_name]
        nets = sorted(set(nets))
    reps = []
    for net in nets:
        try:
            reps.append(measure_spark(model, net,
                                      clearance_mm=args.clearance_mm))
        except Exception as exc:  # noqa: BLE001 — scan must not stop
            print("  %s: ERROR %s" % (net, exc), flush=True)
    reps = [r for r in reps if r["n_pressured"]]
    if not args.nets:
        order = order_by_pressure(reps)[:3]
        reps = sorted([r for r in reps if r["net"] in order],
                      key=lambda r: order.index(r["net"]))
    rows = []
    for rep in reps:
        hits = [s for s in rep["samples"]
                if s.margin_mm < rep["clearance_mm"]]
        if not hits:
            continue
        worst = min(hits, key=lambda s: s.margin_mm)
        neighbor = worst.nearest_net or (rep["neighbors"][:1] or [None])[0]
        force = sum(max(0.0, rep["clearance_mm"] - s.margin_mm) ** 2
                    for s in hits)
        rows.append((rep["net"], neighbor, hits, worst,
                     {"min_margin_mm": rep["min_margin_mm"],
                      "pressure_len_mm": rep["pressure_len_mm"],
                      "force": force}))
    subtitle = ("filed DRC-clean copper, nothing moved — left: tight-but-clean "
                "hits (&lt; %.2fmm); right: the neighbor that would need to yield, "
                "in context. Room judgment is yours." % args.clearance_mm)
    page = hits_pair_html(model, rows, "spark hits vs neighbors",
                          subtitle, args.clearance_mm)
    Path(args.out).write_text(page)
    print("wrote %s (%d bytes, %d rows)" % (args.out, len(page), len(rows)))


if __name__ == "__main__":
    main()
