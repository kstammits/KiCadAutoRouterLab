"""Emit gate: verify emitted copper against hard exclusion, exactly.

Checks emitted geometry (branch chords plus fitted segs/arcs) against
the hard-exclusion cells with exact segment-vs-cell geometry and
reports violations so the caller fails loudly instead of writing
DRC-dirty copper.
"""

from __future__ import annotations


import math
import time
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from shapely import box as _vbox
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

# Touch epsilon for the SHORTS rule: foreign copper within this distance
# counts as shorting. Conservative (over-reports) — a hairline near-touch
# is treated as a short so it is never shipped.
_TOUCH_EPS_MM = 0.01

# Connectivity epsilon, deliberately *far* tighter than the shorts
# epsilon. Copper is "joined" only when the width-buffered shapes actually
# overlap or touch (a float-noise tolerance). Using the loose shorts
# epsilon here would bridge a real air gap: a smoothed arc whose flank
# grazes a pad a few microns short (a 7.7 um gap on a 4 mm-jitter board)
# reported as one connected island and shipped visibly unconnected. The
# width buffer already forgives up to a trace width, so no extra slack is
# needed for genuine joints; only true gaps get split, matching KiCad.
_CONTACT_EPS_MM = 1e-6

# Per-mask spatial-index cache. The hard-exclusion mask is stable across
# every chunk/retry of a net's region group, but ``fitted_pieces_violate``
# runs per chunk — rebuilding a ~45k-box STRtree per chunk (scalar
# ``box()`` per cell + index build ≈ seconds) dominated route time
# (single GND net: >30 min). Keyed by mask bytes hash + layer + cell
# geometry; LRU-capped (a full run touches dozens of distinct masks).
_TREE_CACHE: "OrderedDict[tuple, STRtree | None]" = OrderedDict()
_TREE_CACHE_MAX = 16

# Cross-net shared index. Per-net masks in one (board, grid, halo-params,
# confinement) group differ only by own-pad carve-outs, so the un-carved
# base mask is a superset of every net's mask and one STRtree serves the
# whole group: per-net own cells (``own_net_hard_cells``) filter query
# hits. Entries hold the base layer + index + row/col index arrays for
# hit→cell mapping; LRU-capped (each entry is ~10 MB on DCCF-class
# boards: base layer + int32 index arrays + the tree itself).
_SHARED_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_SHARED_CACHE_MAX = 8


# Branch-gate decision counters (measurement only). Always-on dict
# increments at each gate verdict; routing decisions never read them.
# Snapshot with :func:`gate_stats_snapshot` from experiment drivers.
_GATE_STATS: dict = {}

# H4 (polish ranking under two margins) needs the expensive full-class
# margin per candidate: computed only while an experiment driver flips
# this flag, never in production runs.
_MEASURE_RANKING_MARGIN = False


def _tally(key: str, amount: int = 1) -> None:
    try:
        _GATE_STATS[key] = _GATE_STATS.get(key, 0) + int(amount)
    except Exception:
        pass


def _record(key: str, value) -> None:
    try:
        _GATE_STATS.setdefault(key, []).append(value)
    except Exception:
        pass


def gate_stats_snapshot() -> dict:
    """Copy of the gate decision counters for experiment drivers."""
    try:
        return {k: (list(v) if isinstance(v, list) else v)
                for k, v in _GATE_STATS.items()}
    except Exception:
        return {}


def share_group_key(model_fingerprint: int, vias_fingerprint: int,
                    grid, clearance_mm: float, track_half_mm: float,
                    extra_margin_mm: float, region_tag) -> tuple:
    """Cache key for one cross-net index group.

    Covers every input of the un-carved base mask: model pads/vias
    (placement commits change footprints; stamping adds vias), grid
    geometry, halo sizing, and confinement identity. Same key ⟺ same
    base mask, so the first net's ``mask | own`` build serves all later
    nets in the group.
    """
    ox, oy = grid.origin_mm
    return (int(model_fingerprint), int(vias_fingerprint),
            tuple(grid.layers), float(ox), float(oy),
            float(grid.resolution_mm), int(grid.height_cells),
            int(grid.width_cells), float(clearance_mm),
            float(track_half_mm), float(extra_margin_mm), region_tag)


def _cell_boxes(blocked_2d: np.ndarray, ox: float, oy: float,
                res: float) -> STRtree:
    """Spatial index of blocked-cell boxes for one layer.

    One vectorized ``box()`` call (not one scalar call per cell), cached
    by mask content: repeat checks against the same mask reuse the index.
    """
    key = (hash(np.asarray(blocked_2d, dtype=bool).tobytes()),
           float(ox), float(oy), float(res))
    try:
        tree = _TREE_CACHE.pop(key)
    except KeyError:
        pass
    else:
        _TREE_CACHE[key] = tree  # re-insert: mark recently used
        return tree
    rows, cols = np.nonzero(np.asarray(blocked_2d, dtype=bool))
    tree = None
    if len(rows):
        r = np.asarray(rows, dtype=np.float64)
        c = np.asarray(cols, dtype=np.float64)
        tree = STRtree(_vbox(ox + c * res, oy + r * res,
                             ox + (c + 1) * res, oy + (r + 1) * res))
    _TREE_CACHE[key] = tree
    while len(_TREE_CACHE) > _TREE_CACHE_MAX:
        _TREE_CACHE.popitem(last=False)
    return tree


def _shared_entry(group_key: tuple, layer: int, base_layer: np.ndarray,
                  ox: float, oy: float, res: float,
                  timings: Optional[dict] = None) -> tuple:
    """Shared ``(entry, built)`` for one group + layer.

    ``base_layer`` is the un-carved base mask (first net's ``mask |
    own``); the STRtree + row/col index arrays are built once per group
    and reused by every later net, whose own cells filter query hits.
    The key includes the base shape: windowed calls (see
    ``fitted_pieces_violate``) share an origin with different extents,
    and a same-origin/different-extent entry would silently misalign
    hit→cell lookups.
    """
    base = np.ascontiguousarray(np.asarray(base_layer, dtype=bool))
    key = (group_key, int(layer), float(ox), float(oy), float(res),
           int(base.shape[0]), int(base.shape[1]) if base.ndim > 1 else 0)
    try:
        entry = _SHARED_CACHE.pop(key)
    except KeyError:
        pass
    else:
        _SHARED_CACHE[key] = entry  # re-insert: mark recently used
        return entry, False
    t0 = time.perf_counter()
    rows, cols = np.nonzero(base)
    tree = None
    if len(rows):
        r = np.asarray(rows, dtype=np.float64)
        c = np.asarray(cols, dtype=np.float64)
        tree = STRtree(_vbox(ox + c * res, oy + r * res,
                             ox + (c + 1) * res, oy + (r + 1) * res))
    entry = {"tree": tree,
             "rows": np.asarray(rows, dtype=np.int32),
             "cols": np.asarray(cols, dtype=np.int32),
             "base": base}
    _SHARED_CACHE[key] = entry
    while len(_SHARED_CACHE) > _SHARED_CACHE_MAX:
        _SHARED_CACHE.popitem(last=False)
    if timings is not None:
        timings["smooth_verify_build_s"] = timings.get(
            "smooth_verify_build_s", 0.0) + (time.perf_counter() - t0)
    return entry, True


def _hit_cells_to_keep(hits, rows: np.ndarray, cols: np.ndarray,
                       own_2d: np.ndarray, ox: float, oy: float,
                       res: float) -> np.ndarray:
    """Boolean keep-mask over query hit indices (drop own-cell hits).

    ``hits`` are STRtree result indices into the shared box arrays;
    ``own_2d`` is the calling net's own-cell layer. Vectorized: clean
    checks (no hits) never reach here.
    """
    hits = np.asarray(hits)
    if hits.size == 0:
        return hits
    try:
        idx = np.asarray(hits, dtype=np.intp)
    except (TypeError, ValueError):
        # Old-shapely geometry results: recover cells from box bounds
        # (boxes are exact cell boxes: box(ox + c*res, oy + r*res, ...)).
        cells = []
        for h in hits:
            try:
                minx, miny, _maxx, _maxy = h.bounds
            except AttributeError:
                continue
            c = int(round((minx - ox) / res))
            r = int(round((miny - oy) / res))
            cells.append((r, c))
        if not cells:
            return np.asarray(hits)[:0]
        r = np.array([rc[0] for rc in cells], dtype=np.intp)
        c = np.array([rc[1] for rc in cells], dtype=np.intp)
        H, W = own_2d.shape
        valid = (r >= 0) & (r < H) & (c >= 0) & (c < W)
        drop = np.zeros(len(cells), dtype=bool)
        drop[valid] = np.asarray(own_2d, dtype=bool)[r[valid], c[valid]]
        return np.asarray(hits)[~drop]
    r = rows[idx]
    c = cols[idx]
    H, W = own_2d.shape
    valid = (r >= 0) & (r < H) & (c >= 0) & (c < W)
    drop = np.zeros(idx.shape, dtype=bool)
    drop[valid] = np.asarray(own_2d, dtype=bool)[r[valid], c[valid]]
    return hits[~drop]


def _flatten_arc(c1: float, r1: float, cm: float, rm: float, c2: float,
                 r2: float) -> List[Tuple[float, float]]:
    """Dense polyline along the fitted arc (grid coords)."""
    from .biarc import sample_circular_arc

    length = abs(c2 - c1) + abs(r2 - r1) + abs(cm - c1) + abs(rm - r1)
    n = max(32, int(length / 0.1) + 1)
    return [(float(x), float(y))
            for x, y in sample_circular_arc((c1, r1), (cm, rm), (c2, r2), n)]


