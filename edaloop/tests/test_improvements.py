"""Unit & integration tests for geometry helpers, pin contracts, ground/thermal welding,
power margin sizing, corridor HSI routing, 5-stage priority routing, and CriticSession.
"""
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from edaloop import (
    boardgen,
    checks,
    geometry,
    ground,
    hdi,
    pin_contracts,
    placement,
    power,
    rf_rules,
    route_classes,
    toolchain,
)
from edaloop.pcbfile import Board, Track
from edaloop.project import Project
from edaloop.scripts.kicad_pcb import Board as CriticBoard
from edaloop.scripts.kicad_pcb import ChainSpecError, load_chains


def test_geometry_primitives_custom_pad_bbox_and_font_clamping():
    rect = {"x": 5.0, "y": 5.0, "hw": 1.0, "hh": 0.5}
    assert geometry.point_rect(5.5, 5.2, rect) == 0.0
    assert geometry.point_rect(7.0, 5.0, rect) == pytest.approx(1.0)
    assert geometry.seg_rect((0.0, 5.0), (10.0, 5.0), rect) == 0.0
    assert geometry.seg_rect((0.0, 6.5), (10.0, 6.5), rect) == pytest.approx(1.0)
    assert geometry.seg_seg((0.0, 0.0), (4.0, 0.0), (2.0, -1.0), (2.0, 1.0)) == 0.0

    # Custom pad primitives polygon extends beyond nominal pad anchor size.
    pad_ast = [
        "pad", "1", "smd", "custom",
        ["at", "0", "0"],
        ["size", "0.4", "0.4"],
        ["layers", "F.Cu"],
        ["primitives", ["gr_poly", ["pts", ["xy", "-1.2", "-0.6"], ["xy", "1.2", "-0.6"], ["xy", "1.2", "0.6"], ["xy", "-1.2", "0.6"]]]],
    ]
    bbox = geometry.custom_pad_bbox(pad_ast, fx=10.0, fy=20.0, angle_deg=0.0)
    assert bbox["hw"] == pytest.approx(1.2)
    assert bbox["hh"] == pytest.approx(0.6)
    assert bbox["x"] == pytest.approx(10.0)
    assert bbox["y"] == pytest.approx(20.0)

    # clamp_font_text must clamp inside (font ...) while leaving (pad ... (size ...)) intact.
    fp_ast = [
        "footprint", "Lib:Part",
        ["fp_text", "reference", "U1", ["effects", ["font", ["size", "2.0", "2.0"], ["thickness", "0.3"]]]],
        ["pad", "1", "thru_hole", "circle", ["size", "1.8", "1.8"], ["drill", "1.0"]],
    ]
    clamped = geometry.clamp_font_text(fp_ast, min_h=0.8, max_h=1.0, max_thickness=0.14)
    assert clamped[2][3][1][1] == ["size", "1", "1"]
    assert clamped[2][3][1][2] == ["thickness", "0.14"]
    assert clamped[3][4] == ["size", "1.8", "1.8"]
    assert fp_ast[2][3][1][1] == ["size", "2.0", "2.0"]  # non-mutating copy


def test_load_chains_accepts_leave_rf_line_width_and_board_desc(tmp_path):
    c1 = tmp_path / "c1.yaml"
    c1.write_text(
        "rf_line_width_mm: 0.42\n"
        "chains:\n"
        "  - {net: RF1, entry: J1.1, leave: U1.2}\n"
        "hsi_pairs:\n"
        "  - {name: LVDS0, pos: LVDS0_P, neg: LVDS0_N}\n"
    )
    chains, w, nw = load_chains(c1)
    assert chains == [("RF1", ("J1", "1"), ("U1", "2"))]
    assert w == pytest.approx(0.42)
    assert nw == {}

    desc = tmp_path / "desc.yaml"
    desc.write_text(
        "name: demo\n"
        "rf_line_width_mm: 0.474\n"
        "chain:\n"
        "  - [ANT, J1.1, U1.2]\n"
        "extra_chains:\n"
        "  - [LO, J2.1, U2.1]\n"
        "layout:\n"
        "  net_width: {LO: 0.55}\n"
    )
    c_desc, w_desc, nw_desc = load_chains(desc)
    assert c_desc == [("ANT", ("J1", "1"), ("U1", "2")), ("LO", ("J2", "1"), ("U2", "1"))]
    assert w_desc == pytest.approx(0.474)
    assert nw_desc == {"LO": 0.55}

    bad = tmp_path / "bad.yaml"
    bad.write_text("chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\nwidth: 0.3\n")
    with pytest.raises(ChainSpecError, match="unknown key"):
        load_chains(bad)


def test_pin_contracts_catches_balun_nc_en_mode_swap_and_supervisor_errors():
    bad_desc = {
        "parts": {
            "T1": {"mpn": "TCM1-63AX+", "value": "TCM1-63AX+"},
            "U1": {"mpn": "TPS62813-Q1", "value": "TPS62813"},
            "U2": {"mpn": "TPS389001", "value": "TPS389001"},
        },
        "nets": {
            "RF_IN": ["J1.1", "T1.1"],       # BUG: pin 1 is NC!
            "GND": ["T1.3", "T1.4", "U1.4", "U1.9", "U2.2"],  # BUG: pin 3 is pri_gnd=RF_IN; pin 2 left floating!
            "RF_OUT": ["T1.6", "J2.1"],
            "DVDD_EN": ["U2.6", "U1.1"],     # BUG: EN wired to pin 1 (MODE/SYNC) instead of pin 8!
            "P3V3": ["U1.2", "U1.8", "U2.4"],
            "P1V15": ["U1.5", "U2.1"],       # BUG: FB shorted to VOUT & TPS389001 SENSE below 1.157 VITP!
            "P1V8_AUX": ["U2.3"],            # BUG: MR driven from 1.8V on 3.3V VDD (< 2.31 V)!
        },
    }
    chains = [("RF_IN", ("J1", "1"), ("T1", "3"))]
    metrics, findings = pin_contracts.audit_pin_contracts(chains=chains, desc=bad_desc)
    ids = {fid for fid, _, _ in findings}
    assert "pin_contracts:nc_wired:T1.1" in ids
    assert "pin_contracts:role_mismatch:U1.1" in ids
    assert "pin_contracts:role_mismatch:U1.5" in ids
    assert "pin_contracts:role_mismatch:U2.1" in ids
    assert "pin_contracts:role_mismatch:U2.3" in ids
    assert "pin_contracts:chain_continuity:RF_IN:T1.3" in ids
    assert metrics["error_count"] >= 6

    good_desc = {
        "parts": {
            "T1": {"mpn": "TCM1-63AX+", "value": "TCM1-63AX+"},
            "U1": {"mpn": "TPS62813-Q1", "value": "TPS62813"},
            "U2": {"mpn": "TPS389001", "value": "TPS389001"},
        },
        "nets": {
            "RF_IN": ["J1.1", "T1.3"],
            "unconnected-T1.1": ["T1.1"],
            "unconnected-T1.5": ["T1.5"],
            "GND": ["T1.2", "T1.4", "U1.1", "U1.4", "U1.6", "U1.9", "U2.2"],
            "RF_OUT": ["T1.6", "J2.1"],
            "DVDD_EN": ["U2.6", "U1.8"],
            "P3V3": ["U1.2", "U2.3", "U2.4"],
            "SW_NODE": ["U1.3"],
            "FB_DIV": ["U1.5"],
            "unconnected-U1.7": ["U1.7"],
            "SNS_DIV": ["U2.1"],
            "CT_CAP": ["U2.5"],
        },
    }
    _m2, f2 = pin_contracts.audit_pin_contracts(chains=[("RF_IN", ("J1", "1"), ("T1", "3"))], desc=good_desc)
    assert f2 == []


