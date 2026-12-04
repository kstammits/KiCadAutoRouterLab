"""Final finishing trim, applied as the tail of the polish writeback.

Not a stage: never called directly — :func:`flow.apply_polished` runs
:func:`groom_routes` over its winners and commits through the same
final-copper audit. Three mechanisms:

1. **chord shortcut** — a middle vertex whose chord is strictly
   shorter can go when any trigger holds: sub-cell nub (collinear
   dust), near-180-degree doubleback, pad-adjacent entry jog, or a
   deflection over 90 degrees that saves real wire (gratuitous bows).
   The strict ``> 90`` keeps intentional 45/90-degree routing alone;
   the gate (:func:`verify._touch_margin` floor plus the pad-contact
   keep-guard) arbitrates every chord.
2. **segment deletion** — drop any emitted chord whose removal changes
   nothing, vetted per trial by (a) pad-contact preservation, (b) a
   union-find connectivity check per board region (no new splits),
   (c) track-graph continuity independent of pad copper (a trunk cut
   inside a pad still ships an air gap), and (d) emission-exact
   adoption (fewer tracks, or less exposed wire with total wire never
   up). This subsumes buried stubs, pad re-entries, dead ends, T-spurs
   and loop arcs: they are all special cases of "copper whose removal
   disconnects nothing". Self-crossings are split into explicit shared
   joints first so loop arcs become droppable chords; margin needs no
   check (deleting copper can only raise the minimum clearance, never
   lower it).
3. **tee spoke** — the one additive repair: an own pad the trunk only
   grazes (overlap below two track widths — a corner clip that reads
   as a near-miss) grows a short spoke from the nearest trunk vertex
   into the pad interior, turning the graze into an unmistakable tee
   joint. Vetted per spoke by interior endpoint, short reach, no
   overlap with existing copper, margin floor, and strictly improved
   engagement; adoption caps total added wire per net.

Safety is layered: per-drop vetting, a net-level pad-contact invariant,
emission-exact adoption, and the final-copper audit backstop
(:func:`verify.commit_shaped_copper`), which reverts any net whose new
copper splits or shorts. Worst case a net keeps its incoming copper.

Scope guards: layer-transition vertices are never deleted (via/barrel
logic in ``output`` needs them); branches with fitted arc pieces are
never touched (chord surgery cannot move arc anchors); vertices at
own-via barrels are locked; shared joints are never dropped (but may
anchor a spoke — that is what they are for).
"""

from __future__ import annotations

import math
from typing import Collection, Dict, List, Optional, Tuple

from shapely.geometry import LineString

from .params import RoutingParams, resolve_clearance, resolve_track_width
from .verify import _touch_margin, emitted_crossings, pad_region_groups


# Deflection (direction change) above which a jog is a doubleback, not
# a corner. Octilinear routing corners deflect at most 135 degrees.
_HAIRPIN_DEFLECTION_RAD = math.radians(150.0)
# Vertex closer than this to its neighbors' chord is a nub, not a corner.
_NUB_EPS_MM = 0.15
# A bend over 90 degrees that a clean chord shortens by more than this
# is a gratuitous bow, not routing geometry: nothing that sharp which
# saves real wire while staying gate-clean was dodging anything (the
# gate would have vetoed the chord). Absolute, not relative — a fixed
# copper budget per jog, independent of net length.
_HAIRPIN_WIRE_MM = 0.5
# Margin floor buffer above the DRC clearance rule. The hairpin chord
# gate accepts settling down to (rule + this), never through it: a
# chord that stays comfortably clean is taken even when the incoming
# bow wasted more clearance (C1TubeIn: 1.06 -> 0.92 against a 0.21
# rule). Branches already tighter than the floor keep no-regression
# (the chord must not make a tight spot tighter). One grid cell at
# 0.1mm resolution — sub-cell slop cannot erode it.
_MARGIN_FLOOR_EXTRA_MM = 0.1
# Tee-spoke repair bounds. A spoke fires only for a grazed pad
# (engagement below two track widths), from a vertex outside the pad
# but within reach, landing strictly inside, shorter than the cap,
# and clean to the margin floor. Per-net added wire is capped so a
# pathological net cannot bloat.
_TEE_SOLID_MULT = 2.0
_TEE_REACH_MM = 0.5
_TEE_MAX_MM = 1.0
_TEE_OVERLAP_FRAC = 0.5
_TEE_WIRE_CAP_MM = 5.0


def _own_pad_entries(model, net_name: str, grid):
    """Yield ``(layer_idx, footprint, pad)`` for own-terminal pads.

    Single source of truth for pad iteration: through-hole pads span
    every layer, SMD pads only theirs (same convention as the emit
    gate). All own-pad geometry builders below share this so their
    per-layer lists stay aligned.
    """
    layers = list(getattr(grid, "layers", ()) or ())
    layer_to_idx = dict(getattr(grid, "layer_to_idx", None)
                        or {name: i for i, name in enumerate(layers)})
    for fp in getattr(model, "footprints", ()):
        fp_layer = getattr(fp, "layer", "")
        for pad in getattr(fp, "pads", ()):
            if getattr(pad, "net_name", None) != net_name:
                continue
            if getattr(pad, "is_through_hole", False):
                for i in range(len(layers)):
                    yield i, fp, pad
            elif fp_layer in layer_to_idx:
                yield layer_to_idx[fp_layer], fp, pad


def _own_pad_polys(model, net_name: str, grid) -> Dict[int, list]:
    """Own-terminal pad copper per grid layer (same convention as the
    emit gate: through-hole pads span every layer, SMD pads only theirs).
    """
    from ..placement.contact import pad_copper_polygon

    layers = list(getattr(grid, "layers", ()) or ())
    per_layer: Dict[int, list] = {i: [] for i in range(len(layers))}
    for i, _fp, pad in _own_pad_entries(model, net_name, grid):
        try:
            poly = pad_copper_polygon(pad)
        except Exception:
            continue
        if poly is None or poly.is_empty:
            continue
        per_layer[i].append(poly)
    return per_layer


def _own_pad_keys(model, net_name: str, grid) -> Dict[tuple, tuple]:
    """Map ``(layer_idx, pad_index)`` to ``(ref, number)``.

    Built over the same iteration as :func:`_own_pad_polys` (pads
    whose geometry fails are skipped by both, so indices stay
    aligned). Used to map touched pads back to terminals for the
    per-region connectivity check.
    """
    from ..placement.contact import pad_copper_polygon

    keys: Dict[tuple, tuple] = {}
    counts: Dict[int, int] = {}
    for i, fp, pad in _own_pad_entries(model, net_name, grid):
        try:
            poly = pad_copper_polygon(pad)
        except Exception:
            continue
        if poly is None or poly.is_empty:
            continue
        idx = counts.get(i, 0)
        counts[i] = idx + 1
        try:
            keys[(i, idx)] = (str(getattr(fp, "ref", "")),
                              str(getattr(pad, "number", "")))
        except Exception:
            continue
    return keys


def _own_via_discs(model, net_name: str, grid) -> List[tuple]:
    """Own-via barrels as ``(x, y, radius, frozenset(layer_idx))``."""
    layers = list(getattr(grid, "layers", ()) or ())
    layer_to_idx = dict(getattr(grid, "layer_to_idx", None)
                        or {name: i for i, name in enumerate(layers)})
    discs = []
    for via in getattr(model, "vias", ()):
        if getattr(via, "net_name", None) != net_name:
            continue
        try:
            pos = via.position
            x, y = float(pos.x_mm), float(pos.y_mm)
            rad = float(via.size_mm) / 2.0
        except (TypeError, ValueError, AttributeError):
            continue
        names = getattr(via, "layers", ())
        if names:
            idxs = frozenset(layer_to_idx[n] for n in names
                             if n in layer_to_idx)
        else:
            idxs = frozenset(range(len(layers)))
        discs.append((x, y, rad, idxs))
    return discs


def _cells_to_mm(branch, grid) -> List[tuple]:
    ox, oy = grid.origin_mm
    res = grid.resolution_mm
    return [(ox + (c + 0.5) * res, oy + (r + 0.5) * res, l)
            for c, r, l in branch]


def _mm_to_cell(x: float, y: float, lay, grid) -> tuple:
    ox, oy = grid.origin_mm
    res = grid.resolution_mm
    c = int(math.floor((float(x) - ox) / res - 0.5 + 0.5 + 1e-9))
    r = int(math.floor((float(y) - oy) / res - 0.5 + 0.5 + 1e-9))
    return (c, r, lay)


def _mm_to_cells(mm_pts, grid) -> List[tuple]:
    out: List[tuple] = []
    for x, y, l in mm_pts:
        try:
            cell = _mm_to_cell(x, y, l, grid)
        except (TypeError, ValueError):
            continue
        if out and out[-1] == cell:
            continue
        out.append(cell)
    return out


