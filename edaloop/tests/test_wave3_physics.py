"""Wave 3 verification tests: 2D quasi-TEM solvers, HDI aspect/stub/symmetry, PDN geometry & derating, thermal outlines."""
from __future__ import annotations

from edaloop import em_reference, hdi, pdn, thermal
from edaloop.pcbfile import Board


def test_em_reference_microstrip_stripline_and_diff_pair():
    bare = em_reference.microstrip_z0(300.0, 35.0, 200.0, 4.2, cells=(12.0, 6.0))
    masked = em_reference.microstrip_z0(300.0, 35.0, 200.0, 4.2, soldermask_um=25.0, soldermask_er=3.5, cells=(12.0, 6.0))
    etched = em_reference.microstrip_z0(300.0, 35.0, 200.0, 4.2, etch_factor=3.0, cells=(12.0, 6.0))
    assert bare["model"] == "quasi_tem_2d_laplace"
    assert 45.0 < bare["z0_ohm"] < 65.0
    assert masked["z0_ohm"] < bare["z0_ohm"]
    assert etched["z0_ohm"] > bare["z0_ohm"]

    sl = em_reference.stripline_z0(120.0, 17.5, 150.0, 150.0, 4.0, cells=(12.0, 6.0))
    assert 40.0 < sl["z0_ohm"] < 68.0

    for topo in ("microstrip", "stripline", "dual_stripline", "cpwg"):
        dp = em_reference.diff_pair_z(
            topo, 120.0, 130.0, 17.5, 150.0, 3.8,
            h_above_um=300.0 if topo == "dual_stripline" else 150.0,
            coplanar_gap_um=200.0 if topo == "cpwg" else None,
            cells=(12.0, 6.0),
        )
        assert dp["model"] == "quasi_tem_2d_laplace"
        assert abs(dp["z_diff_ohm"] - 2.0 * dp["z_odd_ohm"]) < 0.05
        assert dp["z_even_ohm"] > dp["z_odd_ohm"]
        assert 0.0 < dp["k_coupling"] < 1.0


def test_hdi_through_aspect_via_stub_and_diff_symmetry(tmp_path):
    pcb = tmp_path / "hdi.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (setup (thickness 2.0) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.15) (epsilon_r 4.0))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 2" (type "core") (thickness 1.50) (epsilon_r 4.0))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.15) (epsilon_r 4.0))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N")\n'
        '  (segment (start 0 0) (end 5 0) (width 0.12) (layer "F.Cu") (net 1))\n'
        '  (segment (start 5 0) (end 10 0) (width 0.12) (layer "In1.Cu") (net 1))\n'
        '  (segment (start 0 4) (end 5 4) (width 0.12) (layer "F.Cu") (net 2))\n'
        '  (segment (start 5 4) (end 10 4) (width 0.12) (layer "In1.Cu") (net 2))\n'
        '  (via (at 5 0) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 5 4) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 2)))\n'
    )
    b = Board(pcb)
    metrics, findings = hdi.audit(b, {
        "max_through_aspect": 10.0,
        "max_stub_mm": 0.25,
        "max_via_pair_offset_mm": 2.5,
        "diff_pairs": [{"name": "DP", "pos": "DP_P", "neg": "DP_N"}],
    })
    fids = {f[0] for f in findings}
    assert "hdi:via:through_aspect" in fids
    assert "hdi:via:stub_length" in fids
    assert "hdi:diff_pair:DP:via_asymmetry" in fids
    assert metrics["vias"]["max_through_aspect_ratio"] > 10.0
    assert metrics["vias"]["worst_stub_mm"] > 1.0


