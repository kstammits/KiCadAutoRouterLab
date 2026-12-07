"""Spark instrumentation: walk a net's copper, feel its neighbors.

Measurement only — never moves copper. The problem with shoving today
is we have no uniform adjustment model for ``Track`` (start/end) plus
``ArcTrack`` (start/mid/end) plus vias, so this module first answers
"what would a spark feel?" in board millimeters:

- :func:`spark_path` flattens one net's tracks + arcs into uniform
  per-layer centerline runs (arcs densely sampled along the true
  circular arc, same as the plan-view helper in tests).
- :func:`measure_spark` walks those runs at a uniform step and reports
  the closest foreign-copper approach per sample plus pressure
  aggregates (length under clearance, worst deficit, neighbor set).
- :func:`order_by_pressure` ranks caller-supplied net lists worst-first
  so the caller (GUI queue / script) decides the sweep order.

Foreign copper here is pads (true copper polygons), vias (discs), and
other nets' tracks/arcs (centerline minus half widths). Own-net copper
is excluded. Layering mirrors the emit gate: THT pads span every
copper layer, SMD pads live on their footprint layer only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from ..board_model.copper import pad_copper_polygon, pad_present_on_layer
from ..board_model.query import sample_circular_arc
from .measure import measure_net_copper

# Uniform spark sampling step (mm). Fine enough to catch sub-mm
# pressure bands, coarse enough to stay cheap on big nets.
SPARK_STEP_MM = 0.2

# Arc flattening step (mm) — matches the plan-view helper density so
# long sweeps never bow off their samples.
ARC_SAMPLE_MM = 0.1


@dataclass(frozen=True)
class SparkSample:
    """One probe point on the spark net's centerline."""

    x_mm: float
    y_mm: float
    layer: str
    own_half_mm: float
    margin_mm: float  # inf when nothing foreign is near the routed layers
    nearest_net: Optional[str] = None
    nearest_kind: str = ""  # pad | via | track | arc
    push_ux: float = 0.0  # unit push away from the nearest foreign copper
    push_uy: float = 0.0


def estimate_force(deficit_mm: float, stiffness: float = 1.0) -> float:
    """Pressure force proxy for a sub-clearance sample (wire-mm-equivalent).

    Quadratic in the clearance deficit — the mirror of the d² board
    friction the mover pays: a 2x deeper squeeze pushes 4x harder, so
    gentle grazes whisper and hard squeezes shout. Zero at or above
    clearance. Pure ranking signal, never a verdict.
    """
    try:
        d = float(deficit_mm)
        k = float(stiffness)
    except (TypeError, ValueError):
        return 0.0
    if not (d > 0.0 and k > 0.0):
        return 0.0
    return k * d * d


def _arc_points(s, m, e) -> List[Tuple[float, float]]:
    """Densely sampled on-arc points (true circle, chord fallback)."""
    sx, sy = float(s.x_mm), float(s.y_mm)
    mx, my = float(m.x_mm), float(m.y_mm)
    ex, ey = float(e.x_mm), float(e.y_mm)
    chord = math.hypot(ex - sx, ey - sy)
    n = max(16, int(chord / ARC_SAMPLE_MM) + 1)
    return [(float(x), float(y))
            for x, y in sample_circular_arc((sx, sy), (mx, my), (ex, ey), n)]


def spark_path(model, net_name: str) -> List[dict]:
    """Uniform centerline runs for one net's copper.

    Returns ``[{layer, width_mm, points: [(x, y), ...]}]`` — tracks as
    straight runs, arcs flattened via :func:`_arc_points`. Vias are
    topology breaks (never joints), so they split runs only in the
    sense they are not centerline; via sites are returned separately
    via :func:`spark_via_sites`. Deterministic order: model track
    order, then model arc order.
    """
    runs: List[dict] = []
    for track in getattr(model, "tracks", ()):
        if getattr(track, "net_name", None) != net_name:
            continue
        try:
            s = (float(track.start.x_mm), float(track.start.y_mm))
            e = (float(track.end.x_mm), float(track.end.y_mm))
            w = float(getattr(track, "width_mm", 0.0))
            layer = str(getattr(track, "layer", ""))
        except (TypeError, ValueError, AttributeError):
            continue
        if math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-9:
            continue
        runs.append({"layer": layer, "width_mm": w, "points": [s, e]})
    for arc in getattr(model, "arcs", ()):
        if getattr(arc, "net_name", None) != net_name:
            continue
        try:
            w = float(getattr(arc, "width_mm", 0.0))
            layer = str(getattr(arc, "layer", ""))
            pts = _arc_points(arc.start, arc.mid, arc.end)
        except (TypeError, ValueError, AttributeError):
            continue
        if len(pts) < 2:
            continue
        runs.append({"layer": layer, "width_mm": w, "points": pts})
    return runs