def _seg_len_mm(a: tuple, b: tuple) -> float:
    try:
        return math.hypot(float(b[0]) - float(a[0]),
                          float(b[1]) - float(a[1]))
    except (TypeError, ValueError):
        return 0.0


def _branch_wire_mm(mm_pts) -> float:
    return sum(_seg_len_mm(mm_pts[i], mm_pts[i + 1])
               for i in range(len(mm_pts) - 1))


def _deflection(a: tuple, b: tuple, c: tuple) -> float:
    """Direction change at ``b`` in radians (0 = straight, pi = U-turn)."""
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    n1 = math.hypot(*v1)
    n2 = math.hypot(*v2)
    if n1 <= 1e-12 or n2 <= 1e-12:
        return 0.0
    cosang = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1])
                           / (n1 * n2)))
    return math.acos(cosang)


def _dist_point_to_chord(p: tuple, a: tuple, b: tuple) -> float:
    abx, aby = b[0] - a[0], b[1] - a[1]
    n = math.hypot(abx, aby)
    if n <= 1e-12:
        return _seg_len_mm(p, a)
    return abs(abx * (a[1] - p[1]) + aby * (p[0] - a[0])) / n


class _BranchGroomer:
    """Single-branch surgery state (mm-space, one layer run at a time)."""

    def __init__(self, mm_pts, own_pads, via_discs, track_half_mm, res_mm,
                   keep=frozenset()):
        self.pts = list(mm_pts)
        self.own_pads = own_pads
        self.via_discs = via_discs
        self.track_half = track_half_mm
        self.res = res_mm
        # Contacts that must survive: every drop is vetted against this
        # set (the run's original own-pad touches), so a trim can never
        # abandon a terminal pad mid-pass.
        self.keep = frozenset(keep)
        # Locked vertices survive every rule: layer transitions (via /
        # barrel logic needs them) and own-via anchors.
        self.locked = [False] * len(self.pts)
        for i in range(len(self.pts) - 1):
            if self.pts[i][2] != self.pts[i + 1][2]:
                self.locked[i] = True
                self.locked[i + 1] = True
        for i, (x, y, lay) in enumerate(self.pts):
            for vx, vy, rad, idxs in via_discs:
                if lay in idxs and math.hypot(x - vx, y - vy) <= rad + 1e-9:
                    self.locked[i] = True

    def _pop_guarded(self, polys, idx) -> bool:
        """Delete the single vertex ``idx`` (same vetoes)."""
        if not 0 <= idx < len(self.pts):
            return False
        if self.locked[idx]:
            return False
        saved_pts, saved_locked = list(self.pts), list(self.locked)
        del self.pts[idx]
        del self.locked[idx]
        if self.keep - _touched_mm(self.pts, polys):
            self.pts, self.locked = saved_pts, saved_locked
            return False
        return True

    def shortcut_hairpins(self, polys) -> bool:
        """Chord jogs the gates prove gratuitous.

        A middle vertex drops when chording across it shortens the run
        and any one trigger holds. Each trigger covers what the others
        cannot, so this list is complete by construction, not accretion:

        * ``nub`` — sub-cell vertex on a straight run (zero wire saved
          either way; the emitter would merge it, but the vertex pollutes
          downstream passes, so drop it here);
        * ``sharp`` — near-180-degree doubleback, however short
          (a 0.1mm hairpin still reads as a spike);
        * ``near_pad`` — pad-adjacent entry jog (search/fitter pad
          entries overshoot by design; the chord re-anchors the entry);
        * ``wire`` — deflection over 90 degrees saving real wire
          (gratuitous bows: nothing this bent that saves >0.5mm while
          staying gate-clean was dodging anything — the gate would
          have vetoed the chord).

        The strict ``> 90`` keeps intentional 45/90-degree routing
        geometry alone, and every drop still passes the keep-guard plus
        the branch margin and net adoption gates.
        """
        if len(self.pts) < 3:
            return False
        from shapely.geometry import Point
        changed = False
        i = 0
        while i < len(self.pts) - 2:
            a, b, c = self.pts[i], self.pts[i + 1], self.pts[i + 2]
            try:
                near_pad = False
                bp = Point(float(b[0]), float(b[1]))
                for poly in polys:
                    if float(poly.distance(bp)) <= self.track_half + self.res:
                        near_pad = True
                        break
                deflection = _deflection(a, b, c)
                sharp = deflection >= _HAIRPIN_DEFLECTION_RAD
                nub = _dist_point_to_chord(b, a, c) <= _NUB_EPS_MM
            except Exception:
                i += 1
                continue
            if sharp or nub or near_pad or deflection > math.pi / 2.0:
                before = _branch_wire_mm(self.pts)
                trial = self.pts[:i + 1] + self.pts[i + 2:]
                after = _branch_wire_mm(trial)
                # The wire trigger needs a meaningful saving (a bow,
                # not a chamfer); the others already imply one.
                if after < before - 1e-9 and (
                        sharp or nub or near_pad
                        or before - after > _HAIRPIN_WIRE_MM):
                    if self._pop_guarded(polys, i + 1):
                        changed = True
                        continue
                    i += 1
                    continue
            i += 1
        return changed


def _exposed_wire_mm(mm_pts, own_pads) -> float:
    """Copper length outside own-pad polygons (the visible mess)."""
    total = 0.0
    for i in range(len(mm_pts) - 1):
        a, b = mm_pts[i], mm_pts[i + 1]
        if a[2] != b[2]:
            continue
        polys = own_pads.get(a[2], ())
        if not polys:
            total += _seg_len_mm(a, b)
            continue
        try:
            line = LineString([(float(a[0]), float(a[1])),
                               (float(b[0]), float(b[1]))])
            from shapely.ops import unary_union
            exposed = line.difference(unary_union(list(polys)))
            total += float(exposed.length) if not exposed.is_empty else 0.0
        except Exception:
            total += _seg_len_mm(a, b)
    return total


def _touched_mm(mm_pts, polys) -> set:
    """Indices of ``polys`` this single-layer polyline touches.

    A vertex inside a polygon or a segment crossing one is an
    electrical join (copper overlap).
    """
    from shapely.geometry import LineString, Point
    touched: set = set()
    for p in mm_pts:
        try:
            shp = Point(float(p[0]), float(p[1]))
        except (TypeError, ValueError):
            continue
        for idx, poly in enumerate(polys or ()):
            try:
                if poly.contains(shp) or poly.distance(shp) <= 1e-9:
                    touched.add(idx)
            except Exception:
                continue
    for i in range(len(mm_pts) - 1):
        a, b = mm_pts[i], mm_pts[i + 1]
        try:
            seg = LineString([(float(a[0]), float(a[1])),
                              (float(b[0]), float(b[1]))])
        except (TypeError, ValueError):
            continue
        for idx, poly in enumerate(polys or ()):
            try:
                if seg.intersects(poly):
                    touched.add(idx)
            except Exception:
                continue
    return touched


def _merge_branch_joints(branches, fitted):
    """Merge branches that meet at shared endpoint cells.

    Two branches ending at the same cell form one through-path the
    per-branch passes cannot see (the C1InCV doubleback: search emits
    one spoke per MST edge, and the joint overshoot reads as a hairpin
    only across the joint). Merging is emission-identical — the same
    chords concatenated — so it only enables the trims, never ships
    copper by itself.

    Only chord-only branches participate (``fitted`` entries must be
    empty); star joints (3+ ends on one cell) are left alone, as are
    endpoint-to-interior touches (a later pass may cover those).
    Returns ``(branches, fitted)``.
    """
    branches = [list(b) for b in branches]
    if fitted is not None and len(fitted) == len(branches):
        fitted = list(fitted)
    else:
        fitted = None

    def chord_only(bi) -> bool:
        return fitted is None or not fitted[bi]

    for _round in range(10):
        ends: Dict[tuple, list] = {}
        for bi, b in enumerate(branches):
            if len(b) < 1 or not chord_only(bi):
                continue
            for end in (0, len(b) - 1):
                ends.setdefault(tuple(b[end]), []).append((bi, end))
        merged = False
        for cell, owners in ends.items():
            if len(owners) != 2:
                continue
            (bi, ei), (bj, ej) = owners
            if bi == bj:
                continue
            if not chord_only(bi) or not chord_only(bj):
                continue
            a, b = branches[bi], branches[bj]
            # Orient both away from the joint, then concatenate.
            aa = a if ei == len(a) - 1 else a[::-1]
            bb = b if ej == 0 else b[::-1]
            if tuple(aa[-1]) != cell or tuple(bb[0]) != cell:
                continue
            branches[bi] = aa + bb[1:]
            if fitted is not None:
                fitted[bi] = ()
            del branches[bj]
            if fitted is not None:
                # Same assign-then-delete order as branches, so
                # alignment holds (both entries were empty).
                del fitted[bj]
            merged = True
            break
        if not merged:
            break
    return branches, fitted


