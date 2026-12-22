"""Batch seed sweep end-to-end: parallel tasks ship boards + truthful metrics.

The sweep's product is the per-run artifact set — placed/before/after
.kicad_pcb files, the metrics JSON, and index.json — produced through the
real place+route pipeline (no stubs). One DCCF seed runs through a
2-worker fork pool, then a resume pass must skip it (metrics untouched).
Slow: a full place+route run takes minutes.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

pytestmark = pytest.mark.behavioral


@pytest.mark.dccf
@pytest.mark.slow
@pytest.mark.needs_cli
def test_batch_sweep_ships_boards_and_metrics(tmp_path):
    import batch_seed_sweep
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.sexpr import parse_file

    outdir = tmp_path / "sweep"
    rc = batch_seed_sweep.main(["--boards", "dccf", "--seeds", "1",
                                "--workers", "2", "--drc",
                                "--outdir", str(outdir)])
    assert rc == 0

    run_dir = outdir / "dccf_s1"
    placed = run_dir / "DCCF.sved_placed_s1.kicad_pcb"
    before = run_dir / "dccf_s1_before.kicad_pcb"
    after = run_dir / "dccf_s1_after.kicad_pcb"
    for p in (placed, before, after):
        assert p.exists(), f"missing artifact: {p}"

    # The shipped board is real copper: parses and carries tracks.
    post = board_model(parse_file(str(after)))
    assert len(post.tracks) + len(post.arcs) > 0

    metrics_path = run_dir / "dccf_s1_metrics.json"
    rec = json.loads(metrics_path.read_text(encoding="utf-8"))
    assert rec["board"] == "dccf" and rec["seed"] == 1
    assert rec["jitter_mm"] == 5.0
    assert rec["nets_routed"] > 0
    # Failure reporting is truthful: every reason names a failed net, and
    # a run with zero failures carries no reasons.
    assert len(rec["failed_reasons"]) <= rec["nets_failed"]
    if rec["nets_failed"] == 0:
        assert rec["failed_reasons"] == {}
    assert rec["wall_s"] > 0 and rec["peak_rss_mb"] > 0

    # --drc integration: a kicad-cli summary is recorded, actionable counts
    # include unconnected items (actionable = filtered violations + unconnected).
    drc = rec.get("drc")
    assert drc, "--drc run recorded no drc summary"
    assert "error" not in drc
    assert drc["violations"] >= 0 and drc["unconnected"] >= 0
    assert drc["actionable"] >= drc["unconnected"]

    index = json.loads((outdir / "index.json").read_text(encoding="utf-8"))
    assert [r for r in index if r["board"] == "dccf" and r["seed"] == 1]

    # Resume: a relaunch skips the finished run (metrics untouched).
    mtime = metrics_path.stat().st_mtime_ns
    rc = batch_seed_sweep.main(["--boards", "dccf", "--seeds", "1",
                                "--workers", "2", "--outdir", str(outdir)])
    assert rc == 0
    assert metrics_path.stat().st_mtime_ns == mtime
