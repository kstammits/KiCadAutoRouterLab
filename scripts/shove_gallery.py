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
from kicad_autorouter.routing.flow import shove_relax_board  # noqa: E402
from kicad_autorouter.routing.pipeline import RoutingParams  # noqa: E402
from kicad_autorouter.routing.shove_measure import (  # noqa: E402
    measure_spark,
    order_by_pressure,
)
from kicad_autorouter.routing.shove_propose import propose_shove  # noqa: E402
from kicad_autorouter.sexpr import parse_file  # noqa: E402
from kicad_autorouter.svg_render import render_board_svg  # noqa: E402
from scripts.seed_gallery import (  # noqa: E402
    _master_svg,
    _net_items,
    _panel_svg,
)

_HIT = "#ff5252"
_HIT_WORST = "#e74c3c"


def _xy(p):
    try:
        return (float(p.x_mm), float(p.y_mm))
    except AttributeError:
        return (float(p[0]), float(p[1]))


def _max_kink_deg(tracks) -> float:
    """Max joint kink over track copper (0 = all straight).

    Degree-2 shared endpoints only; tees/endpoints excluded. Order-free:
    kink is the angle between (joint − far1) and (far2 − joint), which
    is symmetric under segment swap. Reviews V shapes numerically.
    """
    import math

    adj = {}
    for t in tracks or ():
        try:
            s, e = _xy(t.start), _xy(t.end)
        except (TypeError, ValueError, AttributeError):
            continue
        if math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-9:
            continue
        adj.setdefault((round(s[0], 6), round(s[1], 6)), []).append((s, e))
        adj.setdefault((round(e[0], 6), round(e[1], 6)), []).append((s, e))
    worst = 0.0
    for (kx, ky), segs in adj.items():
        if len(segs) != 2:
            continue
        # far ends: the endpoint of each segment that is not the joint
        def _far(seg):
            s, e = seg
            sk = (round(s[0], 6), round(s[1], 6))
            return e if sk == (kx, ky) else s
        f1, f2 = _far(segs[0]), _far(segs[1])
        ux, uy = kx - f1[0], ky - f1[1]
        vx, vy = f2[0] - kx, f2[1] - ky
        nu, nv = math.hypot(ux, uy), math.hypot(vx, vy)
        if nu <= 1e-12 or nv <= 1e-12:
            continue
        cos_a = max(-1.0, min(1.0, (ux * vx + uy * vy) / (nu * nv)))
        worst = max(worst, math.degrees(math.acos(cos_a)))
    return worst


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


_ROOM = "#35d07f"


def _margin_dots(points_with_margin, rule, r=0.18):
    """Dots colored by margin: red still tight, green room gained."""
    els = []
    for x, y, m in points_with_margin:
        col = _ROOM if m >= rule else _HIT
        els.append('<circle cx="%.3f" cy="%.3f" r="%.3f" fill="%s" opacity="0.9"/>'
                   % (x, y, r, col))
    return "".join(els)


def build_hit_rows(model, nets, clearance_mm):
    """Review rows: (spark net, neighbor, hits, worst, stats)."""
    rows = []
    for net in nets:
        try:
            rep = measure_spark(model, net, clearance_mm=clearance_mm)
        except Exception as exc:  # noqa: BLE001 — scan must not stop
            print("  %s: ERROR %s" % (net, exc), flush=True)
            continue
        if not rep["n_pressured"]:
            continue
        hits = [s for s in rep["samples"]
                if s.margin_mm < rep["clearance_mm"]]
        if not hits:
            continue
        worst = min(hits, key=lambda s: s.margin_mm)
        neighbor = worst.nearest_net or (rep["neighbors"][:1] or [None])[0]
        force = sum(max(0.0, rep["clearance_mm"] - s.margin_mm) ** 2
                    for s in hits)
        rows.append((net, neighbor, hits, worst,
                     {"min_margin_mm": rep["min_margin_mm"],
                      "pressure_len_mm": rep["pressure_len_mm"],
                      "force": force}))
    return rows