def _split_at_crossings(branches, fitted, grid, *, overlap_cells: float = 0.0):
    """Insert shared vertices where emitted copper self-crosses.

    Finds interior-interior crossings, endpoint-interior touches, and
    collinear/near-parallel overlaps via
    :func:`verify.emitted_crossings` and splits the involved branches
    at the quantized crossing cell, so the joint becomes an explicit
    vertex both sides share. ``overlap_cells`` (track width in grid
    cells) also catches near-parallel copper whose centerlines never
    meet; points off a segment are never inserted there, so those
    pairs only gain joint visibility on the overlapping side.
    Branches with fitted pieces are never touched (arc anchors cannot
    move); crossings involving them are skipped. Returns
    ``(new_branches, inserted_cells)``.
    """
    from .verify import emitted_crossings

    branches = [list(b) for b in (branches or ())]
    if fitted is not None and len(fitted) == len(branches):
        fitted = list(fitted)
    else:
        fitted = None
    try:
        found = emitted_crossings(branches, fitted,
                                  overlap_cells=overlap_cells)
    except Exception:
        return branches, set()
    # Skip anything touching fitted copper (arcs cannot be re-anchored).
    alive = []
    for (px, py, _lay, (bi, i), (bj, j), _kind) in found:
        try:
            fa = (fitted is not None and bool(fitted[bi])
                  if bi < len(fitted or ()) else False)
            fb = (fitted is not None and bool(fitted[bj])
                  if bj < len(fitted or ()) else False)
        except Exception:
            continue
        if fa or fb:
            continue
        alive.append((px, py, _lay, bi, i, bj, j))
    if not alive:
        return branches, set()
    try:
        res = float(getattr(grid, "resolution_mm", 0.1) or 0.1)
    except (TypeError, ValueError, AttributeError):
        res = 0.1
    if not res > 0:
        return branches, set()
    inserted: set = set()
    # Group insertions per branch, highest segment index first so
    # splicing one never shifts a pending index. A reported point
    # off its segment (near-parallel projection onto the other side)
    # is never inserted there — splitting air would add a jog.
    def _on_seg(bidx, sidx, px, py):
        try:
            br = branches[bidx]
            a, c = br[sidx], br[sidx + 1]
            ax, ay = float(a[0]), float(a[1])
            cx_, cy_ = float(c[0]), float(c[1])
        except (TypeError, ValueError, IndexError):
            return False
        try:
            dx, dy = cx_ - ax, cy_ - ay
            L2 = dx * dx + dy * dy
            if L2 <= 0:
                return False
            t = ((float(px) - ax) * dx + (float(py) - ay) * dy) / L2
            t = max(0.0, min(1.0, t))
            dist = math.hypot(ax + t * dx - float(px),
                              ay + t * dy - float(py))
        except (TypeError, ValueError):
            return False
        return dist <= 0.51

    per_branch: Dict[int, list] = {}
    for (px, py, lay, bi, i, bj, j) in alive:
        try:
            cx = int(math.floor(float(px) + 0.5))
            cy = int(math.floor(float(py) + 0.5))
        except (TypeError, ValueError):
            continue
        cell = (cx, cy, lay)
        for bidx, sidx in ((bi, i), (bj, j)):
            if not _on_seg(bidx, sidx, px, py):
                continue
            try:
                br = branches[bidx]
            except IndexError:
                continue
            if cell in (tuple(v) for v in br):
                continue
            if not 0 <= sidx < len(br) - 1:
                continue
            try:
                if tuple(br[sidx][2:3]) != (lay,) or True:
                    pass
            except Exception:
                continue
            per_branch.setdefault(bidx, []).append((sidx, cell))
    for bidx, items in per_branch.items():
        try:
            br = branches[bidx]
        except IndexError:
            continue
        # One splice per segment, highest index first.
        by_seg: Dict[int, list] = {}
        for sidx, cell in items:
            by_seg.setdefault(sidx, []).append(cell)
        for sidx in sorted(by_seg, reverse=True):
            if not 0 <= sidx < len(br) - 1:
                continue
            # De-dupe cells already present anywhere in the branch.
            existing = {tuple(v) for v in br}
            fresh = [c for c in by_seg[sidx] if c not in existing]
            if not fresh:
                continue
            # Order multiple hits along the segment direction.
            try:
                ax, ay = float(br[sidx][0]), float(br[sidx][1])
            except (TypeError, ValueError, IndexError):
                continue
            fresh.sort(key=lambda c: (float(c[0]) - ax) ** 2
                       + (float(c[1]) - ay) ** 2)
            for off, cell in enumerate(fresh):
                br.insert(sidx + 1 + off, cell)
                inserted.add(cell)
    return branches, inserted


class _DSU(dict):
    """Union-find keyed by node; missing nodes self-parent on touch."""

    def find(self, a):
        parent = self
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent.get(parent[a], parent[a])
            a = parent[a]
        return a

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self[ra] = rb


def _track_components(branches) -> int:
    """Track-only connectivity: consecutive vertices join (transitions
    join layers, exactly like the island builder minus pads).

    Pads are terminals, not bridges: a trunk severed inside a pad
    polygon still reads as one island to :func:`_copper_islands`
    (both stubs touch the same pad), yet ships as two track ends
    with an air gap. Counting components without pad joins keeps
    track-track continuity independent of pad copper — a trial that
    raises the count cut a trunk, however DRC-clean the pad bridge.
    """
    dsu: _DSU = _DSU()

    def node(cell):
        try:
            return ("v", round(float(cell[0]), 6),
                    round(float(cell[1]), 6), int(cell[2]))
        except (TypeError, ValueError, IndexError):
            return None

    for b in branches or ():
        cells = [tuple(v) for v in (b or ())]
        for v in cells:
            n = node(v)
            if n is not None:
                dsu.find(n)
        for p, q in zip(cells, cells[1:]):
            np, nq = node(p), node(q)
            if np is None or nq is None:
                continue
            dsu.union(np, nq)
    try:
        return len({dsu.find(k) for k in dsu})
    except Exception:
        return 0


def _copper_islands(branches, fitted, own_pads, pad_keys, grid,
                    model, net_name):
    """Connectivity + pad-touch over emitted copper.

    Builds one union-find over branch vertices (consecutive vertices
    join, so transitions join layers), joining anything the copper
    touches of the net's own pads. Pad nodes are keyed by terminal
    identity, so a through-hole barrel correctly bridges its layers.
    Returns ``(dsu, touched)`` where ``touched`` is the set of terminal
    ``(ref, number)`` the copper joins (plus ``(lay, idx)`` fallbacks
    for unmappable pads). Group-split arbitration lives in
    :func:`_split_groups`, which compares against a baseline so
    pre-existing splits do not freeze grooming.
    Arced branches participate as fixed edges (their vertices still
    join); only chord surgery is ever proposed.
    """
    from shapely.geometry import LineString

    try:
        ox, oy = grid.origin_mm
        res = grid.resolution_mm
    except AttributeError:
        return False, set()
    if not res or res <= 0:
        return False, set()
    dsu: _DSU = _DSU()

    def node(cell):
        try:
            return ("v", round(float(cell[0]), 6),
                    round(float(cell[1]), 6), int(cell[2]))
        except (TypeError, ValueError, IndexError):
            return None

    def pad_id(lay, idx):
        try:
            key = (pad_keys or {}).get((int(lay), int(idx)))
        except (TypeError, ValueError):
            key = None
        if key is not None:
            try:
                return ("p", str(key[0]), str(key[1]))
            except (TypeError, ValueError, IndexError):
                pass
        return ("p", int(lay), int(idx))

    for b in branches or ():
        cells = [tuple(v) for v in (b or ())]
        for v in cells:
            n = node(v)
            if n is not None:
                dsu.find(n)
        for p, q in zip(cells, cells[1:]):
            np, nq = node(p), node(q)
            if np is None or nq is None:
                continue
            dsu.union(np, nq)
    # Pad joins: any emitted chord touching own copper joins it.
    touched: set = set()
    for b in branches or ():
        cells = [tuple(v) for v in (b or ())]
        mm = []
        for v in cells:
            try:
                mm.append((ox + (float(v[0]) + 0.5) * res,
                           oy + (float(v[1]) + 0.5) * res, int(v[2])))
            except (TypeError, ValueError, IndexError):
                continue
        for k in range(len(mm) - 1):
            a, c = mm[k], mm[k + 1]
            if a[2] != c[2]:
                continue
            try:
                seg = LineString([(a[0], a[1]), (c[0], c[1])])
            except Exception:
                continue
            for idx, poly in enumerate(own_pads.get(a[2], ()) or ()):
                try:
                    hit = seg.intersects(poly)
                except Exception:
                    continue
                if not hit:
                    continue
                pid = pad_id(a[2], idx)
                touched.add(pid)
                na = node(cells[k]) if k < len(cells) else None
                nb = node(cells[k + 1]) if k + 1 < len(cells) else None
                if na is not None:
                    dsu.union(na, pid)
                if nb is not None:
                    dsu.union(nb, pid)
    # Region groups are checked by the caller against a baseline (see
    # _split_groups): a group already split upstream stays exempt, so
    # grooming a net the audit would already fail does not freeze on a
    # pre-existing condition. The audit backstop still catches real
    # splits at writeback.
    return dsu, touched


