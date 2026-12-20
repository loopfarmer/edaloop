"""Synthetic tests covering generic PCB/RF/HDI/schematic rules EL-14 through EL-23."""
from __future__ import annotations

import math
from pathlib import Path

import pytest
import yaml

from edaloop import (
    assembly,
    checks,
    copper_hygiene,
    dru,
    fpmodel,
    hdi,
    layout_contracts,
    placement,
    rf_rules,
    route_classes,
    schematic,
)
from edaloop.pcbfile import Board, parse_sexpr
from edaloop.project import Project
from edaloop.scripts.kicad_pcb import Board as GeometryBoard


def _make_pack(root: Path) -> Path:
    pack = root / "rule_pack"
    (pack / "manufacture").mkdir(parents=True, exist_ok=True)
    (pack / "manufacture/std.yaml").write_text(
        "manufacturer: {name: GenericFab}\n"
        "published_capabilities:\n"
        "  mechanical_drill: {minimum_in: 0.006, preferred_design_mm: 0.254}\n"
        "  annular_ring: {class_2_min_in: 0.005, class_3_min_in: 0.007}\n"
        "engineering_defaults: {min_trace_mm: 0.1524, preferred_board_edge_copper_clearance_mm: 0.254}\n"
    )
    for fn in ("pcb_layout_rules.yaml", "drc_rules.yaml", "drawing_sheet_rules.yaml", "footprint_library_rules.yaml", "model_3d_rules.yaml"):
        (pack / "manufacture" / fn).write_text("schema_version: 1\n")
    return pack


def _write_step_box(path: Path, dx: float, dy: float, dz: float) -> Path:
    pts = [
        (0.0, 0.0, 0.0), (dx, 0.0, 0.0), (dx, dy, 0.0), (0.0, dy, 0.0),
        (0.0, 0.0, dz), (dx, 0.0, dz), (dx, dy, dz), (0.0, dy, dz),
    ]
    lines = ["ISO-10303-21;", "DATA;"]
    for idx, (x, y, z) in enumerate(pts, 1):
        lines.append(f"#{idx}=CARTESIAN_POINT('',({x},{y},{z}));")
    lines.extend(["ENDSEC;", "END-ISO-10303-21;"])
    path.write_text("\n".join(lines))
    return path


def _write_wrl_box(path: Path, dx_mm: float, dy_mm: float, dz_mm: float, *, inner_scale: float | None = None) -> Path:
    u = fpmodel.VRML_UNITS_PER_MM
    if inner_scale is not None:
        # Raw mm coords with explicit inner scale (e.g. 0.3937) inside VRML Transform.
        sx, sy, sz = dx_mm, dy_mm, dz_mm
        scale_line = f"  scale {inner_scale:.6f} {inner_scale:.6f} {inner_scale:.6f}\n"
    else:
        # Native KiCad VRML coordinates already divided by 2.54.
        sx, sy, sz = dx_mm * u, dy_mm * u, dz_mm * u
        scale_line = ""
    path.write_text(
        "#VRML V2.0 utf8\n"
        "Transform {\n"
        f"{scale_line}"
        "  children [ Shape { geometry IndexedFaceSet { coord Coordinate { point [\n"
        f"    0 0 0, {sx:.6f} 0 0, {sx:.6f} {sy:.6f} 0, 0 {sy:.6f} 0,\n"
        f"    0 0 {sz:.6f}, {sx:.6f} 0 {sz:.6f}, {sx:.6f} {sy:.6f} {sz:.6f}, 0 {sy:.6f} {sz:.6f}\n"
        "  ] } } } ]\n"
        "}\n"
    )
    return path


# ---------------------------------------------------------------- EL-14: 3D bbox orientation, mount parity, VRML 1/2.54

