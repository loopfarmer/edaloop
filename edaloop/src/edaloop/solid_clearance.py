"""Intersect KiCad-placed component solids using the optional OpenCascade bindings."""
from __future__ import annotations

import itertools
import math
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from . import toolchain
from .assembly import _reference
from .pcbfile import _children


def _read_solid(path):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone or not reader.TransferRoots():
        raise ValueError("STEP import failed")
    shape = reader.OneShape()
    if not TopExp_Explorer(shape, TopAbs_SOLID).More() or not BRepCheck_Analyzer(shape).IsValid():
        raise ValueError("STEP has no valid solid")
    bounds = Bnd_Box()
    BRepBndLib.Add_s(shape, bounds)
    return shape, bounds


def _common_volume(left, right):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    operation = BRepAlgoAPI_Common(left, right)
    if not operation.IsDone():
        raise ValueError("solid intersection failed")
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(operation.Shape(), props)
    volume = abs(props.Mass())
    if not math.isfinite(volume):
        raise ValueError("invalid intersection volume")
    return volume


def audit(board, spec, resolve):
    refs = spec["refs"]
    tolerance = float(spec.get("tolerance_mm3", 1e-6))
    if not math.isfinite(tolerance) or tolerance < 0 or len(set(refs)) < 2:
        raise ValueError("solid clearance needs two distinct references and a finite nonnegative tolerance")
    footprints = _children(board.tree, "footprint")
    solids = {}
    with TemporaryDirectory() as work:
        for index, ref in enumerate(dict.fromkeys(refs)):
            matches = [fp for fp in footprints if _reference(fp) == ref]
            if len(matches) != 1 or not re.fullmatch(r"[a-zA-Z0-9_.+-]+", ref):
                raise ValueError(f"expected one unambiguous component for {ref}")
            models = _children(matches[0], "model")
            if len(models) != 1 or not resolve(models[0][1]) or Path(models[0][1]).suffix.lower() not in (".stp", ".step"):
                raise ValueError(f"{ref} needs one resolved STEP model")
            path = Path(work) / f"part-{index}.step"
            run = toolchain.run([toolchain.paths()["kicad_cli"], "pcb", "export", "step", "--no-board-body",
                                 "--component-filter", ref, "-o", path, board.path], timeout=180)
            if run.returncode or not path.exists():
                raise ValueError(f"{ref} STEP export failed {(run.stderr + run.stdout)[-200:]}")
            solids[ref] = _read_solid(path)
    for a, b in itertools.combinations(solids, 2):
        left, bounds = solids[a]
        right, other = solids[b]
        if not bounds.IsOut(other):
            volume = _common_volume(left, right)
            if volume > tolerance:
                yield "solid_collision", f"{a} and {b} intersect by {volume:.8g} mm³"
