"""Tests for Option 1 Hybrid via-welding policy in edaloop (rf_rules, ground, checks, dru, placement)."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from edaloop import checks, dru, ground, placement, rf_rules
from edaloop.project import Project
from edaloop.scripts.kicad_pcb import Board as KicadBoard

STACKUP = (
    '(layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
    '(setup (stackup '
    '(layer "F.Cu" (type "copper") (thickness 0.035)) '
    '(layer "dielectric 1" (type "core") (thickness 0.2) (epsilon_r 3.6)) '
    '(layer "B.Cu" (type "copper") (thickness 0.035))))'
)


def _pcb(nets: list[str], body: str) -> str:
    head = '(kicad_pcb (version 20240108) (generator "t") (net 0 "")' + "".join(
        f' (net {i} "{n}")' for i, n in enumerate(nets, 1)
    )
    return head + "\n" + STACKUP + "\n" + body + "\n)\n"


def _proj(tmp_path: Path, pcb_text: str, yaml_extra: str = "") -> Project:
    (tmp_path / "b.kicad_pcb").write_text(pcb_text)
    (tmp_path / "edaloop.yaml").write_text(
        "name: via_policy_test\nboard: b.kicad_pcb\n"
        "chains:\n  - name: rx\n    nets: [RF]\n" + yaml_extra
    )
    return Project(tmp_path)


def test_rf_rules_option1_defaults_and_land_patterns():
    assert rf_rules.DEFAULTS["via_policy"] == "option1_hybrid"
    assert rf_rules.DEFAULTS["via_weld_hole_gap_mm"] == pytest.approx(0.18)
    assert rf_rules.DEFAULTS["shunt_twin_weld_vias"] is True
    assert rf_rules.DEFAULTS["paddle_paste_min_ratio"] == pytest.approx(0.40)
    assert rf_rules.DEFAULTS["paddle_paste_max_ratio"] == pytest.approx(0.60)
    for pat in ("PHA-1H+", "PE43711", "DG1677", "LFCN-530+", "LFCN-630+", "TPS7B81"):
        assert any(re.search(rx, pat) for rx, _spec in rf_rules.LAND_PATTERNS), pat


def test_tangent_weld_offset_and_twin_shunt_pad_vias(tmp_path, monkeypatch):
    assert ground.WELD_HOLE_GAP_MM == pytest.approx(0.18)
    assert ground.tangent_weld_offset_mm(via_d=0.62, drill_d=0.26, hole_gap_mm=0.18) == pytest.approx(0.31)
    assert ground.tangent_weld_offset_mm() == pytest.approx(0.307)

    pads = [
        {"ref": "C1", "pad": "1", "net": "RF",  "x": 19.5, "y": 20.0, "w": 0.54, "h": 0.64, "rot": 0.0, "drill": 0.0, "front": True, "back": False, "clearance": None},
        {"ref": "C1", "pad": "2", "net": "GND", "x": 20.5, "y": 20.0, "w": 0.54, "h": 0.64, "rot": 0.0, "drill": 0.0, "front": True, "back": False, "clearance": None},
    ]
    bench = {"parts": {"C1": {"value": "10n"}}, "layout": {"footprints": {"C1": "R_0402"}}}
    p = SimpleNamespace(root=tmp_path, board=tmp_path / "b.kicad_pcb", section=lambda k: {})
    p.board.write_text(_pcb(["RF", "GND"], '(gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts"))'))
    written = {}
    monkeypatch.setattr(ground, "_load", lambda _p: (bench, {}))
    monkeypatch.setattr(ground, "_facts", lambda _b, _w: {"pads": pads, "outline": [0, 0, 40, 40], "keepouts": []})
    monkeypatch.setattr(ground, "_planned_lines", lambda _b, _f, board=None: [])
    monkeypatch.setattr(ground, "_write_vias", lambda _b, pts, locked, _w: written.setdefault("vias", pts))
    monkeypatch.setattr(ground, "_op", lambda *a, **k: {"added": 0})

    res = ground.pad_vias(p)
    assert res["vias"] == 2
    pts = written["vias"]
    assert len(pts) == 2
    # Both tangent annulus weld vias touch C1.2 (<= RADIUS) and sit >= 0.18 mm drill-to-pad
    for vx, vy in pts:
        gap = ground.pad_gap(pads[1], vx, vy)
        assert gap <= ground.RADIUS
        assert gap - ground.DRILL / 2.0 >= 0.18 - 1e-6


def test_paddle_paste_windows_ratio_and_avoidance():
    vias = [(-0.7, -0.7), (0.7, -0.7), (-0.7, 0.7), (0.7, 0.7)]
    wins = ground.paddle_paste_windows(2.8, 2.8, vias, target_ratio=0.50)
    assert wins
    total_area = sum(w["w"] * w["h"] for w in wins)
    ratio = total_area / (2.8 * 2.8)
    assert 0.10 <= ratio <= 0.65
    for w in wins:
        for vx, vy in vias:
            assert abs(w["cx"] - vx) >= 0.12 or abs(w["cy"] - vy) >= 0.12


def test_rotated_paddle_no_false_via_in_pad_vs_small_pad_flag(tmp_path):
    pcb = _pcb(
        ["RF", "GND"],
        '(footprint "QFN" (at 15 15 90) (property "Reference" "U1") (property "Value" "QPL9547")'
        ' (pad "7" smd rect (at 0 0 90) (size 3.0 1.8) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "GND"))'
        ' (pad "1" smd rect (at -1.4 0.5 90) (size 0.55 0.30) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "RF")))\n'
        '(via (at 15.0 15.0) (size 0.50) (drill 0.24) (layers "F.Cu" "B.Cu") (net 2))\n'
        '(footprint "R_0402" (at 28 15) (property "Reference" "C1") (property "Value" "10n")'
        ' (pad "1" smd rect (at -0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "RF"))'
        ' (pad "2" smd rect (at 0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "GND")))\n'
        '(via (at 28.5 15.0) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 2))\n'
        '(footprint "R_0402" (at 34 15) (property "Reference" "C2") (property "Value" "10n")'
        ' (pad "1" smd rect (at -0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "RF"))'
        ' (pad "2" smd rect (at 0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "GND")))\n'
        '(via (at 34.96 15.0) (size 0.62) (drill 0.26) (layers "F.Cu" "B.Cu") (net 2))\n'
        '(gr_rect (start 0 0) (end 45 40) (layer "Edge.Cuts"))',
    )
    p = _proj(tmp_path, pcb)
    out = checks.rules(p)
    by_id = {f.id: f for f in out.findings}
    assert "rules:via_in_pad" in by_id and "C1.2@" in by_id["rules:via_in_pad"].message
    assert "U1.7" not in by_id["rules:via_in_pad"].message
    assert "rules:via_mask_dam" in by_id and "C2.2(dam=" in by_id["rules:via_mask_dam"].message
    assert out.metrics["exposed_paddle_via_count"] >= 1
    assert len(out.metrics["via_mask_dam_hits"]) >= 1


def test_dru_generate_and_parse_option1_via_policy(tmp_path):
    rs_in = dru.CustomRuleSet(via_policy="option1_hybrid", via_weld_hole_gap_mm=0.18)
    text = dru.generate_dru(rs_in)
    assert "# via_policy: option1_hybrid" in text
    assert "Non_VIPPO_Small_Pad_Hole_Mask_Dam" in text
    assert "0.180mm" in text

    p = tmp_path / "board.kicad_dru"
    p.write_text(text)
    rs_out = dru.parse_dru(p)
    assert rs_out.via_policy == "option1_hybrid"
    assert rs_out.via_weld_hole_gap_mm == pytest.approx(0.18)


def test_placement_critic_ground_weld_blocked_metric(tmp_path):
    pcb = _pcb(
        ["RF", "GND", "SIG2"],
        '(footprint "C_0402" (at 20 20) (property "Reference" "C1") (property "Value" "10n")'
        ' (pad "1" smd rect (at -0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "RF"))'
        ' (pad "2" smd rect (at 0.5 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "GND")))\n'
        '(footprint "R_0402" (at 20.8 20) (property "Reference" "R1") (property "Value" "50")'
        ' (pad "1" smd rect (at 0 0) (size 1.8 1.8) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "SIG2"))'
        ' (pad "2" smd rect (at 2.0 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "RF")))\n'
        '(gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts"))',
    )
    p = _proj(tmp_path, pcb)
    crit = placement.critique(
        KicadBoard(p.board),
        chains=[("RF", ("C1", "1"), ("R1", "2"))],
        cfg={
            "ground_nets": ["GND"],
            "via_policy": "option1_hybrid",
            "via_weld_hole_gap_mm": 0.18,
            "cost_weights": {"ground_weld_blocked": 2.0},
        },
    )
    assert crit.metrics["ground_weld_blocked"] == 1
    assert any(fid == "placement:ground_weld:C1.2" for fid, _msg, _sev in crit.findings)