def test_el14_3d_orientation_mount_parity_and_vrml_scaling(tmp_path):
    # Native 1/2.54 VRML transform helper keeps outer scale [1, 1, 1] to prevent double-scaling.
    xf_native = fpmodel.vrml_model_transform((1.0, 2.0, 0.0), (0.0, 0.0, 90.0), native_vrml_units=True)
    assert xf_native["scale"] == [1.0, 1.0, 1.0]
    assert fpmodel.vrml_mm_to_units((2.54, 5.08, 0.0)) == pytest.approx((1.0, 2.0, 0.0))
    sexpr_ok = fpmodel.format_vrml_model_sexpr("${KIPRJMOD}/pkg.wrl", rotate_deg=(0, 0, 90))
    assert "(scale (xyz 1 1 1))" in sexpr_ok and "(rotate (xyz 0 0 90))" in sexpr_ok

    step_path = _write_step_box(tmp_path / "rect_pkg.step", 2.0, 6.0, 1.5)
    wrl_native = _write_wrl_box(tmp_path / "native_pkg.wrl", 6.0, 2.0, 1.5)
    wrl_inner = _write_wrl_box(tmp_path / "inner_scale.wrl", 6.0, 2.0, 1.5, inner_scale=fpmodel.VRML_UNITS_PER_MM)

    assert fpmodel.wrl_bbox_mm(wrl_native) == pytest.approx((6.0, 2.0, 1.5), abs=1e-2)
    assert fpmodel.wrl_bbox_mm(wrl_inner) == pytest.approx((6.0, 2.0, 1.5), abs=1e-2)
    assert fpmodel.detect_vrml_double_scale(wrl_native, (1.0, 1.0, 1.0), (6.0, 2.0)) is False
    assert fpmodel.detect_vrml_double_scale(wrl_native, (0.3937, 0.3937, 0.3937), (6.0, 2.0)) is True
    assert fpmodel.detect_vrml_double_scale(wrl_inner, (0.3937, 0.3937, 0.3937)) is True

    pack = _make_pack(tmp_path)
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20240108) (paper "A4") (net 0 "") (net 1 "SIG") (net 2 "GND")\n'
        '  (gr_rect (start 25 25) (end 80 65) (layer "Edge.Cuts"))\n'
        '  (footprint "Lib:Rect_SMD" (layer "F.Cu") (at 40 40) (attr smd)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at -2.5 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "SIG"))\n'
        '    (pad "2" smd rect (at 2.5 0) (size 1.0 1.2) (layers "F.Cu") (net 2 "GND"))\n'
        '    (model "${KIPRJMOD}/rect_pkg.step" (rotate (xyz 0 0 0))))\n'
        '  (footprint "Lib:Wrl_Part" (layer "F.Cu") (at 55 40) (attr smd)\n'
        '    (property "Reference" "U2")\n'
        '    (pad "1" smd rect (at -2.5 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "SIG"))\n'
        '    (pad "2" smd rect (at 2.5 0) (size 1.0 1.2) (layers "F.Cu") (net 2 "GND"))\n'
        '    (model "${KIPRJMOD}/native_pkg.wrl" (scale (xyz 0.3937 0.3937 0.3937))))\n'
        '  (footprint "Lib:Conn_THT" (layer "F.Cu") (at 68 40) (attr through_hole)\n'
        '    (property "Reference" "J1")\n'
        '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG")))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({"name": "el14", "board": "b.kicad_pcb", "rules": {"pack": str(pack), "profile": "manufacture/std.yaml"}})
    )
    out = checks.rules(Project(tmp_path))
    fids = {f.id for f in out.findings}
    assert {"rules:model_orientation_mismatch", "rules:vrml_double_scale", "rules:mount_style_parity"} <= fids

    # Rotating the 2x6 mm STEP by 90 deg fixes orientation parity cleanly.
    fp_good = parse_sexpr(
        '(footprint "Lib:Rect_SMD" (layer "F.Cu") (at 40 40) (attr smd)'
        ' (pad "1" smd rect (at -2.5 0) (size 1.0 1.2) (layers "F.Cu"))'
        ' (pad "2" smd rect (at 2.5 0) (size 1.0 1.2) (layers "F.Cu")))'
    )
    mnode_rot = parse_sexpr('(model "rect_pkg.step" (rotate (xyz 0 0 90)))')
    assert fpmodel.check_model_orientation_parity(fp_good, step_path, mnode_rot) is None
    assert fpmodel.check_mount_style_parity(fp_good) is None


# ---------------------------------------------------------------- EL-15: Perimeter connector outward facing

def test_el15_perimeter_connector_auto_outward_facing(tmp_path):
    pack = _make_pack(tmp_path)
    # J1 sits near the left edge (x=25); its courtyard extends inward (+X from pads) -> faces inward!
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20240108) (paper "A4") (net 0 "") (net 1 "SIG")\n'
        '  (gr_rect (start 25 25) (end 80 65) (layer "Edge.Cuts"))\n'
        '  (footprint "Connector_Coaxial:SMA_EdgeLaunch" (layer "F.Cu") (at 27 45)\n'
        '    (property "Reference" "J1")\n'
        '    (fp_rect (start 0 -3) (end 8 3) (layer "F.CrtYd"))\n'
        '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG")))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({
            "name": "el15",
            "board": "b.kicad_pcb",
            "rules": {"pack": str(pack), "profile": "manufacture/std.yaml", "check_edge_connector_facing": True},
        })
    )
    fids = {f.id for f in checks.rules(Project(tmp_path)).findings}
    assert "rules:connector_facing" in fids

    # Turning J1 by 180 deg moves courtyard outward toward the left board edge -> clean.
    pcb_ok = (tmp_path / "b.kicad_pcb").read_text().replace("(at 27 45)", "(at 27 45 180)")
    (tmp_path / "b.kicad_pcb").write_text(pcb_ok)
    assert list(assembly.check_perimeter_connector_facing(Board(tmp_path / "b.kicad_pcb"), (25, 25, 80, 65))) == []


# ---------------------------------------------------------------- EL-16: Diff-pair co-layer, via budget, DRU max gap

