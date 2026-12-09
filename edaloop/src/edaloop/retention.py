"""Module retention: a plug-in module (SOM, mezzanine, M.2 card) held by standoffs where its drawing puts them.

A carrier board for a SOM passed ERC, DRC and every electrical check with no standoff holes under the
module: its connectors were the only thing holding it. Nothing in a board file says a module needs
retention, so a person states it once, from the module maker's mechanical drawing:

    mechanical:
      modules:
        - ref: JSOM1                        # the connector (or module footprint) the positions are measured from
          name: K26 SOM
          standoffs:                        # mm from that footprint's origin, in its own axes (as unrotated)
            - [-35.0, 28.0]
            - [35.0, 28.0]
          hole_drill_mm: [2.5, 2.8]         # what the standoff needs (M2.5 clearance, say), from the drawing
          tol_mm: 0.15
          net: GND                          # the hole's pad net; `none` for a non-plated hole
          keepout_mm: 3.0                   # no other part's pad inside this radius round each standoff

Positions turn with the footprint, so rotating the connector moves the holes it needs. A hole is any
drilled pad: a mounting-hole footprint's, or a plain NPTH. None of the numbers above are built in: they
come from the module maker's drawing, and the check says so when there is none.
"""
from __future__ import annotations

import math

from .pcbfile import _child, _children, _val
from .scripts.kicad_pcb import footprint_pose


def _ref(fp) -> str:
    for pr in _children(fp, "property"):
        if len(pr) >= 3 and pr[1] == "Reference":
            return str(pr[2])
    return str(_val(fp, "fp_text", "?"))


def _to_board(fx: float, fy: float, rot: float, lx: float, ly: float) -> tuple[float, float]:
    th = math.radians(rot)
    return (fx + lx * math.cos(th) + ly * math.sin(th), fy - lx * math.sin(th) + ly * math.cos(th))


def drilled_holes(board) -> list[dict]:
    """Every drilled pad on the board: centre, drill, plated or not, net, and the footprint it belongs to."""
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    out = []
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fx, fy, rot = footprint_pose(fp)
        ref = _ref(fp)
        for pad in _children(fp, "pad"):
            drill = _child(pad, "drill")
            if not drill or len(pad) < 3:
                continue
            vals = [float(v) for v in drill[1:] if isinstance(v, str) and v.replace(".", "", 1).isdigit()]
            if not vals:
                continue
            at = _child(pad, "at")
            x, y = _to_board(fx, fy, rot, float(at[1]), float(at[2]))
            net = _child(pad, "net")
            name = numbered.get(str(net[-1]), str(net[-1])) if net else ""
            out.append({"ref": ref, "pad": str(pad[1]), "x": x, "y": y, "drill": min(vals),
                        "plated": str(pad[2]) != "np_thru_hole", "net": name})
    return out


def footprint_poses(board) -> dict[str, tuple[float, float, float]]:
    return {_ref(fp): footprint_pose(fp) for fp in board.tree if isinstance(fp, list) and fp and fp[0] == "footprint"}


def audit(board, cfg: dict | None = None) -> tuple[dict, list[tuple[str, str, str]]]:
    """Each declared module's standoffs: a hole there, the right drill and net, and nothing else's pads crowding it."""
    c = dict(cfg or {})
    modules = c.get("modules") or []
    findings: list[tuple[str, str, str]] = []
    if not modules:
        return {"modules": {}}, findings
    poses = footprint_poses(board)
    holes = drilled_holes(board)
    pads = board.all_pads()
    out = {}
    for mod in modules:
        ref = str(mod.get("ref", ""))
        name = str(mod.get("name") or ref)
        standoffs = mod.get("standoffs") or []
        if ref not in poses:
            findings.append((f"retention:{name}:no_anchor", f"{name}: its anchor footprint {ref or '(none named)'} isn't on the board", "error"))
            continue
        if not standoffs:
            findings.append((f"retention:{name}:no_standoffs",
                             f"{name}: no standoff positions are given. Take them from the module maker's mechanical drawing; "
                             "until then nothing holds the module but its connectors", "error"))
            continue
        fx, fy, rot = poses[ref]
        tol = float(mod.get("tol_mm", 0.15))
        dlo, dhi = (float(x) for x in (mod.get("hole_drill_mm") or (0.0, 99.0)))
        want_net = mod.get("net")
        keep = mod.get("keepout_mm")
        rows = []
        for k, (lx, ly) in enumerate(standoffs, 1):
            x, y = _to_board(fx, fy, rot, float(lx), float(ly))
            near = sorted(holes, key=lambda h, x=x, y=y: math.dist((h["x"], h["y"]), (x, y)))
            hole = near[0] if near and math.dist((near[0]["x"], near[0]["y"]), (x, y)) <= tol else None
            row = {"standoff": k, "at": [round(x, 3), round(y, 3)], "hole": f"{hole['ref']}.{hole['pad']}" if hole else None}
            rows.append(row)
            tag = f"retention:{name}:standoff{k}"
            if hole is None:
                miss = (f"; the nearest hole is {near[0]['ref']} at ({near[0]['x']:.2f}, {near[0]['y']:.2f}), "
                        f"{math.dist((near[0]['x'], near[0]['y']), (x, y)):.2f} mm away") if near else ""
                findings.append((f"{tag}:missing", f"{name}: standoff {k} needs a hole at ({x:.2f}, {y:.2f}) mm, within "
                                 f"{tol:g} mm{miss}", "error"))
                continue
            if not (dlo - 1e-6 <= hole["drill"] <= dhi + 1e-6):
                findings.append((f"{tag}:drill", f"{name}: standoff {k} hole {hole['ref']} is drilled {hole['drill']:g} mm; "
                                 f"the standoff needs {dlo:g} to {dhi:g} mm", "error"))
            if want_net is not None:
                if str(want_net).lower() == "none":
                    if hole["plated"] and hole["net"]:
                        findings.append((f"{tag}:net", f"{name}: standoff {k} hole {hole['ref']} is plated on {hole['net']}; "
                                         "the drawing asks for an unplated hole", "warning"))
                elif hole["net"] != str(want_net):
                    findings.append((f"{tag}:net", f"{name}: standoff {k} hole {hole['ref']} is on '{hole['net'] or 'no net'}', "
                                     f"not {want_net}", "warning"))
            if keep:
                crowd = sorted({p["name"].split(".")[0] for p in pads
                                if p["name"].split(".")[0] not in (hole["ref"],)
                                and math.dist((p["x"], p["y"]), (x, y)) < float(keep) + max(p["hw"], p["hh"])})
                if crowd:
                    findings.append((f"{tag}:keepout", f"{name}: {', '.join(crowd[:6])} sit inside the {float(keep):g} mm "
                                     f"keepout round standoff {k} at ({x:.2f}, {y:.2f})", "error"))
        out[name] = {"anchor": ref, "standoffs": rows}
    return {"modules": out}, findings