def test_pdn_real_zone_geometry_and_mlcc_derating(tmp_path):
    assert pdn.mlcc_dc_bias_factor("C0G", "0402", 5.0, 6.3) == 1.0
    assert pdn.mlcc_dc_bias_factor("X7R", "0402", 5.0, 6.3) < 0.6

    pcb = tmp_path / "pdn.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
        '  (setup (thickness 1.6) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.12) (epsilon_r 4.0))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 2" (type "core") (thickness 0.10) (epsilon_r 4.0))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.12) (epsilon_r 4.0))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "P5V")\n'
        '  (footprint "Capacitor_SMD:C_0402_1005Metric" (layer "F.Cu") (at 5 5)\n'
        '    (property "Reference" "C1") (property "Value" "10uF")\n'
        '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "P5V"))\n'
        '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND")))\n'
        '  (zone (net "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))\n'
        '  (zone (net "P5V") (layer "In2.Cu") (polygon (pts (xy 0 0) (xy 15 0) (xy 15 20) (xy 0 20)))))\n'
    )
    b = Board(pcb)
    # KiCad 10 string (net "GND") / (net "P5V") syntax regression check
    z_nets = {z["net"] for z in b.zones()}
    assert z_nets == {"GND", "P5V"}

    res = pdn.solve_pdn_rail(
        "P5V", b,
        {"net": "P5V", "voltage_v": 5.0, "loads": {"U1": 1.0}, "caps": [{"ref": "C1", "dielectric": "X7R", "voltage_v": 5.5}]},
    )
    assert res["plane_area_assumed"] is False
    assert abs(res["plane_area_mm2"] - 300.0) < 0.1
    assert abs(res["h_plane_mm"] - 0.10) < 0.01
    assert res["caps"][0]["dc_bias_factor"] < 0.6
    assert len(res["voltage_derating_violations"]) == 1


def test_thermal_export_includes_outline_poly_and_sinks(tmp_path):
    pcb = tmp_path / "lshape.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (setup (thickness 1.6) (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (gr_poly (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 20 10) (xy 20 20) (xy 0 20)) (layer "Edge.Cuts")))\n'
    )
    prob = thermal.export_problem(
        pcb,
        [],
        parts=[{"name": "U1", "layer": "F.Cu", "x": 5.0, "y": 5.0, "hw": 1.0, "hh": 1.0, "watts": 0.5}],
        settings={"sinks": [{"name": "H1", "x": 2.0, "y": 2.0, "radius_mm": 1.5, "h_w_m2k": 400.0}]},
    )
    assert len(prob["outline_polys"]) == 1
    assert len(prob["thermal_sinks"]) == 1
    assert prob["parts"][0]["layer"] == 0


def test_hsi_exempts_interior_own_via_and_tht_pad_antipad(tmp_path):
    from edaloop import hdi
    from edaloop.pcbfile import Board

    pcb = tmp_path / "antipad.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "SYS_CLK")\n'
        '  (footprint "CONN" (layer "F.Cu") (at 5 10)\n'
        '    (property "Reference" "J1")\n'
        '    (pad "1" thru_hole circle (at 0 0) (size 1.0 1.0) (drill 0.6) (layers "*.Cu" "*.Mask") (net 2 "SYS_CLK")))\n'
        '  (segment (start 5 10) (end 15 10) (width 0.15) (layer "F.Cu") (net 2))\n'
        '  (via (at 10 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (via (at 10 10.7) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (zone (net "GND") (layer "In1.Cu")\n'
        '    (filled_polygon (layer "In1.Cu") (pts\n'
        '      (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20) (xy 0 0)\n'
        '      (xy 4.25 9.25) (xy 4.25 10.75) (xy 5.75 10.75) (xy 5.75 9.25) (xy 4.25 9.25)\n'
        '      (xy 9.5 9.5) (xy 9.5 10.5) (xy 10.5 10.5) (xy 10.5 9.5) (xy 9.5 9.5)))))\n'
    )
    _, findings = hdi.audit_hsi_integrity(
        Board(pcb),
        {"hsi_clocks": ["SYS_CLK"], "ground_nets": ["GND"], "antipad_clearance_mm": 0.30},
    )
    assert not any("split_plane" in f[0] for f in findings)
