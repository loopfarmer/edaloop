"""Native KiCad `.kicad_jobset` generation/execution and KiCad 10/11 build-variant resolution.

Structured after KiCad 10/11 native jobsets (`KiCAD-Prism/assets/Outputs.kicad_jobset`)
and KiCad build variants (`Variants` + `Kikakuka` `BUILDEXPR` / `Field#Variant` expressions).
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from . import toolchain
from .pcbfile import _child, _children, parse_sexpr

_NS = uuid.UUID("72a9b7b0-2c3d-4b88-96a1-8e2fd28f1a01")


def _job_id(name: str, kind: str) -> str:
    return str(uuid.uuid5(_NS, f"{name}:{kind}"))


def build_jobset(
    project_name: str,
    *,
    out_dir: str = "outputs",
    include_sch_pdf: bool = True,
    include_bom: bool = True,
    include_gerbers: bool = True,
    include_drill: bool = True,
    include_pos: bool = True,
    include_step: bool = True,
    variant: str | None = None,
) -> dict[str, Any]:
    """Build a KiCad `.kicad_jobset` document covering schematic, BOM, Gerber/drill, pick-and-place, and STEP."""
    jobs: list[dict[str, Any]] = []
    if include_sch_pdf:
        jobs.append({
            "id": _job_id(project_name, "sch_pdf"),
            "type": "sch_export_plot_pdf",
            "description": "Export schematic PDF",
            "settings": {
                "format": "pdf",
                "plot_all": True,
                "plot_drawing_sheet": True,
                "pdf_hierarchical_links": True,
                "pdf_property_popups": True,
                "page_size": "auto",
                "output_dir": "",
            },
        })
    if include_bom:
        jobs.append({
            "id": _job_id(project_name, "sch_bom"),
            "type": "sch_export_bom",
            "description": "Export grouped BOM CSV",
            "settings": {
                "bom_format_preset_name": "CSV",
                "exclude_dnp": False,
                "field_delimiter": ",",
                "fields_group_by": ["Value", "Footprint", "${DNP}", "${EXCLUDE_FROM_BOM}"],
                "fields_labels": ["#", "Reference", "Qty", "Value", "Footprint", "MPN", "Manufacturer", "Datasheet", "DNP"],
                "output_filename": f"{project_name}_bom.csv",
                **({"variant": variant} if variant else {}),
            },
        })
    if include_gerbers:
        jobs.append({
            "id": _job_id(project_name, "gerbers"),
            "type": "pcb_export_gerbers",
            "description": "Export fabrication Gerbers",
            "settings": {
                "create_gerber_job_file": True,
                "use_protel_file_extension": False,
                "use_x2_format": True,
                "precision": 5,
                "layers": [
                    "F.Cu", "In1.Cu", "In2.Cu", "B.Cu",
                    "F.Mask", "B.Mask", "F.Paste", "B.Paste",
                    "F.SilkS", "B.SilkS", "Cmts.User", "Edge.Cuts",
                ],
                "output_filename": "./gerbers/",
            },
        })
    if include_drill:
        jobs.append({
            "id": _job_id(project_name, "drill"),
            "type": "pcb_export_drill",
            "description": "Export Excellon drill & map files",
            "settings": {
                "format": "excellon",
                "units": "mm",
                "generate_map": True,
                "map_format": "pdf",
                "output_dir": "./gerbers/drill-data",
            },
        })
    if include_pos:
        jobs.append({
            "id": _job_id(project_name, "pos"),
            "type": "pcb_export_pos",
            "description": "Export SMT placement positions",
            "settings": {
                "format": "csv",
                "units": "mm",
                "side": "both",
                "single_file": False,
                "output_filename": "./pos/",
            },
        })
    if include_step:
        jobs.append({
            "id": _job_id(project_name, "step"),
            "type": "pcb_export_3d",
            "description": "Export 3D STEP assembly",
            "settings": {
                "format": "step",
                "subst_models": True,
                "export_board_body": True,
                "export_components": True,
                "overwrite": True,
                "output_filename": f"./{project_name}.step",
            },
        })

    dest_path = f"./{out_dir}/{variant}" if variant else f"./{out_dir}"
    return {
        "meta": {"version": 1},
        "jobs": jobs,
        "outputs": [
            {
                "id": _job_id(project_name, f"dest:{dest_path}"),
                "type": "folder",
                "description": f"Output folder ({dest_path})",
                "settings": {"output_path": dest_path},
                "only": [j["id"] for j in jobs],
            }
        ],
    }


def write_jobset(path: Path, project_name: str, **kwargs) -> Path:
    """Write a `.kicad_jobset` JSON file to `path`."""
    p = Path(path)
    p.write_text(json.dumps(build_jobset(project_name, **kwargs), indent=2) + "\n")
    return p


def run_jobset(jobset_path: Path, project_file: Path, *, timeout: int = 600) -> dict[str, Any]:
    """Execute `kicad-cli jobset run` against a KiCad project file."""
    cli = toolchain.paths()["kicad_cli"]
    jp = Path(jobset_path).resolve()
    pf = Path(project_file).resolve()
    cmd = [cli, "jobset", "run", "--stop-on-error", "-f", str(jp), str(pf)]
    r = toolchain.run(cmd, cwd=pf.parent, timeout=timeout)
    return {
        "ok": r.returncode == 0,
        "returncode": r.returncode,
        "stdout": r.stdout[-500:],
        "stderr": r.stderr[-500:],
    }


def _eval_buildexpr(expr: str, flags: set[str]) -> bool:
    """Evaluate a simple boolean expression like `(RF | ~LTE) & PROD` without eval."""
    tokens = re.findall(r"\(|\)|&|\||~|!|[A-Za-z0-9_.-]+", expr or "")
    if not tokens:
        return True
    pos = [0]

    def parse_or() -> bool:
        val = parse_and()
        while pos[0] < len(tokens) and tokens[pos[0]] == "|":
            pos[0] += 1
            val = parse_and() or val
        return val

    def parse_and() -> bool:
        val = parse_unary()
        while pos[0] < len(tokens) and tokens[pos[0]] == "&":
            pos[0] += 1
            val = parse_unary() and val
        return val

    def parse_unary() -> bool:
        if pos[0] < len(tokens) and tokens[pos[0]] in ("~", "!"):
            pos[0] += 1
            return not parse_unary()
        if pos[0] < len(tokens) and tokens[pos[0]] == "(":
            pos[0] += 1
            val = parse_or()
            if pos[0] < len(tokens) and tokens[pos[0]] == ")":
                pos[0] += 1
            return val
        if pos[0] >= len(tokens):
            return True
        tok = tokens[pos[0]]
        pos[0] += 1
        return tok in flags

    return parse_or()


def parse_variants(path: Path) -> dict[str, dict[str, Any]]:
    """Parse KiCad 10/11 build variants from `.kicad_pro`, `.kicad_sch`, or `edaloop.yaml`."""
    p = Path(path)
    variants: dict[str, dict[str, Any]] = {}
    if not p.exists():
        return variants

    pro = p if p.suffix == ".kicad_pro" else p.with_suffix(".kicad_pro")
    if pro.exists():
        try:
            data = json.loads(pro.read_text(errors="replace"))
        except json.JSONDecodeError:
            data = {}
        raw_vars = data.get("variants") or data.get("variant_definitions") or {}
        if isinstance(raw_vars, dict):
            for vname, vinfo in raw_vars.items():
                variants[str(vname)] = dict(vinfo) if isinstance(vinfo, dict) else {"flags": []}
        elif isinstance(raw_vars, list):
            for item in raw_vars:
                if isinstance(item, dict) and item.get("name"):
                    variants[str(item["name"])] = dict(item)

    sch = p if p.suffix == ".kicad_sch" else p.with_suffix(".kicad_sch")
    if sch.exists():
        root = parse_sexpr(sch.read_text(errors="replace"))
        if isinstance(root, list):
            for sym in _children(root, "symbol"):
                ref = ""
                buildexpr = ""
                var_props: dict[str, dict[str, str]] = {}
                for prop in _children(sym, "property"):
                    if len(prop) < 3:
                        continue
                    pn, pv = str(prop[1]), str(prop[2])
                    if pn == "Reference":
                        ref = pv
                    elif pn.upper() == "BUILDEXPR":
                        buildexpr = pv
                    elif "#" in pn:
                        base_f, _, vtag = pn.partition("#")
                        if "=" in vtag:
                            _, _, _v = vtag.partition("=")
                            vname = _v
                        else:
                            vname = vtag
                        var_props.setdefault(vname, {})[base_f] = pv
                if not ref:
                    continue
                if buildexpr:
                    variants.setdefault("_buildexpr", {})[ref] = buildexpr
                for vnode in _children(sym, "variant"):
                    if len(vnode) < 2:
                        continue
                    vname = str(vnode[1])
                    rec = variants.setdefault(vname, {}).setdefault("parts", {}).setdefault(ref, {})
                    dnp_node = _child(vnode, "dnp")
                    if dnp_node and len(dnp_node) >= 2:
                        rec["dnp"] = str(dnp_node[1]).lower() == "yes"
                    for vp in _children(vnode, "property"):
                        if len(vp) >= 3:
                            rec[str(vp[1]).lower()] = str(vp[2])
                for vname, overrides in var_props.items():
                    rec = variants.setdefault(vname, {}).setdefault("parts", {}).setdefault(ref, {})
                    for k, v in overrides.items():
                        rec[k.lower()] = v
    return variants


def resolve_variant_parts(
    parts: list[dict[str, Any]],
    variant: str | None,
    variant_defs: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Apply variant DNP & property/value overrides to a component list."""
    if not variant or not variant_defs:
        return [dict(p) for p in parts]
    vinfo = variant_defs.get(variant) or {}
    part_overrides = vinfo.get("parts") or {}
    flags = set(str(f) for f in (vinfo.get("flags") or [variant]))
    buildexprs = variant_defs.get("_buildexpr") or {}

    resolved: list[dict[str, Any]] = []
    for p in parts:
        item = dict(p)
        ref = str(item.get("ref") or "")
        if ref in buildexprs and not _eval_buildexpr(buildexprs[ref], flags):
            item["dnp"] = True
        if ref in part_overrides:
            ov = part_overrides[ref]
            if "dnp" in ov:
                item["dnp"] = bool(ov["dnp"])
            if ov.get("value") is not None:
                item["value"] = str(ov["value"])
            if ov.get("mpn") is not None:
                item["mpn"] = str(ov["mpn"])
        resolved.append(item)
    return resolved
