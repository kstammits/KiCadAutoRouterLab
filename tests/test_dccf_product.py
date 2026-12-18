"""Full-board DCCF product flow on stock defaults — the generic-path gate.

tube111 is the tuning board (docs/reports/knob-exploration-tube111.md);
DCCF is the second real board and the app's genericity check: the placed
fixture exactly as shipped, stock RoutingParams, one full product flow —
the same call the server route jobs and the CLI run. The bar (Karl,
2026-12-17): every signal and rail net routes, shipped copper is
audit-clean, zero rests, and the terminal merge commits.

GND is the standing exclusion (pour-carried, cosmetic): its two-region
piecemeal splice trips the disconnect guard, which fails the net closed —
no GND track copper commits — rather than shipping disconnected copper.
Documented and deferred: docs/reports/copper-defect-inventory.md §4. If
a future change routes DCCF GND fully, this module breaks on purpose;
update the pin and move the artifact to fixed.

One module-scoped run (~14 min measured: 819 s, 2026-12-17) shared by
every test here.
"""

from pathlib import Path

import pytest

from kicad_autorouter.board_model import board_model
from kicad_autorouter.board_model.model import seed_power_nets_from_netclasses
from kicad_autorouter.io import copper_counts_by_net, parse_file
from kicad_autorouter.routing.flow import run_product_flow
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.power import identify_power_nets

DCCF_PCB = Path(__file__).parent / "fixtures" / "DCCF.sved.kicad_pcb"

pytestmark = [pytest.mark.behavioral, pytest.mark.dccf, pytest.mark.slow]


@pytest.fixture(scope="module")
def dccf_run():
    """One full product flow on the shipped board, stock params."""
    tree = parse_file(DCCF_PCB)
    model = board_model(tree)
    extra = seed_power_nets_from_netclasses(model)
    power, ground, _signal = identify_power_nets(model, extra)
    in_power, in_ground = set(power), set(ground)
    conns = [n for n, conns_ in model.nets.items() if len(conns_) >= 2]
    # Caller-side composition (ADR-0012): power, ground, signals — the
    # same order route_probe and seed_gallery use.
    nets = ([n for n in conns if n in in_power]
            + [n for n in conns if n in in_ground]
            + [n for n in conns
               if n not in in_power and n not in in_ground])
    params = RoutingParams()  # stock defaults — the point of the gate
    result, _, _, info = run_product_flow(
        model, tree, nets, set(), params, extra_power_nets=extra)
    return result, info, nets


def test_every_signal_and_rail_routes(dccf_run):
    result, _, nets = dccf_run
    failed = dict(result.failed_reasons)
    # GND is the standing exclusion; everything else must route.
    assert set(failed) == {"GND"}
    assert result.nets_failed == 1
    assert result.nets_routed == len(nets) - 1


def test_gnd_fails_closed_with_the_documented_splice_artifact(dccf_run):
    result, _, _ = dccf_run
    reason = result.failed_reasons.get("GND", "")
    # The piecemeal-splice disconnect guard (copper-defect-inventory §4):
    # fail the net rather than ship disconnected copper.
    assert "splice" in reason and "disconnected" in reason
    shipped = copper_counts_by_net(result.pcb_tree).get("GND") or {}
    assert shipped.get("tracks", 0) == 0
    assert shipped.get("arcs", 0) == 0


def test_shipped_copper_is_audit_clean(dccf_run):
    _, info, _ = dccf_run
    assert info.get("copper_dangling") == {}
    assert info.get("connectivity_splits") == {}
    assert info.get("copper_shorts") == {}


def test_joint_hygiene_clean_and_merge_commits(dccf_run):
    _, info, _ = dccf_run
    jr = info.get("joint_report") or {}
    assert jr.get("rests_remaining") == 0
    assert jr.get("rejected") == []
    mr = info.get("straight_merge_report") or {}
    assert mr.get("changed"), "terminal merge must commit on DCCF"
    assert mr.get("added_mm", 1) < 0  # the merge shortens copper