def test_el16_diff_pair_co_layer_via_budget_and_dru_max_gap(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    # Pair A: split layers (F.Cu vs B.Cu) -> co-layer mismatch.
    # Pair B: co-layer F.Cu -> B.Cu -> F.Cu -> B.Cu with 3 vias per leg -> exceeds nominal budget of 2.
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (31 "B.Cu" signal))\n'
        '  (net 1 "A_P") (net 2 "A_N") (net 3 "B_P") (net 4 "B_N") (net 5 "GND")\n'
        '  (segment (start 0 1) (end 10 1) (width 0.1) (layer "F.Cu") (net 1))\n'
        '  (segment (start 0 2) (end 10 2) (width 0.1) (layer "B.Cu") (net 2))\n'
        '  (segment (start 0 5) (end 3 5) (width 0.1) (layer "F.Cu") (net 3))\n'
        '  (via (at 3 5) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (segment (start 3 5) (end 6 5) (width 0.1) (layer "B.Cu") (net 3))\n'
        '  (via (at 6 5) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (segment (start 6 5) (end 9 5) (width 0.1) (layer "F.Cu") (net 3))\n'
        '  (via (at 9 5) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (segment (start 9 5) (end 12 5) (width 0.1) (layer "B.Cu") (net 3))\n'
        '  (segment (start 0 6) (end 3 6) (width 0.1) (layer "F.Cu") (net 4))\n'
        '  (via (at 3 6) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 4))\n'
        '  (segment (start 3 6) (end 6 6) (width 0.1) (layer "B.Cu") (net 4))\n'
        '  (via (at 6 6) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 4))\n'
        '  (segment (start 6 6) (end 9 6) (width 0.1) (layer "F.Cu") (net 4))\n'
        '  (via (at 9 6) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 4))\n'
        '  (segment (start 9 6) (end 12 6) (width 0.1) (layer "B.Cu") (net 4))\n'
        ')\n'
    )
    metrics, findings = hdi.audit_diff_pairs(Board(pcb), {"max_vias_per_leg": 2})
    fids = {fid for fid, _, _ in findings}
    assert "hdi:diff_pair_layer_mismatch" in fids
    assert "hdi:diff_pair_excess_vias" in fids
    assert metrics["pairs"]["A"]["co_layer"] is False
    assert metrics["pairs"]["B"]["co_layer"] is True

    # .kicad_dru (max ...) diff-pair gap round-trip & validation.
    dru_text = dru.generate_dru({
        "diff_pair_gaps": [{"name": "DP_100", "netclass": "DIFF_100", "min_mm": 0.10, "opt_mm": 0.14, "max_mm": 0.25}]
    })
    assert "(constraint diff_pair_gap (min 0.1000mm) (opt 0.1400mm) (max 0.2500mm))" in dru_text
    rs = dru.parse_dru(dru_text)
    assert len(rs.diff_pair_gaps) == 1 and rs.diff_pair_gaps[0].max_mm == pytest.approx(0.25)
    assert dru.validate_diff_pair_gap_rules(rs) == []

    # Missing (max ...) bound triggers hdi:dru_diff_pair_gap through @check("hdi").
    (tmp_path / "b.kicad_dru").write_text(
        '(version 1)\n(rule "NoMax" (constraint diff_pair_gap (min 0.12mm)) (condition "A.NetClass == \'DIFF\'") (severity error))\n'
    )
    (tmp_path / "edaloop.yaml").write_text(yaml.safe_dump({"name": "el16", "board": "b.kicad_pcb", "hdi": {"require_dru_diff_pair_max_gap": True}}))
    ev = checks.run_check(Project(tmp_path), "hdi")
    assert any(f["id"] == "hdi:dru_diff_pair_gap" for f in ev.findings)
    assert "b.kicad_dru" in ev.inputs


# ---------------------------------------------------------------- EL-17 & EL-18: route_geometry + axial pad exits

def test_el17_el18_route_geometry_check_and_axial_escape_stub(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 1 "SIG") (net 2 "GND")\n'
        '  (footprint "Lib:IC" (layer "F.Cu") (at 5 5)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 0.4) (layers "F.Cu") (net 1 "SIG"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 0.4) (layers "F.Cu") (net 2 "GND")))\n'
        '  (segment (start 4 5) (end 3.11 5.25) (width 0.15) (layer "F.Cu") (net 1))\n'
        '  (segment (start 3.11 5.25) (end 3.11 5.5) (width 0.15) (layer "F.Cu") (net 1))\n'
        '  (segment (start 3.11 5.5) (end 2.86 5.5) (width 0.15) (layer "F.Cu") (net 1))\n'
        '  (segment (start 2.86 5.5) (end 2.86 5.75) (width 0.15) (layer "F.Cu") (net 1))\n'
        '  (segment (start 2.86 5.75) (end 2.61 5.75) (width 0.15) (layer "F.Cu") (net 1))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({"name": "el17", "board": "b.kicad_pcb", "route_geometry": {"grid_mm": 0.025, "auto_pad_exits": True}})
    )
    ev = checks.run_check(Project(tmp_path), "route_geometry")
    fids = {f["id"] for f in ev.findings}
    assert {"route:non_octilinear_angle", "route:sawtooth_burst", "route:off_grid", "route:angled_pad_exit"} <= fids

    # Axial escape stub helper exits straight along -X past the pad end onto the 0.025 mm grid.
    pads = Board(pcb).all_pads()
    p1 = next(p for p in pads if p["name"] == "U1.1")
    own = [p for p in pads if p is not p1]
    stub = route_classes.axial_pad_escape_stub(p1, own, width_mm=0.15, grid_mm=0.025)
    assert stub["direction"] == (-1, 0)
    assert stub["end"][1] == pytest.approx(5.0)
    assert stub["end"][0] <= 4.0 - 0.5 - 0.075 + 1e-9
    assert abs(math.remainder(stub["end"][0], 0.025)) < 1e-9

    # Replace bad traces with clean axial exit + 45 deg octilinear run on 0.025 mm grid -> zero findings.
    pcb_clean = tmp_path / "clean.kicad_pcb"
    pcb_clean.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 1 "SIG") (net 2 "GND")\n'
        '  (footprint "Lib:IC" (layer "F.Cu") (at 5 5)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 0.4) (layers "F.Cu") (net 1 "SIG"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 0.4) (layers "F.Cu") (net 2 "GND")))\n'
        f'  (segment (start {stub["start"][0]} {stub["start"][1]}) (end {stub["end"][0]} {stub["end"][1]}) (width 0.15) (layer "F.Cu") (net 1))\n'
        f'  (segment (start {stub["end"][0]} {stub["end"][1]}) (end {stub["end"][0] - 1.0} {stub["end"][1] + 1.0}) (width 0.15) (layer "F.Cu") (net 1))\n'
        ')\n'
    )
    _, clean_f = layout_contracts.audit_route_geometry(Board(pcb_clean), {"grid_mm": 0.025, "auto_pad_exits": True})
    assert clean_f == []


# ---------------------------------------------------------------- EL-19: <1.0 mm^2 ban, EP paste/drill/tent, shunt, HS conn, power bottleneck

