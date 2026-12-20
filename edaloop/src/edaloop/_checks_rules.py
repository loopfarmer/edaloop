"""Extracted rule-profile, sheet-framing, 3D model, and via-bottleneck helpers for `edaloop.checks`."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path

import yaml

from . import toolchain
from .ledger import sha_bytes, sha_file
from .pcbfile import Board
from .project import Project

ABSENT = "absent"

_PAPER_SIZES_MM = {
    "A5": (210.0, 148.0),
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
    "A": (279.4, 215.9),
    "B": (431.8, 279.4),
    "C": (558.8, 431.8),
    "D": (863.6, 558.8),
}
_GUARDED_DRC_RULES = (
    "annular_width",
    "clearance",
    "copper_edge_clearance",
    "courtyards_overlap",
    "drill_out_of_range",
    "hole_clearance",
    "lib_footprint_issues",
    "lib_footprint_mismatch",
    "missing_courtyard",
    "silk_edge_clearance",
    "silk_over_copper",
    "silk_overlap",
    "text_height",
    "text_thickness",
    "track_not_centered_on_via",
    "track_width",
    "unconnected_items",
)


def _digest(obj) -> str:
    return sha_bytes(json.dumps(obj, sort_keys=True, default=str).encode())


def _rule_profile(p: Project) -> tuple[Path, dict]:
    cfg = p.section("rules")
    pack = Path(cfg.get("pack") or toolchain.paths()["rule_pack"]).expanduser()
    profile = pack / cfg.get("profile", "manufacture/summit_standard.yaml")
    if not profile.exists():
        raise toolchain.ToolMissing(
            f"no fabricator rule profile at {profile}. Install the rule pack. Set rule_pack in the toolchain config, "
            "or rules.pack and rules.profile in edaloop.yaml. `edaloop doctor` says what it found"
        )
    return pack, yaml.safe_load(profile.read_text())


def _kicad_3d_dirs() -> list[Path]:
    from . import boardgen
    dirs: list[Path] = []
    for env_k in ("KICAD11_3DMODEL_DIR", "KICAD10_3DMODEL_DIR", "KICAD9_3DMODEL_DIR", "KICAD8_3DMODEL_DIR", "KICAD_3DMODEL_DIR"):
        if os.environ.get(env_k):
            p = Path(os.environ[env_k]).expanduser()
            if p.is_dir() and p not in dirs:
                dirs.append(p)
    for fp_root in boardgen.standard_libs():
        cand = Path(fp_root).parent / "3dmodels"
        if cand.is_dir() and cand not in dirs:
            dirs.append(cand)
    for fallback in (Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels"), Path("/opt/homebrew/share/kicad/3dmodels"), Path("/usr/share/kicad/3dmodels")):
        if fallback.is_dir() and fallback not in dirs:
            dirs.append(fallback)
    return dirs


def _resolve_model_path(raw: str, prj_dir: Path, model_dirs: list[Path]) -> Path | None:
    if "${KIPRJMOD}" in raw:
        p = Path(raw.replace("${KIPRJMOD}", str(prj_dir))).expanduser()
        return p if p.is_file() else None
    m = re.match(r"^\$\{([A-Za-z0-9_]+)\}/(.*)$", raw)
    if m:
        var, rel = m.group(1), m.group(2)
        if os.environ.get(var):
            cand = Path(os.environ[var]).expanduser() / rel
            if cand.is_file():
                return cand
        if "3DMODEL_DIR" in var and var.startswith("KICAD"):
            for d in model_dirs:
                cand = d / rel
                if cand.is_file():
                    return cand
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = prj_dir / p
    return p if p.is_file() else None


def _parse_fp_lib_table(tbl_path: Path) -> dict[str, Path]:
    from .pcbfile import parse_sexpr
    if not tbl_path.is_file():
        return {}
    prj_dir = tbl_path.parent
    try:
        root = parse_sexpr(tbl_path.read_text(errors="replace"))
    except Exception:  # noqa: BLE001
        return {}
    items = root[1:] if isinstance(root, list) and root and root[0] == "fp_lib_table" else (root if isinstance(root, list) else [])
    out: dict[str, Path] = {}
    for ch in items:
        if not (isinstance(ch, list) and ch and ch[0] == "lib"):
            continue
        kv = {str(c[0]): str(c[1]) for c in ch[1:] if isinstance(c, list) and len(c) >= 2}
        nm, uri = kv.get("name", ""), kv.get("uri", "")
        if not nm or not uri:
            continue
        if "${KIPRJMOD}" in uri:
            out[nm] = Path(uri.replace("${KIPRJMOD}", str(prj_dir))).resolve()
        elif not uri.startswith("${"):
            p = Path(uri).expanduser()
            out[nm] = (p if p.is_absolute() else (prj_dir / p)).resolve()
    return out


def _board_edge_bounds(tree: list) -> tuple[float, float, float, float] | None:
    pts: list[tuple[float, float]] = []
    for n in tree:
        if not (isinstance(n, list) and n and n[0] in ("gr_rect", "gr_line", "gr_poly", "gr_arc")):
            continue
        lyr = next((str(c[1]) for c in n[1:] if isinstance(c, list) and len(c) >= 2 and c[0] == "layer"), "")
        if lyr != "Edge.Cuts":
            continue
        for c in n[1:]:
            if isinstance(c, list) and len(c) >= 3 and c[0] in ("start", "end", "mid", "xy"):
                pts.append((float(c[1]), float(c[2])))
            elif isinstance(c, list) and c and c[0] == "pts":
                for pt in c[1:]:
                    if isinstance(pt, list) and len(pt) >= 3 and pt[0] == "xy":
                        pts.append((float(pt[1]), float(pt[2])))
    if not pts:
        return None
    return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)


def _paper_dims_mm(tree: list) -> tuple[str, float, float] | None:
    pnode = next((n for n in tree if isinstance(n, list) and len(n) >= 2 and n[0] == "paper"), None)
    if not pnode:
        return None
    kind = str(pnode[1])
    portrait = "portrait" in [str(x).lower() for x in pnode[2:]]
    if kind == "User" and len(pnode) >= 4:
        return "User", float(pnode[2]), float(pnode[3])
    if kind in _PAPER_SIZES_MM:
        w, h = _PAPER_SIZES_MM[kind]
        return (kind, h, w) if portrait else (kind, w, h)
    return None


def _smd_pads_with_rot(board: Board) -> tuple[list[dict], dict[str, dict[str, float]]]:
    """Return single-sided SMD copper pads in exact local frame (`w`, `h`, `rot`) and per-footprint paste totals."""
    from .pcbfile import _child, _val, footprint_pose
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    pads_out: list[dict] = []
    paste_area_by_ref: dict[str, dict[str, float]] = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fx, fy, frot = footprint_pose(fp)
        props = [x for x in fp if isinstance(x, list) and x and x[0] == "property" and len(x) > 2 and x[1] == "Reference"]
        ref = props[0][2] if props else (_val(fp, "fp_text") or "?")
        th = math.radians(frot)
        for pad in (x for x in fp if isinstance(x, list) and x and x[0] == "pad"):
            layers_nd = _child(pad, "layers")
            layers = [str(ly) for ly in (layers_nd[1:] if layers_nd else [])]
            size = _child(pad, "size")
            if not size or len(size) < 3:
                continue
            w, h = float(size[1]), float(size[2])
            if ("F.Paste" in layers or "B.Paste" in layers) and not any(ly.endswith(".Cu") for ly in layers):
                side = "F" if "F.Paste" in layers else "B"
                paste_area_by_ref.setdefault(ref, {})[side] = paste_area_by_ref.get(ref, {}).get(side, 0.0) + w * h
                continue
            copper = [ly for ly in layers if ly.endswith(".Cu")]
            if not copper or (("F.Cu" in copper) == ("B.Cu" in copper)):
                continue
            pat = _child(pad, "at")
            px, py = float(pat[1]), float(pat[2])
            prot = float(pat[3]) if len(pat) > 3 else frot
            n = _child(pad, "net")
            net_name = numbered.get(n[-1], n[-1]) if n else ""
            pads_out.append({
                "ref": ref,
                "name": f"{ref}.{pad[1]}",
                "net": net_name,
                "x": round(fx + px * math.cos(th) + py * math.sin(th), 5),
                "y": round(fy - px * math.sin(th) + py * math.cos(th), 5),
                "w": w,
                "h": h,
                "rot": prot,
                "shape": str(pad[3] if len(pad) > 3 else "rect"),
                "layers": copper,
                "paste_layers": [ly for ly in layers if ly in ("F.Paste", "B.Paste")],
            })
    return pads_out, paste_area_by_ref


def _rot_pad_edge_dist(pad: dict, vx: float, vy: float) -> float:
    """Exact distance from point `(vx, vy)` to the rotated pad rectangle (0.0 inside copper)."""
    t = math.radians(pad["rot"])
    dx, dy = vx - pad["x"], vy - pad["y"]
    u = dx * math.cos(t) - dy * math.sin(t)
    v = dx * math.sin(t) + dy * math.cos(t)
    if pad.get("shape") == "circle":
        return max(0.0, math.hypot(u, v) - min(pad["w"], pad["h"]) / 2.0)
    return math.hypot(max(abs(u) - pad["w"] / 2.0, 0.0), max(abs(v) - pad["h"] / 2.0, 0.0))


def audit_high_current_via_bottlenecks(
    board: Board,
    nets_cfg: dict[str, dict | float] | list[dict],
    *,
    min_current_a: float = 2.0,
    min_vias: int = 2,
    max_a_per_via: float = 1.5,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit high-current nets transitioning layers for single-via or under-paralleled via bottlenecks."""
    by_net_vias: dict[str, list] = {}
    by_net_layers: dict[str, set[str]] = {}
    for t in board.tracks:
        if not t.net:
            continue
        if t.kind == "via":
            by_net_vias.setdefault(t.net, []).append(t)
        elif t.layer:
            by_net_layers.setdefault(t.net, set()).add(t.layer)
    for z in board.zones():
        if not z["is_keepout"] and z["net"]:
            by_net_layers.setdefault(z["net"], set()).update(z["layers"])

    entries: list[tuple[str, dict]] = []
    if isinstance(nets_cfg, dict):
        for net, spec in nets_cfg.items():
            entries.append((str(net), spec if isinstance(spec, dict) else {"current_a": float(spec)}))
    else:
        for row in nets_cfg or ():
            if isinstance(row, dict) and row.get("net"):
                entries.append((str(row["net"]), row))

    findings: list[tuple[str, str, str]] = []
    summary: dict[str, dict] = {}
    for net, spec in entries:
        amps = float(spec.get("current_a", spec.get("amps", 0.0)) or 0.0)
        req_vias = max(int(spec.get("min_vias", min_vias)), math.ceil(amps / float(spec.get("max_a_per_via", max_a_per_via))) if amps > 0 else 0)
        vcount = len(by_net_vias.get(net, ()))
        layers_used = sorted(by_net_layers.get(net, set()))
        needs_check = vcount > 0 or len(layers_used) > 1 or bool(spec.get("require_vias", False))
        summary[net] = {"current_a": amps, "vias": vcount, "required_vias": req_vias, "layers": layers_used}
        if needs_check and (amps >= float(spec.get("min_current_a", min_current_a)) or "min_vias" in spec) and vcount < req_vias:
            findings.append((
                "rules:single_via_bottleneck",
                f"{net}: {amps:g} A rail has {vcount} via(s), below required {req_vias} parallel vias",
                "error",
            ))
    return summary, findings


def _rule_digest(p: Project) -> str:
    pack, std = _rule_profile(p)
    files = [pack / "manufacture" / (name + "_rules.yaml") for name in
             ("pcb_layout", "drc", "drawing_sheet", "footprint_library", "model_3d")]
    return _digest([std, p.section("rules"), [sha_file(f) if f.is_file() else ABSENT for f in files]])


def net_file_name(net: str, suffix: str, taken: set[str]) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", net).strip("_") or "net"
    name = f"{stem}{suffix}"
    if name.lower() in taken:
        name = f"{stem}-{hashlib.sha256(net.encode()).hexdigest()[:8]}{suffix}"
    taken.add(name.lower())
    return name