def build_proposal_rows(model, nets, clearance_mm):
    """Proposal rows: adopted -> before/candidate, skipped -> hit row.

    Each row is ``(kind, net, payload)`` with kind ``"proposal"`` (payload
    is the ``propose_shove`` dict) or ``"hits"`` (payload is a hit row
    tuple, with the skip reason appended to its stats caption).
    """
    rows = []
    for net in nets:
        try:
            p = propose_shove(model, net, clearance_mm=clearance_mm)
        except Exception as exc:  # noqa: BLE001 — scan must not stop
            print("  %s: ERROR %s" % (net, exc), flush=True)
            continue
        if p.get("adopted"):
            rows.append(("proposal", net, p))
            continue
        rep = p.get("report") or {}
        samples = rep.get("samples", [])
        hits = [s for s in samples if s.margin_mm < clearance_mm]
        worst = min(hits, key=lambda s: s.margin_mm) if hits else None
        nbrs = rep.get("neighbors", []) or []
        neighbor = ((worst.nearest_net if worst else None)
                    or (nbrs[0] if nbrs else None))
        rows.append(("hits", net, (net, neighbor, hits, worst,
                                   {"note": p.get("reason", "skipped")})))
    return rows


def proposal_pair_html(model, rows, title, subtitle, clearance_mm):
    """One page: adopted rows show before vs vetted candidate (shared crop).

    Skipped rows fall back to hits-vs-neighbor with the skip reason.
    Candidate copper is scratch-model geometry (never written); titles
    say so on every row.
    """
    bg = render_board_svg(model)
    parts = ['<html><head><meta charset="utf-8"><title>%s</title></head>'
             '<body style="background:#0d1118;color:#ddd;font-family:sans-serif;max-width:1040px">'
             '<h1>%s</h1><p>%s</p>' % (html.escape(title), html.escape(title), subtitle)]
    parts.append(_master_svg(bg, "gal-shove"))
    disp_w = 490

    def _size(w, h):
        return int(min(640, max(140, disp_w * h / max(w, 1e-6))))

    for row in rows:
        kind, net, payload = row
        if kind == "proposal":
            p = payload
            before = [(x, y) for x, y, _ in p["peak_before"]]
            after = [(x, y) for x, y, _ in p["peak_after"]]
            vb, w, h = _vb(before + after, 3.0)
            left_items = (_net_items(model, net)
                          + [(("hit",), _hits_svg(
                              before,
                              tuple(before[0]) if before else None), [])])
            cand_model = p["candidate_model"]
            right_items = (_net_items(cand_model, net)
                           + [(("room",),
                               _margin_dots(p["peak_after"],
                                            clearance_mm), [])])
            nchains = len(p.get("chains", [p.get("chain")]))
            cap = ("margin %.2f-&gt;%.2fmm · wire +%.2fmm · friction %.2f · "
                   "kink max %.0f-&gt;%.0f° · %d chain%s · "
                   "vetted proposal, NOT WRITTEN" % (
                       p["margin_before_mm"], p["margin_after_mm"],
                       p["wire_after_mm"] - p["wire_before_mm"],
                       p["friction_mm2"],
                       p.get("kink_before_deg", 0.0) or 0.0,
                       p.get("kink_after_deg", 0.0) or 0.0,
                       nchains, "" if nchains == 1 else "s"))
            parts.append("<h2>%s — %s</h2>" % (html.escape(net), cap))
            parts.append('<div style="display:flex;gap:8px">')
            parts.append("<div>before (tight dots)<br>%s</div>"
                         % _panel_svg("gal-shove", left_items,
                                      vb, disp_w, _size(w, h)))
            parts.append("<div>after shove-post-pass (green = room)<br>%s</div>"
                         % _panel_svg("gal-shove", right_items,
                                      vb, disp_w, _size(w, h)))
            parts.append("</div>")
            print("  %s: proposal margin %.3f->%.3f" %
                  (net, p["margin_before_mm"],
                   p["margin_after_mm"]), flush=True)
            continue
        _, net, payload = row
        spark, neighbor, hits, worst, stats = payload
        note = stats.get("note", "")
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
        parts.append("<h2>%s — skipped: %s</h2>"
                     % (html.escape(net), html.escape(note)))
        parts.append('<div style="display:flex;gap:8px">')
        parts.append("<div>hits (%d)<br>%s</div>"
                     % (len(hits), _panel_svg("gal-shove", spark_with_dots,
                                              vb_left, disp_w, _size(wl, hl))))
        parts.append("<div>neighbor %s in context<br>%s</div>"
                     % (html.escape(neighbor or "?"),
                        _panel_svg("gal-shove", nbr_items,
                                   vb_right, disp_w, _size(wr, hr))))
        parts.append("</div>")
        print("  %s: skipped (%s)" % (net, note), flush=True)
    parts.append("</body></html>")
    return "\n".join(parts)