def test_el19_ep_separation_paste_drill_tenting_and_via_audits(tmp_path):
    # 0.80 x 1.60 mm = 1.28 mm^2 DFN-8 exposed thermal paddle -> ALLOWED (>= 1.0 mm^2).
    # 0.90 x 0.90 mm = 0.81 mm^2 non-EP SMD pad -> BANNED (< 1.0 mm^2).
    assert rf_rules.is_exposed_thermal_paddle({"net": "GND", "w": 0.80, "h": 1.60}) is True
    assert rf_rules.is_exposed_thermal_paddle({"net": "GND", "w": 0.90, "h": 0.90}) is False
    assert rf_rules.is_exposed_thermal_paddle({"net": "SIG", "w": 2.00, "h": 2.00}) is False

    pack = _make_pack(tmp_path)
    # U1 has 2.0 x 2.0 mm (4.0 mm^2) EP with custom fp_poly F.Paste windows covering 50% (two 1.0 x 2.0? no, 4 corner panes),
    # one via at (20, 20) with drill=0.26 (r=0.13); pane edge at x=20.18 -> clearance = 0.05 mm (< 0.10 mm) AND untented!
    # Also C1 has 0.90 x 0.90 mm (0.81 mm^2 < 1.0 mm^2) GND pad with drill inside -> via_in_pad error!
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20240108) (paper "A4") (net 0 "") (net 1 "RF") (net 2 "GND") (net 3 "P12V")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (gr_rect (start 25 25) (end 85 75) (layer "Edge.Cuts"))\n'
        '  (footprint "Lib:DFN" (layer "F.Cu") (at 40 40)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "9" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu" "F.Mask") (net 2 "GND"))\n'
        '    (fp_poly (pts (xy -0.95 -0.95) (xy -0.18 -0.95) (xy -0.18 0.95) (xy -0.95 0.95)) (layer "F.Paste") (fill yes))\n'
        '    (fp_poly (pts (xy 0.18 -0.95) (xy 0.95 -0.95) (xy 0.95 0.95) (xy 0.18 0.95)) (layer "F.Paste") (fill yes)))\n'
        '  (via (at 40 40) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (footprint "Lib:SMD_Small" (layer "F.Cu") (at 55 40)\n'
        '    (property "Reference" "C1")\n'
        '    (pad "1" smd rect (at -1.0 0) (size 0.90 0.90) (layers "F.Cu") (net 1 "RF"))\n'
        '    (pad "2" smd rect (at 1.0 0) (size 0.90 0.90) (layers "F.Cu") (net 2 "GND")))\n'
        '  (via (at 56 40) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (footprint "Lib:HS_Conn" (layer "F.Cu") (at 70 40)\n'
        '    (property "Reference" "J_HS1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.4 0.8) (layers "F.Cu") (net 2 "GND")))\n'
        '  (via (at 72.0 40) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (segment (start 30 60) (end 50 60) (width 1.0) (layer "F.Cu") (net 3))\n'
        '  (via (at 50 60) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (segment (start 50 60) (end 70 60) (width 1.0) (layer "B.Cu") (net 3))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({
            "name": "el19",
            "board": "b.kicad_pcb",
            "rules": {
                "pack": str(pack),
                "profile": "manufacture/std.yaml",
                "check_paddle_paste_drill": True,
                "require_paddle_back_tenting": True,
                "hs_connectors": ["J_HS1"],
                "high_current_vias": {"P12V": {"current_a": 4.0, "min_vias": 3}},
            },
        })
    )
    out = checks.rules(Project(tmp_path))
    fids = {f.id for f in out.findings}
    assert "rules:via_in_pad" in fids
    assert "rules:paddle_paste_drill_clearance" in fids
    assert "rules:paddle_back_tenting" in fids
    assert "rules:hs_connector_gnd_via" in fids
    assert "rules:single_via_bottleneck" in fids

    # Passing case: pull paste panes to >= 0.26 mm from center (0.26 - 0.13 = 0.13 mm >= 0.10 mm, 50% area) + back tenting.
    pcb_ok = tmp_path / "ep_ok.kicad_pcb"
    pcb_ok.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 2 "GND")\n'
        '  (footprint "Lib:DFN" (layer "F.Cu") (at 40 40)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "9" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu" "F.Mask") (net 2 "GND"))\n'
        '    (fp_poly (pts (xy -0.95 -0.80) (xy -0.30 -0.80) (xy -0.30 0.80) (xy -0.95 0.80)) (layer "F.Paste") (fill yes))\n'
        '    (fp_poly (pts (xy 0.30 -0.80) (xy 0.95 -0.80) (xy 0.95 0.80) (xy 0.30 0.80)) (layer "F.Paste") (fill yes)))\n'
        '  (via (at 40 40) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (tenting (front no) (back yes)) (net 2))\n'
        ')\n'
    )
    ep_m, ep_f = rf_rules.audit_exposed_paddle_paste_and_tenting(Board(pcb_ok), require_back_tenting=True)
    assert ep_m["paddles_checked"] == 1 and ep_f == []

    # Shunt >= 2 GND vias & pad-edge tangency check.
    pads = [
        {"ref": "C2", "pad": "1", "net": "RF", "x": 10.0, "y": 10.0, "w": 0.5, "h": 0.5, "rot": 0.0, "drill": 0.0},
        {"ref": "C2", "pad": "2", "net": "GND", "x": 11.0, "y": 10.0, "w": 0.5, "h": 0.5, "rot": 0.0, "drill": 0.0},
    ]
    from edaloop.pcbfile import Track
    one_stub_via = [Track("via", "GND", "F.Cu", (11.75, 10.0), (11.75, 10.0), 0.60, 0.26, False, "through", ("F.Cu", "B.Cu"))]
    _, sv_bad = rf_rules.audit_shunt_gnd_vias(one_stub_via, pads, {"RF"}, min_vias=2, max_tangent_mm=0.05)
    assert {"rf_layout:shunt_gnd_vias", "rf_layout:via_tangency"} <= {f[0] for f in sv_bad}

    twin_tangent = [
        Track("via", "GND", "F.Cu", (11.55, 9.6), (11.55, 9.6), 0.62, 0.26, False, "through", ("F.Cu", "B.Cu")),
        Track("via", "GND", "F.Cu", (11.55, 10.4), (11.55, 10.4), 0.62, 0.26, False, "through", ("F.Cu", "B.Cu")),
    ]
    _, sv_ok = rf_rules.audit_shunt_gnd_vias(twin_tangent, pads, {"RF"}, min_vias=2, max_tangent_mm=0.05)
    assert sv_ok == []


