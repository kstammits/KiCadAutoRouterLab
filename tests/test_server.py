"""End-to-end tests for the workflow UI server endpoints.

Markers: server, minimal
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest


pytestmark = pytest.mark.behavioral
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))

import server  # noqa: E402
import server_state  # noqa: E402
from tests.helpers import post_fixture
from tests.server_helpers import post_json, serve_client


@pytest.fixture(autouse=True)
def _reset_state(tmp_path):
    server.STATE.model = None
    server.STATE.sch = None
    server.STATE.name = ""
    server.STATE.version = 0
    server.STATE.proposal = None
    server.STATE.pcb_tree = None
    server.STATE.mode = None
    server.PARAMS_PATH = tmp_path / "placement.json"
    yield


def _client():
    return serve_client(server.Handler)


def _code(base, path, payload):
    try:
        post_json(base, path, payload)
    except urllib.error.HTTPError as exc:
        return exc.code
    return 200


def _load(base):
    return post_fixture(base)


@pytest.mark.server
@pytest.mark.minimal
def test_load_state_and_svg():
    httpd, base = _client()
    try:
        assert post_fixture(base)["ok"] is True
        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.load(r)
        assert st["loaded"] and st["name"] == "minimal" and st["version"] >= 1
        with urllib.request.urlopen(f"{base}/api/board.svg?v={st['version']}") as r:
            svg = r.read().decode()
        assert svg.startswith("<svg")
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.params
def test_params_roundtrip():
    httpd, base = _client()
    try:
        with urllib.request.urlopen(f"{base}/api/placement/params") as r:
            defaults = json.load(r)
        # SI teardown complete: no legacy repulsion_kr anywhere.
        assert "repulsion_kr" not in defaults
        assert defaults["repulsion_k_N_m2"] == pytest.approx(2e-9)
        custom = dict(defaults, repulsion_k_N_m2=4.2500000000000003e-08)
        req = urllib.request.Request(
            f"{base}/api/placement/params",
            data=json.dumps(custom).encode(),
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            saved = json.load(r)
        assert saved["repulsion_k_N_m2"] == pytest.approx(4.25e-08)
        with urllib.request.urlopen(f"{base}/api/placement/params") as r:
            reloaded = json.load(r)
        assert reloaded["repulsion_k_N_m2"] == pytest.approx(4.25e-08)
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_run_and_clear_proposal():
    httpd, base = _client()
    try:
        version = post_fixture(base)["version"]
        req = urllib.request.Request(f"{base}/api/placement/run", method="POST")
        with urllib.request.urlopen(req) as r:
            run = json.load(r)
        assert run["ok"] and run["moved"] == 0 and run["version"] > version
        with urllib.request.urlopen(f"{base}/api/placement/proposal") as r:
            prop = json.load(r)
        assert prop["deltas"] == {}
        req = urllib.request.Request(f"{base}/api/placement/clear", method="POST")
        with urllib.request.urlopen(req) as r:
            assert json.load(r)["ok"] is True
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(f"{base}/api/placement/proposal")
        assert ei.value.code == 404
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_sch_load_sets_has_sch():
    httpd, base = _client()
    try:
        with urllib.request.urlopen(f"{base}/api/state") as r:
            assert json.load(r)["has_sch"] is False
        data = (Path(__file__).parent / "fixtures" / "minimal.kicad_sch").read_bytes()
        req = urllib.request.Request(
            f"{base}/api/load?name=minimal&kind=sch", data=data, method="POST"
        )
        with urllib.request.urlopen(req) as r:
            assert json.load(r)["ok"] is True
        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.load(r)
        assert st["has_sch"] is True and st["loaded"] is False
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_run_with_json_body_iterations():
    """Test /api/placement/run accepts JSON body with iterations parameter."""
    httpd, base = _client()
    try:
        post_fixture(base)
        req = urllib.request.Request(
            f"{base}/api/placement/run",
            data=json.dumps({"iterations": 10}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            run = json.load(r)
        assert run["ok"] is True
        assert run["iterations"] <= 10
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_run_with_movable_uuids():
    """Test /api/placement/run accepts movable_uuids to restrict movement."""
    httpd, base = _client()
    try:
        post_fixture(base)
        req = urllib.request.Request(f"{base}/api/placement/run", method="POST")
        with urllib.request.urlopen(req) as r:
            run = json.load(r)
        req = urllib.request.Request(
            f"{base}/api/placement/run",
            data=json.dumps({"movable_uuids": ["fake-uuid"]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            run = json.load(r)
        assert run["ok"] is True
        assert run["moved"] == 0
    finally:
        httpd.shutdown()


@pytest.mark.server
def test_forces_include_components():
    """POST /api/placement/forces returns per-cause breakdown summing to totals."""
    httpd, base = _client()
    try:
        assert post_fixture(base, "DCCF.sved.kicad_pcb", "dccf")["ok"] is True
        req = urllib.request.Request(
            f"{base}/api/placement/forces",
            data=json.dumps({}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            body = json.load(r)
        assert body["ok"] is True
        assert body["forces"]
        assert set(body["force_components"]) == set(body["forces"])
        for uuid, total in body["forces"].items():
            comps = body["force_components"][uuid]
            assert set(comps) == {
                "repulsion", "attraction",
                "ghost", "courtyard", "tangential",
            }
            sx = sum(v[0] for v in comps.values())
            sy = sum(v[1] for v in comps.values())
            assert sx == pytest.approx(total[0])
            sy == pytest.approx(total[1])
        with urllib.request.urlopen(f"{base}/api/board.svg?forces=1") as r:
            svg = r.read().decode()
        assert "url(#force-" in svg
    finally:
        httpd.shutdown()


@pytest.mark.server
def test_accept_proposal():
    """Test /api/placement/accept applies a physics proposal to the model."""
    httpd, base = _client()
    try:
        assert post_fixture(base, "DCCF.sved.kicad_pcb", "dccf")["ok"] is True
        req = urllib.request.Request(
            f"{base}/api/placement/run",
            data=json.dumps({"iterations": 5}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            run = json.load(r)
        assert run["moved"] > 0
        version_before = run["version"]

        req = urllib.request.Request(f"{base}/api/placement/accept", method="POST")
        with urllib.request.urlopen(req) as r:
            accept = json.load(r)
        assert accept["ok"] is True
        assert accept["version"] > version_before

        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(f"{base}/api/placement/proposal")
        assert ei.value.code == 404

        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.load(r)
        assert st["version"] == accept["version"]
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_accept_no_proposal_returns_400():
    """Test /api/placement/accept returns 400 when no proposal exists."""
    httpd, base = _client()
    try:
        post_fixture(base)
        req = urllib.request.Request(f"{base}/api/placement/accept", method="POST")
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req)
        assert ei.value.code == 400
    finally:
        httpd.shutdown()


@pytest.mark.server
def test_gnd_islands_tube111_fragmented():
    httpd, base = _client()
    try:
        data = (Path(__file__).parent / "fixtures" / "tube111.kicad_pcb").read_bytes()
        req = urllib.request.Request(f"{base}/api/load?name=tube111", data=data, method="POST")
        with urllib.request.urlopen(req) as r:
            assert json.load(r)["ok"] is True
        with urllib.request.urlopen(f"{base}/api/routing/debug/gnd-islands") as r:
            payload = json.load(r)
        assert payload["ok"] is True
        assert payload["resolution_mm"] == pytest.approx(0.2)
        fcu = payload["layers"]["F.Cu"]
        assert len(fcu) >= 2
        first = fcu[0]
        for key in ("net", "area_mm2", "cx_mm", "cy_mm", "cells",
                    "connected", "bbox_mm", "zones"):
            assert key in first, key
        assert first["net"] == "GND"
    finally:
        httpd.shutdown()

def _get(base, path):
    with urllib.request.urlopen(f"{base}{path}") as r:
        return r.status, r.headers.get_content_type(), r.read()


@pytest.mark.server
@pytest.mark.unit
def test_docs_list_contains_physics_set():
    httpd, base = _client()
    try:
        status, ctype, body = _get(base, "/api/docs/list")
        assert status == 200
        docs = {d["name"]: d for d in json.loads(body)["docs"]}
        for name in (
            "README.md",
            "docs/README.md",
            "docs/autorouting_glossary.md",
            "docs/si_force_laws.md",
        ):
            assert name in docs, f"missing {name}"
        # Deleted docs stay unlisted (primer/roadmap were dumped with the
        # intermediate tooling; history lives in git log).
        for name in ("docs/physics_primer.qmd", "docs/roadmap.md"):
            assert name not in docs, f"stale {name}"
        # Plain markdown has no rendered twin.
        assert docs["docs/si_force_laws.md"]["rendered_url"] is None
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.unit
def test_docs_content_unknown_returns_404():
    httpd, base = _client()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/api/docs/content?name=docs/kicad/pcbnew.md")
        assert exc.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(f"{base}/api/docs/content?name=../pyproject.toml")
        assert exc2.value.code == 404
    finally:
        httpd.shutdown()


# ---------------------------------------------------------------------------
# Input validation: bad client input yields 400, never 500 or poisoned state.
# (Folded from test_server_validation.py; same server+minimal markers.)
# ---------------------------------------------------------------------------


@pytest.mark.server
@pytest.mark.minimal
def test_routing_params_rejects_bad_values():
    httpd, base = _client()
    try:
        assert _code(base, "/api/routing/params", {"grid_resolution_mm": -1}) == 400
        assert _code(base, "/api/routing/params", {"grid_resolution_mm": 0}) == 400
        assert _code(base, "/api/routing/params", {"max_expansions": "x"}) == 400
        assert _code(base, "/api/routing/params", {"stitch_gnd_vias": "yes"}) == 400
        assert _code(base, "/api/routing/params", {"allowed_layers": "F.Cu"}) == 400
        assert _code(base, "/api/routing/params", {}) == 200
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_routing_jobs_rejects_empty_and_bad_params():
    httpd, base = _client()
    try:
        _load(base)
        assert _code(base, "/api/routing/jobs", {"net_names": [123]}) == 400
        assert _code(base, "/api/routing/jobs",
                    {"net_names": ["X"], "params": {"heuristic_weight": float("nan")}}) == 400
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_placement_forces_rejects_bad_params():
    httpd, base = _client()
    try:
        _load(base)
        assert _code(base, "/api/placement/forces", {"wall_k_N": "x"}) == 400
        assert _code(base, "/api/placement/forces", {"wall_halo_m": -1}) == 400
        assert _code(base, "/api/placement/forces", {}) == 200
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_ghost_create_rejects_nonfinite_geometry():
    httpd, base = _client()
    try:
        _load(base)
        wall = {"kind": "wall", "ref": "GHX", "x_mm": 0.0, "y_mm": 0.0,
                "w_mm": 5.0, "h_mm": 5.0}
        assert _code(base, "/api/ghosts", {**wall, "x_mm": float("inf")}) == 400
        assert _code(base, "/api/ghosts", {**wall, "w_mm": -2.0}) == 400
        assert _code(base, "/api/ghosts", {**wall, "ref": "GHOK"}) == 200
    finally:
        httpd.shutdown()


@pytest.mark.server
def test_terminals_all_matches_per_net():
    """Bulk terminal dump equals the union of per-net dumps (one scan).

    Client caches this per board version so selection changes filter
    locally: pad-level dots with no round-trip per click.
    """
    httpd, base = _client()
    try:
        assert post_fixture(base, "DCCF.sved.kicad_pcb", "dccf")["ok"] is True
        with urllib.request.urlopen(f"{base}/api/nets/terminals/all") as r:
            bulk = json.load(r)
        assert bulk["ok"] is True
        assert bulk["count"] == len(bulk["terminals"]) > 0
        for t in bulk["terminals"]:
            for key in ("net", "x_mm", "y_mm", "ref", "pad", "region"):
                assert key in t, key
        with urllib.request.urlopen(f"{base}/api/nets") as r:
            nets = json.load(r)["nets"]
        assert len(nets) > 1
        probe = next(n["name"] for n in nets if (n.get("pad_count") or 0) >= 2)
        with urllib.request.urlopen(
                f"{base}/api/nets/terminals?net={probe}") as r:
            single = json.load(r)
        bulk_pts = sorted((t["x_mm"], t["y_mm"], t["ref"], t["pad"])
                          for t in bulk["terminals"] if t["net"] == probe)
        single_pts = sorted((t["x_mm"], t["y_mm"], t["ref"], t["pad"])
                            for t in single["terminals"])
        assert bulk_pts == single_pts
    finally:
        httpd.shutdown()


# ---------------------------------------------------------------------------
# Frames JSON: proposal_to_json serves frames as [dx, dy, da] per uuid,
# which is what the motion player consumes.
# ---------------------------------------------------------------------------


@pytest.mark.server
def test_frames_json_preserves_delta_order():
    from tests.helpers import run_shear_frames

    model, prop = run_shear_frames()
    payload = server.proposal_to_json(prop)
    assert payload["frame_count"] == len(prop.frames) > 1
    assert payload["frame_stride"] == 1
    for fr_json, fr in zip(payload["frames"], prop.frames):
        for uuid, (dx, dy, da, _ldx, _ldy) in fr.items():
            assert fr_json[uuid][0] == pytest.approx(dx, abs=5e-4)
            assert fr_json[uuid][1] == pytest.approx(dy, abs=5e-4)
            assert fr_json[uuid][2] == pytest.approx(da, abs=5e-3)
    # basePos source: /api/footprints serves committed origins, which is
    # what the player rotates about.
    for fp in model.footprints:
        assert isinstance(fp.x_mm, float) and isinstance(fp.y_mm, float)
