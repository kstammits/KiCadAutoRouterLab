"""Power nets in placement: fanout-scaled attraction + decap handling.

Power nets in ``_build_net_edges_pad_level`` get attraction edges
proportional to fanout instead of being excluded wholesale; otherwise a
decoupling cap (both pads on power/GND) feels only Coulomb repulsion and
wanders away from its IC.

- signal nets: weight 1.0 (unchanged);
- power nets: weight power_scale / (fanout - 1) per edge (bounded total
  pull per pad, no global collapse);
- ground nets: excluded, except decap-incident edges (decap GND-side
  exception), which ride at the same fanout-scaled rate;
- decap_link scales only the supplemental symmetric local decap-chip
  links, never the global rail clique, so the chip link overpowers
  rail fanout.

Boards mirror tests/test_placement_forces.py conventions (valid
head-to-tail courtyard rects via helpers.make_fp, virtual single region).
"""

import math

import numpy as np
import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.board_model import (
    NetClass,
    is_ground_net,
    is_power_net,
    is_power_net_effective,
    resolve_track_width_mm,
    seed_power_nets_from_netclasses,
)
from kicad_autorouter.placement import (
    PlacementParams,
    _build_net_edges_pad_level,
    _collect_pad_nodes,
    _find_decap_chip_links,
    _find_decap_pad_indices,
    run_placement,
)
from kicad_autorouter.routing.power import identify_power_nets

from .helpers import make_board, make_fp
from .test_pour import _board as _pour_board


def _board(fps):
    return make_board(fps, edge=60.0)


def _decap_board():
    """IC at x=0 + decap at x=30 sharing VCC/GND. Weak Coulomb (kr=1)
    so the constant-magnitude attraction dominates; friction off so even
    the powerless control's ~0.004 drift is observable."""
    u1 = make_fp("U1", "uuid-u1", 0.0, 0.0, ("VCC", "GND"),
                 hw=0.25, hh=0.25)
    c1 = make_fp("C1", "uuid-c1", 30.0, 0.0, ("VCC", "GND"),
                 hw=0.25, hh=0.25)
    return _board([u1, c1])


def _decap_params(**kw):
    base = dict(
        max_iterations=1,
        convergence_eps_m=1e-15,
        repulsion_k_N_m2=1e-09,
        attraction_k_N=5e-05,
            wall_k_N=1e-15,

            # SI rename: friction_threshold_mm (displacement deadband) is
            # now friction_N (force deadband); 0.0 still disables it.
            friction_N=0.0,
        )
    base.update(kw)
    return PlacementParams(**base)


@pytest.mark.physics
class TestPowerBehavior:
    """Emergent behavior: rails pull weakly, decaps hug their IC."""

    def test_shared_rail_does_not_collapse(self):
        """Six pads on one rail settle at a finite spread (fanout scaling).

        Without the 1/(fanout-1) term each pad would feel 5x ka pulling it
        into the pile; scaled, the total per pad is ~ka and Coulomb holds
        a finite star open.
        """
        fps = [
            make_fp(f"U{i}", f"uuid-u{i}", x, 0.0, ("VCC",),
                    hw=0.25, hh=0.25)
            for i, x in enumerate((-25.0, -15.0, -5.0, 5.0, 15.0, 25.0))
        ]
        model = _board(fps)
        prop = run_placement(model, _decap_params(max_iterations=30))
        xs = [fp.x_mm + prop.deltas.get(fp.uuid, (0.0, 0.0, 0.0))[0]
              for fp in model.footprints]
        initial_diameter = 50.0
        assert max(xs) - min(xs) > 0.5 * initial_diameter, (
            f"rail star collapsed: {xs}"
        )

    def test_decap_step_toward_ic(self):
        """The reported bug: a far decap's first step heads to its IC.

        Single-step pin (not a settling run): long-horizon settling of
        this toy geometry is repulsion drift, so the spec pins only the
        first step. The isolated pair drifts monotonically apart under rigid
        projection. The force field is: attraction (-0.4, 0) toward the IC
        dominates Coulomb repulsion here.
        """
        prop = run_placement(_decap_board(), _decap_params())
        assert "uuid-c1" in prop.deltas
        dx, _, _ = prop.deltas["uuid-c1"]
        assert dx < 0.0, f"decap must step toward IC (dx<0), got {dx}"
        fx, _ = prop.forces["uuid-c1"]
        assert fx < 0.0
        ax, _ = prop.force_components["uuid-c1"]["attraction"]
        # SI newtons: far cap (30mm) is unassigned, so 2 unboosted global
        # one-sided edges x ka=5e-5 and no local links.
        assert ax == pytest.approx(-0.0001), (
            f"far decap attraction must be 2 global edges x ka=5e-5, got {ax}"
        )

    def test_global_edges_one_sided_when_unassigned(self):
        """Distant decaps keep one-sided global pull and spare the chip.

        At 30mm the cap is past the link range, so the IC side stays
        silent; close caps gain symmetric local links (covered below).
        """
        prop = run_placement(_decap_board(), _decap_params())
        ax, _ = prop.force_components["uuid-c1"]["attraction"]
        assert ax < 0.0
        assert prop.force_components["uuid-u1"]["attraction"] == (0.0, 0.0)

    def test_decap_drifts_without_power(self):
        """Control at identical gains: powerless decap feels zero
        attraction and its step points away (repulsion only). The pair
        sits 10mm apart so the repulsion is above the tail-cutoff floor;
        at 30mm the sub-5e-6 N far field is intentionally zeroed."""
        u1 = make_fp("U1", "uuid-u1", 0.0, 0.0, ("VCC", "GND"),
                     hw=0.25, hh=0.25)
        c1 = make_fp("C1", "uuid-c1", 10.0, 0.0, ("VCC", "GND"),
                     hw=0.25, hh=0.25)
        prop = run_placement(
            _board([u1, c1]),
            _decap_params(include_power_nets=False, decap_link=0.0),
        )
        assert "uuid-c1" in prop.deltas
        dx, _, _ = prop.deltas["uuid-c1"]
        assert dx > 0.0, f"powerless decap must drift away (dx>0), got {dx}"
        assert prop.force_components["uuid-c1"]["attraction"] == (0.0, 0.0)

    def test_power_weaker_than_signal(self):
        """Same geometry: a power pair attracts less hard than a signal pair."""

        def pair_pull(net):
            fa = make_fp("A", "uuid-a", 0.0, 0.0, (net,), hw=0.25, hh=0.25)
            fb = make_fp("B", "uuid-b", 10.0, 0.0, (net,), hw=0.25, hh=0.25)
            # Third footprint shares the net to raise fanout to 3.
            fc = make_fp("C3", "uuid-c", 10.0, 20.0, (net,), hw=0.25, hh=0.25)
            prop = run_placement(_board([fa, fb, fc]), _decap_params())
            dx, _, _ = prop.deltas["uuid-b"]
            return -dx  # pull toward A is negative dx

        assert pair_pull("VCC") < pair_pull("N1")


