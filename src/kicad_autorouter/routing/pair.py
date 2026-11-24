"""Shared route-measurement helpers (kept for lift's verdict).

The pair-joiner stage (uniform-pitch span seating) was excised
2026-11-24: flat zero on all four full-net boards. What remains are
the measurement helpers other stages import — coordinate conversion
and never-stale candidate wire length.
"""

from __future__ import annotations

from typing import List, Sequence, Tuple

from .biarc import pieces_wire_cells
from .smooth_pass import smoothed_wire_mm
from .stage_chunks import _branch_paths


def _cells_to_mm(path, origin_mm, res_mm) -> List[Tuple[float, float]]:
    ox, oy = origin_mm
    return [(ox + (c + 0.5) * res_mm, oy + (r + 0.5) * res_mm)
            for c, r, _l in path]


def _mm_to_cells(pts: Sequence[Tuple[float, float]], origin_mm,
                 res_mm) -> List[Tuple[int, int]]:
    ox, oy = origin_mm
    return [(int(round((x - ox) / res_mm - 0.5)),
             int(round((y - oy) / res_mm - 0.5))) for x, y in pts]


def _cand_wire_mm(cand, res_mm: float) -> float:
    """Wire of a candidate from its own pieces/branches (never stale).

    ``_smooth_result`` returns its input untouched when pull + fit are
    complete no-ops — but our splice already moved copper, so a stale
    ``wire_mm`` would compare pre-move wire. Recompute the same way
    the smoother does: fitted pieces where arcs exist, chords else.
    """
    total = 0.0
    pieces = getattr(cand, "arc_pieces", ()) or ()
    branches = _branch_paths(cand)
    for bi, branch in enumerate(branches):
        bp = pieces[bi] if bi < len(pieces) else ()
        if any(p[0] == "arc" for p in bp):
            total += pieces_wire_cells(
                [p for p in bp if p[0] in ("seg", "arc")]) * res_mm
        else:
            total += smoothed_wire_mm(branch, res_mm)
    return total