def build_trajectory_rows(board_path, nets, clearance_mm, passes, scope):
    """Smoothing trajectories: one real shove run, per-sweep snapshots.

    Runs ``shove_relax_board`` (the same code the server ships) with
    ``record_sweeps`` and returns ``(model, rows, quiet)``: rows are
    ``("traj", net, {"cols": [(board, caption)], "stats": {...}})``
    with one column per completed sweep, quiet nets listed separately.
    Nothing is written — the filed board stays untouched.
    """
    tree = parse_file(board_path)
    model = board_model(tree)
    try:
        _, info = shove_relax_board(
            tree, RoutingParams(), list(nets),
            passes=passes, pressure_mm=clearance_mm, scope=scope,
            record_sweeps=True)
    except Exception as exc:  # noqa: BLE001 — scan must not stop
        print("  trajectory run failed: %s" % exc, flush=True)
        return model, [], list(nets), {n: "run failed" for n in nets}
    report = info.get("shove_report", {}) or {}
    trees = info.get("sweep_trees", []) or []
    nets_trail = report.get("nets", {}) or {}
    boards = [model] + list(trees)
    rows, quiet = [], []
    for net in nets:
        trail = (nets_trail.get(net, {}) or {}).get("sweeps", []) or []
        if not trail:
            quiet.append(net)
            continue
        by_sweep = {}
        for t in trail:
            by_sweep.setdefault(int(t.get("sweep", 0)), []).append(t)
        # Captions reuse the proposal trail (same machinery as the
        # header and the single-proposal gallery) so every number on
        # the page agrees; the dots are re-measured per column and
        # fade independently as the copper relaxes.
        cols = []
        prev_margin = trail[0].get("margin_before_mm") or 0.0
        prev_kink = trail[0].get("kink_before_deg") or 0.0
        for i, board in enumerate(boards):
            if i == 0:
                cap_core = "filed"
                margin, kink = prev_margin, prev_kink
            else:
                steps = by_sweep.get(i - 1, [])
                if steps:
                    last = steps[-1]
                    margin = last.get("margin_after_mm") or 0.0
                    kink = last.get("kink_after_deg") or 0.0
                    prev_margin, prev_kink = margin, kink
                    moves = max(int(s.get("runs_combined", 1) or 1)
                                for s in steps)
                    cap_core = ("sweep %d: step %smm%s" %
                                (i - 1, "+".join(
                                    "%.2f" % float(s.get("step_mm", 0.0)
                                                   or 0.0)
                                    for s in steps),
                                 " ×%d moves" % moves if moves > 1 else ""))
                else:
                    margin, kink = prev_margin, prev_kink
                    cap_core = "sweep %d: quiet" % (i - 1)
            try:
                rep = measure_spark(board, net,
                                    clearance_mm=clearance_mm)
                hits = [(s.x_mm, s.y_mm) for s in rep["samples"]
                        if s.margin_mm < clearance_mm]
            except Exception:  # noqa: BLE001 — one column never stops the row
                hits = []
            cap = ("%s · margin %.2fmm · kink %.0f°"
                   % (cap_core, margin, kink))
            cols.append((board, cap, hits))
        wire = sum(float(t.get("wire_delta_mm", 0.0) or 0.0)
                   for t in trail)
        first, last = trail[0], trail[-1]
        rows.append(("traj", net, {
            "cols": cols,
            "margin_before": first.get("margin_before_mm"),
            "margin_after": last.get("margin_after_mm"),
            "kink_before": first.get("kink_before_deg"),
            "kink_after": last.get("kink_after_deg"),
            "wire_delta": wire,
            "steps": [t.get("step_mm") for t in trail],
        }))
    # Per-net skip reasons (the trajectory's "why didn't it move"):
    # report passes record adopted + skipped per sweep; the last
    # reason per net is what the reviewer needs.
    skipped = {}
    for p in (info.get("shove_report", {}) or {}).get("passes", []):
        sk = p.get("skipped", {})
        tag = "sweep %s" % p.get("sweep", "?")
        if isinstance(sk, dict):
            for net, reason in sk.items():
                skipped[net] = "%s (%s)" % (reason, tag)
        elif isinstance(sk, (list, tuple)):
            for net in sk:
                skipped.setdefault(net, "nothing pressured (%s)" % tag)
    return model, rows, quiet, skipped


