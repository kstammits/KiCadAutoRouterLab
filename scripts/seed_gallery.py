"""Place, route, shape, audit, gallery — the full pipeline in one command.

Single product entry point (:func:`run_product_flow` with
``record_stage_trees``); no direct shaping-stage calls. The pipeline body
lives in :func:`run_seed`, shared with scripts/batch_seed_sweep.py. One
seed in, one board out: the seed drives the placement jitter RNG *and*
the routing refine seed, so every seed is a distinct board. There is no
filed-position mode here — jitter is always on. For route-only work
on a fixed board use scripts/route_board.py.

Usage:
    .venv/bin/python scripts/seed_gallery.py --seed 13
    .venv/bin/python scripts/seed_gallery.py --seed 14 --jitter-mm 2.0 --no-gallery
    caffeinate -i .venv/bin/python scripts/seed_gallery.py --seed 13  # long runs

Writes <outdir>/<prefix>_placed_s<seed>.kicad_pcb (placed),
<prefix>_before.kicad_pcb (routed), <prefix>_after.kicad_pcb (shipped),
<prefix>_routes.pkl, <prefix>_gallery.html, and prints the placement
summary plus the connectivity/short audit ({} is clean; the GND cap
is by design). Reproducible: same seed, same board.
"""

from __future__ import annotations

import argparse
import html
import pickle
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))
from place_board import place_board  # noqa: E402

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model import sample_circular_arc  # noqa: E402
from kicad_autorouter.board_model.model import (  # noqa: E402
    seed_power_nets_from_netclasses,
)
from kicad_autorouter.placement.tidy_metrics import tidy_summary  # noqa: E402
from kicad_autorouter.routing.flow import run_product_flow  # noqa: E402
from kicad_autorouter.routing.params import RoutingParams  # noqa: E402
from kicad_autorouter.routing.power import identify_power_nets  # noqa: E402
from kicad_autorouter.sexpr import parse_file, to_sexpr  # noqa: E402
from kicad_autorouter.svg_render import render_board_svg  # noqa: E402


# Gallery rendering

_FCU = "#ff8fa3"
_BCU = "#4cc9f0"
_INNER = "#9aa4b2"


def net_bbox(model, net):
    xs, ys = [], []
    for t in list(model.tracks) + list(model.arcs):
        if t.net_name != net:
            continue
        for p in (getattr(t, "start", None), getattr(t, "mid", None),
                  getattr(t, "end", None)):
            if p is not None:
                xs.append(p.x_mm)
                ys.append(p.y_mm)
    for v in model.vias:
        if v.net_name == net:
            xs.append(v.position.x_mm)
            ys.append(v.position.y_mm)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _net_items(model, net):
    """(key, svg element, points) for one net's copper only."""
    items = []
    for t in model.tracks:
        if t.net_name != net:
            continue
        key = ("t", t.layer, round(t.start.x_mm, 3), round(t.start.y_mm, 3),
               round(t.end.x_mm, 3), round(t.end.y_mm, 3),
               round(t.width_mm, 3))
        pts = [(t.start.x_mm, t.start.y_mm), (t.end.x_mm, t.end.y_mm)]
        col = _FCU if t.layer == "F.Cu" else _BCU if t.layer == "B.Cu" else _INNER
        el = ('<line x1="%.3f" y1="%.3f" x2="%.3f" y2="%.3f" stroke="%s" '
              'stroke-width="%.3f" stroke-linecap="round"/>' % (
                  t.start.x_mm, t.start.y_mm, t.end.x_mm, t.end.y_mm,
                  col, max(t.width_mm, 0.15)))
        items.append((key, el, pts))
    for a in model.arcs:
        if a.net_name != net:
            continue
        key = ("a", a.layer, round(a.start.x_mm, 3), round(a.start.y_mm, 3),
               round(a.mid.x_mm, 3), round(a.mid.y_mm, 3),
               round(a.end.x_mm, 3), round(a.end.y_mm, 3),
               round(a.width_mm, 3))
        pts = list(sample_circular_arc(
            (a.start.x_mm, a.start.y_mm),
            (a.mid.x_mm, a.mid.y_mm),
            (a.end.x_mm, a.end.y_mm), 32))
        col = _FCU if a.layer == "F.Cu" else _BCU if a.layer == "B.Cu" else _INNER
        el = ('<path class="track arc-track" d="M%s" fill="none" stroke="%s" '
              'stroke-width="%.3f" stroke-linecap="round"/>' % (
                  " L".join("%.3f %.3f" % p for p in pts),
                  col, max(a.width_mm, 0.15)))
        items.append((key, el, pts))
    for v in model.vias:
        if v.net_name != net:
            continue
        key = ("v", round(v.position.x_mm, 3), round(v.position.y_mm, 3),
               round(v.size_mm, 3))
        r = v.size_mm / 2.0
        pts = [(v.position.x_mm - r, v.position.y_mm - r),
               (v.position.x_mm + r, v.position.y_mm + r)]
        el = ('<circle cx="%.3f" cy="%.3f" r="%.3f" fill="none" '
              'stroke="#e8edf2" stroke-width="0.2"/>' % (
                  v.position.x_mm, v.position.y_mm, r))
        items.append((key, el, pts))
    return items


