"""In-loop unjam hops for parts trapped on locked bodies.

Behavioral suite: per-part stall tracking (full-window cadence, so
limit-cycle chatter cannot blind it) offers quiet trapped parts a hop
mid-run, and the stall verdict keeps a last-chance hook. A movable
that is loaded while truly overlapping a locked body takes one bounded
deterministic hop and the run continues; halo standoffs stay silent.
"""

import math
from dataclasses import replace

import pytest

pytestmark = pytest.mark.behavioral

from kicad_autorouter.board_model import NetConnection, apply_deltas
from kicad_autorouter.placement import PlacementParams, run_placement

from .helpers import make_board, make_fp

# Legalize-regime dynamics (mirrors scripts/place_board.py LEGALIZE): short
# halo so traps are real contact equilibria, not halo standoff art.
LEG = dict(
    attraction_k_N=0.004,
    wall_k_N=0.1,
    damping_Ns_m=0.12,
    dt_s=1e-3,
    vmax_m_s=1.0,
    friction_N=1e-6,
    wall_halo_m=0.0005,
    cross_layer_pin_halo_m=0.0007,
    wall_exponent=2.0,
    convergence_eps_m=2e-5,
)


def _run(model, unjam, iters=600):
    params = PlacementParams.from_dict(
        dict(LEG, max_iterations=iters, unjam_enabled=unjam)
    )
    return run_placement(model, params)


def _sealed_box_model():
    """Movable wedged in a locked box, pulled into the north wall.

    The box (jaws + back/front walls) leaves no translation that
    reduces overlap, so the dynamics sit stalled on a ~1 mm^2 locked
    overlap: the exact trap the hop exists for.
    """
    w = make_fp("W", "uuid-w", -2.1, 1.0, ("N9",), hw=1.0, hh=3.0,
                locked=True)
    e = make_fp("E", "uuid-e", 2.1, 1.0, ("N9",), hw=1.0, hh=3.0,
                locked=True)
    n = make_fp("N", "uuid-n", 0.0, 3.1, ("N9",), hw=3.1, hh=1.0,
                locked=True)
    s = make_fp("S", "uuid-s", 0.0, -1.1, ("N9",), hw=3.1, hh=1.0,
                locked=True)
    mover = make_fp("M", "uuid-m", 0.0, 0.9, ("N1",), hw=1.0, hh=1.0,
                    pad_dx=0.0)
    target = make_fp("T", "uuid-t", 0.0, 8.0, ("N1",), hw=1.0, hh=1.0,
                      pad_dx=0.0, locked=True)
    model = make_board([w, e, n, s, mover, target])
    return replace(
        model,
        nets={"N1": (NetConnection("M", "1"), NetConnection("T", "1")),
              "N9": ()},
    )


def test_unjam_escapes_locked_trap():
    """Sealed-box wedge: off stays stalled on locked overlap, on hops out."""
    off = _run(_sealed_box_model(), False)
    assert not off.legality_is_legal
    assert off.overlapping_pairs != ()
    assert list(getattr(off, "unjam_trips", ()) or []) == []

    on = _run(_sealed_box_model(), True)
    trips = list(getattr(on, "unjam_trips", ()) or ())
    assert trips, "trapped part must take at least one hop"
    for uuid, dx, dy, _trip in trips:
        assert uuid == "uuid-m"  # only the trapped mover hops
        assert math.hypot(dx, dy) <= 2.0 * 1.0 + 1e-9  # <= 2x hop scale
    # Locked bodies never move: no deltas keyed by locked uuids.
    for locked in ("uuid-w", "uuid-e", "uuid-n", "uuid-s", "uuid-t"):
        assert locked not in (on.deltas or {})
    assert on.legality_is_legal
    assert on.overlapping_pairs == ()


def test_unjam_deterministic():
    """Same board replays identically; every trip stays bounded."""
    first = _run(_sealed_box_model(), True)
    second = _run(_sealed_box_model(), True)
    assert first.deltas == second.deltas
    assert list(first.unjam_trips) == list(second.unjam_trips)
    for _u, dx, dy, _t in first.unjam_trips:
        assert math.hypot(dx, dy) <= 2.0 * 1.0 + 1e-9