def trajectory_html(model, rows, quiet, skipped, title, subtitle,
                    clearance_mm, passes):
    """One page: per moved net, a column per sweep (filed -> final).

    Shared crop per row so the smoothing reads left-to-right; each
    column captions its sweep step, re-measured margin, and kink.
    All copper is scratch geometry (never written); titles say so.
    Quiet nets list their last skip reason — the trajectory's
    "why didn't it move".
    """
    bg = render_board_svg(model)
    parts = ['<html><head><meta charset="utf-8"><title>%s</title></head>'
             '<body style="background:#0d1118;color:#ddd;font-family:sans-serif;max-width:1240px">'
             '<h1>%s</h1><p>%s</p>' % (html.escape(title), html.escape(title), subtitle)]
    parts.append(_master_svg(bg, "gal-traj"))
    if quiet:
        why = "; ".join("%s — %s" % (n, skipped.get(n, "no adoption"))
                        for n in quiet)
        parts.append("<p>quiet (no adoption in %d passes): %s</p>"
                     % (passes, html.escape(why)))
    disp_w = 300

    def _size(w, h):
        return int(min(640, max(140, disp_w * h / max(w, 1e-6))))

    for kind, net, payload in rows:
        assert kind == "traj"
        cols = payload["cols"]
        steps = "+".join("%.2f" % float(s or 0.0)
                         for s in payload["steps"])
        cap = ("margin %.2f-&gt;%.2fmm · wire %+.2fmm · "
               "kink %.0f-&gt;%.0f° · steps [%s] · "
               "vetted trajectory, NOT WRITTEN" % (
                   payload["margin_before"] or 0.0,
                   payload["margin_after"] or 0.0,
                   payload["wire_delta"],
                   payload["kink_before"] or 0.0,
                   payload["kink_after"] or 0.0, steps))
        parts.append("<h2>%s — %s</h2>" % (html.escape(net), cap))
        crop_pts = []
        col_items = []
        for board, col_cap, hits in cols:
            items = _net_items(board, net)
            dots = _hits_svg(hits, tuple(hits[0]) if hits else None)
            col_items.append((items + [(("hit",), dots, [])], col_cap))
            for _, _, pts in items:
                crop_pts.extend(pts)
            crop_pts.extend(hits)
        if not crop_pts:
            continue
        vb, w, h = _vb(crop_pts, 3.0)
        parts.append('<div style="display:flex;gap:8px;flex-wrap:wrap">')
        for items, col_cap in col_items:
            parts.append("<div>%s<br>%s</div>"
                         % (html.escape(col_cap),
                            _panel_svg("gal-traj", items,
                                       vb, disp_w, _size(w, h))))
        parts.append("</div>")
        print("  %s: %s" % (net, cap.replace("&gt;", ">")),
              flush=True)
    parts.append("</body></html>")
    return "\n".join(parts)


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


