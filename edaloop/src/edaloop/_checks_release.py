"""Extracted gate-state, review-pack, release-staging, and verification helpers for `edaloop.checks`."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import zipfile
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from . import toolchain
from ._checks_rules import ABSENT, _digest
from .ledger import Evidence, sha_bytes, sha_file
from .pcbfile import Board
from .project import Project


def withdrawn_waivers(p: Project, ev: Evidence) -> list[dict]:
    """Findings this evidence counted as waived, whose waiver is no longer in the project, or has lapsed."""
    waivers = p.waivers()
    return [f for f in ev.findings if f.get("waived_by") and not any(w.applies(f["id"], f["message"]) for w in waivers)]


def gate_state(p: Project) -> list[dict]:
    """The state of every check the project's gate requires, with staleness resolved now."""
    from . import checks as checks_mod
    latest = p.ledger.latest()
    if not p.gate():
        return [{"check": "gate", "stage": "release", "state": "empty", "when": "",
                 "summary": "edaloop.yaml gates no checks, so no evidence stands behind a release. A person decides what the gate holds"}]
    rows = []
    for name in p.gate():
        ev = latest.get(name)
        if name not in checks_mod.REGISTRY:
            rows.append({"check": name, "stage": "?", "state": "unknown", "when": "",
                         "summary": f"{name} is gated in edaloop.yaml but no check has that name. See list_checks"})
            continue
        if ev is None:
            state = "missing"
        elif not checks_mod.current_inputs(p, ev) or withdrawn_waivers(p, ev):
            state = "stale"
        else:
            state = ev.status
        summary = ev.summary if ev else ""
        if ev and withdrawn_waivers(p, ev):
            summary = f"{summary}. It relied on a waiver that is no longer in edaloop.yaml"
        rows.append({"check": name, "stage": checks_mod.REGISTRY[name]["stage"], "state": state, "summary": summary, "when": ev.when if ev else ""})
    return rows


def fab_notes(p: Project) -> str:
    """The callout a fabricator needs to hold 50 ohm."""
    bench = {}
    described = p.root / "board_description.yaml"
    if described.exists():
        bench = yaml.safe_load(described.read_text())
    stack = bench.get("stackup") or {}
    copper = Board(p.board).copper_thickness_um()
    reference = (p.section("route").get("reference_layers") or ["In1.Cu"])[0]
    lines = [f"Fabrication notes for {p.name}", "", "Copper, um: " + ", ".join(f"{k} {v:g}" for k, v in copper.items())]
    if stack:
        lines.append("Dielectric, mm, top to bottom: " + ", ".join(f"{x:g}" for x in stack.get("dielectric_mm", [])))
        lines.append(f"Relative permittivity: {stack.get('epsilon_r')}, loss tangent {stack.get('loss_tangent')}")
    if bench.get("rf_line_width_mm"):
        gap = (bench.get("layout") or {}).get("pour_clearance_mm", 0.3)
        lines.append(f"Controlled impedance: 50 ohm CPWG on F.Cu, {bench['rf_line_width_mm']} mm trace, {gap} mm gap, referenced to {reference}.")
    lines += ["Confirm this stackup before fabrication, or give the fabricator's own, so that the width can be solved again.", ""]
    return "\n".join(lines)