def _split_groups(dsu, touched, pad_keys, grid, model, net_name):
    """Region groups whose touched pads span several DSU components.

    Groups with untouched members are skipped (cannot judge them, and
    the pad-contact invariant covers abandonment separately).
    """
    from .verify import pad_region_groups
    try:
        groups = pad_region_groups(model, net_name) or {}
    except Exception:
        return set()
    bad = set()
    for region, pads in (groups or {}).items():
        try:
            members = [p for p in (pads or []) if len(p) >= 2]
        except Exception:
            continue
        if len(members) < 2:
            continue
        roots = set()
        skip = False
        for ref, number in members:
            try:
                pid = ("p", str(ref), str(number))
            except (TypeError, ValueError):
                continue
            if pid not in touched:
                skip = True
                break
            try:
                roots.add(dsu.find(pid))
            except Exception:
                skip = True
                break
        if not skip and len(roots) > 1:
            try:
                bad.add(region)
            except Exception:
                pass
    return bad


def _ns_wrap(branches, fitted):
    from types import SimpleNamespace as _NS
    return _NS(branches=tuple(tuple(b) for b in branches),
               arc_pieces=tuple(fitted),
               path=[(0, 0, 0)], success=True)


def _drop_redundant_segments(pairs, own_pads, pad_keys, grid, model,
                             net_name, widths, *,
                             overlap_cells: float = 0.0):
    """Delete emitted segments whose removal changes nothing.

    Greedy fixpoint over chord-only branches: each trial drops one
    emitted chord (splitting its branch into fragments; empty and
    lone-transition fragments go away with it) and adopts the result
    only when every own-terminal pad stays touched, no new region
    split appears, and emission counts strictly improve (fewer tracks,
    or less exposed copper with total wire never up).

    Margin needs no check: deleting copper can only raise the minimum
    clearance, never lower it. Nets touching no own-terminal pads are
    left alone (abandonment is unjudgeable without anchor pads, and
    every endpoint is a terminal or a joint by construction). Returns
    ``(new_pairs, changed, veto)`` where ``veto`` is ``None`` or
    ``'pad-abandoned'`` when trials were declined solely for abandoning
    a pad.
    """
    from .verify import emitted_crossings

    def metrics(brs, ftd):
        cand = _ns_wrap(brs, ftd)
        tracks = _emitted_track_count(cand, grid, widths)
        exposed = sum(_exposed_wire_mm(_cells_to_mm(b, grid), own_pads)
                      for b in brs)
        wire = sum(_branch_wire_mm(_cells_to_mm(b, grid)) for b in brs)
        return tracks, exposed, wire

    cur = [(list(b), p) for b, p in (pairs or ())]
    try:
        dsu0, touched0 = _copper_islands(
            [b for b, _ in cur], [p for _, p in cur],
            own_pads, pad_keys, grid, model, net_name)
        split0 = _split_groups(dsu0, touched0, pad_keys,
                               grid, model, net_name)
    except Exception:
        return pairs, False, None
    try:
        comp0 = _track_components([b for b, _ in cur])
    except Exception:
        comp0 = 0
    if not touched0:
        # No anchor pads touched: abandonment is unjudgeable, and the
        # hairpin pass above already had its chance. Never delete
        # unanchored copper on speculation.
        return pairs, False, None
    changed_any = False
    veto_note = None

    def _involved_sets(brs, ftd):
        # Crossing/overlap membership only prioritizes deletion trials
        # (longest involved segment first); recomputed only when the
        # branches change, not on every sweep.
        try:
            xings = emitted_crossings(brs, ftd, overlap_cells=overlap_cells)
            inv = set()
            for (_px, _py, _play, (qbi, qi), (qbj, qj), _k) in xings:
                inv.add((qbi, qi))
                inv.add((qbj, qj))
            return inv
        except Exception:
            return set()

    involved = _involved_sets([b for b, _ in cur], [p for _, p in cur])
    for _sweep in range(10):
        cands = []
        for bi, (br, piece) in enumerate(cur):
            if piece:
                continue
            for i in range(len(br) - 1):
                try:
                    a, c = br[i], br[i + 1]
                    if a[2] != c[2]:
                        continue
                    if a[0] == c[0] and a[1] == c[1]:
                        continue
                    ln = _seg_len_mm(
                        (float(a[0]), float(a[1]), 0),
                        (float(c[0]), float(c[1]), 0))
                except (TypeError, ValueError, IndexError):
                    continue
                cands.append((((bi, i) in involved), ln, bi, i))
        cands.sort(key=lambda t: (not t[0], -t[1]))
        try:
            cur_tracks, cur_exposed, cur_wire = metrics(
                [b for b, _ in cur], [p for _, p in cur])
        except Exception:
            return cur, changed_any, None
        accepted = False
        for _inv, _ln, bi, i in cands:
            trial = [(list(b), p) for b, p in cur]
            br, _pc = trial[bi]
            if i + 1 >= len(br):
                continue
            left, right = br[:i + 1], br[i + 1:]
            repl = []
            for frag in (left, right):
                if len(frag) < 2:
                    continue
                if (len(frag) == 2
                        and frag[0][0] == frag[1][0]
                        and frag[0][1] == frag[1][1]
                        and frag[0][2] != frag[1][2]):
                    continue
                repl.append((frag, ()))
            trial[bi:bi + 1] = repl
            tbrs = [b for b, _ in trial]
            tftd = [p for _, p in trial]
            try:
                dsu_t, touched_t = _copper_islands(
                    tbrs, tftd, own_pads, pad_keys,
                    grid, model, net_name)
                if (_split_groups(dsu_t, touched_t, pad_keys,
                                   grid, model, net_name) - split0):
                    continue
                if touched0 - touched_t:
                    veto_note = "pad-abandoned"
                    continue
                # Track-track continuity is independent of pad copper:
                # a trial that severs a trunk inside a pad polygon
                # keeps every pad touched (both stubs touch it) yet
                # ships an air gap. Veto any component increase.
                try:
                    if _track_components(tbrs) > comp0:
                        continue
                except Exception:
                    pass
            except Exception:
                continue
            try:
                new_tracks, new_exposed, new_wire = metrics(tbrs, tftd)
            except Exception:
                continue
            if not ((0 <= new_tracks < cur_tracks)
                    or new_exposed < cur_exposed - 1e-9):
                continue
            if not (new_exposed <= cur_exposed + 1e-9
                    and new_wire <= cur_wire + 1e-9):
                continue
            cur = trial
            changed_any = True
            accepted = True
            involved = _involved_sets([b for b, _ in cur],
                                      [p for _, p in cur])
            break
        if not accepted:
            break
    return cur, changed_any, veto_note


