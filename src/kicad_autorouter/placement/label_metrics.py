"""Per-label self/other distances for the association scatterplot.

Pure measurement, no dynamics: ``x`` is the label anchor to its own
parent pad centroid (the tether home); ``y`` is the rendered text bbox
to the nearest *other* same-side courtyard (``0.0`` when touching or
inside a wrong courtyard). Points below the ``y == x`` diagonal read as
a wrong part's label; the ``y == 0`` row sits physically under one.
"""

from __future__ import annotations

import math
from typing import Dict, List

from ..board_model import BoardModel
from ..board_model.labels import (
    fp_side,
    label_board_angle,
    label_rect_poly,
    snap_label_angle,
)
from ..board_model.query import label_board_pose
from .contact import _footprint_courtyard_polygon


def label_self_other_mm(model: BoardModel) -> List[Dict]:
    """One row per labeled real footprint, all millimeters.

    Row keys: ``ref``, ``uuid``, ``side`` (``F``/``B``/``""``),
    ``parent_locked`` (welded by design — excluded from placement
    performance views), ``x_self_mm`` (anchor to own pad centroid),
    ``y_other_mm`` (text bbox to nearest other same-side courtyard,
    ``inf`` when no other courtyard qualifies),
    ``nearest_other_ref``/``nearest_other_uuid`` (``""`` when none),
    ``wrong_overlap_mm2`` (bbox overlap area with that nearest
    courtyard). Ghosts are skipped (placement-only pseudo-parts, never
    ink). Footprints whose text rect is degenerate are skipped (nothing
    to measure). Deterministic order (by uuid).
    """
    fps = [fp for fp in model.footprints if fp.label is not None]
    fps.sort(key=lambda fp: (fp.uuid or "", fp.ref or ""))
    # Courtyard per footprint, posed board frame (filed or placed — the
    # model carries the current pose either way).
    polys: Dict[str, object] = {}
    for fp in model.footprints:
        if getattr(fp, "ghost", False):
            continue
        try:
            poly = _footprint_courtyard_polygon(fp)
        except Exception:
            continue
        if poly is None or getattr(poly, "is_empty", True):
            continue
        if fp.uuid:
            polys[fp.uuid] = poly
    rows: List[Dict] = []
    for fp in fps:
        if getattr(fp, "ghost", False) or not fp.uuid:
            continue
        pose = label_board_pose(fp)
        if pose is None:
            continue
        cx, cy, _ = pose
        try:
            pads = fp.pads or ()
            if pads:
                ox = sum(p.position.x_mm for p in pads) / len(pads)
                oy = sum(p.position.y_mm for p in pads) / len(pads)
            else:
                ox, oy = float(fp.x_mm), float(fp.y_mm)
        except (TypeError, ValueError, AttributeError):
            continue
        x_self = math.hypot(cx - ox, cy - oy)
        try:
            angle = snap_label_angle(
                label_board_angle(fp.label.local_angle_deg, fp.angle_deg))
            rect = label_rect_poly(
                fp.label.text, cx, cy, angle, fp.label.size_mm, halo_mm=0.0)
        except (TypeError, ValueError, AttributeError):
            rect = None
        if rect is None or getattr(rect, "is_empty", True):
            continue
        side = fp_side(fp.layer)
        best_d, best_fp, best_area = math.inf, None, 0.0
        for other in model.footprints:
            if getattr(other, "ghost", False) or not other.uuid:
                continue
            if other.uuid == fp.uuid:
                continue
            if side in ("F", "B"):
                oside = fp_side(other.layer)
                if oside in ("F", "B") and oside != side:
                    continue
            poly = polys.get(other.uuid)
            if poly is None:
                continue
            try:
                if rect.disjoint(poly):
                    d = float(rect.distance(poly))
                    area = 0.0
                else:
                    d = 0.0
                    inter = rect.intersection(poly)
                    area = float(inter.area) if not inter.is_empty else 0.0
            except Exception:
                continue
            key = (d, other.uuid)
            cur = (best_d, best_fp.uuid if best_fp is not None else "")
            if best_fp is None or key < cur:
                best_d, best_fp, best_area = d, other, area
        rows.append({
            "ref": fp.ref or "",
            "uuid": fp.uuid,
            "side": side,
            "parent_locked": bool(getattr(fp, "locked", False)),
            "x_self_mm": float(x_self),
            "y_other_mm": float(best_d),
            "nearest_other_ref": best_fp.ref if best_fp is not None else "",
            "nearest_other_uuid": best_fp.uuid if best_fp is not None else "",
            "wrong_overlap_mm2": float(best_area),
        })
    return rows