def test_power_margin_ir_drop_via_ampacity_and_check(tmp_path):
    assert power.ir_drop_min_width_mm(2.0, 50.0, 20.0, 35.0) > 2.0
    cap = power.via_ampacity_a(drill_mm=0.254, rise_c=10.0)
    assert 0.5 < cap < 2.0
    assert power.min_power_vias(3.0, drill_mm=0.254, rise_c=10.0, current_margin=1.5) >= 3

    w_nominal = power.recommended_rail_width_mm(1.5, 18.0, outer=False, max_rise_c=10.0, current_margin=1.0, min_width_mm=0.3)
    w_margined = power.recommended_rail_width_mm(1.5, 18.0, outer=False, max_rise_c=10.0, current_margin=1.5, min_width_mm=0.3)
    w_ir = power.recommended_rail_width_mm(1.5, 18.0, outer=False, max_rise_c=10.0, max_drop_mv=10.0, est_length_mm=40.0, current_margin=1.5)
    assert w_margined > w_nominal
    assert w_ir > w_margined

    # route_classes.power_widths includes min 0.3 mm, current_margin=1.5, and IR drop if max_drop_mv given
    rails = [{"net": "P3V3", "loads": {"U1.1": 1.0}, "max_drop_mv": 15.0}]
    pw = route_classes.power_widths(rails, 35.0, 10.0, outer=False)
    assert pw["P3V3"] >= 0.3

    # Verify @check("power") flags undersized_width under current_margin=1.5
    pcb = tmp_path / "p.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (net 0 "") (net 1 "VDD")'
        '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) (layer "dielectric 1" (type "core") (thickness 1.5) (material "FR4")) (layer "B.Cu" (type "copper") (thickness 0.035))))'
        '(footprint "L:S" (at 0 0) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD")))'
        '(footprint "L:L" (at 20 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD")))'
        '(segment (start 0 0) (end 20 0) (width 0.36) (layer "F.Cu") (net 1)))'
    )
    # 0.36 mm on F.Cu passes 1.0 A under 10C limit, but fails 1.5x margin (1.5 A -> ~0.5 mm)
    (tmp_path / "edaloop.yaml").write_text(
        "name: p\nboard: p.kicad_pcb\n"
        "power: {max_rise_c: 10, current_margin: 1.5, rails: [{net: VDD, source: J1.1, loads: {U1.1: 1.0}}]}\n"
    )
    out = checks.power_rails(Project(tmp_path))
    ids = {f.id for f in out.findings}
    assert "power:VDD:undersized_width" in ids


def test_ground_front_back_thermal_paddles_and_short_segment_corner_fencing(tmp_path, monkeypatch):
    def pad(ref, n, net, x, y, w=1.0, h=1.0, drill=0.0, front=True, back=False):
        return {"ref": ref, "pad": n, "net": net, "x": x, "y": y, "w": w, "h": h, "rot": 0.0,
                "drill": drill, "front": front, "back": back, "clearance": None}

    pads = [
        pad("U1", "9", "GND", 10.0, 10.0, w=2.4, h=2.4, front=True, back=False),     # auto thermal EP >= 1.5 mm
        pad("U1", "1", "SIG", 10.0, 10.0, w=0.3, h=0.3, drill=0.3, front=True, back=True),  # center hole collides with (10,10) if 3x3
        pad("J2", "2", "GND", 20.0, 10.0, w=0.8, h=0.8, front=False, back=True),    # B.Cu SMD GND pad!
    ]
    bench = {
        "parts": {"U1": {"value": "AMP"}, "J2": {"value": "PAD"}},
        "layout": {"footprints": {"U1": "L:QFN", "J2": "L:PAD"}},
        "project": {"thermal": {"part_watts": {"U1": 1.2}}, "rails": []},
    }
    p = SimpleNamespace(root=tmp_path, board=tmp_path / "b.kicad_pcb", section=lambda k: {})
    p.board.write_text('(kicad_pcb (net 0 ""))')
    written = {}
    monkeypatch.setattr(ground, "_load", lambda _p: (bench, {}))
    monkeypatch.setattr(ground, "_facts", lambda _b, _w: {"pads": pads, "outline": [0, 0, 30, 20], "keepouts": []})
    monkeypatch.setattr(ground, "_planned_lines", lambda _b, _f, board=None: [])
    monkeypatch.setattr(ground, "_write_vias", lambda _b, pts, locked, _w: written.setdefault("vias", (pts, locked)))
    monkeypatch.setattr(ground, "_op", lambda *a, **k: {"added": 0})
    out = ground.pad_vias(p)
    assert "U1.9" in out["thermal_paddles"]
    pts, locked = written["vias"]
    assert locked is True
    # B.Cu pad J2.2 got welded too!
    assert any(ground.pad_gap(pads[2], vx, vy) <= ground.RADIUS for vx, vy in pts)
    # No placed via collides with U1.1 hole at (10.0, 10.0)
    assert all(math.hypot(vx - 10.0, vy - 10.0) >= (ground.DRILL + 0.3) / 2 + ground.HOLE_PITCH - ground.DRILL - 1e-6 for vx, vy in pts)

    # Corner & short-segment (0.35 mm < old 0.5 mm) fencing
    facts = {"pads": [], "outline": [0.0, 0.0, 20.0, 20.0], "keepouts": [], "courtyards": []}
    field = ground.Field(facts, [((5.0, 10.0), (5.35, 10.0), 0.2), ((5.35, 10.0), (8.0, 12.65), 0.2)], [], [])
    fake_board = SimpleNamespace(tracks=[
        Track("segment", "RF1", "F.Cu", (5.0, 10.0), (5.35, 10.0), 0.36, 0.0, True),
        Track("segment", "RF1", "F.Cu", (5.35, 10.0), (8.0, 12.65), 0.36, 0.0, True),
    ])
    placed, fence_cnt, _fill_cnt = ground.place_rf_fence(fake_board, facts, field, {"RF1"}, 1.778, 0.3, rf_rules.DEFAULTS)
    assert fence_cnt >= 4


