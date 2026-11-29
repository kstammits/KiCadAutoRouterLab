"""Validate KiCad files using kicad-cli (DRC for boards, ERC for schematics).

KiCad 10 board (.kicad_pcb) and schematic (.kicad_sch) files are S-expression
text files. A file is valid when kicad-cli can load it and run its checker
without a load error.

Checker violations (DRC/ERC) are reported separately from load failures —
a file that loads cleanly but has design-rule violations is still a valid
KiCad file, just not a clean one.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set

KICAD_CLI_CANDIDATES = (
    "kicad-cli",  # on PATH
    "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",  # macOS app bundle
    "/opt/homebrew/bin/kicad-cli",
    "/usr/local/bin/kicad-cli",
)


class KicadCliNotFound(Exception):
    """Raised when no kicad-cli binary can be located."""


# Violation types excluded from the actionable-DRC lens (silkscreen,
# library drift, fixture noise). Lives here (leaf module) so both the
# headless reports below and ``drc.DRCResult`` share one set without an
# import cycle.
DEFAULT_IGNORED_TYPES: Set[str] = {
    "silk_over_copper",
    "silk_overlap",
    "silk_edge_clearance",
    "lib_footprint_issues",
    "lib_footprint_mismatch",
    "footprint_filters_mismatch",
    "footprint_type_mismatch",
    "missing_courtyard",
    "track_not_centered_on_via",
    "tuning_profile_track_geometries",
}


@dataclass
class ValidationReport:
    kind: str  # "pcb" or "sch"
    file: Path
    loaded: bool  # False if kicad-cli could not load the file
    violations: list = field(default_factory=list)
    error: str | None = None  # stderr message when loading fails

    @property
    def ok(self) -> bool:
        return self.loaded and not self.violations

    def filtered_violations(
        self, ignored_types: Optional[Set[str]] = None
    ) -> list:
        """Actionable violations: ignored fixture-noise types dropped.

        Entries with no ``type`` (e.g. unconnected items) are always
        kept — connectivity findings are never fixture noise.
        """
        if ignored_types is None:
            ignored_types = DEFAULT_IGNORED_TYPES
        return [v for v in self.violations
                if not (isinstance(v, dict) and v.get("type") in ignored_types)]

    def filtered_counts(
        self, ignored_types: Optional[Set[str]] = None
    ) -> dict[str, int]:
        """Per-type counts over the filtered view (the A/B table lens)."""
        counts: dict[str, int] = {}
        for v in self.filtered_violations(ignored_types):
            t = v.get("type", "unknown") if isinstance(v, dict) else "unknown"
            counts[t] = counts.get(t, 0) + 1
        return counts


def find_kicad_cli() -> str:
    """Return the path to a usable kicad-cli binary, or raise KicadCliNotFound."""
    for candidate in KICAD_CLI_CANDIDATES:
        if shutil.which(candidate):
            return candidate
    raise KicadCliNotFound(
        "kicad-cli not found; install KiCad (e.g. `brew install --cask kicad`) "
        f"or add it to PATH. Searched: {', '.join(KICAD_CLI_CANDIDATES)}"
    )


def _run_checker(cli: str, subcommand: tuple[str, ...], path: Path) -> ValidationReport:
    kind = "pcb" if subcommand[0] == "pcb" else "sch"
    report_path = None
    try:
        # Unique path that is NOT pre-created: it only exists if kicad-cli wrote a report.
        report_path = (
            Path(tempfile.gettempdir()) / f"kicad_report_{uuid.uuid4().hex}.json"
        )
        cmd = [cli, *subcommand, str(path), "--format", "json", "-o", str(report_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

        stderr = proc.stderr.strip()
        # kicad-cli prints harmless fontconfig warnings on macOS; keep only load errors.
        load_error = next(
            (line for line in stderr.splitlines() if "Failed to load" in line), None
        )

        if not report_path.exists():
            return ValidationReport(
                kind=kind,
                file=path,
                loaded=False,
                error=load_error or stderr or f"exit code {proc.returncode}",
            )

        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return ValidationReport(kind=kind, file=path, loaded=False, error=str(exc))

        if kind == "pcb":
            violations = list(data.get("violations", []))
            violations.extend(data.get("unconnected_items", []))
        else:  # sch: violations are nested per sheet
            violations = [
                v
                for sheet in data.get("sheets", [])
                for v in sheet.get("violations", [])
            ]

        return ValidationReport(
            kind=kind, file=path, loaded=True, violations=violations, error=load_error
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ValidationReport(kind=kind, file=path, loaded=False, error=str(exc))
    finally:
        if report_path is not None and report_path.exists():
            try:
                report_path.unlink()
            except OSError:
                pass


def validate_pcb(path: Path, cli: str | None = None) -> ValidationReport:
    """Run `kicad-cli pcb drc` on a board file and parse the JSON report."""
    return _run_checker(cli or find_kicad_cli(), ("pcb", "drc"), path)


def validate_sch(path: Path, cli: str | None = None) -> ValidationReport:
    """Run `kicad-cli sch erc` on a schematic file and parse the JSON report."""
    return _run_checker(cli or find_kicad_cli(), ("sch", "erc"), path)


def refill_zones(path: Path, cli: str | None = None) -> ValidationReport:
    """Refill zones via `kicad-cli pcb drc --refill-zones --save-board`.

    Modifies the board file in place. Returns the DRC report from the same
    run; success is ``loaded and not error`` (a load failure still yields a
    report path miss or an error string).
    """
    return _run_checker(
        cli or find_kicad_cli(),
        ("pcb", "drc", "--refill-zones", "--save-board"),
        path,
    )
