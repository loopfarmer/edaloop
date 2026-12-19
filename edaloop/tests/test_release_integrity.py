import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from edaloop import checks, toolchain
from edaloop.ledger import sha_file
from edaloop.project import Project


def project(root, extra=""):
    (root / "edaloop.yaml").write_text("name: test\nboard: b.kicad_pcb\ngate: [project_files]\n" + extra)
    (root / "b.kicad_pcb").write_text("(kicad_pcb (setup))")
    (root / "b.kicad_pro").write_text("{}")
    (root / "fp-lib-table").write_text("")
    p = Project(root)
    assert checks.run_check(p, "project_files").status == "pass"
    return p


def export(cmd, **kwargs):
    path = Path(cmd[cmd.index("-o") + 1])
    if path.is_dir():
        path /= "b.drl" if cmd[3] == "drill" else "b.gbr"
    path.write_text("export")
    return SimpleNamespace(returncode=0)


def test_staged_export_and_archive_validation(tmp_path, monkeypatch):
    p = project(tmp_path, "release_scope: quotation\n")
    monkeypatch.setattr(toolchain, "run", export)
    assert checks.release(p)["released"]
    assert checks.verify_release(p) == {"valid": True, "scope": "quotation", "outputs": 3}
    monkeypatch.setattr(toolchain, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    assert not checks.release(p)["released"]
    assert checks.verify_release(p)["valid"]
    (tmp_path / "b.kicad_dru").write_text("(version 1)")
    assert not checks.verify_release(p)["valid"]
    (tmp_path / "b.kicad_dru").unlink()
    (tmp_path / "release/positions.csv").write_text("tampered")
    assert not checks.verify_release(p)["valid"]
    (tmp_path / "release/positions.csv").write_text("export")
    (tmp_path / "test_release.zip").write_bytes(b"bad")
    assert not checks.verify_release(p)["valid"]


def test_production_requires_current_approvals(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "run", export)
    scope = "release_scope: production\n"
    assert not checks.release(project(tmp_path, scope))["released"]
    roles = ["review", "mechanical", "electrical"]
    p = project(tmp_path, scope + "release_evidence:\n" + "".join(f"  {role}: {role}.json\n" for role in roles))
    for role in roles:
        proof = {"board_sha256": sha_file(p.board), "role": role, "status": "pass", "reviewer": "test"}
        (tmp_path / f"{role}.json").write_text(json.dumps(proof))
    assert checks.release(p)["released"]
    (tmp_path / "review.json").write_text("{}")
    assert not checks.release(p)["released"]
    assert not checks.verify_release(p)["valid"]


@pytest.mark.parametrize("mpn,hide,status", [("ABC", "no", "pass"), ("XYZ", "no", "fail"),
                                             ("ABC", "yes", "fail"), ("TBD", "no", "fail")])
def test_child_sheet_identity(tmp_path, mpn, hide, status):
    p = project(tmp_path, "schematic: b.kicad_sch\nschematic_readability:\n  parts:\n    U1: {mpn: ABC}\n")
    p.schematic.write_text('(kicad_sch (sheet (property "Sheet file" "child.kicad_sch")))')
    child = tmp_path / "child.kicad_sch"
    child.write_text(f'(kicad_sch (symbol (property "Reference" "U1") (property "Value" "AMP") '
                     f'(property "MPN" "{mpn}" (effects (hide {hide})))))')
    ev = checks.run_check(p, "schematic_readability")
    assert ev.status == status
    child.write_text(child.read_text() + "\n")
    assert not checks.current_inputs(p, ev)


def test_rule_pack_changes(tmp_path):
    p = project(tmp_path, f"rules:\n  pack: {tmp_path}\n  profile: manufacture/std.yaml\n")
    pack = tmp_path / "manufacture"
    pack.mkdir()
    (pack / "std.yaml").write_text("{}")
    original = checks._rule_digest(p)
    (pack / "model_3d_rules.yaml").write_text("{}")
    assert original != checks._rule_digest(p)


def test_child_changes_during_export(tmp_path, monkeypatch):
    p = project(tmp_path, "schematic: b.kicad_sch\n")
    p.schematic.write_text('(kicad_sch (sheet (property "Sheetfile" "child.kicad_sch")))')
    child = tmp_path / "child.kicad_sch"
    child.write_text("(kicad_sch)")

    def mutate(cmd, **kwargs):
        child.write_text("(kicad_sch (symbol))")
        return export(cmd, **kwargs)

    monkeypatch.setattr(toolchain, "run", mutate)
    assert checks.release(p)["blockers"][0]["state"] == "stale"
    assert not (tmp_path / "release").exists()


def test_coincident_label(tmp_path):
    p = project(tmp_path, "schematic: b.kicad_sch\n")
    p.schematic.write_text('(kicad_sch (label "VCC" (at 1 2)) (symbol (property "Reference" "R1") '
                           '(property "Value" "2K" (at 1.0 2.0))))')
    assert checks.run_check(p, "schematic_readability").status == "warn"