def _mixed_board_model():
    """Sealed trap plus a free long-distance traveler.

    The traveler is still in transit at the budget, so the run reports
    budget (never stalls): the trap must be rescued by the mid-run
    boundary hook, not the stall verdict.
    """
    w = make_fp("W", "uuid-w", -2.1, 1.0, ("N9",), hw=1.0, hh=3.0,
                locked=True)
    e = make_fp("E", "uuid-e", 2.1, 1.0, ("N9",), hw=1.0, hh=3.0,
                locked=True)
    n = make_fp("N", "uuid-n", 0.0, 3.1, ("N9",), hw=3.1, hh=1.0,
                locked=True)
    s = make_fp("S", "uuid-s", 0.0, -1.1, ("N9",), hw=3.1, hh=1.0,
                locked=True)
    mover = make_fp("M", "uuid-m", 0.0, 0.9, ("N1",), hw=1.0, hh=1.0,
                    pad_dx=0.0)
    target = make_fp("T", "uuid-t", 0.0, 8.0, ("N1",), hw=1.0, hh=1.0,
                      pad_dx=0.0, locked=True)
    # Isolated traveler: 100 mm trek far from the box (out of repulsion
    # range), still moving when the budget runs out.
    free = make_fp("F", "uuid-f", -40.0, -30.0, ("N2",), hw=1.0, hh=1.0,
                   pad_dx=0.0)
    goal = make_fp("G", "uuid-g", 60.0, -30.0, ("N2",), hw=1.0, hh=1.0,
                   pad_dx=0.0, locked=True)
    model = make_board([w, e, n, s, mover, target, free, goal])
    return replace(
        model,
        nets={"N1": (NetConnection("M", "1"), NetConnection("T", "1")),
              "N2": (NetConnection("F", "1"), NetConnection("G", "1")),
              "N9": ()},
    )


def test_unjam_rescues_trap_during_budget_run():
    """One trapped part is hopped mid-run while the board never stalls."""
    off = _run(_mixed_board_model(), False, iters=1000)
    assert off.stop_reason == "budget"
    assert not off.legality_is_legal
    assert any("uuid-m" in pair for pair in off.overlapping_pairs)
    assert list(getattr(off, "unjam_trips", ()) or []) == []

    on = _run(_mixed_board_model(), True, iters=1000)
    assert on.stop_reason == "budget"
    trips = list(getattr(on, "unjam_trips", ()) or ())
    assert trips, "trapped part must hop before the budget runs out"
    for uuid, dx, dy, _trip in trips:
        assert uuid == "uuid-m"  # only the trapped mover hops
        assert math.hypot(dx, dy) <= 2.0 * 1.0 + 1e-9
    for locked in ("uuid-w", "uuid-e", "uuid-n", "uuid-s", "uuid-t",
                   "uuid-g"):
        assert locked not in (on.deltas or {})
    assert on.legality_is_legal
    assert on.overlapping_pairs == ()


def test_unjam_silent_on_halo_standoff():
    """Legal face standoff (no overlap) is not a trap: zero trips, untouched."""
    bar = make_fp("L", "uuid-l", 0.0, 0.0, ("N9",), hw=1.0, hh=2.5,
                  locked=True)
    mover = make_fp("M", "uuid-m", -3.0, 0.0, ("N1",), hw=1.0, hh=1.0,
                    pad_dx=0.0)
    target = make_fp("U", "uuid-u", 5.0, 0.0, ("N1",), hw=1.0, hh=1.0,
                     pad_dx=0.0, locked=True)
    model = make_board([bar, mover, target])
    model = replace(
        model,
        nets={"N1": (NetConnection("M", "1"), NetConnection("U", "1")),
              "N9": ()},
    )
    on = _run(model, True)
    off = _run(model, False)
    assert list(getattr(on, "unjam_trips", ()) or []) == []
    assert on.deltas == off.deltas


def test_unjam_quiet_on_clean_board():
    """No locked contact: unjam changes nothing, logs nothing."""
    a = make_fp("A", "uuid-a", -5.0, 0.0, ("N1",), hw=1.0, hh=1.0,
                pad_dx=0.0)
    b = make_fp("B", "uuid-b", 5.0, 0.0, ("N1",), hw=1.0, hh=1.0,
                pad_dx=0.0)
    model = make_board([a, b])
    model = replace(
        model,
        nets={"N1": (NetConnection("A", "1"), NetConnection("B", "1"))},
    )
    on = _run(model, True)
    off = _run(model, False)
    assert list(getattr(on, "unjam_trips", ()) or []) == []
    assert on.deltas == off.deltas


def test_unjam_params_round_trip_and_validate():
    """New knobs survive to_dict/from_dict; bad values rejected."""
    params = PlacementParams.from_dict(
        dict(LEG, unjam_enabled=True,
             unjam_hop_mm=1.0, unjam_max_trips=3)
    )
    assert params.unjam_enabled is True
    assert params.unjam_hop_mm == 1.0
    again = PlacementParams.from_dict(params.to_dict())
    assert again == params
    # Unknown keys still drop (UI partial POSTs).
    assert PlacementParams.from_dict(
        dict(params.to_dict(), bogus_key=1)).unjam_hop_mm == 1.0
    for bad in (
        dict(unjam_enabled="yes"),
        dict(unjam_hop_mm=-0.5),
        dict(unjam_max_trips=-1),
    ):
        with pytest.raises(ValueError):
            PlacementParams.from_dict(dict(params.to_dict(), **bad))