def review_pack(p: Project) -> dict:
    """Everything a person needs to review the design, with no Gerbers."""
    from . import checks as checks_mod
    cli = toolchain.paths()["kicad_cli"]
    out = p.root / "review"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    steps = [[cli, "pcb", "render", "--quality", "basic", "--width", "1800", "--height", "1800", "--side", "top", "-o", out / "board_top.png", p.board],
             [cli, "pcb", "render", "--quality", "basic", "--width", "1800", "--height", "1800", "--side", "bottom", "-o", out / "board_bottom.png", p.board],
             [cli, "pcb", "export", "pdf", "--layers", "F.Cu,F.SilkS,Edge.Cuts", "--mode-single", "-o", out / "board_front.pdf", p.board],
             [cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "-o", out / "positions.csv", p.board]]
    if p.schematic:
        steps += [[cli, "sch", "export", "pdf", "-o", out / "schematic.pdf", p.schematic],
                  [cli, "sch", "export", "bom", "-o", out / "bom.csv", p.schematic]]
    failed = []
    for cmd in steps:
        r = toolchain.run(cmd, timeout=600)
        if r.returncode != 0:
            failed.append(f"{cmd[1]} {cmd[2]}: {r.stderr.strip()[-200:]}")
    (out / "fab_notes.txt").write_text(fab_notes(p))
    try:
        from . import docs_lab, jobset
        rf_nets = set(checks_mod._chain_nets(p)) if p.section("rf").get("chains") and (p.root / p.section("rf")["chains"]).exists() else set()
        pwr_nets = {str(r.get("net")) for r in (p.section("power").get("rails") or []) if r.get("net")}
        docs_lab.generate_docs_lab(
            p.board,
            out / "docs_lab",
            rf_nets=rf_nets,
            clock_nets=set(p.section("route").get("hsi_clocks") or ()),
            power_nets=pwr_nets,
            heights=p.section("mechanical").get("part_height_mm") or {},
        )
        jobset.write_jobset(out / f"{p.name}.kicad_jobset", p.name)
    except Exception:  # noqa: BLE001
        pass
    rows = checks_mod.gate_state(p)
    blockers = [{"check": r["check"], "state": r["state"], "summary": r["summary"]} for r in rows if r["state"] not in ("pass", "warn")]
    warnings = [{"check": r["check"], "summary": r["summary"]} for r in rows if r["state"] == "warn"]
    (out / "status.json").write_text(json.dumps({"name": p.name, "board_sha256": sha_file(p.board), "ready_to_release": not blockers,
                                                 "blockers": blockers, "warnings": warnings, "export_failures": failed}, indent=1))
    return {"folder": str(out.relative_to(p.root)), "files": sorted(x.name for x in out.iterdir()), "ready_to_release": not blockers,
            "blockers": [b["check"] for b in blockers], "export_failures": failed}


def _release_inputs(p: Project, rows: list[dict]) -> dict:
    from . import checks as checks_mod
    latest = p.ledger.latest()
    evidence = {r["check"]: asdict(latest[r["check"]]) for r in rows if r["check"] in latest}
    artifacts = [p.root / a for ev in evidence.values() for a in ev["artifacts"]]
    if any(not a.is_file() for a in artifacts):
        raise ValueError("Missing gate evidence artifact")
    reviews = [p.root / path for path in p.section("release_evidence").values()]
    files = checks_mod._files(p, p.cfg_path, p.board, p.project_file, p.board.with_suffix(".kicad_dru"),
                              p.schematic, checks_mod.rf_baseline_path(p), *artifacts, *reviews)
    if any(key.endswith(".kicad_sch") and value == ABSENT for key, value in files.items()):
        raise ValueError("Missing schematic sheet")
    return {"files": files, "stackup": Board(p.board).stackup_digest(), "kicad_cli": checks_mod.tool_identity("kicad_cli"),
            "evidence": evidence, "waivers": [w.__dict__ for w in p.waivers()]}


def _blocked(reason: str) -> dict:
    return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": reason}]}


def release(p: Project) -> dict:
    """Keep the last complete package until a new export passes all checks."""
    from . import checks as checks_mod
    rows = checks_mod.gate_state(p)
    blockers = [r for r in rows if r["state"] not in ("pass", "warn")]
    if blockers:
        return {"released": False, "blockers": blockers}
    try:
        with TemporaryDirectory(dir=p.root) as tmp:
            return _stage_release(p, rows, Path(tmp))
    except (OSError, ValueError) as exc:
        return _blocked(str(exc))