def spark_via_sites(model, net_name: str) -> List[dict]:
    """Via sites of one net (anchors, not spark path)."""
    sites = []
    for via in getattr(model, "vias", ()):
        if getattr(via, "net_name", None) != net_name:
            continue
        try:
            pos = via.position
            sites.append({
                "x_mm": float(pos.x_mm),
                "y_mm": float(pos.y_mm),
                "size_mm": float(via.size_mm),
                "drill_mm": float(getattr(via, "drill_mm", 0.0) or 0.0),
                "layers": tuple(getattr(via, "layers", ()) or ()),
            })
        except (TypeError, ValueError, AttributeError):
            continue
    return sites


def _foreign_shapes(model, net_name: str):
    """Foreign copper grouped for margin probes.

    Returns ``(pad_polys_by_layer, via_discs_by_layer, foreign_lines_by_layer)``
    where pad/via entries carry their net and foreign lines carry
    ``(LineString, half_mm, net, kind)``. Zones/pours are passable and
    excluded; keepouts are not copper and excluded.
    """
    copper_layers = list(getattr(model, "copper_layers", ()) or ("F.Cu", "B.Cu"))
    pad_polys: Dict[str, list] = {layer: [] for layer in copper_layers}
    via_discs: Dict[str, list] = {layer: [] for layer in copper_layers}
    foreign_lines: Dict[str, list] = {layer: [] for layer in copper_layers}

    for fp in getattr(model, "footprints", ()):
        fp_layer = getattr(fp, "layer", "")
        for pad in getattr(fp, "pads", ()):
            if getattr(pad, "net_name", None) == net_name:
                continue
            try:
                poly = pad_copper_polygon(pad)
            except Exception:
                continue
            if poly.is_empty:
                continue
            for layer in copper_layers:
                try:
                    present = pad_present_on_layer(pad, fp_layer, layer, copper_layers)
                except Exception:
                    present = (layer == fp_layer)
                if present:
                    pad_polys[layer].append((poly, getattr(pad, "net_name", None)))
    for via in getattr(model, "vias", ()):
        if getattr(via, "net_name", None) == net_name:
            continue
        try:
            pos = via.position
            disc = Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                float(via.size_mm) / 2.0)
        except Exception:
            continue
        if disc.is_empty:
            continue
        via_layers = tuple(getattr(via, "layers", ()) or ())
        targets = [layer for layer in copper_layers
                   if (not via_layers or layer in via_layers)]
        for layer in targets:
            via_discs[layer].append((disc, getattr(via, "net_name", None)))
    for track in getattr(model, "tracks", ()):
        if getattr(track, "net_name", None) == net_name:
            continue
        try:
            w = float(getattr(track, "width_mm", 0.0)) / 2.0
            seg = LineString([(float(track.start.x_mm), float(track.start.y_mm)),
                              (float(track.end.x_mm), float(track.end.y_mm))])
            layer = str(getattr(track, "layer", ""))
        except (TypeError, ValueError, AttributeError):
            continue
        if seg.is_empty or layer not in foreign_lines:
            continue
        foreign_lines[layer].append((seg, w, getattr(track, "net_name", None), "track"))
    for arc in getattr(model, "arcs", ()):
        if getattr(arc, "net_name", None) == net_name:
            continue
        try:
            w = float(getattr(arc, "width_mm", 0.0)) / 2.0
            layer = str(getattr(arc, "layer", ""))
            pts = _arc_points(arc.start, arc.mid, arc.end)
        except (TypeError, ValueError, AttributeError):
            continue
        if len(pts) < 2 or layer not in foreign_lines:
            continue
        foreign_lines[layer].append(
            (LineString(pts), w, getattr(arc, "net_name", None), "arc"))
    return pad_polys, via_discs, foreign_lines


def _resample(points: Sequence[Tuple[float, float]],
              step_mm: float = SPARK_STEP_MM) -> List[Tuple[float, float]]:
    """Uniform-step resample of a polyline (endpoints always kept)."""
    pts = [(float(x), float(y)) for x, y in points]
    if len(pts) < 2:
        return list(pts)
    line = LineString(pts)
    length = float(line.length)
    if length <= 1e-9:
        return [pts[0]]
    n = max(1, int(math.ceil(length / step_mm)))
    return [(float(line.interpolate(length * i / n).x),
             float(line.interpolate(length * i / n).y))
            for i in range(n + 1)]