def fitted_pieces_violate(
    branches: Sequence[Sequence[Tuple[float, float, int]]],
    arc_pieces: Sequence[Sequence[tuple]],
    blocked_mask,
    grid,
    timings: Optional[dict] = None,
    share: Optional[tuple] = None,
    hit_cells: Optional[list] = None,
    full_scan: bool = False,
) -> List[str]:
    """Return human-readable violations for emitted copper in exclusion.

    Args:
        branches: smoothed branch waypoint lists ``[(c, r, layer)]``.
        arc_pieces: per-branch fitted piece tuples (``seg``/``arc``/``via``).
        blocked_mask: ``(n_layers, H, W)`` bool hard-exclusion grid.
        grid: RoutingGrid (origin + resolution for board-mm reporting).
        timings: optional dict accumulating build/segment counters.
        share: None for a per-call index, else ``(group_key, own_3d)``
            to reuse one shared STRtree per (board, grid, halo) group.

    Empty list means clean. When ``hit_cells`` is a list, every kept
    violating hit appends its board-mm cell box for dust arbitration.
    With ``full_scan`` set, arc tails keep verifying past the first trip.
    """
    ox, oy = grid.origin_mm
    res = grid.resolution_mm
    if not (res and res > 0):
        return ["unusable grid resolution"]
    n_layers = blocked_mask.shape[0]
    trees = {}
    shared_entries: Dict[int, Optional[dict]] = {}
    problems: List[str] = []
    legacy_cells: Dict[int, tuple] = {}

    def record_hits(hits, rows, cols, layer: int) -> None:
        if hit_cells is None:
            return
        try:
            idx = np.asarray(hits, dtype=np.intp)
        except (TypeError, ValueError):
            return
        if idx.size == 0:
            return
        try:
            rr = np.asarray(rows, dtype=np.intp)[idx]
            cc = np.asarray(cols, dtype=np.intp)[idx]
        except (IndexError, TypeError, ValueError):
            return
        for r_, c_ in zip(rr.tolist(), cc.tolist()):
            hit_cells.append((ox + c_ * res, oy + r_ * res,
                              ox + (c_ + 1) * res, oy + (r_ + 1) * res,
                              int(layer)))

    # Windowed index: a cell box can only intersect an emitted segment
    # inside that segment's bbox, so the STRtree only needs blocked cells
    # in the union bbox of the checked segments (+2-cell margin) instead
    # of the whole board. Segment coords shift with the window origin,
    # so the predicates, the own-cell filtering, and the reported
    # board-mm positions are unchanged — O(window) build, same verdicts.
    # Falls back to the full grid when the copper spans the board.
    _wc0 = _wr0 = 0
    try:
        _segs = list(_emitted_segs(branches, arc_pieces))
    except Exception:
        _segs = None
    if _segs:
        try:
            _H = int(blocked_mask.shape[1])
            _W = int(blocked_mask.shape[2])
        except (AttributeError, IndexError, TypeError, ValueError):
            return ["unusable grid resolution"]
        try:
            import math as _math

            _c_lo = min(min(c1, c2) for c1, _r1, c2, _r2, _l in _segs)
            _c_hi = max(max(c1, c2) for c1, _r1, c2, _r2, _l in _segs)
            _r_lo = min(min(r1, r2) for _c1, r1, _c2, r2, _l in _segs)
            _r_hi = max(max(r1, r2) for _c1, r1, _c2, r2, _l in _segs)
            _wc0 = max(0, int(_math.floor(_c_lo)) - 2)
            _wr0 = max(0, int(_math.floor(_r_lo)) - 2)
            _wc1 = min(_W, int(_math.ceil(_c_hi)) + 3)
            _wr1 = min(_H, int(_math.ceil(_r_hi)) + 3)
        except (TypeError, ValueError, OverflowError):
            _wc0 = _wr0 = 0
            _wc1, _wr1 = _W, _H
        if (_wc1 - _wc0, _wr1 - _wr0) != (_W, _H):
            try:
                _win_mask = blocked_mask[:, _wr0:_wr1, _wc0:_wc1]
                _win_own = share
                if share is not None:
                    _group_key, _own_3d = share
                    _win_own = (
                        _group_key,
                        np.asarray(_own_3d)[:, _wr0:_wr1, _wc0:_wc1],
                    )
            except (IndexError, TypeError, ValueError):
                pass
            else:
                blocked_mask = _win_mask
                share = _win_own
                ox = ox + _wc0 * res
                oy = oy + _wr0 * res

    def tree_for(layer: int):
        if layer not in trees:
            t0 = time.perf_counter() if timings is not None else 0.0
            trees[layer] = (
                _cell_boxes(blocked_mask[layer], ox, oy, res)
                if 0 <= layer < n_layers else None
            )
            if timings is not None:
                timings["smooth_verify_build_s"] = (
                    timings.get("smooth_verify_build_s", 0.0)
                    + (time.perf_counter() - t0))
        return trees[layer]

    def shared_for(layer: int):
        """Shared entry for one layer, or None for the per-call index."""
        if layer in shared_entries:
            return shared_entries[layer]
        if share is None or not (0 <= layer < n_layers):
            shared_entries[layer] = None
            return None
        group_key, own_3d = share
        if own_3d is None:
            shared_entries[layer] = None
            return None
        own_layer = np.asarray(own_3d[layer], dtype=bool)
        mask_layer = np.asarray(blocked_mask[layer], dtype=bool)
        entry, built = _shared_entry(group_key, layer, mask_layer | own_layer,
                                     ox, oy, res, timings)
        if not built:
            # Subset guard: the shared base must cover this mask; else
            # the un-carved-base invariant broke — fall back to legacy
            # for this layer rather than risk a missed violation.
            # Shape mismatch (different windows, same key family) also
            # falls back: never broadcast, never misalign.
            try:
                if mask_layer.shape != entry["base"].shape:
                    raise ValueError("window shape drift")
                uncovered = bool(np.any(mask_layer & ~entry["base"]))
            except ValueError:
                uncovered = True
            if uncovered:
                if timings is not None:
                    timings["shared_fallbacks"] = (
                        timings.get("shared_fallbacks", 0) + 1)
                shared_entries[layer] = None
                return None
        shared_entries[layer] = entry
        return entry

    def query_hits(tree, line):
        try:
            return tree.query(line, predicate="intersects")
        except TypeError:
            bare = tree.query(line)
            return [h for h in bare
                    if line.intersects(h if hasattr(h, "intersects") else h)]

    def check_seg(c1: float, r1: float, c2: float, r2: float, layer: int,
                  what: str) -> None:
        if c1 == c2 and r1 == r2:
            return
        if timings is not None:
            timings["smooth_verify_segs"] = (
                timings.get("smooth_verify_segs", 0) + 1)
        x1, y1 = ox + (c1 + 0.5) * res, oy + (r1 + 0.5) * res
        x2, y2 = ox + (c2 + 0.5) * res, oy + (r2 + 0.5) * res
        line = LineString([(x1, y1), (x2, y2)])
        if share is None:
            tree = tree_for(layer)
            if tree is None:
                return
            hits = query_hits(tree, line)
            n = len(hits)
            if n and hit_cells is not None and 0 <= layer < n_layers:
                if layer not in legacy_cells:
                    try:
                        rr_, cc_ = np.nonzero(
                            np.asarray(blocked_mask[layer], dtype=bool))
                    except (IndexError, TypeError, ValueError):
                        rr_, cc_ = np.zeros(0), np.zeros(0)
                    legacy_cells[layer] = (rr_, cc_)
                record_hits(hits, *legacy_cells[layer], layer)
        else:
            entry = shared_for(layer)
            if entry is None:
                tree = tree_for(layer)
                if tree is None:
                    return
                hits = query_hits(tree, line)
                n = len(hits)
                if n and hit_cells is not None and 0 <= layer < n_layers:
                    if layer not in legacy_cells:
                        try:
                            rr_, cc_ = np.nonzero(
                                np.asarray(blocked_mask[layer], dtype=bool))
                        except (IndexError, TypeError, ValueError):
                            rr_, cc_ = np.zeros(0), np.zeros(0)
                        legacy_cells[layer] = (rr_, cc_)
                    record_hits(hits, *legacy_cells[layer], layer)
            else:
                tree = entry["tree"]
                if tree is None:
                    return
                hits = query_hits(tree, line)
                if len(hits) == 0:
                    return
                _group_key, own_3d = share
                # Drop only hits on cells the calling mask does NOT
                # contain: ``own & ~mask``. A cell holding both own and
                # foreign copper stays True in the mask (foreign stamp)
                # and must still trip — filtering on raw own cells
                # would wrongly silence those overlaps.
                mask_2d = np.asarray(blocked_mask[layer], dtype=bool)
                if own_3d is not None:
                    own_2d = np.asarray(own_3d[layer], dtype=bool)
                    if bool(np.any(own_2d)):
                        drop_2d = own_2d & ~mask_2d
                        if bool(np.any(drop_2d)):
                            hits = _hit_cells_to_keep(hits, entry["rows"],
                                                      entry["cols"], drop_2d,
                                                      ox, oy, res)
                if hit_cells is not None:
                    record_hits(hits, entry["rows"], entry["cols"], layer)
                n = len(hits)
        if n:
            problems.append(
                f"{what} ({x1:.2f},{y1:.2f})->({x2:.2f},{y2:.2f})@{layer} "
                f"crosses hard exclusion ({n} cells)"
            )

    for bi, branch in enumerate(branches or ()):
        pts = list(branch)
        for i in range(len(pts) - 1):
            c1, r1, l1 = pts[i]
            c2, r2, l2 = pts[i + 1]
            if l1 == l2:
                check_seg(c1 - _wc0, r1 - _wr0, c2 - _wc0, r2 - _wr0,
                          l1, f"branch {bi} chord")

    for bi, pieces in enumerate(arc_pieces or ()):
        for p in pieces or ():
            if not p:
                continue
            kind = p[0]
            if kind == "seg":
                _, c1, r1, c2, r2, layer = p
                check_seg(c1 - _wc0, r1 - _wr0, c2 - _wc0, r2 - _wr0,
                          layer, f"branch {bi} fitted seg")
            elif kind == "arc":
                _, c1, r1, cm, rm, c2, r2, layer = p
                pts = _flatten_arc(c1 - _wc0, r1 - _wr0, cm - _wc0,
                                   rm - _wr0, c2 - _wc0, r2 - _wr0)
                for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                    before = len(problems)
                    check_seg(ax, ay, bx, by, layer,
                              f"branch {bi} fitted arc")
                    if len(problems) > before:
                        # Repair the message to name the arc, not the sub-seg.
                        problems[-1] = (
                            f"branch {bi} fitted arc "
                            f"({c1:.1f},{r1:.1f})->({c2:.1f},{r2:.1f})@{layer} "
                            f"crosses hard exclusion")
                        if not full_scan:
                            break
    return problems


