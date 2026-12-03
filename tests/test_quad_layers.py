"""Load + display all copper layers; route outer-only.

Markers: minimal, server
"""

from dataclasses import replace
from pathlib import Path

import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.board_model import (
    BoardModel,
    Point,
    Track,
    Via,
    Zone,
    board_model,
    copper_layers,
)
from kicad_autorouter.routing.grid import create_grid_from_model
from kicad_autorouter.routing.obstacles import BLOCKED, build_occupancy_grid
from kicad_autorouter.sexpr import parse as parse_sexpr
from kicad_autorouter.svg_render import render_board_svg

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.minimal
@pytest.mark.server
@pytest.mark.minimal
def test_server_state_reports_copper_layers():
    import json
    import sys
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))
    import server

    server.STATE.model = None
    server.STATE.version = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        data = (FIXTURES / "minimal.kicad_pcb").read_bytes()
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/api/load?name=minimal",
            data=data, method="POST")
        with urllib.request.urlopen(req):
            pass
        with urllib.request.urlopen(
                f"http://127.0.0.1:{httpd.server_address[1]}/api/state") as r:
            st = json.load(r)
        assert st["copper_layers"] == ["F.Cu", "B.Cu"]
    finally:
        httpd.shutdown()
        server.STATE.model = None
        server.STATE.version = 0


@pytest.mark.minimal
@pytest.mark.server
def test_board_svg_colors_param_accepted():
    import json
    import sys
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))
    import server

    server.STATE.model = None
    server.STATE.version = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        data = (FIXTURES / "minimal.kicad_pcb").read_bytes()
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/api/load?name=minimal",
            data=data, method="POST")
        with urllib.request.urlopen(req):
            pass
        for colors in ("net", "layer"):
            with urllib.request.urlopen(
                f"http://127.0.0.1:{httpd.server_address[1]}/api/board.svg?colors={colors}"
            ) as r:
                assert r.status == 200
                assert r.headers.get("Content-Type") == "image/svg+xml"
    finally:
        httpd.shutdown()
        server.STATE.model = None
        server.STATE.version = 0
