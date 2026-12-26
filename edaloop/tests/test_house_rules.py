"""House rules as a constraint: KiCad DRU and project rules, the board validator, the ingester, the kicad_mcp_rules
bridge, the HDI hook and the `house_rules` check. A made-up house ("Examplefab") and a made-up board throughout.
"""
from __future__ import annotations

import json
import shutil
import types

import pytest
import yaml

from edaloop import checks, hdi
from edaloop.houserules import ingest, kicad, kicad_mcp, model, select, validate
from edaloop.pcbfile import Board

# Hand-written, so its values default to confirmed (a person wrote them); built packages default to draft.
PKG = {
    "schema": model.SCHEMA_ID, "id": "examplefab", "name": "Examplefab", "package_version": "1",
    "tier_order": ["standard", "advanced"], "ipc_classes": [2, 3],
    "sources": {"g": {"title": "Examplefab design guide", "document_id": "EX-1", "revision": "A", "kind": "pdf"}},
    "rules": {
        "copper.outer.min_width": {"tiers": {"standard": {"value": 0.15, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Trace"}},
                                             "advanced": {"value": 0.1, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Trace"}}}},
        "copper.inner.min_width": {"value": 0.1, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Inner trace"}},
        "copper.outer.min_space": {"value": 0.15, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Space"}},
        "copper.to_edge": {"value": 0.3, "unit": "mm", "status": "ambiguous", "note": "two figures on the page",
                           "cite": {"source": "g", "page": 3, "label": "Edge"}},
        "drill.mech.min": {"value": 0.25, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Drill"}},
        "drill.mech.aspect_ratio": {"value": "8:1", "cite": {"source": "g", "page": 2, "label": "Aspect"}},
        "drill.to_copper": {"value": 0.2, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Hole to copper"}},
        "drill.hole_to_hole": {"status": "not_published", "note": "not in the guide", "cite": {"source": "g", "section": "whole guide"}},
        "ring.mech.min": {"classes": {"2": {"value": 0.125, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Ring", "column": "Class 2"}},
                                      "3": {"value": 0.15, "unit": "mm", "cite": {"source": "g", "page": 2, "label": "Ring", "column": "Class 3"}}}},
        "drill.laser.min": {"value": 0.1, "unit": "mm", "cite": {"source": "g", "page": 4, "label": "Microvia"}},
        "ring.laser.min": {"value": 0.075, "unit": "mm", "cite": {"source": "g", "page": 4, "label": "Microvia ring"}},
        "drill.laser.aspect_ratio": {"value": "0.8:1", "cite": {"source": "g", "page": 4, "label": "Microvia aspect"}},
        "via.max_stacked_microvias": {"status": "not_published", "cite": {"source": "g", "section": "whole guide"}},
        "via.micro": {"value": True, "cite": {"source": "g", "page": 4, "label": "Microvia"}},
        "board.layer_count": {"low": 2, "high": 8, "cite": {"source": "g", "page": 1, "label": "Layers"}},
        "data.max_net_name_length": {"value": 12, "cite": {"source": "g", "page": 5, "label": "Netlist"}},
        "silk.min_line_width": {"value": 0.15, "unit": "mm", "cite": {"source": "g", "page": 6, "label": "Legend"}},
    },
}

BOARD = """(kicad_pcb (version 20241229) (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (5 "F.SilkS" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "prepreg") (thickness 0.1))
    (layer "In1.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 2" (type "core") (thickness 1.26))
    (layer "In2.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 3" (type "prepreg") (thickness 0.1))
    (layer "B.Cu" (type "copper") (thickness 0.035))))
  (net 0 "")
  (net 1 "A")
  (net 2 "B")
  (net 3 "A_VERY_LONG_NET_NAME")
  (gr_rect (start 0 0) (end 30 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (gr_text "LBL" (at 5 5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.1))))
  (footprint "R" (layer "F.Cu") (at 20 10)
    (property "Reference" "J1" (at 0 0) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 0.6 0.6) (drill 0.4) (layers "*.Cu") (net 2 "B")))
  (segment (start 2 10) (end 10 10) (width 0.12) (layer "F.Cu") (net 1))
  (segment (start 10 10) (end 14 10) (width 0.2) (layer "In1.Cu") (net 3))
  (segment (start 20.45 8) (end 20.45 12) (width 0.1) (layer "In1.Cu") (net 1))
  (segment (start 29.9 2) (end 29.9 6) (width 0.2) (layer "B.Cu") (net 1))
  (via (at 10 10) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))
  (via micro (at 14 10) (size 0.25) (drill 0.1) (layers "F.Cu" "In1.Cu") (net 3))
)
"""


@pytest.fixture
def house(tmp_path, monkeypatch):
    d = tmp_path / "rules"
    d.mkdir()
    (d / "examplefab.yaml").write_text(yaml.safe_dump(PKG))
    monkeypatch.setenv("EDALOOP_HOUSE_RULES_PATH", str(d))
    assert model.check_package(PKG) == []
    return select("examplefab/advanced/class2")


@pytest.fixture
def board(tmp_path):
    b = tmp_path / "b.kicad_pcb"
    b.write_text(BOARD)
    return b


def test_dru_names_every_rule_and_cites_it(house):
    text = kicad.emit_dru(house, board_thickness_mm=2.4)
    assert text.startswith("(version 1)")
    assert '(rule "house:copper.outer.min_width"' in text and "(layer outer)" in text and "0.1000mm" in text
    assert "EX-1 Rev A p.2, 'Trace'" in text
    assert "A.Via_Type == 'Micro'" in text and "A.Via_Type == 'Through'" in text
    # 2.4 mm at 8:1 needs a 0.3 mm drill, above the 0.25 mm floor
    assert "(constraint hole_size (min 0.3000mm))" in text and "aspect ratio 8:1" in text
    assert "drill.hole_to_hole: not published by Examplefab" in text
    assert "status: ambiguous" in text                      # copper.to_edge
    assert text.count("(rule ") >= 10


def test_dru_keeps_the_boards_own_rules(house):
    own = '(version 1)\n(rule "rf_keepout"\n  (constraint clearance (min 0.5mm))\n  (condition "A.NetClass == \'RF\'"))\n'
    text = kicad.emit_dru(house, extra=own)
    assert text.count("(version 1)") == 1 and "rf_keepout" in text.split("# Board rules")[1]


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="kicad-cli is not installed, so KiCad can't read the DRU here")
def test_kicad_reads_the_dru_and_reports_house_rules(house, board):
    res = validate.kicad_drc(board, select("examplefab/standard/class2"))
    assert res["ran"], res
    keys = {e["key"] for e in res["house_violations"]}
    assert "copper.outer.min_width" in keys
    assert all(e["citation"] for e in res["house_violations"])


def test_project_rules_merge(house, tmp_path):
    pro = tmp_path / "b.kicad_pro"
    pro.write_text(json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 9, "keep": 1}}}}))
    set_ = kicad.apply_to_project(pro, house)
    rules = json.loads(pro.read_text())["board"]["design_settings"]["rules"]
    assert rules["keep"] == 1 and rules["min_track_width"] == pytest.approx(0.1) and rules["min_clearance"] == pytest.approx(0.15)
    assert "min_hole_to_hole" not in set_                    # not published: KiCad's own value stays
    assert rules["min_via_diameter"] == pytest.approx(0.5)  # 0.25 + 2 x 0.125
    assert json.loads(pro.read_text())["edaloop"]["house_rules"]["selector"] == "examplefab/advanced/class2"


def test_validate_finds_and_cites(house, board):
    res = validate.validate(board, house)
    got = {v["key"]: v for v in res["violations"]}
    assert set(got) >= {"ring.mech.min", "copper.to_edge", "drill.to_copper", "data.max_net_name_length", "silk.min_line_width",
                        "drill.laser.aspect_ratio"}
    assert got["ring.mech.min"]["measured"] == pytest.approx(0.1) and "Class 2" in got["ring.mech.min"]["citation"]
    assert got["copper.to_edge"]["severity"] == "warning"   # the house's own number is in doubt
    assert got["drill.laser.aspect_ratio"]["measured"] == pytest.approx(1.35)   # (0.1 + 0.035) / 0.1
    assert "copper.outer.min_width" not in got               # 0.12 mm passes advanced (0.1 mm)
    assert any("drill.hole_to_hole" in n for n in res["not_checked"])
    assert any("via.max_stacked_microvias" in n for n in res["not_checked"])
    std = validate.validate(board, select("examplefab/standard/class2"))
    assert "copper.outer.min_width" in {v["key"] for v in std["violations"]}
    c3 = validate.validate(board, select("examplefab/advanced/class3"))
    assert next(v for v in c3["violations"] if v["key"] == "ring.mech.min")["limit"] == pytest.approx(0.15)


def test_hdi_audit_takes_the_house_limits_and_cites_them(house, board):
    _, found = hdi.audit_vias(Board(board), {"house_rules": "examplefab/advanced/class2"})
    msgs = {fid: msg for fid, msg, _ in found}
    assert "hdi:via:micro_aspect" in msgs and "EX-1 Rev A p.4" in msgs["hdi:via:micro_aspect"]
    assert "hdi:house:stacked_unpublished" in msgs
    _, found = hdi.audit_vias(Board(board), {"house_rules": house, "max_microvia_aspect": 5})
    assert "hdi:via:micro_aspect" not in {f[0] for f in found}   # an explicit setting wins


def test_house_rules_check(house, board, tmp_path):
    p = types.SimpleNamespace(root=tmp_path, board=board, section=lambda name: {"house": "examplefab/advanced/class2"} if name == "rules" else {})
    out = checks.house_rules_check(p)
    assert out.metrics["selector"] == "examplefab/advanced/class2" and out.metrics["errors"] >= 3
    assert not any(f.id == "house:not_signed_off" for f in out.findings)   # hand-written: its author's values
    PKG_DRAFT = {**PKG, "id": "draftfab", "default_status": "draft"}
    (tmp_path / "rules" / "draftfab.yaml").write_text(yaml.safe_dump(PKG_DRAFT))
    p2 = types.SimpleNamespace(root=tmp_path, board=board, section=lambda name: {"house": "draftfab/advanced/class2"} if name == "rules" else {})
    out2 = checks.house_rules_check(p2)
    assert out2.metrics["errors"] == 0 and any(f.id == "house:not_signed_off" for f in out2.findings)
    assert any(f.id == "house:ring.mech.min" and "EX-1 Rev A" in f.message for f in out.findings)
    assert out.inputs["house_rules_config"] == checks._house_rules_digest(p)
    off = types.SimpleNamespace(root=tmp_path, board=board, section=lambda name: {})
    assert checks.house_rules_check(off).metrics == {"configured": False}


def test_rules_check_profile_from_the_house(house, tmp_path):
    p = types.SimpleNamespace(section=lambda name: {"house": "examplefab/advanced/class2"} if name == "rules" else {})
    _, prof = checks._rule_profile(p)
    cap = prof["published_capabilities"]
    assert cap["mechanical_drill"]["minimum_in"] == pytest.approx(0.25 / 25.4, abs=1e-5)
    assert cap["annular_ring"]["class_3_min_in"] == pytest.approx(0.15 / 25.4, abs=1e-5)
    # what the router designs to is the minimum plus edaloop's margin, never the minimum itself
    eng, m = prof["engineering_defaults"], kicad_mcp.DEFAULT_MARGIN_MM
    assert eng["min_trace_mm"] == pytest.approx(0.1 + m["trace"]) and eng["min_clearance_mm"] == pytest.approx(0.15 + m["clearance"])
    assert eng["preferred_via"]["drill_mm"] == pytest.approx(0.25 + m["drill"])
    assert eng["preferred_via"]["annular_ring_mm"] == pytest.approx(0.125 + m["ring"])
    assert eng["preferred_via"]["pad_mm"] >= eng["preferred_via"]["drill_mm"] + 2 * eng["preferred_via"]["annular_ring_mm"] - 1e-9
    assert eng["preferred_board_edge_copper_clearance_mm"] == pytest.approx(0.3 + m["edge"])
    assert cap["mechanical_drill"]["preferred_design_mm"] == pytest.approx(0.25 + m["drill"])
    assert cap["hdi"]["microvia_drill_min_mm"] == pytest.approx(0.1)          # limits stay limits
    assert cap["annular_ring"]["class_2_min_in"] == pytest.approx(0.125 / 25.4, abs=1e-5)


def test_margin_is_the_projects_to_set(house):
    at_limit = kicad_mcp.export_profile(house, {"trace": 0, "clearance": 0, "drill": 0, "ring": 0, "edge": 0})
    assert at_limit["engineering_defaults"]["min_trace_mm"] == pytest.approx(0.1)
    assert at_limit["house_rules"]["margin_mm"]["trace"] == 0
    c3 = kicad_mcp.export_profile(select("examplefab/advanced/class3"))
    assert c3["published_capabilities"]["annular_ring"] == {"class_2_min_in": pytest.approx(0.125 / 25.4, abs=1e-5),
                                                            "class_3_min_in": pytest.approx(0.15 / 25.4, abs=1e-5)}
    with pytest.raises(model.RulesError, match="unknown key"):
        kicad_mcp.export_profile(house, {"tracks": 0.1})


def test_rules_check_skips_and_names_what_a_thin_house_leaves_out(tmp_path, monkeypatch):
    from edaloop.project import Project
    d = tmp_path / "rules"
    d.mkdir()
    thin = {**PKG, "id": "thinfab", "name": "Thinfab",
            "rules": {k: v for k, v in PKG["rules"].items() if k in ("mask.min_web", "silk.min_line_width")}}
    (d / "thinfab.yaml").write_text(yaml.safe_dump(thin))
    monkeypatch.setenv("EDALOOP_HOUSE_RULES_PATH", str(d))
    (tmp_path / "b.kicad_pcb").write_text(BOARD.replace('(via micro (at 14 10) (size 0.25) (drill 0.1) (layers "F.Cu" "In1.Cu") (net 3))', ""))
    (tmp_path / "edaloop.yaml").write_text(f"name: t\nboard: b.kicad_pcb\ngate: [rules]\nrules:\n  house: thinfab\n  pack: {tmp_path / 'no-pack'}\n")
    ev = checks.run_check(Project(tmp_path), "rules")
    assert ev.status != "error", ev.summary
    nf = next(f for f in ev.findings if f["id"] == "rules:limit_not_published")
    assert nf["severity"] == "warning" and "minimum mechanical drill" in nf["message"] and "class 2 annular ring" in nf["message"]
    assert not any(f["id"] in ("rules:min_drill", "rules:annular_ring", "rules:min_trace") for f in ev.findings)


def test_profile_import_is_a_cited_draft(tmp_path):
    prof = tmp_path / "fab.yaml"
    prof.write_text(yaml.safe_dump({"manufacturer": {"name": "Fab"}, "published_capabilities": {
        "mechanical_drill": {"minimum_in": 0.008}, "annular_ring": {"class_2_min_in": 0.004, "class_3_min_in": 0.005},
        "outer_one_oz_trace_space_in": [0.005, 0.006]}, "engineering_defaults": {}, "sources": ["https://example.invalid"]}))
    pkg = kicad_mcp.import_profile(prof)
    assert model.check_package(pkg) == []
    r = model.Package(pkg).resolve("standard", 3, context={"copper_oz": 1})
    assert r.mm("ring.mech.min") == pytest.approx(0.127) and r.get("drill.mech.min").status == "needs_review"


DOC = """Examplefab capability guide
                     Standard        Advanced
  Minimum Drill Size     0.3 mm          0.2 mm
  External Line Width    .006"           .004"
  Layer Count            2 to 8          2 to 20
  Minimum Annular Ring   Class 2 .005"   Class 2 .004"
  Hole Aspect Ratio: Mechanical   8:1    <12:1
  Widget Gap             0.4 mm          0.3 mm

                     Standard        Advanced
  Minimum Drill Size     0.3 mm          0.25 mm
"""


def test_ingest_drafts_cites_and_flags(tmp_path):
    doc = tmp_path / "guide.txt"
    doc.write_text(DOC)
    pkg, rep = ingest.ingest(doc, "ex", "Ex")
    assert model.check_package(pkg) == []
    assert pkg["tier_order"] == ["standard", "advanced"]
    r = model.Package(pkg).resolve("advanced", 2)
    assert r.mm("copper.outer.min_width") == pytest.approx(0.1016)
    assert r.get("board.layer_count").value == (2, 20)
    assert r.mm("ring.mech.min") == pytest.approx(0.1016)
    ar = r.get("drill.mech.aspect_ratio")
    assert ar.qualifier == "<" and ar.status == "needs_review"
    dm = r.get("drill.mech.min")
    assert dm.status == "conflict" and dm.mm == pytest.approx(0.25)     # printed twice; the stricter kept
    assert "drill.mech.min" in rep["conflicts"]
    assert [u["label"] for u in rep["unmapped"]] == ["Widget Gap"]
    assert r.get("copper.outer.min_width").cite.label == "External Line Width"


def test_ingest_llm_maps_unmapped_rows_and_marks_them(tmp_path):
    doc = tmp_path / "guide.txt"
    doc.write_text(DOC)

    class Fake:
        class messages:
            @staticmethod
            def create(**kw):
                assert kw["model"] == ingest.LLM_MODEL and kw["output_config"]["format"]["type"] == "json_schema"
                rows = json.loads(kw["messages"][0]["content"].split("Rows:\n", 1)[1])
                body = {"rows": [{"i": r["i"], "key": "copper.outer.min_space" if r["label"] == "Widget Gap" else None} for r in rows]}
                return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=json.dumps(body))])

    pkg, rep = ingest.ingest(doc, "ex", "Ex", llm=True, client=Fake())
    r = model.Package(pkg).resolve("standard", 2)
    sp = r.get("copper.outer.min_space")
    assert sp.mm == pytest.approx(0.4) and sp.status == "needs_review" and ingest.LLM_MODEL in sp.note
    assert rep["unmapped"] == []


