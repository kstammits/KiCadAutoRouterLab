"""Tidy-success measurement: orientation, grid, clearance — pure floats.

No dynamics, no thresholds, no pass/fail: every function scores the
model's current pose and returns numbers a sweep can optimize against.
All summary keys carry the ``m_`` prefix: ``row``/``col``/``gap`` are
overloaded identifiers in the engine (pad_rows/lab_rows member indices,
detected part rows, grid columns, copper clearances), so the metric
names must never be bare.

- ``orientation_rows`` / ``orientation_score`` -> ``m_orient``: axis
  error of every non-ghost footprint to its nearest compass mode
  (mod-90, 180-symmetric exactly like the align regime), 0° = straight,
  45° = worst case. ``score = 1 - mean(err)/45`` in [0, 1].
- ``grid_scores`` -> ``m_row`` / ``m_col``: rows (and transposed
  columns) detected with the tidy regime's own `_detect_rows` (y-band
  clustering, x-chained gaps within the align radius, >=3 members,
  single layer), angle gate relaxed — scoring measures the pose, not
  tidy's engagement filter. ``score = coverage x pitch-uniformity x
  baseline-uniformity`` in [0, 1]: coverage = members in detected rows
  / scored parts; pitch-uniformity = 1 - mean(pitch deviation from the
  row median) / median pitch (mean, not median of deviations: one fat
  gap must be priced); baseline-uniformity = 1 - median(baseline
  deviation) / median pitch. A perfect evenly-spaced straight row
  reads 1.0.
- ``density_metrics`` -> ``fill`` + ``m_gap``, computed per board
  region (multi-region boards score each sub-board on its own outline,
  area-weighted):
  ``fill`` = summed courtyard areas / region area (descriptive
  utilization, pad-copper hull fallback).
  ``m_gap`` = clearance uniformity: every part's minimum courtyard-to-
  courtyard distance to a same-region, same-side neighbor (THT counts
  against both sides; ghosts excluded); per region,
  ``1 - median(|gap - median_gap|) / median_gap`` clipped to [0, 1].
  The MAD scale (not CV): real schematic boards carry density gradients
  by design, and a CV scale reads 0.0 on every one of them.
- ``tidy_summary``: the five floats ``m_orient m_row m_col fill m_gap``
  in one dict — the shape stage logs, gallery lines, and the report
  table share.

Conventions: millimeter-native, deterministic row order (by uuid),
pad centroids as the grid's positional quantity.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from ..board_model import BoardModel
from ..board_model.labels import fp_side
from .align import _detect_rows, _median
from .contact import _footprint_courtyard_polygon


def _axis_err_deg(angle_deg: float) -> float:
    """Axis error to the nearest compass mode, in [0, 45].

    Footprint orientation is scored mod 90: a 180 flip reads identical
    (pad-pair axes are 180-ambiguous) and 90 is the same axis as 0.
    """
    a = float(angle_deg) % 90.0
    return min(a, 90.0 - a)


def _pad_centroid(fp) -> Tuple[float, float]:
    pads = fp.pads or ()
    if not pads:
        return (float(fp.x_mm), float(fp.y_mm))
    return (sum(float(p.position.x_mm) for p in pads) / len(pads),
            sum(float(p.position.y_mm) for p in pads) / len(pads))


def _is_ghost(fp) -> bool:
    return bool(getattr(fp, "ghost", False))


def _side_group(layer: str) -> str:
    return fp_side(layer)


def _sides_compatible(a: str, b: str) -> bool:
    """F pairs with F, B with B; THT/inner (side "") pairs with all.

    Opposite-side parts stack by design (cross-layer pairs use pin
    keep-out, not courtyards), so a B-side courtyard is not a
    clearance neighbor of an F-side part.
    """
    return a == "" or b == "" or a == b


def orientation_rows(model: BoardModel) -> List[Dict]:
    """One row per non-ghost footprint with a reference label.

    Row keys: ``ref``, ``uuid``, ``locked``, ``axis_err_deg`` in [0, 45]
    (mod-90/180-symmetric axis error to the nearest compass mode).
    Deterministic order (by uuid).
    """
    rows: List[Dict] = []
    fps = sorted((fp for fp in model.footprints if not _is_ghost(fp)
                  and getattr(fp, "label", None) is not None),
                 key=lambda fp: (fp.uuid or "", fp.ref or ""))
    for fp in fps:
        rows.append({
            "ref": fp.ref or "",
            "uuid": fp.uuid,
            "locked": bool(getattr(fp, "locked", False)),
            "axis_err_deg": _axis_err_deg(fp.angle_deg),
        })
    return rows


def orientation_score(model: BoardModel) -> float:
    """Straightness float ``m_orient`` in [0, 1]: 1 - mean axis err / 45.

    Scoring covers movable, labeled, non-ghost footprints — locked parts
    carry the filed orientation and would pad any score toward the
    baseline. 1.0 = every scored part on a compass mode; 0 = every part
    at the 45-degree worst case.
    """
    errs = [r["axis_err_deg"] for r in orientation_rows(model)
            if not r["locked"]]
    if not errs:
        return 1.0
    return max(0.0, 1.0 - sum(errs) / len(errs) / 45.0)


def _grid_dir(cents: Dict[int, Tuple[float, float]], layers: List[str],
              transposed: bool, radius_mm: float) -> Dict:
    """Grid float for one direction (rows, or columns when transposed)."""
    pts = {i: (v[1], v[0]) if transposed else v for i, v in cents.items()}
    rows = _detect_rows(list(pts), pts, {}, {}, layers,
                        radius_mm=radius_mm, deadband_deg=90.0)
    n_scored = len(cents)
    coverage = sum(len(r) for r in rows) / n_scored if n_scored else 0.0
    pitch_devs: List[float] = []
    pitchs: List[float] = []
    base_devs: List[float] = []
    for r in rows:
        if len(r) < 3:
            continue
        chain = sorted(pts[a][0] for a in r)
        gaps = [b - a for a, b in zip(chain, chain[1:])]
        if len(gaps) < 2:
            continue
        med = _median(gaps)
        pitchs.append(med)
        # Mean pitch deviation: the median of the deviations would hide a
        # lone big gap (two even gaps outvote one 9x outlier), and one
        # fat gap is exactly the row irregularity this metric must price.
        pitch_devs += [abs(g - med) for g in gaps]
        base = _median([pts[a][1] for a in r])
        base_devs += [abs(pts[a][1] - base) for a in r]
    if not pitchs or not pitch_devs:
        return {"score": 0.0, "detected": len(rows), "coverage": coverage,
                "median_pitch_mm": 0.0}
    med_pitch = _median(pitchs)
    pitch_u = max(0.0, 1.0 - sum(pitch_devs) / len(pitch_devs)
                  / max(med_pitch, 1e-9))
    base_u = max(0.0, 1.0 - _median(base_devs) / max(med_pitch, 1e-9))
    return {"score": coverage * pitch_u * base_u, "detected": len(rows),
            "coverage": coverage, "median_pitch_mm": med_pitch}


def grid_scores(model: BoardModel, radius_mm: float = 20.0) -> Dict:
    """Row and column grid floats ``m_row``/``m_col`` in [0, 1].

    Scored over pad-carrying movable, non-ghost parts. Keys: ``m_row``,
    ``m_col`` (the scores) plus diagnostics ``m_row_detected``,
    ``m_col_detected``, ``m_row_coverage``, ``m_col_coverage``,
    ``m_row_pitch_mm``, ``m_col_pitch_mm``.
    """
    fps = [fp for fp in model.footprints
           if not _is_ghost(fp) and not getattr(fp, "locked", False)
           and (fp.pads or ())]
    cents = {i: _pad_centroid(fp) for i, fp in enumerate(fps)}
    layers = [fp.layer for fp in fps]
    rows = _grid_dir(cents, layers, transposed=False, radius_mm=radius_mm)
    cols = _grid_dir(cents, layers, transposed=True, radius_mm=radius_mm)
    return {"m_row": rows["score"], "m_col": cols["score"],
            "m_row_detected": rows["detected"],
            "m_col_detected": cols["detected"],
            "m_row_coverage": rows["coverage"],
            "m_col_coverage": cols["coverage"],
            "m_row_pitch_mm": rows["median_pitch_mm"],
            "m_col_pitch_mm": cols["median_pitch_mm"]}


def _polygon_area(pts: List[Tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    a = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        a += x0 * y1 - x1 * y0
    return abs(a) / 2.0


def density_metrics(model: BoardModel) -> Dict:
    """Per-region density floats: ``fill`` + ``m_gap`` (+ breakdowns).

    Every computation is scoped to one board region via
    ``footprint_region`` — a multi-region board scores each sub-board
    against its own outline, and the summary floats are the region-area
    weighted means. A part in no region contributes to nothing.

    ``fill``: region courtyard-area utilization (descriptive).
    ``m_gap``: clearance uniformity per region — each part's minimum
    courtyard-to-courtyard distance to a same-region, side-compatible
    neighbor; per region, ``1 - median(|gap - median_gap|) / median_gap``
    clipped to [0, 1]. Uniform gaps read near 1.0; a board mixing
    sub-mm squeezes with wide voids reads low. Regions with fewer than
    two qualifying parts score 0.0 (no spacing evidence).

    Diagnostics: ``fill_by_region`` / ``m_gap_by_region`` keyed by
    region index, ``m_gap_median_mm`` / ``m_gap_mad_mm`` the weighted
    median gap and its median absolute deviation.
    """
    region_area: Dict[int, float] = {}
    for idx, reg in enumerate(model.board_regions):
        region_area[idx] = _polygon_area([(p.x_mm, p.y_mm) for p in reg.polygon])

    polys: Dict[str, object] = {}
    parts: List[Tuple[str, int, str]] = []  # (uuid, region, side)
    for fp in model.footprints:
        if _is_ghost(fp) or not fp.uuid:
            continue
        try:
            poly = _footprint_courtyard_polygon(fp)
        except Exception:
            poly = None
        if poly is None or poly.is_empty:
            continue
        polys[fp.uuid] = poly
        region = model.footprint_region.get(fp.uuid, -1)
        parts.append((fp.uuid, region, _side_group(fp.layer)))

    courtyard_area: Dict[int, float] = {}
    for uuid, region, _side in parts:
        courtyard_area[region] = courtyard_area.get(region, 0.0) + float(polys[uuid].area)

    fill_by_region = {
        r: (area / region_area[r] if region_area.get(r, 0.0) > 0.0 else 0.0)
        for r, area in courtyard_area.items()
    }

    m_gap_by_region: Dict[int, float] = {}
    gap_med: Dict[int, float] = {}
    gap_mad: Dict[int, float] = {}
    by_region_parts: Dict[int, List[Tuple[str, str]]] = {}
    for uuid, region, side in parts:
        by_region_parts.setdefault(region, []).append((uuid, side))
    for region, members in by_region_parts.items():
        gaps: List[float] = []
        for uuid, side in members:
            best = None
            for ouuid, oside in members:
                if ouuid == uuid or not _sides_compatible(side, oside):
                    continue
                d = float(polys[uuid].distance(polys[ouuid]))
                if best is None or d < best:
                    best = d
            if best is not None:
                gaps.append(best)
        if len(gaps) < 2:
            m_gap_by_region[region] = 0.0
            gap_med[region] = 0.0
            gap_mad[region] = 0.0
            continue
        med = _median(gaps)
        mad = _median([abs(g - med) for g in gaps])
        m_gap_by_region[region] = max(0.0, 1.0 - mad / max(med, 1e-9))
        gap_med[region] = med
        gap_mad[region] = mad

    weight = {r: max(region_area.get(r, 0.0), 0.0) for r in m_gap_by_region}
    total_w = sum(weight.values())
    m_gap = (sum(m_gap_by_region[r] * weight[r] for r in m_gap_by_region)
             / total_w) if total_w > 0.0 else 0.0
    fill = (sum(fill_by_region.get(r, 0.0) * region_area[r]
                for r in region_area) / sum(region_area.values())
            if region_area and sum(region_area.values()) > 0.0 else 0.0)
    med_w = (sum(gap_med[r] * weight[r] for r in gap_med) / total_w
             if total_w > 0.0 else 0.0)
    mad_w = (sum(gap_mad[r] * weight[r] for r in gap_mad) / total_w
             if total_w > 0.0 else 0.0)
    return {"fill": min(fill, 1.0), "m_gap": min(m_gap, 1.0),
            "fill_by_region": fill_by_region,
            "m_gap_by_region": m_gap_by_region,
            "m_gap_median_mm": med_w, "m_gap_mad_mm": mad_w}


def tidy_summary(model: BoardModel) -> Dict:
    """The five tidy-success floats for one pose: ``m_orient``,
    ``m_row``, ``m_col``, ``fill``, ``m_gap`` — the shape stage logs,
    gallery lines, and the report table share."""
    orient = orientation_score(model)
    grid = grid_scores(model)
    density = density_metrics(model)
    return {"m_orient": orient, "m_row": grid["m_row"],
            "m_col": grid["m_col"], "fill": density["fill"],
            "m_gap": density["m_gap"]}