def test_hdi_obstacle_aware_pair_corridor_skew_and_via_balance(tmp_path):
    pcb = tmp_path / "h.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (net 0 "") (net 1 "DP_P") (net 2 "DP_N") (net 3 "BLOCK")\n'
        '  (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035))'
        '                  (layer "dielectric 1" (type "core") (thickness 0.1) (material "FR4"))'
        '                  (layer "In1.Cu" (type "copper") (thickness 0.035))))\n'
        '  (footprint "L:U1" (at 0 0) (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 2 -0.25) (size 0.3 0.3) (layers "F.Cu") (net 1 "DP_P"))\n'
        '    (pad "2" smd rect (at 2 0.25) (size 0.3 0.3) (layers "F.Cu") (net 2 "DP_N"))\n'
        '    (pad "3" smd rect (at 10 0) (size 2.0 2.0) (layers "F.Cu") (net 3 "BLOCK"))\n'
        '    (pad "4" smd rect (at 18 -0.25) (size 0.3 0.3) (layers "F.Cu") (net 1 "DP_P"))\n'
        '    (pad "5" smd rect (at 18 0.25) (size 0.3 0.3) (layers "F.Cu") (net 2 "DP_N")))\n'
        ')\n'
    )
    obs = route_classes.Obstacles(Board(pcb), "F.Cu", 0.1)
    planned = hdi.plan_coupled_pair("DP_P", "DP_N", (2.0, -0.25), (2.0, 0.25), (18.0, -0.25), (18.0, 0.25), 0.14, 0.14, layer="F.Cu", obstacles=obs)
    # Straight y=0 would hit pad 3 at (10,0) (2x2mm); detour shifts trunk clear of it!
    blocker = next(p for p in obs.pads if p["net"] == "BLOCK")
    assert all(geometry.seg_rect(tuple(s["start"]), tuple(s["end"]), blocker) >= 0.1 + 0.07 for s in planned["segments"])

    segs = [{"net": "DP_P", "start": [0.0, 0.0], "end": [12.0, 0.0], "width": 0.14, "layer": "In2.Cu"}]
    partner = [{"net": "DP_N", "start": [0.0, 0.3], "end": [12.0, 0.3], "width": 0.14, "layer": "In2.Cu"}]
    tuned = hdi.tune_pair_skew_corridor(segs, 1.2, partner_segments=partner, min_gap_mm=0.2, clearance_mm=0.1)
    assert tuned["added_mm"] == pytest.approx(1.2, abs=0.02)
    # Meander must stay clear of partner leg at y=0.3
    for s in tuned["segments"]:
        assert geometry.seg_seg(tuple(s["start"]), tuple(s["end"]), (0.0, 0.3), (12.0, 0.3)) >= 0.14 + 0.1 - 1e-4

    # An odd via imbalance cannot be repaired with a round trip.
    p_segs = [
        {"net": "DP_P", "start": [0.0, 0.0], "end": [0.5, 0.0], "width": 0.14, "layer": "F.Cu"},
        {"net": "DP_P", "start": [0.5, 0.0], "end": [6.0, 0.0], "width": 0.14, "layer": "In2.Cu"},
    ]
    n_segs = [
        {"net": "DP_N", "start": [0.0, 0.3], "end": [0.5, 0.3], "width": 0.14, "layer": "F.Cu"},
        {"net": "DP_N", "start": [0.5, 0.3], "end": [6.0, 0.3], "width": 0.14, "layer": "In2.Cu"},
    ]
    with pytest.raises(ValueError, match="paired"):
        hdi.balance_pair_vias(p_segs, n_segs, [{"net": "DP_P"}] * 2, [{"net": "DP_N"}])


def test_boardgen_kicad_pro_hsi_power_sync_and_cli_multi_run(tmp_path, monkeypatch):
    bench = {
        "name": "t",
        "rf_line_width_mm": 0.4,
        "stackup": {"copper_um": [35.0, 18.0, 35.0]},
        "chain": [["RF1", "J1.1", "U1.1"]],
        "hsi_pairs": [{"name": "LVDS0", "pos": "LVDS_P", "neg": "LVDS_N"}],
        "parts": {"U1": {"mpn": "QPL9547"}},
        "band_mhz": [500, 600],
        "spice": {"models": {}, "bench": {"name": "op"}},
        "layout": {"clearance_mm": 0.1},
        "project": {
            "hdi": {"clearance_mm": 0.09, "min_track_width_mm": 0.09, "min_via_diameter_mm": 0.25, "min_via_drill_mm": 0.1},
            "rails": [{"net": "P3V3", "source": "U2.2", "loads": {"U1.2": 1.2}}],
        },
    }
    pro = boardgen.project_file(bench, "t")
    classes = {c["name"]: c for c in pro["net_settings"]["classes"]}
    assert set(classes) == {"Default", "RF", "HSI", "Power"}
    assert classes["Default"]["clearance"] == pytest.approx(0.1)
    assert pro["board"]["design_settings"]["rules"]["min_track_width"] == pytest.approx(0.09)
    assert classes["Power"]["track_width"] >= 0.4

    py = boardgen.project_yaml(bench, "t", "chains_t.yaml")
    assert py["power"]["current_margin"] == pytest.approx(1.5)
    assert "pin_contracts" in py["gate"]

    # CLI multi-check run shares one ipc_session and runs every named check
    from edaloop import cli as cli_mod
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\ngate: [project_files]\n")
    (tmp_path / "b.kicad_pcb").write_text('(kicad_pcb (net 0 ""))')
    (tmp_path / "b.kicad_pro").write_text("{}")
    ran = []
    monkeypatch.setattr(checks, "run_check", lambda p, n: ran.append(n) or SimpleNamespace(check=n, status="pass", seconds=0.1, summary="ok", findings=[]))
    rc = cli_mod.main(["-C", str(tmp_path), "run", "project_files", "pin_contracts"])
    assert rc == 0 and ran == ["project_files", "pin_contracts"]


def test_critic_session_matches_full_critique_and_mixed_weights(tmp_path):
    pcb = tmp_path / "c.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (net 0 "") (net 1 "RF1") (net 2 "PWR") (net 3 "GND") (net 4 "HS_P") (net 5 "HS_N")\n'
        '  (footprint "L:J" (at 0 0) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "RF1")))\n'
        '  (footprint "L:U" (at 10 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "RF1"))\n'
        '                                                         (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "PWR"))\n'
        '                                                         (pad "3" smd rect (at 0 1) (size 0.4 0.4) (layers "F.Cu") (net 4 "HS_P"))\n'
        '                                                         (pad "4" smd rect (at 1 1) (size 0.4 0.4) (layers "F.Cu") (net 5 "HS_N"))\n'
        '                                                         (pad "5" smd rect (at -1 0) (size 0.4 0.4) (layers "F.Cu") (net 3 "GND"))\n'
        '                                                         (pad "6" smd rect (at -1 1) (size 0.4 0.4) (layers "F.Cu") (net 3 "GND")))\n'
        '  (footprint "L:C" (at 18 0) (property "Reference" "C1") (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 2 "PWR"))\n'
        '                                                         (pad "2" smd rect (at 0 1) (size 0.4 0.4) (layers "F.Cu") (net 3 "GND")))\n'
        '  (footprint "L:REG" (at 2 2) (property "Reference" "U2") (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "PWR")))\n'
        '  (footprint "L:F" (at 20 5) (property "Reference" "U3") (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 4 "HS_P"))\n'
        '                                                         (pad "2" smd rect (at 4 0) (size 0.4 0.4) (layers "F.Cu") (net 5 "HS_N")))\n'
        ')\n'
    )
    chains = [("RF1", ("J1", "1"), ("U1", "1"))]
    cfg = {
        "hsi_pairs": [{"name": "HS", "pos": "HS_P", "neg": "HS_N", "max_skew_mm": 0.2}],
        "power_rails": [{"net": "PWR", "source": "U2.1", "loads": {"U1.2": 1.5}}],
        "part_watts": {"U1": 1.0, "U2": 1.0},
    }
    b = CriticBoard(pcb)
    sess = placement.CriticSession(b, chains, 0.3, {}, cfg=cfg)
    # Move decoupling cap C1 close to U1 -> improves decoupling & power terms, matches full critique identically!
    for p in b.pads:
        if p.ref == "C1":
            p.x -= 6.0
    inc = sess.evaluate(moved_refs={"C1"})
    full = placement.critique(b, chains, 0.3, {}, cfg=cfg)
    assert inc.cost == pytest.approx(full.cost, abs=1e-6)
    assert inc.metrics["decoupling_excess_mm"] == pytest.approx(full.metrics["decoupling_excess_mm"], abs=1e-4)
    assert inc.metrics["thermal_crowding"] == pytest.approx(full.metrics["thermal_crowding"], abs=1e-6)