def _top_n_nets(model, clearance_mm, top_n):
    """Worst-pressure nets, single scan (no double measure)."""
    nets = sorted({t.net_name for t in model.tracks if t.net_name}
                    | {a.net_name for a in model.arcs if a.net_name})
    reps = []
    for net in nets:
        try:
            reps.append(measure_spark(model, net,
                                      clearance_mm=clearance_mm))
        except Exception:  # noqa: BLE001 — scan must not stop
            continue
    order = order_by_pressure(
        [r for r in reps if r["n_pressured"]])[:max(1, top_n)]
    return order, {r["net"]: r for r in reps}


def _render_one(board_path, nets, clearance_mm, proposal, out_path,
                trajectory=False, passes=4, scope="all"):
    """Render one instance page; return the row summary list."""
    if trajectory:
        model, rows, quiet, skipped = build_trajectory_rows(
            board_path, nets, clearance_mm, passes, scope)
        subtitle = ("one real shove run (%d passes, scope %s) on filed "
                    "DRC-clean copper — columns read filed -&gt; final, "
                    "re-measured per sweep (scratch geometry, NOT WRITTEN). "
                    "Red dots are still-tight samples; quiet nets name "
                    "their last skip reason." % (passes, scope))
        page = trajectory_html(model, rows, quiet, skipped,
                               "shove smoothing trajectories",
                               subtitle, clearance_mm, passes)
        Path(out_path).write_text(page)
        print("wrote %s (%d bytes, %d rows, %d quiet)"
              % (out_path, len(page), len(rows), len(quiet)), flush=True)
        return [("traj", net, payload) for _, net, payload in rows] + \
            [("quiet", net, skipped.get(net, "")) for net in quiet]
    model = board_model(parse_file(board_path))
    if proposal:
        rows = build_proposal_rows(model, nets, clearance_mm)
        subtitle = ("filed DRC-clean copper vs vetted shove-post-pass proposal "
                    "(scratch geometry, NOT WRITTEN) — green dots are room "
                    "gained. Skipped rows show why (wedged/frozen).")
        page = proposal_pair_html(model, rows, "shove post-pass proposals",
                                  subtitle, clearance_mm)
    else:
        rows = build_hit_rows(model, nets, clearance_mm)
        subtitle = ("filed DRC-clean copper, nothing moved — left: tight-but-clean "
                    "hits (&lt; %.2fmm); right: the neighbor that would need to yield, "
                    "in context. Room judgment is yours." % clearance_mm)
        page = hits_pair_html(model, rows, "spark hits vs neighbors",
                              subtitle, clearance_mm)
    Path(out_path).write_text(page)
    print("wrote %s (%d bytes, %d rows)" % (out_path, len(page), len(rows)),
          flush=True)
    return rows


