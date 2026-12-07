"""Tests for the KiCon Europe & KiCAD-Prism inspired engineering suite in edaloop."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from edaloop import (
    checks,
    compare,
    datasheets,
    docs_lab,
    dru,
    jobset,
    ledger,
    mechanical,
    pin_contracts,
    pin_map,
    project,
    rigid_flex,
    schematic,
    spice,
    symbolic,
)


def _mini_pcb(
    tmp_path: Path,
    *,
    extra_fps: str = "",
    extra_tracks: str = "",
    extra_graphics: str = "",
    name: str = "board.kicad_pcb",
) -> Path:
    p = tmp_path / name
    p.write_text(
        f"""(kicad_pcb (version 20241229) (generator "edaloop-test")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" power)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
    (38 "User.Eco1" user)
  )
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "prepreg") (thickness 0.2) (epsilon_r 3.6))
    (layer "In1.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 2" (type "core") (thickness 1.1) (epsilon_r 4.2))
    (layer "B.Cu" (type "copper") (thickness 0.035))
  ))
  (net 0 "")
  (net 1 "GND")
  (net 2 "RF_IN")
  (net 3 "+3V3")
  (gr_rect (start 0 0) (end 40 25) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (footprint "Connector_Coaxial:SMA_Edge"
    (layer "F.Cu")
    (uuid "11111111-1111-1111-1111-111111111111")
    (at 4 12.5 0)
    (property "Reference" "J1" (at 0 -2 0))
    (property "Value" "SMA" (at 0 2 0))
    (property "MPN" "CONSMA001" (at 0 3 0))
    (property "Datasheet" "https://example.com/sma.pdf" (at 0 4 0))
    (pad "1" smd rect (at 0 0) (size 1.2 0.8) (layers "F.Cu" "F.Mask") (net 2 "RF_IN"))
    (pad "2" smd rect (at -1.5 0) (size 1.2 1.2) (layers "F.Cu" "B.Cu" "F.Mask") (net 1 "GND"))
  )
  (footprint "Resistor_SMD:R_0402"
    (layer "F.Cu")
    (uuid "22222222-2222-2222-2222-222222222222")
    (at 20 12.5 0)
    (property "Reference" "U1" (at 0 -2 0))
    (property "Value" "QPL9547" (at 0 2 0))
    (property "MPN" "QPL9547" (at 0 3 0))
    (property "Datasheet" "https://example.com/qpl9547.pdf" (at 0 4 0))
    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "RF_IN"))
    (pad "2" smd rect (at 1 0) (size 1.0 1.0) (layers "B.Cu") (net 3 "+3V3"))
    (pad "3" smd rect (at 0 2) (size 1.2 1.2) (layers "B.Cu") (net 1 "GND"))
  )
  {extra_fps}
  {extra_tracks}
  {extra_graphics}
)"""
    )
    return p


def _write_proj(tmp_path: Path, board: Path, extra_cfg: dict | None = None) -> project.Project:
    import yaml

    cfg = {
        "name": "demo",
        "board": board.name,
        "rf": {"chains": "chains.yaml"},
        "power": {
            "rails": [{"net": "+3V3", "source": "J1.1", "loads": {"U1.2": 0.1}}],
        },
        "gate": ["dft", "doc_hygiene", "rigid_flex"],
        **(extra_cfg or {}),
    }
    (tmp_path / "chains.yaml").write_text("chains: []\n")
    (tmp_path / "edaloop.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    return project.Project(tmp_path)


def test_dru_generate_parse_and_clearance(tmp_path: Path):
    text = dru.generate_dru({"rf_hsi_clearance_mm": 0.75, "courtyard_overrides": [{"pattern": "C*", "clearance_mm": 0.08}]})
    assert '(version 1)' in text
    assert "A.NetClass == 'RF' && B.NetClass == 'HSI'" in text
    p = tmp_path / "test.kicad_dru"
    p.write_text(text)
    rs = dru.parse_dru(p)
    assert dru.clearance_between(rs, "RF", "HSI", 0.2) == 0.75
    assert dru.clearance_between(rs, "HSI", "RF", 0.2) == 0.75
    assert dru.clearance_between(rs, "Signal", "Default", 0.2) == 0.2
    assert len(rs.courtyard_overrides) == 1
    assert rs.courtyard_overrides[0].clearance_mm == 0.08


def test_pin_map_roundtrip_and_contracts(tmp_path: Path):
    sexp = pin_map.format_pin_map_sexp({"A": "1", "C": ["2", "3"]})
    assert '(pin "A" (pad "1"))' in sexp
    sch = tmp_path / "demo.kicad_sch"
    sch.write_text(
        '(kicad_sch (version 20260101)\n'
        '  (symbol (lib_id "Device:D") (at 10 10 0)\n'
        '    (property "Reference" "D1" (at 0 0 0))\n'
        f'    {sexp}\n'
        '  )\n)\n'
    )
    maps = pin_map.extract_pin_maps(sch)
    assert pin_map.resolve_pin_to_pad("D1", "C", maps) == ["2", "3"]
    assert pin_map.resolve_pad_to_pin("D1", "3", maps) == "C"

    pcb = _mini_pcb(tmp_path)
    # Remap QPL9547 NC pin "1" -> physical pad "99" (not wired), while physical pad 1 is wired
    ds = datasheets.DatasheetSpec(
        mpn="QPL9547",
        pins={"A": {"role": "rf_in"}, "NC_PIN": {"role": "nc"}, "GND_PIN": {"role": "gnd"}},
    )
    m = {"U1": {"A": ["1"], "GND_PIN": ["3"], "NC_PIN": ["99"]}}
    from edaloop.pcbfile import Board
    metrics, findings = pin_contracts.audit_pin_contracts(
        board=Board(pcb),
        custom_contracts={"QPL9547": datasheets.to_pin_contract(ds)},
        pin_maps=m,
    )
    assert metrics["contracts_matched"]["U1"]
    assert not any("nc_wired" in f[0] for f in findings)


def test_datasheets_dbl_prism_and_lifecycle(tmp_path: Path):
    md = tmp_path / "LNA.md"
    md.write_text(
        """---