def _namespace_ids(svg_inner, prefix):
    """Prefix every id="..." and url(#...) so two masters coexist.

    render_board_svg emits layer groups, the vias group, DRC markers and
    marker defs with bare ids; two masters on one page would duplicate
    them (invalid, and url(#...) refs could resolve to the wrong master).
    One regex over id=" (never data-* attributes) plus one over
    url(#...) keeps every reference pointing at its own master.
    """
    svg_inner = re.sub(r'\bid="([^"]+)"',
                       lambda m: 'id="%s%s"' % (prefix, m.group(1)),
                       svg_inner)
    svg_inner = re.sub(r'url\(#([^)]+)\)',
                       lambda m: 'url(#%s%s)' % (prefix, m.group(1)),
                       svg_inner)
    return svg_inner


def _master_svg(full_svg, gid):
    """One shared master: full-board content wrapped in <g id=gid>.

    Panels reference it via <use href="#gid"> instead of each embedding
    a ~400KB copy (124 copies = ~49MB per gallery). The holder lives in
    <defs> so it never paints directly; <use> shadow clones still paint
    in each panel's own viewBox. Zero-size + overflow hidden (never
    display:none, which would suppress <use> rendering).
    """
    m = re.search(r'<svg[^>]*>', full_svg)
    inner = full_svg[m.end():]
    assert inner.rstrip().endswith("</svg>")
    inner = inner[:inner.rfind("</svg>")]
    inner = _namespace_ids(inner, gid + "-")
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0" '
            'style="position:absolute;overflow:hidden" aria-hidden="true">'
            '<defs><g id="%s">%s</g></defs></svg>' % (gid, inner))


def _panel_svg(gid, items, vb, disp_w, disp_h):
    """One before/after panel: dimmed master clone + bright net copper."""
    bright = "".join(el for _, el, _ in items)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="%s" '
            'width="%d" height="%d">'
            '<use href="#%s" opacity="0.18"/>%s</svg>'
            % (vb, disp_w, disp_h, gid, bright))


def net_pair_html(pre_pcb, post_pcb, picks, title, subtitle):
    """Before/after of one net's copper only, cropped to changed copper."""
    pre = board_model(parse_file(pre_pcb))
    post = board_model(parse_file(post_pcb))
    bg_b, bg_a = render_board_svg(pre), render_board_svg(post)
    parts = ['<html><head><meta charset="utf-8"><title>%s</title></head>'
             '<body style="background:#0d1118;color:#ddd;font-family:sans-serif;max-width:1040px">'
             '<h1>%s</h1><p>%s</p>' % (html.escape(title), html.escape(title), subtitle)]
    parts.append(_master_svg(bg_b, "gal-before"))
    parts.append(_master_svg(bg_a, "gal-after"))
    for pick in picks:
        net, cap = pick[0], pick[1]
        box = pick[2] if len(pick) > 2 else None
        pre_items = _net_items(pre, net)
        post_items = _net_items(post, net)
        if box is None:
            pre_keys = set(k for k, _, _ in pre_items)
            post_keys = set(k for k, _, _ in post_items)
            changed = [pts for k, _, pts in pre_items + post_items
                       if (k in pre_keys) != (k in post_keys)]
            if not changed:
                print("  %s: unchanged, skipped" % net, flush=True)
                continue
            xs = [p[0] for pts in changed for p in pts]
            ys = [p[1] for pts in changed for p in pts]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        else:
            x0, y0, x1, y1 = box
        pad = max(1.0, 0.15 * max(x1 - x0, y1 - y0))
        wdt, hgt = (x1 - x0) + 2 * pad, (y1 - y0) + 2 * pad
        vb = "%.3f %.3f %.3f %.3f" % (x0 - pad, y0 - pad, wdt, hgt)
        disp_w = 490
        disp_h = int(min(640, max(140, disp_w * hgt / max(wdt, 1e-6))))

        n_arc_after = sum(1 for k, _, _ in post_items if k[0] == "a")
        print("  %s: box %.1f x %.1f mm, arcs after %d" %
              (net, wdt, hgt, n_arc_after), flush=True)
        parts.append("<h2>%s — %s</h2>" % (html.escape(net), html.escape(cap)))
        parts.append('<div style="display:flex;gap:8px">')
        parts.append("<div>before<br>%s</div>"
                     % _panel_svg("gal-before", pre_items, vb, disp_w, disp_h))
        parts.append("<div>after<br>%s</div>"
                     % _panel_svg("gal-after", post_items, vb, disp_w, disp_h))
        parts.append("</div>")
    parts.append("</body></html>")
    return "\n".join(parts)


