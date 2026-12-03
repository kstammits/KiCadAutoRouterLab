"""Attempt-order strategies for route_nets.

Pure functions over the caller-supplied net list. The engine never
reorders by net class: power/ground priority is the caller's
composition (the GUI passes power/ground at the top of ``net_names``;
``netlist`` respects the list verbatim). Strategies only permute what
they are given.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Sequence

from ..board_model.model import BoardModel


def _net_bbox_area_mm2(model: BoardModel, net_name: str) -> float:
    """Area of the terminal bounding box (mm^2, 0 for < 2 placed pads)."""
    by_ref = {}
    for fp in model.footprints:
        by_ref.setdefault(fp.ref, fp)
    xs: List[float] = []
    ys: List[float] = []
    for conn in model.nets.get(net_name, ()):
        fp = by_ref.get(conn.ref)
        if fp is None:
            continue
        for pad in fp.pads:
            if pad.number == conn.pad_number:
                xs.append(pad.position.x_mm)
                ys.append(pad.position.y_mm)
                break
    if len(xs) < 2:
        return 0.0
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def order_netlist(model: BoardModel, nets: Sequence[str]) -> List[str]:
    """Identity: attempt the caller's list verbatim."""
    return list(nets)


def order_smallest_bbox(model: BoardModel, nets: Sequence[str]) -> List[str]:
    """Stable sort by terminal-bounding-box area (ties by name).

    Compact local nets claim breakout room before sprawling ones;
    the caller decides which nets participate (e.g. signals only).
    """
    areas = {n: _net_bbox_area_mm2(model, n) for n in nets}
    return sorted(nets, key=lambda n: (areas[n], n))


STRATEGIES: Dict[str, Callable[[BoardModel, Sequence[str]], List[str]]] = {
    "netlist": order_netlist,
    "smallest_bbox": order_smallest_bbox,
}


def order_nets(
    model: BoardModel, net_names: Sequence[str], strategy: str
) -> List[str]:
    """Attempt order for ``net_names`` under ``strategy`` (loud on unknown)."""
    try:
        fn = STRATEGIES[strategy]
    except KeyError:
        raise ValueError(
            f"unknown route_order {strategy!r} "
            f"(known: {sorted(STRATEGIES)})"
        ) from None
    return fn(model, net_names)
