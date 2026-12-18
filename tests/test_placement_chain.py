"""Placement chain contract: stage composition, one-shot reproduction, cancel.

The chain (``placement.chain``) is the canonical place → legalize → tidy
regime shared by the headless sweep script and the GUI pipeline job. The
structural tests pin the model-side contract — input never mutated, the
cumulative diff reproduces the final pose in one shot, stage records —
and one behavioral test pins the product outcome on DCCF: the chain ends
legal with every stage actually running iterations.

Markers: structural, behavioral, dccf
"""

import pytest

from kicad_autorouter.board_model import apply_deltas
from kicad_autorouter.placement.chain import run_placement_chain
from kicad_autorouter.placement.params import PlacementParams


def _poses(model):
    return {fp.uuid: (fp.x_mm, fp.y_mm, fp.angle_deg)
            for fp in model.footprints if fp.uuid}


@pytest.mark.structural
def test_minimal_chain_shape(minimal_model):
    before = _poses(minimal_model)
    result = run_placement_chain(minimal_model)
    # An already-placed, netless board: every stage runs but moves nothing.
    assert [s.name for s in result.stages] == ["place", "legalize", "tidy"]
    assert all(s.stop == "empty" for s in result.stages)
    assert result.deltas == {}
    assert result.cancelled is False
    assert result.last_proposal is not None
    assert _poses(minimal_model) == before  # the input is never mutated


@pytest.mark.structural
def test_cancel_before_place_returns_partial(minimal_model):
    before = _poses(minimal_model)
    result = run_placement_chain(minimal_model, should_cancel=lambda: True)
    assert result.cancelled is True
    assert result.stages == []
    assert result.deltas == {}
    assert result.last_proposal is None
    assert _poses(minimal_model) == before


@pytest.mark.structural
def test_skip_tidy_and_clean_audit_stage(minimal_model):
    result = run_placement_chain(minimal_model, skip_tidy=True, extra_passes=2)
    # A legal board: the extra pass records one audit stage, no separation.
    assert [s.name for s in result.stages] == ["place", "legalize", "audit0"]
    assert result.stages[-1].applied == 0
    assert result.stages[-1].overlaps == 0


@pytest.mark.structural
@pytest.mark.dccf
def test_chain_pose_reproduces_in_one_shot(dccf_model):
    before = _poses(dccf_model)
    result = run_placement_chain(dccf_model, PlacementParams(max_iterations=20),
                                 skip_tidy=True)
    assert result.deltas, "small-budget DCCF run should move parts"
    reproduced = apply_deltas(dccf_model, result.deltas,
                              label_deltas=result.label_deltas)
    final = _poses(result.model)
    repro = _poses(reproduced)
    for u, pose in final.items():
        rp = repro[u]
        assert all(abs(rp[i] - pose[i]) < 1e-9 for i in range(3)), u
    assert _poses(dccf_model) == before  # the input model is never mutated


@pytest.mark.behavioral
@pytest.mark.dccf
def test_dccf_chain_ends_legal(dccf_model):
    result = run_placement_chain(dccf_model, PlacementParams(max_iterations=60))
    assert result.cancelled is False
    assert len(result.deltas) > 0
    assert [s.name for s in result.stages] == ["place", "legalize", "tidy"]
    assert all(s.iterations > 0 for s in result.stages)
    assert result.stages[-1].legal is True  # product outcome: a legal board