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


def test_emi_excludes_power_rails_and_high_fres_stubs(tmp_path: Path) -> None:
    pcb = tmp_path / "pwr_stub.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (setup (thickness 1.6) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.20) (epsilon_r 4.0))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 2" (type "core") (thickness 0.90) (epsilon_r 4.0))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.0175))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.40) (epsilon_r 4.0))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "CLOCK_3V3") (net 3 "HS_CLK") (net 4 "SW_5V") (net 5 "P12V")\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
        '  (footprint "QFN" (layer "F.Cu") (at 10 10)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 4 "SW_5V"))\n'
        '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu") (net 5 "P12V")))\n'
        '  (footprint "L" (layer "F.Cu") (at 12 10)\n'
        '    (property "Reference" "L1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 4 "SW_5V")))\n'
        '  (footprint "C" (layer "F.Cu") (at 11 11.5)\n'
        '    (property "Reference" "C1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 5 "P12V"))\n'
        '    (pad "2" smd rect (at 0.6 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "GND")))\n'
        '  (footprint "C" (layer "F.Cu") (at 18 18)\n'
        '    (property "Reference" "C2")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 2 "CLOCK_3V3"))\n'
        '    (pad "2" smd rect (at 0.6 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "GND")))\n'
        '  (segment (start 10 20) (end 15 20) (width 0.15) (layer "F.Cu") (net 3))\n'
        '  (segment (start 15 20) (end 25 20) (width 0.15) (layer "In2.Cu") (net 3))\n'
        '  (via (at 15 20) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))\n'
        '  (via (at 15 20.8) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (zone (net "GND") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 30) (xy 0 30))))\n'
        ')\n'
    )
    metrics, findings = emi.audit(Board(pcb), {"max_freq_ghz": 5.0, "max_stub_mm": 0.30})
    # C2 on CLOCK_3V3 11 mm away must NOT inflate SW_5V's hot loop.
    assert metrics["hot_loops_mm2"]["SW_5V"] < 10.0
    # CLOCK_3V3 is a DC power rail, NOT a clock net (so only HS_CLK is checked).
    assert metrics["high_speed_nets_checked"] == 1
    # 0.40 mm stub at f_res ~93 GHz is >> 5 * 5 GHz -> no noisy stub warning unless strict_stub_mm=True.
    assert not any(f[0].startswith("emi:via_stub:") for f in findings)
    _, strict_findings = emi.audit(Board(pcb), {"max_freq_ghz": 5.0, "max_stub_mm": 0.30, "strict_stub_mm": True})
    assert any(f[0] == "emi:via_stub:HS_CLK" for f in strict_findings)


def test_smps_hot_loop_includes_local_parallel_cap_only(tmp_path: Path) -> None:
    """Second input cap within d0 + 2.5 mm is kept; a distant decoupler (> d0 + 2.5 mm) is excluded."""
    from edaloop import placement

    pcb = tmp_path / "cap_bank.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "SW_1V5") (net 3 "P3V3")\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
        '  (footprint "QFN" (layer "F.Cu") (at 10 10)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SW_1V5"))\n'
        '    (pad "2" smd rect (at 0.8 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "P3V3")))\n'
        '  (footprint "L" (layer "F.Cu") (at 13 10)\n'
        '    (property "Reference" "L1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SW_1V5")))\n'
        '  (footprint "C" (layer "F.Cu") (at 8.5 10)\n'
        '    (property "Reference" "C1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 3 "P3V3"))\n'
        '    (pad "2" smd rect (at 0.6 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "GND")))\n'
        '  (footprint "C" (layer "F.Cu") (at 18.5 12)\n'
        '    (property "Reference" "C2")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 3 "P3V3"))\n'
        '    (pad "2" smd rect (at 0.6 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "GND")))\n'
        ')\n'
    )
    # Only C1 (d=2.7 mm) should be included; C2 (d=7.5 mm > 2.7+2.5) must be excluded -> height 0.
    loops = placement.smps_hot_loop_mm2(Board(pcb), ["SW_1V5"])
    assert loops["SW_1V5"] == 0.0

    # Add a parallel local cap C3 at d=3.5 mm (within 2.7 + 2.5) and y=11.5 -> expands bounding box.
    pcb2 = tmp_path / "cap_bank2.kicad_pcb"
    txt = pcb.read_text()
    idx = txt.rfind(")")
    pcb2.write_text(
        txt[:idx]
        + '  (footprint "C" (layer "F.Cu") (at 9.0 11.5)\n'
        + '    (property "Reference" "C3")\n'
        + '    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 3 "P3V3"))\n'
        + '    (pad "2" smd rect (at 0.6 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "GND")))\n)\n'
    )
    loops2 = placement.smps_hot_loop_mm2(Board(pcb2), ["SW_1V5"])
    assert loops2["SW_1V5"] > 5.0
    assert loops2["SW_1V5"] < 12.0