# ---------------------------------------------------------------- EL-20: bias_shunt_stub, continuous CPWG fence, orthogonal inductors

def test_el20_bias_stub_continuous_fence_and_orthogonal_inductors(tmp_path):
    pads = [
        {"ref": "J1", "pad": "1", "net": "RF1", "x": 0.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "C1", "pad": "1", "net": "RF1", "x": 4.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "C1", "pad": "2", "net": "RF2", "x": 5.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "J2", "pad": "1", "net": "RF2", "x": 10.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        # Bias choke hanging 1.2 mm off RF1 spine -> violates <= 0.30 mm!
        {"ref": "L1", "pad": "1", "net": "RF1", "x": 2.0, "y": 11.2, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "L1", "pad": "2", "net": "BIAS", "x": 2.0, "y": 12.6, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        # Orthogonal unshielded filter inductors L2 (horizontal) & L3 (vertical) in T-coupling
        {"ref": "L2", "pad": "1", "net": "F1", "x": 20.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "L2", "pad": "2", "net": "F2", "x": 22.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "L3", "pad": "1", "net": "F2", "x": 24.0, "y": 9.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
        {"ref": "L3", "pad": "2", "net": "F3", "x": 24.0, "y": 11.0, "w": 0.6, "h": 0.6, "rot": 0.0, "front": True},
    ]
    chains = [("RF1", "J1.1", "C1.1"), ("RF2", "C1.2", "J2.1")]

    # 1. rf:bias_shunt_stub (<= 0.30 mm)
    bs_m, bs_f = rf_rules.audit_bias_shunt_stubs(pads, chains, max_stub_mm=0.30)
    assert bs_m["violations"] == 1 and bs_f[0][0] == "rf:bias_shunt_stub"
    pads[4]["y"] = 10.15
    assert rf_rules.audit_bias_shunt_stubs(pads, chains, max_stub_mm=0.30)[1] == []

    # 2. Continuous CPWG fence gap across passive bay (x=0..10 with gap around C1 at x=3..7)
    from edaloop.pcbfile import Track
    vias_gapped = [
        Track("via", "GND", "F.Cu", (x, y), (x, y), 0.5, 0.25, False, "through", ("F.Cu", "B.Cu"))
        for x in (1.0, 2.0, 8.0, 9.0) for y in (8.8, 11.2)
    ]
    cf_m, cf_f = rf_rules.continuous_cpwg_fence_gaps(vias_gapped, pads, chains, pitch_mm=1.5, band_mm=2.0, max_gap_mm=2.5)
    assert cf_m["corridors"] == 1 and any(f[0] == "rf:cpwg_fence_gap" for f in cf_f)
    vias_dense = [
        Track("via", "GND", "F.Cu", (x, y), (x, y), 0.5, 0.25, False, "through", ("F.Cu", "B.Cu"))
        for x in (1.5, 3.0, 4.5, 6.0, 7.5, 9.0) for y in (8.8, 11.2)
    ]
    assert rf_rules.continuous_cpwg_fence_gaps(vias_dense, pads, chains, pitch_mm=1.5, band_mm=2.0, max_gap_mm=2.5)[1] == []

    # 3. Orthogonal inductor proximity in rf_rules AND placement critic.
    in_m, in_f = rf_rules.audit_orthogonal_inductors(pads, inductor_refs=["L2", "L3"], reach_mm=3.0, axis_offset_mm=0.25)
    assert len(in_m["coupled_pairs"]) == 1 and in_f[0][0] == "rf:inductor_t_coupling"

    pcb = tmp_path / "ind.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 1 "RF") (net 2 "N2") (net 3 "N3")\n'
        '  (footprint "L:L" (at 20 10) (property "Reference" "L2")'
        '    (pad "1" smd rect (at -1 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "RF"))'
        '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "N2")))\n'
        '  (footprint "L:L" (at 23 10) (property "Reference" "L3")'
        '    (pad "1" smd rect (at 0 -1) (size 0.5 0.5) (layers "F.Cu") (net 2 "N2"))'
        '    (pad "2" smd rect (at 0 1) (size 0.5 0.5) (layers "F.Cu") (net 3 "N3")))\n'
        ')\n'
    )
    crit = placement.critique(GeometryBoard(str(pcb)), [], cfg={"unshielded_inductors": ["L2", "L3"]})
    assert crit.metrics["inductor_t_coupling"] == 1
    assert any(fid == "placement:inductor_t_coupling:L2:L3" for fid, _, _ in crit.findings)


# ---------------------------------------------------------------- EL-21: copper_hygiene multi-spoke, parallel, inner switch node

def test_el21_copper_hygiene_power_and_inner_switch_node(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (4 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 1 "P5V") (net 2 "SW_BUCK1")\n'
        '  (segment (start 1 5) (end 5 5) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 5 5) (end 9 5) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 5 5) (end 5 8) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 1 6) (end 5 6) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 1 5) (end 1 6) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 5 5) (end 5 6) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 10 10) (end 14 10) (width 0.4) (layer "In2.Cu") (net 2))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({
            "name": "el21",
            "board": "b.kicad_pcb",
            "copper_hygiene": {"power_nets": ["P5V"], "switch_nets": ["SW_BUCK1"], "parallel_gap_mm": 1.2},
        })
    )
    ev = checks.run_check(Project(tmp_path), "copper_hygiene")
    fids = {f["id"] for f in ev.findings}
    assert {"copper:multi_spoke_fanout", "copper:parallel_redundant_trace", "copper:inner_switch_node"} <= fids
    assert ev.metrics["multi_spoke_fanouts"] >= 1
    assert ev.metrics["parallel_redundant_traces"] >= 1
    assert ev.metrics["inner_switch_nodes"] == 1

    # Moving SW_BUCK1 solely to F.Cu clears copper:inner_switch_node.
    pcb.write_text(pcb.read_text().replace('(layer "In2.Cu") (net 2)', '(layer "F.Cu") (net 2)'))
    assert copper_hygiene.find_inner_switch_nodes(Board(pcb), ["SW_BUCK1"]) == []


