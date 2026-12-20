"""Extracted EM coupon, solver runner, and S-parameter extraction helpers for `edaloop.checks`."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import numpy as np
import skrf

from . import toolchain
from ._checks_rules import _digest
from .pcbfile import Board
from .project import Project

_GEOMETRY_KEYS = ("signal_layer", "ground_layer", "width_um", "gap_um", "side_um", "length_um", "fmin_ghz", "fmax_ghz")


def _zc(s2p: Path, length_mm: float, f_hz: float) -> tuple[float, float, float]:
    """Characteristic impedance, effective permittivity and insertion loss of a uniform line."""
    n = skrf.Network(str(s2p))
    i = int(np.argmin(abs(n.f - f_hz)))
    s11, s21 = n.s[i, 0, 0], n.s[i, 1, 0]
    z0 = np.real(n.z0[i, 0])
    zc = z0 * np.sqrt(((1 + s11) ** 2 - s21 ** 2) / ((1 - s11) ** 2 - s21 ** 2))
    zc = zc if zc.real > 0 else -zc
    gl = np.arccosh((1 - s11 ** 2 + s21 ** 2) / (2 * s21))
    beta = abs(gl.imag) / (length_mm * 1e-3)
    return (float(abs(zc)), float((beta * 299792458.0 / (2 * np.pi * n.f[i])) ** 2),
            float(-20 * np.log10(abs(s21))))


def _coupon(p: Project, cfg: dict, ws: Path) -> str:
    """Write a straight line coupon with the board's own stackup and cross-section."""
    tp = toolchain.paths()
    cells = p.work / "em_cells"
    shutil.rmtree(cells, ignore_errors=True)
    toolchain.run([tp["circuitrf"], "convert", toolchain.at_poses(p.board, p.work / "at_poses"), "-o", cells, "--to", "clay"],
                  env=toolchain.circuitrf_env(), timeout=600)
    tech_src = toolchain.glob_one(str(cells / "**" / "*.ctech")) or toolchain.glob_one(str(cells / "*.ctech"))
    if not tech_src:
        import glob
        hits = glob.glob(str(cells / "**" / "*.ctech"), recursive=True)
        tech_src = hits[0] if hits else None
    if not tech_src:
        raise RuntimeError("the circuitRF import produced no technology file")
    tech = json.loads(Path(tech_src).read_text())
    signal, ground = cfg["signal_layer"], cfg["ground_layer"]
    key = {}
    for lyr in tech["Stackup"]["Layers"]:
        if lyr.get("Kind") == "Conductor" and lyr["Name"] in (signal, ground):
            key[lyr["Name"]] = lyr["DrawingLayers"][0]["Layer"]
        lyr["IsGroundReference"] = lyr["Name"] == ground
    if len(key) != 2:
        raise RuntimeError(f"layers {signal} and {ground} are not both in the stackup")
    (ws / "cells" / "COUPON" / "layout").mkdir(parents=True)
    (ws / "em").mkdir()
    (ws / ".cws").write_text(json.dumps({"FormatVersion": 2, "LibraryRefs": [], "KnownFiles": []}))
    (ws / "cells" / "tech.ctech").write_text(json.dumps(tech))
    (ws / "cells" / "COUPON" / ".ccell").write_text(json.dumps(
        {"FormatVersion": 1, "Parameters": [], "PrimaryLayout": "COUPON.clay", "IsTestBench": False,
         "Terminals": [], "NumPorts": 0}))
    w, gap, side, length = (float(cfg[k]) for k in ("width_um", "gap_um", "side_um", "length_um"))
    um = 1000
    h = w / 2
    lsig, lgnd = key[signal], key[ground]

    def rect(layer, x0, y0, x1, y1, net):
        pts = [x0, y0, x1, y0, x1, y1, x0, y1]
        return {"$type": "Poly", "Xy": [int(v * um) for v in pts],
                "Layer": {"Layer": layer, "Datatype": 0}, "Net": net}
    shapes = [
        {"$type": "Path", "Xy": [0, 0, 0, int(length * um)], "Width": int(w * um), "End": "Flush",
         "Layer": {"Layer": lsig, "Datatype": 0}, "Net": "SIG"},
        rect(lsig, -(h + gap + side), 0, -(h + gap), length, "GND"),
        rect(lsig, h + gap, 0, h + gap + side, length, "GND"),
        rect(lgnd, -(h + gap + side), 0, h + gap + side, length, "GND"),
        {"$type": "Label", "Layer": {"Layer": lsig, "Datatype": 0}, "X": 0, "Y": int(length * um), "Text": "1",
         "Height": 400000, "IsPort": True, "PortDirection": "R270"},
        {"$type": "Label", "Layer": {"Layer": lsig, "Datatype": 0}, "X": 0, "Y": 0, "Text": "2",
         "Height": 400000, "IsPort": True, "PortDirection": "R90"},
    ]
    (ws / "cells" / "COUPON" / "layout" / "COUPON.clay").write_text(json.dumps(
        {"FormatVersion": 1, "DbuPerMicron": 1000, "DisplayUnit": "Um", "SnapDbu": 0, "AngleMode": "AnyAngle",
         "TechRef": "../../tech.ctech", "Shapes": shapes, "Instances": []}))
    return "cells/COUPON/layout/COUPON.clay"