def test_hsi_companion_return_vias_and_integrity_audit(tmp_path):
    # Companion return vias should flank differential pair transitions and stay clear of pads/tracks
    sig_vias = [
        {"x": 10.0, "y": 5.0, "size": 0.3, "drill": 0.15, "net": "LVDS_P", "layers": ["F.Cu", "In2.Cu"]},
        {"x": 10.0, "y": 5.8, "size": 0.3, "drill": 0.15, "net": "LVDS_N", "layers": ["F.Cu", "In2.Cu"]},
    ]
    ret = hdi.companion_return_vias(sig_vias, existing_vias=[], pads=[], tracks=[], ground_net="GND", outline=(0.0, 0.0, 30.0, 20.0))
    assert len(ret) == 2
    assert all(v["net"] == "GND" and v["locked"] is True for v in ret)
    assert all(min(math.dist((v["x"], v["y"]), (sv["x"], sv["y"])) for sv in sig_vias) <= 1.2 for v in ret)

    # route_hsi_pairs automatically places companion return vias when transitioning inner layers
    pcb_route = tmp_path / "r.kicad_pcb"
    pcb_route.write_text(
        '(kicad_pcb (net 0 "") (net 1 "LVDS_P") (net 2 "LVDS_N") (net 3 "GND")\n'
        '  (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) (layer "d1" (type "core") (thickness 0.2))\n'
        '                  (layer "In1.Cu" (type "copper") (thickness 0.015)) (layer "d2" (type "core") (thickness 0.6))\n'
        '                  (layer "In2.Cu" (type "copper") (thickness 0.015)) (layer "d3" (type "core") (thickness 0.2))\n'
        '                  (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (footprint "L:A" (at 5 5) (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (net 1 "LVDS_P"))\n'
        '    (pad "2" smd rect (at 0 1) (size 0.3 0.3) (layers "F.Cu") (net 2 "LVDS_N")))\n'
        '  (footprint "L:B" (at 20 5) (property "Reference" "U2")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (net 1 "LVDS_P"))\n'
        '    (pad "2" smd rect (at 0 1) (size 0.3 0.3) (layers "F.Cu") (net 2 "LVDS_N"))))\n'
    )
    segs, vias, rep = hdi.route_hsi_pairs(Board(pcb_route), [{"name": "LVDS", "pos": "LVDS_P", "neg": "LVDS_N", "layer": "In2.Cu"}])
    assert segs and rep["return_vias_placed"] >= 2
    assert any(v["net"] == "GND" for v in vias)

    # Audit catches split-plane crossing, missing return via, and 3W/5W crosstalk on HSI & clock nets
    pcb_bad = tmp_path / "bad_hsi.kicad_pcb"
    pcb_bad.write_text(
        '(kicad_pcb (net 0 "") (net 1 "HS_P") (net 2 "HS_N") (net 3 "CLK_100M") (net 4 "SPI_MOSI") (net 5 "GND")\n'
        '  (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) (layer "d1" (type "core") (thickness 0.2))\n'
        '                  (layer "In1.Cu" (type "copper") (thickness 0.015)) (layer "d2" (type "core") (thickness 0.6))\n'
        '                  (layer "In2.Cu" (type "copper") (thickness 0.015)) (layer "d3" (type "core") (thickness 0.2))\n'
        '                  (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (segment (start 2 5) (end 14 5) (width 0.15) (layer "F.Cu") (net 1))\n'
        '  (segment (start 2 5.4) (end 14 5.4) (width 0.15) (layer "F.Cu") (net 2))\n'
        '  (via (at 14 5) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (segment (start 2 10) (end 14 10) (width 0.15) (layer "F.Cu") (net 3))\n'
        '  (segment (start 2 10.35) (end 10 10.35) (width 0.15) (layer "F.Cu") (net 4))\n'
        '  (segment (start 8 2) (end 8 8) (width 0.3) (layer "In1.Cu") (net 4))\n'
        '  (via (at 28 18) (size 0.56) (drill 0.254) (layers "F.Cu" "B.Cu") (net 5)))\n'
    )
    (tmp_path / "edaloop.yaml").write_text(
        "name: hsi_t\nboard: bad_hsi.kicad_pcb\n"
        "route:\n"
        "  reference_layers: [In1.Cu]\n"
        "  hsi_pairs: [{name: HS, pos: HS_P, neg: HS_N}]\n"
        "  hsi_clocks: [CLK_100M]\n"
    )
    ev = checks.run_check(Project(tmp_path), "hsi_integrity")
    ids = {f["id"] for f in ev.findings}
    assert "hsi:split_plane:HS_P" in ids
    assert "hsi:missing_return_via:HS_P" in ids
    assert "hsi:crosstalk:SPI_MOSI:CLK_100M" in ids
    assert ev.metrics["split_crossings"] >= 1
    assert ev.metrics["missing_return_vias"] >= 1
    assert ev.metrics["crosstalk_violations"] >= 1


