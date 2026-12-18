import hashlib

import pytest
import yaml

from edaloop import checks
from edaloop.project import Project


def project(tmp_path, rules, copper="", model=""):
    (tmp_path / "b.kicad_pcb").write_text(f"""(kicad_pcb (version 20240108)
      (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (31 "B.Cu" signal))
      (net 1 "SIG") (net 2 "GND")
      (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts"))
      (footprint "Lib:Chip" (layer "F.Cu") (at 4 10)
        (property "Reference" "U1")
        (pad "1" smd rect (at -1 0) (size 1 0.5) (layers "F.Cu") (net 1))
        (pad "2" smd rect (at 1 0) (size 1 0.5) (layers "F.Cu") (net 2))
        {model})
      (footprint "Lib:Jack" (layer "F.Cu") (at 1 10)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1)))
      {copper})""")
    (tmp_path / "edaloop.yaml").write_text(yaml.safe_dump(dict(name="test", board="b.kicad_pcb", rules=rules)))
    return Project(tmp_path)


def ids(p):
    return {f.id for f in checks.rules(p).findings}


def test_identity_and_transform(tmp_path):
    path = tmp_path / "chip.step"
    path.write_bytes(b"approved")
    model = dict(file=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    spec = dict(model=model, footprint="Lib:Chip", pin_count=2, mount="smd", terminals_mm={1: [-1, 0]})
    p = project(tmp_path, {"components": {"U1": spec}}, model='(model "chip.step")')
    out = checks.rules(p)
    assert str(path.resolve()) in out.inputs
    assert not {"rules:model_identity", "rules:terminal", "rules:mount", "rules:pin_count"} & ids(p)
    path.write_bytes(b"wrong")
    assert "rules:model_identity" in ids(p)
    spec.update(mount="thru_hole", pin_count=3, terminals_mm={1: [1, 0]}, body_mm=[6, 2])
    p = project(tmp_path, {"components": {"U1": spec}}, model='(model "chip.step" (rotate (xyz 0 0 90)))')
    assert {"rules:pin_count", "rules:mount", "rules:terminal", "rules:body_overlap", "rules:model_transform"} <= ids(p)


@pytest.mark.parametrize("angle,blocked", [(180, False), (0, True)])
def test_connector(tmp_path, angle, blocked):
    cfg = dict(angle_deg=angle, width_mm=2, depth_mm=5)
    result = ids(project(tmp_path, {"connectors": {"J1": cfg}}))
    assert ("rules:connector_facing" in result) == blocked
    assert ("rules:connector_access" in result) == blocked


def traces(points, width=0.2):
    return "".join(f'(segment (start {a} {b}) (end {x} {y}) (width {width}) (layer "F.Cu") (net 1))'
                   for (a, b), (x, y) in zip(points, points[1:]))


def test_route_geometry(tmp_path):
    spec = dict(nets=["SIG"], grid_mm=0.025, pad_exits={"U1.1": [-1, 0]})
    rules = {"route_geometry": spec}
    good = traces([(3, 10), (2, 10), (1, 9)])
    assert not {"rules:off_grid", "rules:angled_pad_exit", "rules:non_octilinear_angle"} & ids(project(tmp_path, rules, good))
    bad = traces([(3, 10), (2.11, 10.25), (2.11, 10.5), (1.86, 10.5), (1.86, 10.75), (1.61, 10.75)])
    assert {"rules:off_grid", "rules:angled_pad_exit", "rules:non_octilinear_angle",
            "rules:sawtooth_burst"} <= ids(project(tmp_path, rules, bad))
    spec["tuned_nets"] = ["SIG"]
    assert "rules:sawtooth_burst" not in ids(project(tmp_path, rules, bad))


def test_reference_span_and_distinct_vias(tmp_path):
    cfg = {"ground_pads": {"U1.2": dict(net="GND", reference_layer="B.Cu", count=2, max_mm=1, tangent_mm=.01)}}
    def via(x, layer):
        return f'(via (at {x} 10) (size 0.6) (drill 0.3) (layers "F.Cu" "{layer}") (net 2))'
    fill = '(zone (net 2) (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 3 9) (xy 7 9) (xy 7 11) (xy 3 11))))'
    assert "rules:ground_vias" in ids(project(tmp_path, cfg, via(4.2, "B.Cu") + via(5.8, "B.Cu")))
    one = fill + via(4.2, "B.Cu")
    assert "rules:ground_vias" in ids(project(tmp_path, cfg, one + one + via(5.8, "In1.Cu")))
    assert "rules:ground_vias" not in ids(project(tmp_path, cfg, one + via(5.8, "B.Cu")))


def test_power_junction_requires_fill(tmp_path):
    spec = dict(min_width_mm=.3, junction_radius_mm=.5)
    cfg = {"power_copper": {"SIG": spec}}
    copper = traces([(1, 10), (2, 10), (3, 10)]) + traces([(2, 10), (2, 11)])
    errors = {"rules:multi_spoke_fanout", "rules:power_width"}
    assert errors <= ids(project(tmp_path, cfg, copper))
    fill = '(zone (net 1) (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 0 9) (xy 4 9) (xy 4 12) (xy 0 12))))'
    assert not errors & ids(project(tmp_path, cfg, copper + fill))
    spec["thermal_relief_mm"] = [[2, 10]]
    assert "rules:multi_spoke_fanout" not in ids(project(tmp_path, cfg, copper))


def test_port_protection(tmp_path):
    rating = dict(capacitance_pf=.3, vrwm_v=8, iec_61000_4_2=True)
    cfg = {"port_protection": {"J1.1": dict(signal_pad="U1.1", return_pad="U1.2", ground_net="GND",
                                             max_mm=2, max_pf=.5, bias_v=5, ratings={"Clamp": rating})}}
    field = '(property "MPN" "Clamp")'
    good = traces([(1, 10), (3, 10)])
    assert not {"rules:port_rating", "rules:port_path", "rules:port_esd_protection"} & ids(project(tmp_path, cfg, good, field))
    rating["vrwm_v"] = 5
    assert {"rules:port_rating", "rules:port_path"} <= ids(project(tmp_path, cfg, "", field))


def test_fence_across_component_breaks(tmp_path):
    corridor = dict(start_mm=[1, 10], end_mm=[5, 10], layer="F.Cu", reference_layer="B.Cu",
                    shunts=["U1.1"], max_stub_mm=.3, ground_net="GND", band_mm=2, max_gap_mm=2)
    rules = {"rf_corridors": {"input": corridor}}
    vias = "".join(f'(via (at 3 {y}) (size .5) (drill .2) (layers "F.Cu" "B.Cu") (net 2))' for y in (9, 11))
    errors = {"rules:fence_gap", "rules:bias_shunt_stub"}
    assert not errors & ids(project(tmp_path, rules, vias))
    corridor["start_mm"] = [1, 9]
    assert errors <= ids(project(tmp_path, rules, vias.replace("B.Cu", "In1.Cu")))


def test_power_parallel_runs_require_both_ties(tmp_path):
    cfg = {"power_copper": {"SIG": dict(min_width_mm=.2, junction_radius_mm=.5, parallel_gap_mm=1)}}
    path = [(1, 10), (5, 10), (5, 11), (1, 11)]
    assert "rules:parallel_redundant_trace" not in ids(project(tmp_path, cfg, traces(path)))
    assert "rules:parallel_redundant_trace" in ids(project(tmp_path, cfg, traces(path + [path[0]])))


def test_paddle_paste_coverage(tmp_path):
    cfg = {"components": {"U1": {"paste_window": dict(pin=2, min_fraction=.4, max_fraction=.6)}}}
    windows = "".join(f'(pad "" smd rect (at {x} 0) (size .25 .45) (layers "F.Paste"))' for x in (.75, 1.25))
    assert "rules:paste_window" in ids(project(tmp_path, cfg))
    assert "rules:paste_window" not in ids(project(tmp_path, cfg, model=windows))


def test_repeated_pad_number_cannot_silently_select_last_land(tmp_path):
    cfg = {"ground_pads": {"U1.2": dict(net="GND", reference_layer="B.Cu", count=1, max_mm=1)}}
    extra = '(pad "2" smd rect (at 2 0) (size 1 .5) (layers "F.Cu") (net 2))'
    assert "rules:ambiguous_pad" in ids(project(tmp_path, cfg, model=extra))


def test_solid_missing_model(tmp_path):
    p = project(tmp_path, {"solid_clearance": {"refs": ["U1", "J1"]}})
    assert "rules:solid_unverified" in ids(p)


def test_native_solid_intersection(tmp_path):
    import shutil

    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    from edaloop import toolchain

    if not shutil.which(toolchain.paths()["kicad_cli"]):
        pytest.skip("needs KiCad")
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(4., 2., 1.).Shape(), STEPControl_AsIs)
    writer.Write(str(tmp_path / "body.step"))
    model = '(model "${KIPRJMOD}/body.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
    p = project(tmp_path, {"solid_clearance": {"refs": ["U1", "J1"]}}, model=model)
    text = p.board.read_text().replace('(property "Reference" "J1")', '(property "Reference" "J1")' + model)
    text = text.replace('(2 "In1.Cu" power)', '').replace('(layer "Edge.Cuts")', '(stroke (width 0.05) (type solid)) (layer "Edge.Cuts")')
    text = text.replace('(net 1)', '(net 1 "SIG")').replace('(net 2)', '(net 2 "GND")')
    p.board.write_text(text)
    results = checks.rules(p).findings
    assert "rules:solid_collision" in {f.id for f in results}, results
    p.board.write_text(text.replace(model, model.replace("xyz 0 0 0", "xyz 0 0 2", 1), 1))
    assert not {"rules:solid_collision", "rules:solid_unverified"} & ids(p)