# --- pipeline (single entry point) ---


def run_seed(board: str, seed: int, outdir, jitter_mm: float = 1.0,
             effort: float = 2.0, max_iterations: int = 1000,
             legalize_passes: int = 1, halo_mm: float = 0.0,
             skip_tidy: bool = False, gallery: bool = True,
             prefix: str | None = None) -> dict:
    """One seeded place -> route -> shape -> audit run; returns a metrics dict.

    Shared by the CLI below and scripts/batch_seed_sweep.py, so both run
    the identical single-entry-point pipeline (place_board ->
    run_product_flow). Writes under ``outdir``: ``<prefix>_placed_s<seed>
    .kicad_pcb`` (placed), ``<prefix>_before.kicad_pcb`` (routed),
    ``<prefix>_after.kicad_pcb`` (shipped), ``<prefix>_routes.pkl``, and
    ``<prefix>_gallery.html`` when ``gallery`` is true. One seed in, one
    board out: the seed drives the placement jitter RNG *and* the routing
    refine seed, so every seed is a distinct board (reproducible).
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    prefix = prefix or ("%s_s%d" % (board, seed))
    before_pcb = outdir / (prefix + "_before.kicad_pcb")
    after_pcb = outdir / (prefix + "_after.kicad_pcb")
    routes_pkl = outdir / (prefix + "_routes.pkl")
    gallery_html = outdir / (prefix + "_gallery.html")

    t0 = time.perf_counter()
    # Stage 0 — place (always): seeded jitter perturbs the filed
    # positions so each seed is a distinct board.
    placed = place_board(board, outdir,
                         max_iterations=max_iterations,
                         jitter_mm=jitter_mm, seed=seed,
                         skip_tidy=skip_tidy,
                         legalize_passes=legalize_passes,
                         halo_mm=halo_mm)
    # Headline legality = the shipped pose: the last stage that reported
    # it (tidy-delta / audit snapshots carry no "legal" key; stage 1
    # ending illegal is by design — it's the wall-eviction trigger).
    final = next((st for st in reversed(placed.get("stages", []))
                  if "legal" in st), None)
    print("placed: %s (jitter=%.2fmm seed=%d legal=%s)" % (
        placed["out"], placed["jitter_mm"], placed["seed"],
        bool(final and final.get("legal"))), flush=True)
    for st in placed.get("stages", []):
        print("  place/%s: %s" % (st.get("stage"),
                                  {k: v for k, v in st.items() if k != "stage"}), flush=True)
    tree = parse_file(placed["out"])
    model = board_model(tree)
    tm = tidy_summary(model)
    print("tidy-metrics: m_orient=%.3f m_row=%.3f m_col=%.3f fill=%.3f m_gap=%.3f" % (
        tm["m_orient"], tm["m_row"], tm["m_col"], tm["fill"], tm["m_gap"]), flush=True)
    extra = seed_power_nets_from_netclasses(model)
    nets = [n for n, conns in model.nets.items() if len(conns) >= 2]
    # Caller-side composition: power, then ground, then the rest in
    # file order. The default strategy (smallest_bbox) re-sorts by
    # bbox anyway, so this only takes effect under route_order=netlist —
    # kept so a netlist run reproduces the power-first order.
    power, ground, _signal = identify_power_nets(model, extra)
    in_power = set(power)
    in_ground = set(ground)
    nets = ([n for n in nets if n in in_power]
            + [n for n in nets if n in in_ground]
            + [n for n in nets if n not in in_power and n not in in_ground])
    print("nets: %d" % len(nets), flush=True)
    params = RoutingParams.from_dict(dict(
        RoutingParams().to_dict(),
        refine_seed=seed,
        record_stage_trees=True,
        smooth_effort=effort,
    ))

    # One product run: route -> shaping stages -> audit. The "before"
    # board is the routed snapshot; "after" is the shipped copper.
    result, cost_grid, routing_grid, info = run_product_flow(
        model, tree, nets, set(), params, extra_power_nets=extra)
    print("routed=%d failed=%d wire=%.1fmm arcs=%d (%.0fs)" % (
        result.nets_routed, result.nets_failed, result.total_wire_mm,
        result.arcs_added, time.perf_counter() - t0), flush=True)
    print("connectivity_splits:", info.get("connectivity_splits"), flush=True)
    print("copper_shorts:", info.get("copper_shorts"), flush=True)
    print("stripped_nets:", sorted(info.get("stripped_nets") or {}),
          flush=True)
    print("clearance_clean:", info.get("clearance_clean"), "flagged:",
          sorted((info.get("clearance_report") or {}).get("failed") or []),
          flush=True)
    _shove = info.get("shove_report") or {}
    print("relief: changed=%s adopted=%s wire_delta=%smm" % (
        info.get("shove_changed"), _shove.get("adopted"),
        _shove.get("wire_delta_mm")), flush=True)
    for n, reason in sorted(getattr(result, "failed_reasons", {}).items()):
        print("  FAILED %s: %s" % (n, reason), flush=True)

    snaps = dict(info.get("stage_trees", {}) or {})
    before_tree = snaps.get("routed", result.pcb_tree)
    before_pcb.write_text(to_sexpr(before_tree) + "\n")
    after_pcb.write_text(to_sexpr(result.pcb_tree) + "\n")
    pickle.dump({n: (list(getattr(r, "branches", ()) or []),
                     list(getattr(r, "arc_pieces", ()) or []))
                 for n, r in (getattr(result, "net_routes", None) or {}).items()},
                open(routes_pkl, "wb"))
    print("wrote %s and %s (%.0fs)" % (
        before_pcb, after_pcb, time.perf_counter() - t0), flush=True)

    _clr_rep = info.get("clearance_report") or {}
    rec = {
        "board": board, "seed": seed, "jitter_mm": jitter_mm,
        "prefix": prefix,
        "placed": placed["out"],
        "before": str(before_pcb), "after": str(after_pcb),
        "routes_pkl": str(routes_pkl),
        "legal": bool(final and final.get("legal")),
        "place_stages": [
            {k: st[k] for k in ("stage", "stop", "legal", "overlaps", "walls")
             if k in st}
            for st in placed.get("stages", [])],
        "tidy_metrics": tm,
        "nets_total": len(nets),
        "nets_routed": result.nets_routed,
        "nets_failed": result.nets_failed,
        "failed_reasons": dict(getattr(result, "failed_reasons", {}) or {}),
        "wire_mm": round(result.total_wire_mm, 1),
        "arcs_added": result.arcs_added,
        "connectivity_splits": dict(info.get("connectivity_splits") or {}),
        "copper_shorts": dict(info.get("copper_shorts") or {}),
        # Nets whose copper sign-off strip removed from the shipped board
        # (net -> reason). The attempt itself lives in the before snapshot.
        "stripped_nets": dict(info.get("stripped_nets") or {}),
        # Terminal-clearance verdict (ADR 0045 gate). Flagged nets keep
        # their copper (keep+report policy) — the engine's own verdict
        # travels with the run next to kicad-cli's DRC sidecar.
        "clearance_clean": bool(info.get("clearance_clean", True)),
        "clearance_flagged": {
            _n: {"reason": _d.get("reason"),
                 "min_margin_mm": (
                     round(_d["min_margin_mm"], 3)
                     if _d.get("min_margin_mm") is not None else None),
                 "n_pressured": _d.get("n_pressured")}
            for _n in _clr_rep.get("failed") or []
            for _d in [_clr_rep.get("nets", {}).get(_n) or {}]},
        "relief": {"changed": info.get("shove_changed"),
                   "adopted": _shove.get("adopted"),
                   "wire_delta_mm": _shove.get("wire_delta_mm")},
        "wall_s": round(time.perf_counter() - t0, 1),
    }
    if not gallery:
        return rec

    pre = board_model(parse_file(str(before_pcb)))
    post = board_model(parse_file(str(after_pcb)))
    dirty = (set(info.get("connectivity_splits", {}))
             | set(info.get("copper_shorts", {})))
    copper_nets = sorted(
        {t.net_name for t in list(pre.tracks) + list(pre.arcs)
         + list(post.tracks) + list(post.arcs)}
        | {v.net_name for v in list(pre.vias) + list(post.vias)},
        key=str)
    picks = []
    for net in copper_nets:
        if net is None:
            continue
        pre_items = _net_items(pre, net)
        post_items = _net_items(post, net)
        if not pre_items and not post_items:
            continue
        pre_keys = set(k for k, _, _ in pre_items)
        post_keys = set(k for k, _, _ in post_items)
        changed = [pts for k, _, pts in pre_items + post_items
                   if (k in pre_keys) != (k in post_keys)]
        if changed:
            xs = [p[0] for pts in changed for p in pts]
            ys = [p[1] for pts in changed for p in pts]
            box = (min(xs), min(ys), max(xs), max(ys))
            tag = "changed"
        else:
            bb = net_bbox(post, net) or net_bbox(pre, net)
            if bb is None:
                continue
            box = bb
            tag = "same"
        cap = "%s [%s]%s" % (net, tag,
                             " AUDIT-FAIL" if net in dirty else "")
        picks.append((net, cap, box))
    print("%d nets with copper, %d changed" % (
        len(picks), sum(1 for p in picks if "[changed]" in p[1])), flush=True)
    gallery_html.write_text(net_pair_html(
        str(before_pcb), str(after_pcb), picks,
        "%s seed %d: all nets before/after" % (board, seed),
        "Placed (jitter %.2fmm, seed %d) then routed (before) vs shipped "
        "copper (after) from one product run. Placed-pose tidy metrics: "
        "m_orient %.3f, m_row %.3f, m_col %.3f, fill %.3f, m_gap %.3f. "
        "Bright pink = F.Cu, bright "
        "blue = B.Cu, dimmed full board behind. AUDIT-FAIL marks nets "
        "the final-copper audit rejected."
        % (jitter_mm, seed, tm["m_orient"], tm["m_row"], tm["m_col"],
           tm["fill"], tm["m_gap"])))
    print("wrote %s" % gallery_html, flush=True)
    rec["gallery"] = str(gallery_html)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--board", default="tube111", choices=["tube111", "dccf"])
    ap.add_argument("--seed", type=int, default=5,
                    help="drives the placement jitter RNG *and* the routing refine seed")
    ap.add_argument("--jitter-mm", type=float, default=1.0,
                    help="seeded pre-place footprint perturbation in mm (always on)")
    ap.add_argument("--max-iterations", type=int, default=1000,
                    help="place-stage sim iterations (legalize rounds run "
                         "at 80%% of it)")
    ap.add_argument("--legalize-passes", type=int, default=1,
                    help="legalize rounds before tidy (2 = place, legalize, "
                         "legalize, tidy)")
    ap.add_argument("--halo-mm", type=float, default=0.0,
                    help="override wall_halo_m (mm) on legalize/tidy to leave "
                         "more room between parts (0 = filed 0.5 mm presets)")
    ap.add_argument("--outdir", default="/tmp")
    ap.add_argument("--prefix", default=None,
                    help="default: <board>_s<seed>")
    ap.add_argument("--effort", type=float, default=2.0)
    # No lift knobs: the gallery always runs engine defaults
    # (RoutingParams). Experiments override programmatically via
    # RoutingParams.from_dict (see scripts/sweep_params.py), never here.
    ap.add_argument("--no-gallery", action="store_true")
    ap.add_argument("--no-tidy", action="store_true",
                    help="Skip the tidy placement stage; route from legalize pose.")
    args = ap.parse_args()
    run_seed(args.board, args.seed, Path(args.outdir),
             jitter_mm=args.jitter_mm, effort=args.effort,
             max_iterations=args.max_iterations,
             legalize_passes=args.legalize_passes,
             halo_mm=args.halo_mm, skip_tidy=args.no_tidy,
             gallery=not args.no_gallery, prefix=args.prefix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