def test_em_hops_global_cache_effective_workers_and_fast_screen(tmp_path, monkeypatch):
    import skrf

    from edaloop import em_hops

    assert 1 <= em_hops.effective_workers(16, "emerge") <= 16
    assert 1 <= em_hops.effective_workers(1, "emerge") == 1

    # 2.5D fast screen writes a valid .s2p and sees improvement when wide tap pad has In1.Cu cutout
    base_pcb = (
        '(kicad_pcb (net 0 "") (net 1 "LNAOUT") (net 2 "GND")\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "d1" (type "core") (thickness 0.2104) (epsilon_r 4.3) (loss_tangent 0.02))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.0152))\n'
        '    (layer "d2" (type "core") (thickness 1.065))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.0152))\n'
        '    (layer "d3" (type "core") (thickness 0.2104))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (footprint "L:U" (at 0 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "LNAOUT")))\n'
        '  (footprint "L:L" (at 4 0) (property "Reference" "L1") (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 1 "LNAOUT")))\n'
        '  (footprint "L:C" (at 8 0) (property "Reference" "C1") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "LNAOUT")))\n'
        '  (segment (start 0 0) (end 4 0) (width 0.36) (layer "F.Cu") (net 1))\n'
        '  (segment (start 4 0) (end 8 0) (width 0.36) (layer "F.Cu") (net 1))\n'
        '{VOID})\n'
    )
    p_no_void = tmp_path / "no_void.kicad_pcb"
    p_no_void.write_text(base_pcb.format(VOID=""))
    b0 = Board(p_no_void)
    pads0 = b0.all_pads()
    ends0 = (next(x for x in pads0 if x["name"] == "U1.1"), next(x for x in pads0 if x["name"] == "C1.1"))
    s2p0 = tmp_path / "hop0.s2p"
    r0 = em_hops.fast_screen_hop("LNAOUT", list(b0.tracks), pads0, ends0, b0, band_ghz=(0.9, 1.5), out_s2p=s2p0)
    assert s2p0.is_file()
    netw = skrf.Network(str(s2p0))
    assert len(netw.f) == 21 and r0["mode"] == "fast_2p5d"

    p_void = tmp_path / "with_void.kicad_pcb"
    void_sexpr = '  (zone (net 0) (layer "In1.Cu") (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) (polygon (pts (xy 3.2 -0.8) (xy 4.8 -0.8) (xy 4.8 0.8) (xy 3.2 0.8))))'
    p_void.write_text(base_pcb.format(VOID=void_sexpr))
    b1 = Board(p_void)
    pads1 = b1.all_pads()
    ends1 = (next(x for x in pads1 if x["name"] == "U1.1"), next(x for x in pads1 if x["name"] == "C1.1"))
    r1 = em_hops.fast_screen_hop("LNAOUT", list(b1.tracks), pads1, ends1, b1, band_ghz=(0.9, 1.5), out_s2p=tmp_path / "hop1.s2p")
    assert r1["rl_db"] > r0["rl_db"], "In1.Cu pad cutout must reduce shunt C_pad and improve fast-screen return loss"

    # Global content-addressed hop cache prevents re-running solver on second invocation
    cache_root = tmp_path / "hop_cache"
    monkeypatch.setenv("EDALOOP_HOP_CACHE", str(cache_root))
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / "b.kicad_pcb").write_text(base_pcb.format(VOID=""))
    (proj_dir / "c.yaml").write_text("chains:\n  - {net: LNAOUT, entry: U1.1, exit: C1.1}\n")
    (proj_dir / "edaloop.yaml").write_text("name: hc\nboard: b.kicad_pcb\nrf:\n  chains: c.yaml\nem_hops:\n  band_ghz: [0.9, 1.5]\n")
    p = Project(proj_dir)
    monkeypatch.setattr(
        em_hops.ground, "_facts",
        lambda bp, w: {"pads": [
            {"ref": p["name"].split(".")[0], "pad": p["name"].split(".")[1], "net": p["net"], "x": p["x"], "y": p["y"], "w": p["hw"] * 2, "h": p["hh"] * 2, "rot": p.get("ang", 0.0)}
            for p in Board(bp).all_pads()
        ]},
    )
    tech = {"Stackup": {"Layers": [
        {"Name": "F.Cu", "Kind": "Conductor", "DrawingLayers": [{"Layer": -4}]},
        {"Name": "In1.Cu", "Kind": "Conductor", "DrawingLayers": [{"Layer": -5}]},
        {"Name": "In2.Cu", "Kind": "Conductor", "DrawingLayers": [{"Layer": -6}]},
        {"Name": "B.Cu", "Kind": "Conductor", "DrawingLayers": [{"Layer": -7}]},
        {"Name": "VIA", "Kind": "Via", "SpanFromLayer": "F.Cu", "SpanToLayer": "In1.Cu", "DrawingLayers": [{"Layer": -12}]},
    ]}}
    monkeypatch.setattr(em_hops, "_pours_and_vias", lambda _p: ({-4: [], -5: [], -6: [], -7: []}, [(1.0, 1.0)], {"tech": tech, "keys": {"F.Cu": -4, "In1.Cu": -5, "In2.Cu": -6, "B.Cu": -7}}))

    calls = [0]

    def fake_solver(ws, layout):
        calls[0] += 1
        res_dir = ws / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        dst = res_dir / "emerge_Accurate.s2p"
        shutil.copy2(s2p0, dst)
        return dst, 1.2

    import shutil as _sh
    shutil = _sh
    chains = [("LNAOUT", ("U1", "1"), ("C1", "1"))]
    res1 = em_hops.run(p, {"band_ghz": [0.9, 1.5]}, Board(p.board), chains, {"solver": "emerge", "quality": "Accurate"}, "emerge_Accurate", fake_solver)
    assert calls[0] == 1 and res1["LNAOUT"]["cached"] is False
    # Wipe local project .edaloop work dir to simulate a brand new project/build with same hop geometry
    shutil.rmtree(p.work / "hops", ignore_errors=True)
    res2 = em_hops.run(p, {"band_ghz": [0.9, 1.5]}, Board(p.board), chains, {"solver": "emerge", "quality": "Accurate"}, "emerge_Accurate", fake_solver)
    assert calls[0] == 1 and res2["LNAOUT"]["cached"] is True and res2["LNAOUT"]["seconds"] == 0.0


def test_rf_pad_antipads_four_vs_two_layer_and_sizing():
    g = ground.compute_pad_antipad_grow_mm(0.8, 0.9, 0.36, 0.21, 1.065)
    assert 0.08 <= g <= 0.35

    pads = [
        {"ref": "U1", "pad": "1", "net": "LNAOUT", "x": 0.0, "y": 0.0, "w": 0.6, "h": 0.6, "rot": 0, "front": True},
        {"ref": "L1", "pad": "1", "net": "LNAOUT", "x": 5.0, "y": 0.0, "w": 1.0, "h": 1.0, "rot": 0, "front": True},
        {"ref": "R1", "pad": "1", "net": "LNAOUT", "x": 7.0, "y": 0.0, "w": 0.3, "h": 0.3, "rot": 0, "front": True},
        {"ref": "C2", "pad": "1", "net": "LNAOUT", "x": 10.0, "y": 0.0, "w": 0.6, "h": 0.6, "rot": 0, "front": True},
    ]
    chain = [["LNAOUT", "U1.1", "C2.1"]]
    # 4-layer stackup generates cutout under wide choke tap L1.1 with lower reference plane
    antipads_4l = ground.rf_pad_antipads(
        pads, chain, 0.36, [0.21, 1.065, 0.21],
        ref_layer="In1.Cu", copper_layers=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"),
    )
    assert [a["pad"] for a in antipads_4l] == ["L1.1"]
    assert antipads_4l[0]["name"] == "rf_pad_antipad:L1.1"
    assert antipads_4l[0]["layer"] == "In1.Cu"

    # 2-layer board has no lower plane below B.Cu -> must return empty
    antipads_2l = ground.rf_pad_antipads(
        pads, chain, 0.36, [1.5],
        ref_layer="B.Cu", copper_layers=("F.Cu", "B.Cu"),
    )
    assert antipads_2l == []