def _em_setup(name: str, layout: str, solver: dict, fmin: float, fmax: float) -> dict:
    kind = solver["solver"]
    cem = {"FormatVersion": 1, "Name": name, "LayoutRef": layout,
           "Frequency": {"StartExpr": str(fmin), "StopExpr": str(fmax), "StepExpr": "", "NumPoints": 21,
                         "Mode": "PointCount", "Kind": "Linear", "StartUnit": "GHz", "StopUnit": "GHz",
                         "StepUnit": "Hz"},
           "Solver3D": {"openems": "OpenEms", "palace": "Palace", "emerge": "Emerge"}[kind],
           "AirBox": {k: {"PaddingUm": 1500} for k in ("XMin", "XMax", "YMin", "YMax", "ZMin", "ZMax")}}
    if kind == "palace":
        cem["Palace"] = {"Quality": solver.get("quality", "Standard")}
    elif kind == "emerge":
        cem["EMerge"] = {"Quality": solver.get("quality", "Standard")}
        if solver.get("adaptive_mesh"):
            cem["EMerge"]["AdaptiveMesh"] = solver["adaptive_mesh"]
    else:
        cem["OpenEms"] = {"CellsPerWavelength": solver.get("cells_per_wavelength", 40), "MinCellUm": solver.get("min_cell_um", 8)}
    return cem


def _solver_label(s: dict) -> str:
    label = f"{s['solver']}_{s.get('quality', s.get('cells_per_wavelength', 40))}"
    return f"{label}_amr{s['adaptive_mesh']}" if s.get("adaptive_mesh") else label


def _em_workspace(p: Project, cfg: dict, board: Board) -> Path:
    geometry = {k: cfg.get(k) for k in _GEOMETRY_KEYS}
    ws = p.work / "em" / _digest([geometry, board.stackup_digest()])[:12]
    if not (ws / ".cws").exists():
        shutil.rmtree(ws, ignore_errors=True)
        ws.mkdir(parents=True)
        _coupon(p, cfg, ws)
    return ws


def _coupon_cache_dir(cfg: dict, board: Board) -> Path:
    base = Path(os.environ["EDALOOP_COUPON_CACHE"]).expanduser() if os.environ.get("EDALOOP_COUPON_CACHE") else (toolchain.CACHE / "coupons")
    geometry = {k: cfg.get(k) for k in _GEOMETRY_KEYS}
    return base / _digest([geometry, board.stackup_digest()])[:16]


def _solver_refusal(text: str) -> str:
    line = next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip().startswith("Refused:")), "")
    if not line:
        return ""
    head = ". ".join(line.split(". ")[:2]).rstrip(".")
    return f"{head[:300]}. Log: "


def _em_run(p: Project, cfg: dict, ws: Path, label: str, layout: str, s: dict, cache_dir: Path | None = None) -> tuple[Path, float | None]:
    tp = toolchain.paths()
    cem_cfg = _em_setup(label, layout, s, cfg.get("fmin_ghz", 1), cfg.get("fmax_ghz", 5))
    cem = ws / "em" / f"{label}.cem"
    if not cem.exists():
        cem.write_text(json.dumps(cem_cfg, indent=1))

    def result():
        return next(iter(sorted((ws / "results").glob(f"{label}.*.s2p"))), None) if (ws / "results").exists() else None
    s2p = result()
    if s2p is not None:
        return s2p, None
    cached = cache_dir / f"{label}.{_digest(cem_cfg)[:12]}.s2p" if cache_dir is not None else None
    if cached is not None and cached.is_file():
        (ws / "results").mkdir(parents=True, exist_ok=True)
        dst = ws / "results" / f"{label}.cached.s2p"
        shutil.copy2(cached, dst)
        return dst, None
    t0 = time.time()
    r = toolchain.run([tp["circuitrf"], "em", cem], cwd=ws, env=toolchain.circuitrf_env(), timeout=int(cfg.get("timeout_s", 7200)))
    (p.work / f"em_{label}.log").write_text(r.stdout + r.stderr)
    (ws / f"{label}.log").write_text(r.stdout + r.stderr)
    s2p = result()
    if s2p is None:
        text = r.stdout + r.stderr
        why = "the solver was killed by the system (code 137), most likely out of memory. " if r.returncode == 137 or "exited with code 137" in text else ""
        raise RuntimeError(f"{label}: solver produced no result: {why}{_solver_refusal(text)}{text.strip()[-800:]}")
    if cached is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f".{label}.{os.getpid()}.tmp"
        shutil.copy2(s2p, tmp)
        os.replace(tmp, cached)
    return s2p, round(time.time() - t0, 1)