def test_diff_against_a_reference(tmp_path):
    doc = tmp_path / "guide.txt"
    doc.write_text(DOC)
    pkg, _ = ingest.ingest(doc, "examplefab", "Ex")
    d = ingest.diff(pkg, PKG)
    assert "copper.to_edge" in d["missing_from_draft"]
    assert any("copper.outer.min_width" in s for s in d["differs"])     # .006" against 0.15 mm


# ------------------------------------------------------------------ review follow-ups (2026-12-12)

def test_an_unbuilt_package_is_a_finding_not_a_crash(tmp_path, monkeypatch, board):
    monkeypatch.setenv("EDALOOP_HOUSE_RULES_PATH", str(tmp_path / "empty"))
    cfg = {"house": "nosuchfab/advanced/class2"}
    p = types.SimpleNamespace(root=tmp_path, board=board, section=lambda name: cfg if name in ("rules", "hdi") else {})
    d1 = checks._house_rules_digest(p)                       # bookkeeping carries on
    assert d1 and checks._house_package_digest("nosuchfab") == checks._house_package_digest("nosuchfab")
    out = checks.house_rules_check(p)
    f = next(f for f in out.findings if f.id == "house:package_unavailable")
    assert f.severity == "error" and "edaloop rules build nosuchfab" in f.message
    with pytest.raises(FileNotFoundError, match="edaloop rules build nosuchfab"):
        checks._rule_profile(p)