# ---------------------------------------------------------------- EL-22: schematic_readability coverage + sheet utilization

def test_el22_schematic_readability_coverage_and_utilization(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text("(kicad_pcb (setup))")
    (tmp_path / "b.kicad_sch").write_text(
        '(kicad_sch (version 20250114) (paper "A1")\n'
        '  (symbol (at 40 40 0) (in_bom yes) (dnp no)\n'
        '    (property "Reference" "U1" (at 40 35 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Value" "AMP" (at 40 38 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "MPN" "AMP-100" (at 40 42 0) (effects (font (size 1.27 1.27)))))\n'
        ')\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        yaml.safe_dump({"name": "el22", "board": "b.kicad_pcb", "schematic": "b.kicad_sch", "schematic_readability": {"min_utilization": 0.10}})
    )
    util = schematic.sheet_utilization(parse_sexpr((tmp_path / "b.kicad_sch").read_text()))
    assert util is not None and util["paper"] == "A1" and util["utilization"] < 0.05

    ev = checks.run_check(Project(tmp_path), "schematic_readability")
    assert ev.metrics["value_coverage"] == 1.0 and ev.metrics["mpn_coverage"] == 1.0
    assert any(f["id"].startswith("sheet:utilization_low:") for f in ev.findings)


# ---------------------------------------------------------------- EL-23: Port low-C ESD protection & Bias-T V_RWM margin

def test_el23_port_esd_protection_and_bias_t_vrwm_margin(tmp_path):
    pads = [
        {"ref": "J1", "pad": "1", "net": "RF_PORT", "x": 1.0, "y": 10.0, "w": 0.8, "h": 0.8, "rot": 0.0},
        {"ref": "D1", "pad": "1", "net": "RF_PORT", "x": 3.0, "y": 10.0, "w": 0.5, "h": 0.5, "rot": 0.0},
        {"ref": "D1", "pad": "2", "net": "GND", "x": 4.0, "y": 10.0, "w": 0.5, "h": 0.5, "rot": 0.0},
        {"ref": "J2", "pad": "1", "net": "RF_UNPROT", "x": 1.0, "y": 20.0, "w": 0.8, "h": 0.8, "rot": 0.0},
    ]
    parts = {"D1": {"mpn": "ESD_ULTRA_LOW_C"}}

    # Passing Bias-T port: 0.25 pF <= 0.5 pF, V_RWM = 15 V > 12 V DC bias.
    cfg_ok = {
        "J1.1": {
            "esd_ref": "D1",
            "v_dc_bias_max_v": 12.0,
            "max_distance_mm": 3.0,
            "ratings": {"ESD_ULTRA_LOW_C": {"capacitance_pf": 0.25, "vrwm_v": 15.0}},
        }
    }
    res_ok, find_ok = rf_rules.audit_port_esd_protection(pads, parts, cfg_ok)
    assert find_ok == [] and res_ok["ports"]["J1.1"]["ok"] is True

    # Failing cases: high capacitance (0.9 pF > 0.5 pF), insufficient V_RWM (12 V <= 12 V DC bias), and missing ESD on J2.
    cfg_bad = {
        "J1.1": {
            "esd_ref": "D1",
            "v_dc_bias_max_v": 12.0,
            "ratings": {"ESD_ULTRA_LOW_C": {"capacitance_pf": 0.90, "vrwm_v": 12.0}},
        },
        "J2.1": {"v_dc_bias_max_v": 5.0},
    }
    _, find_bad = rf_rules.audit_port_esd_protection(pads, parts, cfg_bad)
    fids = {f[0] for f in find_bad}
    assert {"rf:port_esd_protection", "rf:bias_t_vrwm_margin"} <= fids


def test_arc_track_length_skew_and_route_grid_exemption(tmp_path):
    import math

    from edaloop import hdi, layout_contracts
    from edaloop.pcbfile import Board, BoardEditor

    r = 1.0
    # Quarter circle from (0, 1) through (sqrt(2)/2, sqrt(2)/2) to (1, 0): length = pi/2 * 1.0
    xm = r * math.sqrt(0.5)
    pcb_path = tmp_path / "arc_dp.kicad_pcb"
    pcb_path.write_text(
        '(kicad_pcb (version 20240108) (paper "A4") (net 0 "") (net 1 "DP_P") (net 2 "DP_N")\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))\n'
        '  (segment (start 0 0) (end 1 0) (width 0.12) (layer "In1.Cu") (net 1))\n'
        '  (segment (start 0 0) (end 1 0) (width 0.12) (layer "In1.Cu") (net 2))\n'
        ')\n'
    )
    ed = BoardEditor(pcb_path)
    ed.add_arcs([{"net": "DP_P", "layer": "In1.Cu", "start": (0.0, 1.0), "mid": (xm, xm), "end": (1.0, 0.0), "width": 0.12}])
    ed.save()

    brd = Board(pcb_path)
    arcs = [t for t in brd.tracks if t.kind == "arc"]
    assert len(arcs) == 1
    assert abs(arcs[0].length_mm() - (math.pi * 0.5 * r)) < 1e-4

    # Straight DP_N is 1.0 mm; DP_P is 1.0 + pi/2 mm -> audit_diff_pairs uses exact arc length.
    m_dp, _ = hdi.audit_diff_pairs(brd, {"auto_discover": True, "max_skew_mm": 0.5})
    assert abs(m_dp["pairs"]["DP"]["pos_mm"] - (1.0 + math.pi * 0.5)) < 1e-3
    assert abs(m_dp["pairs"]["DP"]["skew_mm"] - (math.pi * 0.5)) < 1e-3

    # Arc endpoints on tangent-trimmed straight segments are exempt from route:off_grid.
    pcb_grid = tmp_path / "arc_grid.kicad_pcb"
    t_off = round(0.5 * math.tan(math.radians(22.5)), 4)
    p1 = (round(2.0 - t_off, 4), 1.0)
    p2 = (round(2.0 + t_off * math.sqrt(0.5), 4), round(1.0 + t_off * math.sqrt(0.5), 4))
    pcb_grid.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 1 "SIG")\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))\n'
        f'  (segment (start 0.0 1.0) (end {p1[0]:.4f} {p1[1]:.4f}) (width 0.12) (layer "In1.Cu") (net 1))\n'
        f'  (arc (start {p1[0]:.4f} {p1[1]:.4f}) (mid 2.0 1.08) (end {p2[0]:.4f} {p2[1]:.4f}) (width 0.12) (layer "In1.Cu") (net 1))\n'
        f'  (segment (start {p2[0]:.4f} {p2[1]:.4f}) (end 3.0 2.0) (width 0.12) (layer "In1.Cu") (net 1))\n'
        ')\n'
    )
    mg, fg = layout_contracts.audit_route_geometry(Board(pcb_grid), {"grid_mm": 0.025, "nets": ["SIG"]})
    assert mg["off_grid"] == 0, fg