def test_power_pours_pdn_impedance_and_ibis_sym_contracts(tmp_path):
    from shapely.geometry import Polygon

    # 1. plan_power_pours creates disjoint islands and parallel pad stitching vias
    pcb = tmp_path / "pwr_pdn.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (net 0 "") (net 1 "P3V3") (net 2 "P1V8") (net 3 "GND")\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "d1" (type "core") (thickness 0.2) (epsilon_r 4.3))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.0152))\n'
        '    (layer "d2" (type "core") (thickness 0.6))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.0152))\n'
        '    (layer "d3" (type "core") (thickness 0.2))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (footprint "L:V1" (at 5 5) (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "P3V3"))\n'
        '    (pad "2" smd rect (at 0 1.5) (size 0.8 0.8) (layers "F.Cu") (net 3 "GND")))\n'
        '  (footprint "L:L1" (at 15 5) (property "Reference" "U2")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "P3V3"))\n'
        '    (pad "2" smd rect (at 0 1.5) (size 0.8 0.8) (layers "F.Cu") (net 2 "P1V8")))\n'
        '  (footprint "L:L2" (at 18 8) (property "Reference" "U3")\n'
        '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "P1V8")))\n'
        '  (footprint "C:0402" (at 15 3.6) (property "Reference" "C1") (property "Value" "100nF")\n'
        '    (pad "1" smd rect (at -0.4 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "P3V3"))\n'
        '    (pad "2" smd rect (at 0.4 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "GND")))\n'
        '  (footprint "C:0805" (at 14 7.0) (property "Reference" "C2") (property "Value" "10uF")\n'
        '    (pad "1" smd rect (at -0.9 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "P3V3"))\n'
        '    (pad "2" smd rect (at 0.9 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "GND")))\n'
        '  (via (at 14.5 3.6) (size 0.56) (drill 0.254) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 15.5 3.6) (size 0.56) (drill 0.254) (layers "F.Cu" "B.Cu") (net 3)))\n'
    )
    b = Board(pcb)
    rails = [
        {"net": "P3V3", "source": "U1.1", "loads": {"U2.1": 2.0}},
        {"net": "P1V8", "source": "U2.2", "loads": {"U3.1": 1.8}},
    ]
    plan = power.plan_power_pours(b, rails, layer="In2.Cu", clearance_mm=0.25, outline=(0.0, 0.0, 30.0, 20.0))
    assert set(plan["poured_nets"]) == {"P3V3", "P1V8"}
    assert len(plan["zones"]) == 2
    p_a = Polygon(plan["zones"][0]["pts"])
    p_b = Polygon(plan["zones"][1]["pts"])
    assert p_a.distance(p_b) >= 0.24
    assert len([v for v in plan["vias"] if v["net"] == "P3V3"]) >= 4

    # 2. PDN frequency-domain solver & check: flags tight target violation vs passes reasonable target
    (tmp_path / "edaloop.yaml").write_text(
        "name: pdn_t\nboard: pwr_pdn.kicad_pcb\n"
        "power:\n  rails:\n"
        "    - {net: P3V3, source: U1.1, loads: {U2.1: 2.0}}\n"
        "pdn:\n  max_loop_esl_nh: 1.5\n"
        "  rails:\n    - {net: P3V3, z_target_ohm: 0.005}\n"
    )
    ev_fail = checks.run_check(Project(tmp_path), "pdn")
    ids = {f["id"] for f in ev_fail.findings}
    assert "pdn:P3V3:target_exceeded" in ids
    assert any(a.endswith("pdn_impedance.svg") for a in ev_fail.artifacts)

    (tmp_path / "edaloop.yaml").write_text(
        "name: pdn_t\nboard: pwr_pdn.kicad_pcb\n"
        "power:\n  rails:\n"
        "    - {net: P3V3, source: U1.1, loads: {U2.1: 0.5}}\n"
        "pdn:\n  max_loop_esl_nh: 5.0\n"
        "  rails:\n    - {net: P3V3, z_target_ohm: 5.0}\n"
    )
    ev_pass = checks.run_check(Project(tmp_path), "pdn")
    assert ev_pass.status == "pass"

    # 3. IBIS + .kicad_sym auto pin-contract extraction catches wired NC, floating power_in & driver collision
    ibis = tmp_path / "ic.ibs"
    ibis.write_text(
        "[Component] CustomADC\n"
        "[Pin] signal_name model_name\n"
        "1  DOUT  IO_33\n"
        "2  NC    NC\n"
        "[Diff Pin] inv_pin\n"
        "3  4\n"
    )
    sym = tmp_path / "test.kicad_sym"
    sym.write_text(
        '(kicad_symbol_lib\n'
        '  (symbol "DriverChip"\n'
        '    (symbol "DriverChip_0_1"\n'
        '      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "1"))\n'
        '      (pin power_in line (at 0 0 0) (length 2.54) (name "VCC") (number "2"))\n'
        '      (pin no_connect line (at 0 0 0) (length 2.54) (name "NC") (number "3")))))\n'
    )
    desc_ibis = {
        "parts": {
            "U1": {"mpn": "CustomADC", "value": "CustomADC"},
            "U2": {"mpn": "DriverChip", "value": "DriverChip"},
            "U3": {"mpn": "DriverChip", "value": "DriverChip"},
        },
        "nets": {
            "SIG": ["U1.1", "U1.2", "U2.3"],          # U1.2 (IBIS NC) + U2.3 (sym no_connect) wired!
            "BUS": ["U2.1", "U3.1"],                  # Dual output driver collision!
            "unconnected-U2.2": ["U2.2"],             # power_in left unconnected!
            "P3V3": ["U3.2"],
            "unconnected-U3.3": ["U3.3"],
        },
    }
    _m, f_ibis = pin_contracts.audit_pin_contracts(
        desc=desc_ibis, sym_paths=[sym], ibis_paths=[ibis],
    )
    fids = {fid for fid, _, _ in f_ibis}
    assert "pin_contracts:nc_wired:U1.2" in fids
    assert "pin_contracts:nc_wired:U2.3" in fids
    assert "pin_contracts:driver_collision:BUS" in fids
    assert "pin_contracts:unpowered_pin:U2.2" in fids