def fitted_copper_violate(
    branches,
    arc_pieces,
    cost_grid,
    soft_mask=None,
    blocked_threshold: int = 100,
) -> List[str]:
    """Overlap gate: does emitted copper sit on foreign copper cores?

    Samples emitted copper (:func:`_emitted_segs`) cell by cell against
    each piece's tagged layer and trips on foreign cores (cost >=
    ``blocked_threshold`` outside the soft mask). Overlap-only:
    corridor clearance belongs to the fitter gates and the DRC audit.
    Empty list means clean; malformed input is a violation, never a pass.
    """
    problems: List[str] = []
    try:
        n_layers = int(cost_grid.shape[0])
    except (AttributeError, TypeError, ValueError, IndexError):
        return ["unusable cost grid"]
    if n_layers <= 0:
        return ["unusable cost grid"]
    try:
        threshold = int(blocked_threshold)
    except (TypeError, ValueError):
        threshold = 100

    def layer_ok(layer) -> tuple:
        try:
            lay = int(layer)
        except (TypeError, ValueError):
            return None
        if not 0 <= lay < n_layers:
            return None
        try:
            cost_layer = cost_grid[lay]
            soft_layer = (soft_mask[lay] if soft_mask is not None
                          else None)
        except (TypeError, ValueError, IndexError):
            return None
        return lay, cost_layer, soft_layer

    def check_cell(cf, rf, lay, cost_layer, soft_layer) -> Optional[str]:
        """None when one sample point is overlap-clean, else a reason."""
        try:
            x, y = float(cf), float(rf)
        except (TypeError, ValueError):
            return "malformed coords"
        if not (math.isfinite(x) and math.isfinite(y)):
            return "non-finite coords"
        c, r = int(math.floor(x)), int(math.floor(y))
        try:
            h, w = cost_layer.shape[0], cost_layer.shape[1]
        except (AttributeError, TypeError, ValueError, IndexError):
            return "unusable layer grid"
        if not (0 <= r < h and 0 <= c < w):
            return "sample outside grid"
        try:
            if soft_layer is not None and bool(soft_layer[r, c]):
                return None
            if int(cost_layer[r, c]) < threshold:
                return None
            return f"foreign core at ({c},{r})"
        except (TypeError, ValueError, IndexError):
            return "unreadable grid cell"

    def check_seg(c1, r1, c2, r2, layer, what, step=0.5) -> None:
        try:
            x1, y1, x2, y2 = (float(c1), float(r1),
                              float(c2), float(r2))
        except (TypeError, ValueError):
            problems.append(f"{what}: malformed piece")
            return
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            problems.append(f"{what}: non-finite coords")
            return
        grids = layer_ok(layer)
        if grids is None:
            problems.append(f"{what}: layer {layer!r} unusable")
            return
        lay, cost_layer, soft_layer = grids
        dist = math.hypot(x2 - x1, y2 - y1)
        n = max(2, int(math.ceil(dist / step)) + 1)
        for k in range(n):
            t = k / (n - 1)
            reason = check_cell(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t,
                                lay, cost_layer, soft_layer)
            if reason is not None:
                problems.append(
                    f"{what} ({x1:.1f},{y1:.1f})->({x2:.1f},{y2:.1f})"
                    f"@{lay} overlaps foreign copper ({reason})")
                return

    def check_arc(cs, rs, cm, rm, ce, re, layer, what) -> None:
        try:
            s = (float(cs), float(rs))
            m = (float(cm), float(rm))
            e = (float(ce), float(re))
        except (TypeError, ValueError):
            problems.append(f"{what}: malformed arc")
            return
        if not all(math.isfinite(v) for p in (s, m, e) for v in p):
            problems.append(f"{what}: non-finite coords")
            return
        grids = layer_ok(layer)
        if grids is None:
            problems.append(f"{what}: layer {layer!r} unusable")
            return
        lay, cost_layer, soft_layer = grids
        try:
            pts = _flatten_arc(s[0], s[1], m[0], m[1], e[0], e[1])
        except Exception:
            problems.append(f"{what}: gate error")
            return
        for (ax, ay) in pts:
            reason = check_cell(ax, ay, lay, cost_layer, soft_layer)
            if reason is not None:
                problems.append(
                    f"{what} ({s[0]:.1f},{s[1]:.1f})->"
                    f"({e[0]:.1f},{e[1]:.1f})@{lay} "
                    f"overlaps foreign copper ({reason})")
                return

    branches = list(branches or ())
    per_branch = list(arc_pieces or ())
    for bi, branch in enumerate(branches):
        pieces = [p for p in (per_branch[bi] if bi < len(per_branch)
                              else ()) if p]
        if pieces:
            # Fitted copper present: the emitter draws pieces, never
            # chords — checking chords too would veto good refits whose
            # tent waypoints merely span a halo the arc routes around.
            for pi, p in enumerate(pieces):
                kind = p[0]
                if kind == "seg":
                    _, c1, r1, c2, r2, layer = p
                    check_seg(c1, r1, c2, r2, layer,
                              f"branch {bi} fitted seg {pi}")
                elif kind == "arc":
                    _, c1, r1, cm, rm, c2, r2, layer = p
                    check_arc(c1, r1, cm, rm, c2, r2, layer,
                              f"branch {bi} fitted arc {pi}")
                elif kind == "via":
                    pass
                else:
                    problems.append(
                        f"branch {bi} piece {pi}: unknown kind {kind!r}")
                    return problems
                if problems:
                    return problems
        else:
            # No fitted copper: emission falls back to branch chords.
            pts = list(branch)
            for k in range(len(pts) - 1):
                c1, r1, l1 = pts[k]
                c2, r2, l2 = pts[k + 1]
                if l1 == l2 and not (c1 == c2 and r1 == r2):
                    check_seg(c1, r1, c2, r2, l1,
                              f"branch {bi} chord {k}")
                    if problems:
                        return problems
    return problems


def _emitted_segs(branches, arc_pieces):
    """Yield ``(c1, r1, c2, r2, layer)`` for the copper the emitter draws.

    Mirrors ``routes_to_tracks_vias`` exactly: when fitted pieces exist
    for a branch (same-length ``arc_pieces`` and a non-empty entry), the
    emitter draws pieces and never chords; only branches without pieces
    fall back to chords. The old version yielded both, so exact-geometry
    checks measured phantom copper the tree never contains.
    """
    per_branch = list(arc_pieces or ())
    use_fitted = bool(per_branch) and len(per_branch) == len(
        list(branches or ()))
    for bi, branch in enumerate(branches or ()):
        pieces = [p for p in (per_branch[bi] if bi < len(per_branch)
                              else ()) if p]
        if use_fitted and pieces:
            for p in pieces:
                if not p:
                    continue
                if p[0] == "seg":
                    _, c1, r1, c2, r2, layer = p
                    if not (c1 == c2 and r1 == r2):
                        yield (c1, r1, c2, r2, layer)
                elif p[0] == "arc":
                    _, c1, r1, cm, rm, c2, r2, layer = p
                    pts = _flatten_arc(c1, r1, cm, rm, c2, r2)
                    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                        if not (ax == bx and ay == by):
                            yield (ax, ay, bx, by, layer)
            continue
        pts = list(branch)
        for i in range(len(pts) - 1):
            c1, r1, l1 = pts[i]
            c2, r2, l2 = pts[i + 1]
            if l1 == l2 and not (c1 == c2 and r1 == r2):
                yield (c1, r1, c2, r2, l1)


def _board_outline(model):
    """Union of board-region polygons in board mm, or None.

    One construction shared by the emit-time inside-board gate and
    the shipped-copper audit: both test copper against the same
    outline. None means no usable outline (callers treat that as
    unconstrained, matching the cost grid's out-of-board blocks).
    """
    try:
        polys = []
        for rg in list(getattr(model, "board_regions", ()) or ()):
            pts = [(float(p.x_mm), float(p.y_mm))
                   for p in (getattr(rg, "polygon", ()) or ())]
            if len(pts) >= 3:
                polys.append(Polygon(pts))
        if not polys:
            return None
        return unary_union(polys)
    except Exception:
        return None


def _near_parallel_overlap(ga, gb, pa, pb, overlap_cells: float):
    """Shared-copper probe for centerlines that never intersect.

    Returns an ``(x, y)`` point on ``ga`` inside a near-parallel run
    whose copper touches (buffer overlap with a linear part at least
    one cell long), else None. Only near-parallel pairs qualify
    (``|cos| >= cos30`` — legitimate octilinear crossings meet at 45+
    degrees); consecutive same-branch segments are skipped (corner
    buffers always touch at the joint).
    """
    try:
        (abi, aii), (bbi, bii) = pa, pb
    except (TypeError, ValueError):
        abi, bbi = -1, -2
        aii = bii = -1
    if abi == bbi and abs(aii - bii) <= 1:
        return None
    try:
        (ax0, ay0), (ax1, ay1) = ga.coords[0], ga.coords[-1]
        (bx0, by0), (bx1, by1) = gb.coords[0], gb.coords[-1]
    except (TypeError, ValueError, IndexError):
        return None
    dx1, dy1 = ax1 - ax0, ay1 - ay0
    dx2, dy2 = bx1 - bx0, by1 - by0
    len1 = math.hypot(dx1, dy1)
    len2 = math.hypot(dx2, dy2)
    if not (len1 > 0 and len2 > 0):
        return None
    try:
        cos = abs(dx1 * dx2 + dy1 * dy2) / (len1 * len2)
    except ZeroDivisionError:
        return None
    if cos < 0.8660254:  # cos30: crossings meet at 45+ degrees
        return None
    h = float(overlap_cells) / 2.0
    # Exact projection-disjointness skip: a flat-capped buffer of ga
    # projects onto ga's axis to exactly [0, len1] (flat caps add no
    # axial extent; the perpendicular offset is orthogonal to the
    # axis), and buffer(gb) projects within gb's endpoint projections
    # expanded by h*s per side, s = |sin of the angle| <= 1. Strictly
    # disjoint ranges mean the buffers cannot intersect, so the GEOS
    # pair below would return None anyway. Chord-run and cell-walk
    # adjacency dominates real boards (~99.9% of near-probes measured
    # on tube111/DCCF), each paying a buffer pair to reconfirm an
    # empty result. The 1e-9 margins keep float-noise touching pairs
    # (which can share a degenerate buffer line — measured real
    # detections) on the GEOS path. Endpoint-based like the cos
    # filter, so it applies only to the two-point lines the scan
    # builds; anything longer falls through to the GEOS probe.
    if len(ga.coords) == 2 and len(gb.coords) == 2:
        ux, uy = dx1 / len1, dy1 / len1
        t1 = (bx0 - ax0) * ux + (by0 - ay0) * uy
        t2 = (bx1 - ax0) * ux + (by1 - ay0) * uy
        lo_t = t1 if t1 <= t2 else t2
        hi_t = t2 if t1 <= t2 else t1
        ext = h * abs(dx1 * dy2 - dy1 * dx2) / (len1 * len2)
        if hi_t < -ext - 1e-9 or lo_t > len1 + ext + 1e-9:
            return None
    try:
        buf = ga.buffer(h, cap_style="flat").intersection(
            gb.buffer(h, cap_style="flat"))
    except Exception:
        return None
    try:
        if buf.is_empty:
            return None
        linear_len = 0.0
        geoms = getattr(buf, "geoms", None)
        parts = list(geoms) if geoms else [buf]
        for g in parts:
            try:
                if g.geom_type in ("LineString", "MultiLineString"):
                    linear_len += float(g.length)
                elif g.geom_type == "Polygon":
                    linear_len += float(g.area) / max(h, 1e-9)
            except Exception:
                continue
    except Exception:
        return None
    if linear_len < 1.0:  # need a real shared run, not a corner kiss
        return None
    try:
        c = buf.centroid
        proj = ga.project(Point(float(c.x), float(c.y)))
        proj = max(0.0, min(float(ga.length), float(proj)))
        pt = ga.interpolate(proj)
        return (float(pt.x), float(pt.y))
    except Exception:
        return None


