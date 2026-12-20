"""Per-region force-spring simulation loop for placement.

Supports multi-board region simulation: footprints are grouped by board
outline region (from Edge.Cuts) and each region is simulated independently
with its own bounding box and timestep state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Collection, Dict, List, Optional, Set, Tuple

import numpy as np
from shapely.geometry import Polygon

from ..board_model import BoardRegion, Footprint, Pad, _to_board, _to_local, is_ground_net, is_power_net_effective, DUMMY_NET_PREFIX
from ..mass import courtyard_bbox_area_m2, footprint_mass_kg
from .contact import (
    _courtyard_outline_polygon,
    _footprint_courtyard_polygon,
    courtyard_is_degenerate,
    label_contact_force,
)
from .align import (
    ALIGN_RECOMPUTE_ITERS,
    build_align_ref_axes,
    compute_align_targets,
    compute_row_targets,
    courtyard_half_extents,
)
from .depenetrate import (
    _depenetrate_labels,
    _depenetrate_positions,
    _find_spot,
    _nearby_silk_obstacles,
)
from .force import ForceContext, _compute_total_force
from .model import (
    _build_net_edges_pad_level,
    _find_decap_chip_links,
    _find_decap_pad_indices,
)
from .params import (
    FRAME_ANGLE_DECIMALS,
    FRAME_XY_DECIMALS,
    STALL_MEAN_EPS_MULT,
    PlacementParams,
)
from .posed import PosedGeometry, build_finish_geometry
from .rigid import (
    _clamp_rigid_step,
    _compute_footprint_pose_from_pads,
    _project_rigid_poses,
    _rigid_motion_params,
)


def _round_sig3(x: float) -> float:
    """Round to 3 significant figures."""
    if x == 0.0 or not math.isfinite(x):
        return 0.0
    return round(x, 2 - int(math.floor(math.log10(abs(x)))))


def _round_force_components(
    comps: Dict[str, Tuple[float, float]],
) -> Dict[str, Tuple[float, float]]:
    """Round force component values to 3 significant figures."""
    return {
        cause: (_round_sig3(fx), _round_sig3(fy))
        for cause, (fx, fy) in comps.items()
    }


# Orbit tether stiffness re-exported from board_model.labels
# (single spring strategy, fixed 40 Hz — not a param, no toggles).
from ..board_model.labels import LABEL_TETHER_HZ as _LABEL_TETHER_HZ
from ..board_model.labels import (
    clamp_orbit_radius,
    label_board_angle,
    label_ellipse_inside,
    label_rect_poly,
    snap_label_angle,
)
# Orbit radius floor (mm): the positional clamp disc never collapses
# below this even at label_clearance_m == 0, so hard shoves cannot
# fling a label across the board.
_LABEL_ORBIT_RADIUS_FLOOR_MM = 1.0


def _label_orbit_radius_mm(params) -> float:
    """Orbit clamp floor (mm) derived from ``label_orbit_m``.

    Single source of truth: each clamp-ellipse semi-axis is floored at
    the orbit reach (a zero orbit still bounds the node). Collision
    clearance (``label_clearance_m``) is a separate knob and never sizes
    the bound.
    """
    return max(float(params.label_orbit_m) * 1000.0, _LABEL_ORBIT_RADIUS_FLOOR_MM)


def _posed_label_anchor(
    positions: np.ndarray,
    pad_rows: np.ndarray,
    orig_pos: Optional[np.ndarray],
    home_clocal: Tuple[float, float],
    filed_board_xy: Tuple[float, float],
    fp_angle_deg: float,
) -> Tuple[Tuple[float, float], float]:
    """Live orbit home: the parent's pad centroid.

    The label is pulled toward its own part; home follows the parent
    exactly (translation via the live pad centroid — a point, so rotation
    never matters). Returns (board xy home, parent board angle now); the
    angle still comes from the rigid fit (readable label orientation).
    Degenerate pad mappings fall back to the filed board spot.
    """
    angle = float(fp_angle_deg)
    try:
        if orig_pos is not None and len(pad_rows):
            motion = _rigid_motion_params(orig_pos, positions[pad_rows])
            if motion is not None:
                # MINUS: motion[6] is standard-CCW (board Y-up) while
                # footprint angle_deg uses the negated _to_board
                # convention (local Y-down) — the live footprint angle
                # is filed minus the standard rotation.
                angle = float(fp_angle_deg) - math.degrees(motion[6])
    except (ValueError, TypeError, AttributeError, IndexError):
        pass
    try:
        if orig_pos is not None and len(pad_rows):
            c_now = np.asarray(positions[pad_rows]).mean(axis=0)
            cx, cy = float(c_now[0]), float(c_now[1])
            if math.isfinite(cx) and math.isfinite(cy):
                home = _to_board(home_clocal[0], home_clocal[1],
                                 cx, cy, angle, "")
                if math.isfinite(home.x_mm) and math.isfinite(home.y_mm):
                    return (float(home.x_mm), float(home.y_mm)), angle
    except (TypeError, ValueError, IndexError):
        pass
    return filed_board_xy, angle


def _label_body_maps(fctx) -> Tuple[Dict[str, object], Dict[str, Tuple[float, float, float]]]:
    """Live body polygons + (cx, cy, radius) per footprint from the cache."""
    polys: Dict[str, object] = {}
    stats: Dict[str, Tuple[float, float, float]] = {}
    cache = getattr(fctx, "poly_cache", {}) or {}
    for uuid, entry in cache.items():
        poly = (entry or {}).get("body_poly")
        if poly is None or getattr(poly, "is_empty", True):
            continue
        polys[uuid] = poly
        try:
            c = (entry or {}).get("centroid") or (poly.centroid.x, poly.centroid.y)
            r = float((entry or {}).get("radius", 0.0) or 0.0)
            stats[uuid] = (float(c[0]), float(c[1]), r)
        except Exception:
            continue
    return polys, stats


def _orbit_label_forces(
    positions: np.ndarray,
    n_pads: int,
    lab_rows_arr: np.ndarray,
    lab_parent_li: List[int],
    lab_uuid: List[str],
    lab_text: List[str],
    lab_size: List[Tuple[float, float]],
    lab_local_angle: List[float],
    lab_anchor_home: List[Tuple[float, float]],
    lab_home_local: List[Tuple[float, float]],
    lab_mass_list: List[float],
    fp_uuids: List[str],
    fp_local_to_rows: List[np.ndarray],
    fp_by_uuid: Dict[str, Footprint],
    fctx,
    params,
    iteration: int,
    lab_ref_mass_kg: float = 0.0,
) -> np.ndarray:
    """Net orbit force (newtons) per label node: spring home + contact.

    Spring toward the parent's pad centroid (free float inside the small
    deadband, spring beyond) so labels come in next to their own parts;
    contact reuses the parts logic: each label rect is a tiny courtyard
    (text bbox inflated by the font-fraction halo) colliding through the
    same wall law with body courtyards, the shared THT pin-extender discs,
    and the board outline as an inverted courtyard — plus pad-center
    Coulomb with the parts' k and charge mask. The shove always beats
    the spring, so ink ends clear of copper, visible after assembly.
    All new terms are one-way: labels feel bodies, bodies never feel
    labels. Always in orbit mode — no tether strategy toggles
    (spring/slot/free). Returns (L, 2), zeros when a label has no
    computable pose.

    Contact/edge/Coulomb forces scale with the label's own ink mass
    (``lab_ref_mass_kg`` is the reference pad mass, same ratio the
    damping and friction already use): at ink mass a part-scale newton
    means 1e5+ m/s^2, so unscaled walls ping-pong instead of settling.
    Scaling makes every label follow the same acceleration field as the
    reference part — the equilibrium standoff is unchanged (the tether
    is inherently mass-proportional, so mass cancels at the fixed
    point), only the bounce disappears.
    """
    from ..board_model.labels import (
        fp_side,
        label_board_angle,
        label_halo_mm,
        label_slack_tether_force_N,
        snap_label_angle,
    )
    from .contact import board_wall_force

    n_lab = len(lab_rows_arr)
    out = np.zeros((n_lab, 2), dtype=np.float64)
    tout = np.zeros((n_lab, 2), dtype=np.float64)
    if n_lab == 0:
        return out
    try:
        _ref = max(float(lab_ref_mass_kg), 1e-12)
    except (TypeError, ValueError):
        _ref = 1e-12
    _lab_scale = np.maximum(
        np.asarray(lab_mass_list, dtype=np.float64), 1e-12) / _ref
    cy_cache = getattr(fctx, "cy_cache", {}) or {}
    polys, stats = _label_body_maps(fctx)
    # Pre-pass: every label's clearance rect at its current node position.
    # Labels repel each other through the same wall law as bodies (their
    # own rects join each other's collision set below); body silk and
    # board notes stay out of the collision model by design.
    lab_polys: List = [None] * n_lab
    lab_cents: List[Tuple[float, float]] = [(0.0, 0.0)] * n_lab
    lab_radii: List[float] = [0.0] * n_lab
    lab_halos: List[float] = [0.0] * n_lab
    for i in range(n_lab):
        li = lab_parent_li[i]
        rows = fp_local_to_rows[li] if li < len(fp_local_to_rows) else np.array([], dtype=int)
        fp = fp_by_uuid.get(fp_uuids[li] if li < len(fp_uuids) else "")
        if fp is None or len(rows) == 0:
            continue
        entry = cy_cache.get(lab_uuid[i], {}) or {}
        orig = entry.get("orig_pos")
        anchor, parent_now = _posed_label_anchor(
            positions, np.asarray(rows), orig,
            lab_home_local[i], lab_anchor_home[i], fp.angle_deg,
        )
        board_angle = snap_label_angle(
            label_board_angle(lab_local_angle[i], parent_now),
        )
        node = positions[lab_rows_arr[i]]
        if params.label_clearance_m <= 0.0:
            continue
        # Tiny-courtyard halo: font height times the fixed fraction (not
        # label_clearance_m, which is only the orbit live switch; the
        # clamp disc comes from label_orbit_m).
        halo_i = label_halo_mm(lab_size[i])
        lab_halos[i] = halo_i
        poly = label_rect_poly(
            lab_text[i], float(node[0]), float(node[1]),
            board_angle, lab_size[i], halo_mm=halo_i,
        )
        if poly is None:
            continue
        lab_polys[i] = poly
        try:
            lab_cents[i] = (poly.centroid.x, poly.centroid.y)
            lab_radii[i] = math.hypot(
                poly.bounds[2] - poly.bounds[0],
                poly.bounds[3] - poly.bounds[1]) / 2.0
        except Exception:
            lab_cents[i] = (float(node[0]), float(node[1]))
            lab_radii[i] = 1.0
    # Side per orbiting label (parent face): F/B/"" (unknown fails closed).
    _lab_sides: List[str] = []
    _fp_side_cache: Dict[str, str] = {}
    for _k in range(n_lab):
        try:
            _li0 = lab_parent_li[_k]
            _u0 = fp_uuids[_li0] if _li0 < len(fp_uuids) else ""
            if _u0 not in _fp_side_cache:
                _fp0 = fp_by_uuid.get(_u0)
                _fp_side_cache[_u0] = fp_side(_fp0.layer) if _fp0 is not None else ""
            _lab_sides.append(_fp_side_cache[_u0])
        except Exception:
            _lab_sides.append("")
    # Side per body uuid (same cache serves the contact filter below).
    for _u in fp_uuids:
        if _u not in _fp_side_cache:
            try:
                _fpb = fp_by_uuid.get(_u)
                _fp_side_cache[_u] = fp_side(_fpb.layer) if _fpb is not None else ""
            except Exception:
                _fp_side_cache[_u] = ""
    # Pad-center Coulomb for labels (parts parity, one-way): the same k/d^2
    # law as the pad kernel, with the same charge mask and the same
    # own-footprint exemption — labels feel pads, pads never feel labels,
    # so the accumulation below only touches ``out``. Side-aware: SMD pads
    # repel same-side labels only (opposite-face copper sits behind the
    # board); THT pads span both faces and repel every label. This is the
    # only SMD pad protection parts have, and labels get exactly that.
    try:
        _pos = np.asarray(positions, dtype=np.float64)
        _ppos = _pos[:n_pads]
        _lpos = _pos[np.asarray(lab_rows_arr)]
        _charged = getattr(fctx, "pad_charged", None)
        _rk = float(params.repulsion_k_N_m2)
        if (
            _ppos.shape[0] > 0
            and _charged is not None
            and tuple(np.shape(_charged)) == (_ppos.shape[0],)
        ):
            _diff = _lpos[:, None, :] - _ppos[None, :, :]  # (L, P, 2), mm
            _d2 = np.maximum(np.sum(_diff * _diff, axis=2), 1e-6)
            _mag = _rk / np.maximum(_d2 * 1e-6, 1e-12)  # mm^2 -> m^2, SI
            _keep = np.broadcast_to(
                np.asarray(_charged, dtype=bool)[None, :], _mag.shape
            ).copy()
            _p2f = getattr(fctx, "pad_to_fp_local", None)
            try:
                _p2f_arr = np.asarray(_p2f)
                if _p2f_arr.shape[0] == _ppos.shape[0]:
                    _keep[_p2f_arr[None, :] == np.asarray(lab_parent_li)[:, None]] = False
            except (ValueError, TypeError, AttributeError, IndexError):
                pass
            try:
                _pside = list(getattr(fctx, "pad_side", None) or [])
                _ptht = list(getattr(fctx, "pad_is_tht", None) or [])
            except Exception:
                _pside, _ptht = [], []
            if len(_pside) == _ppos.shape[0] and len(_ptht) == _ppos.shape[0]:
                for _li2 in range(n_lab):
                    _ls = _lab_sides[_li2] if _li2 < len(_lab_sides) else ""
                    if _ls not in ("F", "B"):
                        continue
                    for _pi in range(_ppos.shape[0]):
                        if not _keep[_li2, _pi]:
                            continue
                        try:
                            if _ptht[_pi]:
                                continue
                            _pss = str(_pside[_pi] or "")
                        except Exception:
                            continue
                        if _pss in ("F", "B") and _pss != _ls:
                            _keep[_li2, _pi] = False
            _mag[~_keep] = 0.0
            with np.errstate(divide="ignore", invalid="ignore"):
                _d = np.maximum(np.sqrt(_d2)[:, :, None], 1e-9)
                _vec = _diff * (_mag[:, :, None] / _d)
            _vec[~np.isfinite(_vec)] = 0.0
            out += np.sum(_vec, axis=1)
    except (ValueError, TypeError, AttributeError, IndexError):
        pass
    for i in range(n_lab):
        uuid = lab_uuid[i]
        li = lab_parent_li[i]
        rows = fp_local_to_rows[li] if li < len(fp_local_to_rows) else np.array([], dtype=int)
        fp = fp_by_uuid.get(fp_uuids[li] if li < len(fp_uuids) else "")
        if fp is None or len(rows) == 0:
            continue
        entry = cy_cache.get(uuid, {}) or {}
        orig = entry.get("orig_pos")
        anchor, _ = _posed_label_anchor(
            positions, np.asarray(rows), orig,
            lab_home_local[i], lab_anchor_home[i], fp.angle_deg,
        )
        node = positions[lab_rows_arr[i]]
        # Slack-leash tether target: the live filed-spot home (anchor).
        target = anchor
        # Contact through the parts wall law: the pre-pass rect is the
        # label's tiny courtyard. Same-side bodies only (opposite-face
        # SMD bodies sit behind the board); other same-side labels join
        # the body set so labels deconflict each other, not just parts;
        # the shared THT pin discs (span both faces) and the board
        # outline (inverted courtyard) join below. The label's own parent
        # body is skipped (silk over its own courtyard is DRC-legal, so
        # a label may sit on its own part); its THT pin copper still
        # repels via the pin discs, like all pads.
        label_poly = lab_polys[i]
        halo_i = lab_halos[i]
        parent_uuid = fp_uuids[li] if li < len(fp_uuids) else ""
        _lside = _lab_sides[i] if i < len(_lab_sides) else ""
        if label_poly is not None and params.label_clearance_m > 0.0:
            try:
                lx, ly = lab_cents[i]
                lr = lab_radii[i]
            except Exception:
                lx, ly = float(node[0]), float(node[1])
                lr = 1.0
            nearby = {}
            for buid, bpoly in polys.items():
                if _lside in ("F", "B"):
                    _bs = _fp_side_cache.get(buid, "")
                    if _bs in ("F", "B") and _bs != _lside:
                        continue
                st = stats.get(buid)
                if st is None:
                    nearby[buid] = bpoly
                    continue
                if math.hypot(lx - st[0], ly - st[1]) <= st[2] + lr + halo_i:
                    nearby[buid] = bpoly
            for j in range(n_lab):
                if j == i or lab_polys[j] is None:
                    continue
                _js = _lab_sides[j] if j < len(_lab_sides) else ""
                if (_lside in ("F", "B") and _js in ("F", "B")
                        and _js != _lside):
                    continue
                jx, jy = lab_cents[j]
                if math.hypot(lx - jx, ly - jy) <= lab_radii[j] + lr + halo_i:
                    nearby["lab:" + lab_uuid[j]] = lab_polys[j]
            # THT pin extenders, two-level gated: only discs of bodies
            # already nearby (the parent's own body is skipped above, but
            # its pins still repel — all pads repel, including the
            # parent's own copper).
            _pins_data = getattr(fctx, "pins_data", None) or {}
            if _pins_data:
                for buid in [k for k in nearby if not k.startswith("lab:")]:
                    for k, _pin in enumerate(_pins_data.get(buid, ()) or ()):
                        try:
                            _ppoly, _pcent, _prad = _pin[0], _pin[1], float(_pin[2])
                        except Exception:
                            continue
                        if _ppoly is None or getattr(_ppoly, "is_empty", True):
                            continue
                        try:
                            _pcx, _pcy = float(_pcent[0]), float(_pcent[1])
                        except Exception:
                            continue
                        if math.hypot(lx - _pcx, ly - _pcy) <= _prad + lr + halo_i:
                            nearby["pin:%s:%d" % (buid, k)] = _ppoly
            if nearby:
                cx, cy = label_contact_force(
                    label_poly, nearby, halo_i,
                    params.wall_k_N, params.wall_exponent,
                    params.wall_cap_depth_mm,
                    solidity=1.0, tie_key="lab:" + lab_uuid[i],
                    skip_uuids=(parent_uuid,) if parent_uuid else (),
                )
                out[i, 0] += cx
                out[i, 1] += cy
            # Board outline as inverted courtyard (shared helper with the
            # part kernel): labels cannot end past EdgeCuts.
            _r2r = getattr(fctx, "fp_uuid_to_region", None) or {}
            _rpolys = getattr(fctx, "region_polygons", None) or []
            _ridx = _r2r.get(parent_uuid)
            if _ridx is not None and 0 <= _ridx < len(_rpolys):
                _rb = getattr(fctx, "region_boundaries", None) or []
                _rc = getattr(fctx, "region_centroids", None) or []
                ex, ey = board_wall_force(
                    label_poly, _rpolys[_ridx],
                    _rb[_ridx] if _ridx < len(_rb) else None,
                    _rc[_ridx] if _ridx < len(_rc) else (float(node[0]), float(node[1])),
                    params.wall_k_N, halo_i,
                    params.wall_exponent, params.wall_cap_depth_mm,
                )
                out[i, 0] += ex
                out[i, 1] += ey
        # Slack-leash tether (fixed hz; stiffness k = m*(2*pi*hz)^2).
        # Zero inside the slack radius (free float — contact owns the
        # placement), spring on the excess beyond it. Inherently
        # mass-proportional, so it accumulates separately and is NOT
        # mass-scaled at return.
        try:
            fx, fy = label_slack_tether_force_N(
                (float(node[0]), float(node[1])), target,
                lab_mass_list[i], hz=_LABEL_TETHER_HZ,
                slack_m=params.label_slack_m,
            )
        except Exception:
            fx = fy = 0.0
        tout[i, 0] += fx
        tout[i, 1] += fy
    # Mass-scale the contact/edge/Coulomb field (not the tether): every
    # label then accelerates like the reference part — same standoff,
    # no ink-mass bounce.
    return out * _lab_scale[:, None] + tout


def _posed_label_anchors(
    positions: np.ndarray,
    lab_parent_li: List[int],
    lab_anchor_home: List[Tuple[float, float]],
    lab_home_local: List[Tuple[float, float]],
    fp_uuids: List[str],
    fp_local_to_rows: List[np.ndarray],
    fp_by_uuid: Dict[str, Footprint],
    fctx,
) -> Tuple[np.ndarray, np.ndarray]:
    """Live orbit homes + parent board angles.

    Each parent's pad centroid (a point, so translation-only), plus the
    parent's current board angle for the ellipse clamp's local frame.
    Degenerate mappings fall back to the filed board spot (carry 0) and
    the filed angle.
    """
    out = np.zeros((len(lab_parent_li), 2), dtype=np.float64)
    ang = np.zeros(len(lab_parent_li), dtype=np.float64)
    cy_cache = getattr(fctx, "cy_cache", {}) or {}
    for k, li in enumerate(lab_parent_li):
        rows = fp_local_to_rows[li] if li < len(fp_local_to_rows) else np.array([], dtype=int)
        uuid = fp_uuids[li] if li < len(fp_uuids) else ""
        fp = fp_by_uuid.get(uuid)
        if fp is None or len(rows) == 0:
            out[k] = lab_anchor_home[k]
            try:
                ang[k] = float(fp.angle_deg) if fp is not None else 0.0
            except (TypeError, ValueError):
                ang[k] = 0.0
            continue
        entry = cy_cache.get(uuid, {}) or {}
        anchor, a = _posed_label_anchor(
            positions, np.asarray(rows), entry.get("orig_pos"),
            lab_home_local[k], lab_anchor_home[k], fp.angle_deg,
        )
        out[k] = anchor
        ang[k] = a
    return out, ang


def _clamp_labels_to_radius(
    positions: np.ndarray,
    lab_rows_arr: np.ndarray,
    lab_parent_li: List[int],
    lab_anchor_home: List[Tuple[float, float]],
    lab_home_local: List[Tuple[float, float]],
    fp_uuids: List[str],
    fp_local_to_rows: List[np.ndarray],
    fp_by_uuid: Dict[str, Footprint],
    fctx,
    params,
    lab_radii_mm: Optional[List[Tuple[float, float]]] = None,
) -> None:
    """Positional backstop: pin every label node inside its own ellipse.

    Per-label ellipses (parent body half-extents + text extent, each
    floored at the orbit reach): long parents grow room only along their
    long axis, so the clamp hugs the flanks instead of parking labels
    past the ends. The anchor follows the parent's current rigid motion
    (same helper as the force path), so a moved parent carries its
    ellipse along. Hard backstop after the drift so hard shoves can
    never fling a label across the board. In-place.
    """

    if len(lab_rows_arr) == 0:
        return
    _fb = _label_orbit_radius_mm(params)
    fallback_mm: Tuple[float, float] = (_fb, _fb)
    # Anchors from the same helper as the force path (parent-tracking, so
    # a moved parent carries its ellipse along). Unmapped parents fall back
    # to the filed home there; those nodes initialize exactly at it, so
    # clamping around it is a no-op and the skip below is equivalent.
    anchors, angles = _posed_label_anchors(
        positions, lab_parent_li, lab_anchor_home, lab_home_local, fp_uuids,
        fp_local_to_rows, fp_by_uuid, fctx,
    )
    for k, row in enumerate(lab_rows_arr):
        li = lab_parent_li[k]
        rows = fp_local_to_rows[li] if li < len(fp_local_to_rows) else np.array([], dtype=int)
        uuid = fp_uuids[li] if li < len(fp_uuids) else ""
        if fp_by_uuid.get(uuid) is None or len(rows) == 0:
            continue
        rk = lab_radii_mm[k] if lab_radii_mm is not None and k < len(lab_radii_mm) else fallback_mm
        node = positions[int(row)]
        cx, cy = clamp_orbit_radius(
            (float(node[0]), float(node[1])), tuple(anchors[k]), rk,
            float(angles[k]),
        )
        positions[int(row), 0] = cx
        positions[int(row), 1] = cy
# KE-jump predicate shared by the global and per-footprint adaptive-dt
# guards: above the numerical noise floor AND relatively large (1.25x)
# AND absolutely large (caller-scaled floor — see below). Jumps below
# the floor are legitimate force work or contact noise in stiff
# configurations, not instability — only larger jumps justify halving
# the timestep. Elementwise: pass arrays for a per-part verdict vector.
def _ke_jump_exceeds(ke_now, ke_prev, floor):
    return (
        (ke_now > 1e-12)
        & (ke_now > 1.25 * ke_prev + 1e-15)
        & (ke_now - ke_prev > floor)
    )


# Adaptive-dt update with chronic-hopper backoff. An isolated transient
# halves once and regrows almost immediately (heat decays below the
# resume threshold within a couple of quiet steps); a part that trips
# the guard every few dozen iterations holds heat above it, so the
# timestep ratchets down to the floor instead of regrowing back to full
# stride between slams. Returns (dt, heat).
def _guard_dt_update(dt, dt_min_s, dt_max_s, heat, triggered):
    heat *= 0.99
    if triggered:
        return max(dt_min_s, dt * 0.5), heat + 1.0
    if heat < 1.0:
        return min(dt_max_s, dt * 1.1), heat
    return dt, heat


@dataclass
class RegionSimResult:
    """Outputs of one ``_run_region_simulation`` run.

    Named fields, not a positional tuple: construction rejects
    misspelled fields, callers read by name, and the empty-region
    exits return bare ``RegionSimResult()`` (the defaults are the
    empty stop state).
    """

    deltas: Dict[str, Tuple[float, float, float]] = field(default_factory=dict)
    forces: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    iterations: int = 0
    components: Dict[str, Dict[str, Tuple[float, float]]] = field(default_factory=dict)
    frames: List[Dict[str, Tuple[float, float, float]]] = field(default_factory=list)
    force_frames: List[Dict[str, Dict[str, Tuple[float, float]]]] = field(default_factory=list)
    stop_reason: str = "empty"
    residual_max_force_N: float = 0.0
    debug: Dict[str, List] = field(default_factory=dict)
    depen_moved: bool = False
    label_deltas: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    unjam_log: List[Tuple[str, float, float, int]] = field(default_factory=list)
    label_residuals: List[Tuple[str, str, float]] = field(default_factory=list)


def _run_region_simulation(
    region_idx: int,
    region: BoardRegion,
    region_pad_indices: List[int],
    region_pads: List[Pad],
    region_pad_to_fp_idx: List[int],
    region_fp_uuid_to_pad_indices: Dict[str, List[int]],
    region_global_pad_idx_to_local: Dict[int, int],
    region_pad_is_ghost: List[bool],
    model,
    params: PlacementParams,
    movable_uuids: Optional[Set[str]],
    record_frames: bool = False,
    frame_stride: int = 1,
    extra_power_nets: Collection[str] = (),
    freeze_bodies: bool = False,
) -> RegionSimResult:
    """Run force-spring simulation for a single board region.

    With ``freeze_bodies``, pads never integrate (all footprints forced
    immovable) while labels still orbit to a local de-overlap equilibrium
    — a label-settle pass. Convergence then keys on label quiet alone
    (pad residual is trivially zero), so a settled pass reports
    ``converged`` even when the frozen board carries part overlaps.
    """
    # Extract region bounds
    min_x, max_x, min_y, max_y = region.bbox

    # Filter pads for this region
    n_pads = len(region_pads)
    if n_pads == 0:
        return RegionSimResult()

    # Build pad positions array
    pad_positions = np.zeros((n_pads, 2), dtype=np.float64)
    for i, pad in enumerate(region_pads):
        pad_positions[i, 0] = pad.position.x_mm
        pad_positions[i, 1] = pad.position.y_mm

    # Determine movable pads (real footprints only; ghosts are always fixed)
    fp_movable: Dict[str, bool] = {}
    for fp in model.footprints:
        if not fp.uuid or fp.locked:
            fp_movable[fp.uuid] = False
            continue
        if model.footprint_region.get(fp.uuid) != region_idx:
            fp_movable[fp.uuid] = False
            continue
        if movable_uuids is not None and fp.uuid not in movable_uuids:
            fp_movable[fp.uuid] = False
        else:
            fp_movable[fp.uuid] = True

    # Ghost footprints are never movable
    for fp in model.ghost_footprints:
        if fp.uuid and model.footprint_region.get(fp.uuid) == region_idx:
            fp_movable[fp.uuid] = False

    if freeze_bodies:
        # Label-settle pass: bodies are anchors, not dynamics. Force every
        # footprint immovable (part kernel gates on fp_movable/pad_movable,
        # so contacts still compute but nothing integrates); the label
        # section below orbits anyway via the freeze override.
        for fp in model.footprints:
            if fp.uuid:
                fp_movable[fp.uuid] = False

    pad_movable = np.array([
        (not region_pad_is_ghost[i] and fp_movable.get(
            model.footprints[region_pad_to_fp_idx[i]].uuid, False
        )) if region_pad_to_fp_idx[i] >= 0 else False
        for i in range(n_pads)
    ], dtype=bool)

    # SI masses: per-footprint kg broadcast to pads (static for the run).
    _uuid_to_mass_kg: Dict[str, float] = {}
    for _fp in list(model.footprints) + list(model.ghost_footprints):
        if _fp.uuid and _fp.uuid not in _uuid_to_mass_kg:
            _uuid_to_mass_kg[_fp.uuid] = footprint_mass_kg(
                _fp.footprint_id,
                courtyard_bbox_area_m2(_fp),
                params.mass_density_kg_m2,
                params.mass_floor_kg,
            )
    _fallback_mass_kg = max(params.mass_floor_kg, 1e-12)

    def _pad_footprint(_i: int):
        _idx = region_pad_to_fp_idx[_i]
        try:
            if _idx >= 0:
                return model.footprints[_idx]
            return model.ghost_footprints[-_idx - 1]
        except IndexError:
            return None

    pad_mass_kg = np.array([
        _uuid_to_mass_kg.get(
            _pad_footprint(i).uuid if _pad_footprint(i) is not None else "", _fallback_mass_kg)
        for i in range(n_pads)
    ], dtype=np.float64)
    pad_mass_kg = np.maximum(pad_mass_kg, _fallback_mass_kg)

    if not pad_movable.any() and not freeze_bodies:
        return RegionSimResult()

    # Net attraction edges for this region.
    _ref_by_idx: Dict[int, str] = {}
    for _i, _fp_idx in enumerate(region_pad_to_fp_idx):
        if _fp_idx >= 0 and _fp_idx not in _ref_by_idx:
            _ref_by_idx[_fp_idx] = model.footprints[_fp_idx].ref
    _decap_pads = _find_decap_pad_indices(
        region_pads, region_pad_to_fp_idx, _ref_by_idx, extra_power_nets
    )
    src_idx, dst_idx, edge_weights = _build_net_edges_pad_level(
        region_pads, region_pad_to_fp_idx,
        decap_pad_indices=_decap_pads,
        power_scale=params.power_attraction_scale,
        decap_link=params.decap_link,
        include_power=params.include_power_nets,
        extra_power=extra_power_nets,
    )

    # Supplemental decap-chip links: small caps gain one symmetric edge
    # per shared net to their nearest chip (global rail clique above is
    # kept for rail balance and chip rotation). Unassigned/distant caps
    # and bulk electrolytics get nothing here (global-only).
    if params.decap_link > 0.0:
        _fp_area: Dict[int, float] = {}
        for _i, _fp_idx in enumerate(region_pad_to_fp_idx):
            if _fp_idx >= 0 and _fp_idx not in _fp_area:
                try:
                    _fp_area[_fp_idx] = courtyard_bbox_area_m2(
                        model.footprints[_fp_idx]
                    )
                except (AttributeError, TypeError, ValueError):
                    continue
        _local_edges, _ = _find_decap_chip_links(
            region_pads, region_pad_to_fp_idx, _ref_by_idx,
            fp_area_m2_by_idx=_fp_area,
            extra_power=extra_power_nets,
        )
        _kept: List[Tuple[int, int]] = []
        for _a, _b in _local_edges:
            try:
                _net = region_pads[_a].net_name
            except (IndexError, AttributeError):
                continue
            if not _net or _net != getattr(region_pads[_b], "net_name", None):
                continue
            if is_power_net_effective(_net, extra_power_nets) and not params.include_power_nets:
                continue
            _kept.append((_a, _b) if _a < _b else (_b, _a))
        _n_global = len(src_idx)
        if _kept:
            _lsrc = np.array([k[0] for k in _kept], dtype=int)
            _ldst = np.array([k[1] for k in _kept], dtype=int)
            _lw = np.full(len(_kept), float(params.decap_link), dtype=float)
            src_idx = np.concatenate([src_idx, _lsrc])
            dst_idx = np.concatenate([dst_idx, _ldst])
            edge_weights = np.concatenate([edge_weights, _lw])
            _n_global = len(edge_weights) - len(_kept)
    else:
        _n_global = len(edge_weights)
        _kept = []
    has_net_edges = len(src_idx) > 0

    # Decap protection: global decap-incident edges pull the cap toward
    # its target but do not drag the target (often a large, anchored
    # part) into the cap. Decap-decap edges and supplemental local
    # decap-chip links stay symmetric (the chip rotates toward its cap).
    edge_sides = np.zeros(len(src_idx), dtype=np.int8)
    if _decap_pads and len(src_idx):
        _n_global = min(int(_n_global), len(src_idx))
        _gsrc, _gdst = src_idx[:_n_global], dst_idx[:_n_global]
        _src_decap = np.isin(_gsrc, list(_decap_pads))
        _dst_decap = np.isin(_gdst, list(_decap_pads))
        edge_sides[:_n_global][_src_decap & ~_dst_decap] = 1
        edge_sides[:_n_global][_dst_decap & ~_src_decap] = 2

    # Build mapping from footprint UUID to local pad indices for wall checks
    region_fp_to_pad_indices = {}
    for fp_uuid, pad_indices in region_fp_uuid_to_pad_indices.items():
        region_fp_to_pad_indices[fp_uuid] = pad_indices

    iteration = 0

    # Build list of footprints in this region with courtyards (real + ghost)
    fp_uuids: List[str] = []
    fp_movable_list: List[bool] = []
    fp_pad_indices: Dict[str, List[int]] = {}
    pad_to_fp_local: List[int] = []

    for fp in model.footprints:
        if not fp.uuid or model.footprint_region.get(fp.uuid) != region_idx:
            continue
        if not fp.pads:
            continue
        fp_uuids.append(fp.uuid)
        fp_movable_list.append(fp_movable.get(fp.uuid, False))
        if fp.uuid in region_fp_uuid_to_pad_indices:
            fp_pad_indices[fp.uuid] = region_fp_uuid_to_pad_indices[fp.uuid]

    for fp in model.ghost_footprints:
        if not fp.uuid or model.footprint_region.get(fp.uuid) != region_idx:
            continue
        # Attractor ghosts are pure pull: their anchor square must not
        # act as a wall (it would shove the target off its own anchor —
        # the spring and the square reach equilibrium ~1mm apart). Only
        # wall ghosts (no attractions) join the body set. Attraction
        # edges are built separately below from model.ghost_footprints.
        if getattr(fp, "ghost_attractions", ()):
            continue
        fp_uuids.append(fp.uuid)
        fp_movable_list.append(False)
        if fp.uuid in region_fp_uuid_to_pad_indices:
            fp_pad_indices[fp.uuid] = region_fp_uuid_to_pad_indices[fp.uuid]

    fp_uuid_to_local_idx = {uuid: i for i, uuid in enumerate(fp_uuids)}

    for i in range(len(region_pads)):
        fp_idx = region_pad_to_fp_idx[i]
        if fp_idx >= 0:
            fp_uuid = model.footprints[fp_idx].uuid
        else:
            ghost_idx = -fp_idx - 1
            if ghost_idx < len(model.ghost_footprints):
                fp_uuid = model.ghost_footprints[ghost_idx].uuid
            else:
                fp_uuid = ""
        pad_to_fp_local.append(fp_uuid_to_local_idx.get(fp_uuid, -1))

    fp_movable_arr = np.array(fp_movable_list, dtype=bool)

    _pad_fp_idx = np.array(pad_to_fp_local, dtype=int)
    fp_local_to_rows: List[np.ndarray] = [
        np.where(_pad_fp_idx == _li)[0] for _li in range(len(fp_uuids))
    ]

    # Per-run courtyard shape cache
    fp_by_uuid: Dict[str, Footprint] = {}
    for _fp in model.footprints:
        if _fp.uuid:
            fp_by_uuid[_fp.uuid] = _fp
    for _fp in model.ghost_footprints:
        if _fp.uuid:
            fp_by_uuid[_fp.uuid] = _fp

    # Debug instrumentation (zero overhead when params.debug is False)
    _dbg_enabled = bool(params.debug)
    _dbg_iters: List[dict] = [] if _dbg_enabled else None
    _dbg_depen: Optional[List[dict]] = [] if _dbg_enabled else None
    # Sampled label trajectory: per stride-sampled iteration, the board
    # node + parent-carried anchor per orbiting label. Raw points only
    # (offline analysis rebuilds rects/overlaps) so the loop pays no
    # geometry. Populated only when debug AND record_frames are both on
    # — production (debug off) pays a single `is not None` gate.
    _lab_samples: Optional[List[dict]] = [] if _dbg_enabled else None

    def _local_shape(_fp: Optional[Footprint]) -> dict:
        if _fp is None:
            return {"body": {"kind": "empty", "empty": True}, "pins": [],
                    "pad_idx": np.array([], dtype=int),
                    "orig_pos": np.array([], dtype=np.float64),
                    "label": None}
        outline = _courtyard_outline_polygon(_fp.courtyard)
        if outline is not None and courtyard_is_degenerate(_fp):
            # Drafting debris, not a body (pin-marker dots): fall through
            # to the pad-copper hull so dynamics, legality, and the viewer
            # agree on the same body.
            outline = None
        if outline is not None:
            body = {
                "kind": "courtyard",
                "empty": False,
                "verts": np.array(outline.exterior.coords, dtype=np.float64),
                "layer": _fp.layer,
            }
        elif _fp.courtyard:
            fallback = _footprint_courtyard_polygon(_fp)
            body = {
                "kind": "courtyard",
                "empty": False,
                "verts": np.array(fallback.exterior.coords, dtype=np.float64),
                "layer": _fp.layer,
            }
        elif _fp.pads:
            # No outline at all: pad-copper hull (rotated with the part),
            # not an axis-aligned center box.
            hull = _footprint_courtyard_polygon(_fp)
            try:
                verts = np.array(hull.exterior.coords, dtype=np.float64)
            except Exception:
                verts = np.empty((0, 2), dtype=np.float64)
            if len(verts) >= 3:
                body = {
                    "kind": "courtyard",
                    "empty": False,
                    "verts": verts,
                    "layer": _fp.layer,
                }
            else:
                body = {"kind": "bbox", "empty": False, "layer": _fp.layer}
        else:
            _cx, _cy = _fp.x_mm, _fp.y_mm
            body = {
                "kind": "point",
                "empty": False,
                "verts": np.array([
                    [_cx - 0.5, _cy - 0.5], [_cx + 0.5, _cy - 0.5],
                    [_cx + 0.5, _cy + 0.5], [_cx - 0.5, _cy + 0.5],
                ], dtype=np.float64),
                "layer": _fp.layer,
            }
        pins = []
        # For footprints with courtyards: add all THT pins, but mark which
        # extend significantly beyond the courtyard bounds (threshold 0.5mm).
        # Pins fully inside or barely extending (<0.5mm) are redundant with
        # courtyard collision (same-layer); pins extending significantly beyond
        # are needed for mounting holes etc. Cross-layer always needs pins.
        EXTENDS_THRESHOLD_MM = 0.5
        if body["kind"] == "courtyard":
            body_poly = body.get("verts")  # np.array of courtyard vertices
            if body_poly is not None and len(body_poly) > 0:
                minx = float(body_poly[:, 0].min())
                maxx = float(body_poly[:, 0].max())
                miny = float(body_poly[:, 1].min())
                maxy = float(body_poly[:, 1].max())
            else:
                minx = maxx = miny = maxy = 0.0
            for pad in _fp.pads:
                if pad.is_through_hole or pad.pad_type == "np_thru_hole":
                    pad_r = 0.5 * math.hypot(pad.size_mm[0], pad.size_mm[1]) + 0.5
                    px, py = pad.position.x_mm, pad.position.y_mm
                    # Does this pin extend significantly beyond the courtyard?
                    extends_x = (px - pad_r < minx - EXTENDS_THRESHOLD_MM or
                                 px + pad_r > maxx + EXTENDS_THRESHOLD_MM)
                    extends_y = (py - pad_r < miny - EXTENDS_THRESHOLD_MM or
                                 py + pad_r > maxy + EXTENDS_THRESHOLD_MM)
                    extends = extends_x or extends_y
                    pins.append({
                        "center": (px, py),
                        "radius": pad_r,
                        "layer": _fp.layer,
                        "extends_beyond_courtyard": extends,
                    })
        else:
            # No courtyard: add all THT pins as collision shapes
            for pad in _fp.pads:
                if pad.is_through_hole or pad.pad_type == "np_thru_hole":
                    pad_r = 0.5 * math.hypot(pad.size_mm[0], pad.size_mm[1]) + 0.5
                    pins.append({
                        "center": (pad.position.x_mm, pad.position.y_mm),
                        "radius": pad_r,
                        "layer": _fp.layer,
                        "extends_beyond_courtyard": True,  # no courtyard = always needed
                    })
        _pad_idx = np.array(fp_pad_indices.get(_fp.uuid, []), dtype=int)
        _orig_pos = np.array(
            [(p.position.x_mm, p.position.y_mm) for p in _fp.pads],
            dtype=np.float64,
        ) if _fp.pads else np.array([], dtype=np.float64)
        # Label rect in filed board coordinates (bare text bbox; the orbit
        # pass inflates it by the font-relative halo at contact time).
        _label = None
        if _fp.label is not None:
            from ..board_model import label_board_pose
            from ..board_model.labels import label_board_rect

            _pose = label_board_pose(_fp)
            if _pose is not None:
                _corners = label_board_rect(
                    _fp.label.text, _pose[0], _pose[1], _pose[2],
                    _fp.label.size_mm, halo_mm=0.0,
                )
                if _corners is not None:
                    _label = {"corners": _corners}
        return {"body": body, "pins": pins, "pad_idx": _pad_idx, "orig_pos": _orig_pos,
                "label": _label}

    cy_cache: Dict[str, dict] = {}
    for _uuid in fp_uuids:
        _fp = fp_by_uuid.get(_uuid)
        cy_cache[_uuid] = _local_shape(_fp)

    # Build ghost attraction edges: (ghost_anchor, target_pad_indices, ka)
    ghost_attractions = []
    for fp in model.ghost_footprints:
        if not fp.uuid or model.footprint_region.get(fp.uuid) != region_idx:
            continue
        if not fp.ghost_attractions:
            continue
        ghost_anchor = np.array([fp.x_mm, fp.y_mm], dtype=np.float64)
        for target_ref, ka_attr in fp.ghost_attractions:
            target_fp = model.by_ref.get(target_ref)
            if target_fp is None:
                continue
            if not target_fp.uuid:
                continue
            if model.footprint_region.get(target_fp.uuid) != region_idx:
                continue
            target_pad_indices = fp_pad_indices.get(target_fp.uuid, [])
            if not target_pad_indices:
                continue
            ghost_attractions.append((ghost_anchor, target_pad_indices, ka_attr))

    positions = pad_positions.copy()
    prev_positions = pad_positions.copy()

    # Manhattan-snap + row-hold regime (Tidy): reference axes from the
    # committed pose, targets refreshed every N iterations. Off unless a
    # stiffness is set, so cluster/legalize trajectories are untouched.
    align_active = (
        params.align_angle_k_N > 0.0 or params.align_pos_k_N_m > 0.0
    )
    _ghost_uuids = {
        fp.uuid for fp in model.ghost_footprints if fp.uuid
    }
    _ghost_local = {
        fp_uuid_to_local_idx[u] for u in _ghost_uuids
        if u in fp_uuid_to_local_idx
    }
    _fp_layers = [
        getattr(fp_by_uuid.get(u), "layer", "") or "" for u in fp_uuids
    ]
    _committed_angles = {
        fp_uuid_to_local_idx[fp.uuid]: float(fp.angle_deg)
        for fp in list(model.footprints) + list(model.ghost_footprints)
        if fp.uuid and fp.uuid in fp_uuid_to_local_idx
    }
    _align_ref_axes = (
        build_align_ref_axes(fp_local_to_rows, pad_positions)
        if align_active else {}
    )
    _part_extents = (
        {
            li: courtyard_half_extents(fp_by_uuid[uuid])
            for li, uuid in enumerate(fp_uuids)
            if uuid in fp_by_uuid
        }
        if align_active else {}
    )

    def _refresh_align_targets(
        prev: Optional[dict] = None,
        prev_rows: Optional[dict] = None,
    ) -> tuple:
        if not align_active:
            return {}, {}
        targets = compute_align_targets(
            positions, fp_local_to_rows, fp_movable_arr,
            _fp_layers, _ghost_local, _committed_angles, _align_ref_axes,
            radius_mm=params.align_radius_m * 1000.0,
            deadband_deg=params.align_deadband_deg,
            prev_targets=prev,
        )
        row_targets: dict = {}
        if params.align_pos_k_N_m > 0.0:
            # Row hold overrides the leash anchor (not the angle): the same
            # weak spring pulls toward the frozen row frame instead of the
            # last recompute pose. Parts outside any row keep the leash.
            row_targets = compute_row_targets(
                positions, fp_local_to_rows, fp_movable_arr,
                _fp_layers, _ghost_local, _committed_angles,
                _align_ref_axes, _part_extents,
                radius_mm=params.align_radius_m * 1000.0,
                deadband_deg=params.align_deadband_deg,
                prev_targets=prev_rows,
            )
            for li, (tx, ty) in row_targets.items():
                if li in targets:
                    angle, _ax, _ay = targets[li]
                    targets[li] = (angle, tx, ty)
                else:
                    targets[li] = (None, tx, ty)
        return targets, row_targets

    _align_targets, _row_targets = _refresh_align_targets()

    # Polygon cache for courtyard collision - persists across iterations.
    # Rebuild thresholds are TIGHT (20µm/0.02°): a stale body polygon snaps
    # the contact winner discretely when it refreshes, which reads as force
    # flip-flop at the sample rate. Small thresholds keep the refresh jumps
    # below what the normal blending slews out invisibly.
    poly_cache: Dict[str, dict] = {}
    cache_rebuild_threshold_mm = 0.02
    cache_rebuild_threshold_rad = math.radians(0.02)

    # Shared force-evaluation context (static caches + region bounds).
    # Build region polygons list and fp_uuid -> region mapping for the board wall
    region_polygons = []
    fp_uuid_to_region = {}
    if model.board_regions:
        for ridx, reg in enumerate(model.board_regions):
            # Convert BoardRegion polygon to shapely Polygon
            from shapely.geometry import Polygon as ShapelyPolygon
            if reg.polygon:
                region_polygons.append(ShapelyPolygon([(p.x_mm, p.y_mm) for p in reg.polygon]))
            else:
                region_polygons.append(ShapelyPolygon())
    # Map each footprint in this region to its region index
    for fp_uuid, ridx in model.footprint_region.items():
        if ridx == region_idx:
            fp_uuid_to_region[fp_uuid] = ridx

    from ..board_model.labels import fp_side as _fp_side

    fctx = ForceContext(
        fp_uuids=fp_uuids,
        fp_local_to_rows=fp_local_to_rows,
        fp_movable_arr=fp_movable_arr,
        pad_to_fp_local=pad_to_fp_local,
        poly_cache=poly_cache,
        cache_rebuild_threshold_mm=cache_rebuild_threshold_mm,
        cache_rebuild_threshold_rad=cache_rebuild_threshold_rad,
        pad_movable=pad_movable,
        region_polygons=region_polygons,
        fp_uuid_to_region=fp_uuid_to_region,
        cy_cache=cy_cache,
        pad_charged=np.array(
            [p.net_name is not None and not p.net_name.startswith(DUMMY_NET_PREFIX) for p in region_pads], dtype=bool
        ),
    )
    # Per-pad side info for the label orbit (same-side Coulomb only):
    # SMD pads repel same-side labels; THT pads span the board and repel
    # both faces. Stored on the context (not the kernel signature) so the
    # pad kernel stays untouched. Unknown sides fail closed (repel).
    try:
        _pad_side = []
        _pad_tht = []
        for _i, _pad in enumerate(region_pads):
            try:
                _tht = bool(_pad.is_through_hole)
            except Exception:
                _tht = False
            _pad_tht.append(_tht)
            try:
                _li2 = region_pad_to_fp_idx[_i]
                _fp2 = model.footprints[_li2] if _li2 >= 0 else None
                _pad_side.append(_fp_side(_fp2.layer) if _fp2 is not None else "")
            except Exception:
                _pad_side.append("")
        fctx.pad_side = _pad_side
        fctx.pad_is_tht = _pad_tht
    except Exception:
        pass

    # SI integrator state: per-pad velocities (m/s) and adaptive timestep (s).
    _vel = np.zeros((len(region_pads), 2), dtype=np.float64)
    _dt = float(params.dt_s)
    _prev_ke: Optional[float] = None
    _prev_part_ke: Optional[np.ndarray] = None
    # Guard heat (leaky trigger counter): isolated transients recover the
    # timestep almost immediately, but a chronic hopper that trips the
    # guard every few dozen iterations must NOT regrow back to full stride
    # between slams — that equilibrium of violence never settles. Heat
    # decays ~1%/iter (~100-iter memory); regrow runs only while cool.
    _guard_heat = 0.0

    # Orbit-mode label nodes (always on): each label is one extra
    # integrated node in the tail rows of positions/_vel (indices >= n_pads)
    # with its derived ink mass. The pad-indexed force kernel never sees
    # them (called on [:n_pads] slices); label spring + contact forces are
    # computed separately in the loop below. Only movable, in-region,
    # labeled real footprints orbit — locked parents keep welded labels.
    # Home is the parent's pad centroid: the spring pulls the label
    # toward its own part, and the copper shoves hold it out, so it
    # settles against the parent's edge, clear of copper and visible
    # after assembly. The free-float zone around home is small, so a
    # label parked far away in empty space feels the pull and comes in.
    # Clearance 0 welds labels at filed spots: no rows, so the whole
    # label path below (forces, eject, commit) is a no-op.

    from ..board_model import label_board_pose
    from ..board_model.labels import label_disc_radii_mm
    from ..board_model.labels import label_ink_mass_kg

    lab_rows: List[int] = []
    lab_parent_li: List[int] = []
    lab_uuid: List[str] = []
    lab_text: List[str] = []
    lab_size: List[Tuple[float, float]] = []
    lab_local_angle: List[float] = []
    lab_home_local: List[Tuple[float, float]] = []
    lab_anchor_home: List[Tuple[float, float]] = []
    lab_orbit_mm: List[Tuple[float, float]] = []
    lab_mass_list: List[float] = []
    _lab_vel = np.zeros((0, 2), dtype=np.float64)
    _lab_damp_c = np.zeros(0, dtype=np.float64)
    _lab_fric_N = np.zeros(0, dtype=np.float64)
    lab_anchor_prev: Optional[np.ndarray] = None
    _labels_live = params.label_clearance_m > 0.0
    for _fp in model.footprints:
        if not _labels_live:
            break  # welded: filed spots stand, no rows built below
        if _fp.label is None or not _fp.uuid:
            continue
        if not freeze_bodies and not fp_movable.get(_fp.uuid, False):
            continue
        if model.footprint_region.get(_fp.uuid) != region_idx:
            continue
        if _fp.uuid not in region_fp_uuid_to_pad_indices:
            continue
        if movable_uuids is not None and _fp.uuid not in movable_uuids:
            continue
        _pose = label_board_pose(_fp)
        if _pose is None:
            continue
        _li = fp_uuid_to_local_idx.get(_fp.uuid)
        if _li is None:
            continue
        # Home is the parent's pad centroid, i.e. (0, 0) in the
        # centroid frame: rotation-invariant, so live re-posing is exact
        # with no angle involved. Nodes still start on their filed spots;
        # the spring fetches them home and contact owns the rest spot.
        lab_rows.append(n_pads + len(lab_rows))
        lab_parent_li.append(_li)
        lab_uuid.append(_fp.uuid)
        lab_text.append(_fp.label.text)
        lab_size.append(_fp.label.size_mm)
        lab_local_angle.append(_fp.label.local_angle_deg)
        lab_home_local.append((0.0, 0.0))
        # Clamp ellipse sized per label: parent body half-extents (pad
        # centroid to the courtyard outline, footprint-local axes) + text
        # extent + margin, each floored at the orbit reach — a stick
        # grows room only along its length, so the clamp hugs the flanks
        # instead of parking the label past the ends. Rotation-invariant:
        # extents are computed once in the filed local frame and the
        # clamp rotates them by the parent's live angle.
        _hx = _hy = 0.0
        try:
            _pad_xy = [
                (float(_p.position.x_mm), float(_p.position.y_mm))
                for _p in (_fp.pads or ())
            ]
            if _pad_xy and (_fp.courtyard or ()):
                _fcc = _to_local(
                    sum(_x for _x, _ in _pad_xy) / len(_pad_xy),
                    sum(_y for _, _y in _pad_xy) / len(_pad_xy),
                    float(_fp.x_mm), float(_fp.y_mm),
                    float(_fp.angle_deg), _fp.layer,
                )
                for _seg in (_fp.courtyard or ()):
                    for _pt in _seg:
                        _lp = _to_local(
                            float(_pt.x_mm), float(_pt.y_mm),
                            float(_fp.x_mm), float(_fp.y_mm),
                            float(_fp.angle_deg), _fp.layer,
                        )
                        _hx = max(_hx, abs(_lp.x_mm - _fcc.x_mm))
                        _hy = max(_hy, abs(_lp.y_mm - _fcc.y_mm))
        except (TypeError, ValueError, AttributeError):
            _hx = _hy = 0.0
        lab_orbit_mm.append(label_disc_radii_mm(
            _fp.label.text, _fp.label.size_mm, _hx, _hy,
            _label_orbit_radius_mm(params)))
        lab_anchor_home.append((float(_pose[0]), float(_pose[1])))
        lab_mass_list.append(
            label_ink_mass_kg(
                _fp.label.text, _fp.label.size_mm,
                floor_kg=params.mass_floor_kg,
            )
        )

    if lab_rows:
        _lab_init = np.array(lab_anchor_home, dtype=np.float64)
        positions = np.vstack([positions, _lab_init])
        prev_positions = positions.copy()
        _vel = np.vstack([_vel, np.zeros((len(lab_rows), 2))])
        pad_mass_kg = np.concatenate([
            pad_mass_kg,
            np.maximum(
                np.array(lab_mass_list, dtype=np.float64),
                _fallback_mass_kg,
            ),
        ])
        lab_anchor_prev = _lab_init.copy()
        _lab_vel = np.zeros((len(lab_rows), 2), dtype=np.float64)
        # Mass-consistent damping/friction: the shared viscous decay
        # 1/(1+c*dt/m) and the friction deadband assume part-scale
        # masses — at ink mass they would pin labels absolutely
        # (decay ~1e-5/step, tether forces far below friction_N).
        # Scale both by m_label/m_ref (heaviest pad) so labels share
        # the parts' decay timescale and freeze threshold relatively.
        # Contact/edge/Coulomb forces get the same ratio inside
        # _orbit_label_forces (same acceleration field as parts, no
        # ink-mass bounce); the tether is inherently mass-proportional.
        _ref_mass = max(float(np.max(pad_mass_kg[:n_pads])), 1e-12)
        _lab_scale = np.maximum(
            np.array(lab_mass_list, dtype=np.float64),
            _fallback_mass_kg,
        ) / _ref_mass
        _lab_damp_c = np.full(len(lab_rows), params.damping_Ns_m) * _lab_scale
        _lab_fric_N = params.friction_N * _lab_scale
    lab_rows_arr = np.array(lab_rows, dtype=int)
    lab_movable = np.ones(len(lab_rows), dtype=bool)
    all_movable = np.concatenate([pad_movable, lab_movable])

    # Initial forces predict the NEXT step from the committed board positions.
    # (Tail label rows are invisible to the pad-indexed kernel.)
    initial_force, initial_components = _compute_total_force(
        positions[:n_pads], len(region_pads), pad_movable,
        params, has_net_edges, src_idx, dst_idx, edge_weights,
        ghost_attractions,
        edge_sides=edge_sides,
        return_components=True,
        ctx=fctx,
        pad_velocities=_vel[:n_pads],
        align_targets=_align_targets,
        align_ref_axes=_align_ref_axes,
    )

    # Trajectory frames (opt-in motion viz)
    _frame_stride = max(1, int(frame_stride or 1))
    _frame_fps: List[Tuple[Footprint, list]] = []
    if record_frames:
        for _fp in model.footprints:
            if not _fp.uuid or _fp.locked:
                continue
            if model.footprint_region.get(_fp.uuid) != region_idx:
                continue
            if movable_uuids is not None and _fp.uuid not in movable_uuids:
                continue
            _pi = region_fp_uuid_to_pad_indices.get(_fp.uuid)
            if not _pi:
                continue
            _frame_fps.append((_fp, list(_pi)))

    # Label slide lookup: uuid -> index into the lab_* tail-row lists.
    # Built once; empty when labels are welded (clearance 0) or absent.
    _lab_idx_by_uuid: Dict[str, int] = {
        _u: _k for _k, _u in enumerate(lab_uuid)
    }

    def _capture_frame(pos: np.ndarray) -> Dict[str, Tuple[float, ...]]:
        frame: Dict[str, Tuple[float, ...]] = {}
        for _fp, _pi in _frame_fps:
            try:
                _nx, _ny, _na = _compute_footprint_pose_from_pads(
                    _fp, pos, _pi, region_global_pad_idx_to_local
                )
            except Exception:
                continue
            _dx = _nx - _fp.x_mm
            _dy = _ny - _fp.y_mm
            _da = (_na - _fp.angle_deg + 180) % 360 - 180
            # Label slide around its home point (board mm): label node
            # minus the parent-carried anchor. Zero when the part has no
            # orbiting label row. Same stride/merge/thin as the part move —
            # no second frame list.
            _ldx, _ldy = 0.0, 0.0
            try:
                _lk = _lab_idx_by_uuid.get(_fp.uuid)
                if _lk is not None:
                    _lrow = lab_rows[_lk]
                    _anchor, _ = _posed_label_anchor(
                        pos, np.asarray(_pi),
                        (cy_cache.get(_fp.uuid, {}) or {}).get("orig_pos"),
                        lab_home_local[_lk], lab_anchor_home[_lk],
                        _fp.angle_deg,
                    )
                    _node = pos[_lrow]
                    _ldx = float(_node[0]) - float(_anchor[0])
                    _ldy = float(_node[1]) - float(_anchor[1])
                    if not (math.isfinite(_ldx) and math.isfinite(_ldy)):
                        _ldx, _ldy = 0.0, 0.0
            except Exception:
                _ldx, _ldy = 0.0, 0.0
            frame[_fp.uuid] = (
                round(float(_dx), FRAME_XY_DECIMALS),
                round(float(_dy), FRAME_XY_DECIMALS),
                round(float(_da), FRAME_ANGLE_DECIMALS),
                round(float(_ldx), FRAME_XY_DECIMALS),
                round(float(_ldy), FRAME_XY_DECIMALS),
            )
        return frame

    def _capture_force_frame(pos: np.ndarray) -> Dict[str, Dict[str, Tuple[float, float]]]:
        force, components = _compute_total_force(
            pos[:n_pads], len(region_pads), pad_movable,
            params, has_net_edges, src_idx, dst_idx, edge_weights,
            ghost_attractions,
            edge_sides=edge_sides,
            return_components=True,
            ctx=fctx,
            pad_velocities=_vel[:n_pads],
            align_targets=_align_targets,
            align_ref_axes=_align_ref_axes,
            align_committed_angles=_committed_angles,
        )
        force_frame: Dict[str, Dict[str, Tuple[float, float]]] = {}
        for _fp, _pi in _frame_fps:
            if _fp.uuid not in region_fp_uuid_to_pad_indices:
                continue
            pad_indices = region_fp_uuid_to_pad_indices[_fp.uuid]
            if not pad_indices:
                continue
            comp: Dict[str, Tuple[float, float]] = {}
            for cause, arr in components.items():
                s = arr[pad_indices].sum(axis=0)
                if bool(np.all(np.isfinite(s))):
                    comp[cause] = (float(s[0]), float(s[1]))
            if comp:
                force_frame[_fp.uuid] = _round_force_components(comp)
        return force_frame

    def _capture_label_sample(pos: np.ndarray, iteration: int) -> dict:
        """Stride-sampled label node + anchor snapshot for offline analysis.

        One entry per orbiting label uuid: ``(node_x, node_y, anchor_x,
        anchor_y, parent_angle_deg)`` in board mm/degrees, rounded like
        motion frames. The anchor is the parent-carried orbit home and the
        angle the parent's current board angle (same helpers as the force
        path), so offline code can derive home_dist, rim fraction, and —
        with the filed board — exact rigid-motion posing of copper for
        rect overlaps without re-fitting. Returns the sample dict
        (empty labels when no labels orbit).
        """
        _sample: Dict[str, list] = {}
        _cy = getattr(fctx, "cy_cache", {}) or {}
        for _k, _uuid in enumerate(lab_uuid):
            try:
                _li = lab_parent_li[_k]
                _rows = fp_local_to_rows[_li] \
                    if _li < len(fp_local_to_rows) else np.array([], dtype=int)
                _fp = fp_by_uuid.get(fp_uuids[_li] if _li < len(fp_uuids) else "")
                if _fp is None or len(_rows) == 0:
                    continue
                _entry = _cy.get(_uuid, {}) or {}
                _anchor, _parent_now = _posed_label_anchor(
                    pos, np.asarray(_rows), _entry.get("orig_pos"),
                    lab_home_local[_k], lab_anchor_home[_k], _fp.angle_deg,
                )
                _node = positions[lab_rows[_k]]
                _sample[_uuid] = [
                    round(float(_node[0]), FRAME_XY_DECIMALS),
                    round(float(_node[1]), FRAME_XY_DECIMALS),
                    round(float(_anchor[0]), FRAME_XY_DECIMALS),
                    round(float(_anchor[1]), FRAME_XY_DECIMALS),
                    round(float(_parent_now), FRAME_ANGLE_DECIMALS),
                ]
            except Exception:
                continue
        return {"iteration": iteration, "region": region_idx,
                "labels": _sample}

    _region_frames: List[Dict[str, Tuple[float, ...]]] = []
    _region_force_frames: List[Dict[str, Dict[str, Tuple[float, float]]]] = []
    if record_frames and _frame_fps:
        _region_frames.append(_capture_frame(positions))
        _region_force_frames.append(_capture_force_frame(positions))
        if _lab_samples is not None:
            _lab_samples.append(_capture_label_sample(positions, 0))

    # Rigid-body projection data (PBD): per movable multi-pad footprint.
    _proj_bodies: List[Tuple[np.ndarray, np.ndarray]] = []
    for _uuid, _movable in zip(fp_uuids, fp_movable_list):
        if not _movable:
            continue
        _brows = fp_pad_indices.get(_uuid)
        if _brows is None or len(_brows) < 2:
            continue
        _barr = np.asarray(_brows, dtype=int)
        _proj_bodies.append((_barr, positions[_barr].copy()))

    # Settle threshold for the convergence gate (newtons).
    force_settle_N = max(
        20.0 * params.friction_N,
        4.0 * params.ghost_k_N,
        1e-3 * max(params.wall_k_N, params.attraction_k_N),
    )
    # Energy-guard absolute floor: a fraction of the characteristic single-pad
    # kinetic energy (0.5*m*vmax^2). KE jumps below this are legitimate force
    # work or contact noise in stiff configurations, not instability — only
    # larger jumps justify halving the timestep.
    _ke_abs_increase_threshold = (
        0.3 * 0.5 * float(np.max(pad_mass_kg)) * float(params.vmax_m_s) ** 2
    )
    # Per-footprint pad map for the local energy guard below (built once;
    # region structure is fixed for the run). Ghost and immovable rows
    # map to -1 and never trip: only live bodies can hop walls.
    _ke_row_part = np.full(n_pads, -1, dtype=int)
    for _li, _rows in enumerate(fp_local_to_rows):
        if len(_rows) == 0 or not fp_movable_list[_li] or _li in _ghost_local:
            continue
        _ke_row_part[np.asarray(_rows, dtype=int)] = _li
    _ke_valid = _ke_row_part >= 0
    _ke_part_mass = np.bincount(
        _ke_row_part[_ke_valid],
        weights=pad_mass_kg[:n_pads][_ke_valid],
        minlength=len(fp_local_to_rows),
    )
    # Parts with no live pads can never trip (infinite floor); the live
    # floor is damping-aware (recomputed per step below): the implicit
    # viscous decay crushes kick velocities ~10-50x on milligram parts,
    # so an undamped vmax-scaled floor would sit orders of magnitude
    # above any measured slam.
    _ke_part_mapped = np.bincount(
        _ke_row_part[_ke_valid], minlength=len(fp_local_to_rows)) > 0
    stop_reason = "budget"
    residual_max_force_N = 0.0
    iteration = 0  # defined when max_iterations=0 (static probe: loop never runs)
    # Stall detection: window-averaged pose progress. Per-step displacement
    # never goes quiet under contact chatter — a part jittering in place
    # against a locked neighbor moves every step, so a consecutive-quiet
    # gate burns budget forever. Instead the mean pose over each stall
    # window is compared against the previous window's mean: a limit cycle
    # averages itself out (its center sits still) while real transit moves
    # the mean orders of magnitude more. A mean shift below
    # STALL_MEAN_EPS_MULT * convergence_eps_m stops the run as "stalled".
    # Slow creep still moves the mean, so only true standstills stop here.
    # stall_window=0 disables. The initial pose seeds the reference, so a
    # run that starts wedged stops after exactly one window.
    stall_mean_ref = positions[all_movable].copy()
    stall_acc = np.zeros_like(stall_mean_ref)
    stall_n = 0

    # In-loop unjam: bounded deterministic hops for parts truly trapped on
    # locked bodies. Two hooks share one per-part helper: (1) at each
    # full stall-window boundary, every movable whose own window-mean
    # centroid went quiet is offered a hop mid-run, so a lone trapped
    # part is rescued while the rest of the board is still settling
    # (the run would otherwise report budget and the trap would
    # persist); (2) at a loaded global stall verdict, a last-chance
    # pass before declaring stalled. Full-window cadence averages
    # limit-cycle chatter out (short windows are blind to it). A part
    # qualifies only when loaded (contact + pull above the settle bars)
    # AND geometrically overlapping a locked same-layer body (penetration
    # area, never halo proximity): halo standoffs and the board wall
    # never justify a hop. Per-part trips are capped (unjam_max_trips)
    # and the run total is capped (3x that), so a pathological board
    # burns budget instead of hopping forever. stall_window=0 disables
    # the verdict, the boundaries, and the hops with it.
    _unjam_on = bool(
        params.unjam_enabled
        and not freeze_bodies
        and params.stall_window > 0
        and params.unjam_max_trips > 0
        and params.unjam_hop_mm > 0.0
    )
    _unjam_contact_bar = 5.0 * force_settle_N
    _unjam_attr_bar = 1.0 * force_settle_N
    _unjam_trips_left: Dict[int, int] = {}
    _unjam_log: List[Tuple[str, float, float, int]] = []
    _unjam_total_left = 3 * int(params.unjam_max_trips)
    # Per-part stall trackers: window-mean centroid and its accumulator,
    # re-anchored at every window boundary exactly like the global
    # stall_mean_ref/stall_acc pair above.
    _unjam_pacc: Dict[int, np.ndarray] = {}
    _unjam_pref: Dict[int, np.ndarray] = {}
    if _unjam_on:
        for _li, _rows in enumerate(fp_local_to_rows):
            if len(_rows) == 0 or not fp_movable_list[_li]:
                continue
            _unjam_trips_left[_li] = int(params.unjam_max_trips)
            try:
                _c0 = np.asarray(positions[np.asarray(_rows)]).mean(axis=0)
            except (ValueError, TypeError, IndexError):
                continue
            if _c0.shape == (2,) and np.all(np.isfinite(_c0)):
                _unjam_pacc[_li] = np.zeros(2, dtype=np.float64)
                _unjam_pref[_li] = np.array(_c0, dtype=np.float64)

    def _unjam_site_score(_poly, _dx, _dy, _layer, _self_uuid) -> Tuple[float, float]:
        """Locked overlap area + wall depth at a candidate landing.

        Returns (overlap_mm2, wall_mm); (inf, inf) when the landing
        cannot be judged — a hop must never fly blind, so judge
        failures veto. Wall mirrors the legality audit (covers = clean,
        disjoint = gap distance, straddling = worst outside-vertex depth
        to the region ring); with no region concept (virtual mode) the
        wall leg is 0, matching the force kernel and the audit.
        """
        from shapely.affinity import translate as _translate
        try:
            _moved = _translate(_poly, xoff=float(_dx), yoff=float(_dy))
        except Exception:
            return (math.inf, math.inf)
        _ov = 0.0
        try:
            for _oi, _ouuid in enumerate(fp_uuids):
                if _ouuid == _self_uuid:
                    continue
                if _oi >= len(fp_movable_list) or fp_movable_list[_oi]:
                    continue
                _ofp = fp_by_uuid.get(_ouuid)
                if _ofp is None or not getattr(_ofp, "locked", False):
                    continue
                if (getattr(_ofp, "layer", "") or "") != _layer:
                    continue
                _opoly = (fctx.poly_cache.get(_ouuid, {}) or {}).get("body_poly")
                if _opoly is None or getattr(_opoly, "is_empty", True):
                    continue
                if _moved.disjoint(_opoly):
                    continue
                _inter = _moved.intersection(_opoly)
                if not _inter.is_empty:
                    _ov += float(_inter.area)
        except Exception:
            return (math.inf, math.inf)
        _wall = 0.0
        try:
            _ridx = (fctx.fp_uuid_to_region or {}).get(_self_uuid)
            _rpolys = getattr(fctx, "region_polygons", []) or []
            if (_ridx is not None and 0 <= _ridx < len(_rpolys)
                    and not _moved.is_empty):
                _rpoly = _rpolys[_ridx]
                if not _rpoly.is_empty and not _rpoly.covers(_moved):
                    _rb = getattr(fctx, "region_boundaries", []) or []
                    _ring = _rb[_ridx] if _ridx < len(_rb) else None
                    if _ring is None or getattr(_ring, "is_empty", True):
                        return (_ov, math.inf)
                    if _moved.disjoint(_rpoly):
                        _wall = float(_moved.distance(_rpoly))
                    else:
                        from shapely import contains as _shp_contains
                        from shapely import distance as _shp_dist
                        from shapely import points as _shp_pts
                        _coords = np.asarray(_moved.exterior.coords, dtype=np.float64)
                        _pts = _shp_pts(_coords)
                        _outside = ~np.asarray(
                            _shp_contains(_rpoly, _pts), dtype=bool)
                        if _outside.any():
                            _d = np.asarray(
                                _shp_dist(_pts[_outside], _ring), dtype=np.float64)
                            _finite = _d[np.isfinite(_d)]
                            if _finite.size:
                                _wall = float(_finite.max())
        except Exception:
            return (math.inf, math.inf)
        return (_ov, _wall)

    def _unjam_try_hops(_comps, only=None) -> int:
        """Hop every locked-trapped movable once; return the hop count.

        Evaluated with the current-step forces: a part qualifies when its
        contact + pull loads clear the settle bars and its body truly
        overlaps a locked same-layer body. Both escape sides
        (blocker-perp, pull-biased first, plus half a blocker step out)
        are candidate landings scored by locked overlap + wall depth; the
        first landing that grows neither wins, otherwise the part stays
        put (vetoed hops consume no trips). The wall law still vets the
        landing next step. Hops translate pads rigidly and zero velocity.
        ``only`` optionally restricts the pass to a set of local part
        indices (the boundary hook passes the parts whose own window
        mean went quiet; the stall-verdict hook passes None for all).
        Returns 0 when nothing qualifies or caps are spent.
        """
        nonlocal _unjam_total_left
        if not _unjam_on or _comps is None or _unjam_total_left <= 0:
            return 0
        try:
            _cy = _comps.get("courtyard")
            _tg = _comps.get("tangential")
            _at = _comps.get("attraction")
            _gh = _comps.get("ghost")
        except AttributeError:
            return 0
        _contacts = getattr(fctx, "last_contact", {}) or {}
        _hopped = 0
        for _li, _rows in enumerate(fp_local_to_rows):
            if _unjam_total_left <= 0:
                break
            if only is not None and _li not in only:
                continue
            if len(_rows) == 0 or not fp_movable_list[_li]:
                continue
            if _unjam_trips_left.get(_li, 0) <= 0:
                continue
            try:
                _cvec = (
                    np.asarray(_cy[np.asarray(_rows)]).sum(axis=0)
                    if _cy is not None else np.zeros(2)
                )
                _tvec = (
                    np.asarray(_tg[np.asarray(_rows)]).sum(axis=0)
                    if _tg is not None else np.zeros(2)
                )
                _avec = (
                    np.asarray(_at[np.asarray(_rows)]).sum(axis=0)
                    if _at is not None else np.zeros(2)
                )
                _gvec = (
                    np.asarray(_gh[np.asarray(_rows)]).sum(axis=0)
                    if _gh is not None else np.zeros(2)
                )
            except (ValueError, TypeError, IndexError):
                continue
            _contact_mag = float(np.linalg.norm(_cvec + _tvec))
            _pull_mag = float(np.linalg.norm(_avec + _gvec))
            if not (
                math.isfinite(_contact_mag)
                and math.isfinite(_pull_mag)
                and _contact_mag > _unjam_contact_bar
                and _pull_mag > _unjam_attr_bar
            ):
                continue
            # Immovable-blocker proof: true geometric overlap (area,
            # not halo proximity) with a locked same-layer body.
            # Opposing blockers (a vise) cancel in a sum, so the escape
            # reads the single normal most opposing the pull instead.
            _uuid = fp_uuids[_li] if _li < len(fp_uuids) else ""
            _my_layer = getattr(fp_by_uuid.get(_uuid), "layer", "") or ""
            _mine = None
            try:
                _mine = (fctx.poly_cache.get(_uuid, {}) or {}).get("body_poly")
            except (AttributeError, TypeError):
                _mine = None
            _normals: List[Tuple[float, float]] = []
            if _mine is not None and not getattr(_mine, "is_empty", True):
                for (_a, _b), (_nx, _ny) in list(_contacts.items()):
                    try:
                        _nn = math.hypot(float(_nx), float(_ny))
                    except (ValueError, TypeError):
                        continue
                    if not math.isfinite(_nn) or _nn <= 1e-12:
                        continue
                    _ux, _uy = float(_nx) / _nn, float(_ny) / _nn
                    if _a == _li:
                        _other = _b
                        _vec = (_ux, _uy)
                    elif _b == _li:
                        _other = _a
                        _vec = (-_ux, -_uy)
                    else:
                        continue
                    if _other < 0 or _other >= len(fp_movable_list):
                        continue
                    if fp_movable_list[_other]:
                        continue
                    if _other >= len(fp_uuids):
                        continue
                    _ouuid = fp_uuids[_other]
                    _ofp = fp_by_uuid.get(_ouuid)
                    if _ofp is None or not getattr(_ofp, "locked", False):
                        continue
                    if (getattr(_ofp, "layer", "") or "") != _my_layer:
                        continue
                    try:
                        _opoly = (fctx.poly_cache.get(_ouuid, {}) or {}).get("body_poly")
                        if _opoly is None or getattr(_opoly, "is_empty", True):
                            continue
                        if not _mine.intersects(_opoly):
                            continue
                        _inter = _mine.intersection(_opoly)
                        if _inter.is_empty or float(_inter.area) <= 1e-6:
                            continue
                    except Exception:
                        continue
                    _normals.append(_vec)
            if not _normals:
                # Loaded but no locked overlap: movable-movable wedge,
                # halo graze, or wall lean — leave for honest stalled.
                continue
            _ax, _ay = float(_avec[0] + _gvec[0]), float(_avec[1] + _gvec[1])
            _anorm = math.hypot(_ax, _ay)
            if _anorm > 1e-12:
                _ax, _ay = _ax / _anorm, _ay / _anorm
            else:
                _ax, _ay = 0.0, 0.0
            # Most-opposing normal owns the escape: a vise reads
            # either jaw, a single blocker reads itself.
            _bux, _buy = _normals[0]
            if _anorm > 1e-12 and len(_normals) > 1:
                _best = None
                for (_cx, _cy) in _normals:
                    _d = _cx * _ax + _cy * _ay
                    if _best is None or _d < _best:
                        _best = _d
                        _bux, _buy = _cx, _cy
            if _anorm <= 1e-12:
                _ax, _ay = -_bux, -_buy
            # Escape candidates: blocker-perp to either side (pull-biased
            # first), each plus half a blocker step out. Every landing is
            # scored (locked overlap + wall depth) and the hop is vetoed
            # unless the best landing grows neither: a hop must never
            # trade a locked overlap for a wall violation (sweeps: D5
            # hopped out of a jack overlap and landed past the wall).
            _trip_idx = int(params.unjam_max_trips) - int(_unjam_trips_left.get(_li, 1))
            _scale = 2.0 if _trip_idx >= 2 else 1.0
            _hop = float(params.unjam_hop_mm) * _scale
            _px, _py = -_buy, _bux
            _dot = _px * _ax + _py * _ay
            _sides = (1.0, -1.0) if _dot >= 0.0 else (-1.0, 1.0)
            try:
                _cur_ov, _cur_wall = _unjam_site_score(
                    _mine, 0.0, 0.0, _my_layer, _uuid)
            except Exception:
                continue
            if not (math.isfinite(_cur_ov) and math.isfinite(_cur_wall)):
                continue
            _best = None
            for _sgn in _sides:
                _hx, _hy = _px * _sgn + 0.5 * _bux, _py * _sgn + 0.5 * _buy
                _hn = math.hypot(_hx, _hy)
                if not math.isfinite(_hn) or _hn <= 1e-9:
                    continue
                _cdx, _cdy = _hx / _hn * _hop, _hy / _hn * _hop
                try:
                    _new_ov, _new_wall = _unjam_site_score(
                        _mine, _cdx, _cdy, _my_layer, _uuid)
                except Exception:
                    continue
                if not (math.isfinite(_new_ov) and math.isfinite(_new_wall)):
                    continue
                if (_new_ov <= _cur_ov + 1e-9
                        and _new_wall <= max(params.wall_tolerance_mm, _cur_wall) + 1e-9):
                    _best = (_cdx, _cdy)
                    break
            if _best is None:
                # No landing improves on the current pose: stay put.
                # Vetoed hops consume no trips; the next window retries
                # from wherever the dynamics carried the part.
                continue
            _dx, _dy = _best
            try:
                positions[np.asarray(_rows), 0] += _dx
                positions[np.asarray(_rows), 1] += _dy
                _vel[np.asarray(_rows), :] = 0.0
            except (ValueError, TypeError, IndexError):
                continue
            _unjam_log.append((_uuid, round(float(_dx), 6), round(float(_dy), 6), int(_trip_idx)))
            _unjam_trips_left[_li] = int(_unjam_trips_left.get(_li, 1)) - 1
            _unjam_total_left -= 1
            _hopped += 1
        return _hopped

    for iteration in range(params.max_iterations):
        # Consensus refresh: quasi-static targets that track drift.
        if align_active and iteration > 0 and iteration % ALIGN_RECOMPUTE_ITERS == 0:
            _align_targets, _row_targets = _refresh_align_targets(
                _align_targets, _row_targets)
        # Update context with current velocities for tangential assist
        # (pad-indexed kernel: tail label rows stay invisible).
        fctx.pad_velocities = _vel[:n_pads]
        force, _comps = _compute_total_force(
            positions[:n_pads], len(region_pads), pad_movable,
            params, has_net_edges, src_idx, dst_idx, edge_weights,
            ghost_attractions,
            edge_sides=edge_sides,
            return_components=bool(_unjam_on and not freeze_bodies),
            ctx=fctx,
            pad_velocities=_vel[:n_pads],
            align_targets=_align_targets,
            align_ref_axes=_align_ref_axes,
            align_committed_angles=_committed_angles,
        )

        # --- debug: per-iteration snapshot of positions + raw forces ---
        if _dbg_iters is not None:
            _snap = {"iteration": iteration, "dt_s": float(_dt),
                     "footprints": {}}
            for fi, uuid in enumerate(fp_uuids):
                if not fp_movable_list[fi]:
                    continue
                _rows = fp_local_to_rows[fi]
                if _rows is None or len(_rows) == 0:
                    continue
                _pos = positions[_rows]
                _frc = force[_rows]
                _snap["footprints"][uuid] = {
                    "pad_positions": [[float(x), float(y)] for x, y in _pos],
                    "pad_forces": [[float(fx), float(fy)] for fx, fy in _frc],
                    "net_force": [float(_frc.sum(axis=0)[0]), float(_frc.sum(axis=0)[1])],
                }
            _dbg_iters.append(_snap)

        # Rigid-aware net force per footprint (pads summed, not per-pad
        # max). Pads of one rigid body routinely carry large canceling
        # contact loads (wall on the contact pads vs attraction spread
        # over all pads); per-pad max then never settles even at a true
        # rigid equilibrium and every contact rest runs to budget. Net
        # force vanishes exactly when the body has nothing left to obey.
        # (Persistent torque still moves pads — the freeze below checks
        # rim-equivalent torque too, and the displacement gate covers
        # rotation.)
        _fp_nets: List[float] = []
        _fp_rim: List[float] = []
        for _rows, _mov in zip(fp_local_to_rows, fp_movable_list):
            if len(_rows) == 0:
                _fp_nets.append(0.0)
                _fp_rim.append(0.0)
                continue
            _f = force[_rows]
            _net = float(np.linalg.norm(_f.sum(axis=0)))
            _fp_nets.append(_net)
            _rel = positions[_rows] - positions[_rows].mean(axis=0)
            _lever = float(np.max(np.linalg.norm(_rel, axis=1)))
            if _lever > 0:
                _torque = abs(float((_rel[:, 0] * _f[:, 1]
                                     - _rel[:, 1] * _f[:, 0]).sum()))
                _fp_rim.append(_torque / _lever)
            else:
                _fp_rim.append(0.0)

        # Dry friction: freeze a whole footprint whose net force AND
        # rim-equivalent torque sit below the freeze bar — a body
        # pressed into a wall (big canceling per-pad loads, ~zero net)
        # rests instead of chattering. The bar is 20*friction_N: the
        # ghost/wall legs of force_settle_N stay out, so a part still
        # under real load (wall shove, ghost tension) never freezes.
        # friction_N=0 disables (bar 0, net is never below it).
        # Re-evaluated from live forces every step, so a shoved part
        # unfreezes on its own. Frozen bodies also lose velocity.
        # Dry friction: freeze a whole footprint whose net force AND
        # rim-equivalent torque sit below the freeze bar — a body
        # pressed into a wall (big canceling per-pad loads, ~zero net)
        # rests instead of chattering. The bar is 20*friction_N: the
        # ghost/wall legs of force_settle_N stay out, so a part still
        # under real load (wall shove, ghost tension) never freezes.
        # friction_N=0 disables (bar 0, net is never below it).
        # Re-evaluated from live forces every step, so a shoved part
        # unfreezes on its own. Frozen bodies also lose velocity.
        _freeze_bar_N = 20.0 * params.friction_N
        _frozen = np.zeros(len(region_pads), dtype=bool)
        for _rows, _net, _rim in zip(fp_local_to_rows, _fp_nets, _fp_rim):
            if (len(_rows) and _net < _freeze_bar_N
                    and _rim < _freeze_bar_N):
                force[_rows] = 0.0
                _frozen[_rows] = True
        force[~pad_movable] = 0.0
        _frozen[~pad_movable] = True

        # Orbit-mode label state: exact carry + relative orbit velocity.
        # Labels ride their parent's anchor displacement exactly (zero
        # lag by construction); only the orbit OFFSET integrates forces.
        # _lab_vel is the offset velocity (labels never join the shared
        # momentum blend — offset dynamics stay overdamped and settle).
        _lab_frozen = np.zeros(len(lab_rows), dtype=bool)
        # (Forces integrate after the carry below, at carried positions.)

        if pad_movable.any():
            # Residual for the convergence gate: max net force over movable
            # footprints, computed above (post-freeze, so frozen bodies
            # read exactly zero).
            _res = 0.0
            for _net, _mov in zip(_fp_nets, fp_movable_list):
                if not _mov:
                    continue
                _res = max(_res, _net)
            residual_max_force_N = _res
        else:
            residual_max_force_N = 0.0

        # Semi-implicit Euler for pads: v += (F/m) dt, with implicit-Euler
        # viscous decay v *= 1/(1 + c*dt/m), then a speed ceiling. Pads
        # only — labels integrate their offset velocity separately below,
        # after the exact carry (carrying by velocity would double-count
        # the anchor motion: once via _vel drift, once via the carry).
        _pvel = _vel[:n_pads]
        _accel = force / pad_mass_kg[:n_pads, None]
        _pvel[pad_movable] += _accel[pad_movable] * _dt
        _pdecay = 1.0 / (1.0 + params.damping_Ns_m * _dt / pad_mass_kg[:n_pads])
        _pvel *= _pdecay[:, None]
        _pvel[_frozen] = 0.0
        _speed = np.linalg.norm(_pvel, axis=1, keepdims=True)
        _vcap = params.vmax_m_s / np.maximum(_speed, 1e-12)
        np.minimum(_vcap, 1.0, out=_vcap)
        _pvel *= _vcap
        _pvel[~pad_movable] = 0.0

        # Drift in meters, applied to the millimeter-native positions.
        _old_positions = positions.copy()
        positions[:n_pads][pad_movable] += _pvel[pad_movable] * _dt * 1000.0
        positions = np.nan_to_num(positions, nan=0.0, posinf=0.0, neginf=0.0)
        if lab_rows:
            _clamp_labels_to_radius(
                positions, lab_rows_arr, lab_parent_li,
                lab_anchor_home, lab_home_local, fp_uuids, fp_local_to_rows,
                fp_by_uuid, fctx, params, lab_orbit_mm,
            )

        # Rigid projection + rigid-step clamp (pads only; label rows are
        # carried exactly below instead of projected).
        _project_rigid_poses(positions, _proj_bodies)
        _clamp_rigid_step(
            positions, _old_positions, _proj_bodies, pad_movable,
            cap_mm=params.vmax_m_s * _dt * 1000.0,
            max_rot_rad=math.radians(10.0),
        )
        # Label motion splits by phase. While bodies move the loop is only
        # a seed generator: each label rides its parent's centroid
        # translation (one pad-cloud mean per parent, no rigid fits, no
        # forces, no shapely) and the geometric finish at the end decides
        # the rest spot. The full orbit — spring, contact, Coulomb,
        # friction, clamp — runs only in settle (frozen bodies), where
        # precision matters. Offsets are recomputed from the final pose
        # at writeback, so rotation lag during motion corrupts nothing.
        if lab_rows and not freeze_bodies:
            _cen = {}
            for _k, _li in enumerate(lab_parent_li):
                if _li in _cen:
                    continue
                _rows = (fp_local_to_rows[_li]
                         if _li < len(fp_local_to_rows)
                         else np.array([], dtype=int))
                if len(_rows) == 0:
                    _cen[_li] = None
                    continue
                try:
                    _cen[_li] = np.asarray(positions[np.asarray(_rows)]).mean(axis=0)
                except (ValueError, TypeError, IndexError):
                    _cen[_li] = None
            _anchor_now = np.array([
                _cen[_li] if _cen.get(_li) is not None else lab_anchor_home[_k]
                for _k, _li in enumerate(lab_parent_li)
            ], dtype=np.float64)
            positions[lab_rows_arr] += _anchor_now - lab_anchor_prev
            lab_anchor_prev = _anchor_now
        # Exact carry: the posed anchor moved with the parent's
        # projection, so translate each label node by the anchor's
        # own displacement. The tether then governs only the orbit
        # offset — labels can never lag behind a moving parent.
        if lab_rows and freeze_bodies:
            _anchor_now, _ = _posed_label_anchors(
                positions, lab_parent_li, lab_anchor_home, lab_home_local,
                fp_uuids, fp_local_to_rows, fp_by_uuid, fctx,
            )
            positions[lab_rows_arr] += _anchor_now - lab_anchor_prev
            lab_anchor_prev = _anchor_now
            # Orbit forces at the carried positions: tether spring +
            # label-vs-body contact, integrated into the offset velocity
            # with mass-consistent decay (same timescale as parts) and
            # the shared speed ceiling.
            _lab_force = _orbit_label_forces(
                positions, n_pads, lab_rows_arr,
                lab_parent_li, lab_uuid, lab_text, lab_size,
                lab_local_angle, lab_anchor_home, lab_home_local,
                lab_mass_list,
                fp_uuids, fp_local_to_rows, fp_by_uuid,
                fctx, params, iteration,
                lab_ref_mass_kg=_ref_mass,
            )
            _lab_frozen = np.zeros(len(lab_rows), dtype=bool)
            if params.friction_N > 0:
                _lab_frozen = (
                    np.linalg.norm(_lab_force, axis=1) < _lab_fric_N
                )
                _lab_force[_lab_frozen] = 0.0
            _lab_accel = _lab_force / np.maximum(
                np.array(lab_mass_list, dtype=np.float64), 1e-12
            )[:, None]
            _lab_vel += _lab_accel * _dt
            _lab_vel *= (1.0 / (1.0 + _lab_damp_c * _dt / np.maximum(
                np.array(lab_mass_list, dtype=np.float64), 1e-12
            )))[:, None]
            _lab_vel[_lab_frozen] = 0.0
            _lab_speed = np.linalg.norm(_lab_vel, axis=1, keepdims=True)
            _lab_vcap = params.vmax_m_s / np.maximum(_lab_speed, 1e-12)
            np.minimum(_lab_vcap, 1.0, out=_lab_vcap)
            _lab_vel *= _lab_vcap
            positions[lab_rows_arr] += _lab_vel * _dt * 1000.0
            positions = np.nan_to_num(positions, nan=0.0, posinf=0.0, neginf=0.0)
            _clamp_labels_to_radius(
                positions, lab_rows_arr, lab_parent_li,
                lab_anchor_home, lab_home_local, fp_uuids, fp_local_to_rows,
                fp_by_uuid, fctx, params, lab_orbit_mm,
            )
        # Re-derive velocity from the actual projected displacement so the
        # projection can't inject phantom energy into the guard below.
        # Blend with old velocity (momentum_alpha) for momentum persistence.
        # Labels are diagnostic here (their dynamics live in _lab_vel):
        # total displacement velocity, no momentum blend, so the offset
        # dynamics stay overdamped and settle onto the tether.
        if _dt > 0:
            vel_from_disp = (
                (positions[:n_pads] - _old_positions[:n_pads]) * 1e-3 / _dt)
            alpha = float(params.momentum_alpha)
            _pvel[pad_movable] = alpha * _pvel[pad_movable] + (1.0 - alpha) * vel_from_disp[pad_movable]
            _vel[lab_rows_arr] = (
                (positions[lab_rows_arr] - _old_positions[lab_rows_arr]) * 1e-3 / _dt)
        _vel[:n_pads][_frozen] = 0.0
        _vel[~all_movable] = 0.0

        # Adaptive-dt energy guard: bleed and slow down on significant
        # kinetic-energy jumps, regrow otherwise. Orbit labels join the
        # budget through all_movable (their ink mass is tiny, so only a
        # true instability trips the guard).
        _ke = 0.5 * float(np.sum(
            pad_mass_kg[all_movable, None]
            * _vel[all_movable] * _vel[all_movable]))
        # Per-footprint jumps trip the guard too: the global sum dilutes
        # one light part's wall-slam below the m_max-scaled floor, so a
        # lone hopper can ping-pong wall-to-wall at full stride forever
        # without tripping it. Each live part is gated against its own
        # mass-scaled floor with the same relative jump rule; labels keep
        # the global treatment. The floor is damping-aware (viscous decay
        # crushes kick velocities on milligram parts, so an undamped
        # vmax-scaled floor would sit far above any measured slam).
        _part_ke = np.bincount(
            _ke_row_part[_ke_valid],
            weights=(0.5 * pad_mass_kg[:n_pads][_ke_valid]
                     * (_vel[:n_pads][_ke_valid, 0] ** 2
                        + _vel[:n_pads][_ke_valid, 1] ** 2)),
            minlength=len(fp_local_to_rows),
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            _ke_atten = 1.0 / (
                1.0 + params.damping_Ns_m * _dt
                / np.maximum(_ke_part_mass, 1e-30))
        _ke_floor_now = np.where(
            _ke_part_mapped,
            0.3 * 0.5 * _ke_part_mass
            * (params.vmax_m_s * _ke_atten) ** 2,
            np.inf,
        )
        _global_jump = _prev_ke is not None and bool(_ke_jump_exceeds(
            _ke, _prev_ke, _ke_abs_increase_threshold))
        _local_jump = _prev_part_ke is not None and bool(np.any(
            _ke_jump_exceeds(_part_ke, _prev_part_ke, _ke_floor_now)))
        _dt, _guard_heat = _guard_dt_update(
            _dt, float(params.dt_min_s), float(params.dt_max_s),
            _guard_heat, bool(_global_jump or _local_jump))
        if _global_jump or _local_jump:
            _vel *= 0.5
        _prev_ke = _ke
        _prev_part_ke = _part_ke

        if record_frames and _frame_fps and ((iteration + 1) % _frame_stride == 0):
            _frame = _capture_frame(positions)
            _region_frames.append(_frame)
            _region_force_frames.append(_capture_force_frame(positions))
            if _lab_samples is not None:
                _lab_samples.append(
                    _capture_label_sample(positions, iteration + 1))

        # Convergence check: max pad displacement AND residual forces below threshold.
        max_disp = float(np.max(np.linalg.norm(positions - prev_positions, axis=1))) * 1e-3
        if max_disp < params.convergence_eps_m and residual_max_force_N < force_settle_N:
            stop_reason = "converged"
            break

        # Stall check: no NET progress of the window-averaged pose over a
        # full stall window means the run sits in place with unserved
        # forces (wedged, or chattering with no resolvable drift) —
        # converged can't fire (forces remain), but burning budget changes
        # nothing. The mean (not endpoints, not per-step quiet) is what
        # oscillates out: endpoint comparison is phase-luck on a limit
        # cycle, and per-step quiet never arrives under chatter. Slow creep
        # still moves the mean, so only true standstills stop here.
        # stall_window=0 disables.
        if params.stall_window > 0:
            stall_acc += positions[all_movable]
            stall_n += 1
            if _unjam_on and _comps is not None:
                for _li in list(_unjam_pacc.keys()):
                    _rows = fp_local_to_rows[_li]
                    try:
                        _c = np.asarray(positions[np.asarray(_rows)]).mean(axis=0)
                    except (ValueError, TypeError, IndexError):
                        continue
                    if _c.shape == (2,) and np.all(np.isfinite(_c)):
                        _unjam_pacc[_li] = _unjam_pacc[_li] + _c
            if stall_n >= params.stall_window:
                # Per-part boundary eval (unjam): parts whose own
                # window-mean went quiet are offered a hop mid-run, so a
                # lone trap is rescued while the rest of the board is
                # still settling. Parts still in transit re-anchor below
                # and are left alone.
                if (_unjam_on and _comps is not None
                        and _unjam_total_left > 0):
                    _quiet: set = set()
                    for _qi in list(_unjam_pacc.keys()):
                        if _unjam_trips_left.get(_qi, 0) <= 0:
                            continue
                        try:
                            _qmean = _unjam_pacc[_qi] / stall_n
                        except (ValueError, TypeError, ZeroDivisionError):
                            continue
                        _qref = _unjam_pref.get(_qi)
                        _qshift_m = (
                            float(np.linalg.norm(_qmean - _qref)) * 1e-3
                            if _qref is not None and _qref.shape == (2,)
                            else float("inf")
                        )
                        if (math.isfinite(_qshift_m)
                                and _qshift_m < STALL_MEAN_EPS_MULT * params.convergence_eps_m):
                            _quiet.add(_qi)
                    if _quiet and _unjam_try_hops(_comps, only=_quiet) > 0:
                        # Hops fired: re-anchor every tracked part to its
                        # post-hop pose and open a fresh global verdict
                        # instead of stopping.
                        for _qi in list(_unjam_pacc.keys()):
                            _qrows = fp_local_to_rows[_qi]
                            try:
                                _qc = np.asarray(
                                    positions[np.asarray(_qrows)]
                                ).mean(axis=0)
                            except (ValueError, TypeError, IndexError):
                                continue
                            if _qc.shape == (2,) and np.all(np.isfinite(_qc)):
                                _unjam_pref[_qi] = np.array(_qc, dtype=np.float64)
                            _unjam_pacc[_qi] = np.zeros(2, dtype=np.float64)
                        stall_mean_ref = positions[all_movable].copy()
                        stall_acc[:] = 0.0
                        stall_n = 0
                        continue
                    # No hop: re-anchor tracked parts to their window
                    # means for the next window, mirroring the global
                    # ref update below.
                    for _qi in list(_unjam_pacc.keys()):
                        try:
                            _qmean = _unjam_pacc[_qi] / stall_n
                        except (ValueError, TypeError, ZeroDivisionError):
                            continue
                        if _qmean.shape == (2,) and np.all(np.isfinite(_qmean)):
                            _unjam_pref[_qi] = np.array(_qmean, dtype=np.float64)
                        _unjam_pacc[_qi] = np.zeros(2, dtype=np.float64)
                stall_mean = stall_acc / stall_n
                if stall_mean.shape[0]:
                    stall_shift_m = float(np.max(np.linalg.norm(
                        stall_mean - stall_mean_ref, axis=1))) * 1e-3
                else:
                    stall_shift_m = 0.0
                if stall_shift_m < STALL_MEAN_EPS_MULT * params.convergence_eps_m:
                    # A dead window mean with quiet residual is a settle,
                    # not a wedge: limit-cycle chatter averages itself out
                    # while real tension would keep forces up. Report the
                    # honest reason — downstream callers treat stalled
                    # like budget, never like converged.
                    if (stall_shift_m < params.convergence_eps_m
                            and residual_max_force_N < force_settle_N):
                        stop_reason = "converged"
                        break
                    # Loaded stall: before giving up, offer each
                    # locked-trapped part one hop (bounded, deterministic, logged
                    # in _unjam_log) and continue on a fresh verdict
                    # instead of stopping. Hops land under wall vetting
                    # next step; caps spent means honest stalled.
                    if _unjam_try_hops(_comps) > 0:
                        stall_mean_ref = positions[all_movable].copy()
                        stall_acc[:] = 0.0
                        stall_n = 0
                        continue
                    stop_reason = "stalled"
                    break
                stall_mean_ref = stall_mean
                stall_acc[:] = 0.0
                stall_n = 0

        prev_positions = positions.copy()

    # Final de-penetration pass: eject residual overlaps the penalty wall
    # law equilibrated against (force balance, not zero overlap). Skipped
    # for static probes (max_iterations=0 must report, never move) and
    # when the wall response itself is disabled (wall_k_N/halo == 0):
    # geometric ejection is the wall law made positional, so walls-off
    # configurations must stay untouched.
    _depen_moved = False
    if (params.max_iterations > 0 and params.wall_k_N > 0.0
            and params.wall_halo_m > 0.0):
        _depen_moved = _depenetrate_positions(
            positions, pad_movable, fp_uuids, fp_movable_list,
            fp_local_to_rows, fp_by_uuid, _proj_bodies,
            debug_sink=_dbg_depen,
        )
        if _depen_moved:
            _vel[:] = 0.0

    # Compute footprint deltas from final pad positions
    deltas: Dict[str, Tuple[float, float, float]] = {}
    final_max_disp = 0.0
    footprint_forces: Dict[str, Tuple[float, float]] = {}
    footprint_components: Dict[str, Dict[str, Tuple[float, float]]] = {}

    final_force, final_components = _compute_total_force(
        positions[:n_pads], len(region_pads), pad_movable,
        params, has_net_edges, src_idx, dst_idx, edge_weights,
        ghost_attractions,
        edge_sides=edge_sides,
        return_components=True,
        ctx=fctx,
        pad_velocities=_vel[:n_pads],
        align_targets=_align_targets,
        align_ref_axes=_align_ref_axes,
    )

    # (The final exact re-seat at the Kabsch-fitted parent pose happens
    # in label extraction below, covering de-penetration ejects too.)
    label_deltas: Dict[str, Tuple[float, float]] = {}
    new_poses: Dict[str, Tuple[float, float, float]] = {}
    # Labels the finish depenetration could not clean: (uuid, text,
    # overlap_area_mm2) per still-dirty label, surfaced in the proposal.
    _label_residuals: List[Tuple[str, str, float]] = []

    for fp in model.footprints:
        if model.footprint_region.get(fp.uuid) != region_idx:
            continue
        if not fp.uuid or fp.locked:
            continue
        if movable_uuids is not None and fp.uuid not in movable_uuids:
            continue
        if fp.uuid not in region_fp_uuid_to_pad_indices:
            continue

        pad_indices = region_fp_uuid_to_pad_indices[fp.uuid]
        new_x, new_y, new_angle = _compute_footprint_pose_from_pads(
            fp, positions, pad_indices, region_global_pad_idx_to_local
        )

        dx = new_x - fp.x_mm
        dy = new_y - fp.y_mm
        da = new_angle - fp.angle_deg
        da = (da + 180) % 360 - 180

        if math.hypot(dx, dy) > 1e-9 or abs(da) > 1e-9:
            deltas[fp.uuid] = (dx, dy, da)
            final_max_disp = max(final_max_disp, math.hypot(dx, dy))
        new_poses[fp.uuid] = (new_x, new_y, new_angle)

        if pad_indices:
            fp_force = final_force[pad_indices].sum(axis=0)
            footprint_forces[fp.uuid] = (float(fp_force[0]), float(fp_force[1]))
            comp: Dict[str, Tuple[float, float]] = {}
            for cause, arr in final_components.items():
                s = arr[pad_indices].sum(axis=0)
                if bool(np.all(np.isfinite(s))):
                    comp[cause] = (float(s[0]), float(s[1]))
            footprint_components[fp.uuid] = comp

    if _depen_moved:
        # Positions changed geometrically after the dynamics loop stopped,
        # so the loop's residual is stale: re-read net per-footprint force
        # at the ejected pose (same rigid-aware definition as the loop).
        _res = 0.0
        for _rows, _mov in zip(fp_local_to_rows, fp_movable_list):
            if not _mov or len(_rows) == 0:
                continue
            _res = max(
                _res,
                float(np.linalg.norm(final_force[_rows].sum(axis=0))),
            )
        residual_max_force_N = _res

    # End-of-loop label homes, computed once: the parent centroids the
    # loop clamp used, so the depenetrate seeding/push and the writeback
    # clamp all share one center. Parents don't move past this point.
    # Lives outside the depen gate below: the writeback clamp needs it
    # whenever labels exist, even with walls off or clearance welded.
    _lab_anchor_end, _lab_angle_end = _posed_label_anchors(
        positions, lab_parent_li, lab_anchor_home, lab_home_local,
        fp_uuids, fp_local_to_rows, fp_by_uuid, fctx,
    ) if lab_uuid else (np.zeros((0, 2), dtype=np.float64),
                        np.zeros(0, dtype=np.float64))

    # Label de-penetration: the same geometric eject the parts pass gives
    # wedged courtyards, applied to the labels' bare-text bodies. Walls-off
    # configurations skip it exactly like the parts pass, and zero orbit
    # clearance welds labels exactly like the orbit forces; bodies are
    # static (one-way invariant holds here too).
    if (lab_rows and params.max_iterations > 0 and params.wall_k_N > 0.0
            and params.wall_halo_m > 0.0 and params.label_clearance_m > 0.0):
        try:
            _edge_poly = Polygon(
                [(p.x_mm, p.y_mm) for p in region.polygon]
            ) if region.polygon else None
            if _edge_poly is not None and _edge_poly.is_empty:
                _edge_poly = None
        except Exception:
            _edge_poly = None
        # One shared build: bodies, copper, and posed silk serve the parts
        # eject, the label eject + search sweeps, and the hygiene seed
        # below (frozen phase — nothing moves past this point).
        _posed: PosedGeometry = build_finish_geometry(
            model, positions, fp_uuids, fp_local_to_rows, fp_by_uuid,
            region_pad_to_fp_idx, region_pads, new_poses,
        )
        _lab_spec_rows: List[int] = []
        _lab_specs: List = []
        _lab_spec_radii: List[Tuple[float, float]] = []
        # Search seed: the centroid anchor sits inside the parent's own
        # copper by construction, so the clean-spot search finds the
        # nearest clean in-ellipse spot up front and hands it to the
        # depenetrator as a starting candidate. The clamp/search frame
        # itself never moves — it stays on the parent centroid, so the
        # ellipse cannot drift off the part when home is deeply buried.
        # Best effort: any failure leaves no seed and the spiral starts
        # from home.
        for _k, _uuid in enumerate(lab_uuid):
            try:
                _pose = new_poses.get(_uuid)
                _lfp = fp_by_uuid.get(_uuid)
                if _pose is None or _lfp is None:
                    continue
                # Parent centroid — same anchor the loop clamp and spring used.
                _anchor = (float(_lab_anchor_end[_k][0]),
                           float(_lab_anchor_end[_k][1]))
                # Per-label ellipse: body half-extents + text extent so the
                # search always includes clear space beside big parts.
                _fb = _label_orbit_radius_mm(params)
                _hy_radius = lab_orbit_mm[_k] \
                    if _k < len(lab_orbit_mm) else (_fb, _fb)
                try:
                    _hy_win = max(float(_hy_radius[0]), float(_hy_radius[1]))
                except (TypeError, ValueError, IndexError):
                    _hy_win = _fb
                try:
                    _pang = float(_pose[2])
                except (TypeError, ValueError, IndexError):
                    _pang = 0.0
                _ang = snap_label_angle(label_board_angle(lab_local_angle[_k], _pose[2]))
                _seed = None
                if params.label_clearance_m > 0.0:
                    try:
                        # Bare text: hygiene seeds the finish, and the
                        # finish scores true ink overlap (halo is loop-only).
                        # Side-aware like the finish: opposite-face bodies,
                        # copper, and silk sit behind the board.
                        _rect0 = label_rect_poly(
                            lab_text[_k], float(_anchor[0]),
                            float(_anchor[1]), _ang, lab_size[_k],
                            0.0)
                        _lside0 = _fp_side(_lfp.layer)
                        if _lside0 in ("F", "B"):
                            _obs: List = [
                                _o for _bu, _o in _posed.bodies.items()
                                if _bu != _uuid and (
                                    _fp_side((_posed.layers or {}).get(_bu, ""))
                                    not in ("F", "B")
                                    or _fp_side((_posed.layers or {}).get(_bu, ""))
                                    == _lside0)
                            ]
                            _cside = list(getattr(
                                _posed, "copper_sides", []) or [])
                            for _ci, _co in enumerate(_posed.copper):
                                _cs0 = _cside[_ci] if _ci < len(_cside) else ""
                                if _cs0 in ("F", "B", "T", "") and (
                                        _cs0 in ("", "T") or _cs0 == _lside0):
                                    _obs.append(_co)
                        else:
                            _obs: List = [
                                _o for _bu, _o in _posed.bodies.items()
                                if _bu != _uuid
                            ]
                            _obs.extend(_posed.copper)
                        try:
                            _minx, _miny, _maxx, _maxy = _rect0.bounds
                            _hd = 0.5 * math.hypot(_maxx - _minx, _maxy - _miny)
                        except Exception:
                            _hd = 2.0
                        _obs.extend(_nearby_silk_obstacles(
                            _anchor, _hy_win + _hd + 0.5, _posed.silk,
                            side=_lside0 if _lside0 in ("F", "B") else None))
                        _first, _best, _best_area, _cur = _find_spot(
                            _rect0, _obs, _anchor, _hy_win,
                            cover_poly=_edge_poly,
                            inside=label_ellipse_inside(_anchor, _hy_radius, _pang))
                        _spot = _first
                        if _spot is None and _best is not None \
                                and _best_area < _cur - 1e-9:
                            _spot = _best
                        if _spot is not None and (
                                abs(_spot[0] - _anchor[0]) > 1e-9
                                or abs(_spot[1] - _anchor[1]) > 1e-9):
                            _seed = (float(_spot[0]), float(_spot[1]))
                    except (ValueError, TypeError, AttributeError, IndexError):
                        pass
                _lab_spec_rows.append(lab_rows[_k])
                _lab_specs.append((
                    _uuid, lab_text[_k], lab_size[_k], _ang, _anchor, _uuid,
                    _pang, _seed,
                ))
                _lab_spec_radii.append(_hy_radius)
            except (TypeError, ValueError, IndexError):
                continue
        if _lab_specs:
            try:
                if _depenetrate_labels(
                    positions, _lab_spec_rows, _lab_specs,
                    _posed,
                    _edge_poly, _lab_spec_radii,
                    residuals=_label_residuals,
                ):
                    _vel[:] = 0.0
            except (ValueError, TypeError, AttributeError, IndexError):
                pass

    # Orbit-mode label offsets: final node board position expressed in the
    # parent's FINAL local frame, minus the filed local (the stage
    # input's frame of reference). The clamp anchor is the shared
    # end-of-loop parent centroid, so the final sample pair is consistent
    # to fp precision — the clamp is a backstop, not a second opinion.

    for k, uuid in enumerate(lab_uuid):
        pose = new_poses.get(uuid)
        fp = fp_by_uuid.get(uuid)
        if pose is None or fp is None:
            continue
        if k >= len(_lab_anchor_end):
            continue
        _fb = _label_orbit_radius_mm(params)
        cap_mm = lab_orbit_mm[k] if k < len(lab_orbit_mm) else (_fb, _fb)
        anchor_b = (float(_lab_anchor_end[k][0]),
                    float(_lab_anchor_end[k][1]))
        node = positions[lab_rows[k]]
        try:
            _pang = float(pose[2])
        except (TypeError, ValueError, IndexError):
            _pang = 0.0
        cx, cy = clamp_orbit_radius(
            (float(node[0]), float(node[1])), anchor_b, cap_mm, _pang,
        )
        positions[lab_rows[k], 0] = cx
        positions[lab_rows[k], 1] = cy
        try:
            local = _to_local(cx, cy, pose[0], pose[1], pose[2], fp.layer)
        except (TypeError, ValueError, IndexError):
            continue
        # Sidecar delta is measured against the FILED local (the file's
        # frame of reference). Labels rest against their parents now, so
        # any label the spring fetched reports honestly here.
        try:
            ffx, ffy = float(fp.label.local_x_mm), float(fp.label.local_y_mm)
        except (TypeError, ValueError, AttributeError):
            continue
        if math.hypot(local.x_mm - ffx, local.y_mm - ffy) > 1e-9:
            label_deltas[uuid] = (local.x_mm - ffx, local.y_mm - ffy)

    if record_frames and _frame_fps:
        _final_frame = _capture_frame(positions)
        _final_force_frame = _capture_force_frame(positions)
        if not _region_frames or _region_frames[-1] != _final_frame:
            _region_frames.append(_final_frame)
            _region_force_frames.append(_final_force_frame)
        if _lab_samples is not None:
            _lab_samples.append(
                _capture_label_sample(positions, iteration + 1))

    return RegionSimResult(
        deltas=deltas,
        forces=footprint_forces,
        iterations=iteration + 1,
        components=footprint_components,
        frames=_region_frames,
        force_frames=_region_force_frames,
        stop_reason=stop_reason,
        residual_max_force_N=residual_max_force_N,
        debug={"per_iteration": _dbg_iters or [], "depen": _dbg_depen or [],
               "label_samples": _lab_samples or []},
        depen_moved=_depen_moved,
        label_deltas=label_deltas,
        unjam_log=_unjam_log,
        label_residuals=_label_residuals,
    )