def _write_index(outdir, entries, clearance_mm):
    parts = ['<html><head><meta charset="utf-8"><title>shove batch</title></head>'
             '<body style="background:#0d1118;color:#ddd;font-family:sans-serif;max-width:1040px">'
             '<h1>shove batch — %d instances, tight-but-clean &lt; %.2fmm</h1>'
             '<table border="1" cellpadding="4"><tr><th>board</th><th>adopted</th>'
             '<th>force relieved</th><th>worst skip</th></tr>'
             % (len(entries), clearance_mm)]
    for stem, rows, kind in entries:
        if kind == "trajectory":
            moved = [r for r in rows if r[0] == "traj"]
            quiet_reasons = [r[2] for r in rows
                             if r[0] == "quiet" and r[2]]
            quiet_n = sum(1 for r in rows if r[0] == "quiet")
            wire = sum(r[2].get("wire_delta", 0.0) or 0.0
                       for r in moved)
            worst = (quiet_reasons[0][:64] if quiet_reasons else "-")
            parts.append("<tr><td><a href='%s.html'>%s</a></td><td>%d moved / %d quiet</td>"
                         "<td>%+.2fmm wire</td><td>%s</td></tr>"
                         % (stem, html.escape(stem), len(moved), quiet_n,
                            wire, html.escape(worst)))
        elif kind == "proposal":
            adopted = [(r[2]["margin_before_mm"], r[2]["margin_after_mm"])
                       for r in rows if r[0] == "proposal"]
            force = sum(r[2].get("force_before", 0.0)
                        - r[2].get("force_after", 0.0) for r in rows
                        if r[0] == "proposal")
            skips = [r[2][4].get("note", "") for r in rows if r[0] == "hits"]
            worst = skips[0] if skips else "-"
            parts.append("<tr><td><a href='%s.html'>%s</a></td><td>%d</td>"
                         "<td>%.3f</td><td>%s</td></tr>"
                         % (stem, html.escape(stem), len(adopted), force,
                            html.escape(worst)))
        else:
            parts.append("<tr><td><a href='%s.html'>%s</a></td>"
                         "<td colspan='3'>%d hit rows</td></tr>"
                         % (stem, html.escape(stem), len(rows)))
    parts.append("</table></body></html>")
    Path(outdir, "index.html").write_text("\n".join(parts))
    print("wrote %s/index.html" % outdir, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default="tests/fixtures/tube111.kicad_pcb")
    ap.add_argument("--nets", nargs="*", default=None,
                    help="spark nets (default: worst --top-n by pressure)")
    ap.add_argument("--top-n", type=int, default=6,
                    help="worst-pressure nets per instance when --nets omitted")
    ap.add_argument("--clearance-mm", type=float, default=0.5,
                    help="display threshold: tight-but-clean band (not DRC)")
    ap.add_argument("--proposal", action="store_true",
                    help="right panel shows the vetted shove candidate "
                         "(adopted) or the skip reason (wedged/frozen)")
    ap.add_argument("--out", default="/tmp/shove_hits.html")
    ap.add_argument("--batch", nargs="*", default=None,
                    help="board paths for a multi-instance batch "
                         "(one page each + index)")
    ap.add_argument("--outdir", default="/tmp/shove_batch",
                    help="batch output directory")
    ap.add_argument("--trajectory", action="store_true",
                    help="one real shove run per board with per-sweep "
                         "columns (smoothing trajectory, NOT WRITTEN)")
    ap.add_argument("--passes", type=int, default=4,
                    help="sweeps for --trajectory (1-4)")
    ap.add_argument("--scope", default="all",
                    help="shove scope for --trajectory "
                         "(selected/signal/power/all)")
    args = ap.parse_args()

    if args.batch:
        outdir = Path(args.outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        entries = []
        for board_path in args.batch:
            stem = Path(board_path).stem
            model = board_model(parse_file(board_path))
            if args.nets:
                nets = list(args.nets)
            else:
                order, _ = _top_n_nets(model, args.clearance_mm, args.top_n)
                nets = list(order)
            rows = _render_one(board_path, nets, args.clearance_mm,
                               args.proposal, str(outdir / (stem + ".html")),
                               trajectory=args.trajectory,
                               passes=args.passes, scope=args.scope)
            entries.append((stem, rows,
                            "trajectory" if args.trajectory
                            else ("proposal" if args.proposal else "hits")))
        _write_index(outdir, entries, args.clearance_mm)
        return

    model = board_model(parse_file(args.board))
    if args.nets:
        nets = list(args.nets)
    else:
        order, _ = _top_n_nets(model, args.clearance_mm, args.top_n)
        nets = list(order)
    rows = _render_one(args.board, nets, args.clearance_mm,
                       args.proposal, args.out,
                       trajectory=args.trajectory,
                       passes=args.passes, scope=args.scope)


if __name__ == "__main__":
    main()