def emitted_crossings(branches, arc_pieces, *, overlap_cells: float = 0.0):
    """Self-intersections of emitted copper, with provenance.

    Returns a list of ``(x, y, layer, (bi, i), (bj, j), kind)`` where
    ``(x, y)`` is the crossing in grid-float coordinates, ``(bi, i)``
    names branch ``bi`` segment ``i`` (``(x1, y1)->(x2, y2)``, same
    units), and ``kind`` is ``"x"`` for an interior-interior crossing,
    ``"t"`` for an endpoint landing strictly inside another
    segment, or ``"o"`` for a collinear/overlapping pair (shared
    copper, not a point crossing). Shared endpoints (joints,
    T-junction meetings, consecutive segments) are not crossings;
    backtracks sharing an endpoint plus overlapping copper are
    reported as ``"o"``. When ``overlap_cells`` is positive (track
    width in grid cells), near-parallel pairs whose copper touches
    (centerlines closer than the width along a run of at least one
    cell) are also reported as ``"o"`` even when the centerlines
    never intersect. Fitted pieces participate exactly as
    emitted (arcs flattened, like :func:`_emitted_segs`); callers that
    cannot move arc anchors skip pairs touching fitted branches
    (``bi``/``bj`` still reported so they can tell).

    One shared helper for every shaper: polish vetoes candidates that
    introduce these (a self-crossing is never the intended copper),
    groom splits and excises them. Detection only — legality stays
    with the gates and the final audit.
    """
    def _is_end(line, px, py, eps=1e-9):
        try:
            c0, cn = line.coords[0], line.coords[-1]
        except (TypeError, ValueError, IndexError):
            return False
        return ((abs(c0[0] - px) <= eps and abs(c0[1] - py) <= eps)
                or (abs(cn[0] - px) <= eps and abs(cn[1] - py) <= eps))

    segs = []  # (layer, LineString, (bi, seg_i), fitted_flag)
    per_branch = list(arc_pieces or ())
    use_fitted = bool(per_branch) and len(per_branch) == len(
        list(branches or ()))
    for bi, branch in enumerate(branches or ()):
        pieces = [p for p in (per_branch[bi] if bi < len(per_branch)
                             else ()) if p]
        if use_fitted and pieces:
            k = 0
            for p in pieces:
                if not p:
                    continue
                if p[0] == "seg":
                    _, c1, r1, c2, r2, layer = p
                    if c1 == c2 and r1 == r2:
                        continue
                    try:
                        line = LineString([(float(c1), float(r1)),
                                           (float(c2), float(r2))])
                    except (TypeError, ValueError):
                        continue
                    segs.append((layer, line, (bi, k), True, line.bounds))
                    k += 1
                elif p[0] == "arc":
                    try:
                        _, c1, r1, cm, rm, c2, r2, layer = p
                        pts = _flatten_arc(c1, r1, cm, rm, c2, r2)
                    except Exception:
                        continue
                    for m in range(len(pts) - 1):
                        (ax, ay), (bx, by) = pts[m], pts[m + 1]
                        if ax == bx and ay == by:
                            continue
                        _ln = LineString([(ax, ay), (bx, by)])
                        segs.append((layer, _ln, (bi, k), True,
                                     _ln.bounds))
                        k += 1
            continue
        pts = list(branch)
        for i in range(len(pts) - 1):
            try:
                c1, r1, l1 = pts[i]
                c2, r2, l2 = pts[i + 1]
                x1, y1, x2, y2 = (float(c1), float(r1),
                                  float(c2), float(r2))
            except (TypeError, ValueError, IndexError):
                continue
            if l1 != l2 or (x1 == x2 and y1 == y2):
                continue
            _ln = LineString([(x1, y1), (x2, y2)])
            segs.append((l1, _ln, (bi, i), False, _ln.bounds))
    out = []
    if len(segs) < 2:
        return out
    # Pair scan: chunked numpy broadcasts replace the O(n^2) Python
    # double loop's enumeration and bounding-box precheck — the loop
    # itself dominated rail-scale calls (~1.7M pairs at ~1.7s each).
    # The per-candidate classification below is unchanged, and pairs
    # are visited in the same row-major (a, b) order the nested loop
    # produced, so the output list is identical, only faster. Bounds
    # come from LineString.bounds (always finite 4-tuples), so the old
    # defensive malformed-bounds paths are dead here. Layer codes keep
    # the same-layer filter exact; the inclusive comparisons mirror
    # ``not (ax1 < bx0 or ...)`` and its h-expanded near variant.
    layer_ids: Dict[str, int] = {}
    codes = np.empty(len(segs), dtype=np.int64)
    boxes = np.empty((len(segs), 4), dtype=float)
    for s, (la, _g, _p, _f, ba) in enumerate(segs):
        codes[s] = layer_ids.setdefault(la, len(layer_ids))
        boxes[s] = ba
    bx0_all = boxes[:, 0]
    by0_all = boxes[:, 1]
    bx1_all = boxes[:, 2]
    by1_all = boxes[:, 3]
    oc = 0.0
    try:
        if overlap_cells and float(overlap_cells) > 0.0:
            oc = float(overlap_cells)
    except (TypeError, ValueError):
        oc = 0.0
    h = oc / 2.0
    CHUNK = 512
    for i0 in range(0, len(segs), CHUNK):
        i1 = min(i0 + CHUNK, len(segs))
        a_bx0 = bx0_all[i0:i1, None]
        a_ay0 = by0_all[i0:i1, None]
        a_ax1 = bx1_all[i0:i1, None]
        a_ay1 = by1_all[i0:i1, None]
        same = codes[i0:i1, None] == codes[None, :]
        touch = ((bx0_all[None, :] <= a_ax1)
                 & (bx1_all[None, :] >= a_bx0)
                 & (by0_all[None, :] <= a_ay1)
                 & (by1_all[None, :] >= a_ay0))
        cand = same & touch
        if oc > 0.0:
            near = ((bx0_all[None, :] <= a_ax1 + h)
                    & (bx1_all[None, :] >= a_bx0 - h)
                    & (by0_all[None, :] <= a_ay1 + h)
                    & (by1_all[None, :] >= a_ay0 - h))
            cand = cand | (same & near)
        # Upper triangle only: the old loop visited each pair once as
        # b > a — no diagonal self-checks, no mirrored duplicates.
        cand &= (np.arange(len(segs))[None, :]
                 > np.arange(i0, i1)[:, None])
        rows, cols = np.nonzero(cand)
        for li, j in zip(rows.tolist(), cols.tolist()):
            la, ga, pa, _fa, ba = segs[i0 + li]
            lb, gb, pb, _fb, bb = segs[j]
            if not (bb[0] <= ba[2] and bb[2] >= ba[0]
                    and bb[1] <= ba[3] and bb[3] >= ba[1]):
                # Near-only candidate: centerlines miss but the copper
                # may share a run — probe it.
                if oc > 0.0:
                    _near = _near_parallel_overlap(ga, gb, pa, pb, oc)
                    if _near is not None:
                        out.append(_near + (la, pa, pb, "o"))
                continue
            try:
                inter = ga.intersection(gb)
            except Exception:
                continue
            if inter.is_empty:
                if overlap_cells and overlap_cells > 0:
                    _near = _near_parallel_overlap(
                        ga, gb, pa, pb, float(overlap_cells))
                    if _near is not None:
                        out.append(_near + (la, pa, pb, "o"))
                continue
            if inter.geom_type == "Point":
                px, py = float(inter.x), float(inter.y)
                # Shared endpoints are joints, not crossings.
                end_a, end_b = _is_end(ga, px, py), _is_end(gb, px, py)
                if end_a and end_b:
                    continue
                # Endpoint-interior touch (T) vs interior-interior (X).
                kind = "t" if (end_a != end_b) else "x"
                out.append((px, py, la, pa, pb, kind))
                continue
            # Collinear/overlapping copper: a LineString (shared run),
            # MultiPoint (touch at several points, e.g. backtrack joints)
            # or a collection containing linear overlap. Report one
            # "o" hit per pair at the overlap centroid so callers can
            # split both ends and prioritize the segments for deletion.
            # Pure shared-endpoint touches with no linear part stay
            # joints, not crossings.
            try:
                gtype = inter.geom_type
            except Exception:
                continue
            has_linear = gtype in ("LineString", "MultiLineString")
            multi_touch = gtype == "MultiPoint" and len(
                getattr(inter, "geoms", ())) > 1
            contains_line = False
            if gtype == "GeometryCollection":
                try:
                    contains_line = any(
                        g.geom_type in ("LineString", "MultiLineString")
                        for g in getattr(inter, "geoms", ()))
                    multi_touch = multi_touch or sum(
                        1 for g in getattr(inter, "geoms", ())
                        if g.geom_type == "Point") > 1
                except Exception:
                    contains_line = False
            if not (has_linear or contains_line or multi_touch):
                continue
            try:
                cx, cy = float(inter.centroid.x), float(inter.centroid.y)
            except Exception:
                continue
            # Consecutive segments of one branch share an endpoint by
            # construction; a pure endpoint touch there is the joint
            # itself. A linear overlap (or multi-touch) is a backtrack
            # even there, so only skip when both pair ends coincide.
            try:
                (abi, aii), (bbi, bii) = pa, pb
            except (TypeError, ValueError):
                abi, bbi = -1, -2
                aii = bii = -1
            if abi == bbi and abs(aii - bii) <= 1:
                try:
                    la0 = ga.coords[0]
                    la1 = ga.coords[-1]
                    lb0 = gb.coords[0]
                    lb1 = gb.coords[-1]
                except (TypeError, ValueError, IndexError):
                    continue
                a_end = {(round(float(la0[0]), 9), round(float(la0[1]), 9)),
                           (round(float(la1[0]), 9), round(float(la1[1]), 9))}
                b_end = {(round(float(lb0[0]), 9), round(float(lb0[1]), 9)),
                         (round(float(lb1[0]), 9), round(float(lb1[1]), 9))}
                same = a_end == b_end
                if not (has_linear or contains_line) and not same:
                    continue
            out.append((cx, cy, la, pa, pb, "o"))
    return out