def test_hsi_antipad_trimmed_segment_empty_not_split_plane(tmp_path):
    from edaloop import hdi
    from edaloop.pcbfile import Board

    # Via at (5, 5) size=0.41 (r=0.205) + antipad_clearance_mm=0.165 -> exempt disk r=0.370.
    # Segment (5.0, 5.0)->(5.30, 5.0) is fully inside the exempt disk (difference is EMPTY) -> no split_plane!
    # Segment (5.0, 5.0)->(6.50, 5.0) exits past the antipad over a void in In1.Cu -> must flag split_plane.
    pcb_path = tmp_path / "hsi_empty_ref.kicad_pcb"
    pcb_path.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 1 "GND") (net 2 "SIG_SHORT") (net 3 "SIG_LONG")\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (via (at 5.0 5.0) (size 0.41) (drill 0.205) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (segment (start 5.0 5.0) (end 5.30 5.0) (width 0.12) (layer "In2.Cu") (net 2))\n'
        '  (via (at 15.0 5.0) (size 0.41) (drill 0.205) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (segment (start 15.0 5.0) (end 16.50 5.0) (width 0.12) (layer "In2.Cu") (net 3))\n'
        '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 4 0) (xy 4 10) (xy 0 10))))\n'
        ')\n'
    )
    _, findings = hdi.audit_hsi_integrity(
        Board(pcb_path),
        {
            "reference_planes": {"In2.Cu": ["In1.Cu"]},
            "antipad_clearance_mm": 0.165,
            "hsi_clocks": ["SIG_SHORT", "SIG_LONG"],
        },
    )
    sp_ids = {f[0] for f in findings if f[0].startswith("hsi:split_plane:")}
    assert "hsi:split_plane:SIG_SHORT" not in sp_ids
    assert "hsi:split_plane:SIG_LONG" in sp_ids

    # Tangent arc starting 0.305 mm from its own-net via (inside r=0.205+0.165=0.370 mm antipad)
    # whose remainder lies over filled In1.Cu GND copper must NOT flag hsi:split_plane.
    pcb_arc = tmp_path / "hsi_tangent_arc.kicad_pcb"
    pcb_arc.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 1 "GND") (net 2 "SIG_ARC")\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (via (at 5.0 5.0) (size 0.41) (drill 0.205) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (segment (start 5.0 5.0) (end 5.0 5.305) (width 0.12) (layer "In2.Cu") (net 2))\n'
        '  (arc (start 5.0 5.305) (mid 5.04 5.45) (end 5.1025 5.5525) (width 0.12) (layer "In2.Cu") (net 2))\n'
        '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 4.7 0) (xy 4.7 4.7) (xy 5.3 4.7) (xy 5.3 5.3) (xy 4.7 5.3) (xy 4.7 10) (xy 0 10)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 0 5.35) (xy 20 5.35) (xy 20 10) (xy 0 10)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 5.35 0) (xy 20 0) (xy 20 10) (xy 5.35 10))))\n'
        ')\n'
    )
    _, f_arc = hdi.audit_hsi_integrity(
        Board(pcb_arc),
        {
            "reference_planes": {"In2.Cu": ["In1.Cu"]},
            "antipad_clearance_mm": 0.165,
            "hsi_clocks": ["SIG_ARC"],
        },
    )
    assert not any(f[0].startswith("hsi:split_plane:") for f in f_arc), f_arc


