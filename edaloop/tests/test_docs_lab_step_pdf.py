"""Tests for STEP 3D orthographic projections and multi-page A3 PDF fabrication/assembly packs."""
from __future__ import annotations

import shutil
from pathlib import Path

from edaloop import docs_lab, mechanical


def _demo_pcb(tmp_path: Path) -> Path:
    p = tmp_path / "demo.kicad_pcb"
    p.write_text(
        """(kicad_pcb (version 20241229) (generator "edaloop-test")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" power)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "RF_IN")
  (net 3 "+3V3")
  (gr_rect (start 0 0) (end 45 28) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (footprint "Conn:SMA" (layer "F.Cu") (at 5 14 0)
    (property "Reference" "J1" (at 0 -2 0))
    (property "Value" "SMA" (at 0 2 0))
    (pad "1" smd rect (at 0 0) (size 1.2 0.8) (layers "F.Cu") (net 2 "RF_IN"))
    (pad "2" smd rect (at -1.5 0) (size 1.2 1.2) (layers "F.Cu" "B.Cu") (net 1 "GND"))
  )
  (footprint "Module:LNA_MOD" (layer "F.Cu") (at 22 14 0)
    (property "Reference" "U1" (at 0 -2 0))
    (property "Value" "LNA_BOX" (at 0 2 0))
    (pad "1" smd rect (at -2 0) (size 0.9 0.9) (layers "F.Cu") (net 2 "RF_IN"))
    (pad "2" smd rect (at 2 0) (size 0.9 0.9) (layers "F.Cu") (net 3 "+3V3"))
    (pad "3" smd rect (at 0 2) (size 1.2 1.2) (layers "B.Cu") (net 1 "GND"))
  )
)"""
    )
    return p


def _write_step_box(path: Path, w: float = 6.0, d: float = 4.0, h: float = 4.2) -> Path:
    hw, hd = w / 2.0, d / 2.0
    path.write_text(
        f"""ISO-10303-21;
HEADER;
ENDSEC;
DATA;
#10=CARTESIAN_POINT('P0',({-hw},{-hd},0.0));
#11=CARTESIAN_POINT('P1',({hw},{-hd},0.0));
#12=CARTESIAN_POINT('P2',({hw},{hd},0.0));
#13=CARTESIAN_POINT('P3',({-hw},{hd},0.0));
#14=CARTESIAN_POINT('P4',({-hw},{-hd},{h}));
#15=CARTESIAN_POINT('P5',({hw},{-hd},{h}));
#20=VERTEX_POINT('',#10);
#21=VERTEX_POINT('',#11);
#22=VERTEX_POINT('',#12);
#23=VERTEX_POINT('',#14);
#24=VERTEX_POINT('',#15);
#30=EDGE_CURVE('',#20,#21,#40,.T.);
#31=EDGE_CURVE('',#21,#22,#41,.T.);
#32=EDGE_CURVE('',#20,#23,#42,.T.);
#33=EDGE_CURVE('',#23,#24,#43,.T.);
ENDSEC;
END-ISO-10303-21;
"""
    )
    return path


def test_step_geometry_orthographic_and_a3_pack(tmp_path: Path):
    step_dir = tmp_path / "models"
    step_dir.mkdir()
    u1_step = _write_step_box(step_dir / "U1.step", w=6.0, d=4.0, h=4.2)
    geom = mechanical.parse_step_geometry(u1_step)
    assert geom is not None
    assert geom["mode"] == "edge_curve"
    assert geom["bbox_mm"] == (-3.0, -2.0, 0.0, 3.0, 2.0, 4.2)

    top_edges = mechanical.project_step_orthographic(geom, "top", x_mm=22.0, y_mm=14.0, rot_deg=0.0, board_t=1.6)
    front_edges = mechanical.project_step_orthographic(geom, "front", x_mm=22.0, y_mm=14.0, rot_deg=0.0, board_t=1.6)
    right_edges = mechanical.project_step_orthographic(geom, "right", x_mm=22.0, y_mm=14.0, rot_deg=0.0, board_t=1.6)
    assert len(top_edges) >= 2 and len(front_edges) >= 2 and len(right_edges) >= 2

    pcb = _demo_pcb(tmp_path)
    out = tmp_path / "docs_lab"
    res = docs_lab.generate_docs_lab(
        pcb,
        out,
        theme="blueprint",
        rf_nets={"RF_IN"},
        power_nets={"+3V3"},
        step_dirs=[step_dir],
        pdf=False,
    )
    mech_html = (out / res["mechanical_outline"]).read_text()
    assert "Top View (XY)" in mech_html
    assert "Front Elevation (XZ)" in mech_html
    assert "Right Elevation (YZ)" in mech_html
    assert "step_3d" in mech_html
    assert "assumed_by_kind" in mech_html

    pack_html = (out / res["fabrication_pack"]).read_text()
    assert "size:A3 landscape" in pack_html
    assert "SHEET 1 OF 4" in pack_html
    assert "SHEET 4 OF 4" in pack_html
    assert (out / res["assembly_sheet"]).exists()


def test_docs_lab_pdf_export_when_renderer_present(tmp_path: Path):
    pcb = _demo_pcb(tmp_path)
    out = tmp_path / "docs_pdf"
    res = docs_lab.generate_docs_lab(pcb, out, theme="light", rf_nets={"RF_IN"}, pdf=True)
    pdf_info = res["pdf_export"]
    has_chrome = any(
        Path(c).exists()
        for c in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        )
    ) or any(shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser", "weasyprint"))
    if has_chrome:
        assert pdf_info["ok"] is True
        pdf_path = Path(pdf_info["pdf"])
        raw = pdf_path.read_bytes()
        assert raw.startswith(b"%PDF-") and pdf_path.stat().st_size > 2000
    else:
        assert pdf_info["ok"] is False and "no PDF renderer" in pdf_info["error"]