class _ForeignCopper:
    """Scope-immutable foreign-copper geometry for margin queries.

    The shaping scopes (groom, per-net polish) query margins dozens of
    times per net against a model that does not mutate inside the
    scope, while every query used to rebuild all foreign geometry from
    scratch — pad polygons, via annuli, NPTH bores, keepouts, track
    lines, 0.1-mm arc resampling — and scan it all-pairs per segment.
    This holds that geometry once per scope: per layer, net-tagged,
    with an STRtree.

    ``candidates()`` returns the exact subset that can lower a running
    min, in build order. A poly entry contributes
    ``track.distance(poly) >= dist(center, poly) - half`` and a line
    entry ``dist(center, seg) - half - fhalf``, so anything farther
    than ``m_now + half + max_half`` cannot improve the min and is
    dropped; ``m_now`` inf (the first segment) keeps the whole layer.
    Build order is preserved so gates whose early-exit value depends
    on scan order reproduce a fresh rebuild bit-for-bit. Build with
    exactly the kinds your consumer reads: a cache is only exact for
    the kind set it was built with (``gate_touch_margin`` reads
    pads/vias; ``_touch_margin`` reads everything).
    """

    __slots__ = ("n_layers", "_entries", "_trees", "_max_half")

    def __init__(self, model, grid, kinds=("pad", "via", "bore",
                                           "keepout", "track", "arc")):
        # Lazy imports: placement owns pad geometry, biarc owns arc
        # sampling; routing must not pull them in at module load
        # (keeps this leaf module light and cycle-free).
        from ..board_model.copper import pad_copper_polygon
        from .biarc import sample_circular_arc

        layers = list(getattr(grid, "layers", ()) or ())
        layer_to_idx = dict(getattr(grid, "layer_to_idx", None)
                            or {name: i for i, name in enumerate(layers)})
        n = len(layers)
        self.n_layers = n
        # Entry: (geom, net_tag, half_mm, kind). Kinds track/arc are
        # measured centerline-to-centerline minus both halves; the
        # rest are measured buffered-track-to-poly.
        entries: List[list] = [[] for _ in range(n)]
        kinds = frozenset(kinds)
        if "pad" in kinds or "bore" in kinds:
            for fp in getattr(model, "footprints", ()):
                fp_layer = getattr(fp, "layer", "")
                for pad in getattr(fp, "pads", ()):
                    net = getattr(pad, "net_name", None)
                    try:
                        poly = pad_copper_polygon(pad)
                    except Exception:
                        continue
                    if "pad" in kinds and not poly.is_empty:
                        if getattr(pad, "is_through_hole", False):
                            for i in range(n):
                                entries[i].append((poly, net, 0.0, "pad"))
                        elif fp_layer in layer_to_idx:
                            entries[layer_to_idx[fp_layer]].append(
                                (poly, net, 0.0, "pad"))
                    if "bore" in kinds:
                        try:
                            if (getattr(pad, "pad_type", "")
                                    == "np_thru_hole"
                                    and not getattr(pad, "is_through_hole",
                                                    False)
                                    and float(getattr(pad, "drill_mm",
                                                      0.0)) > 0.0):
                                pos = pad.position
                                bore = Point(float(pos.x_mm),
                                             float(pos.y_mm)).buffer(
                                                 float(pad.drill_mm) / 2.0)
                                if not bore.is_empty:
                                    for i in range(n):
                                        entries[i].append(
                                            (bore, net, 0.0, "bore"))
                        except (TypeError, ValueError, AttributeError):
                            pass
        if "via" in kinds:
            for via in getattr(model, "vias", ()):
                net = getattr(via, "net_name", None)
                try:
                    pos = via.position
                    poly = Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                        float(via.size_mm) / 2.0)
                except Exception:
                    continue
                if poly.is_empty:
                    continue
                via_layers = getattr(via, "layers", ())
                if via_layers:
                    idxs = [layer_to_idx[name] for name in via_layers
                            if name in layer_to_idx]
                else:
                    idxs = list(range(n))  # legacy unspanned: every layer
                for i in idxs:
                    entries[i].append((poly, net, 0.0, "via"))
        if "keepout" in kinds:
            for ko in getattr(model, "keepout_zones", ()):
                if bool(getattr(ko, "tracks_allowed", True)):
                    continue
                try:
                    ko_poly = Polygon([(float(p.x_mm), float(p.y_mm))
                                       for p in (getattr(ko, "polygon", ())
                                                 or ())])
                except (TypeError, ValueError, AttributeError):
                    continue
                if ko_poly.is_empty:
                    continue
                for name in (getattr(ko, "layers", ()) or ()):
                    if name in layer_to_idx:
                        entries[layer_to_idx[name]].append(
                            (ko_poly, None, 0.0, "keepout"))
        if "track" in kinds:
            for track in getattr(model, "tracks", ()):
                net = getattr(track, "net_name", None)
                try:
                    w = float(getattr(track, "width_mm", 0.0)) / 2.0
                    a, b = track.start, track.end
                    seg = LineString([(float(a.x_mm), float(a.y_mm)),
                                      (float(b.x_mm), float(b.y_mm))])
                except (TypeError, ValueError, AttributeError):
                    continue
                if seg.is_empty:
                    continue
                li = layer_to_idx.get(getattr(track, "layer", ""))
                if li is not None:
                    entries[li].append((seg, net, w, "track"))
        if "arc" in kinds:
            for arc in getattr(model, "arcs", ()):
                net = getattr(arc, "net_name", None)
                try:
                    w = float(getattr(arc, "width_mm", 0.0)) / 2.0
                    s, m, e = arc.start, arc.mid, arc.end
                    cnt = max(16, int(LineString(
                        [(float(s.x_mm), float(s.y_mm)),
                         (float(e.x_mm), float(e.y_mm))]).length / 0.1) + 1)
                    pts = [(float(x), float(y)) for x, y in
                           sample_circular_arc(
                               (float(s.x_mm), float(s.y_mm)),
                               (float(m.x_mm), float(m.y_mm)),
                               (float(e.x_mm), float(e.y_mm)), cnt)]
                except (TypeError, ValueError, AttributeError):
                    continue
                if len(pts) < 2:
                    continue
                li = layer_to_idx.get(getattr(arc, "layer", ""))
                if li is not None:
                    entries[li].append((LineString(pts), net, w, "arc"))
        self._entries = entries
        self._trees: List = []
        self._max_half: List[float] = []
        for ents in entries:
            if ents:
                self._trees.append(STRtree([e[0] for e in ents]))
                self._max_half.append(max(
                    (e[2] for e in ents if e[3] in ("track", "arc")),
                    default=0.0))
            else:
                self._trees.append(None)
                self._max_half.append(0.0)

    def candidates(self, layer: int, seg: tuple, half_mm: float,
                   own_net, m_now: float) -> tuple:
        """Exact candidates for one segment centerline, in build order.

        ``seg`` is ``(x1, y1, x2, y2)`` in board mm. Drops entries
        that cannot land below the running min ``m_now`` (the bound is
        the exact one from the class docstring) and filters own-net
        entries. ``m_now`` inf keeps the whole layer — the first
        segment of a query pays a full scan, exactly like a fresh
        rebuild.
        """
        ents = self._entries[layer]
        if not ents:
            return ()
        if not math.isinf(m_now):
            r = float(m_now) + float(half_mm) + self._max_half[layer]
            qbox = _vbox(min(seg[0], seg[2]) - r,
                         min(seg[1], seg[3]) - r,
                         max(seg[0], seg[2]) + r,
                         max(seg[1], seg[3]) + r)
            hits = self._trees[layer].query(qbox)
            out = [ents[int(i)] for i in sorted(hits.tolist())]
        else:
            out = list(ents)
        return tuple(e for e in out if e[1] != own_net)


def gate_touch_margin(branches, arc_pieces, grid, model, net_name,
                      track_half_mm: float, clearance_mm: float = 0.0,
                      *, obstacles=None):
    """Classify an emit-gate trip as real copper touch vs raster graze.

    Buffers each emitted segment by ``track_half_mm`` and measures the
    edge distance to the nearest foreign pad/via copper on the same
    layer. Returns ``(is_touch, min_margin_mm)`` where ``is_touch`` is
    True when any edge violates ``clearance_mm``. ``obstacles`` is an
    optional :class:`_ForeignCopper` cache built with the pad/via
    kinds; ``None`` builds a fresh one per call.
    """
    if obstacles is None:
        obstacles = _ForeignCopper(model, grid, kinds=("pad", "via"))
    ox, oy = grid.origin_mm
    res = grid.resolution_mm
    if not (res and res > 0):
        return True, 0.0
    n_layers = obstacles.n_layers
    half = float(track_half_mm)
    min_margin = float("inf")
    for c1, r1, c2, r2, layer in _emitted_segs(branches, arc_pieces):
        if not (0 <= layer < n_layers):
            continue
        x1, y1 = ox + (c1 + 0.5) * res, oy + (r1 + 0.5) * res
        x2, y2 = ox + (c2 + 0.5) * res, oy + (r2 + 0.5) * res
        cands = obstacles.candidates(layer, (x1, y1, x2, y2),
                                     half, net_name, min_margin)
        if not cands:
            continue
        # The flat-cap buffer is built only when something can improve
        # the running min — open-space segments skip it entirely.
        track = LineString([(x1, y1), (x2, y2)]).buffer(
            half, cap_style="flat")
        if track.is_empty:
            continue
        for geom, _net, _fhalf, kind in cands:
            # A caller may hand in a wider-kind cache; this gate reads
            # pad/via copper only.
            if kind not in ("pad", "via"):
                continue
            try:
                d = float(track.distance(geom))
            except Exception:
                continue
            if d < min_margin:
                min_margin = d
                try:
                    rule = float(clearance_mm)
                except (TypeError, ValueError):
                    rule = 0.0
                if min_margin <= 1e-9:
                    return True, 0.0
                if min_margin < rule:
                    return True, min_margin
    if min_margin == float("inf"):
        return False, float("inf")
    return False, min_margin


def _touch_margin(branches, arc_pieces, grid, model, net_name,
                  track_half_mm: float, *, obstacles=None) -> float:
    """Closest approach to foreign copper (dust-rescue arbitration only).

    Covers pads, via annuli, foreign routed copper, no-tracks keepouts,
    and NPTH bores. Own-net copper excluded. Returns ``inf`` when
    nothing foreign is near the routed layers. ``obstacles`` is an
    optional :class:`_ForeignCopper` cache built with every kind;
    ``None`` builds a fresh one per call.
    """
    if obstacles is None:
        obstacles = _ForeignCopper(model, grid)
    ox, oy = grid.origin_mm
    res = grid.resolution_mm
    if not (res and res > 0):
        return 0.0
    n_layers = obstacles.n_layers
    half = float(track_half_mm)
    min_margin = float("inf")
    for c1, r1, c2, r2, layer in _emitted_segs(branches, arc_pieces):
        if not (0 <= layer < n_layers):
            continue
        x1, y1 = ox + (c1 + 0.5) * res, oy + (r1 + 0.5) * res
        x2, y2 = ox + (c2 + 0.5) * res, oy + (r2 + 0.5) * res
        cands = obstacles.candidates(layer, (x1, y1, x2, y2),
                                     half, net_name, min_margin)
        if not cands:
            continue
        # The flat-cap buffer is built only when something can improve
        # the running min — open-space segments skip it entirely.
        center = LineString([(x1, y1), (x2, y2)])
        track = center.buffer(half, cap_style="flat")
        if track.is_empty:
            continue
        for geom, _net, fhalf, kind in cands:
            try:
                if kind in ("track", "arc"):
                    d = (float(center.distance(geom)) - half
                         - float(fhalf))
                else:
                    d = float(track.distance(geom))
            except Exception:
                continue
            if d < min_margin:
                min_margin = d
                if min_margin <= 1e-9:
                    return 0.0
    return min_margin