def _probe_point(x: float, y: float, layer: str, own_half: float,
               pad_polys, via_discs, foreign_lines) -> tuple:
    """Closest foreign approach of one centerline point.

    Returns ``(margin_mm, nearest_net, nearest_kind, push_ux, push_uy)``;
    margin is ``inf`` when nothing foreign shares the layer. Push is the
    unit vector away from the nearest foreign copper (zero when clean
    or touching exactly).
    """
    best = float("inf")
    best_net: Optional[str] = None
    best_kind = ""
    best_nx: Optional[float] = None
    best_ny: Optional[float] = None
    pt = Point(x, y)

    def _note(candidate: float, nx: Optional[float],
              ny: Optional[float], net, kind) -> None:
        nonlocal best, best_net, best_kind, best_nx, best_ny
        if candidate < best:
            best, best_net, best_kind = candidate, net, kind
            best_nx, best_ny = nx, ny

    for poly, pname in pad_polys.get(layer, ()):
        try:
            d = float(poly.distance(pt)) - own_half
        except Exception:
            continue
        nx = ny = None
        if d < best:
            try:
                _, near = nearest_points(pt, poly)
                nx, ny = float(near.x), float(near.y)
            except Exception:
                pass
            _note(d, nx, ny, pname, "pad")
            if best <= 1e-9:
                break
    if best > 1e-9:
        for disc, vname in via_discs.get(layer, ()):
            try:
                d = float(disc.distance(pt)) - own_half
            except Exception:
                continue
            if d < best:
                nx = ny = None
                try:
                    _, near = nearest_points(pt, disc)
                    nx, ny = float(near.x), float(near.y)
                except Exception:
                    pass
                _note(d, nx, ny, vname, "via")
                if best <= 1e-9:
                    break
    if best > 1e-9:
        for fseg, fhalf, fname, fkind in foreign_lines.get(layer, ()):
            try:
                proj = fseg.interpolate(fseg.project(pt))
                d = (float(pt.distance(proj)) - own_half - float(fhalf))
            except Exception:
                continue
            if d < best:
                try:
                    nx, ny = float(proj.x), float(proj.y)
                except Exception:
                    nx = ny = None
                _note(d, nx, ny, fname, fkind)
                if best <= 1e-9:
                    break
    ux = uy = 0.0
    if best != float("inf") and best_nx is not None:
        dx, dy = x - best_nx, y - best_ny
        n = math.hypot(dx, dy)
        if n > 1e-9:
            ux, uy = dx / n, dy / n
    return best, best_net, best_kind if best != float("inf") else "", ux, uy


def _probe_shapes(model, net_name: str):
    """Foreign-shape tables shared by spark measurement and proposals."""
    return _foreign_shapes(model, net_name)




def measure_spark(model, net_name: str,
                  clearance_mm: float = 0.2,
                  step_mm: float = SPARK_STEP_MM) -> dict:
    """Walk one net's copper, report what the spark feels.

    Pure measurement — board untouched. Per uniform sample the margin
    is centerline distance minus half widths (own + foreign); pads/vias
    use polygon/disc distance minus own half. ``min_margin_mm`` is
    ``inf`` when no foreign copper shares a routed layer. ``pressure``
    aggregates cover the sub-clearance length the spark pushes
    against, worst deficit, and the neighbor set — everything a
    future single-net shove would need to rank and taper a move,
    without moving anything yet.
    """
    runs = spark_path(model, net_name)
    pad_polys, via_discs, foreign_lines = _foreign_shapes(model, net_name)
    samples: List[SparkSample] = []
    for run in runs:
        own_half = float(run["width_mm"]) / 2.0
        layer = run["layer"]
        for x, y in _resample(run["points"], step_mm):
            best, best_net, best_kind, ux, uy = _probe_point(
                x, y, layer, own_half, pad_polys, via_discs, foreign_lines)
            samples.append(SparkSample(x, y, layer, own_half, best,
                                       best_net, best_kind, ux, uy))

    margins = [s.margin_mm for s in samples if math.isfinite(s.margin_mm)]
    min_margin = min(margins) if margins else float("inf")
    try:
        rule = float(clearance_mm)
    except (TypeError, ValueError):
        rule = 0.2
    pressured = [s for s in samples if s.margin_mm < rule]
    pressure_len = len(pressured) * float(step_mm)
    worst_deficit = max((rule - s.margin_mm for s in pressured), default=0.0)
    neighbors = sorted({s.nearest_net for s in pressured if s.nearest_net})

    tracks = [t for t in getattr(model, "tracks", ()) if getattr(t, "net_name", None) == net_name]
    arcs = [a for a in getattr(model, "arcs", ()) if getattr(a, "net_name", None) == net_name]
    shape = measure_net_copper(tracks, arcs)

    return {
        "net": str(net_name),
        "n_runs": len(runs),
        "n_samples": len(samples),
        "step_mm": float(step_mm),
        "clearance_mm": rule,
        "wire_mm": float(shape.get("wire_mm", 0.0)),
        "sharps": int(shape.get("sharps", 0)),
        "traps": int(shape.get("traps", 0)),
        "arc_kinks": int(shape.get("arc_kinks", 0)),
        "min_margin_mm": min_margin,
        "pressure_len_mm": float(pressure_len),
        "worst_deficit_mm": float(worst_deficit),
        "n_pressured": len(pressured),
        "neighbors": neighbors,
        "samples": samples,
    }


def order_by_pressure(reports: Sequence[dict]) -> List[str]:
    """Worst-pressure-first net order (stable, deterministic).

    Sort key: smallest ``min_margin_mm`` first (inf sorts last), then
    largest ``pressure_len_mm``, then most sharps, then name. Pure
    function over caller-supplied reports — the engine never picks
    the net list itself.
    """
    def _key(rep: dict):
        margin = rep.get("min_margin_mm", float("inf"))
        try:
            margin = float(margin)
        except (TypeError, ValueError):
            margin = float("inf")
        return (margin,
                -float(rep.get("pressure_len_mm", 0.0) or 0.0),
                -int(rep.get("sharps", 0) or 0),
                str(rep.get("net", "")))
    return [str(rep.get("net", "")) for rep in sorted(reports, key=_key)]