def test_board_editor_and_boardroute_end_to_end(tmp_path):
    from edaloop.pcbfile import BoardEditor

    src = tmp_path / "br.kicad_pcb"
    src.write_text(
        '(kicad_pcb (version 20240108) (generator "t")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (net 0 "") (net 1 "NET_H") (net 2 "NET_V") (net 3 "GND")\n'
        '  (gr_rect (start 0 0) (end 16 16) (stroke (width 0.1)) (fill none) (layer "Edge.Cuts"))\n'
        '  (segment (start 1 1) (end 2 1) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (footprint "L:P" (at 2 8) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "NET_H")))\n'
        '  (footprint "L:P" (at 14 8) (property "Reference" "J2") (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "NET_H")))\n'
        '  (footprint "L:P" (at 8 2) (property "Reference" "J3") (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "NET_V")))\n'
        '  (footprint "L:P" (at 8 14) (property "Reference" "J4") (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "NET_V")))\n'
        ')\n'
    )
    dst_ed = tmp_path / "edited.kicad_pcb"
    ed = BoardEditor(src)
    ed.lock_nets(["NET_H"])
    ed.add_segments([{"net": "NET_V", "layer": "B.Cu", "start": [3.0, 3.0], "end": [5.0, 3.0], "width": 0.25}], locked=True)
    ed.add_vias([{"net": "GND", "x": 4.0, "y": 4.0, "size": 0.56, "drill": 0.254, "layers": ["F.Cu", "B.Cu"]}], locked=True)
    ed.add_zones([{"net": "GND", "layer": "B.Cu", "priority": 0, "pts": [[1, 1], [15, 1], [15, 15], [1, 15]]}])
    ed.save(dst_ed)

    b_ed = Board(dst_ed)
    assert any(t.net == "NET_H" and t.locked for t in b_ed.tracks)
    assert any(t.net == "NET_V" and t.locked and t.layer == "B.Cu" for t in b_ed.tracks)
    assert any(t.kind == "via" and t.net == "GND" and t.locked for t in b_ed.tracks)
    assert b_ed.zones_on_net("GND") == 1

    # Native Rust boardroute solves crossing nets with zero failures via PathFinder
    br_bin = Path(toolchain.paths()["boardroute"])
    if not br_bin.is_file():
        pytest.skip("boardroute release binary not built in Python-only environment")
    dst_rt = tmp_path / "routed.kicad_pcb"
    res = route_classes._boardroute(
        src, dst_rt, ["NET_H", "NET_V"], ["F.Cu", "B.Cu"], lock_routed=True,
    )
    assert res["rc"] == 0
    assert res["successful"] == 2 and res["failed"] == 0
    assert dst_rt.is_file()
    b_rt = Board(dst_rt)
    assert {t.net for t in b_rt.tracks if t.kind != "via"} >= {"NET_H", "NET_V"}


def test_rules_hdi_meanders_rf_isolation_and_hsi_fixes(tmp_path):
    from edaloop import hdi, rf_rules

    # 1. `rules` evaluates HDI/microvia boards under HDI limits and respects allow_tuning_meanders.
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "fab.yaml").write_text(
        "manufacturer: {name: TestFab}\n"
        "published_capabilities:\n"
        "  mechanical_drill: {minimum_in: 0.006, preferred_design_mm: 0.254}\n"
        "  annular_ring: {class_2_min_in: 0.005}\n"
        "engineering_defaults: {min_trace_mm: 0.1524}\n"
    )
    tuned = hdi.tune_pair_skew({"net": "ETH_P", "start": [0.0, 0.0], "end": [12.0, 0.0], "width": 0.15, "layer": "F.Cu"}, delta_mm=1.6, chamfer=False)
    seg_sexprs = "\n".join(
        f'  (segment (start {s["start"][0]} {s["start"][1]}) (end {s["end"][0]} {s["end"][1]}) (width 0.10) (layer "F.Cu") (net 1))'
        for s in tuned["segments"]
    )
    (tmp_path / "c.yaml").write_text("chains:\n  - {net: ETH_P, entry: U1.1, exit: J1.1}\n  - {net: RF_BEND, entry: U2.1, exit: J2.1}\n")
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (net 0 "") (net 1 "ETH_P") (net 2 "GND") (net 3 "RF_BEND")\n'
        '  (footprint "L:P" (at 0 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "ETH_P")))\n'
        '  (footprint "L:P" (at 12 0) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "ETH_P")))\n'
        '  (footprint "L:P" (at 0 8) (property "Reference" "U2") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "RF_BEND")))\n'
        '  (footprint "L:P" (at 12 20) (property "Reference" "J2") (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "RF_BEND")))\n'
        f"{seg_sexprs}\n"
        '  (via (at 6 4) (size 0.24) (drill 0.12) (layers "F.Cu" "In1.Cu") (net 1))\n'
        ")\n"
    )
    # Default Class 2 fails min_trace, min_drill, annular_ring & rectangular meanders, while HDI + allow_tuning_meanders passes cleanly.
    (tmp_path / "edaloop.yaml").write_text(f"name: t_hdi\nboard: b.kicad_pcb\nrf: {{chains: c.yaml}}\nrules: {{pack: {tmp_path / 'pack'}, profile: fab.yaml}}\n")
    ev_std = checks.run_check(Project(tmp_path), "rules")
    std_ids = {f["id"] for f in ev_std.findings}
    assert {"rules:min_trace", "rules:min_drill", "rules:annular_ring", "rules:rf_right_angle"} <= std_ids
    (tmp_path / "edaloop.yaml").write_text(
        f"name: t_hdi\nboard: b.kicad_pcb\nrf: {{chains: c.yaml}}\n"
        f"rules: {{pack: {tmp_path / 'pack'}, profile: fab.yaml, hdi: true, allow_tuning_meanders: true}}\n"
    )
    ev_hdi = checks.run_check(Project(tmp_path), "rules")
    assert ev_hdi.status == "pass", ev_hdi.findings
    # Adding a standalone 90-deg corner on RF_BEND must still fail even when allow_tuning_meanders is True.
    (tmp_path / "b.kicad_pcb").write_text(
        (tmp_path / "b.kicad_pcb").read_text().rsplit(")", 1)[0]
        + '  (segment (start 0 8) (end 12 8) (width 0.3) (layer "F.Cu") (net 3))\n'
        + '  (segment (start 12 8) (end 12 20) (width 0.3) (layer "F.Cu") (net 3))\n)\n'
    )
    ev_bend = checks.run_check(Project(tmp_path), "rules")
    assert any(f["id"] == "rules:rf_right_angle" and "RF_BEND" in f["message"] for f in ev_bend.findings)

    # 2. Chamfered tune_pair_skew achieves exact delta_mm with zero right-angle corners.
    tuned_ch = hdi.tune_pair_skew({"net": "ETH_P", "start": [0.0, 0.0], "end": [12.0, 0.0], "width": 0.15, "layer": "F.Cu"}, delta_mm=1.6, chamfer=True)
    assert tuned_ch["added_mm"] == pytest.approx(1.6, abs=1e-3)
    ch_pcb = tmp_path / "ch.kicad_pcb"
    ch_segs = "\n".join(
        f'  (segment (start {s["start"][0]} {s["start"][1]}) (end {s["end"][0]} {s["end"][1]}) (width 0.15) (layer "F.Cu") (net 1))'
        for s in tuned_ch["segments"]
    )
    ch_pcb.write_text(f'(kicad_pcb (net 0 "") (net 1 "ETH_P")\n{ch_segs}\n)\n')
    assert Board(ch_pcb).right_angles({"ETH_P"}) == []

    # 3. `rf_rules.audit` exempts configured isolation_nets from plane-coverage errors.
    _, rf_f = rf_rules.audit(
        Board(tmp_path / "b.kicad_pcb").tracks,
        {"pads": [], "courtyards": []},
        [["ETH_P", "U1.1", "J1.1"]],
        [],
        {},
        (1.0, 2.0),
        "In1.Cu",
        {"ETH_P": {"coverage": 0.0, "at": [1.0, 0.0]}},
        4,
        cfg={"isolation_nets": ["ETH_P"]},
    )
    assert not any(fid.startswith("rf_layout:plane:ETH_P") for fid, _, _ in rf_f)

    # 4. `hsi_integrity`: self-net on ref plane is not a split crossing, a nearby via without filled planes remains unverified, isolation_nets exempt.
    hsi_pcb = tmp_path / "hsi_self.kicad_pcb"
    hsi_pcb.write_text(
        '(kicad_pcb\n'
        '  (net 0 "") (net 1 "SPI_CLK") (net 2 "GND") (net 3 "PRI_ETH_AP")\n'
        '  (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) (layer "d1" (type "core") (thickness 0.2))\n'
        '                  (layer "In1.Cu" (type "copper") (thickness 0.015)) (layer "d2" (type "core") (thickness 0.8))\n'
        '                  (layer "In2.Cu" (type "copper") (thickness 0.015)) (layer "d3" (type "core") (thickness 0.2))\n'
        '                  (layer "B.Cu" (type "copper") (thickness 0.035))))\n'
        '  (segment (start 10 2) (end 10 14) (width 0.2) (layer "B.Cu") (net 1))\n'
        '  (segment (start 4 8) (end 14 8) (width 0.2) (layer "In2.Cu") (net 1))\n'
        '  (via (at 10 14) (size 0.56) (drill 0.30) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (via (at 10 15.2004) (size 0.56) (drill 0.30) (layers "F.Cu" "B.Cu") (net 2))\n'
        '  (via (at 30 10) (size 0.56) (drill 0.30) (layers "F.Cu" "B.Cu") (net 3))\n'
        ')\n'
    )
    hsi_metrics, hsi_f = hdi.audit_hsi_integrity(
        Board(hsi_pcb),
        {"return_via_max_mm": 1.2, "isolation_nets": ["PRI_ETH_AP"]},
        route_cfg={"reference_layers": ["In2.Cu"], "hsi_clocks": ["SPI_CLK"]},
        rf_nets={"PRI_ETH_AP"},
    )
    assert hsi_metrics["split_crossings"] == 0 and hsi_metrics["missing_return_vias"] == 1, hsi_f
    assert any("unverified_reference" in fid for fid, _, _ in hsi_f)