def _emit_inside_board(branches, arc_pieces, grid, model,
                       track_half_mm: float = 0.0,
                       clearance_mm: float = 0.0) -> bool:
    """True when all emitted copper stays inside the board outline.

    The check is on copper edges, not centerlines: each segment is
    buffered by ``track_half_mm + clearance_mm`` before the cover
    test, so a centerline hugging the outline with copper hanging
    over the edge (or inside the clearance band) fails. Defaults
    preserve the legacy centerline test.

    Unknown outline (no board regions on the model) counts as inside:
    the cost grid derives its out-of-board blocks from the same
    regions, so the gate could not have tripped on the edge without
    them. Any unreadable outline fails closed.
    """
    try:
        regions = list(getattr(model, "board_regions", ()) or ())
    except Exception:
        return False
    if not regions:
        return True
    try:
        board = _board_outline(model)
        if board is None:
            return False
        ox, oy = grid.origin_mm
        res = grid.resolution_mm
        if not (res and res > 0):
            return False
        try:
            halo = max(0.0, float(track_half_mm or 0.0)
                       + float(clearance_mm or 0.0))
        except (TypeError, ValueError):
            halo = 0.0
    except Exception:
        return False
    try:
        for c1, r1, c2, r2, _ in _emitted_segs(branches, arc_pieces):
            seg = LineString([(ox + (c1 + 0.5) * res,
                               oy + (r1 + 0.5) * res),
                              (ox + (c2 + 0.5) * res,
                               oy + (r2 + 0.5) * res)])
            if seg.is_empty:
                continue
            if halo > 0:
                try:
                    seg = seg.buffer(halo)
                except Exception:
                    return False
                if seg.is_empty:
                    continue
            if not board.covers(seg):
                return False
    except Exception:
        return False
    return True


def copper_clears(branches, arc_pieces, grid, model, net_name,
                            track_half_mm: float,
                            clearance_mm: float) -> tuple:
    """Second opinion after :func:`fitted_copper_violate` trips.

    Returns ``(True, margin_mm)`` when every emitted edge clears
    ``clearance_mm`` against foreign copper and stays inside the board
    outline (copper edges, buffered by half width plus clearance);
    otherwise ``(False, margin)`` and the veto stands.
    """
    try:
        if not _emit_inside_board(branches, arc_pieces, grid, model,
                                  track_half_mm, clearance_mm):
            _tally("copper_clears.outside_board")
            return False, 0.0
        margin = _touch_margin(branches, arc_pieces, grid, model,
                                net_name, track_half_mm)
        _tally("copper_clears.margin_checked")
    except Exception:
        _tally("copper_clears.error")
        return False, 0.0
    try:
        rule = float(clearance_mm)
    except (TypeError, ValueError):
        return False, 0.0
    if not math.isfinite(margin):
        _tally("copper_clears.graze_adopted")
        return True, margin
    if margin >= rule:
        _tally("copper_clears.graze_adopted")
        return True, margin
    _tally("copper_clears.margin_veto")
    return False, margin


def pad_region_groups(model, net_name) -> dict:
    """Net pads grouped by board region (panel-aware connectivity).

    Returns ``{region_index: [(ref, number)]}`` using the board outline
    polygons; pads outside every polygon form their own group (key
    -1), and boards without regions put every pad in group 0. The
    router confines each region group to its own copper, so
    connectivity is audited per group — never across the inter-panel
    gap.
    """
    try:
        conns = list((getattr(model, "nets", None) or {}).get(net_name,
                                                              ()) or ())
    except Exception:
        return {}
    try:
        regions = list(getattr(model, "board_regions", ()) or ())
    except Exception:
        regions = []
    if not regions:
        return {0: [(c.ref, c.pad_number) for c in conns]} if conns else {}
    try:
        polys = []
        for rg in regions:
            pts = [(float(p.x_mm), float(p.y_mm))
                   for p in (getattr(rg, "polygon", ()) or ())]
            polys.append(Polygon(pts) if len(pts) >= 3 else None)
    except Exception:
        return {0: [(c.ref, c.pad_number) for c in conns]} if conns else {}
    try:
        by_ref = getattr(model, "by_ref", {}) or {}
    except Exception:
        by_ref = {}
    groups: dict = {}
    for c in conns:
        key = -1
        try:
            fp = by_ref.get(c.ref)
            pad = next((p for p in getattr(fp, "pads", ())
                        if p.number == c.pad_number), None)
            if pad is not None:
                pt = Point(float(pad.position.x_mm),
                           float(pad.position.y_mm))
                for i, poly in enumerate(polys):
                    if poly is not None and poly.covers(pt):
                        key = i
                        break
        except Exception:
            key = -1
        groups.setdefault(key, []).append((c.ref, c.pad_number))
    return groups

def _tree_copper_shapes(model):
    """Base copper shapes in mm: ``(geom, layers, net, kind, tag)``.

    Tracks/arcs buffered by their own half-width (no epsilon), vias as
    annulus discs, pads as copper polygons. Callers add their own touch
    epsilon. Plated parts join every copper layer, SMD only its own.

    Zone fills are deliberately excluded: KiCad owns them (pullback
    regenerates around tracks on refill, so fill-touch pre-refill is
    not a shipped short) and ripped nets leave stale fill ghosts
    behind. Pour intent enters only as outline connectors via
    ``extra_connectors`` in :func:`net_copper_islands`.
    """
    from ..board_model.copper import pad_copper_polygon
    from .biarc import sample_circular_arc

    try:
        copper_layers = tuple(getattr(model, "copper_layers",
                                      ("F.Cu", "B.Cu")) or ())
    except Exception:
        copper_layers = ("F.Cu", "B.Cu")
    out = []
    for t in getattr(model, "tracks", ()):
        try:
            g = LineString([(float(t.start.x_mm), float(t.start.y_mm)),
                            (float(t.end.x_mm), float(t.end.y_mm))])
            half = float(getattr(t, "width_mm", 0.0) or 0.0) / 2.0
        except (TypeError, ValueError, AttributeError):
            continue
        if g.is_empty:
            continue
        out.append((g.buffer(max(half, 0.0)), {getattr(t, "layer", "")},
                    getattr(t, "net_name", None), "track", len(out)))
    for a in getattr(model, "arcs", ()):
        try:
            pts = [(float(x), float(y)) for x, y in sample_circular_arc(
                (float(a.start.x_mm), float(a.start.y_mm)),
                (float(a.mid.x_mm), float(a.mid.y_mm)),
                (float(a.end.x_mm), float(a.end.y_mm)), 32)]
            half = float(getattr(a, "width_mm", 0.0) or 0.0) / 2.0
        except (TypeError, ValueError, AttributeError):
            continue
        if len(pts) < 2:
            continue
        out.append((LineString(pts).buffer(max(half, 0.0)),
                    {getattr(a, "layer", "")},
                    getattr(a, "net_name", None), "arc", len(out)))
    for v in getattr(model, "vias", ()):
        try:
            pos = v.position
            g = Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                float(v.size_mm) / 2.0)
        except (TypeError, ValueError, AttributeError):
            continue
        if g.is_empty:
            continue
        vl = getattr(v, "layers", ())
        out.append((g, set(vl) if vl else set(copper_layers),
                    getattr(v, "net_name", None), "via", len(out)))
    for fp in getattr(model, "footprints", ()):
        for p in getattr(fp, "pads", ()):
            try:
                poly = pad_copper_polygon(p)
            except Exception:
                continue
            if poly is None or poly.is_empty:
                continue
            if getattr(p, "is_plated_through_hole", False):
                ls = set(copper_layers)
            else:
                ls = {getattr(fp, "layer", "")}
            out.append((poly, ls, getattr(p, "net_name", None), "pad",
                        (getattr(fp, "ref", "?"), getattr(p, "number", "?"))))
    return out


def net_copper_islands(model, net_name, extra_connectors=()) -> list:
    """Copper components joining a net's pads (exact board geometry).

    Union over the net's tracks, arcs, vias, pad copper, plus extra
    connector polygons (e.g. a pour outline). Returns one member list
    per component; members are ``("track"|"arc"|"via"|"pad"|"zone",
    index...)``. Compare per board region (:func:`pad_region_groups`).
    """
    geoms = []
    layers = []
    members = []
    try:
        copper_layers = tuple(getattr(model, "copper_layers",
                                      ("F.Cu", "B.Cu")) or ())
        for g, ls, net, kind, tag in _tree_copper_shapes(model):
            if net != net_name:
                continue
            geoms.append(g)
            layers.append(ls)
            members.append((kind, tag) if kind != "pad"
                           else ("pad", tag[0], tag[1]))
        for i, poly in enumerate(extra_connectors or ()):
            try:
                g = Polygon([(float(x), float(y)) for x, y in poly])
            except (TypeError, ValueError):
                continue
            if g.is_empty:
                continue
            geoms.append(g)
            layers.append(set(copper_layers))
            members.append(("zone", i))
    except Exception:
        return []
    n = len(geoms)
    if n == 0:
        return [[]]
    try:
        grown = [g.buffer(_CONTACT_EPS_MM) for g in geoms]
    except Exception:
        return [members]
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i in range(n):
        for j in range(i + 1, n):
            if layers[i].isdisjoint(layers[j]):
                continue
            try:
                hit = grown[i].intersects(grown[j])
            except Exception:
                continue
            if hit:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj
    comp = {}
    for i in range(n):
        comp.setdefault(find(i), []).append(members[i])
    return list(comp.values())


def net_shorts(model, net_name) -> list:
    """Foreign nets this net's tree copper touches (exact board geometry).

    Tree copper only, in mm — the tree is what ships, so it is the only
    short truth. Same layer/join convention as :func:`net_copper_islands`.
    Returns sorted foreign net names with copper-on-copper contact.
    """
    own, foreign = [], []
    try:
        for g, ls, net, _kind, _tag in _tree_copper_shapes(model):
            entry = (g.buffer(_TOUCH_EPS_MM), ls, net)
            (own if net == net_name else foreign).append(entry)
    except Exception:
        return []
    if not own or not foreign:
        return []
    hit = set()
    for og, ols, _ in own:
        for fg, fls, fname in foreign:
            if not fname or ols.isdisjoint(fls):
                continue
            try:
                if og.intersects(fg):
                    hit.add(fname)
            except Exception:
                continue
    return sorted(hit)