def test_perpendicular_inductors(tmp_path):
    cfg = {"unshielded_inductors": [{"refs": ["U1", "L2"], "reach_mm": 3, "axis_offset_mm": .25}]}
    part = """(footprint "Lib:L" (layer "F.Cu") (at 7 10)
        (property "Reference" "L2")
        (pad "1" smd rect (at 0 -1) (size 1 .5) (layers "F.Cu") (net 1))
        (pad "2" smd rect (at 0 1) (size 1 .5) (layers "F.Cu") (net 2)))"""
    assert "rules:inductor_t_coupling" in ids(project(tmp_path, cfg, part))
    assert "rules:inductor_t_coupling" not in ids(project(tmp_path, cfg, part.replace("7 10", "12 10")))


def test_branch_in_middle_of_track_and_thermal_exemption(tmp_path):
    from edaloop.layout_contracts import junction_pours
    from edaloop.pcbfile import Board

    spec = {"min_width_mm": .2, "junction_radius_mm": .4,
            "auto_pour": {"margin_mm": .1, "priority": 2, "clearance_mm": .2}}
    cfg = {"power_copper": {"SIG": spec}}
    copper = traces([(1, 10), (3, 10)]) + traces([(2, 10), (2, 11)])
    p = project(tmp_path, cfg, copper)
    assert "rules:multi_spoke_fanout" in ids(p)
    assert len(list(junction_pours(Board(p.board), cfg["power_copper"]))) == 1
    spec["thermal_relief_mm"] = [[2, 10]]
    assert not list(junction_pours(Board(p.board), cfg["power_copper"]))