def test_kicad_mcp_rules_v2_pack_enforcement_and_45deg_meanders(tmp_path):
    from edaloop import dru, hdi

    # 1. Default tune_pair_skew (chamfer=True) uses 45-deg trapezoidal ramps with zero right angles even at small delta_mm.
    for delta in (0.025, 0.20, 1.60):
        res = hdi.tune_pair_skew(
            {"net": "LVDS_P", "start": [0.0, 0.0], "end": [12.0, 0.0], "width": 0.12, "layer": "F.Cu"},
            delta_mm=delta,
        )
        assert abs(res["added_mm"] - delta) < 1e-3
        p_t = tmp_path / f"m_{delta}.kicad_pcb"
        segs_s = "\n".join(
            f'  (segment (start {s["start"][0]} {s["start"][1]}) (end {s["end"][0]} {s["end"][1]}) (width 0.12) (layer "F.Cu") (net 1))'
            for s in res["segments"]
        )
        p_t.write_text(f'(kicad_pcb (net 0 "") (net 1 "LVDS_P")\n{segs_s}\n)\n')
        assert Board(p_t).right_angles({"LVDS_P"}) == []

    # 2. dru.generate_dru & parse_dru round-trip global edge_clearance and hole_clearance.
    dru_txt = dru.generate_dru({"edge_clearance_mm": 0.50, "hole_clearance_mm": 0.2032})
    rs = dru.parse_dru(dru_txt)
    assert rs.edge_clearance_mm == 0.50 and rs.hole_clearance_mm == 0.2032

    # 3. rules v2 catches origin-0 outline, non-VIPPO via-in-pad, suppressed .kicad_pro severities, small silk, bare FPID & dangling 3D models.
    pack = tmp_path / "rules_pack"
    (pack / "manufacture").mkdir(parents=True)
    (pack / "manufacture/summit_standard.yaml").write_text(
        "manufacturer: {name: Summit}\n"
        "published_capabilities:\n"
        "  mechanical_drill: {minimum_in: 0.006, preferred_design_mm: 0.254}\n"
        "  annular_ring: {class_2_min_in: 0.005, class_3_min_in: 0.007}\n"
        "engineering_defaults: {min_trace_mm: 0.1524, preferred_board_edge_copper_clearance_mm: 0.254}\n"
    )
    for fn in ("pcb_layout_rules.yaml", "drc_rules.yaml", "drawing_sheet_rules.yaml", "footprint_library_rules.yaml", "model_3d_rules.yaml"):
        (pack / "manufacture" / fn).write_text("schema_version: 1\n")

    proj = tmp_path / "proj"
    (proj / "Local.pretty").mkdir(parents=True)
    (proj / "Local.pretty/C0402.kicad_mod").write_text('(footprint "C0402")\n')
    (proj / "fp-lib-table").write_text('(fp_lib_table (lib (name "Local")(type "KiCad")(uri "${KIPRJMOD}/Local.pretty")))\n')
    (proj / "b.kicad_pro").write_text(
        '{"board": {"design_settings": {"rules": {"min_text_height": 0.7}, "rule_severities": {"silk_over_copper": "ignore"}}}}\n'
    )
    (proj / "b.kicad_pcb").write_text(
        '(kicad_pcb (paper "A4") (net 0 "") (net 1 "GND")\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
        '  (footprint "BareFP" (at 10 10)\n'
        '    (property "Reference" "C1" (at 10 10 0) (layer "F.SilkS") (effects (font (size 0.7 0.7) (thickness 0.08))))\n'
        '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "GND"))\n'
        '    (model "${KIPRJMOD}/missing.step"))\n'
        '  (via (at 10 10) (size 0.56) (drill 0.30) (layers "F.Cu" "B.Cu") (net 1))\n'
        ')\n'
    )
    (proj / "edaloop.yaml").write_text(
        f"name: b\nboard: b.kicad_pcb\nrules: {{pack: {pack}, ipc_class: 3}}\n"
    )
    ev = checks.run_check(Project(proj), "rules")
    fids = {f["id"] for f in ev.findings}
    assert {
        "rules:class3_annular_ring",
        "rules:via_in_pad",
        "rules:board_at_origin",
        "rules:suppressed_drc_severity",
        "rules:relaxed_project_rule",
        "rules:bare_fpid",
        "rules:dangling_3d_model",
        "rules:silk_text_height",
        "rules:silk_text_thickness",
    } <= fids, fids