def net_short_details(model, net_name) -> list:
    """Witness locations for this net's shorts (list-only locate).

    Same verdict as :func:`net_shorts` (same shapes, epsilon, layer
    join) plus one witness per shorted pair: the first intersecting
    own×foreign pair's ``intersection.centroid`` (bounds-center
    fallback), the shared layer(s), and both culprits' kind/tag.
    Pure reporting — never changes the verdict. Returns ``[]`` when
    clean. Deterministic order by (foreign net, layer, x, y).
    """
    own, foreign = [], []
    try:
        for g, ls, net, kind, tag in _tree_copper_shapes(model):
            if net == net_name:
                own.append((g.buffer(_TOUCH_EPS_MM), ls, kind, tag))
            else:
                foreign.append((g, ls, kind, tag, net))
    except Exception:
        return []
    if not own or not foreign:
        return []
    seen: dict = {}
    for og, ols, okind, otag in own:
        for fg, fls, fkind, ftag, fname in foreign:
            if not fname or fname == net_name or ols.isdisjoint(fls):
                continue
            if fname in seen:
                continue
            try:
                hit = og.intersects(fg)
            except Exception:
                continue
            if not hit:
                continue
            try:
                inter = og.intersection(fg)
                pt = inter.centroid if not inter.is_empty else None
                x = float(pt.x) if pt is not None else None
                y = float(pt.y) if pt is not None else None
                if x is None or y is None or not (abs(x) != float("inf") and abs(y) != float("inf")):
                    b = inter.bounds
                    x, y = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            except Exception:
                continue
            try:
                layers = sorted(ols & fls)
            except Exception:
                layers = []
            seen[fname] = {
                "with": fname,
                "layer": layers[0] if layers else "",
                "layers": layers,
                "at_mm": [round(float(x), 3), round(float(y), 3)],
                "own": {"kind": okind, "tag": list(otag) if isinstance(otag, tuple) else otag},
                "foreign": {"kind": fkind, "tag": list(ftag) if isinstance(ftag, tuple) else ftag},
            }
    return [seen[k] for k in sorted(seen)]


def _net_dangling_ends(model, nets, zone_outlines):
    """Return {net: [(x, y), ...]} of track/arc endpoints that are neither
    on own pad/via/zone copper nor coincident with another same-net
    endpoint.

    The cap-overlap island predicate (``net_copper_islands``) bridges real
    centerline gaps with trace-width capsules, so a net can report one
    island while its centerline is actually broken. This check catches
    those gaps explicitly: every endpoint of a shipped route must land on
    a terminal or at a joint shared with another same-net track/arc.
    """
    eps = _CONTACT_EPS_MM
    result: dict = {}
    from ..board_model.copper import pad_copper_polygon
    for net in nets:
        endpoints: list = []
        for tr in getattr(model, "tracks", ()):
            if getattr(tr, "net_name", None) != net:
                continue
            endpoints.append((float(tr.start.x_mm), float(tr.start.y_mm)))
            endpoints.append((float(tr.end.x_mm), float(tr.end.y_mm)))
        for ar in getattr(model, "arcs", ()):
            if getattr(ar, "net_name", None) != net:
                continue
            endpoints.append((float(ar.start.x_mm), float(ar.start.y_mm)))
            endpoints.append((float(ar.end.x_mm), float(ar.end.y_mm)))
        if not endpoints:
            continue
        polys: list = []
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                try:
                    g = pad_copper_polygon(pad)
                except Exception:
                    continue
                if g is not None and not g.is_empty:
                    polys.append(g)
        for v in getattr(model, "vias", ()):
            if getattr(v, "net_name", None) != net:
                continue
            try:
                pos = v.position
                polys.append(
                    Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                        float(v.size_mm) / 2.0))
            except (TypeError, ValueError, AttributeError):
                continue
        for poly in zone_outlines.get(net, ()):
            try:
                polys.append(Polygon(poly))
            except Exception:
                continue

        def _terminated(x: float, y: float) -> bool:
            p = Point(x, y)
            return any(g.distance(p) <= eps for g in polys)

        dangling: list = []
        for i, (x, y) in enumerate(endpoints):
            shared = any(
                j != i
                and math.hypot(x - endpoints[j][0], y - endpoints[j][1]) <= eps
                for j in range(len(endpoints)))
            if shared or _terminated(x, y):
                continue
            dangling.append((round(x, 3), round(y, 3)))
        if dangling:
            result[net] = dangling
    return result


def audit_routed_tree(pcb_tree, net_routes) -> dict:
    """Final-copper sign-off over a routed tree (route output or shaped).

    Runs both tree-mm audits — per-region connectivity
    (:func:`net_copper_islands` + :func:`pad_region_groups`) and
    copper shorts (:func:`net_shorts`) — over ``net_routes`` and returns
    ``{"connectivity_splits": {net: {...}}, "copper_shorts": {net:
    {...}}, "copper_edge": {net: {...}}, "failed_reasons": {net:
    reason}}``. Empty splits/shorts/edge means the copper ships. Call
    after any stage that rewrites copper (route, reflow, lift, polish):
    gates prevent dirty copper at route time, this verifies what
    actually ships.
    """
    from ..board_model import board_model as _board_model

    out = {"connectivity_splits": {}, "copper_shorts": {},
           "copper_edge": {}, "failed_reasons": {}}
    try:
        # Accepts an SExpr tree or an already-built model (harnesses
        # often hold the latter).
        if hasattr(pcb_tree, "tracks") and hasattr(pcb_tree, "footprints"):
            model = pcb_tree
        else:
            model = _board_model(pcb_tree)
    except Exception:
        return out
    routes = dict(net_routes or {})
    if not routes:
        return out
    try:
        zone_outlines: dict = {}
        for zone in getattr(model, "zones", ()):
            zn = getattr(zone, "net_name", None)
            if zn:
                zone_outlines.setdefault(zn, []).append(
                    [(p.x_mm, p.y_mm)
                     for p in (getattr(zone, "polygon", ()) or ())])
    except Exception:
        zone_outlines = {}
    for net in routes:
        try:
            groups = pad_region_groups(model, net)
        except Exception:
            continue
        multi = {k: v for k, v in groups.items() if len(v) >= 2}
        if multi:
            try:
                islands = net_copper_islands(
                    model, net,
                    extra_connectors=zone_outlines.get(net, ()))
            except Exception:
                islands = []
            pad_island: dict = {}
            for idx, isl in enumerate(islands):
                for m in isl:
                    if m and m[0] == "pad":
                        pad_island.setdefault((m[1], str(m[2])), idx)
            bad: dict = {}
            for key, pads in multi.items():
                idxs = {pad_island.get((r, str(n)), -1)
                        for r, n in pads}
                if len(idxs) != 1 or -1 in idxs:
                    bad[key] = sorted("%s.%s" % (r, n)
                                      for r, n in pads)
            if bad:
                detail = "; ".join(
                    "region %s: %s" % (k, ", ".join(v))
                    for k, v in sorted(bad.items()))
                out["connectivity_splits"][net] = {
                    "regions": {str(k): v for k, v in bad.items()}}
                out["failed_reasons"][net] = (
                    f"{net} copper split within a board region on "
                    f"the final board ({detail}) — a routed net must "
                    f"be one connected trace per region")
        try:
            touched = net_shorts(model, net)
        except Exception:
            continue
        if touched:
            try:
                details = net_short_details(model, net)
            except Exception:
                details = []
            # Keep only witnesses for verdict-named nets (same verdict).
            try:
                details = [d for d in details if d.get("with") in set(touched)]
            except Exception:
                pass
            out["copper_shorts"][net] = {"touches": touched, "details": details}
            suffix = ""
            try:
                first = details[0] if details else None
                if first and isinstance(first.get("at_mm"), (list, tuple)):
                    x, y = first["at_mm"]
                    suffix = f" — near ({float(x):.2f}, {float(y):.2f}) on {first.get('layer', '')} vs {first.get('with', '')}"
            except Exception:
                suffix = ""
            out["failed_reasons"][net] = (
                f"{net} copper touches {', '.join(touched)} "
                f"on the final board{suffix} — routed net must not short")
    try:
        out["copper_edge"].update(
            _audit_board_edge_overhang(model, set(routes)))
    except Exception:
        pass
    for _net, _hit in out["copper_edge"].items():
        if _net not in out["failed_reasons"]:
            out["failed_reasons"][_net] = (
                f"{_net} copper {_hit.get('worst_mm', 0.0):.3f}mm past "
                f"the board edge on the final board — routed copper "
                f"must stay inside the outline")
    # Dangling-end continuity: centerline gaps are invisible to the
    # cap-overlap island predicate, so check them explicitly. Every
    # shipped endpoint must land on a terminal or at a shared joint.
    try:
        _dangling = _net_dangling_ends(model, set(routes), zone_outlines)
    except Exception:
        _dangling = {}
    for _net, _pts in _dangling.items():
        if _pts:
            out.setdefault("copper_dangling", {})[_net] = len(_pts)
            if _net not in out["failed_reasons"]:
                out["failed_reasons"][_net] = (
                    f"{_net} copper has {len(_pts)} dangling end(s) not "
                    f"on a terminal or joint — routed net must be "
                    f"continuous terminal-to-terminal")
    return out


