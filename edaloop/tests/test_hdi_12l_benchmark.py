"""Synthetic anonymized 12-layer dual-stripline HDI CI benchmark for edaloop.

Zero private IP: generic U1/J1/J2/U2/L1/C1..C8, HS_DP0..3, REFCLK0, split In5.Cu, CGND moat.
Exercises: em_reference.diff_pair_z, impedance_2d, hdi v6 (through aspect, stub resonance,
diff-pair symmetry, broadside crosstalk), pdn v2 (real zone overlap + MLCC DC-bias derating),
placement SMPS hot-loop & BGA escape pressure, and schematic BOM reconciliation.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from edaloop import em_reference, hdi, pdn, placement, schematic, toolchain
from edaloop.pcbfile import Board
from edaloop.project import Project


def _write_12l_board(pcb_path: Path) -> None:
    layers = "\n".join([
        '(0 "F.Cu" signal)',
        '(1 "In1.Cu" power)',
        '(2 "In2.Cu" signal)',
        '(3 "In3.Cu" signal)',
        '(4 "In4.Cu" power)',
        '(5 "In5.Cu" power)',
        '(6 "In6.Cu" power)',
        '(7 "In7.Cu" power)',
        '(8 "In8.Cu" signal)',
        '(9 "In9.Cu" signal)',
        '(10 "In10.Cu" power)',
        '(31 "B.Cu" signal)',
    ])
    stackup = "\n".join([
        '(layer "F.Cu" (type "copper") (thickness 0.035))',
        '(layer "dielectric 1" (type "prepreg") (thickness 0.090) (epsilon_r 3.7))',
        '(layer "In1.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 2" (type "core") (thickness 0.1125) (epsilon_r 3.8))',
        '(layer "In2.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 3" (type "prepreg") (thickness 0.150) (epsilon_r 3.7))',
        '(layer "In3.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 4" (type "core") (thickness 0.1125) (epsilon_r 3.8))',
        '(layer "In4.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 5" (type "prepreg") (thickness 0.140) (epsilon_r 3.7))',
        '(layer "In5.Cu" (type "copper") (thickness 0.035))',
        '(layer "dielectric 6" (type "core") (thickness 0.110) (epsilon_r 3.8))',
        '(layer "In6.Cu" (type "copper") (thickness 0.035))',
        '(layer "dielectric 7" (type "prepreg") (thickness 0.140) (epsilon_r 3.7))',
        '(layer "In7.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 8" (type "core") (thickness 0.1125) (epsilon_r 3.8))',
        '(layer "In8.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 9" (type "prepreg") (thickness 0.150) (epsilon_r 3.7))',
        '(layer "In9.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 10" (type "core") (thickness 0.1125) (epsilon_r 3.8))',
        '(layer "In10.Cu" (type "copper") (thickness 0.0175))',
        '(layer "dielectric 11" (type "prepreg") (thickness 0.090) (epsilon_r 3.7))',
        '(layer "B.Cu" (type "copper") (thickness 0.035))',
    ])
    pcb_path.write_text(
        f'(kicad_pcb (version 20240108)\n'
        f'  (layers {layers})\n'
        f'  (setup (thickness 1.60) (stackup {stackup}))\n'
        f'  (net 0 "") (net 1 "GND") (net 2 "CGND") (net 3 "P5V") (net 4 "SW_5V")\n'
        f'  (net 5 "HS_DP0_P") (net 6 "HS_DP0_N") (net 7 "REFCLK0")\n'
        f'  (gr_rect (start 0 0) (end 80 50) (layer "Edge.Cuts"))\n'
        f'  (footprint "Package_BGA:BGA-16" (layer "F.Cu") (at 20 25)\n'
        f'    (property "Reference" "U1") (property "Value" "SOC_SIM")\n'
        + "".join(
            f'    (pad "{r * 4 + c + 1}" smd circle (at {c * 1.0 - 1.5} {r * 1.0 - 1.5}) (size 0.45 0.45) (layers "F.Cu") (net 1 "GND"))\n'
            for r in range(4) for c in range(4)
        )
        + '  )\n'
        '  (footprint "Regulator:BUCK" (layer "F.Cu") (at 55 15)\n'
        '    (property "Reference" "U2") (property "Value" "BUCK_5V")\n'
        '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu") (net 4 "SW_5V"))\n'
        '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "P5V")))\n'
        '  (footprint "Inductor_SMD:L_0805" (layer "F.Cu") (at 58 15)\n'
        '    (property "Reference" "L1") (property "Value" "2.2uH")\n'
        '    (pad "1" smd rect (at -0.9 0) (size 0.8 0.8) (layers "F.Cu") (net 4 "SW_5V"))\n'
        '    (pad "2" smd rect (at 0.9 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "P5V")))\n'
        '  (footprint "Capacitor_SMD:C_0402_1005Metric" (layer "F.Cu") (at 55 18)\n'
        '    (property "Reference" "C1") (property "Value" "10uF")\n'
        '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "P5V"))\n'
        '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND")))\n'
        '  (segment (start 20 24) (end 22 24) (width 0.11) (layer "F.Cu") (net 5))\n'
        '  (segment (start 20 24.24) (end 22 24.24) (width 0.11) (layer "F.Cu") (net 6))\n'
        '  (segment (start 22 24) (end 60 24) (width 0.11) (layer "In9.Cu") (net 5))\n'
        '  (segment (start 22 24.24) (end 60 24.24) (width 0.11) (layer "In9.Cu") (net 6))\n'
        '  (segment (start 22 28) (end 60 28) (width 0.11) (layer "In9.Cu") (net 7))\n'
        '  (via (at 22 24) (size 0.40) (drill 0.205) (layers "F.Cu" "B.Cu") (net 5))\n'
        '  (via (at 22 24.24) (size 0.40) (drill 0.205) (layers "F.Cu" "B.Cu") (net 6))\n'
        '  (via (at 22 23.2) (size 0.40) (drill 0.205) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (zone (net "GND") (layer "In4.Cu") (polygon (pts (xy 0 0) (xy 60 0) (xy 60 50) (xy 0 50))))\n'
        '  (zone (net "CGND") (layer "In4.Cu") (polygon (pts (xy 62 0) (xy 80 0) (xy 80 50) (xy 62 50))))\n'
        '  (zone (net "P5V") (layer "In5.Cu") (polygon (pts (xy 0 0) (xy 40 0) (xy 40 50) (xy 0 50))))\n'
        '  (zone (net "GND") (layer "In10.Cu") (polygon (pts (xy 0 0) (xy 80 0) (xy 80 50) (xy 0 50)))))\n'
    )


def test_12l_dual_stripline_benchmark_end_to_end(tmp_path):
    pcb = tmp_path / "bench_12l.kicad_pcb"
    _write_12l_board(pcb)
    (tmp_path / "edaloop.yaml").write_text(
        "name: bench_12l\n"
        "board: bench_12l.kicad_pcb\n"
        "rf:\n"
        "  impedance: {target: 50, tol: 15, allow_2d_fallback: true}\n"
        "hdi:\n"
        "  max_through_aspect: 8.0\n"
        "  max_stub_mm: 0.30\n"
        "  diff_pairs:\n"
        "    - {name: HS_DP0, pos: HS_DP0_P, neg: HS_DP0_N, gap_mm: 0.13, z_diff_ohm: 100}\n"
        "power:\n"
        "  rails:\n"
        "    - {net: P5V, voltage_v: 5.0, loads: {U2: 1.5}}\n"
    )
    b = Board(pcb)
    assert len(b.copper_layers()) == 12
    assert abs((b.stackup_thickness_mm() or 0.0) - 1.6) < 0.05

    # 1. Dual-stripline 2D quasi-TEM odd/even impedance check
    zres = em_reference.diff_pair_z("dual_stripline", 110.0, 130.0, 17.5, 120.0, 3.8, h_above_um=317.5, cells=(12.0, 6.0))
    assert zres["model"] == "quasi_tem_2d_laplace"
    assert 60.0 < zres["z_diff_ohm"] < 140.0

    # 2. HDI v6 audit (through-via aspect ratio <= 8:1, In9.Cu stub <= 0.30 mm, diff-pair symmetry)
    hdi_m, hdi_f = hdi.audit(b, {
        "max_through_aspect": 8.0,
        "max_stub_mm": 0.30,
        "diff_pairs": [{"name": "HS_DP0", "pos": "HS_DP0_P", "neg": "HS_DP0_N"}],
    })
    assert hdi_m["vias"]["max_through_aspect_ratio"] <= 8.0
    assert hdi_m["vias"]["worst_stub_mm"] <= 0.30
    assert not any(f[0] == "hdi:via:through_aspect" for f in hdi_f)
    assert not any(f[0] == "hdi:diff_pair:HS_DP0:via_asymmetry" for f in hdi_f)

    # 3. PDN v2 uses real In4/In5 overlap (2000 mm^2, h=0.14 mm) and MLCC DC-bias derating
    pdn_res = pdn.solve_pdn_rail("P5V", b, {"net": "P5V", "voltage_v": 5.0, "loads": {"U2": 1.5}, "caps": [{"ref": "C1", "dielectric": "X7R", "voltage_v": 6.3}]})
    assert pdn_res["plane_area_assumed"] is False
    assert pdn_res["plane_area_mm2"] >= 1900.0
    assert abs(pdn_res["h_plane_mm"] - 0.14) < 0.01

    # 4. Placement SMPS hot-loop & BGA escape pressure helpers
    loops = placement.smps_hot_loop_mm2(b, ["SW_5V"])
    assert loops["SW_5V"] > 0.0
    esc = placement.bga_escape_pressure(b, min_pins=16)
    assert "U1" in esc and esc["U1"]["congested"] is False

    # 5. Schematic BOM identity drift check
    drifts = schematic.reconcile_bom_identities([], pcb, [{"Reference": "U2", "Value": "WRONG_PART"}])
    assert any(d["ref"] == "U2" and d["field"] == "Value" for d in drifts)

    # 6. Project `impedance_2d` check executes cleanly with zero external tools
    p = Project(tmp_path)
    from edaloop import checks
    ev = checks.run_check(p, "impedance_2d")
    assert ev.metrics["model"] == "quasi_tem_2d_laplace"
    assert len(ev.metrics["diff_pairs"]) == 1

    # 7. Native Rust `boardroute` binary handles 12L broadside-aware route
    br = Path(toolchain.paths().get("boardroute", ""))
    if br.is_file():
        prob = tmp_path / "br_in.json"
        out = tmp_path / "br_out.json"
        prob.write_text(json.dumps({
            "grid_mm": 0.5,
            "outline": [0.0, 0.0, 40.0, 20.0],
            "layers": [{"name": "In2.Cu", "cost": 1.0, "preferred": "H"}, {"name": "In3.Cu", "cost": 1.0, "preferred": "H"}],
            "broadside_pairs": [["In2.Cu", "In3.Cu"]],
            "nets": [
                {"name": "S1", "width_mm": 0.12, "clearance_mm": 0.12, "pins": [{"x": 2, "y": 10, "layers": ["In2.Cu"]}, {"x": 38, "y": 10, "layers": ["In2.Cu"]}]},
                {"name": "S2", "width_mm": 0.12, "clearance_mm": 0.12, "pins": [{"x": 2, "y": 10, "layers": ["In3.Cu"]}, {"x": 38, "y": 10, "layers": ["In3.Cu"]}]},
            ],
        }))
        rc = subprocess.run([str(br), str(prob), "-o", str(out)], check=False, capture_output=True, text=True, timeout=30)
        assert rc.returncode == 0
        data = json.loads(out.read_text())
        assert data["congestion_resolved"] is True