def _tee_spokes(pairs, fitted, own_pads, pad_keys, via_discs, grid,
                model, net_name, floor_mm, track_half_mm):
    """Add short tee spokes into grazed own pads.

    A pad the trunk only corner-clips (overlap below two track widths)
    reads as a near-miss in the gallery although it is legally joined.
    For each such pad, drop a spoke from the nearest outside trunk
    vertex into the pad interior, turning the graze into an
    unmistakable tee joint. Each spoke is vetted alone: strictly
    interior endpoint, within reach and length caps, no overlap with
    existing copper, margin floor, engagement strictly up. Spokes
    attach at existing vertices, so connectivity can only grow; the
    caller rechecks islands and caps total added wire at adoption.
    Returns ``(new_pairs, info)`` with ``info`` empty when nothing
    qualified.
    """
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union

    try:
        res = float(getattr(grid, "resolution_mm", 0.1) or 0.1)
        ox, oy = grid.origin_mm
        ox, oy = float(ox), float(oy)
    except (TypeError, ValueError, AttributeError):
        return list(pairs), {}
    if not res > 0:
        return list(pairs), {}
    try:
        width = float(track_half_mm) * 2.0
    except (TypeError, ValueError):
        return list(pairs), {}
    solid_need = _TEE_SOLID_MULT * width
    layers = list(getattr(grid, "layers", ()) or ())
    if not layers:
        return list(pairs), {}

    branches = [list(b) for b, _ in (pairs or ())]
    fitted_list = list(fitted or [])
    aligned = bool(fitted_list) and len(fitted_list) == len(branches)
    # Fitted branches own arced copper: never anchor a spoke there.
    fitted_cells: set = set()
    if aligned:
        for b, piece in zip(branches, fitted_list):
            if piece:
                fitted_cells.update(tuple(v) for v in b)
    # Transition vertices are structural (barrel logic needs them);
    # via-barrel vertices stay out for the same reason.
    structural: set = set()
    for b in branches:
        cells = [tuple(v) for v in (b or ())]
        for p, q in zip(cells, cells[1:]):
            try:
                if p[2] != q[2]:
                    structural.add(p)
                    structural.add(q)
            except (TypeError, IndexError):
                continue
    try:
        for vx, vy, rad, idxs in via_discs or ():
            for b in branches:
                for v in (b or ()):
                    try:
                        if v[2] not in idxs:
                            continue
                        mx = ox + (float(v[0]) + 0.5) * res
                        my = oy + (float(v[1]) + 0.5) * res
                        if (math.hypot(mx - float(vx), my - float(vy))
                                <= float(rad) + res + 1e-9):
                            structural.add(tuple(v))
                    except (TypeError, ValueError, IndexError):
                        continue
    except Exception:
        pass
    # Emission polylines per layer (mm) for engagement + redundancy.
    mm_runs: Dict[int, list] = {}
    for b in branches:
        try:
            mm = _cells_to_mm([tuple(v) for v in (b or ())], grid)
        except Exception:
            continue
        for a, c in zip(mm, mm[1:]):
            try:
                if a[2] != c[2]:
                    continue
                mm_runs.setdefault(int(a[2]), []).append(
                    LineString([(float(a[0]), float(a[1])),
                                (float(c[0]), float(c[1]))]))
            except (TypeError, ValueError):
                continue
    copper: Dict[int, object] = {}
    copper_buf: Dict[int, object] = {}
    for lay, lines in mm_runs.items():
        try:
            union = unary_union(list(lines))
            copper[lay] = union
            copper_buf[lay] = union.buffer(float(track_half_mm))
        except Exception:
            copper[lay] = None
            copper_buf[lay] = None

    added = []
    for lay, polys in (own_pads or {}).items():
        try:
            lay = int(lay)
        except (TypeError, ValueError):
            continue
        lines = mm_runs.get(lay, ())
        emit = copper.get(lay)
        for poly in polys or ():
            try:
                if poly is None or poly.is_empty:
                    continue
                engaged = sum(
                    float(ln.intersection(poly).length) for ln in lines)
            except Exception:
                continue
            if not engaged < solid_need - 1e-9:
                continue  # solid landing already; nothing to repair
            # Nearest outside trunk vertex on this layer (mm-space:
            # cells quantize, pads are drawn in mm).
            best = None
            for b in branches:
                for v in (b or ()):
                    try:
                        cell = tuple(v)
                        if cell[2] != lay:
                            continue
                        if cell in structural or cell in fitted_cells:
                            continue
                        mx = ox + (float(cell[0]) + 0.5) * res
                        my = oy + (float(cell[1]) + 0.5) * res
                        shp = Point(mx, my)
                    except (TypeError, ValueError, IndexError):
                        continue
                    try:
                        d = float(shp.distance(poly))
                    except Exception:
                        continue
                    if d <= 1e-9 or d > _TEE_REACH_MM + 1e-9:
                        continue  # inside (not a miss) or out of reach
                    if best is None or d < best[0]:
                        best = (d, cell, mx, my)
            if best is None:
                continue
            _, anchor, ax, ay = best
            # Spoke target: nearest pad point pushed strictly inside.
            try:
                apt = Point(ax, ay)
                from shapely.ops import nearest_points
                _pa, pb = nearest_points(apt, poly)
                bx, by = float(pb.x), float(pb.y)
                cx, cy = float(poly.centroid.x), float(poly.centroid.y)
                dx, dy = cx - bx, cy - by
                n = math.hypot(dx, dy)
                if n <= 1e-12:
                    continue
                step = float(track_half_mm) + res
                qx, qy = bx + dx / n * step, by + dy / n * step
                qpt = Point(qx, qy)
                if not bool(poly.contains(qpt)):
                    continue
                qc = _mm_to_cell(qx, qy, lay, grid)
                # Re-verify the quantized endpoint is still inside.
                qmm = _cells_to_mm([qc], grid)
                if not qmm or not bool(poly.contains(
                        Point(float(qmm[0][0]), float(qmm[0][1])))):
                    continue
                if tuple(qc) == tuple(anchor):
                    continue
            except Exception:
                continue
            try:
                spoke = LineString([(ax, ay), (float(qmm[0][0]),
                                               float(qmm[0][1]))])
                if spoke.length > _TEE_MAX_MM + 1e-9:
                    continue
            except Exception:
                continue
            # Must add free copper, not parallel existing runs: measure
            # overlap past the anchor neighborhood against the
            # width-buffered trunk (a sliver fork offset by less than a
            # track width is clutter, not a repair), and veto any
            # transverse touch of a trunk centerline (an un-split X).
            try:
                anchor_pt = Point(ax, ay)
                free = spoke.difference(
                    anchor_pt.buffer(float(track_half_mm)
                                     + res * 0.5 + 1e-9))
                if free.is_empty:
                    continue
                buf = copper_buf.get(lay)
                ov = (float(free.intersection(buf).length)
                      if buf is not None and not buf.is_empty else 0.0)
                if ov > free.length * _TEE_OVERLAP_FRAC + 1e-9:
                    continue
                if not bool(free.disjoint(emit)):
                    continue
            except Exception:
                continue
            # Margin floor on the spoke alone (own net excluded inside
            # the helper, so this is purely foreign clearance).
            try:
                sm = _touch_margin(
                    [[tuple(anchor), tuple(qc)]], [], grid, model,
                    net_name, track_half_mm)
                bar = float(floor_mm) if floor_mm and floor_mm > 0 else 0.0
                if not float(sm) >= bar - 1e-9:
                    continue
            except Exception:
                continue
            added.append((anchor, tuple(qc), float(spoke.length)))
    if not added:
        return list(pairs), {}
    out = [(list(b), p) for b, p in (pairs or ())]
    for anchor, qc, _ln in added:
        out.append(([(tuple(anchor)), tuple(qc)], ()))
    wire = sum(ln for _, _, ln in added)
    return out, {"added": len(added), "wire_mm": wire}


_MERGE_BRIDGE_MM = 0.5
_MERGE_STUB_MM = 1.0