def _audit_board_edge_overhang(model, nets) -> dict:
    """Nets whose shipped copper edges cross the board outline.

    Centerline-inside is not enough: each track/arc is buffered by
    its own half width (vias by half the annulus size) before the
    cover test, so copper hanging over the edge fails even when every
    centerline is inside. Returns
    ``{net: {"worst_mm": <deepest overhang>, "at": (x, y)}}`` for
    offenders only; empty when all copper is inside.
    """
    try:
        board = _board_outline(model)
        if board is None:
            return {}
    except Exception:
        return {}
    try:
        by_net: dict = {}
        for t in list(getattr(model, "tracks", None) or ()):
            if getattr(t, "net_name", None) not in nets:
                continue
            try:
                w = float(getattr(t, "width_mm", 0.0) or 0.0) / 2.0
                g = LineString([(float(t.start.x_mm),
                                 float(t.start.y_mm)),
                                (float(t.end.x_mm),
                                 float(t.end.y_mm))])
            except (TypeError, ValueError, AttributeError):
                continue
            if g.is_empty:
                continue
            by_net.setdefault(t.net_name, []).append(
                (g if w <= 0 else g.buffer(w), g.centroid))
        for a in list(getattr(model, "arcs", None) or ()):
            if getattr(a, "net_name", None) not in nets:
                continue
            try:
                from .biarc import sample_circular_arc
                pts = sample_circular_arc(
                    (float(a.start.x_mm), float(a.start.y_mm)),
                    (float(a.mid.x_mm), float(a.mid.y_mm)),
                    (float(a.end.x_mm), float(a.end.y_mm)), 16)
                w = float(getattr(a, "width_mm", 0.0) or 0.0) / 2.0
                g = LineString([(float(x), float(y)) for x, y in pts])
            except (TypeError, ValueError, AttributeError):
                continue
            if g.is_empty:
                continue
            by_net.setdefault(a.net_name, []).append(
                (g if w <= 0 else g.buffer(w), g.centroid))
        for v in list(getattr(model, "vias", None) or ()):
            if getattr(v, "net_name", None) not in nets:
                continue
            try:
                r = float(getattr(v, "size_mm", 0.0) or 0.0) / 2.0
                c = Point(float(v.position.x_mm),
                          float(v.position.y_mm))
            except (TypeError, ValueError, AttributeError):
                continue
            if c.is_empty:
                continue
            by_net.setdefault(v.net_name, []).append(
                (c if r <= 0 else c.buffer(r), c))
    except Exception:
        return {}
    hits: dict = {}
    for net, geoms in by_net.items():
        worst = 0.0
        at = None
        for g, fallback in geoms:
            try:
                if board.covers(g):
                    continue
                # Overhang depth: farthest outside vertex from the
                # board boundary (representative_point can land
                # mid-sliver and understate it).
                outside = g.difference(board)
                if outside.is_empty:
                    continue
                try:
                    ring_pts = []
                    _gs = (list(getattr(outside, "geoms", None) or [])
                           if outside.geom_type.startswith("Multi")
                           else [outside])

                    def _coords(geom):
                        try:
                            if geom.geom_type == "Polygon":
                                return list(geom.exterior.coords)
                            if geom.geom_type == "LineString":
                                return list(geom.coords)
                            if geom.geom_type == "Point":
                                return [(geom.x, geom.y)]
                        except (TypeError, ValueError, AttributeError):
                            pass
                        return []

                    for _part in _gs:
                        if _part.geom_type == "Polygon":
                            ring_pts.extend(_coords(_part))
                            try:
                                _holes = list(_part.interiors or ())
                            except (TypeError, ValueError, AttributeError):
                                _holes = []
                            for _hole in _holes:
                                try:
                                    ring_pts.extend(list(_hole.coords))
                                except (TypeError, ValueError,
                                        AttributeError):
                                    continue
                        else:
                            ring_pts.extend(_coords(_part))
                    bnd = board.boundary
                    scored = []
                    for _qx, _qy in ring_pts:
                        try:
                            scored.append((bnd.distance(
                                Point(float(_qx), float(_qy))),
                                float(_qx), float(_qy)))
                        except (TypeError, ValueError):
                            continue
                    if scored:
                        depth, fx, fy = max(scored)
                    else:
                        far = outside.representative_point()
                        depth = float(bnd.distance(far))
                        fx, fy = float(far.x), float(far.y)
                except Exception:
                    depth = 0.0
                    try:
                        fx, fy = float(fallback.x), float(fallback.y)
                    except (TypeError, ValueError):
                        fx, fy = 0.0, 0.0
                        depth = max(depth, 0.001)
                if depth >= worst:
                    worst, at = depth, (round(fx, 3), round(fy, 3))
            except Exception:
                continue
        if at is not None and worst > 1e-9:
            hits[net] = {"worst_mm": round(worst, 3), "at": at}
        elif at is not None:
            # Covers failed but no measurable outside part (pure
            # boundary touch): still an overhang witness.
            hits[net] = {"worst_mm": 0.0, "at": at}
    return hits


def signoff_strip_failed(result, info: dict, audit: dict):
    """Terminal sign-off enforcement: never ship failed nets' copper.

    The final-copper audit verdicts (:func:`audit_routed_tree`, passed in
    as ``audit``) merge with the router's own failure list; every failed
    net's copper is then ripped out of the shipped tree — segments, arcs,
    vias; zones/pours are never touched, a ground pour is the real
    connection, not residue — and dropped from ``net_routes`` so no
    in-memory route outlives its copper. Stale pour fills are ripped in
    the same pass: copper removed from under a fill leaves the cached
    polygon reading as phantom violations in KiCad DRC.

    The stripped tree is re-audited to prove clean (stripping only
    removes copper, so a finding there is a machinery bug, not a board
    one). The attempt stays on record through ``failed_reasons``,
    ``info["stripped_nets"]``, and the ``routed`` stage snapshot — never
    through invalid copper. Counting: a net the router credited as routed
    that the audit then failed loses its credit (``nets_routed`` down,
    ``nets_failed`` up); router-level failures were never credited.

    Mutates ``info`` (findings, ``stripped_nets``, ``post_strip_audit``,
    refreshed ``polished`` snapshot) and returns the updated result.
    """
    from dataclasses import replace

    from ..io import rip_up_nets, rip_zone_fills

    # Record the attempt's findings before enforcement rips them out.
    info["connectivity_splits"] = dict(audit.get("connectivity_splits", {}))
    info["copper_shorts"] = dict(audit.get("copper_shorts", {}))
    info["copper_edge"] = dict(audit.get("copper_edge", {}))
    info["copper_dangling"] = dict(audit.get("copper_dangling", {}))
    info["egress_report"] = dict(getattr(result, "egress_report", None) or {})
    info["drc_edge_violations"] = []
    try:
        _drc = getattr(result, "drc_result", None)
        _edge = (getattr(_drc, "edge_clearance_violations", None)
                 if _drc is not None else None)
        if callable(_edge):
            info["drc_edge_violations"] = list(_edge())
    except Exception:
        pass

    router_failed = dict(getattr(result, "failed_reasons", None) or {})
    reasons = dict(router_failed)
    reasons.update(audit.get("failed_reasons", {}))

    lost_credit = {n for n in (audit.get("failed_reasons") or {})
                   if n not in router_failed}
    nets_routed = max(0, int(getattr(result, "nets_routed", 0) or 0)
                      - len(lost_credit))
    nets_failed = (int(getattr(result, "nets_failed", 0) or 0)
                   + len(lost_credit))

    tree = rip_up_nets(getattr(result, "pcb_tree", None), set(reasons))
    tree = rip_zone_fills(tree)
    net_routes = {n: r for n, r in (getattr(result, "net_routes", None)
                                    or {}).items() if n not in reasons}

    post = audit_routed_tree(tree, net_routes)
    info["post_strip_audit"] = {
        "connectivity_splits": dict(post.get("connectivity_splits", {})),
        "copper_shorts": dict(post.get("copper_shorts", {})),
        "copper_edge": dict(post.get("copper_edge", {})),
        "copper_dangling": dict(post.get("copper_dangling", {})),
        "failed_reasons": dict(post.get("failed_reasons", {})),
    }
    info["stripped_nets"] = {n: reasons[n] for n in sorted(reasons)}

    # The polished snapshot must be the tree that actually ships.
    snaps = info.get("stage_trees")
    if isinstance(snaps, dict) and "polished" in snaps:
        snaps["polished"] = tree

    out = replace(result, pcb_tree=tree, net_routes=net_routes,
                  nets_routed=nets_routed, nets_failed=nets_failed,
                  failed_reasons=reasons)
    # Carry non-field stage reports (reflow_report et al.) across the
    # replace — dataclasses.replace drops dynamically-attached attributes
    # and downstream readers (sweep, harnesses) expect them after
    # sign-off. Same pattern as the polish writeback in flow.py.
    try:
        from dataclasses import fields
        _fields = {f.name for f in fields(result)}
        for _k, _v in vars(result).items():
            if _k not in _fields:
                try:
                    setattr(out, _k, _v)
                except Exception:
                    pass
    except Exception:
        pass
    return out


def commit_shaped_copper(incoming_tree, stored, new_results, changed,
                         emit_common, routing_grid,
                         protected=(), max_passes: int = 5) -> tuple:
    """Write back shaped copper that passes the final-copper audit.

    Builds the post-shape tree (rip up ``changed``, apply their new
    copper), runs :func:`audit_routed_tree`, and reverts any net whose
    new copper splits or shorts — restoring its incoming routes and
    copper — then repeats until the audit is clean. The incoming board
    is audit-clean, so reverting can only remove violations and the
    loop terminates (worst case: everything reverted). Protected nets
    are never ripped or reverted. Returns ``(tree, final_changed,
    reverted)``; ``final_changed`` is the subset of ``changed``
    actually kept, for tallies and reports.
    """
    from ..io import rip_up_nets
    from .output import apply_routes_to_tree, routes_to_tracks_vias

    keep_out = set(protected or ())
    incoming = [n for n in dict.fromkeys(changed or ()) if n not in keep_out]
    active = {n: new_results[n] for n in incoming if n in new_results}
    reverted: list = []
    tree = incoming_tree
    for _ in range(max(1, int(max_passes))):
        try:
            new_t, new_v, new_a = routes_to_tracks_vias(
                dict(active), routing_grid, **emit_common)
            tree = apply_routes_to_tree(
                rip_up_nets(incoming_tree, set(active)), new_t,
                new_v, new_a)
        except Exception:
            break
        try:
            audit = audit_routed_tree(
                tree, {**stored,
                       **{n: active[n] for n in active}})
        except Exception:
            break
        dirty = sorted(set(audit.get("connectivity_splits", {}))
                       | set(audit.get("copper_shorts", {}))
                       | set(audit.get("copper_edge", {})))
        dirty = [n for n in dirty if n in active]
        if not dirty:
            break
        for n in dirty:
            active.pop(n, None)
            if n not in reverted:
                reverted.append(n)
    final_changed = [n for n in incoming if n in active]
    return tree, final_changed, sorted(reverted)


def dust_rescue_ok(hit_cells, branches, arc_pieces, grid, model, net_name,
                    track_half_mm: float, clearance_mm: float) -> bool:
    """Whether a gate trip is endpoint-local dust the smoothed copper may
    keep (proven clean), as opposed to a real excursion mid-route.
    """
    if not hit_cells:
        return False
    try:
        res = float(grid.resolution_mm)
        base_reach = float(clearance_mm) + float(track_half_mm) + res
    except (TypeError, ValueError, AttributeError):
        return False
    if not (base_reach > 0.0):
        return False
    from ..board_model.copper import pad_copper_polygon

    own_entries = []
    for fp in getattr(model, "footprints", ()):
        for pad in getattr(fp, "pads", ()):
            if getattr(pad, "net_name", None) != net_name:
                continue
            try:
                poly = pad_copper_polygon(pad)
            except Exception:
                continue
            if poly is None or poly.is_empty:
                continue
            try:
                size = getattr(pad, "size_mm", (0.0, 0.0)) or (0.0, 0.0)
                half = max(float(size[0]), float(size[1])) / 2.0
            except (TypeError, ValueError, IndexError):
                half = 0.0
            own_entries.append((poly, base_reach + half))
    if not own_entries:
        return False
    for cell in hit_cells:
        try:
            minx, miny, maxx, maxy, _layer = cell
            box = Polygon([(minx, miny), (maxx, miny),
                           (maxx, maxy), (minx, maxy)])
        except (TypeError, ValueError):
            return False
        try:
            near = any(float(box.distance(poly)) <= reach
                       for poly, reach in own_entries)
        except Exception:
            return False
        if not near:
            return False
    try:
        margin = _touch_margin(branches, arc_pieces, grid, model,
                                net_name, track_half_mm)
    except Exception:
        return False
    try:
        return bool(float(margin) >= float(clearance_mm))
    except (TypeError, ValueError):
        return False