def test_hdi_config_is_plain_data(house):
    cfg = house.hdi_config()
    assert json.loads(json.dumps(cfg))["house_selector"] == "examplefab/advanced/class2"


def test_compare_reports_a_missing_tier_and_returns_records(house):
    from edaloop.houserules import recipe as R
    one_tier = {**PKG, "tier_order": ["standard"],
                "rules": {k: ({"tiers": {"standard": v["tiers"]["standard"]}} if "tiers" in v else v) for k, v in PKG["rules"].items()}}
    recs = R.compare_records(one_tier, PKG)
    assert {"tier": "advanced", "kind": "tier_missing"}.items() <= next(r for r in recs if r["kind"] == "tier_missing").items()
    assert not any(r["kind"] == "differs" for r in recs)     # no silent stand-in
    assert "advanced: tier missing from built" in R.compare(one_tier, PKG)
    stand_in = R.compare_records(one_tier, PKG, stand_in_tier=True)
    w = next(r for r in stand_in if r["key"] == "copper.outer.min_width")
    assert w["tier"] == "advanced" and w["built_tier"] == "standard" and w["kind"] == "differs"
    assert "(built tier standard)" in R.describe(w)


def test_board_rules_survive_without_the_marker():
    old = ('(version 1)\n# House rules from an older edaloop, no marker\n'
           '(rule "house:copper.outer.min_width" (constraint track_width (min 0.1mm)))\n'
           '(rule "rf (keepout)" (constraint clearance (min 0.5mm)) (condition "A.NetName == \'RF(1)\'"))\n'
           '(rule "house:drill.mech.min" (constraint hole_size (min 0.25mm)))\n'
           '(rule hand_added (constraint clearance (min 0.2mm)))\n')
    kept = kicad.board_own_rules(old)
    assert "rf (keepout)" in kept and "hand_added" in kept and "RF(1)" in kept and "house:" not in kept