def _co_barrel_hop_merge(pairs, fitted, own_pads, pad_keys, via_discs, grid,
                         model, net_name, floor_mm, track_half_mm):
    """Merge two same-net hops sharing one through-hole barrel.

    The router spends free barrel hops greedily: a branch arriving at a
    pin on the "wrong" layer hops through the barrel and doubles back to
    a joint instead of touching the same-layer stub standing in the same
    barrel (the C1TubeOut knot at J1-1). For each via-less hop — a layer
    transition whose point sits strictly inside one own pad on both hop
    layers, i.e. the barrel genuinely joins them — where another branch
    already owns same-layer copper inside that barrel within reach,
    truncate the branch at the hop and bridge vertex-to-vertex onto the
    existing copper. Only hops whose far-side tail is short and
    single-layer merge away (a load-bearing run never merges, but still
    anchors others); the re-terminated branch keeps every pad touch
    (checked outright against the working set), holds the margin floor
    on the bridge alone, and strictly shortens total wire. Hops landing
    on real vias (own-via discs) are never barrel hops and are skipped,
    as are fitted branches (arc anchors cannot move), hop-transition
    anchor cells, and bridges that duplicate an existing chord.
    Candidates whose tail end is a shared joint go first: a hop doubling
    back onto a joint is the redundant one, while a hop carrying a
    terminal tail is load-bearing. Returns ``(new_pairs, info)`` with
    ``info`` empty when nothing qualified.
    """
    from shapely.geometry import Point

    try:
        res = float(getattr(grid, "resolution_mm", 0.1) or 0.1)
        ox, oy = grid.origin_mm
        ox, oy = float(ox), float(oy)
    except (TypeError, ValueError, AttributeError):
        return list(pairs), {}
    if not res > 0:
        return list(pairs), {}

    branches = [list(b) for b, _ in (pairs or ())]
    fitted_list = list(fitted or [])
    aligned = bool(fitted_list) and len(fitted_list) == len(branches)
    live = [not (aligned and fitted_list[bi]) for bi in range(len(branches))]
    # Transition cells are structural (barrel logic needs them);
    # via-barrel vertices stay out for the same reason.
    structural: set = set()
    for b in branches:
        cells = [tuple(v) for v in (b or ())]
        for p, q in zip(cells, cells[1:]):
            try:
                if p[2] != q[2]:
                    structural.add(p)
                    structural.add(q)
            except (TypeError, IndexError):
                continue
    try:
        for vx, vy, rad, idxs in via_discs or ():
            for b in branches:
                for v in (b or ()):
                    try:
                        if v[2] not in idxs:
                            continue
                        mx = ox + (float(v[0]) + 0.5) * res
                        my = oy + (float(v[1]) + 0.5) * res
                    except (TypeError, ValueError, IndexError):
                        continue
                    try:
                        if (math.hypot(mx - float(vx), my - float(vy))
                                <= float(rad) + res + 1e-9):
                            structural.add(tuple(v))
                    except (TypeError, ValueError):
                        continue
    except Exception:
        pass

    def mm_of(cell):
        return (ox + (float(cell[0]) + 0.5) * res,
                oy + (float(cell[1]) + 0.5) * res)

    try:
        discs = [(float(x), float(y), float(r), set(i))
                 for x, y, r, i in (via_discs or ())]
    except (TypeError, ValueError):
        discs = []
    # Hop inventory: (branch, index, approach cell, pad key, barrel poly).
    hops = []
    for bi, b in enumerate(branches):
        if not live[bi]:
            continue
        cells = [tuple(v) for v in (b or ())]
        for k in range(1, len(cells) - 1):
            a, c = cells[k], cells[k + 1]
            try:
                if a[2] == c[2] or a[0] != c[0] or a[1] != c[1]:
                    continue
                if cells[k - 1][2] != a[2]:
                    continue
                la = int(a[2])
            except (TypeError, IndexError):
                continue
            try:
                ax, ay = mm_of(a)
                apt = Point(ax, ay)
            except (TypeError, ValueError):
                continue
            # Real via, not a barrel hop: skip.
            try:
                if any(math.hypot(ax - x, ay - y) <= r + res + 1e-9
                       for x, y, r, idx in discs
                       if la in idx):
                    continue
            except Exception:
                pass
            # The barrel genuinely joins both hop layers: the hop point
            # sits strictly inside one own pad on each side.
            try:
                ka = kb = poly = None
                for idx, pl in enumerate(own_pads.get(la, ()) or ()):
                    try:
                        if bool(pl.contains(apt)):
                            ka = (pad_keys or {}).get((la, int(idx)))
                            poly = pl
                            break
                    except Exception:
                        continue
                for idx, pl in enumerate(
                        own_pads.get(int(c[2]), ()) or ()):
                    try:
                        if bool(pl.contains(apt)):
                            kb = (pad_keys or {}).get(
                                (int(c[2]), int(idx)))
                            break
                    except Exception:
                        continue
            except Exception:
                ka = kb = poly = None
            if ka is None or kb is None or tuple(ka) != tuple(kb):
                continue
            # No tail gate here: every co-barrel hop joins the group
            # (a long-tailed hop is a fine anchor owner; it just never
            # merges itself). Elimination candidates still need a
            # short single-layer far side — checked per candidate.
            hops.append((bi, k, tuple(a), tuple(ka), poly))
    by_barrel: dict = {}
    for h in hops:
        by_barrel.setdefault(h[3], []).append(h)
    try:
        counts: dict = {}
        for b in branches:
            for cell in (b or ()):
                counts[tuple(cell)] = counts.get(tuple(cell), 0) + 1
        shared_cells = frozenset(
            cell for cell, n in counts.items() if n > 1)
    except Exception:
        shared_cells = frozenset()
    cands = []
    for _key, hs in by_barrel.items():
        if len(hs) < 2:
            continue
        cands.extend(sorted(hs, key=lambda h: (
            0 if tuple(branches[h[0]][-1]) in shared_cells else 1,
            h[0], h[1])))
    merged = 0
    saved = 0.0
    for bi, k, a, _key, poly in cands:
        try:
            cells = [tuple(v) for v in branches[bi]]
        except Exception:
            continue
        if k < 1 or k + 1 >= len(cells):
            continue  # shifted by an earlier merge
        try:
            if tuple(cells[k]) != tuple(a):
                continue
            if cells[k - 1][2] != cells[k][2]:
                continue
            la = int(cells[k][2])
        except (TypeError, IndexError):
            continue
        try:
            ax, ay = mm_of(a)
            apt = Point(ax, ay)
        except (TypeError, ValueError):
            continue
        # Anchor: nearest same-layer vertex of another live branch,
        # strictly inside the same barrel, within bridge reach (never a
        # transition cell, never an already-joined chord).
        best = None
        for bj, b in enumerate(branches):
            if bj == bi or not live[bj]:
                continue
            for v in (b or ()):
                try:
                    cell = tuple(v)
                    if int(cell[2]) != la:
                        continue
                    if cell in structural:
                        continue
                    mx, my = mm_of(cell)
                    shp = Point(mx, my)
                except (TypeError, ValueError, IndexError):
                    continue
                try:
                    if not bool(poly.contains(shp)):
                        continue
                    dist = float(shp.distance(apt))
                except Exception:
                    continue
                if dist <= 1e-9 or dist > _MERGE_BRIDGE_MM + 1e-9:
                    continue
                if best is None or dist < best[0]:
                    best = (dist, cell)
        if best is None:
            continue
        _dist, tgt = best
        # Elimination needs a short single-layer far side (a double-back
        # stub, not a load-bearing run): the anchor owner above may be
        # long-tailed, but only stubs merge away.
        try:
            tail = cells[k + 1:]
            if any(int(t[2]) != int(cells[k + 1][2]) for t in tail):
                continue
            tail_mm = [mm_of(t) for t in tail]
            tlen = sum(_seg_len_mm(tail_mm[i], tail_mm[i + 1])
                       for i in range(len(tail_mm) - 1))
            if not 0.0 <= tlen <= _MERGE_STUB_MM + 1e-9:
                continue
        except (TypeError, ValueError, IndexError):
            continue
        try:
            dup = False
            for b in branches:
                cc = [tuple(v) for v in (b or ())]
                for p, q in zip(cc, cc[1:]):
                    if {p, q} == {tuple(a), tuple(tgt)}:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                continue
        except Exception:
            pass
        try:
            new_bi = [tuple(v) for v in cells[:k + 1]] + [tuple(tgt)]
            old_mm = _cells_to_mm([tuple(v) for v in cells], grid)
            new_mm = _cells_to_mm(new_bi, grid)
            if not (_branch_wire_mm(new_mm)
                    < _branch_wire_mm(old_mm) - 1e-9):
                continue
        except Exception:
            continue
        # No pad touch lost: every touch of the deleted tail must
        # survive elsewhere in the working set.
        try:
            trial = [list(b) for b in branches]
            trial[bi] = new_bi
            _d0, t0 = _copper_islands(
                branches, fitted_list if aligned else [
                    () for _ in branches],
                own_pads, pad_keys, grid, model, net_name)
            _d1, t1 = _copper_islands(
                trial, fitted_list if aligned else [
                    () for _ in trial],
                own_pads, pad_keys, grid, model, net_name)
            if t0 - t1:
                continue
        except Exception:
            continue
        # Margin floor on the bridge alone (own net excluded inside
        # the helper, so this is purely foreign clearance).
        try:
            bm = _touch_margin(
                [[tuple(a), tuple(tgt)]], [], grid, model,
                net_name, track_half_mm)
            bar = float(floor_mm) if floor_mm and floor_mm > 0 else 0.0
            if not float(bm) >= bar - 1e-9:
                continue
        except Exception:
            continue
        branches[bi] = new_bi
        merged += 1
        saved += _branch_wire_mm(old_mm) - _branch_wire_mm(new_mm)
    if not merged:
        return list(pairs), {}
    out = [(list(b), (fitted_list[i] if aligned and i < len(fitted_list)
                      else ()))
           for i, b in enumerate(branches)]
    return out, {"merged": merged, "wire_mm": saved}