def test_dual_stripline_ref_planes_and_broadside_crosstalk(tmp_path):
    from edaloop import hdi
    from edaloop.pcbfile import Board

    pcb_path = tmp_path / "dual_strip.kicad_pcb"
    pcb_path.write_text(
        '(kicad_pcb (version 20240108) (net 0 "") (net 1 "GND") (net 2 "SIG_A") (net 3 "SIG_B") (net 4 "SIG_C") (net 5 "SIG_D")\n'
        '  (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (4 "In2.Cu" signal) (6 "In3.Cu" signal) (8 "In4.Cu" power) (31 "B.Cu" signal))\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.085) (epsilon_r 3.52))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 2" (type "core") (thickness 0.076) (epsilon_r 3.58))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.018))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.232) (epsilon_r 3.58))\n'
        '    (layer "In3.Cu" (type "copper") (thickness 0.018))\n'
        '    (layer "dielectric 4" (type "core") (thickness 0.076) (epsilon_r 3.58))\n'
        '    (layer "In4.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 5" (type "prepreg") (thickness 0.085) (epsilon_r 3.52))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
        '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 30) (xy 0 30)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 30) (xy 0 30))))\n'
        '  (zone (net 1) (net_name "GND") (layer "In4.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 30) (xy 0 30)))\n'
        '    (filled_polygon (layer "In4.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 30) (xy 0 30))))\n'
        # Orthogonal crossing (0 violations): SIG_A horizontal on In2, SIG_B vertical on In3
        '  (segment (start 2 5) (end 18 5) (width 0.1) (layer "In2.Cu") (net 2))\n'
        '  (segment (start 10 1) (end 10 9) (width 0.1) (layer "In3.Cu") (net 3))\n'
        # Long direct broadside overlap (12 mm >= 10 mm -> error): SIG_C on In2 over SIG_D on In3
        '  (segment (start 2 20) (end 14 20) (width 0.1) (layer "In2.Cu") (net 4))\n'
        '  (segment (start 2 20) (end 14 20) (width 0.1) (layer "In3.Cu") (net 5))\n'
        ')\n'
    )
    brd = Board(pcb_path)
    ltypes = brd.copper_layer_types()
    assert ltypes["In1.Cu"] == "power" and ltypes["In2.Cu"] == "signal" and ltypes["In3.Cu"] == "signal"
    assert brd.layer_distance_mm("In1.Cu", "In2.Cu") == pytest.approx(0.076)
    assert brd.layer_distance_mm("In2.Cu", "In3.Cu") == pytest.approx(0.232)
    assert brd.layer_distance_mm("In2.Cu", "In4.Cu") == pytest.approx(0.232 + 0.018 + 0.076)
    refs = hdi._ref_planes_by_layer(brd)
    assert refs["In2.Cu"] == ["In1.Cu", "In4.Cu"]
    assert refs["In3.Cu"] == ["In1.Cu", "In4.Cu"]

    metrics, findings = hdi.audit_hsi_integrity(brd, {"hsi_clocks": ["SIG_A", "SIG_B", "SIG_C", "SIG_D"]})
    assert metrics["split_crossings"] == 0, findings
    assert not any(f[0].startswith("hsi:unverified_reference") for f in findings), findings
    bs = [f for f in findings if f[0].startswith("hsi:broadside_crosstalk:")]
    assert len(bs) == 1 and bs[0][2] == "error", bs
    assert "SIG_D" in bs[0][0] and "SIG_C" in bs[0][0]
    assert metrics["broadside_crosstalk_violations"] == 1

    # Shorten overlap to 6 mm -> warning, not error.
    pcb_warn = tmp_path / "dual_strip_warn.kicad_pcb"
    pcb_warn.write_text(pcb_path.read_text().replace("(end 14 20)", "(end 8 20)"))
    m_w, f_w = hdi.audit_hsi_integrity(Board(pcb_warn), {"hsi_clocks": ["SIG_C", "SIG_D"]})
    bs_w = [f for f in f_w if f[0].startswith("hsi:broadside_crosstalk:")]
    assert m_w["broadside_crosstalk_violations"] == 1 and len(bs_w) == 1 and bs_w[0][2] == "warning", bs_w


def test_declared_vs_stackup_thickness_mismatch(tmp_path):
    from edaloop import checks
    from edaloop.pcbfile import Board
    from edaloop.project import Project

    def _write_board(path, declared: float, prepreg: float) -> None:
        path.write_text(
            '(kicad_pcb (version 20240108)\n'
            f'  (general (thickness {declared}))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (setup (stackup\n'
            '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
            f'    (layer "dielectric 1" (type "core") (thickness {prepreg}) (epsilon_r 3.6))\n'
            '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
            '  ))\n'
            '  (gr_rect (start 25 25) (end 55 45) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            ')\n'
        )

    bad_dir = tmp_path / "bad_th"
    bad_dir.mkdir()
    bad_pcb = bad_dir / "board.kicad_pcb"
    _write_board(bad_pcb, declared=1.80, prepreg=1.53)
    b_bad = Board(bad_pcb)
    assert b_bad.declared_thickness_mm() == pytest.approx(1.80)
    assert b_bad.stackup_thickness_mm() == pytest.approx(1.60)
    (bad_dir / "edaloop.yaml").write_text("board: board.kicad_pcb\n")
    out_bad = checks.rules(Project(bad_dir))
    assert any(f.id == "rules:thickness_mismatch" for f in out_bad.findings), out_bad.findings
    assert out_bad.metrics["declared_thickness_mm"] == pytest.approx(1.80)
    assert out_bad.metrics["stackup_thickness_mm"] == pytest.approx(1.60)

    good_dir = tmp_path / "good_th"
    good_dir.mkdir()
    good_pcb = good_dir / "board.kicad_pcb"
    _write_board(good_pcb, declared=1.60, prepreg=1.53)
    (good_dir / "edaloop.yaml").write_text("board: board.kicad_pcb\n")
    out_good = checks.rules(Project(good_dir))
    assert not any(f.id == "rules:thickness_mismatch" for f in out_good.findings), out_good.findings


def test_clean_gerber_dir_removes_protel_stale_layers(tmp_path):
    from edaloop.export import clean_gerber_dir

    gdir = tmp_path / "gerbers"
    gdir.mkdir()
    stale = ["b-In11_Cu.g11", "b-In12_Cu.g12", "b-F_Cu.gtl", "b-Edge_Cuts.gm1", "b.drl", "b-job.gbrjob", "b.gbr"]
    for name in stale:
        (gdir / name).write_text("x")
    keep = gdir / "README.md"
    keep.write_text("keep")

    removed = clean_gerber_dir(gdir)
    assert {p.name for p in removed} == set(stale)
    assert [p.name for p in gdir.iterdir()] == ["README.md"]