# ---------------------------------------------------------------------------
# User-controlled power membership: effective classifier + width unity.
#
# (Moved from test_power_membership.py: keyword defaults unchanged with an
# empty override set; marked nets join power everywhere — order, width,
# decap detection; KiCad power-named classes seed the set on load.)


def _power_model(extra_nets=("VCC", "GND", "MOTOR_A", "N1")):
    fps = [make_fp("U1", "uuid-u1", 0.0, 0.0, extra_nets[:2]),
           make_fp("M1", "uuid-m1", 20.0, 0.0, extra_nets[2:])]
    from kicad_autorouter.board_model import NetConnection
    model = _pour_board(fps=fps)
    return model.__class__(
        **{**model.__dict__, "nets": {n: (NetConnection("U1", "1"),) for n in extra_nets}}
    )


@pytest.mark.unit
class TestEffectiveClassifier:

    def test_override_marks(self):
        assert is_power_net_effective("MOTOR_A", {"MOTOR_A"})
        assert not is_power_net_effective("N1", {"MOTOR_A"})

    def test_identify_split(self):
        power, ground, signal = identify_power_nets(_power_model())
        assert power == ["VCC"] and ground == ["GND"]
        assert set(signal) == {"MOTOR_A", "N1"}
        power, _, signal = identify_power_nets(_power_model(), {"MOTOR_A"})
        assert set(power) == {"VCC", "MOTOR_A"} and signal == ["N1"]


@pytest.mark.unit
class TestWidthUnity:
    def test_marked_net_gets_power_width(self):
        assert resolve_track_width_mm("MOTOR_A", extra_power={"MOTOR_A"}) == 0.5
        assert resolve_track_width_mm("MOTOR_A") == 0.25
        assert resolve_track_width_mm("VCC") == 0.5

    def test_ground_gets_power_width_without_membership(self):
        assert resolve_track_width_mm("GND") == 0.5
        assert resolve_track_width_mm("GROUND_PLANE") == 0.5
        # Width only: GND must not join the power family or claim priority.
        assert not is_power_net_effective("GND", set())
        assert is_ground_net("GND")

    def test_netclass_still_first(self):
        nc = NetClass(name="Skinny", trace_width_mm=0.3, nets=("MOTOR_A",))
        w = resolve_track_width_mm(
            "MOTOR_A", net_netclass={"MOTOR_A": "Skinny"},
            net_classes=(nc,), extra_power={"MOTOR_A"},
        )
        assert w == pytest.approx(0.3)

    def test_explicit_still_first(self):
        w = resolve_track_width_mm(
            "VCC", net_widths={"VCC": 1.0}, extra_power=set()
        )
        assert w == pytest.approx(1.0)


@pytest.mark.unit
class TestNetclassSeed:
    def test_power_named_class_seeds(self):
        model = _power_model()
        cls = NetClass(name="Power", trace_width_mm=0.8, nets=("MOTOR_A", "NOPE"))
        model = model.__class__(**{**model.__dict__, "net_classes": (cls,)})
        assert seed_power_nets_from_netclasses(model) == {"MOTOR_A"}

    def test_signal_named_class_ignored(self):
        model = _power_model()
        cls = NetClass(name="Signal", trace_width_mm=0.2, nets=("MOTOR_A",))
        model = model.__class__(**{**model.__dict__, "net_classes": (cls,)})
        assert seed_power_nets_from_netclasses(model) == set()