def _cli(argv, capsys):
    from edaloop.houserules import cli
    code = cli.main(argv, as_json=True)
    out = capsys.readouterr().out
    return code, out


def test_cli_dru_write_twice_keeps_the_boards_rules(house, board, capsys):
    from edaloop.houserules import cli
    dru = board.with_suffix(".kicad_dru")
    dru.write_text('(version 1)\n(rule "rf_keepout" (constraint clearance (min 0.5mm)))\n')
    for _ in range(2):
        assert cli.main(["dru", "examplefab/advanced/class2", "--board", str(board), "--write"]) == 0
        text = dru.read_text()
        assert text.count('(rule "rf_keepout"') == 1 and '(rule "house:copper.outer.min_width"' in text
    dru.write_text(text.replace("# Board rules\n", "") + '(rule "added_later" (constraint clearance (min 0.3mm)))\n')
    assert cli.main(["dru", "examplefab/advanced/class2", "--board", str(board), "--write"]) == 0
    text = dru.read_text()
    assert "rf_keepout" in text and "added_later" in text and text.count('(rule "house:copper.outer.min_width"') == 1
    with pytest.raises(SystemExit, match="--write needs --board"):
        cli.main(["dru", "examplefab/advanced/class2", "--write"])


def test_cli_validate_diff_profile_and_selector_errors(house, board, tmp_path, capsys):
    code, out = _cli(["validate", "examplefab/advanced/class2", str(board)], capsys)
    assert code == 1 and json.loads(out)["counts"]["error"] >= 3
    ref = tmp_path / "ref.yaml"
    ref.write_text(yaml.safe_dump(PKG))
    doc = tmp_path / "guide.txt"
    doc.write_text(DOC)
    draft, _ = ingest.ingest(doc, "examplefab", "Ex")
    (tmp_path / "draft.yaml").write_text(yaml.safe_dump(draft))
    code, out = _cli(["diff", str(tmp_path / "draft.yaml"), str(ref)], capsys)
    d = json.loads(out)
    assert code == 0 and d["keys_in_both"] >= 1 and all(r["kind"] == "differs" for r in d["records"])
    code, out = _cli(["profile", "examplefab/advanced/class2"], capsys)
    assert code == 0 and "engineering_defaults" in yaml.safe_load(out)
    with pytest.raises(model.RulesError, match="has tier\\(s\\) standard, advanced"):
        select("examplefab/advanced/standard")


def test_doctor_names_poppler_and_the_llm_extra(monkeypatch):
    from edaloop import toolchain
    monkeypatch.setattr(toolchain, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""))
    names = {p.name: p for p in toolchain.doctor()}
    assert "poppler" in names and "anthropic" in names
    assert names["poppler"].fix.startswith("brew install poppler")


def test_fetch_reads_a_page_in_a_python_that_has_not_imported_urllib_request(tmp_path):
    """`edaloop rules build --fetch` downloads with urllib.request, which _get must import itself: `import urllib.error` doesn't
    bring it, and the main suite only passed because another module had already imported it. A fresh Python, as the
    weekly open-rulesets job runs, reads a page served from this machine."""
    import http.server
    import os
    import subprocess
    import sys
    import threading
    (tmp_path / "page.html").write_text("<html>ok</html>")
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(tmp_path), **k)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/page.html"
        code = f"import sys\nfrom edaloop.houserules import cli\nsys.stdout.write(cli._get('t', {url!r}, tries=1).decode())"
        env = {**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env)
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stderr
    assert done.stdout == "<html>ok</html>"