def groom_branch(branch, fitted, own_pads, via_discs, grid, model,
                   net_name: str, track_half_mm: float,
                   shared=frozenset(), floor_mm: float = 0.0):
    """Groom one branch; returns new cell vertices, or None to keep.

    ``fitted`` non-empty means arc emission owns this branch: chord
    surgery cannot move arc anchors, so the branch is skipped.
    ``shared`` holds cell tuples occurring in several branches —
    interior occurrences are structural joints and are never dropped
    (endpoints stay trimmable: their pads bridge).
    ``floor_mm`` is the margin floor (DRC rule + buffer, computed by
    :func:`groom_routes`): the chord may settle down to it, never
    through it. Zero or negative keeps legacy no-regression.
    """
    if fitted:
        return None
    mm = _cells_to_mm(branch, grid)
    if len(mm) < 2:
        return None
    res = float(getattr(grid, "resolution_mm", 0.1) or 0.1)
    groomer = _BranchGroomer(mm, own_pads, via_discs, track_half_mm, res)
    for i in range(1, len(mm) - 1):
        try:
            if _mm_to_cell(mm[i][0], mm[i][1], mm[i][2], grid) in shared:
                groomer.locked[i] = True
        except (TypeError, ValueError):
            pass
    layers_here = {p[2] for p in mm}
    for _ in range(10):
        moved = False
        # Partition fresh every pass; process runs in descending index
        # order so splicing one never shifts a pending run's indices.
        all_runs = []
        for lay in sorted(layers_here):
            # Single-layer runs (transitions excluded: trimming never
            # crosses a via/barrel).
            idx = [i for i, p in enumerate(groomer.pts) if p[2] == lay]
            if len(idx) < 2:
                continue
            runs = [[idx[0]]]
            for k in idx[1:]:
                if k == runs[-1][-1] + 1:
                    runs[-1].append(k)
                else:
                    runs.append([k])
            polys = own_pads.get(lay, ())
            for run in runs:
                all_runs.append((run, polys))
        all_runs.sort(key=lambda t: t[0][0], reverse=True)
        for run, polys in all_runs:
            # Indices may have shifted if an earlier (higher) splice
            # changed length — revalidate contiguity cheaply: the run
            # must still be same-layer consecutive.
            if (run[-1] >= len(groomer.pts)
                    or any(groomer.pts[k][2] != groomer.pts[run[0]][2]
                           for k in run)):
                continue
            sub = _BranchGroomer(
                [groomer.pts[k] for k in run], own_pads,
                via_discs, track_half_mm, res,
                keep=_touched_mm([groomer.pts[k] for k in run], polys))
            # Carry lock flags by vertex identity (positions shift as
            # vertices are deleted) for transition endpoints shared
            # between runs.
            pinned = {tuple(groomer.pts[k]) for k in run
                      if groomer.locked[k]}
            for pos, p in enumerate(sub.pts):
                if tuple(p) in pinned:
                    sub.locked[pos] = True
            # Every drop is individually vetted against the run's
            # original contacts (see _pop_guarded), so passes compose
            # safely: a contact-losing drop is undone on the spot.
            # Only the chord pass lives here now: buried stubs,
            # re-entries and dead ends are subsumed by net-level
            # segment deletion (see groom_routes), which sees the
            # whole net and validates connectivity outright.
            for passer in (sub.shortcut_hairpins,):
                try:
                    if passer(polys):
                        moved = True
                except Exception:
                    continue
            # Splice the trimmed run back (locked vertices pin the
            # splice points, so transitions survive verbatim).
            old_run = [groomer.pts[k] for k in run]
            if [tuple(p) for p in sub.pts] != [tuple(p) for p in old_run]:
                new_locks = [tuple(p) in pinned for p in sub.pts]
                # Spliced-out locked pins must survive: re-add any that
                # the passes dropped (should not happen — drops veto on
                # locks — but never lose a transition silently).
                for k in run:
                    if groomer.locked[k] and tuple(groomer.pts[k]) not in {
                            tuple(p) for p in sub.pts}:
                        sub.pts.append(groomer.pts[k])
                        new_locks.append(True)
                groomer.pts[run[0]:run[-1] + 1] = list(sub.pts)
                groomer.locked[run[0]:run[-1] + 1] = new_locks
                moved = True
        if not moved:
            break
    new_mm = groomer.pts
    if len(new_mm) < 2:
        return []
    if [tuple(p) for p in new_mm] == [tuple(p) for p in mm]:
        return None
    # Per-branch gates: total wire never up (the passes only shorten,
    # so this is a self-check), and exact-geometry margin never through
    # the floor (DRC rule + buffer). A chord that stays comfortably
    # clean is taken even when the incoming bow wasted more clearance;
    # a branch already tighter than the floor keeps no-regression so a
    # tight spot never gets tighter. Exposed-wire / shipped-segment
    # adoption is decided per net in groom_routes (emission-exact).
    if _branch_wire_mm(new_mm) > _branch_wire_mm(mm) + 1e-9:
        return None
    try:
        new_cells = _mm_to_cells(new_mm, grid)
        old_margin = _touch_margin([list(branch)], (), grid, model,
                                   net_name, track_half_mm)
        new_margin = _touch_margin([new_cells], (), grid, model,
                                   net_name, track_half_mm)
        if floor_mm and floor_mm > 0:
            bar = min(float(old_margin), float(floor_mm))
        else:
            bar = float(old_margin)
        if not float(new_margin) >= bar - 1e-9:
            return None
    except Exception:
        return None
    if not new_cells or len(new_cells) < 2:
        return []
    return new_cells


def _emitted_track_count(res, grid, widths) -> int:
    """Shipped track segments for one route result (emission-exact:
    chords, collinear merge, and fitted pieces included)."""
    from .output import routes_to_tracks_vias
    try:
        tracks, _vias, _arcs = routes_to_tracks_vias(
            {"_g": res}, grid, net_class_widths=dict(widths or {}))
        return len(tracks)
    except Exception:
        return -1


