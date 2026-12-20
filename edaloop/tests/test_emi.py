"""Unit and integration tests for the analytical EMI pre-compliance check (`edaloop.emi`)."""
from __future__ import annotations

from pathlib import Path

from edaloop import checks, emi
from edaloop.pcbfile import Board
from edaloop.project import Project


def _write_clean_board(path: Path) -> None:
    # 40x30 mm 4-layer board with perimeter GND stitching every ~8 mm (< lambda/20 ~ 7.5 mm? use 0.5 GHz -> 30 mm)
    vias = []
    for x in (2, 10, 18, 26, 34, 38):
        vias.append(f'  (via (at {x} 2) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
        vias.append(f'  (via (at {x} 28) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
    for y in (10, 18):
        vias.append(f'  (via (at 2 {y}) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
        vias.append(f'  (via (at 38 {y}) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
    path.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
        '  (setup (thickness 1.6) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.20) (epsilon_r 4.0))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 2" (type "core") (thickness 1.10) (epsilon_r 4.0))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.20) (epsilon_r 4.0))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "SYS_CLK") (net 3 "SW_3V3") (net 4 "P3V3")\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
        '  (footprint "R_0402" (layer "F.Cu") (at 20 15)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SW_3V3"))\n'
        '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 4 "P3V3")))\n'
        '  (footprint "L_0603" (layer "F.Cu") (at 22 15)\n'
        '    (property "Reference" "L1")\n'
        '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SW_3V3"))\n'
        '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 4 "P3V3")))\n'
        '  (segment (start 10 10) (end 30 10) (width 0.2) (layer "F.Cu") (net 2))\n'
        '  (zone (net "GND") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 30) (xy 0 30))))\n'
        + "\n".join(vias) + "\n)\n"
    )


def _write_faulty_board(path: Path) -> None:
    path.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (setup (thickness 1.6) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.20) (epsilon_r 4.0))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 2" (type "core") (thickness 1.10) (epsilon_r 4.0))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.20) (epsilon_r 4.0))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "SYS_CLK") (net 3 "SW_5V") (net 4 "P5V") (net 5 "UART_TX")\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
        '  (footprint "QFN" (layer "F.Cu") (at 5 5)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SW_5V")))\n'
        '  (footprint "L" (layer "F.Cu") (at 20 15)\n'
        '    (property "Reference" "L1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SW_5V")))\n'
        '  (segment (start 5 5) (end 20 15) (width 0.3) (layer "In2.Cu") (net 3))\n'
        '  (segment (start 10 0.2) (end 30 0.2) (width 0.2) (layer "F.Cu") (net 2))\n'
        '  (segment (start 15 20) (end 25 20) (width 0.2) (layer "F.Cu") (net 5))\n'
        '  (via (at 2 2) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 38 2) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 38 28) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 2 28) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
        ')\n'
    )


def test_emi_clean_board(tmp_path: Path) -> None:
    pcb = tmp_path / "clean.kicad_pcb"
    _write_clean_board(pcb)
    metrics, findings = emi.audit(Board(pcb), {"max_freq_ghz": 0.5})
    assert metrics["model"] == "analytical_emi_prescan"
    assert metrics["perimeter_gnd_vias"] == 16
    assert findings == []


def test_emi_faulty_board_flags_all_mechanisms(tmp_path: Path) -> None:
    pcb = tmp_path / "faulty.kicad_pcb"
    _write_faulty_board(pcb)
    metrics, findings = emi.audit(
        Board(pcb),
        {"max_freq_ghz": 2.0, "max_hot_loop_mm2": 20.0},
        moats=[{"name": "ISO_GAP", "rect": [19, 10, 21, 28], "allowed_nets": []}],
    )
    ids = {f[0] for f in findings}
    assert metrics["model"] == "analytical_emi_prescan"
    assert "emi:smps:SW_5V:hot_loop" in ids
    assert "emi:smps:SW_5V:inner_layer" in ids
    assert "emi:stitching:perimeter_gap" in ids
    assert "emi:edge_setback:SYS_CLK" in ids
    assert "emi:moat:ISO_GAP:crossing" in ids


def test_emi_check_registered_and_runs_without_rf_chains(tmp_path: Path) -> None:
    pcb = tmp_path / "b.kicad_pcb"
    _write_clean_board(pcb)
    (tmp_path / "b.kicad_pro").write_text("{}")
    (tmp_path / "edaloop.yaml").write_text(
        "name: emi_demo\nboard: b.kicad_pcb\nemi:\n  max_freq_ghz: 0.5\n"
    )
    ev = checks.run_check(Project(tmp_path), "emi")
    assert ev.status == "pass"
    assert ev.metrics["model"] == "analytical_emi_prescan"


def test_emi_skips_non_inductor_rf_switch_control_net(tmp_path: Path) -> None:
    pcb = tmp_path / "rf_sw.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "LO1_SW")\n'
        '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts"))\n'
        '  (footprint "QFN" (layer "F.Cu") (at 10 10)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "LO1_SW")))\n'
        '  (footprint "QFN" (layer "F.Cu") (at 25 10)\n'
        '    (property "Reference" "U2")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "LO1_SW"))))\n'
    )
    metrics, findings = emi.audit(Board(pcb), {"max_freq_ghz": 1.0})
    assert metrics["switch_nets"] == []
    assert not any("LO1_SW" in f[0] for f in findings)
