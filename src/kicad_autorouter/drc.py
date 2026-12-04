"""DRC integration: run kicad-cli DRC on PCB trees and interpret results.

Uses a local tmp/ directory for output files so they persist for inspection.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Set

from .io import save_pair
from .sexpr import SExpr, to_sexpr
# Re-exported: validate.py owns the set (leaf module, no import cycle).
from .validate import (
    DEFAULT_IGNORED_TYPES,
    find_kicad_cli,
    ValidationReport,
    KicadCliNotFound,
    validate_pcb,
)


TMP_DIR = Path(__file__).parent.parent.parent / "tmp"
TMP_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class DRCResult:
    """Result of running DRC on a PCB."""
    violations: list[dict] = field(default_factory=list)
    unconnected_items: list[dict] = field(default_factory=list)
    error: Optional[str] = None
    report_path: Optional[Path] = None
    pcb_path: Optional[Path] = None

    @property
    def violation_count(self) -> int:
        return len(self.violations)

    @property
    def unconnected_count(self) -> int:
        return len(self.unconnected_items)

    @property
    def total_issues(self) -> int:
        return self.violation_count + self.unconnected_count

    @property
    def clean(self) -> bool:
        # Clean of *actionable* findings: ignored types (silkscreen,
        # library drift, fixture noise) never fail the board. Raw
        # counts stay available via violation_count/total_issues.
        return self.filtered_total_issues() == 0 and self.error is None

    def violations_by_type(self) -> dict[str, int]:
        """Count violations by type."""
        counts = {}
        for v in self.violations:
            vtype = v.get("type", "unknown")
            counts[vtype] = counts.get(vtype, 0) + 1
        return counts

    def violations_by_severity(self) -> dict[str, int]:
        """Count violations by severity."""
        counts = {}
        for v in self.violations:
            sev = v.get("severity", "unknown")
            counts[sev] = counts.get(sev, 0) + 1
        return counts

    def filter_violations(self, ignored_types: Optional[Set[str]] = None) -> list[dict]:
        """Return violations filtered by ignored types."""
        if ignored_types is None:
            ignored_types = DEFAULT_IGNORED_TYPES
        return [v for v in self.violations if v.get("type") not in ignored_types]

    def filtered_violation_count(self, ignored_types: Optional[Set[str]] = None) -> int:
        return len(self.filter_violations(ignored_types))

    def filtered_total_issues(self, ignored_types: Optional[Set[str]] = None) -> int:
        return self.filtered_violation_count(ignored_types) + self.unconnected_count

    def edge_clearance_violations(
        self, ignored_types: Optional[Set[str]] = None
    ) -> list[dict]:
        """KiCad copper-to-edge hits, compacted for audit surfacing.

        Filters ``copper_edge_clearance`` violations (board-edge
        clearance rule) and compacts each to ``{description, net,
        layer, pos}`` with the net/layer parsed from the item
        descriptions (``"Track [-12V] on B.Cu"``). Returns [] when no
        report was produced.
        """
        if ignored_types is None:
            ignored_types = DEFAULT_IGNORED_TYPES
        out = []
        for v in self.violations or ():
            try:
                if not isinstance(v, dict):
                    continue
                if v.get("type") != "copper_edge_clearance":
                    continue
                if v.get("type") in (ignored_types or set()):
                    continue
                net = layer = None
                pos = None
                for item in v.get("items", None) or ():
                    try:
                        desc = str(item.get("description", ""))
                    except (TypeError, ValueError, AttributeError):
                        continue
                    m = re.search(r"\[([^\]]+)\]\s+on\s+(\S+)", desc)
                    if m and net is None:
                        net, layer = m.group(1), m.group(2)
                    try:
                        p = item.get("pos", None) or {}
                        if pos is None and "x" in p and "y" in p:
                            pos = (float(p["x"]), float(p["y"]))
                    except (TypeError, ValueError, AttributeError):
                        continue
                out.append({
                    "description": str(v.get("description", ""))[:160],
                    "net": net,
                    "layer": layer,
                    "pos": pos,
                    "severity": v.get("severity", "unknown"),
                })
            except (TypeError, ValueError, AttributeError):
                continue
        return out

    def summary(self, ignored_types: Optional[Set[str]] = None) -> str:
        """Human-readable summary."""
        if ignored_types is None:
            ignored_types = DEFAULT_IGNORED_TYPES
        filtered = self.filter_violations(ignored_types)
        lines = [f"DRC: {len(filtered) + self.unconnected_count} issues ({len(filtered)} violations, {self.unconnected_count} unconnected)"]
        if filtered:
            counts = {}
            for v in filtered:
                vtype = v.get("type", "unknown")
                counts[vtype] = counts.get(vtype, 0) + 1
            lines.append("  By type (filtered):")
            for vtype, count in sorted(counts.items()):
                lines.append(f"    {vtype}: {count}")
        if self.violations_by_severity():
            lines.append("  By severity:")
            for sev, count in sorted(self.violations_by_severity().items()):
                lines.append(f"    {sev}: {count}")
        if self.error:
            lines.append(f"  ERROR: {self.error}")
        if self.report_path:
            lines.append(f"  Full report: {self.report_path}")
        return "\n".join(lines)


def write_pcb_tree(tree: SExpr, out_path: Optional[Path] = None, prefix: str = "drc_") -> Path:
    """Write a PCB S-expression tree to a file in tmp/."""
    if out_path is None:
        out_path = TMP_DIR / f"{prefix}{uuid.uuid4().hex[:8]}.kicad_pcb"
    else:
        out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(to_sexpr(tree) + "\n", encoding="utf-8")
    return out_path


def run_drc_on_tree(
    tree: SExpr,
    out_path: Optional[Path] = None,
    prefix: str = "drc_",
    cli: Optional[str] = None,
    keep_report: bool = True,
    report_path: Optional[Path] = None,
) -> DRCResult:
    """Run DRC on a PCB S-expression tree.

    Args:
        tree: PCB S-expression tree
        out_path: Optional specific output path; otherwise uses tmp/
        prefix: Prefix for generated temp file name
        cli: Optional path to kicad-cli
        keep_report: If True, keep the JSON report file for inspection
        report_path: Optional fixed path for the JSON report (overwritten each run);
            otherwise a uuid-named file is created in tmp/

    Returns:
        DRCResult with violations, unconnected items, and paths
    """
    # Ghosts are placement-only pseudo-parts: strip them from the scratch
    # copy so ghost walls can't raise courtyards_overlap against real
    # footprints. The caller's tree keeps its ghosts.
    from .io import remove_all_ghosts_from_tree
    tree = remove_all_ghosts_from_tree(tree)
    # Write PCB to temp file
    pcb_path = write_pcb_tree(tree, out_path, prefix)

    # Run DRC
    try:
        kicad_cli = cli or find_kicad_cli()
    except KicadCliNotFound as e:
        return DRCResult(
            error=f"kicad-cli not found: {e}",
            pcb_path=pcb_path,
        )

    if report_path is None:
        report_path = TMP_DIR / f"drc_report_{uuid.uuid4().hex[:8]}.json"
    else:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)

    import subprocess
    cmd = [kicad_cli, "pcb", "drc", str(pcb_path), "--format", "json", "-o", str(report_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return DRCResult(
            error="kicad-cli timeout (300s)",
            pcb_path=pcb_path,
        )
    except OSError as e:
        return DRCResult(
            error=f"Failed to run kicad-cli: {e}",
            pcb_path=pcb_path,
        )

    stderr = proc.stderr.strip()
    load_error = next(
        (line for line in stderr.splitlines() if "Failed to load" in line), None
    )

    if not report_path.exists():
        return DRCResult(
            error=load_error or stderr or f"exit code {proc.returncode}",
            pcb_path=pcb_path,
        )

    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return DRCResult(
            error=f"Failed to parse DRC report: {exc}",
            pcb_path=pcb_path,
            report_path=report_path,
        )

    violations = list(data.get("violations", []))
    unconnected = list(data.get("unconnected_items", []))

    result = DRCResult(
        violations=violations,
        unconnected_items=unconnected,
        error=load_error,
        report_path=report_path,
        pcb_path=pcb_path,
    )

    if not keep_report and report_path.exists():
        try:
            report_path.unlink()
        except OSError:
            pass

    return result