def groom_routes(
    all_results: dict,
    width_map: dict,
    model,
    routing_grid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets
) -> Tuple[dict, dict]:
    """Trim dead copper and chord gratuitous jogs, per net.

    Mirrors :func:`polish.polish_routes` plumbing (never mutates the
    input dict; per-net ``{status, ...}`` report). ``status`` is
    ``groomed`` / ``kept`` (nothing trimmable or no strict improvement)
    / ``skipped`` (missing result, no path, arced branches, or cancel).
    Pipeline per net: merge shared endpoints, per-branch hairpin
    chords, split at self-crossings, net-level segment deletion with
    union-find connectivity validation, tee-spoke repair, co-barrel
    hop merge, then the net-level pad-contact invariant and
    emission-exact adoption gate. Legality is enforced
    downstream by the audit-backed commit in the polish writeback,
    exactly like other shaping stages.
    """
    report: dict = {"nets": {}, "groomed": 0, "kept": 0, "skipped": 0,
                    "wire_saved_mm": 0.0, "segs_saved": 0}
    new_results = dict(all_results)
    total = len(net_names)
    for done, name in enumerate(net_names):
        if should_cancel is not None:
            try:
                if should_cancel():
                    report["nets"][name] = {"status": "skipped",
                                            "reason": "cancelled"}
                    report["skipped"] += 1
                    continue
            except Exception:
                pass
        res = (all_results or {}).get(name)
        branches = [list(b) for b in (getattr(res, "branches", ()) or ())]
        if res is None or not getattr(res, "success", False) or not branches:
            report["nets"][name] = {"status": "skipped",
                                    "reason": "no-path"}
            report["skipped"] += 1
            continue
        fitted = list(getattr(res, "arc_pieces", ()) or ())
        try:
            half = float(resolve_track_width(model, params, name,
                                             tuple(extra_power_nets or ()))) / 2.0
        except Exception:
            half = 0.125
        try:
            pads = _own_pad_polys(model, name, routing_grid)
            discs = _own_via_discs(model, name, routing_grid)
        except Exception:
            report["nets"][name] = {"status": "skipped",
                                    "reason": "no-pads"}
            report["skipped"] += 1
            continue
        # Joint-first: branches sharing an endpoint cell form one
        # through-path (emission-identical when merged), so the
        # doubleback across the joint becomes visible to the passes.
        try:
            branches, fitted = _merge_branch_joints(branches, fitted)
        except Exception:
            pass
        # Interior vertices shared by several branches are structural
        # joints other copper depends on: surgery must not drop them
        # (endpoints stay trimmable — their pads bridge).
        try:
            counts: Dict[tuple, int] = {}
            for b in branches:
                for cell in b:
                    counts[tuple(cell)] = counts.get(tuple(cell), 0) + 1
            shared = frozenset(
                cell for cell, n in counts.items() if n > 1)
        except Exception:
            shared = frozenset()
        try:
            pad_keys = _own_pad_keys(model, name, routing_grid)
        except Exception:
            pad_keys = {}
        # Margin floor for the hairpin chord gate (DRC rule + one
        # cell buffer): chords may settle to it, never through it.
        # Zero/negative keeps legacy no-regression for this net.
        try:
            floor = float(resolve_clearance(model, params, name))
            floor += _MARGIN_FLOOR_EXTRA_MM
        except Exception:
            floor = 0.0
        changed = False
        # Paired (branch, fitted-piece) lists: dropping or splitting a
        # branch keeps its piece aligned by construction.
        aligned = bool(fitted) and len(fitted) == len(branches)
        pairs: List[tuple] = []
        for bi, branch in enumerate(branches):
            piece = fitted[bi] if aligned and bi < len(fitted) else ()
            try:
                groomed = groom_branch(branch, piece, pads, discs,
                                       routing_grid, model, name, half,
                                       shared=shared, floor_mm=floor)
            except Exception:
                groomed = None
            if groomed is None:
                pairs.append((list(branch), piece))
                continue
            if len(groomed) < 2:
                # Whole branch buried in one pad: pointless spoke (kept
                # only when an arc piece owns the copper).
                if piece:
                    pairs.append((list(branch), piece))
                    continue
                changed = True
                continue
            pairs.append((list(groomed), piece))
            changed = True
        # Split at self-crossings so loop arcs become droppable chords.
        # The inserted vertex is shared by construction, so later
        # passes treat it as a joint, not trimmable dust. Splits that
        # regress the exact-geometry margin are declined outright.
        # overlap_cells carries the track width so near-parallel
        # copper sharing copper is split/prioritized too.
        try:
            try:
                _res = float(getattr(routing_grid, "resolution_mm",
                                     0.1) or 0.1)
            except (TypeError, ValueError, AttributeError):
                _res = 0.1
            _ov_cells = (2.0 * float(half) / _res) if _res > 0 else 0.0
        except (TypeError, ValueError):
            _ov_cells = 0.0
        try:
            _sp_br = [list(b) for b, _ in pairs]
            _sp_ft = [p for _, p in pairs]
            _split, _inserted = _split_at_crossings(
                _sp_br, _sp_ft, routing_grid, overlap_cells=_ov_cells)
            if _inserted:
                _split_pairs = [
                    (list(b), _sp_ft[k] if k < len(_sp_ft) else ())
                    for k, b in enumerate(_split)]
                try:
                    _m_old = _touch_margin(
                        [list(b) for b in branches],
                        [p for p in (fitted or [])],
                        routing_grid, model, net_name, half)
                    _m_new = _touch_margin(
                        [b for b, _ in _split_pairs],
                        [p for _, p in _split_pairs],
                        routing_grid, model, net_name, half)
                    _margin_ok = (float(_m_new)
                                   >= float(_m_old) - 1e-9)
                except Exception:
                    _margin_ok = True
                if _margin_ok:
                    pairs = _split_pairs
                    changed = True
        except Exception:
            pass
        # Net-level segment deletion (subsumes buried runs, re-entries,
        # dead ends, T-spurs and loop arcs): drop emitted chords one by
        # one, validated against pad contact, connectivity and adoption.
        _drop_veto = None
        try:
            _drop_out = _drop_redundant_segments(
                pairs, pads, pad_keys, routing_grid, model,
                name, width_map, overlap_cells=_ov_cells)
            pairs = _drop_out[0]
            if _drop_out[1]:
                changed = True
            if len(_drop_out) > 2:
                _drop_veto = _drop_out[2]
        except Exception:
            pass
        # Tee-spoke repair (the one additive step): grazed own pads
        # grow a short spoke from the nearest trunk vertex into the
        # pad interior. Individually vetted inside (interior endpoint,
        # reach/length caps, no overlap, engagement up);
        # the invariant below rechecks contact/connectivity and
        # adoption caps total added wire.
        _spoke_wire = 0.0
        _spokes = 0
        try:
            _tee_out = _tee_spokes(
                pairs, [p for _, p in pairs], pads, pad_keys, discs,
                routing_grid, model, name, floor, half)
            if _tee_out[1].get("added"):
                pairs = _tee_out[0]
                _spokes = int(_tee_out[1]["added"])
                _spoke_wire = float(_tee_out[1].get("wire_mm", 0.0) or 0.0)
                changed = True
        except Exception:
            pass
        # Co-barrel hop merge (wire only down): two same-net hops
        # through one THT barrel merge into one when the farther hop
        # can re-terminate onto same-layer copper already in the
        # barrel. Vetted inside (barrel-strict, bridge caps, touch
        # coverage, margin floor, wire strictly down); the invariant
        # below rechecks contact/connectivity and adoption caps the
        # total added wire against what the merge saved.
        _merge_wire = 0.0
        _merges = 0
        try:
            _merge_out = _co_barrel_hop_merge(
                pairs, [p for _, p in pairs], pads, pad_keys, discs,
                routing_grid, model, name, floor, half)
            if _merge_out[1].get("merged"):
                pairs = _merge_out[0]
                _merges = int(_merge_out[1]["merged"])
                _merge_wire = float(
                    _merge_out[1].get("wire_mm", 0.0) or 0.0)
                changed = True
        except Exception:
            pass
        out_branches = [list(b) for b, _ in pairs]
        out_fitted = [p for _, p in pairs]
        if not changed:
            if _drop_veto == "pad-abandoned":
                report["nets"][name] = {"status": "kept",
                                        "reason": "pad-abandoned"}
            else:
                report["nets"][name] = {"status": "kept"}
            report["kept"] += 1
            continue
        # Pad-contact invariant (emission-exact): every own-terminal
        # pad the incoming copper touches must still be touched — a
        # trim that abandons a pad disconnects it. Necessary for
        # connectivity; the audit backstop in commit remains sufficient.
        try:
            _dsu0, touched_before = _copper_islands(
                [list(b) for b in branches],
                [p for p in (fitted or [])],
                pads, pad_keys, routing_grid, model, name)
            _dsu1, touched_after = _copper_islands(
                out_branches, out_fitted, pads, pad_keys,
                routing_grid, model, net_name)
            abandoned = touched_before - touched_after
            # Connectivity must not regress for any region group that
            # was connected before. Track-track continuity is checked
            # independently of pads (a trunk cut inside a pad polygon
            # keeps every pad touched yet ships an air gap).
            try:
                if _track_components(out_branches) > _track_components(
                        [list(b) for b in branches]):
                    abandoned = abandoned | {"__track_split__"}
            except Exception:
                pass
            try:
                _split_before = _split_groups(
                    _dsu0, touched_before, pad_keys,
                    routing_grid, model, net_name)
                _split_after = _split_groups(
                    _dsu1, touched_after, pad_keys,
                    routing_grid, model, net_name)
                if _split_after - _split_before:
                    abandoned = abandoned | {"__split__"}
            except Exception:
                pass
        except Exception:
            abandoned = set()
        if abandoned:
            report["nets"][name] = {"status": "kept",
                                    "reason": "pad-abandoned"}
            report["kept"] += 1
            continue
        # Net-level adoption (emission-exact): strictly fewer shipped
        # tracks, or strictly less exposed wire — with neither
        # regressing, and total wire never up. A branch the passes
        # rewrote but emission would merge back is a no-op: keep.
        try:
            from types import SimpleNamespace as _NS
            cand = _NS(branches=tuple(tuple(b) for b in out_branches),
                       arc_pieces=tuple(out_fitted),
                       path=[(0, 0, 0)], success=True)
            old_tracks = _emitted_track_count(res, routing_grid, width_map)
            new_tracks = _emitted_track_count(cand, routing_grid, width_map)
            old_exposed = sum(_exposed_wire_mm(
                _cells_to_mm(b, routing_grid), pads) for b in branches)
            new_exposed = sum(_exposed_wire_mm(
                _cells_to_mm(b, routing_grid), pads) for b in out_branches)
        except Exception:
            report["nets"][name] = {"status": "skipped",
                                    "reason": "adopt-failed"}
            report["skipped"] += 1
            continue
        wire_ok = True
        try:
            wire_ok = (sum(_branch_wire_mm(_cells_to_mm(b, routing_grid))
                           for b in out_branches)
                       <= sum(_branch_wire_mm(_cells_to_mm(b, routing_grid))
                              for b in branches) + _spoke_wire
                       + _merge_wire + 1e-9)
        except Exception:
            pass
        better = ((0 <= new_tracks < old_tracks
                   or new_exposed < old_exposed - 1e-9)
                  and new_exposed <= (old_exposed + _spoke_wire
                                      + _merge_wire + 1e-9)
                  and wire_ok)
        # Spoke-only change adds a track and a little wire by design:
        # accept it on engagement gain alone (each spoke already proved
        # interior endpoint, floor clearance and no overlap), capped
        # per net so a pathological net cannot bloat.
        if _spokes and _spoke_wire <= _TEE_WIRE_CAP_MM + 1e-9:
            better = True
        if not better:
            report["nets"][name] = {"status": "kept"}
            report["kept"] += 1
            continue
        # Rebuild the deduped union path (first-seen order) like the
        # router: geometry consumers treat it as a set, not a polyline.
        seen = set()
        union: List[tuple] = []
        for b in out_branches:
            for cell in b:
                key = tuple(cell)
                if key not in seen:
                    seen.add(key)
                    union.append(tuple(cell))
        try:
            from dataclasses import replace
            new_results[name] = replace(
                res,
                branches=tuple(tuple(b) for b in out_branches),
                arc_pieces=tuple(out_fitted),
                path=union,
                wire_mm=sum(
                    _branch_wire_mm(_cells_to_mm(b, routing_grid))
                    for b in out_branches),
            )
        except Exception:
            report["nets"][name] = {"status": "skipped",
                                    "reason": "replace-failed"}
            report["skipped"] += 1
            continue
        old_wire = float(getattr(res, "wire_mm", 0.0) or 0.0)
        new_wire = float(getattr(new_results[name], "wire_mm", 0.0) or 0.0)
        report["nets"][name] = {
            "status": "groomed",
            "wire_before_mm": old_wire,
            "wire_after_mm": new_wire,
            "segs_before": old_tracks,
            "segs_after": new_tracks,
            "spokes": _spokes,
            "spoke_wire_mm": _spoke_wire,
            "merges": _merges,
            "merge_wire_mm": _merge_wire,
        }
        report["groomed"] += 1
        report["wire_saved_mm"] += old_wire - new_wire
        report["segs_saved"] += max(0, old_tracks - new_tracks)
        if progress_cb is not None:
            try:
                progress_cb(name, done + 1, total)
            except Exception:
                pass
    return new_results, report