mpn: QPL9547
manufacturer: Qorvo
lifecycle: NRND
source: qpl9547.pdf
---
| Parameter | Value | Page |
|---|---|---|
| I_max | 0.45 A | p. 3 |
| R_thJA | 42 C/W | p. 4 |
| Package Height | 0.95 mm | p. 11 |

| Pin | Name | Role | Source |
|---|---|---|---|
| 1 | NC | nc | p. 2 |
| 2 | RFIN | rf_in | p. 2 |
"""
    )
    specs = datasheets.load_datasheet_specs(md)
    sp = specs["QPL9547"]
    assert sp.max_current_a == 0.45
    assert sp.r_th_ja_c_per_w == 42.0
    assert sp.height_mm == 0.95
    assert sp.provenance["height_mm"] == "qpl9547.pdf#page=11"
    assert sp.lifecycle == "nrnd"

    db_path = tmp_path / "parts.sqlite"
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE rf (MPN TEXT, Lifecycle TEXT)")
    con.execute("INSERT INTO rf VALUES ('EOL-100', 'EOL')")
    con.commit()
    con.close()
    dbl = tmp_path / "lib.kicad_dbl"
    dbl.write_text(json.dumps({"source": {"sqlite_path": "parts.sqlite"}, "libraries": [{"name": "RF", "table": "rf"}]}))
    dbl_rows = datasheets.load_kicad_dbl(dbl)
    prism_rows = datasheets.parse_prism_catalog_payload([
        {"mpn": "CONSMA001", "revision": "r3", "lifecycle": "released"},
    ])
    pcb = _mini_pcb(tmp_path)
    proj = _write_proj(tmp_path, pcb, {
        "part_lifecycle": {
            "dbl_files": ["lib.kicad_dbl"],
            "datasheet_paths": ["LNA.md"],
        },
    })
    ev = checks.run_check(proj, "part_lifecycle")
    assert ev.status == "warn"
    assert len(dbl_rows) == 1 and prism_rows[0]["lifecycle"] == "active"


def test_jobset_variants_and_variant_ledger(tmp_path: Path):
    js_path = tmp_path / "Outputs.kicad_jobset"
    jobset.write_jobset(js_path, "demo", variant="EU")
    data = json.loads(js_path.read_text())
    assert data["meta"]["version"] == 1
    assert data["outputs"][0]["type"] == "folder"
    types = {j["type"] for j in data["jobs"]}
    assert {"sch_export_plot_pdf", "sch_export_bom", "pcb_export_gerbers", "pcb_export_drill", "pcb_export_pos", "pcb_export_3d"} <= types

    sch = tmp_path / "demo.kicad_sch"
    sch.write_text(
        '(kicad_sch (version 20260101)\n'
        '  (symbol (lib_id "Device:R") (at 10 10 0)\n'
        '    (property "Reference" "R1" (at 0 0 0))\n'
        '    (property "Value" "100R" (at 0 2 0))\n'
        '    (variant "EU" (dnp yes))\n'
        '    (variant "US" (dnp no) (property "Value" "50R"))\n'
        '  )\n)\n'
    )
    vdefs = jobset.parse_variants(sch)
    parts = [{"ref": "R1", "value": "100R"}]
    eu = jobset.resolve_variant_parts(parts, "EU", vdefs)
    us = jobset.resolve_variant_parts(parts, "US", vdefs)
    assert eu[0]["dnp"] is True
    assert us[0]["value"] == "50R"

    ld = ledger.Ledger(tmp_path)
    ld.append(ledger.Evidence("spice", "pass", "EU ok", {}, variant="EU"))
    ld.append(ledger.Evidence("spice", "fail", "US fail", {}, variant="US"))
    assert ld.latest(variant="EU")["spice"].status == "pass"
    assert ld.latest(variant="US")["spice"].status == "fail"


def test_spice_group_views_and_symbolic_mna(tmp_path: Path):
    sch = tmp_path / "demo.kicad_sch"
    sch.write_text(
        '(kicad_sch (version 20260101)\n'
        '  (symbol (lib_id "Device:R") (at 0 0 0) (uuid "u-r1") (property "Reference" "R1" (at 0 0 0)))\n'
        '  (symbol (lib_id "Device:R") (at 0 0 0) (uuid "u-r2") (property "Reference" "R2" (at 0 0 0)))\n'
        '  (group "StageA" (members "u-r1"))\n'
        ')\n'
    )
    grps = spice.extract_schematic_groups(sch)
    assert grps == {"StageA": {"R1"}}
    parts = [
        spice.Part("R1", "50R", "", {"1": "IN", "2": "OUT"}),
        spice.Part("R2", "10k", "", {"1": "OUT", "2": "GND"}),
        spice.Part("FID1", "FIDUCIAL", "", {}),
    ]
    kept, excl = spice.filter_parts_for_view(parts, bench={"groups": ["StageA"]}, schematic_groups=grps)
    assert [p.ref for p in kept] == ["R1"]
    assert len(excl) == 2
    cov = spice.simulation_coverage({"StageA": {"R1"}, "StageB": {"R2"}}, [{"groups": ["StageA"]}])
    assert cov["coverage_pct"] == 50.0
    deck = spice.build_deck(
        "test",
        kept,
        {"R1": {"kind": "value", "value": "50"}},
        spice.bench_template("xspice_noise", output="OUT", source="Vin"),
        exclusions=excl,
    )
    assert ".option ngbehavior=ki" in deck
    assert "* excluded FID1:" in deck

    # Symbolic 1st-order RC low-pass: fc = 1 / (2*pi*1k*100n) ~ 1591.5 Hz
    res = symbolic.analyze_transfer_function(
        [
            symbolic.LinearElement("R", "R1", ("IN", "OUT"), 1000.0),
            symbolic.LinearElement("C", "C1", ("OUT", "0"), 100e-9),
        ],
        "IN",
        "OUT",
    )
    assert res["stable"] is True
    assert abs(res["dc_gain"] - 1.0) < 1e-4
    assert 1500.0 <= res["poles_hz"][0] <= 1700.0


def test_docs_lab_semantic_diff_tables_hygiene_and_git_notes(tmp_path: Path):
    pcb1 = _mini_pcb(tmp_path, name="v1.kicad_pcb")
    pcb2 = _mini_pcb(
        tmp_path,
        name="v2.kicad_pcb",
        extra_tracks='(segment (start 4 12.5) (end 19 12.5) (width 0.3) (layer "F.Cu") (net 2))',
    )
    for theme in ("light", "dark", "blueprint"):
        res = docs_lab.generate_docs_lab(pcb2, tmp_path / f"docs_{theme}", theme=theme, rf_nets={"RF_IN"})
        assert (tmp_path / f"docs_{theme}" / res["net_class_atlas"]).exists()
        assert (tmp_path / f"docs_{theme}" / res["mechanical_outline"]).exists()
        assert (tmp_path / f"docs_{theme}" / "icd_J1.html").exists()

    sdiff = compare.semantic_diff(pcb1, pcb2)
    assert sdiff["changed"] is True
    assert any(c["domain"] == "track" and c["item"] == "RF_IN" and c["kind"] == "modified" for c in sdiff["changes"])

    tbl = schematic.format_kicad_table(["Rail", "I_max"], [["+3V3", "0.5A"]], 10.0, 20.0)
    tbox = schematic.format_field_text_box("Part: ${U1:MPN}", 10.0, 40.0)
    assert "(table (column_count 2)" in tbl and "${U1:MPN}" in tbox

    # Git notes attach/read
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    ld = ledger.Ledger(repo)
    ld.append(ledger.Evidence("drc", "pass", "0 errors", {"board.kicad_pcb": "abc"}))
    ledger.attach_git_note(repo, ld)
    note = ledger.read_git_note(repo)
    assert note and note["checks"]["drc"]["status"] == "pass"

    proj = _write_proj(tmp_path, pcb2, {"doc_hygiene": {"require_mpn": True}})
    ev = checks.run_check(proj, "doc_hygiene")
    assert ev.status == "pass"


def test_step_dft_and_rigid_flex(tmp_path: Path):
    step = tmp_path / "U1.step"
    step.write_text(
        "ISO-10303-21;\nDATA;\n"
        "#1=CARTESIAN_POINT('A',(-2.0,-2.0,0.0));\n"
        "#2=CARTESIAN_POINT('B',(2.0,2.0,6.5));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n"
    )
    assert mechanical.step_bbox_mm(step) == (4.0, 4.0, 6.5)

    # Probe U1.2 (+3V3) & U1.3 (GND) are only 2.24 mm apart -> passes 1.9 mm pitch, passes 0.8 mm pad
    pcb = _mini_pcb(
        tmp_path,
        extra_tracks='(via (at 12 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3))',
    )
    rig_path = tmp_path / "test_rig.json"
    manifest = mechanical.export_test_rig_manifest(
        pcb,
        rig_path,
        rails=[{"net": "+3V3", "source": "U1.2", "loads": {}}],
        step_dirs=[tmp_path],
    )
    assert rig_path.exists() and len(manifest["probes"]) == 2
    assert manifest["dft_violations"] == 0

    proj = _write_proj(
        tmp_path,
        pcb,
        {
            "rigid_flex": {
                "bend_zones": [
                    {
                        "name": "hinge",
                        "bounds": [10.0, 3.0, 15.0, 7.0],
                        "axis": "H",
                        "flex_thickness_mm": 0.12,
                        "layer_count": 2,
                        "bend_radius_mm": 1.0,  # < 10 * 0.12 = 1.2 mm! plus via at (12, 5)
                    }
                ]
            }
        },
    )
    ev_rf = checks.run_check(proj, "rigid_flex")
    assert ev_rf.status == "fail"
    fids = {f["id"] for f in ev_rf.findings}
    assert "rigid_flex:hinge:radius" in fids and "rigid_flex:hinge:via" in fids

    assert rigid_flex.ipc2223_min_bend_radius_mm(0.12, 2, dynamic=False) == 1.2


def test_datasheets_http_and_prism_remote_library():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen_auth: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            if self.path == "/v1/categories.json":
                body = json.dumps([{"id": 1, "name": "RF"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/parts/category/1.json":
                body = json.dumps({
                    "parts": [
                        {
                            "id": "p-1",
                            "mpn": "QPL9547",
                            "revision": "r4",
                            "lifecycle": "released",
                            "fields": {"Height": "0.95 mm", "MaxCurrent": "0.45 A"},
                        }
                    ]
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/v1/parts/QPL9547.md":
                md = (
                    "---\nmpn: QPL9547\nlifecycle: Active\nsource: qpl9547.pdf\n---\n"
                    "| Parameter | Value | Page |\n|---|---|---|\n| I_max | 0.45 A | p. 3 |\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown")
                self.end_headers()
                self.wfile.write(md)
            else:
                self.send_response(404)
                self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        cat = datasheets.fetch_prism_remote_library(base, token="secret-tok")
        assert len(cat) == 1
        assert cat[0]["mpn"] == "QPL9547"
        assert cat[0]["lifecycle"] == "active"
        assert cat[0]["height_mm"] == 0.95
        assert "Bearer secret-tok" in seen_auth

        ds = datasheets.fetch_datasheets_md("QPL9547", base_url=base)
        assert ds.mpn == "QPL9547"
        assert ds.max_current_a == 0.45
        assert ds.provenance["max_current_a"].endswith("#page=3")
    finally:
        srv.shutdown()
        srv.server_close()
