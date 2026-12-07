"""Shared pad-copper geometry (leaf module).

Moved from placement.contact so routing/emit-gate code depends on
board_model instead of placement. placement.contact re-exports this
for backward compatibility.
"""

from __future__ import annotations

import math

from shapely.geometry import LineString, Point, Polygon

from .query import rotate_offset


def pad_copper_polygon(pad) -> Polygon:
    """Copper polygon of one pad in board coordinates (true shape, not a disc).

    ``circle`` (and square ``oval``) is exact; ``rect`` is exact;
    ``roundrect`` uses its bounding rect (corner radius only removes copper,
    so this over-covers); ``oval`` is a capsule along the pad's local x-axis
    (same construction as the router's ``_paint_pad``); ``chamfered`` /
    ``trapezoid`` / ``custom`` / unknown fall back to the bounding rect and
    are documented as conservative. Rotation uses ``pad.angle_deg`` (absolute
    board orientation) with the board-geometry sign convention R(-angle):
    same negation as ``_to_board`` and the SVG pad paint (local Y-DOWN to
    board), verified against pcbnew — R(+angle) mirrors copper against its
    own pad row. Polygons built from posed pads are pose-correct.
    """
    w = float(pad.size_mm[0])
    h = float(pad.size_mm[1])
    cx = float(pad.position.x_mm)
    cy = float(pad.position.y_mm)
    shape = (getattr(pad, "shape", "") or "").lower()
    if shape == "circle" or (shape == "oval" and w == h):
        return Point(cx, cy).buffer(max(w, h) / 2.0)
    ang = math.radians(-float(pad.angle_deg or 0.0))
    ca, sa = math.cos(ang), math.sin(ang)

    def rot(sx: float, sy: float) -> tuple:
        return rotate_offset(cx, cy, ca, sa, sx, sy)

    hw, hh = w / 2.0, h / 2.0
    rect = Polygon([rot(-hw, -hh), rot(hw, -hh), rot(hw, hh), rot(-hw, hh)])
    if shape == "oval":
        # Exact stadium along the long axis (same spine as the router's
        # _pad_spine_mm): a rect+discs union misplaces the end discs on
        # tall pads (w<h) and overcovers corners. Segment buffer is exact
        # for both orientations.
        if w >= h:
            lx, ly = (w - h) / 2.0, 0.0
        else:
            lx, ly = 0.0, (h - w) / 2.0
        r_end = min(w, h) / 2.0
        if r_end <= 0:
            return Point(cx, cy)
        return LineString([rot(-lx, -ly), rot(lx, ly)]).buffer(r_end)
    return rect


def pad_present_on_layer(pad, fp_layer: str, layer: str, copper_layers) -> bool:
    """Whether a pad has copper on a given copper layer.

    Through-hole pads (plated or bare, ``*.Cu``) span every copper layer;
    SMD pads live only on their footprint's layer (mirrors the router's
    ``_pad_layers``).
    """
    if pad.is_through_hole:
        return layer in tuple(copper_layers or ())
    return layer == fp_layer