def _stage_release(p: Project, rows: list[dict], stage: Path) -> dict:
    from . import checks as checks_mod
    from .export import clean_gerber_dir

    inputs = _release_inputs(p, rows)
    board_sha = inputs["files"][str(p.board.relative_to(p.root))]
    scope = p.cfg.get("release_scope", "unspecified")
    required = p.section("release_evidence")
    if scope not in ("production", "quotation", "unspecified"):
        return _blocked("Unknown release scope")
    if scope == "production" and not {"review", "mechanical", "electrical"} <= required.keys():
        return _blocked("Production requires review, mechanical and electrical evidence")
    for role, path in required.items():
        proof = json.loads((p.root / path).read_text())
        if (not isinstance(proof, dict) or proof.get("board_sha256") != board_sha
                or proof.get("role") != role or proof.get("status") != "pass" or not proof.get("reviewer")):
            return _blocked(f"Missing or stale {role} approval")

    out = stage / "release"
    cli = toolchain.paths()["kicad_cli"]
    (out / "gerbers").mkdir(parents=True, exist_ok=True)
    clean_gerber_dir(out / "gerbers")
    steps = [
        [cli, "pcb", "export", "gerbers", "-o", f"{out}/gerbers/", p.board],
        [cli, "pcb", "export", "drill", "-o", f"{out}/gerbers/", p.board],
        [cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "-o", out / "positions.csv", p.board],
    ]
    if p.schematic:
        steps.append([cli, "sch", "export", "bom", "-o", out / "bom.csv", p.schematic])
        steps.append([cli, "sch", "export", "pdf", "-o", out / "schematic.pdf", p.schematic])
    missing = []
    for cmd in steps:
        before = set(out.rglob("*"))
        try:
            r = toolchain.run(cmd, timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": f"{type(e).__name__}: {e}"[:300]}]}
        if r.returncode != 0:
            return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": r.stderr.strip()[-300:]}]}
        created = [f for f in set(out.rglob("*")) - before if f.is_file() and f.stat().st_size]
        target = Path(cmd[cmd.index("-o") + 1])
        if target.is_dir():
            pattern = r"\.(?:drl|xln)" if cmd[3] == "drill" else r"\.g(?:br|[tb][a-z]|[0-9]+|m[0-9]+)"
            valid = any(f.parent == target and re.fullmatch(pattern, f.suffix.lower()) for f in created)
        else:
            valid = target in created
        if not valid:
            missing.append(cmd[3])
    if _release_inputs(p, rows) != inputs or any(r["state"] not in ("pass", "warn") for r in checks_mod.gate_state(p)):
        return {"released": False, "blockers": [{"check": "export", "state": "stale",
                                                 "summary": "the board or the evidence changed while the files were exported, so they may not match. Run release again"}]}
    if missing:
        return _blocked("Missing or empty export: " + ", ".join(missing))
    if len(inputs["evidence"]) != len(rows):
        return _blocked("Missing gate evidence")
    baseline = checks_mod.rf_baseline_path(p)
    manifest = {**inputs, "name": p.name, "board_sha256": board_sha,
                "rf_baseline_sha256": sha_file(baseline) if baseline.exists() else None,
                "scope": p.cfg.get("release_scope", "unspecified"), "gate": rows,
                "ungated": sorted(set(checks_mod.REGISTRY) - set(inputs["evidence"])),
                "outputs": {str(f.relative_to(out)): sha_file(f) for f in out.rglob("*") if f.is_file()}}
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, default=str))
    archive = stage / f"{p.name}_release.zip"
    if archive.parent != stage:
        return _blocked("Invalid archive name")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(out.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(out))
    if _release_inputs(p, rows) != inputs or checks_mod.gate_state(p) != rows:
        return _blocked("Release inputs changed during packaging")
    previous = stage / "previous"
    target = p.root / "release"
    if target.exists():
        target.rename(previous)
    try:
        out.rename(target)
        archive.replace(p.root / archive.name)
    except OSError:
        if target.exists():
            target.rename(out)
        if previous.exists():
            previous.rename(target)
        raise
    return {"released": True, "archive": archive.name, "board_sha256": board_sha,
            "warnings": [r["check"] for r in rows if r["state"] == "warn"]}


def verify_release(p: Project) -> dict:
    """Compare both published copies to each other, the live project and the current gate."""
    from . import checks as checks_mod
    out = p.root / "release"
    try:
        rows = checks_mod.gate_state(p)
        if any(row["state"] not in ("pass", "warn") for row in rows):
            return {"valid": False, "reason": "Gate is no longer satisfied"}
        data = json.loads((out / "MANIFEST.json").read_text())
        inputs = _release_inputs(p, rows)
        if (data["gate"] != rows or data["board_sha256"] != sha_file(p.board)
                or data["scope"] != p.cfg.get("release_scope", "unspecified")
                or any(_digest(data[key]) != _digest(value) for key, value in inputs.items())):
            return {"valid": False, "reason": "Release inputs changed"}
        files = {str(f.relative_to(out)): sha_file(f) for f in out.rglob("*") if f.is_file()}
        with zipfile.ZipFile(p.root / f"{p.name}_release.zip") as z:
            if (len(z.namelist()) != len(files) or set(z.namelist()) != set(files)
                    or any(sha_bytes(z.read(k)) != v for k, v in files.items())):
                return {"valid": False, "reason": "Archive differs from release directory"}
        del files["MANIFEST.json"]
        if not files or files != data["outputs"]:
            return {"valid": False, "reason": "Export hashes changed"}
        return {"valid": True, "scope": data["scope"], "outputs": len(files)}
    except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as exc:
        return {"valid": False, "reason": str(exc)}
