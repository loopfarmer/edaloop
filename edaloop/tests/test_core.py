"""Tests for what the gate promises. No external EDA tool is needed."""
import json
import math
import os
import re
import shutil
from pathlib import Path

import pytest

from edaloop import checks, controller, parts_api, power, toolchain
from edaloop.em_diagnose import diagnose
from edaloop.ledger import Evidence, sha_file
from edaloop.pcbfile import Board, compare_copper, parse_sexpr
from edaloop.project import Project, ProjectError
from edaloop.route import ORTHOROUTE_MIN_NETS, classify
from edaloop.scaffold import hook_message, init

PCB = """(kicad_pcb (version 20241229)
 (setup (stackup (layer "F.Cu" (type "copper")) (layer "In1.Cu" (type "copper"))))
 (footprint "x" (pad "1" smd rect (net "RF")) (pad "2" smd rect (net "GND")))
 (segment (start 0 0) (end 10 0) (width 0.36) (locked yes) (layer "F.Cu") (net "RF"))
 (segment (start 10 0) (end 10 5) (width 0.36) (locked yes) (layer "F.Cu") (net "RF"))
 (via (at 3 3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND")))
"""


def make(tmp_path, extra=""):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\ngate: [project_files]\n" + extra)
    return Project(tmp_path)


def test_critic_says_what_is_missing_instead_of_a_traceback(tmp_path, capsys):
    from edaloop import checks
    from edaloop.cli import main
    make(tmp_path)
    assert main(["-C", str(tmp_path), "critic"]) == 2
    assert "names no RF chains (rf.chains)" in capsys.readouterr().err
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\ngate: [project_files]\nrf:\n  chains: chains.yaml\n")
    assert main(["-C", str(tmp_path), "critic"]) == 2
    assert "chains.yaml named in edaloop.yaml isn't there" in capsys.readouterr().err
    (tmp_path / "chains.yaml").write_text("chains:\n  - {net: A, entry: J1.1, exit: U1.1}\n")
    (tmp_path / "b.kicad_pcb").unlink()
    assert main(["-C", str(tmp_path), "critic"]) == 2
    assert "b.kicad_pcb isn't there" in capsys.readouterr().err
    # As a check it's an error, with the same words, never a pass.
    ev = checks.run_check(Project(tmp_path), "placement")
    assert ev.status == "error" and "b.kicad_pcb isn't there" in ev.summary


def test_sexpr_handles_quotes_and_escapes():
    assert parse_sexpr('(a "b \\" c" (d 1))') == ["a", 'b " c', ["d", "1"]]


def test_board_reads_copper(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    b = Board(tmp_path / "b.kicad_pcb")
    assert b.stats()["segments"] == 2 and b.stats()["vias"] == 1 and b.stats()["track_mm"] == 15.0
    assert b.net_names() == {"RF", "GND"}


def test_right_angle_found_and_straight_line_is_not(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    assert len(Board(tmp_path / "b.kicad_pcb").right_angles(["RF"])) == 1
    (tmp_path / "b.kicad_pcb").write_text(PCB.replace("(end 10 5)", "(end 20 0)"))
    assert Board(tmp_path / "b.kicad_pcb").right_angles(["RF"]) == []


def test_compare_copper_separates_moved_from_added(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    before = Board(tmp_path / "b.kicad_pcb").copper_items(["RF"])
    (tmp_path / "b.kicad_pcb").write_text(PCB.replace("(end 10 5)", "(end 10 6)"))
    moved = compare_copper(before, Board(tmp_path / "b.kicad_pcb").copper_items(["RF"]))
    assert moved["lost"] == {"RF": 1}
    jog = '(segment (start 10 5) (end 10.0005 5) (width 0.2) (layer "F.Cu") (net "RF"))\n)'
    (tmp_path / "b.kicad_pcb").write_text(PCB.rstrip()[:-1] + jog)
    added = compare_copper(before, Board(tmp_path / "b.kicad_pcb").copper_items(["RF"]))
    assert added["lost"] == {} and added["added_mm"] == pytest.approx(0.0005)


def test_losing_ground_vias_fails_rf_preserved(tmp_path):
    chains = 'chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n'
    (tmp_path / "c.yaml").write_text(chains)
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    assert checks.run_check(p, "rf_preserved").status == "pass"
    (tmp_path / "b.kicad_pcb").write_text(PCB.replace('(via (at 3 3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND"))', ""))
    ev = checks.run_check(p, "rf_preserved")
    assert ev.status == "fail" and "ground_vias" in ev.findings[0]["id"]


def test_missing_kicad_pro_fails_rather_than_using_default_rules(tmp_path):
    p = make(tmp_path)
    ev = checks.run_check(p, "project_files")
    assert ev.status == "fail" and any("no_kicad_pro" in f["id"] for f in ev.findings)


def test_saving_the_board_makes_evidence_stale(tmp_path):
    p = make(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    (tmp_path / "fp-lib-table").write_text("")
    assert checks.run_check(p, "project_files").status == "pass"
    assert controller.status(p)["ready_to_release"]
    with open(tmp_path / "b.kicad_pcb", "a") as f:
        f.write("\n")
    assert controller.status(p)["gate"][0]["state"] == "stale"
    assert controller.next_action(p)["action"] == "run_check"


def test_release_refused_while_gate_is_open(tmp_path):
    p = make(tmp_path)
    result = checks.release(p)
    assert not result["released"] and result["blockers"][0]["state"] == "missing"
    assert not (tmp_path / "release").exists()


def test_waiver_needs_name_and_reason(tmp_path):
    p = make(tmp_path, "waivers:\n  - {match: 'project_files:*', reason: because}\n")
    with pytest.raises(ProjectError):
        p.waivers()


def test_waived_finding_passes_but_stays_on_record(tmp_path):
    p = make(tmp_path, "waivers:\n  - {match: 'project_files:*', any_reading: true, by: Pat, reason: reviewed}\n")
    ev = checks.run_check(p, "project_files")
    assert ev.status == "pass"
    assert ev.findings and all(f["waived_by"] == "Pat" for f in ev.findings)


def test_tool_crash_is_an_error_never_a_pass(tmp_path):
    p = make(tmp_path)
    ev = checks.run_check(p, "capture")          # no capture.kind, so it raises
    assert ev.status == "error" and "RuntimeError" in ev.summary
    assert not controller.status(p)["ready_to_release"] or "capture" not in p.gate()


def test_a_missing_rule_pack_says_so_and_is_an_error(tmp_path):
    p = make(tmp_path, f"rules: {{pack: {tmp_path / 'no-pack'}}}\n")
    ev = checks.run_check(p, "rules")
    assert ev.status == "error" and "ToolMissing" in ev.summary and "Install the rule pack" in ev.summary


def test_drc_evidence_goes_stale_when_custom_rules_appear_or_change(tmp_path, monkeypatch):
    import json
    import subprocess

    p = make(tmp_path)

    def fake_drc(cmd, **kw):
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_text(json.dumps({"violations": [], "unconnected_items": [], "schematic_parity": []}))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(checks.toolchain, "run", fake_drc)
    ev = checks.run_check(p, "drc")
    # kicad-cli reads b.kicad_dru beside the board, so adding one changes what DRC would say.
    assert ev.status == "pass" and ev.inputs.get("b.kicad_dru") == checks.ABSENT and checks.current_inputs(p, ev)
    (tmp_path / "b.kicad_dru").write_text("(version 1)\n")
    assert not checks.current_inputs(p, ev)
    ev = checks.run_check(p, "drc")
    (tmp_path / "b.kicad_dru").write_text('(version 1)\n(rule "x" (constraint clearance (min 0.1mm)))\n')
    assert not checks.current_inputs(p, ev)


def test_drc_says_when_an_open_outline_left_the_pours_unfilled(tmp_path, monkeypatch):
    import subprocess

    p = make(tmp_path)
    outline = {"type": "invalid_outline", "severity": "error", "description": "Board has malformed outline (not a closed shape)", "items": []}
    gap = {"description": "Missing connection between items", "items": [{"description": "Pad 7 [GND] of U1 on F.Cu"}, {"description": "Zone [GND] on F.Cu"}]}

    def fake_drc(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"violations": [outline], "unconnected_items": [gap], "schematic_parity": []}))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(checks.toolchain, "run", fake_drc)
    ev = checks.run_check(p, "drc")
    assert ev.status == "fail" and ev.metrics["refill_blocked"] and ev.findings[0]["id"] == "drc:refill_blocked"
    # The opens are still on record: the note explains them, it doesn't hide them.
    assert ev.metrics["unconnected"] == 1 and any(f["id"] == "drc:unconnected" for f in ev.findings)
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\ngate: [project_files]\ndrc: {refill_zones: false}\n")
    assert not checks.run_check(Project(tmp_path), "drc").metrics["refill_blocked"]


def test_em_refuses_draft_and_single_solver(tmp_path):
    p = make(tmp_path, "em: {solvers: [{solver: palace, quality: Draft}, {solver: openems}]}\n")
    assert "refused" in checks.run_check(p, "em_crosscheck").summary
    q = make(tmp_path, "em: {solvers: [{solver: openems}, {solver: openems, cells_per_wavelength: 60}]}\n")
    assert "two different" in checks.run_check(q, "em_crosscheck").summary


def test_em_crosscheck_refuses_a_missing_solver_before_solving(tmp_path, monkeypatch):
    import subprocess
    p = make(tmp_path, "em: {solvers: [{solver: emerge, quality: Accurate}, {solver: palace, quality: Standard}]}\n")
    calls = []
    exe = tmp_path / "circuitrf"
    exe.write_text("")

    def fake_run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "EMerge: installed, validated\nPalace: not installed\n", "")
    real = {**toolchain.paths(), "circuitrf": str(exe)}
    monkeypatch.setattr(checks.toolchain, "paths", lambda: real)
    monkeypatch.setattr(checks.toolchain, "run", fake_run)
    ev = checks.run_check(p, "em_crosscheck")
    assert ev.status == "error" and "palace" in ev.summary and "circuitrf solver install palace" in ev.summary
    # Only the solver list was asked for: nothing was solved.
    assert calls == [[str(exe), "solver", "list"]]


def test_a_solver_circuitrf_finds_on_path_counts_as_installed():
    # circuitRF writes "found" for a solver on PATH, such as a Palace built outside it. em_crosscheck read only "installed", and
    # refused a validated Palace as missing.
    listing = ("Palace: found\n  0.18.1, validated. Found at /usr/local/bin/palace (on PATH).\n"
               "Gmsh: not found\n  Not found: nothing named gmsh installed\n"
               "openEMS: installed by circuitRF\nEMerge: not installed\n")
    assert toolchain.solver_listed(listing, "Palace") and toolchain.solver_listed(listing, "openEMS")
    assert not toolchain.solver_listed(listing, "Gmsh") and not toolchain.solver_listed(listing, "EMerge")
    assert not toolchain.solver_listed(listing, "Elmer")



def test_palace_without_gmsh_is_refused_before_solving(tmp_path, monkeypatch):
    import subprocess
    exe = tmp_path / "circuitrf"
    exe.write_text("")
    real = {**toolchain.paths(), "circuitrf": str(exe)}
    monkeypatch.setattr(toolchain, "paths", lambda: real)
    listing = "Palace: found\nGmsh: not found\nEMerge: installed by circuitRF\n"
    monkeypatch.setattr(toolchain, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, listing, ""))
    assert toolchain.em_solvers_missing(["emerge", "palace"]) == ["gmsh"]
    assert toolchain.em_solvers_missing(["emerge"]) == []


def test_friis_matches_hand_calculation():
    stages = [{"loss_db": [[1, 1.0]]},
              {"gain_db": [[1, 20.0]], "nf_db": [[1, 1.0]], "oip3_dbm": [[1, 30.0]]},
              {"loss_db": [[1, 3.0]]}]
    r = checks.friis(stages, 1000)
    assert r["gain_db"] == pytest.approx(16.0, abs=0.01)
    assert r["nf_db"] == pytest.approx(2.03, abs=0.02)
    assert r["oip3_dbm"] == pytest.approx(27.0, abs=0.05)


def test_short_dip_rl_falls_with_length_and_vanishes_at_zero_mismatch():
    assert checks.section_rl_db(28.9, 512.5, 1.25e9, 3.25, 50) > checks.section_rl_db(28.9, 5000, 1.25e9, 3.25, 50)
    assert checks.section_rl_db(50.0, 512.5, 1.25e9, 3.25, 50) > 100


def test_requirement_on_stale_evidence_fails(tmp_path):
    p = make(tmp_path, "requirements:\n  - {id: R1, metric: project_files.x, max: 1}\n")
    p.ledger.append(Evidence("project_files", "pass", "", {"b.kicad_pcb": "0" * 64}, {"x": 0}))
    ev = checks.run_check(p, "requirements")
    assert ev.status == "fail" and ev.metrics["rows"][0]["state"] == "stale"
    p.ledger.append(Evidence("project_files", "pass", "", {"b.kicad_pcb": sha_file(tmp_path / "b.kicad_pcb"), **checks.check_identity("project_files")}, {"x": 0}))
    ev = checks.run_check(p, "requirements")
    assert ev.status == "pass" and ev.metrics["rows"][0]["state"] == "met"


def test_orthoroute_excluded_from_ordinary_boards(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    v = classify(Board(tmp_path / "b.kicad_pcb"))
    assert v["allowed"] == ["freerouting"] and "excluded" in v["reasons"]["orthoroute"] and ORTHOROUTE_MIN_NETS > 2


def _r(zc, eps, il=0.1, solver="x"):
    return {"zc_ohm": zc, "eps_eff": eps, "il_db": il, "solver": solver}


def test_three_solvers_name_the_coarse_palace_run_from_the_recorded_numbers():
    d = diagnose({"openems": _r(49.0, 3.25, solver="openems"), "emerge": _r(49.3, 3.28, solver="emerge"),
                  "palace_draft": _r(36.2, 3.71, solver="palace")}, 50, 10, 2)
    assert d["verdict"] == "outlier" and d["outliers"] == ["palace_draft"]
    assert d["actions"][0]["cause"] == "under-resolved mesh around the trace"
    assert d["zc_trusted_ohm"] == pytest.approx(49.15)


def test_two_disagreeing_solvers_cannot_name_a_culprit():
    d = diagnose({"a": _r(49.0, 3.25), "b": _r(36.2, 3.71)}, 50, 10, 2)
    assert d["verdict"] == "no_majority" and d["outliers"]


def test_thin_sheet_signature():
    d = diagnose({"a": _r(49.0, 3.25), "b": _r(49.2, 3.26), "planar": _r(53.7, 3.24)}, 50, 10, 2)
    assert d["outliers"] == ["planar"] and "conductor model" in d["actions"][0]["cause"]


def test_agreement_away_from_target_blames_the_design():
    d = diagnose({"a": _r(62.0, 3.2), "b": _r(62.3, 3.2)}, 50, 10, 2)
    assert d["verdict"] == "design_off_target"


def test_loss_difference_is_a_note_not_a_disagreement():
    d = diagnose({"a": _r(49.0, 3.25, il=0.08), "b": _r(49.1, 3.26, il=0.23)}, 50, 10, 2)
    assert d["verdict"] == "agree" and "insertion loss" in d["loss_note"]


def test_init_never_overwrites_and_hook_reports_staleness(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    (tmp_path / "CLAUDE.md").write_text("mine")
    result = init(tmp_path)
    assert "CLAUDE.md" in result["left_alone"] and (tmp_path / "CLAUDE.md").read_text() == "mine"
    assert "edaloop.yaml" in result["wrote"]
    p = Project(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    checks.run_check(p, "project_files")
    assert hook_message(tmp_path, {"tool_name": "mcp__kicad__add_track", "tool_input": {}}) is None
    with open(tmp_path / "b.kicad_pcb", "a") as f:
        f.write("\n")
    msg = hook_message(tmp_path, {"tool_name": "mcp__kicad__add_track", "tool_input": {}})
    assert "project_files" in msg["hookSpecificOutput"]["additionalContext"]
    assert hook_message(tmp_path, {"tool_name": "Read", "tool_input": {"file_path": "x.txt"}}) is None


def test_mcp_server_module_imports_and_registers_its_tools():
    import asyncio

    from edaloop import mcp_server
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"next_action", "gate_status", "run_check", "route_board", "adopt_route", "release"} <= names
    assert not any("waive" in n or "requirement" in n for n in names)


# ---------------------------------------------------------------- the MCP interface, called the way an agent calls it

MCP_TOOLS = {"next_action", "gate_status", "run_check", "list_checks", "route_board", "adopt_route", "make_board",
             "describe_design", "make_mechanical", "review_pack", "release", "doctor"}


def _mcp(name, args=None):
    """Call a tool through the MCP server, and return what the agent would read. A refusal raises ToolError."""
    import asyncio

    from edaloop import mcp_server
    result = asyncio.run(mcp_server.mcp.call_tool(name, args or {}))
    assert not result.is_error, result
    return json.loads(result.content[0].text)


@pytest.fixture(autouse=True)
def _mcp_root(tmp_path, monkeypatch):
    """The MCP server acts only inside its project, which edaloop init passes as EDALOOP_PROJECT. Here that's the test's folder."""
    monkeypatch.setenv("EDALOOP_PROJECT", str(tmp_path))


def test_mcp_refuses_a_project_outside_its_own(tmp_path, monkeypatch):
    inside, outside = tmp_path / "proj", tmp_path / "elsewhere"
    for d in (inside, outside, inside / "built"):
        d.mkdir()
        make(d)
    monkeypatch.setenv("EDALOOP_PROJECT", str(inside))
    assert _mcp("gate_status", {"project_dir": str(inside / "built")})["gate"]       # a board built inside it is fine
    assert _mcp("gate_status", {})["gate"]                                           # and so is the project itself
    (inside / "link").symlink_to(outside)
    for bad in (str(outside), str(inside / ".." / "elsewhere"), str(inside / "link"), "../elsewhere"):
        for tool in ("gate_status", "release", "review_pack"):
            assert "outside" in _mcp_refused(tool, {"project_dir": bad})
    assert not (outside / "release").exists() and not (outside / "review").exists()


def _mcp_refused(name, args):
    """Call a tool that must refuse: a deliberate ToolError, not a crash, with the message returned."""
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    from edaloop import mcp_server
    with pytest.raises(ToolError) as e:
        asyncio.run(mcp_server.mcp.call_tool(name, args))
    assert not isinstance(e.value, UnexpectedToolError), e.value.__cause__
    return str(e.value)


def _gate(tmp_path):
    return {r["check"]: r["state"] for r in _mcp("gate_status", {"project_dir": str(tmp_path)})["gate"]}


def test_mcp_tool_list_is_exactly_the_reviewed_set_and_none_edits_requirements_or_waivers():
    import asyncio

    from edaloop import mcp_server
    tools = asyncio.run(mcp_server.mcp.list_tools())
    # A new tool must be added here on purpose, after checking it can't touch requirements or waivers.
    assert {t.name for t in tools} == MCP_TOOLS
    for t in tools:
        params = " ".join(t.input_schema.get("properties", {})).lower()
        assert "waive" not in params and "requirement" not in params and "gate" not in params, t.name


def test_mcp_gate_loop_end_to_end_goes_stale_when_the_board_changes(tmp_path):
    make(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    d = str(tmp_path)
    assert _gate(tmp_path) == {"project_files": "missing"}
    step = _mcp("next_action", {"project_dir": d})
    assert step["action"] == "run_check" and step["check"] == "project_files"
    ev = _mcp("run_check", {"check": "project_files", "project_dir": d})
    assert ev["check"] == "project_files" and ev["status"] in ("pass", "warn", "fail", "error")
    assert _gate(tmp_path) == {"project_files": ev["status"]}
    if ev["status"] in ("pass", "warn"):
        assert _mcp("next_action", {"project_dir": d})["action"] == "release"
    with open(tmp_path / "b.kicad_pcb", "a") as f:
        f.write("\n")
    assert _gate(tmp_path) == {"project_files": "stale"}
    step = _mcp("next_action", {"project_dir": d})
    assert step["action"] == "run_check" and step["check"] == "project_files"


def test_mcp_run_check_refuses_an_unknown_name_and_records_nothing(tmp_path):
    make(tmp_path)
    ledger = tmp_path / ".edaloop" / "ledger.jsonl"
    before = ledger.read_bytes() if ledger.exists() else None
    msg = _mcp_refused("run_check", {"check": "drc_typo", "project_dir": str(tmp_path)})
    assert "drc_typo" in msg and "project_files" in msg and "drc" in msg      # lists what there is
    assert (ledger.read_bytes() if ledger.exists() else None) == before
    assert _gate(tmp_path) == {"project_files": "missing"}
    with pytest.raises(checks.UnknownCheck, match="Available checks"):
        checks.run_check(Project(tmp_path), "drc_typo")


def test_cli_run_refuses_an_unknown_check_with_the_list_and_a_nonzero_exit(tmp_path, capsys):
    from edaloop.cli import main
    make(tmp_path)
    assert main(["-C", str(tmp_path), "run", "drc_typo"]) == 2
    err = capsys.readouterr().err
    assert "drc_typo" in err and "project_files" in err
    assert not (tmp_path / ".edaloop" / "ledger.jsonl").exists() or "drc_typo" not in (tmp_path / ".edaloop" / "ledger.jsonl").read_text()


def test_cli_stage_refuses_a_misspelt_check_before_running_any(tmp_path, capsys):
    from edaloop.cli import main
    make(tmp_path, "stages: {s: [project_files, drc_typo]}\n")
    assert main(["-C", str(tmp_path), "stage", "s"]) == 2
    assert "drc_typo" in capsys.readouterr().err
    assert not (tmp_path / ".edaloop" / "ledger.jsonl").exists()


def test_mcp_release_is_refused_while_the_gate_is_open(tmp_path):
    make(tmp_path)
    result = _mcp("release", {"project_dir": str(tmp_path)})
    assert result["released"] is False and result["blockers"][0]["check"] == "project_files"
    assert not (tmp_path / "release").exists() and not list(tmp_path.glob("*_release.zip"))


def test_mcp_release_with_no_exporter_is_an_error_and_leaves_no_release_folder(tmp_path, monkeypatch):
    make(tmp_path)
    p = Project(tmp_path)
    monkeypatch.setattr(checks, "gate_state", lambda p: [{"check": "project_files", "state": "pass"}])

    def missing(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", str(cmd[0]))
    monkeypatch.setattr(toolchain, "run", missing)
    result = _mcp("release", {"project_dir": str(p.root)})
    assert result["released"] is False and result["blockers"][0]["state"] == "error"
    assert not (tmp_path / "release").exists() and not list(tmp_path.glob("*_release.zip"))


@pytest.fixture
def confined(tmp_path, monkeypatch):
    """A project the MCP server was started for, and a folder beside it that the server mustn't write into."""
    proj, outside = tmp_path / "proj", tmp_path / "outside"
    proj.mkdir()
    outside.mkdir()
    make(proj)
    (proj / "sub").mkdir()
    (proj / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("EDALOOP_PROJECT", str(proj))
    monkeypatch.chdir(tmp_path)
    return proj, outside


def _tree(path):
    return sorted((str(f.relative_to(path)), f.read_bytes() if f.is_file() else None) for f in path.rglob("*"))


@pytest.mark.parametrize("where", ["outside", "dotdot", "symlink", "absolute_symlink", "edaloop_yaml", "ledger"])
def test_mcp_make_board_writes_only_inside_the_project(confined, where):
    from edaloop import testbench
    proj, outside = confined
    target = {"outside": str(outside / "new"), "dotdot": "sub/../../outside/new", "symlink": "link/new",
              "absolute_symlink": str(proj / "link" / "new"), "edaloop_yaml": "edaloop.yaml",
              "ledger": ".edaloop/new"}[where]
    before_proj, before_out = _tree(proj), _tree(outside)
    msg = _mcp_refused("make_board", {"description_file": str(testbench.BENCHES / "gain_block_demo.yaml"), "output_dir": target})
    assert "refused" in msg
    assert _tree(proj) == before_proj and _tree(outside) == before_out


def test_mcp_make_board_refuses_the_project_folder_and_a_full_folder(confined):
    from edaloop import testbench
    proj, _ = confined
    bench = str(testbench.BENCHES / "gain_block_demo.yaml")
    assert "project folder itself" in _mcp_refused("make_board", {"description_file": bench, "output_dir": "."})
    assert "project folder itself" in _mcp_refused("make_board", {"description_file": bench, "output_dir": str(proj / "sub" / "..")})
    assert "existing file" in _mcp_refused("make_board", {"description_file": bench, "output_dir": "b.kicad_pcb"})
    (proj / "sub" / "routed.kicad_pcb").write_text("x")
    assert "isn't empty" in _mcp_refused("make_board", {"description_file": bench, "output_dir": "sub"})
    assert (proj / "sub" / "routed.kicad_pcb").read_text() == "x"


@pytest.mark.parametrize("where", ["outside", "dotdot", "symlink", "absolute_symlink", "edaloop_yaml",
                                   "edaloop_yaml_dotdot", "link_to_edaloop_yaml", "ledger", "existing", "not_yaml"])
def test_mcp_describe_design_writes_only_a_new_description_inside_the_project(confined, where):
    proj, outside = confined
    (proj / "desc.yaml").symlink_to(proj / "edaloop.yaml")
    (proj / "mine.yaml").write_text("filled in by a person\n")
    target = {"outside": str(outside / "d.yaml"), "dotdot": "../outside/d.yaml", "symlink": "link/d.yaml",
              "absolute_symlink": str(proj / "link" / "d.yaml"), "edaloop_yaml": "edaloop.yaml",
              "edaloop_yaml_dotdot": "sub/../edaloop.yaml", "link_to_edaloop_yaml": "desc.yaml",
              "ledger": ".edaloop/d.yaml", "existing": "mine.yaml", "not_yaml": "b.kicad_pro"}[where]
    before_proj, before_out = _tree(proj), _tree(outside)
    msg = _mcp_refused("describe_design", {"source_file": str(proj / "b.kicad_pcb"), "output_file": target, "band_mhz": [900, 1500]})
    assert "refused" in msg
    assert _tree(proj) == before_proj and _tree(outside) == before_out


def _describable_board(path):
    def fp(ref, value, pads):
        body = "".join(f'(pad "{n}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net {i}))' for n, i in pads)
        return f'(footprint "Lib:{ref}" (at 0 0) (property "Reference" "{ref}") (property "Value" "{value}") {body})'
    path.write_text('(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "B") (net 3 "GND") '
                    + fp("J1", "in", [("1", 1), ("2", 3)]) + fp("U1", "LNA", [("1", 1), ("2", 2), ("3", 3)])
                    + fp("J2", "out", [("1", 2), ("2", 3)]) + ')')


def test_mcp_describe_design_writes_a_new_file_inside_the_project(confined):
    proj, _ = confined
    _describable_board(proj / "src.kicad_pcb")
    result = _mcp("describe_design", {"source_file": str(proj / "src.kicad_pcb"),
                                      "output_file": "sub/desc.yaml", "band_mhz": [900, 1500]})
    assert Path(result["written"]) == (proj / "sub" / "desc.yaml").resolve() and (proj / "sub" / "desc.yaml").exists()


def test_describe_never_writes_edaloop_yaml_from_the_cli_either(tmp_path):
    from edaloop.cli import main
    make(tmp_path)
    _describable_board(tmp_path / "src.kicad_pcb")
    before = (tmp_path / "edaloop.yaml").read_bytes()
    assert main(["describe", str(tmp_path / "src.kicad_pcb"), "-o", str(tmp_path / "edaloop.yaml"), "--band-mhz", "900", "1500"]) == 1
    assert (tmp_path / "edaloop.yaml").read_bytes() == before


def test_no_safe_mcp_tool_changes_edaloop_yaml(confined):
    from edaloop import testbench
    proj, _ = confined
    (proj / "b.kicad_pro").write_text("{}")
    _describable_board(proj / "src.kicad_pcb")
    before = (proj / "edaloop.yaml").read_bytes()
    d = str(proj)
    _mcp("list_checks")
    _mcp("next_action", {"project_dir": d})
    _mcp("gate_status", {"project_dir": d})
    _mcp("run_check", {"check": "project_files", "project_dir": d})
    _mcp("run_check", {"check": "requirements", "project_dir": d})
    _mcp("release", {"project_dir": d})
    _mcp_refused("run_check", {"check": "waivers", "project_dir": d})
    _mcp_refused("describe_design", {"source_file": str(proj / "src.kicad_pcb"), "output_file": "edaloop.yaml", "band_mhz": [900, 1500]})
    _mcp_refused("make_board", {"description_file": str(testbench.BENCHES / "gain_block_demo.yaml"), "output_dir": "edaloop.yaml"})
    _mcp("describe_design", {"source_file": str(proj / "src.kicad_pcb"), "output_file": "new.yaml", "band_mhz": [900, 1500]})
    assert (proj / "edaloop.yaml").read_bytes() == before


def _footprint_board(path, name):
    """The describable board with every part on footprint `name`: `Lib:Ref` style, or bare like an EAGLE import."""
    _describable_board(path)
    import re as _re
    path.write_text(_re.sub(r'\(footprint "Lib:(\w+)"', lambda m: f'(footprint "{name or m.group(1)}"', path.read_text()))


def test_describe_copies_a_boards_footprints_when_they_dont_resolve(tmp_path):
    import re

    import yaml

    from edaloop import boardgen, testbench
    from edaloop.cli import main
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    boardgen.build(testbench.BENCHES / "gain_block_demo.yaml", tmp_path / "a", [])
    # Bare footprint names, as an EAGLE import gives.
    src = tmp_path / "src.kicad_pcb"
    src.write_text(re.sub(r'\(footprint "[^":]+:([^"]+)"', r'(footprint "\1"', (tmp_path / "a" / "gain_block_demo.kicad_pcb").read_text()))
    assert main(["describe", str(src), "-o", str(tmp_path / "d.yaml"), "--band-mhz", "900", "1500"]) == 0
    text = (tmp_path / "d.yaml").read_text()
    d = yaml.safe_load(text)
    names = set(d["layout"]["footprints"].values())
    assert names and all(n.startswith("imported:") for n in names)
    lib = tmp_path / "d_footprints" / "imported.pretty"
    assert {x.stem for x in lib.iterdir()} == {n.split(":")[1] for n in names}
    assert "Build with: edaloop build d.yaml -o board --footprints d_footprints" in text
    assert boardgen.unresolved_footprints(d, [tmp_path / "d_footprints"]) == []


def test_describe_without_kicad_says_the_footprints_still_need_copying(tmp_path, monkeypatch):
    from edaloop import describe as described
    _footprint_board(tmp_path / "src.kicad_pcb", None)
    paths = dict(toolchain.paths(), kicad_python=str(tmp_path / "no-kicad" / "python3"))
    monkeypatch.setattr(toolchain, "paths", lambda: paths)
    r = described.describe_schematic(tmp_path / "src.kicad_pcb", "x", [900, 1500], tmp_path / "d.yaml", tmp_path / "w")
    assert r["board_footprints"]["copied"] is False and "3 parts name footprints the placer can't load" in r["board_footprints"]["problem"]
    assert not (tmp_path / "d_footprints").exists()
    assert "imported:" not in (tmp_path / "d.yaml").read_text()


def test_mcp_describe_design_never_writes_into_a_footprints_folder_already_there(confined):
    proj, _ = confined
    _describable_board(proj / "src.kicad_pcb")              # Lib:J1 and the rest don't load
    (proj / "new_footprints").mkdir()
    (proj / "new_footprints" / "mine.txt").write_text("a person's file")
    before = _tree(proj / "new_footprints")
    result = _mcp("describe_design", {"source_file": str(proj / "src.kicad_pcb"), "output_file": "new.yaml", "band_mhz": [900, 1500]})
    assert result["board_footprints"]["copied"] is False and "new_footprints is already there" in result["board_footprints"]["problem"]
    assert _tree(proj / "new_footprints") == before


def test_describe_leaves_footprints_that_resolve_alone(tmp_path):
    import yaml

    from edaloop import boardgen
    from edaloop import describe as described
    lib = next(boardgen.BUNDLED_FOOTPRINTS.glob("*.pretty"))
    name = f"{lib.stem}:{next(lib.glob('*.kicad_mod')).stem}"
    _footprint_board(tmp_path / "src.kicad_pcb", name)
    r = described.describe_schematic(tmp_path / "src.kicad_pcb", "x", [900, 1500], tmp_path / "d.yaml", tmp_path / "w")
    assert "board_footprints" not in r and not (tmp_path / "d_footprints").exists()
    assert set(yaml.safe_load((tmp_path / "d.yaml").read_text())["layout"]["footprints"].values()) == {name}


def test_describe_takes_the_spacing_between_rf_parts_from_the_board(tmp_path):
    """gain_block_demo built with its RF parts 0.2 mm apart, courtyard to courtyard, describes with gap_mm 0.2, and says where it came
    from. Built at the 0.5 mm default, it describes with the default and no note: the board never makes the spacing looser."""
    import yaml

    from edaloop import boardgen, testbench
    from edaloop import describe as described
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    found = {}
    for gap in (0.2, 0.5):
        bench["layout"]["gap_mm"] = gap
        (tmp_path / f"g{gap}.yaml").write_text(yaml.safe_dump(bench, sort_keys=False))
        boardgen.build(tmp_path / f"g{gap}.yaml", tmp_path / f"b{gap}", [])
        d = described.describe(tmp_path / f"b{gap}" / "gain_block_demo.kicad_pcb", "x", [900, 1500])
        found[gap] = (d["layout"]["gap_mm"], [a for a in d["assumed"] if a.startswith("layout: gap_mm")])
    assert found[0.2][0] == 0.2 and found[0.2][1] and "courtyard to courtyard" in found[0.2][1][0]
    assert found[0.5] == (0.5, [])


def test_ipc2221_matches_published_shape_and_round_trips():
    rise = power.ipc2221_rise_c(1.0, 0.3, 35, True)
    assert 10 < rise < 40                 # 1 A on 12 mil 1 oz outer is known to be warm
    assert power.ipc2221_rise_c(1.0, 0.3, 35, False) > rise     # inner layers run hotter
    width = power.ipc2221_min_width_mm(1.0, rise, 35, True)
    assert width == pytest.approx(0.3, rel=1e-6)


def test_power_solver_on_a_hand_calculated_rail(tmp_path):
    from edaloop.pcbfile import Track
    t = [Track("segment", "V", "F.Cu", (0, 0), (10, 0), 0.25, 0, False)]
    pads = {"S.1": (0, 0, 0.1, 0.1), "L.1": (10, 0, 0.1, 0.1)}
    r = power.solve_rail("V", t, pads, "S.1", {"L.1": 2.0}, thickness_um={"F.Cu": 35.0}, board_height_mm=1.6)
    expected_mv = 2.0 * (1.72e-5 * 10 / (0.25 * 0.035)) * 1000
    assert r.worst_drop_mv == pytest.approx(expected_mv, rel=1e-3)
    assert r.worst_rise_c == pytest.approx(power.ipc2221_rise_c(2.0, 0.25, 35, True), rel=1e-2)
    assert r.worst_segment["current_a"] == pytest.approx(2.0, rel=1e-3)


def test_power_solver_splits_tee_and_reports_unreached_load():
    from edaloop.pcbfile import Track
    t = [Track("segment", "V", "F.Cu", (0, 0), (10, 0), 0.5, 0, False),
         Track("segment", "V", "F.Cu", (5, 0), (5, 5), 0.5, 0, False)]
    pads = {"S.1": (0, 0, 0.1, 0.1), "A.1": (5, 5, 0.1, 0.1), "B.1": (10, 0, 0.1, 0.1), "X.1": (50, 50, 0.1, 0.1)}
    r = power.solve_rail("V", t, pads, "S.1", {"A.1": 1.0, "B.1": 1.0}, thickness_um={}, board_height_mm=1.6)
    assert r.connected and r.drops_mv["A.1"] > 0 and r.drops_mv["B.1"] > 0
    r2 = power.solve_rail("V", t, pads, "S.1", {"X.1": 1.0}, thickness_um={}, board_height_mm=1.6)
    assert r2.unreached == ["X.1"]


def test_spice_value_parsing_and_missing_model_fails():
    from edaloop import spice as sp
    assert sp.parse_value("100nF blk") == "100n" and sp.parse_value("1k0") == "1.0k" and sp.parse_value("4R7") == "4.7"
    assert sp.parse_value("LNA choke") is None and sp.parse_value("10uH") == "10u" and sp.parse_value("1M") == "1Meg"
    part = sp.Part("U9", "MYSTERY", "MYSTERY", {"1": "A"})
    assert sp.resolve(part, {}, {})["kind"] == "missing"
    with pytest.raises(sp.BenchError):
        sp.resolve(part, {"U9": {"kind": "open"}}, {})


@pytest.mark.skipif(shutil.which("ngspice") is None, reason="ngspice not installed")
def test_ngspice_rc_lowpass_matches_closed_form(tmp_path):
    from edaloop import spice as sp
    deck = "* rc\nV1 in 0 AC 1\nR1 in out 1k\nC1 out 0 1n\n.save all\n.ac dec 200 1k 10Meg\n.meas ac f3db when vdb(out)=-3.0103\n.end\n"
    run = sp.run_deck(deck, tmp_path, "rc")
    assert run["values"]["f3db"] == pytest.approx(1 / (2 * 3.141592653589793 * 1e3 * 1e-9), rel=0.005)


def test_parts_api_keeps_tolerance_band_inside_the_request():
    db = toolchain.paths()["pcbparts_db"]
    if not os.path.exists(db):
        pytest.skip("no pcbparts database")
    r = parts_api.Catalogue(db).query("resistors", {"resistance": parts_api._quantity(9900, 10100, "ohm"), "qty": 1})
    assert r
    for part in r:
        data = part["attributes"]["resistance"]["data"]["intervals"]["data"]["intervals"][0]["data"]
        assert data["min"] >= 9900 * 0.999 and data["max"] <= 10100 * 1.001
    assert parts_api.Catalogue(db).by_lcsc(25744)[0]["lcsc"] == 25744


def test_power_solver_conducts_through_a_via_pad_that_touches_a_track():
    from edaloop.pcbfile import Track
    t = [Track("segment", "V", "In1.Cu", (0, 0), (5, 0), 0.5, 0, False),
         Track("via", "V", "F.Cu", (5, 0), (5, 0), 0.6, 0.3, False),
         Track("segment", "V", "F.Cu", (2, 0.2), (8, 0.2), 0.2, 0, False)]
    pads = {"S.1": (0, 0, 0.1, 0.1), "L.1": (8, 0.2, 0.1, 0.1)}
    r = power.solve_rail("V", t, pads, "S.1", {"L.1": 1.0}, thickness_um={}, board_height_mm=1.6,
                         pad_layer_map={"S.1": ("In1.Cu",), "L.1": ("F.Cu",)})
    assert r.connected and r.worst_drop_mv > 0


def test_power_solver_joins_a_via_over_a_pads_edge_and_says_so():
    from edaloop.pcbfile import Track
    feed = Track("segment", "V", "In1.Cu", (0, 0), (5, 0), 0.5, 0, False)
    pads = {"S.1": (0, 0, 0.1, 0.1), "L.1": (5.5, 0, 0.3, 0.3)}     # L.1 spans x 5.2 to 5.8
    layers = {"S.1": ("In1.Cu",), "L.1": ("F.Cu",)}

    def solve(via_x):
        via = Track("via", "V", "F.Cu", (via_x, 0), (via_x, 0), 0.6, 0.3, False)
        tail = Track("segment", "V", "In1.Cu", (5, 0), (via_x, 0), 0.5, 0, False)
        return power.solve_rail("V", [feed, tail, via], pads, "S.1", {"L.1": 1.0}, thickness_um={}, board_height_mm=1.6,
                                pad_layer_map=layers)
    # The via's centre is 0.2 mm off the pad and its 0.3 mm ring overlaps it: KiCad counts that connected.
    r = solve(5.0)
    assert r.connected and r.worst_drop_mv > 0
    assert r.edge_vias == [{"pad": "L.1", "via": [5.0, 0.0], "off_pad_mm": 0.2}]
    # Clear of the pad by 0.05 mm, it's open, as KiCad sees it.
    assert solve(4.85).unreached == ["L.1"]
    # In the pad, it's an ordinary via in pad.
    r = solve(5.5)
    assert r.connected and r.edge_vias == []
    # A track from the via into the pad joins it anyway, so a ring that grazes the pad's edge is no finding: routers leave most vias so.
    into = Track("segment", "V", "F.Cu", (5.0, 0), (5.5, 0), 0.3, 0, False)
    tail = Track("segment", "V", "In1.Cu", (5, 0), (5.0, 0), 0.5, 0, False)
    via = Track("via", "V", "F.Cu", (5.0, 0), (5.0, 0), 0.6, 0.3, False)
    r = power.solve_rail("V", [feed, tail, via, into], pads, "S.1", {"L.1": 1.0}, thickness_um={}, board_height_mm=1.6, pad_layer_map=layers)
    assert r.connected and r.edge_vias == []


def test_power_solver_keeps_a_narrow_neckdown_visible():
    from edaloop.pcbfile import Track
    wide = Track("segment", "V", "F.Cu", (0, 0), (5, 0), 1.5, 0, False)
    neck = Track("segment", "V", "F.Cu", (5, 0), (10, 0), 0.2, 0, False)
    pads = {"S.1": (0, 0, 0.1, 0.1), "L.1": (10, 0, 0.1, 0.1)}
    r = power.solve_rail("V", [wide, neck], pads, "S.1", {"L.1": 1.5}, thickness_um={"F.Cu": 35.0}, board_height_mm=1.6)
    assert r.worst_segment["width_mm"] == 0.2 and r.worst_rise_c > 30


def test_copper_under_an_rf_line_fails_rf_reference(tmp_path):
    chains = 'chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n'
    (tmp_path / "c.yaml").write_text(chains)
    p = make(tmp_path, "rf: {chains: c.yaml}\nroute: {reference_layers: [In1.Cu], keep_nets: [GND]}\n")
    assert checks.run_check(p, "rf_reference").status == "pass"
    extra = '(segment (start 5 -5) (end 5 5) (width 0.2) (layer "In1.Cu") (net "VDD"))\n)'
    (tmp_path / "b.kicad_pcb").write_text(PCB.rstrip()[:-1] + extra)
    ev = checks.run_check(p, "rf_reference")
    assert ev.status == "fail" and "VDD" in ev.findings[0]["message"]
    far = '(segment (start 50 50) (end 60 50) (width 0.2) (layer "In1.Cu") (net "VDD"))\n)'
    (tmp_path / "b.kicad_pcb").write_text(PCB.rstrip()[:-1] + far)
    ev = checks.run_check(p, "rf_reference")
    assert ev.status == "pass" and ev.metrics["non_ground_on_reference_mm"] == 10.0


def test_by_class_spine_uses_45_degree_bends_only():
    from edaloop.route_classes import _spine
    pts = _spine((0.0, 0.0), (10.0, 3.0))
    assert pts[0] == (0.0, 0.0) and pts[-1] == (10.0, 3.0)
    for a, b in zip(pts, pts[1:]):
        dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
        assert dx < 1e-9 or dy < 1e-9 or abs(dx - dy) < 1e-9
    assert _spine((0.0, 0.0), (10.0, 0.0)) == [(0.0, 0.0), (10.0, 0.0)]


def _qfn_pad(name, net, x, y, fx=30.875, fy=13.5):
    return {"name": name, "net": net, "x": x, "y": y, "hw": 0.4, "hh": 0.125, "fx": fx, "fy": fy, "layers": ["F.Cu"]}


class _NoBoard:
    tracks = []

    def __init__(self, pads):
        self.pads = pads

    def all_pads(self):
        return self.pads


def test_tap_from_a_qfn_pin_leaves_outward_and_never_runs_along_the_pin_row():
    from edaloop.route_classes import Obstacles, _seg_rect, plan_tap
    tap = _qfn_pad("U.14", "SUM", 32.825, 13.0)
    row = [_qfn_pad(f"U.{i}", "OTHER", 32.825, 13.0 + 0.5 * k) for k, i in enumerate((13, 12, 11), start=1)]
    row.append(_qfn_pad("U.15", "OTHER", 32.825, 12.5))
    obstacles = Obstacles(_NoBoard([tap, *row]), "F.Cu", 0.2)
    spine = [(32.825, 19.0), (43.225, 19.0)]
    stub = plan_tap(tap, spine, "SUM", 0.358, [0.3, 0.25, 0.2], obstacles)
    assert stub is not None
    first = stub[0]
    assert first["start"] == (32.825, 13.0) and first["end"][1] == 13.0 and first["end"][0] > 32.825
    assert first["width"] < 0.358                                # necked between the pins
    assert stub[-1]["width"] == 0.358 and abs(stub[-1]["end"][1] - 19.0) < 1e-6
    for seg in stub:
        for pad in row:
            assert _seg_rect(seg["start"], seg["end"], pad) >= 0.2 + seg["width"] / 2
    for a, b in zip(stub, stub[1:]):
        v1 = (a["end"][0] - a["start"][0], a["end"][1] - a["start"][1])
        v2 = (b["end"][0] - b["start"][0], b["end"][1] - b["start"][1])
        assert v1[0] * v2[0] + v1[1] * v2[1] > 0                 # no corner of 90 degrees or sharper


def test_tap_goes_around_a_pad_in_its_way():
    from edaloop.route_classes import Obstacles, _seg_rect, plan_tap
    tap = {"name": "A.1", "net": "S", "x": 0.0, "y": 0.0, "hw": 0.2, "hh": 0.2, "fx": 0.0, "fy": -1.0, "layers": ["F.Cu"]}
    block = {"name": "B.1", "net": "X", "x": 0.0, "y": 2.0, "hw": 0.5, "hh": 0.5, "fx": 0.0, "fy": 2.0, "layers": ["F.Cu"]}
    stub = plan_tap(tap, [(-5.0, 5.0), (5.0, 5.0)], "S", 0.3, [0.2], Obstacles(_NoBoard([tap, block]), "F.Cu", 0.2))
    assert stub is not None and len(stub) > 1
    assert all(_seg_rect(s["start"], s["end"], block) >= 0.35 for s in stub)


def test_unreachable_tap_is_reported_not_drawn():
    from edaloop.route_classes import Obstacles, plan_tap
    tap = {"name": "A.1", "net": "S", "x": 0.0, "y": 0.0, "hw": 0.2, "hh": 0.2, "fx": 0.0, "fy": -1.0, "layers": ["F.Cu"]}
    wall = {"name": "B.1", "net": "X", "x": 0.0, "y": 1.0, "hw": 50.0, "hh": 0.5, "fx": 0.0, "fy": 1.0, "layers": ["F.Cu"]}
    assert plan_tap(tap, [(-5.0, 5.0), (5.0, 5.0)], "S", 0.3, [0.2], Obstacles(_NoBoard([tap, wall]), "F.Cu", 0.2)) is None


def test_run_necks_only_at_the_crowded_end_and_keeps_full_width_elsewhere():
    from edaloop.route_classes import Obstacles, necked_run
    pad = {"name": "U.2", "net": "S", "x": 10.0, "y": 0.0, "hw": 0.4, "hh": 0.125, "fx": 12.0, "fy": 0.0, "layers": ["F.Cu"]}
    neighbour = {"name": "U.1", "net": "X", "x": 10.0, "y": 0.5, "hw": 0.4, "hh": 0.125, "fx": 12.0, "fy": 0.0, "layers": ["F.Cu"]}
    runs = necked_run("S", (0.0, 0.0), (10.0, 0.0), 0.358, [0.3, 0.25, 0.2], Obstacles(_NoBoard([pad, neighbour]), "F.Cu", 0.2), "F.Cu")
    assert len(runs) == 2 and runs[0]["width"] == 0.358 and runs[1]["width"] < 0.358
    assert math.dist(runs[1]["start"], runs[1]["end"]) < 1.0     # a short neck, not the whole line
    assert runs[0]["start"] == (0.0, 0.0) and runs[1]["end"] == (10.0, 0.0)


def test_run_with_room_stays_one_full_width_segment():
    from edaloop.route_classes import Obstacles, necked_run
    runs = necked_run("S", (0.0, 0.0), (10.0, 0.0), 0.36, [0.2], Obstacles(_NoBoard([]), "F.Cu", 0.2), "F.Cu")
    assert len(runs) == 1 and runs[0]["width"] == 0.36


def test_router_is_pinned_to_project_rules_and_cannot_keep_a_rewrite(tmp_path, monkeypatch):
    from edaloop import route_classes as rc
    project = tmp_path / "p.kicad_pro"
    data = {"board": {"design_settings": {"rules": {"min_via_diameter": 0.56, "min_through_hole_diameter": 0.2,
                                                    "min_track_width": 0.2, "min_via_annular_width": 0.1778}}},
            "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2,
                                          "via_diameter": 0.56, "via_drill": 0.2}]}}
    project.write_text(json.dumps(data))
    args = rc.krt_rule_args(rc.project_rules(project))
    assert "--no-fix-drc-settings" in args
    assert args[args.index("--clearance") + 1] == "0.2" and args[args.index("--via-drill") + 1] == "0.2"
    out = tmp_path / "out.kicad_pcb"

    class R:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd, **kw):
        relaxed = json.loads(project.read_text())
        relaxed["board"]["design_settings"]["rules"]["min_via_annular_width"] = 0.05
        out.with_suffix(".kicad_pro").write_text(json.dumps(relaxed))
        return R()
    monkeypatch.setattr(rc.toolchain, "run", fake_run)
    result = rc._krt(tmp_path / "in.kicad_pcb", out, ["*"], project=project)
    assert result["rules_rewritten_by_router"] is True
    assert rc.project_rules(out.with_suffix(".kicad_pro")) == rc.project_rules(project)


def test_tap_can_join_a_diagonal_spine_at_45_degrees_not_only_at_its_nearest_point():
    from edaloop.route_classes import Obstacles, plan_tap
    pad = {"name": "F.1", "net": "D", "x": 9.9, "y": 8.0, "hw": 0.5, "hh": 0.5, "fx": 11.5, "fy": 8.0, "layers": ["F.Cu"]}
    spine = [(4.725, 14.5), (4.725, 15.16), (9.9, 20.34), (9.9, 21.0)]
    stub = plan_tap(pad, spine, "D", 0.36, [0.2], Obstacles(_NoBoard([pad]), "F.Cu", 0.2))
    assert stub is not None and stub[0]["start"] == (9.9, 8.0)
    assert stub[0]["end"][0] < 9.9                               # leaves the pad westward, its outward side
    end = stub[-1]["end"]
    assert min(math.dist(end, p) for p in spine) < 20


def test_tap_keeps_clear_of_neighbouring_pins_escape_room():
    from edaloop.route_classes import Obstacles, plan_tap
    pads = [_qfn_pad("U.14", "SUM", 32.825, 13.0)]
    pads += [_qfn_pad(f"U.{i}", f"N{i}", 32.825, 13.0 + 0.5 * k) for k, i in enumerate((13, 12, 11), start=1)]
    pads += [_qfn_pad(f"U.{i}", f"N{i}", 32.825, 12.5 - 0.5 * k) for k, i in enumerate((15, 16, 17, 18))]
    obstacles = Obstacles(_NoBoard(pads), "F.Cu", 0.2)
    stub = plan_tap(pads[0], [(32.825, 19.0), (43.225, 19.0)], "SUM", 0.358, [0.3, 0.25, 0.2], obstacles)
    assert stub[0]["end"][1] == 13.0
    # It stays on the pin's own row until it's past the corridors in front of pins 13, 12 and 11.
    assert stub[0]["end"][0] >= 33.225 + 1.2


def test_failed_nets_reads_every_form_the_router_reports(tmp_path):
    from edaloop.route_classes import failed_nets
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"failed_single": ["A"], "failed_multipoint": [{"net_name": "B", "failed_pads": []}], "open_single": ["A", "C"]}))
    assert failed_nets(f) == ["A", "B", "C"]
    assert failed_nets(tmp_path / "missing.json") == []


# ---------------------------------------------------------------- written test benches

def _bench(name):
    import yaml

    from edaloop import testbench
    return yaml.safe_load((testbench.BENCHES / f"{name}.yaml").read_text())


@pytest.mark.parametrize("name", ["lband_element", "cband_element"])
def test_bench_descriptions_pass(name, tmp_path):
    from edaloop import testbench
    result = testbench.run(testbench.BENCHES / f"{name}.yaml", tmp_path)
    assert result["ok"], result["checks"]
    assert {r["check"]: r["status"] for r in result["checks"]}["design_table"] == "pass"


def test_bench_catches_a_broken_chain():
    from edaloop import testbench
    bench = _bench("cband_element")
    assert testbench.check_chain(bench)["status"] == "pass"
    del bench["chain"][4]       # lose the path out of the first LNA
    assert testbench.check_chain(bench)["status"] == "fail"


def test_bench_catches_a_pin_on_two_nets_and_an_unconnected_part():
    from edaloop import testbench
    bench = _bench("lband_element")
    bench["nets"]["VDD"].append("U2.1")
    bench["nets"]["GND"].remove("R2.2")
    bench["nets"]["TSENSE"].remove("R2.1")
    row = testbench.check_connectivity(bench)
    assert row["status"] == "fail" and "U2.1" in row["detail"] and "R2 has no connections" in row["detail"]


def test_bench_catches_a_wrong_stage_gain():
    from edaloop import testbench
    bench = _bench("cband_element")
    assert testbench.check_design_table(bench)["status"] == "pass"
    next(r for r in bench["design_table"]["rows"] if r["stage"] == "U2")["gain_db"] -= 1.0
    assert testbench.check_design_table(bench)["status"] == "fail"


def test_bench_without_ngspice_is_skipped_not_passed(tmp_path, monkeypatch):
    from edaloop import testbench
    real = toolchain.paths()
    monkeypatch.setattr(toolchain, "paths", lambda: {**real, "ngspice": str(tmp_path / "absent")})
    row = testbench.check_bias(_bench("lband_element"), tmp_path, "x")
    assert row["status"] == "skipped"


def test_bench_catches_a_wrong_bias_and_a_missing_model(tmp_path):
    from edaloop import testbench
    if not shutil.which(str(toolchain.paths()["ngspice"])):
        pytest.skip("needs ngspice")
    bench = _bench("cband_element")
    bench["spice"]["expect"]["i_total_ma"]["value"] = 50.0
    assert testbench.check_bias(bench, tmp_path, "wrong")["status"] == "fail"
    bench = _bench("cband_element")
    del bench["spice"]["models"]["FL2"]
    row = testbench.check_bias(bench, tmp_path, "missing")
    assert row["status"] == "fail" and "FL2" in row["detail"]


# ---------------------------------------------------------------- building a board from a description

def test_build_files_carry_the_description(tmp_path):
    import yaml

    from edaloop import boardgen, testbench
    bench = yaml.safe_load((testbench.BENCHES / "cband_element.yaml").read_text())
    from edaloop import schematic
    sheet = schematic.schematic(bench, "x")
    assert sheet.count("(no_connect") == 3 and 'global_label "LNA1OUT"' in sheet and "(wire" in sheet
    assert '(symbol "U2"' in schematic.symbol_library(sheet)
    from edaloop.scripts.kicad_pcb import load_chains
    spec = tmp_path / "chains.yaml"
    spec.write_text(boardgen.chains_file(bench))
    chains, width, net_width = load_chains(spec)
    assert ("BIAS1", ("L1", "2"), ("R1", "2")) in chains and width == bench["rf_line_width_mm"]
    assert net_width == bench["layout"]["net_width"]
    rules = boardgen.project_file(bench, "x")["board"]["design_settings"]["rules"]
    assert rules["min_through_hole"] <= 0.2     # vias are 0.2 mm drill: KiCad's default rule would reject them all


def test_stackup_text_matches_the_description():
    import yaml

    from edaloop import boardgen, testbench
    bench = yaml.safe_load((testbench.BENCHES / "lband_element.yaml").read_text())
    text = boardgen.seed_board(bench)
    assert '(layer "In2.Cu" (type "copper") (thickness 0.0152))' in text and "(thickness 0.2104)" in text
    tree = parse_sexpr(text)
    assert tree[0] == "kicad_pcb"


def test_ground_pad_distance_follows_the_pads_true_angle():
    from edaloop import ground
    pad = {"x": 10.0, "y": 10.0, "w": 2.0, "h": 0.4, "rot": 45.0}
    # Along the long side, in the pad's own axes and back again.
    x, y = ground._from_pad(pad, 1.0, 0.0)
    assert ground.pad_gap(pad, x, y) == pytest.approx(0.0, abs=1e-9)
    x, y = ground._from_pad(pad, 0.0, 0.5)
    assert ground.pad_gap(pad, x, y) == pytest.approx(0.3, abs=1e-9)


def test_rule_errors_never_delete_ground_vias():
    from edaloop import ground
    assert "clearance" in ground.PLACEMENT_FAULTS
    assert "drill_out_of_range" not in ground.PLACEMENT_FAULTS
    assert "annular_width" not in ground.PLACEMENT_FAULTS


def test_coupon_text_loses_parts_and_keeps_pours():
    from edaloop.route_classes import _without_parts
    text = '(kicad_pcb (net "A)") (footprint "x" (pad "1")) (segment (start 0 0)) (zone (layer "F.Cu")) (via (at 1 1)))'
    out = _without_parts(text)
    assert "footprint" not in out and "segment" not in out and "via" not in out
    assert '(zone (layer "F.Cu"))' in out and '(net "A)")' in out


# ---------------------------------------------------------------- hops solved as routed

def test_hop_ports_sit_at_a_rotated_lands_edge():
    from shapely.geometry import Point

    from edaloop import em_hops
    pad = {"x": 13.0, "y": 29.0, "w": 0.9, "h": 0.5, "rot": 128.2, "net": "RF"}
    at = em_hops.land_edge(pad, (0.0, -1.0))
    # Just past the land's outline, on the track side, and still on the line through the pad's centre.
    assert not em_hops.pad_polygon(pad).contains(Point(at))
    assert em_hops.pad_polygon(pad).distance(Point(at)) < 0.01
    assert at[0] == pytest.approx(13.0) and at[1] < 29.0


def test_hop_port_direction_points_into_the_copper():
    from edaloop import em_hops
    assert em_hops.direction_label((1.0, 0.0)) == "R0"
    # Board y runs down, so moving down the board is clay's -y.
    assert em_hops.direction_label((0.0, 1.0)) == "R270"
    assert em_hops.direction_label((0.0, -1.0)) == "R90"


def test_pour_holes_are_split_away():
    from shapely.geometry import Polygon, box

    from edaloop import em_hops
    ring = box(0, 0, 10, 10).difference(box(4, 4, 6, 6))
    pieces = em_hops._no_holes(ring)
    assert all(not x.interiors for x in pieces)
    assert sum(x.area for x in pieces) == pytest.approx(96.0)
    assert not Polygon(pieces[0].exterior).is_empty


def test_cascade_uses_nearest_solved_loss():
    assert checks._nearest_loss({"1.000": 0.1, "2.000": 0.3}, 1.8) == 0.3


# ---------------------------------------------------------------- the 2D reference

def test_reference_matches_hammerstad_jensen_microstrip():
    from edaloop import em_reference
    # A thin 420 um strip on 210 um of er 4.3, with ground far away: 49.23 ohm and eps_eff 3.275 by closed form.
    z, eps = em_reference._solve(420, 3000, 1, 210, 4.3, 3000, 3000, 4)
    assert z == pytest.approx(49.23, abs=0.5)
    assert eps == pytest.approx(3.275, abs=0.03)


def test_reference_grid_converges_on_the_board_line():
    from edaloop import em_reference
    r = em_reference.coplanar_z0(355, 300, 35, 210.4, 4.3)
    assert r["z0_ohm"] == pytest.approx(50.05, abs=0.2)
    assert r["grid_change_ohm"] < 0.5


@pytest.mark.parametrize("name", ["lband_element", "cband_element"])
def test_drawn_schematic_keeps_the_described_netlist(name, tmp_path):
    import yaml

    from edaloop import schematic, testbench
    cli = toolchain.paths()["kicad_cli"]
    if not shutil.which(str(cli)):
        pytest.skip("needs kicad-cli")
    bench = yaml.safe_load((testbench.BENCHES / f"{name}.yaml").read_text())
    (tmp_path / "x.kicad_sch").write_text(schematic.schematic(bench, "x"))
    out = tmp_path / "n.xml"
    toolchain.run([cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", out, tmp_path / "x.kicad_sch"], timeout=120)
    assert schematic.check_netlist(out, bench) == []


def test_power_flag_is_wired_to_ground_not_stacked_on_it():
    import re

    import yaml

    from edaloop import schematic, testbench
    # KiCad 11's ERC read a PWR_FLAG stacked on the GND symbol's pin, with no wire, as an unconnected ground pin
    # (pin_not_connected on #PWR002), though KiCad 10 joined them. The flag now sits above ground on a wire.
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    sheet = schematic.schematic(bench, "x")
    flags = re.findall(r'\(symbol \(lib_id "edaloop:PWR_FLAG"\) \(at ([\d.-]+) ([\d.-]+) 0\)', sheet)
    grounds = {tuple(map(float, xy)) for xy in re.findall(r'\(symbol \(lib_id "edaloop:GND"\) \(at ([\d.-]+) ([\d.-]+) 0\)', sheet)}
    assert len(flags) == 1
    flag = tuple(map(float, flags[0]))
    assert flag not in grounds
    wires = {frozenset(((float(a), float(b)), (float(c), float(d))))
             for a, b, c, d in re.findall(r'\(wire \(pts \(xy ([\d.-]+) ([\d.-]+)\) \(xy ([\d.-]+) ([\d.-]+)\)\)', sheet)}
    assert any(frozenset((flag, g)) in wires for g in grounds)


@pytest.mark.parametrize("name", ["gain_block_demo", "four_channel_demo"])
def test_drawn_schematic_has_no_erc_errors(name, tmp_path):
    import json

    import yaml

    from edaloop import schematic, testbench
    # KiCad 10 and 11 judge the drawing differently, so EDALOOP_ERC_CLIS can name more kicad-cli builds to check it with.
    clis = [toolchain.paths()["kicad_cli"], *filter(None, os.environ.get("EDALOOP_ERC_CLIS", "").split(os.pathsep))]
    clis = [c for c in clis if shutil.which(str(c))]
    if not clis:
        pytest.skip("needs kicad-cli")
    bench = yaml.safe_load((testbench.BENCHES / f"{name}.yaml").read_text())
    (tmp_path / "x.kicad_sch").write_text(schematic.schematic(bench, "x"))
    for i, cli in enumerate(clis):
        out = tmp_path / f"erc{i}.json"
        toolchain.run([cli, "sch", "erc", "--format", "json", "--severity-all", "-o", out, tmp_path / "x.kicad_sch"], timeout=120)
        found = [v for s in json.loads(out.read_text())["sheets"] for v in s["violations"] if v["severity"] == "error"]
        assert found == [], cli


def test_schematic_draws_a_chain_that_ends_on_a_two_pin_part():
    import yaml

    from edaloop import schematic, testbench
    # A chain may end on a two-pin part, here the output feed choke: it was drawn as an in-line R, C or L with no exit pin,
    # and sorting that missing pin crashed the build. Its free pin is now drawn and labelled like any other.
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    net, start, _ = bench["chain"][-1]
    choke = next(m for m in bench["nets"][net] if m.startswith("L"))
    bench["chain"][-1] = [net, start, choke]
    ref = choke.split(".")[0]
    far = next(n for n, members in bench["nets"].items() if n != net and any(m.startswith(ref + ".") for m in members))
    sheet = schematic.schematic(bench, "x")
    assert f'(reference "{ref}")' in sheet and f'"{far}"' in sheet


def test_schematic_starts_a_row_of_boxes_below_the_tallest_box_above_it():
    import re

    import yaml

    from edaloop import schematic, testbench
    # HackRF One's processor, 144 pins, sat first in a row of boxes, and the next row started below the row's last box, a 3-pin part.
    # Its pins then landed on the processor's, so a drawn net joined two of the description's: SPIFI_COPI read as SCL.
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    extra = {"U90": 60, **{f"U{91 + i}": 3 for i in range(12)}}
    for ref, count in extra.items():
        bench["parts"][ref] = {"value": "IC"}
        bench["layout"]["footprints"][ref] = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
        for pin in range(1, count + 1):
            bench["nets"][f"{ref}_N{pin}"] = [f"{ref}.{pin}"]
    sheet = schematic.schematic(bench, "x")
    at: dict[tuple, set] = {}
    for net, x, y in re.findall(r'\(global_label "([^"]+)" \(shape bidirectional\) \(at ([\d.-]+) ([\d.-]+)', sheet):
        at.setdefault((float(x), float(y)), set()).add(net)
    assert not {k: v for k, v in at.items() if len(v) > 1}


def test_netlist_check_catches_a_moved_pin(tmp_path):
    from edaloop import schematic
    out = tmp_path / "n.xml"
    out.write_text('<export><components><comp ref="R1"/></components><nets><net name="A"><node ref="R1" pin="2"/></net></nets></export>')
    problems = schematic.check_netlist(out, {"nets": {"A": ["R1.1"]}, "parts": {"R1": {}}})
    assert problems and "R1.1" in problems[0]


def test_ground_vias_meet_the_fabricators_preferred_drill():
    from edaloop import boardgen, ground
    assert ground.DRILL >= 0.254 and (ground.VIA - ground.DRILL) / 2 >= boardgen.RULES["min_via_annular_width"]


# ---------------------------------------------------------------- placement derived from the nets

def _built(name, tmp_path, footprints=()):
    from edaloop import boardgen, testbench
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    return boardgen.build(testbench.BENCHES / f"{name}.yaml", tmp_path / "board", list(footprints))


def test_demo_board_builds_from_standard_footprints_with_rf_pads_on_the_line(tmp_path):
    result = _built("gain_block_demo", tmp_path)
    assert len(result["positions"]) == 18
    from edaloop import ground
    facts = ground._facts(tmp_path / "board" / "gain_block_demo.kicad_pcb", tmp_path)
    at = {f"{p['ref']}.{p['pad']}": p for p in facts["pads"]}
    for pin in ("J1.1", "C1.1", "C1.2", "U1.3", "U1.1", "C2.1", "L1.1", "U2.3", "U2.1", "C3.1", "L3.1", "J2.1"):
        assert at[pin]["y"] == pytest.approx(12.0, abs=0.002), pin


def test_layout_place_is_checked_before_anything_is_placed():
    from edaloop import boardgen
    bench = {"parts": {"U1": {}, "C1": {}}, "layout": {"place": {"U1": [2, 0], "C1": [0, 1.5]}}}
    assert boardgen.place_problems(bench) == [] and boardgen.place_problems({"layout": {}}) == []
    bench["layout"]["place"] = {"U9": [1, 0], "C1": [1], "U1": ["1", 0]}
    problems = boardgen.place_problems(bench)
    assert len(problems) == 3 and "U9, which isn't a part" in problems[0] and "[dx, dy]" in problems[1]
    assert boardgen.place_problems({"layout": {"place": [1, 2]}}) == ["layout.place must map part references to [dx, dy] in mm"]


def test_a_part_with_its_rf_pads_on_one_side_sends_its_output_out_sideways(tmp_path):
    """A switch in an MSOP-10 with RF in on pin 6 and out on pin 8: pins 9 and 10 sit on the line beyond pin 8. The described
    line is 0.25 mm, narrow enough for the placer to see it leave pin 8 between pins 7 and 9 with 0.2 mm clearance. This
    tests placement only: the router sets its own width from the impedance coupon, and the MSOP's 0.5 mm pitch is finer
    than this board's clearance anyway."""
    import yaml

    from edaloop import boardgen, checks, testbench
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    b = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    fp = b["layout"]["footprints"]
    b.update({"name": "side_exit", "parts": {"J1": {"value": "in"}, "C1": {"value": "100pF"}, "U1": {"value": "SPDT"}, "C2": {"value": "100pF"},
                                             "J2": {"value": "out"}},
              "nets": {"IN": ["J1.1", "C1.1"], "A": ["C1.2", "U1.6"], "B": ["U1.8", "C2.1"], "OUT": ["C2.2", "J2.1"],
                       "GND": ["J1.2", "J2.2", "U1.1", "U1.7", "U1.9", "U1.10"]},
              "open_pins": ["U1.2", "U1.3", "U1.4", "U1.5"],
              "chain": [["IN", "J1.1", "C1.1"], ["A", "C1.2", "U1.6"], ["B", "U1.8", "C2.1"], ["OUT", "C2.2", "J2.1"]],
              "project": {**b["project"], "rails": []},
              "spice": {"models": {}, "bench": {"name": "bias", "stimulus": ["Vcable OUT 0 DC 5"], "measure": [".control", "op", "quit", ".endc"]},
                        "expect": {}}})
    b["layout"]["footprints"] = {"J1": fp["J1"], "J2": fp["J2"], "C1": fp["C1"], "C2": fp["C2"], "U1": "Package_SO:MSOP-10_3x3mm_P0.5mm"}
    b["rf_line_width_mm"] = 0.25
    for k in ("stages", "band_expect"):
        b.pop(k, None)
    (tmp_path / "s.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    boardgen.build(tmp_path / "s.yaml", tmp_path / "b", [])
    pads = {str(p).split("@")[0]: p for p in GeometryBoard(str(tmp_path / "b" / "side_exit.kicad_pcb")).pads}
    xy = {k: tuple(float(v) for v in str(p).split("@(")[1].rstrip(")").split(",")) for k, p in pads.items()}
    # C2's input sits straight out from pin 8, across the row, not past pins 9 and 10 along it, and level with it along the row,
    # so the hop is on its pads' axis: started 0.3 mm on, as after any other part, operacake's U2 to C9 hop had to bend.
    assert abs(xy["C2.1"][0] - xy["U1.8"][0]) < 0.01 and abs(xy["C2.1"][1] - xy["U1.8"][1]) > 1.0
    assert xy["C2.1"][0] < xy["U1.10"][0]
    c = checks.placement_critique(Project(tmp_path / "b"))
    assert c.metrics["rf_hops_over"] == 0, c.findings


def _kit(folder, apart, courtyards=True):
    """A two-SMA kit as one footprint, like lna915's SMA-KIT-1.5MF: signal pin 1 and ground pin 2 at one end, signal pin 3 and
    ground pin 4 `apart` mm away, facing each other. With `courtyards`, one box round each end; without, none, as from EAGLE."""
    pads = []
    for num, gnd, x, side in (("1", "2", 0.75, 1), ("3", "4", apart + 0.75, -1)):
        pads.append(f'(pad "{num}" smd rect (at {x} 0) (size 1.5 1.6) (layers "F.Cu" "F.Mask"))')
        for y in (-3.185, 3.185):
            pads.append(f'(pad "{gnd}" smd rect (at {x - side * 0.25} {y}) (size 1 2.6) (layers "F.Cu" "F.Mask"))')
    yards = ""
    if courtyards:
        for lo in (-0.25, apart - 0.25):
            yards += (f'(fp_rect (start {lo} -4.735) (end {lo + 2.0} 4.735) (stroke (width 0.05) (type default)) (fill no) '
                      f'(layer "F.CrtYd"))\n')
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "KIT.kicad_mod").write_text('(footprint "KIT" (version 20240108) (generator "pcbnew") (layer "F.Cu")\n'
                                          + yards + "\n".join(pads) + "\n)\n")


def _kit_bench(tmp_path, apart):
    import yaml

    from edaloop import testbench
    b = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    fp = b["layout"]["footprints"]
    b.update({"name": "kit", "parts": {"P1": {"value": "SMA kit"}, "C1": {"value": "100pF"}, "U1": {"value": "LNA"}, "C2": {"value": "100pF"}},
              "nets": {"IN": ["P1.3", "C1.1"], "A": ["C1.2", "U1.3"], "B": ["U1.1", "C2.1"], "OUT": ["C2.2", "P1.1"],
                       "GND": ["P1.2", "P1.4", "U1.2", "U1.4"]},
              "chain": [["IN", "P1.3", "C1.1"], ["A", "C1.2", "U1.3"], ["B", "U1.1", "C2.1"], ["OUT", "C2.2", "P1.1"]],
              "project": {**b["project"], "rails": []},
              "spice": {"models": {}, "bench": {"name": "bias", "stimulus": ["Vcable OUT 0 DC 5"], "measure": [".control", "op", "quit", ".endc"]},
                        "expect": {}}})
    b["layout"]["footprints"] = {"P1": "kit:KIT", "C1": fp["C1"], "C2": fp["C2"], "U1": fp["U1"]}
    b["outline_mm"] = [60, 20]
    for k in ("stages", "band_expect"):
        b.pop(k, None)
    _kit(tmp_path / "kit.pretty", apart)
    (tmp_path / "kit.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    return tmp_path / "kit.yaml"


def test_a_row_that_returns_to_its_first_part_is_placed_between_its_ports(tmp_path, monkeypatch):
    """lna915's path runs from one SMA of a two-SMA kit to the other. The row goes between the kit's two ports, and the kit is placed
    once. A row too long for the gap is refused with both lengths, not searched for 500 mm along the line."""
    from edaloop import boardgen
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    # The drawn schematic of a loop-through needs #60 to match its description; placement is what's tested here.
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    boardgen.build(_kit_bench(tmp_path, 20.0), tmp_path / "b", [tmp_path])
    board = GeometryBoard(str(tmp_path / "b" / "kit.kicad_pcb"))
    xy = {str(p).split("@")[0]: tuple(float(v) for v in str(p).split("@(")[1].rstrip(")").split(",")) for p in board.pads}
    # Every pad on the path, in order along the line, between P1.3 and P1.1, and all on one line.
    path = ["P1.3", "C1.1", "C1.2", "U1.3", "U1.1", "C2.1", "C2.2", "P1.1"]
    along = [xy[k][0] for k in path]
    assert along == sorted(along), along
    assert xy["P1.1"][0] - xy["P1.3"][0] == pytest.approx(20.0, abs=0.01)
    assert all(abs(xy[k][1] - xy["P1.3"][1]) < 0.01 for k in path)
    with pytest.raises(boardgen.BuildError, match=r"doesn't fit between P1's ports: P1.3 and P1.1 are 5.00 mm apart, but the row from "
                                                  r"P1.3 to C2.2 runs [\d.]+ mm"):
        boardgen.build(_kit_bench(tmp_path / "short", 5.0), tmp_path / "c", [tmp_path / "short"])


def _fold_bench(tmp_path, apart, taps=(), on=None):
    """Six 0603 capacitors in series between the two ports of a two-SMA kit `apart` mm apart, each `taps` part a choke to ground on
    the second net onward, or on the nets `on` names. About 21 mm of row, or 25 with two taps, straight."""
    import yaml

    from edaloop import testbench
    b = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    fp = b["layout"]["footprints"]
    refs = [f"C{i}" for i in range(1, 7)]
    pins = ["P1.3"] + [x for r in refs for x in (r + ".1", r + ".2")] + ["P1.1"]
    nets = {f"N{i}": [pins[2 * i], pins[2 * i + 1]] for i in range(7)}
    parts = {"P1": {"value": "SMA kit"}, **{r: {"value": "100pF"} for r in refs}}
    footprints = {"P1": "kit:KIT", **{r: fp["C1"] for r in refs}}
    ground = ["P1.2", "P1.4"]
    for k, tap in enumerate(taps):
        parts[tap] = {"value": "1nH"}
        footprints[tap] = fp["L1"]
        nets[on[k] if on else f"N{k + 2}"].append(tap + ".1")
        ground.append(tap + ".2")
    nets["GND"] = ground
    b.update({"name": "kit", "parts": parts, "nets": nets, "chain": [[f"N{i}", pins[2 * i], pins[2 * i + 1]] for i in range(7)],
              "project": {**b["project"], "rails": []},
              "spice": {"models": {}, "bench": {"name": "bias", "stimulus": ["Vcable N6 0 DC 5"], "measure": [".control", "op", "quit", ".endc"]},
                        "expect": {}}})
    b["layout"]["footprints"] = footprints
    b["outline_mm"] = [60, 40]
    for k in ("stages", "band_expect"):
        b.pop(k, None)
    _kit(tmp_path / "kit.pretty", apart)
    (tmp_path / "kit.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    return tmp_path / "kit.yaml"


def test_a_row_too_long_for_its_ports_folds_into_a_u(tmp_path, monkeypatch):
    """21 mm of row between ports 12 mm apart: the row folds, turning only at capacitors that stand across it, so no hop bends and the
    critic finds no hop over. Between ports 10 mm apart no fold fits, and the refusal says so."""
    import yaml

    from edaloop import boardgen
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    built = boardgen.build(_fold_bench(tmp_path, 12.0), tmp_path / "b", [tmp_path])
    assert built["taps_beside"] == {}
    board = GeometryBoard(str(tmp_path / "b" / "kit.kicad_pcb"))
    xy = {str(p).split("@")[0]: tuple(float(v) for v in str(p).split("@(")[1].rstrip(")").split(",")) for p in board.pads}
    lo, hi = xy["P1.3"][0], xy["P1.1"][0]
    assert hi - lo == pytest.approx(12.0, abs=0.01)
    assert all(lo < xy[f"C{i}.{n}"][0] < hi for i in range(1, 7) for n in (1, 2))
    # Folded: some capacitors stand across the row, and the row leaves the ports' line.
    assert any(abs(xy[f"C{i}.1"][0] - xy[f"C{i}.2"][0]) < 0.01 for i in range(1, 7))
    assert max(abs(xy[f"C{i}.1"][1] - xy["P1.3"][1]) for i in range(1, 7)) > 2.0
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings
    assert yaml.safe_load((tmp_path / "b" / "edaloop.yaml").read_text()).get("rf_layout", {}).get("tap_stub_mm") is None
    with pytest.raises(boardgen.BuildError, match="10.00 mm apart.*no fold of it into a U between the ports fits either"):
        boardgen.build(_fold_bench(tmp_path / "short", 10.0), tmp_path / "c", [tmp_path / "short"])


def test_a_fold_sets_taps_beside_the_line_only_when_it_needs_to(tmp_path, monkeypatch):
    """Two chokes on the line make the row 25 mm, too long to fold between ports 12 mm apart. The build tries again with them beside
    the line, where they take no length, and folds; it says which it moved, and edaloop.yaml records them for the rf_layout check."""
    import yaml

    from edaloop import boardgen
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    built = boardgen.build(_fold_bench(tmp_path, 12.0, ("L1", "L2")), tmp_path / "b", [tmp_path])
    assert sorted(built["taps_beside"]) == ["L1", "L2"] and all(v >= 0.1 for v in built["taps_beside"].values())
    stubs = yaml.safe_load((tmp_path / "b" / "edaloop.yaml").read_text())["rf_layout"]["tap_stub_mm"]
    assert stubs == built["taps_beside"]
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings


def test_a_folded_row_moves_across_to_stay_on_the_board(tmp_path, monkeypatch):
    """Chokes on the first, second and fifth hops: the best fold runs its legs up past the board's top edge, which its line, at
    layout.line, never comes near. The row moves down onto the board instead of failing the outline."""
    from edaloop import boardgen
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    boardgen.build(_fold_bench(tmp_path, 12.0, ("L1", "L2", "L3"), ("N1", "N2", "N5")), tmp_path / "b", [tmp_path])
    board = GeometryBoard(str(tmp_path / "b" / "kit.kicad_pcb"))
    assert min(p.y - p.hy for p in board.pads) > 0.5
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings


def test_taps_beside_a_folded_line_join_it_at_a_pad(tmp_path, monkeypatch):
    """Chokes on the first three hops. Each stub is the shortest that clears the next part, rounded up: rounded down, the choke on
    the first hop touched C2 by 0.005 mm, couldn't hang off C2's input pad, and stopped partway along the hop, 8% over its floor."""
    from edaloop import boardgen
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    built = boardgen.build(_fold_bench(tmp_path, 12.0, ("L1", "L2", "L3"), ("N1", "N2", "N3")), tmp_path / "b", [tmp_path])
    assert sorted(built["taps_beside"]) == ["L1", "L2", "L3"]
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings


def test_a_tap_beside_a_folded_line_tries_the_other_side_of_the_next_pad(tmp_path, monkeypatch):
    """A choke on the third hop: on its own side of the line at C4's input pad it touches a part, so it turns to the other side
    there and hangs straight off the pad. Without that try, it slid 2 mm back along the hop, short of the pad."""
    from edaloop import boardgen
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    built = boardgen.build(_fold_bench(tmp_path, 12.0, ("L1",), ("N3",)), tmp_path / "b", [tmp_path])
    assert list(built["taps_beside"]) == ["L1"]
    board = GeometryBoard(str(tmp_path / "b" / "kit.kicad_pcb"))
    xy = {str(p).split("@")[0]: tuple(float(v) for v in str(p).split("@(")[1].rstrip(")").split(",")) for p in board.pads}
    # The choke's pad is level with C4.1, its stub running straight across the line from the pad.
    assert min(abs(xy["L1.1"][0] - xy["C4.1"][0]), abs(xy["L1.1"][1] - xy["C4.1"][1])) < 0.01, (xy["L1.1"], xy["C4.1"])
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings


def _fold_placer(monkeypatch):
    """kicad_ops on fpmodel's footprints, as KiCad 11's placement runs it, imported for this test alone."""
    import importlib
    import sys
    fm = _fpmodel()
    monkeypatch.setitem(sys.modules, "pcbnew", fm)
    monkeypatch.delitem(sys.modules, "kicad_ops", raising=False)
    ops = importlib.import_module("kicad_ops")
    monkeypatch.delitem(sys.modules, "kicad_ops")
    return fm, ops


def _box_fp(fm, name, half_w, half_h, pads, at, rot=0.0):
    """A footprint with a rectangular courtyard and square 0.4 mm pads at `pads` {number: (x, y)}, placed at `at`."""
    text = (f'(footprint "{name}" (layer "F.Cu")\n'
            f'  (fp_rect (start {-half_w} {-half_h}) (end {half_w} {half_h}) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))\n'
            + "".join(f'  (pad "{n}" smd rect (at {x} {y}) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))\n' for n, (x, y) in pads.items()) + ")\n")
    fp = fm.FOOTPRINT("T", name, text)
    fp.SetReference(name)
    fp.SetPosition(fm.VECTOR2I(fm.FromMM(at[0]), fm.FromMM(at[1])))
    fp.SetOrientationDegrees(rot)
    return fp


def test_a_fold_takes_a_part_after_a_tap_back_along_its_hop(monkeypatch):
    """On the straight row a tap's stack can push the next part on, as lna915's C10 pushed U3 2.3 mm past C8; a fold hangs the
    tap at that part's input pad instead, so the hop it lays from is the shortest that clears the part before and still lets the
    tap hang there, on either side of the line. Without that, every fold kept the straight row's hop."""
    fm, ops = _fold_placer(monkeypatch)
    cap = {"1": (-0.5, 0), "2": (0.5, 0)}
    a = _box_fp(fm, "A", 0.9, 0.45, cap, (2.0, 0.0))
    tap = _box_fp(fm, "T", 0.45, 0.9, {"1": (0, 0.5), "2": (0, -0.5)}, (3.0, -2.6))
    stack = _box_fp(fm, "S", 0.9, 0.45, cap, (4.4, -1.0))
    b = _box_fp(fm, "B", 1.0, 1.5, {"1": (-0.75, 0), "2": (0.75, 0)}, (6.45, 0.0))
    records = [{"ref": "A", "main": a, "units": [a], "in": (1.5, 0.0), "out": (2.5, 0.0), "beside": False},
               {"ref": "T", "main": tap, "units": [stack, tap], "in": (3.0, 0.0), "out": (3.0, 0.0), "beside": True, "pad": "1"},
               {"ref": "B", "main": b, "units": [b], "in": (5.7, 0.0), "out": (7.2, 0.0), "beside": False}]
    before = [(fp.GetPosition().x, fp.GetPosition().y, fp.GetOrientationDegrees()) for fp in (a, tap, stack, b)]
    hops, s_in, s_out = ops._fold_hops(records, (0.5, 0.0), (1.0, 0.0), 0.1, [])
    assert hops[0] == pytest.approx(1.0) and hops[2] == pytest.approx(0.8, abs=0.06), hops
    # The tap takes no length: B starts its hop where A ends.
    assert s_in[1] == s_out[1] == pytest.approx(2.5) and s_in[2] == pytest.approx(2.5 + hops[2])
    # Nothing moved, and without compacting the hop is the straight row's.
    assert [(fp.GetPosition().x, fp.GetPosition().y, fp.GetOrientationDegrees()) for fp in (a, tap, stack, b)] == before
    assert ops._fold_hops(records, (0.5, 0.0), (1.0, 0.0), 0.1, [], compact=False)[0][2] == pytest.approx(3.2)


def test_a_taps_pads_keep_off_a_folded_line(monkeypatch):
    """A choke hung at one part's input pad sat with its ground pad across the next hop of a fold, between two parts whose
    courtyards it cleared. Its pads, but for the one its stub joins to the line, keep half the line and the clearance off every
    segment, straight or not."""
    fm, ops = _fold_placer(monkeypatch)
    tap = _box_fp(fm, "L1", 0.45, 0.9, {"1": (0, 0.5), "2": (0, -0.5)}, (3.0, -0.6))
    r = {"ref": "L1", "main": tap, "units": [tap], "pad": "1", "band": 0.35}
    # Pad 1, at (3.0, -0.1), is on the line along x and is let be; pad 2, at (3.0, -1.1), is clear of it by 0.9 mm less half a pad.
    assert not ops._pads_on_line(r, [((0.0, 0.0), (6.0, 0.0))])
    # A hop up x = 3.2 runs past pad 2's edge, at 3.2: on the line.
    assert ops._pads_on_line(r, [((3.2, 5.0), (3.2, -5.0))])
    assert not ops._pads_on_line(r, [((3.6, 5.0), (3.6, -5.0))])
    # A slanting hop that cuts across pad 2 is caught too, where its ends are far from the pad.
    assert ops._pads_on_line(r, [((1.0, -3.1), (5.0, 0.9))])
    assert not ops._pads_on_line({**r, "band": 0.0}, [((3.0, 5.0), (3.0, -5.0))])


def _outline_bench(tmp_path, outline):
    import yaml

    from edaloop import testbench
    b = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    b["outline_mm"] = outline
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "gain_block_demo.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    return tmp_path / "gain_block_demo.yaml"


def test_a_row_too_long_for_its_outline_folds_to_fit_it(tmp_path):
    """gain_block_demo's row is 32 mm along x, and won't fit a 26 x 26 mm outline either way, straight or set square. It folds
    into a U: it turns at coupling capacitors that stand across the turn, so no hop bends, the input connector stays at the edge it
    starts from, and the critic finds no hop over. On a 26 x 14 mm outline no fold fits, and the refusal says so."""
    from edaloop import boardgen
    from edaloop.scripts.kicad_pcb import Board as GeometryBoard
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    built = boardgen.build(_outline_bench(tmp_path, [26, 26]), tmp_path / "b", [])
    assert built["outline_mm"] == [26, 26] and len(built["folds"]) == 1
    assert built["folds"] == [{"row": 0, "turns": ["C2", "C3"]}] and built["set_square"] == []
    left, top, right, bottom = built["span_mm"]
    assert left >= 0.5 and top >= 0.5 and right <= 25.5 and bottom <= 25.5
    board = GeometryBoard(str(tmp_path / "b" / "gain_block_demo.kicad_pcb"))
    xy = {str(p).split("@")[0]: tuple(float(v) for v in str(p).split("@(")[1].rstrip(")").split(",")) for p in board.pads}
    # C2 stands across the row, the hop into it straight along x; U2 runs down from it; C3 takes the line straight down from U2
    # and lies back along the row, so the line comes back the other way and the two connectors sit on one side.
    assert abs(xy["C2.1"][0] - xy["C2.2"][0]) < 0.01 and abs(xy["C2.1"][1] - xy["U1.1"][1]) < 0.01
    assert abs(xy["U2.3"][0] - xy["U2.1"][0]) < 0.01 and abs(xy["C3.1"][0] - xy["U2.1"][0]) < 0.01
    assert abs(xy["C3.1"][1] - xy["C3.2"][1]) < 0.01 and abs(xy["J2.1"][1] - xy["C3.2"][1]) < 0.01
    assert min(x for x, _y in xy.values()) == pytest.approx(min(xy["J1.1"][0], xy["J1.2"][0]), abs=2.0)
    assert xy["J2.1"][0] < xy["U1.1"][0]
    critique = checks.placement_critique(Project(tmp_path / "b"))
    assert critique.metrics["rf_hops_over"] == 0, critique.findings
    with pytest.raises(boardgen.BuildError, match=r"32.34 mm long along x.*and no fold of it fits the outline either"):
        boardgen.build(_outline_bench(tmp_path / "small", [26, 14]), tmp_path / "c", [])


def _crowded_bench(tmp_path, outline, extra=300):
    """gain_block_demo with `extra` 0603 capacitors on ground alone, off its row, and a 50 mm square cover with no pads: a board
    whose parts off the row far outnumber those on it, as LibreVNA's 592 and LimeRFE's 1,327 do."""
    import yaml

    from edaloop import testbench
    b = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    for i in range(extra):
        ref = f"C{100 + i}"
        b["parts"][ref] = {"value": "100nF"}
        b["layout"]["footprints"][ref] = b["layout"]["footprints"]["C1"]
        b["nets"]["GND"] += [ref + ".1", ref + ".2"]
    b["parts"]["N1"] = {"value": "Cover"}
    b["layout"]["footprints"]["N1"] = "mech:COVER"
    if outline:
        b["outline_mm"] = outline
    else:
        b.pop("outline_mm")
    folder = tmp_path / "mech.pretty"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "COVER.kicad_mod").write_text('(footprint "COVER" (version 20240108) (generator "pcbnew") (layer "F.Cu")\n'
                                            '(fp_rect (start -25 -25) (end 25 25) (stroke (width 0.05) (type default)) (fill no) '
                                            '(layer "F.CrtYd"))\n)\n')
    (tmp_path / "crowded.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    return tmp_path / "crowded.yaml"


def test_parts_off_the_rows_pack_round_them_into_the_outline(tmp_path, monkeypatch):
    """300 parts off a 33 mm row. The shelf put them in one strip as wide as the row, about 90 mm long, with the pad-less cover
    shelved as a 50 mm block too. With no outline they now pack beside and below the row into a board about as wide as it is
    tall, and a 62 x 62 mm outline holds them. The cover sits over the parts, centred, and sizes nothing."""
    from edaloop import boardgen
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda netlist, bench: [])
    built = boardgen.build(_crowded_bench(tmp_path / "open", None), tmp_path / "a", [tmp_path / "open"])
    w, h = built["outline_mm"]
    assert max(w, h) / min(w, h) < 1.3 and max(w, h) < 62, (w, h)
    assert built["packed"]
    left, top, right, bottom = built["span_mm"]
    cx, cy = built["positions"]["N1"][:2]
    assert cx == pytest.approx((left + right) / 2, abs=0.01) and cy == pytest.approx((top + bottom) / 2, abs=0.01)
    built = boardgen.build(_crowded_bench(tmp_path / "fixed", [62, 62]), tmp_path / "b", [tmp_path / "fixed"])
    assert built["packed"] and built["outline_mm"] == [62, 62]
    left, top, right, bottom = built["span_mm"]
    assert left >= 0.5 and top >= 0.5 and right <= 61.5 and bottom <= 61.5
    # The row is placed where it was: packing moves only the parts off it.
    assert built["positions"]["J1"] == boardgen.build(_outline_bench(tmp_path / "plain", [62, 62]), tmp_path / "c", [])["positions"]["J1"]


def test_tap_stub_mm_can_name_the_taps_it_sets_beside_the_line(tmp_path):
    """rf_layout.tap_stub_mm as {REF: mm}: the chokes named sit beside the line, and the rest stay on it."""
    import yaml

    from edaloop import boardgen, ground, testbench
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    bench["project"]["rf_layout"] = {"tap_stub_mm": {"L1": 0.1}}
    described = tmp_path / "gain_block_demo.yaml"
    described.write_text(yaml.safe_dump(bench, sort_keys=False))
    built = boardgen.build(described, tmp_path / "board", [])
    assert built["taps_beside"] == {}
    at = {f"{p['ref']}.{p['pad']}": p for p in ground._facts(tmp_path / "board" / "gain_block_demo.kicad_pcb", tmp_path)["pads"]}
    pad = at["L1.1"]
    edge = pad["y"] + (pad["h"] if pad["rot"] % 180 == 0 else pad["w"]) / 2
    assert 12.0 - 0.18 - edge == pytest.approx(0.1, abs=0.002)
    for pin in ("L2.1", "L3.1"):
        assert at[pin]["y"] == pytest.approx(12.0, abs=0.002), pin


def test_exported_footprints_get_a_courtyard_per_group_of_pads_only_where_the_board_shows_the_gap_is_free(tmp_path):
    """export_footprints adds a courtyard to a footprint that has none. A two-SMA kit with the amplifier between its ends gets a box
    round each end; the same kit with nothing between them gets one box round it all, as an IC with a row of pins each side does."""
    kicad_python = Path(toolchain.paths()["kicad_python"])
    if not kicad_python.exists():
        pytest.skip("needs KiCad")
    from edaloop import boardgen
    _kit(tmp_path / "lib" / "kit.pretty", 10.5, courtyards=False)
    script = tmp_path / "make.py"
    script.write_text(
        "import sys, pcbnew\n"
        "board = pcbnew.BOARD()\n"
        "kit = pcbnew.FootprintLoad(sys.argv[1], 'KIT'); kit.SetReference('P1'); board.Add(kit)\n"
        "if sys.argv[3] == 'between':\n"
        "    c = pcbnew.FootprintLoad(sys.argv[4], 'C_0402_1005Metric'); c.SetReference('C1')\n"
        "    c.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5.5), 0)); board.Add(c)\n"
        "pcbnew.SaveBoard(sys.argv[2], board)\n")
    caps = next(Path(d) / "Capacitor_SMD.pretty" for d in boardgen.standard_libs() if (Path(d) / "Capacitor_SMD.pretty").is_dir())
    counts = {}
    for case in ("between", "empty"):
        pcb = tmp_path / f"{case}.kicad_pcb"
        toolchain.run([kicad_python, script, tmp_path / "lib" / "kit.pretty", pcb, case, caps], timeout=120)
        out = tmp_path / f"{case}.pretty"
        r = toolchain.run([kicad_python, boardgen.OPS, "export_footprints", pcb, out], timeout=120)
        report = json.loads([x for x in r.stdout.splitlines() if x.startswith("{")][-1])
        counts[case] = ((out / "KIT.kicad_mod").read_text().count('(layer "F.CrtYd")'), report.get("courtyards_split"))
    assert counts == {"between": (2, ["KIT"]), "empty": (1, [])}


def test_layout_place_moves_a_part_from_where_placement_put_it(tmp_path):
    import yaml

    from edaloop import boardgen, testbench
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    before = boardgen.build(testbench.BENCHES / "gain_block_demo.yaml", tmp_path / "a", [])["positions"]
    bench["layout"]["place"] = {"C1": [0, 3]}
    (tmp_path / "moved.yaml").write_text(yaml.safe_dump(bench))
    after = boardgen.build(tmp_path / "moved.yaml", tmp_path / "b", [])["positions"]
    assert after["C1"][1] == pytest.approx(before["C1"][1] + 3, abs=0.002) and after["C1"][0] == pytest.approx(before["C1"][0], abs=0.002)
    assert all(after[r] == pytest.approx(before[r], abs=0.002) for r in before if r != "C1")
    # A move onto another part is refused, with both named, and leaves nothing behind.
    bench["layout"]["place"] = {"C1": [before["U1"][0] - before["C1"][0], 0]}
    (tmp_path / "onto.yaml").write_text(yaml.safe_dump(bench))
    with pytest.raises(boardgen.BuildError, match="layout.place moves C1 onto"):
        boardgen.build(tmp_path / "onto.yaml", tmp_path / "c", [])
    assert not (tmp_path / "c").exists()


def test_demo_board_puts_its_chokes_beside_the_line_when_asked(tmp_path):
    import yaml

    from edaloop import boardgen, ground, testbench
    if not shutil.which(str(toolchain.paths()["kicad_cli"])) or not Path(toolchain.paths()["kicad_python"]).exists():
        pytest.skip("needs KiCad")
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    bench["project"]["rf_layout"] = {"tap_stub_mm": 0.1}
    described = tmp_path / "gain_block_demo.yaml"
    described.write_text(yaml.safe_dump(bench, sort_keys=False))
    boardgen.build(described, tmp_path / "board", [])
    at = {f"{p['ref']}.{p['pad']}": p for p in ground._facts(tmp_path / "board" / "gain_block_demo.kicad_pcb", tmp_path)["pads"]}
    for pin in ("U1.1", "C2.1", "U2.1", "C3.1", "J2.1"):
        assert at[pin]["y"] == pytest.approx(12.0, abs=0.002), pin
    # Each bias choke rises from the line, its RF pad's edge 0.1 mm off the 0.36 mm line's edge.
    for pin in ("L1.1", "L2.1", "L3.1"):
        pad = at[pin]
        edge = pad["y"] + (pad["h"] if pad["rot"] % 180 == 0 else pad["w"]) / 2
        assert 12.0 - 0.18 - edge == pytest.approx(0.1, abs=0.002), pin
    assert yaml.safe_load((tmp_path / "board" / "edaloop.yaml").read_text())["rf_layout"] == {"tap_stub_mm": 0.1}


def test_placer_finds_the_diagonal_parts_angles(tmp_path):
    # EDALOOP_FOOTPRINTS names a folder with the real land patterns. Without it, the bundled stand-ins place the same way,
    # since they keep the real parts' pads, and the build must say it used them.
    pretty = Path(os.environ.get("EDALOOP_FOOTPRINTS", "/nonexistent"))
    real = (pretty / "RFLib_FP.pretty").is_dir()
    result = _built("cband_element", tmp_path, [pretty] if real else [])
    assert result["positions"]["U1"][2] == pytest.approx(49.6, abs=0.05)
    assert result["positions"]["U2"][1] == pytest.approx(9.75, abs=0.01)       # half a pitch off the row
    standing_in = {x["ref"]: x["assumed"] for x in result["stand_in_footprints"]}
    if not real:
        assert standing_in == {"FL1": False, "FL2": False, "FL3": False, "U1": False, "U2": False, "U3": False}


def test_every_bundled_footprint_says_it_is_a_stand_in():
    from edaloop import boardgen

    files = sorted(boardgen.BUNDLED_FOOTPRINTS.glob("*.pretty/*.kicad_mod"))
    assert len(files) == 5
    for f in files:
        text = f.read_text()
        assert f'(descr "{boardgen.STAND_IN}. From ' in text, f.name
    # Each is a copy of a footprint drawn for that package, so none is marked as a guess.
    assert [f.stem for f in files if "ASSUMED" in f.read_text()] == []


def test_stand_ins_are_named_by_where_the_library_came_from(tmp_path, monkeypatch):
    from edaloop import boardgen

    # A bundled library with one guessed package, as CBandLib_FP had until real MC1631-1 and DQ1225 footprints replaced them.
    bundled = tmp_path / "bundled"
    for lib, name, descr in [("RFLib_FP", "RLM_TT1224", "edaloop stand-in. From KiCad TT1224. Unchanged"),
                             ("CBandLib_FP", "MC1631-1", "edaloop stand-in. From KiCad DFN-8. ASSUMED: a generic package")]:
        (bundled / f"{lib}.pretty").mkdir(parents=True, exist_ok=True)
        (bundled / f"{lib}.pretty" / f"{name}.kicad_mod").write_text(f'(footprint "{name}" (descr "{descr}"))\n')
    monkeypatch.setattr(boardgen, "BUNDLED_FOOTPRINTS", bundled)
    bench = {"layout": {"footprints": {"U1": "RFLib_FP:RLM_TT1224", "U2": "CBandLib_FP:MC1631-1", "C1": "Capacitor_SMD:C_0402_1005Metric"}}}
    got = boardgen.stand_ins(bench, {"RFLib_FP": bundled, "CBandLib_FP": bundled})
    assert got == [{"ref": "U1", "footprint": "RFLib_FP:RLM_TT1224", "assumed": False}, {"ref": "U2", "footprint": "CBandLib_FP:MC1631-1", "assumed": True}]
    # A real library of the same name, found first, is not a stand-in.
    assert boardgen.stand_ins(bench, {"RFLib_FP": tmp_path / "real", "CBandLib_FP": tmp_path / "real"}) == []


def test_project_files_holds_a_guessed_package_back_from_release(tmp_path):
    p = make(tmp_path)
    p.board.write_text("""(kicad_pcb (version 20260206) (generator "pcbnew")
  (footprint "CBandLib_FP:MC1631-1" (layer "F.Cu") (descr "edaloop stand-in. From KiCad DFN-8. ASSUMED: a generic package")
    (property "Reference" "U2" (at 0 0 0) (layer "F.SilkS")))
  (footprint "RFLib_FP:RLM_TT1224" (layer "F.Cu") (descr "edaloop stand-in. From KiCad TT1224. Unchanged")
    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS")))
  (footprint "Capacitor_SMD:C_0402_1005Metric" (layer "F.Cu") (descr "Capacitor SMD 0402")
    (property "Reference" "C1" (at 0 0 0) (layer "F.SilkS"))))
""")
    ev = checks.run_check(p, "project_files")
    by_id = {f["id"]: f["severity"] for f in ev.findings}
    assert by_id["project_files:stand_in:U2"] == "error" and by_id["project_files:stand_in:U1"] == "warning"
    assert "project_files:stand_in:C1" not in by_id and ev.status == "fail"
    assert [x["ref"] for x in ev.metrics["stand_in_footprints"]] == ["U1", "U2"]


def test_an_overflow_says_how_far_and_what_to_change():
    from edaloop import outline_fit
    assert outline_fit.overflow((0.9, 39.0, 4.0, 14.0), (40, 20), "x") is None
    # gain_block_demo with gap_mm 4.5: the row is too long for the board.
    long = outline_fit.overflow((0.90, 69.24, 4.32, 14.49), (40, 20), "x", ["U1", "U2"])
    assert long["over_mm"] == {"right": 29.74} and long["row_mm"] == 68.34 and long["fits_on_axis"] is None
    assert "gap_mm" in long["hint"] and "with U1, U2 set square. The RF row is 68.34 mm long" in outline_fit.message(long)
    # lband_element with axis x on its 26 x 66 board: the row fits only turned, and the hint says so instead of "shrink the gap".
    turned = outline_fit.overflow((0.90, 53.91, 1.92, 19.27), (26, 66), "x")
    assert turned["fits_on_axis"] == "y" and "Set layout.axis: y" in turned["hint"] and "gap_mm" not in turned["hint"]
    # gain_block_demo with line 1.0: the row fits along x, and sits past the top edge.
    off = outline_fit.overflow((0.90, 33.24, -4.69, 3.50), (40, 20), "x")
    assert off["over_mm"] == {"top": 5.19} and "past the top edge: move layout.line 5.19 mm" in off["hint"]
    # Past an end of the row only, with its length fitting, as a folded row's leg once reached behind its connector: said, not a
    # KeyError looking for an edge across the row.
    assert long["folded"] is False and "no fold" not in long["hint"]
    tried = outline_fit.overflow((0.90, 69.24, 4.32, 14.49), (40, 20), "x", ["U1", "U2"], folded=True)
    assert tried["folded"] is True and "29.34 mm more than the 39 mm inside the margins, and no fold of it fits the outline" in tried["hint"]
    end = outline_fit.overflow((0.03, 14.89, 7.27, 24.12), (60, 40), "x")
    assert end["over_mm"] == {"left": 0.47} and "0.47 mm past the left edge, though they span 14.86 mm along x" in end["hint"]


def test_a_failed_placement_leads_with_its_reason_not_kicads_noise():
    from edaloop import boardgen
    data = {"error": "outline_overflow", "over_mm": {"right": 29.74}}
    stderr = ('./src/common/stdpbase.cpp(59): assert ""traits"" failed in Get(): create wxApp before calling this\n'
              "parts span x 0.90..69.24, y 4.32..14.49, outside the 40 x 20 mm outline with a 0.5 mm margin\n")
    e = boardgen._placement_failure(json.dumps(data) + "\n", stderr)
    assert str(e).startswith("placement failed: parts span x 0.90..69.24") and "wxApp" not in str(e) and "{" not in str(e)
    assert e.detail == data
    assert boardgen._placement_failure("", "").detail == {} and "without saying why" in str(boardgen._placement_failure("", ""))


@pytest.mark.parametrize("made_first", [False, True])
def test_a_failed_build_leaves_nothing_to_refuse_the_next(tmp_path, monkeypatch, made_first):
    from edaloop import boardgen, testbench
    out = tmp_path / "board"
    if made_first:
        out.mkdir()

    def fail(bench, name, bench_path, out, footprint_dirs):
        (out / "board_description.yaml").write_text("x")
        (out / "lib.pretty").mkdir()
        raise boardgen.BuildError("placement failed: parts span ...", {"error": "outline_overflow"})

    monkeypatch.setattr(boardgen, "_write", fail)
    with pytest.raises(boardgen.BuildError) as e:
        boardgen.build(testbench.BENCHES / "gain_block_demo.yaml", out, [])
    assert e.value.detail == {"error": "outline_overflow"}
    # The folder is as it was: gone if the build made it, empty if it was there already. The next build into it can start.
    assert (out.is_dir() and not any(out.iterdir())) if made_first else not out.exists()
    result = boardgen.make(testbench.BENCHES / "gain_block_demo.yaml", out, [])
    assert result["stopped_at"] in ("preflight", "build") and "isn't empty" not in result.get("refused", "")


def test_footprints_the_placer_cant_load_are_named_before_anything_is_placed(tmp_path):
    import yaml

    from edaloop import boardgen, testbench
    lib = tmp_path / "fp" / "Mine.pretty"
    lib.mkdir(parents=True)
    (lib / "X.kicad_mod").write_text("(footprint X)")
    bench = {"parts": {"U1": {}, "U2": {}, "U3": {}, "U4": {}, "U10": {}}, "layout": {"footprints": {
        "U1": "TSSOP16", "U2": "Mine:X", "U3": "Mine:Y", "U4": "Nowhere:Z"}}}
    found = {x["ref"]: x["why"] for x in boardgen.unresolved_footprints(bench, [tmp_path / "fp"])}
    assert found == {"U1": "no_library", "U3": "not_in_library", "U4": "no_such_library", "U10": "none"}
    # An EAGLE import's bare names stop the build with every part named and nothing written, not a traceback from the placer.
    eagle = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    eagle["layout"]["footprints"]["U1"] = "TSSOP16"
    (tmp_path / "d.yaml").write_text(yaml.safe_dump(eagle))
    with pytest.raises(boardgen.BuildError) as e:
        boardgen.build(tmp_path / "d.yaml", tmp_path / "board", [])
    assert "U1 (TSSOP16)" in str(e.value) and "EAGLE" in str(e.value) and not (tmp_path / "board").exists()
    assert {"ref": "U1", "footprint": "TSSOP16", "why": "no_library"} in e.value.detail["parts"]


def test_build_refuses_a_folder_with_a_board_in_it(tmp_path):
    from edaloop import boardgen, testbench
    (tmp_path / "board").mkdir()
    (tmp_path / "board" / "routed.kicad_pcb").write_text("x")
    with pytest.raises(boardgen.BuildError):
        boardgen.build(testbench.BENCHES / "gain_block_demo.yaml", tmp_path / "board", [])


def test_a_refused_build_says_why(tmp_path):
    from edaloop import boardgen, testbench
    (tmp_path / "board").mkdir()
    (tmp_path / "board" / "routed.kicad_pcb").write_text("x")
    result = boardgen.make(testbench.BENCHES / "gain_block_demo.yaml", tmp_path / "board", [])
    assert result["made"] is False and "isn't empty" in result["refused"]


def test_a_backed_outlier_goes_to_a_person_not_round_again(tmp_path):
    (tmp_path / "edaloop.yaml").write_text("name: x\nem: {max_spread_pct: 2}\n")
    (tmp_path / "x.kicad_pcb").write_text("(kicad_pcb)")
    project = type("P", (), {"section": lambda self, name: {"max_spread_pct": 2}})()
    ev = type("E", (), {"metrics": {"spread_pct": 7.4, "reference": {"z0_ohm": 50.1, "backs": ["a", "b"]},
                                    "diagnosis": {"verdict": "outlier", "outliers": ["c"], "agreeing": ["a", "b"]}}})()
    step = controller._needs_person(project, "em_crosscheck", ev, [{"id": "em_crosscheck:c:outlier", "message": "c reads 54 ohm"}])
    assert step["action"] == "ask_person" and "c disagrees" in step["question"]
    assert step["if_waived"]["add_to_edaloop_yaml"]["waivers"][0]["by"] == "YOUR NAME"
    ev.metrics["reference"]["backs"] = ["a"]       # the reference only half backs them: still the agent's to work on
    assert controller._needs_person(project, "em_crosscheck", ev, []) is None


# ---------------------------------------------------------------- describing a schematic

def _netlist(tmp_path, nets, parts):
    comps = "".join(f'<comp ref="{r}"><value>{v}</value><footprint>Lib:{r}</footprint></comp>' for r, v in parts.items())
    body = "".join(f'<net name="{n}">' + "".join(f'<node ref="{m.split(".")[0]}" pin="{m.split(".")[1]}"/>' for m in ms) + "</net>" for n, ms in nets.items())
    path = tmp_path / "n.xml"
    path.write_text(f"<export><components>{comps}</components><nets>{body}</nets></export>")
    return path


def test_describe_finds_the_rf_path_and_leaves_out_the_taps(tmp_path):
    from edaloop import describe
    parts = {"J1": "in", "C1": "100nF", "U1": "LNA", "L1": "100nH", "R1": "0R", "C2": "100nF", "L2": "100nH", "J2": "out", "C3": "100nF"}
    nets = {"A": ["J1.1", "C1.1"], "B": ["C1.2", "U1.3"], "OUT": ["U1.1", "L1.1", "C2.1"], "BIAS": ["L1.2", "R1.2"],
            "COAX": ["C2.2", "L2.1", "J2.1"], "VDD": ["L2.2", "R1.1", "C3.1"], "GND": ["U1.2", "C3.2", "J1.2", "J2.2"]}
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500])
    assert [c[1:] for c in d["chain"]] == [["J1.1", "C1.1"], ["C1.2", "U1.3"], ["U1.1", "C2.1"], ["C2.2", "J2.1"]]
    assert d["project"]["rails"][0]["loads"] == {"R1.1": describe.NEEDED}


def _three_ports():
    """J1 into an amplifier U1 that feeds J2 directly and J3 through a second stage U2."""
    parts = {r: {"value": v} for r, v in {"J1": "in", "C1": "100pF", "U1": "LNA", "C2": "100pF", "J2": "out", "C3": "100pF",
                                          "U2": "AMP", "C4": "100pF", "J3": "out2"}.items()}
    nets = {"A": ["J1.1", "C1.1"], "B": ["C1.2", "U1.1"], "C": ["U1.3", "C2.1"], "D": ["C2.2", "J2.1"], "E": ["U1.4", "C3.1"],
            "F": ["C3.2", "U2.1"], "G": ["U2.3", "C4.1"], "H": ["C4.2", "J3.1"], "GND": ["J1.2", "J2.2", "J3.2", "U1.2", "U2.2"]}
    return parts, nets


def _chain_ends(chains):
    return [(c[0][1].split(".")[0], c[-1][2].split(".")[0]) for c in chains]


def test_a_chains_hint_ends_each_path_at_its_partner():
    from edaloop import describe
    parts, nets = _three_ports()
    assert _chain_ends(describe.find_chains(parts, nets)) == [("J1", "J3")]            # the longest path, unhinted
    notes: list = []
    assert _chain_ends(describe.find_chains(parts, nets, [["J1", "J2"]], notes)) == [("J1", "J2")]
    assert notes == []
    with pytest.raises(describe.DescribeError, match="J9, which aren't parts"):
        describe.find_chains(parts, nets, [["J1", "J9"]])


def test_too_many_routes_names_the_pairs_or_takes_the_hinted_pairs_most_direct_route(monkeypatch):
    from edaloop import describe
    parts, nets = _three_ports()
    monkeypatch.setattr(describe, "SEARCH_LIMIT", 3)
    with pytest.raises(describe.DescribeError, match=r"--chains-hint.*J1-J2 \(4 hops\); J1-J3 \(6 hops\)"):
        describe.find_chains(parts, nets)
    notes: list = []
    chains = describe.find_chains(parts, nets, [["J1", "J3"]], notes)
    assert [row[1:] for row in chains[0]] == [["J1.1", "C1.1"], ["C1.2", "U1.1"], ["U1.4", "C3.1"], ["C3.2", "U2.1"], ["U2.3", "C4.1"], ["C4.2", "J3.1"]]
    assert notes == ["chains: J1 to J3 is the most direct route, as there were too many routes to try every one"]
    # A hinted pair that loses its parts to another path is named, not dropped.
    notes = []
    assert [set(e) for e in _chain_ends(describe.find_chains(parts, nets, [["J1", "J3"], ["J1", "J2"]], notes))] == [{"J1", "J3"}]
    assert "no path for the hinted pair J1-J2" in notes[-1]


def test_a_chains_hint_file_is_a_list_of_pairs(tmp_path):
    from edaloop import describe
    (tmp_path / "h.yaml").write_text("[[J1, J2], [J3, J4]]\n")
    assert describe.load_pairs(tmp_path / "h.yaml") == [["J1", "J2"], ["J3", "J4"]]
    (tmp_path / "h.yaml").write_text("pairs: [[J1, J2]]\n")
    assert describe.load_pairs(tmp_path / "h.yaml") == [["J1", "J2"]]
    for bad in ["[J1, J2]\n", "[[J1, J1]]\n", "[]\n", "[[J1, J2, J3]]\n"]:
        (tmp_path / "h.yaml").write_text(bad)
        with pytest.raises(describe.DescribeError, match="list of connector pairs"):
            describe.load_pairs(tmp_path / "h.yaml")


def _loop_through(tmp_path):
    """An in-line amplifier whose input and output SMAs are one footprint, P1: the path leaves and returns through it."""
    from edaloop import describe
    parts = {"P1": "SMA-KIT-1.5MF", "C1": "100pF", "U1": "LNA", "C2": "100pF", "L1": "39nH"}
    nets = {"IN": ["P1.3", "C1.1", "L1.1"], "A": ["C1.2", "U1.1"], "B": ["U1.3", "C2.1"], "OUT": ["C2.2", "P1.1"],
            "VCC": ["L1.2", "U1.4"], "GND": ["P1.2", "P1.4", "U1.2"]}
    return describe.describe(_netlist(tmp_path, nets, parts), "x", [902, 928])


def test_a_part_the_path_leaves_and_returns_through_is_drawn_once(tmp_path):
    from edaloop import schematic as drawing
    bench = _loop_through(tmp_path)
    text = drawing.schematic(bench, "x")
    assert text.count('(property "Reference" "P1"') == 1
    # Channels split where the path stops being continuous, whatever the connectors are called.
    rows = [["A", "P1.1", "C1.1"], ["B", "C1.2", "P2.1"], ["C", "P3.1", "C2.1"], ["D", "C2.2", "P4.1"]]
    assert [len(c) for c in drawing._channels(rows)] == [2, 2]


def test_a_loop_through_schematic_exports_the_described_netlist(tmp_path):
    from edaloop import schematic as drawing
    if not shutil.which(str(toolchain.paths()["kicad_cli"])):
        pytest.skip("needs kicad-cli")
    bench = _loop_through(tmp_path)
    sheets = drawing.project_sheets(bench, "x")
    for name, text in sheets["files"].items():
        (tmp_path / name).write_text(text)
    (tmp_path / "edaloop.kicad_sym").write_text(sheets["library"])
    (tmp_path / "sym-lib-table").write_text('(sym_lib_table\n  (version 7)\n  (lib (name "edaloop")(type "KiCad")'
                                            '(uri "${KIPRJMOD}/edaloop.kicad_sym")(options "")(descr ""))\n)\n')
    r = toolchain.run([toolchain.paths()["kicad_cli"], "sch", "export", "netlist", "--format", "kicadxml", "-o", tmp_path / "n2.xml",
                       tmp_path / "x.kicad_sch"], timeout=120)
    assert r.returncode == 0
    assert drawing.check_netlist(tmp_path / "n2.xml", bench) == []


def test_describe_blocks_rf_at_a_ferrite_bead_but_not_at_a_thermistor():
    from edaloop import describe
    # FB2 is a choke like L1; RT1 and RLM1 begin with R but aren't resistors, so a 2-pin RT doesn't block the path as a resistor.
    assert describe._blocks_rf("L1", {"value": "1uH"}, {"1": "OUT", "2": "VDD"})
    assert describe._blocks_rf("FB2", {"value": "bead"}, {"1": "OUT", "2": "VDD"})
    assert not describe._blocks_rf("LIM1", {"value": "limiter"}, {"1": "A", "2": "B", "3": "GND"})
    assert not describe._blocks_rf("RT1", {"value": "NTC"}, {"1": "A", "2": "B"})


def test_describe_passes_rf_through_a_bridges_resistors_and_an_attenuator_chip_but_not_a_bias_resistor():
    from edaloop import describe
    for value, ohm in (("49.9R", 49.9), ("49R9", 49.9), ("4k7", 4700), ("1 k", 1000), ("10 ohm", 10), ("0R", 0), ("10k 1%", 10000), ("22", 22)):
        assert describe.resistance_ohm(value) == pytest.approx(ohm), value
    assert describe.resistance_ohm("PAT0816-C-3DB-T5") is None and describe.resistance_ohm("DNP") is None
    assert not describe._blocks_rf("R72", {"value": "49.9R"}, {"1": "PORT", "2": "BRIDGE"})
    assert describe._blocks_rf("R9", {"value": "1k"}, {"1": "OUT", "2": "BIAS"})
    assert describe._blocks_rf("R5", {"value": "49.9R"}, {"1": "PORT", "2": "GND"})       # a termination
    # A chip attenuator drawn with an R reference: in, out and ground, and a part number for a value.
    assert not describe._blocks_rf("R40", {"value": "PAT0816-C-3DB-T5"}, {"1": "A", "2": "B", "3": "GND"})
    assert not describe._blocks_rf("R41", {"value": "6dB pad"}, {"1": "A", "2": "B"})
    assert describe._blocks_rf("R42", {"value": "DNP"}, {"1": "A", "2": "B"})
    # A VNA's port: the source reaches J1 through a 3 dB pad and one arm of a resistive bridge, so J1 and J2 join through the source switch.
    parts = {r: {"value": v} for r, v in {"J1": "SMA", "C1": "100pF", "R1": "49.9R", "R2": "PAT0816-C-3DB-T5", "U1": "SPDT switch",
                                          "R3": "PAT0816-C-3DB-T5", "R4": "49.9R", "C2": "100pF", "J2": "SMA"}.items()}
    nets = {"P1": ["J1.1", "C1.1"], "A": ["C1.2", "R1.1"], "B": ["R1.2", "R2.1"], "S1": ["R2.2", "U1.1"], "S2": ["U1.2", "R3.2"],
            "C": ["R3.1", "R4.2"], "D": ["R4.1", "C2.2"], "P2": ["C2.1", "J2.1"], "GND": ["J1.2", "J2.2", "R2.3", "R3.3", "U1.3"]}
    assert _chain_ends(describe.find_chains(parts, nets)) == [("J1", "J2")]


def _vna_receivers(roles: bool):
    """Two receivers: J1 into mixer U1's RF input and J2 into mixer U3's, with one synthesiser U2 driving both mixers' LO ports
    from its two outputs. With `roles`, the symbols say which pins are inputs and which outputs."""
    parts = {r: {"value": v} for r, v in {"J1": "SMA", "C1": "100pF", "U1": "ADL5801", "C2": "100pF", "U2": "MAX2871", "C3": "100pF",
                                          "U3": "ADL5801", "C4": "100pF", "J2": "SMA"}.items()}
    nets = {"P1": ["J1.1", "C1.1"], "RF1": ["C1.2", "U1.15"], "LO1": ["U1.3", "C2.2"], "LOA": ["C2.1", "U2.12"], "LOB": ["U2.14", "C3.1"],
            "LO2": ["C3.2", "U3.3"], "RF2": ["U3.15", "C4.2"], "P2": ["C4.1", "J2.1"],
            "GND": ["J1.2", "J2.2", "U1.25", "U2.33", "U3.25"]}
    if roles:
        from edaloop.describe import PIN_ROLES, pin_role
        for mixer in ("U1", "U3"):
            parts[mixer][PIN_ROLES] = {"15": pin_role("IN+", "bidirectional"), "3": pin_role("LO+", "bidirectional")}
        parts["U2"][PIN_ROLES] = {"12": pin_role("RFOUTA_P", "bidirectional"), "14": pin_role("RFOUTB_P", "bidirectional")}
    return parts, nets


def test_describe_doesnt_run_a_path_between_a_mixers_two_inputs_or_a_synthesisers_two_outputs():
    from edaloop import describe
    assert [describe.pin_role(n, t) for n, t in (("IN+", "bidirectional"), ("LO-", None), ("RFIN", "passive"), ("RFOUTB_P", "bidirectional"),
                                                  ("OUT-", None), ("RF1", "bidirectional"), ("RF_COM", "bidirectional"), ("X", "input"),
                                                  ("X", "output"), ("REF_IN", None))] == ["in", "in", "in", "out", "out", None, None, "in", "out", "in"]
    # With nothing said of the pins, J1 reaches J2 from one mixer's RF input out of its LO port, through the synthesiser and back.
    parts, nets = _vna_receivers(False)
    assert _chain_ends(describe.find_chains(parts, nets)) == [("J1", "J2")]
    # Said, each receiver ends at its own mixer.
    parts, nets = _vna_receivers(True)
    notes: list = []
    assert sorted(_chain_ends(describe.find_chains(parts, nets, notes=notes))) == [("J1", "U1"), ("J2", "U3")]
    assert "each path ends at the radio it reaches" in notes[-1]


def test_describe_reads_pin_roles_from_a_netlist_and_keeps_them_out_of_the_description(tmp_path):
    from edaloop import describe
    path = tmp_path / "n.xml"
    path.write_text('<export><components><comp ref="U1"><value>MIX</value><footprint>L:U1</footprint></comp>'
                    '<comp ref="J1"><value>SMA</value><footprint>L:J1</footprint></comp><comp ref="J2"><value>SMA</value><footprint>L:J2</footprint></comp>'
                    '</components><nets><net name="A"><node ref="J1" pin="1"/><node ref="U1" pin="1" pinfunction="RF_IN" pintype="passive"/></net>'
                    '<net name="B"><node ref="U1" pin="2" pinfunction="LO" pintype="passive"/><node ref="J2" pin="1"/></net>'
                    '<net name="GND"><node ref="J1" pin="2"/><node ref="J2" pin="2"/><node ref="U1" pin="3" pintype="power_in"/></net></nets></export>')
    parts, _ = describe.read_netlist(path)
    assert parts["U1"][describe.PIN_ROLES] == {"1": "in", "2": "in"} and describe.PIN_ROLES not in parts["J1"]
    d = describe.describe(path, "x", [1, 2])
    assert [c[1:] for c in d["chain"]] in ([["J1.1", "U1.1"]], [["J2.1", "U1.2"]])
    assert not any(describe.PIN_ROLES in p for p in d["parts"].values())


def test_describe_reads_a_0_ohm_link_whose_value_carries_its_package_and_part_number():
    from edaloop import describe
    # LimeRFE's libraries write "0R_0603_RCS06030000Z0EA": the link sits between its SMA and the first part, so the path was lost.
    for value in ("0R", "0", "0R0", "0E", "0 ohm", "0R_0603_RCS06030000Z0EA", "0R_0402_Yageo", "0R/0402", "0Ω"):
        assert not describe._blocks_rf("R1", {"value": value}, {"1": "A", "2": "B"}), value
    # Not fitted, or a resistance above SERIES_RF_MAX_OHM, doesn't carry the signal.
    for value in ("0RNF_0402_Yageo", "NF_0R_0402_RCS04020000Z0ED", "NF_SMD_0603", "10K_0402_Yageo", "120R_0805_Panasonic", ""):
        assert describe._blocks_rf("R1", {"value": value}, {"1": "A", "2": "B"}), value


def test_describe_follows_a_path_between_two_ports_of_one_footprint(tmp_path):
    from edaloop import describe
    # An in-line amplifier: one footprint holds the plug at one end and the jack at the other, so its two signal pins are both RF ports.
    parts = {"P1": "SMA-KIT-1.5MF", "C1": "100pF", "U1": "LNA", "C2": "100pF", "L1": "39nH"}
    nets = {"IN": ["P1.3", "C1.1", "L1.1"], "A": ["C1.2", "U1.1"], "B": ["U1.3", "C2.1"], "OUT": ["C2.2", "P1.1"],
            "VCC": ["L1.2", "U1.4"], "GND": ["P1.2", "P1.4", "U1.2"]}
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [902, 928])
    assert [c[1:] for c in d["chain"]] == [["P1.3", "C1.1"], ["C1.2", "U1.1"], ["U1.3", "C2.1"], ["C2.2", "P1.1"]] or \
           [c[1:] for c in d["chain"]] == [["P1.1", "C2.2"], ["C2.1", "U1.3"], ["U1.1", "C1.2"], ["C1.1", "P1.3"]]
    # A header is no RF port, however many signal pins it has, so a lone one still isn't a path.
    with pytest.raises(describe.DescribeError):
        describe.describe(_netlist(tmp_path, {"A": ["J1.1", "C1.1"], "B": ["C1.2", "J1.2"]}, {"J1": "header", "C1": "100nF"}), "x", [1, 2])


def _module():
    """A made-up module with no connectors: it joins the rest of the system at RF_IN and RF_OUT. A 50 ohm shunt terminates RF_IN, and
    the amplifier is fed through a choke from VDD."""
    parts = {"C1": "100pF", "R1": "49.9", "U1": "LNA", "C2": "100pF", "L1": "56nH", "C3": "100nF"}
    nets = {"RF_IN": ["C1.1", "R1.1"], "A": ["C1.2", "U1.1"], "B": ["U1.3", "C2.1", "L1.1"], "RF_OUT": ["C2.2"],
            "VDD": ["L1.2", "C3.1"], "GND": ["R1.2", "U1.2", "C3.2"]}
    return nets, parts


def test_describe_finds_the_path_between_a_modules_named_port_nets(tmp_path):
    from edaloop import describe
    nets, parts = _module()
    with pytest.raises(describe.DescribeError, match="needs two connectors"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500])
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])
    assert [c[1:] for c in d["chain"]] == [["C1.2", "U1.1"], ["U1.3", "C2.1"]]
    assert d["ports"] == [{"in": ["RF_IN", "C1.1"], "out": ["RF_OUT", "C2.2"]}]
    assert d["summary"].endswith("RF_IN > C1 > U1 > C2 > RF_OUT")
    assert "RF_OUT" in d["nets"] and "C2.2" not in d["open_pins"]
    # Named the other way round, the path still runs from the first net to the second.
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_OUT", "RF_IN"]])
    assert [c[1:] for c in d["chain"]] == [["C2.1", "U1.3"], ["U1.1", "C1.2"]]
    assert d["ports"] == [{"in": ["RF_OUT", "C2.2"], "out": ["RF_IN", "C1.1"]}]
    with pytest.raises(describe.DescribeError, match="RF_X, which isn't a net"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_X"]])
    with pytest.raises(describe.DescribeError, match="no path between the ports RF_IN and VDD"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "VDD"]])


def test_a_modules_described_ports_pass_the_chain_check(tmp_path):
    from edaloop import describe, testbench
    nets, parts = _module()
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])
    row = testbench.check_chain(d)
    assert row["status"] == "pass" and row["detail"] == "RF_IN > C1 > U1 > C2 > RF_OUT", row
    d["ports"][0]["out"] = ["RF_OUT", "C2.1"]
    assert "C2.1 isn't on RF_OUT" in testbench.check_chain(d)["detail"]


@pytest.mark.parametrize("supply", ["hv", "power-hv-6", "branch.dsa-VDD", "vin-hv", "+5V/1", "/LO/3V3_LDO2"])
def test_a_supply_named_as_a_modules_power_interface_names_it_carries_no_rf(tmp_path, supply):
    from edaloop import describe
    # Two amplifiers whose only join is their supply, named as atopile names a power interface's high side: no RF path.
    parts = {"C1": "100pF", "U1": "LNA", "U2": "AMP", "C3": "100pF"}
    nets = {"RF_IN": ["C1.1"], "A": ["C1.2", "U1.1"], supply: ["U1.4", "U2.4"], "B": ["U2.3", "C3.1"], "RF_OUT": ["C3.2"],
            "GND": ["U1.2", "U2.2"]}
    with pytest.raises(describe.DescribeError, match="no path between the ports"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])
    assert describe.is_rail(supply) and not any(describe.is_rail(n) for n in ("RF_IN", "lna-3", "output", "dsa-1", "Secondary"))


@pytest.mark.parametrize("net", ["NC", "branch.lna-NC", "ps", "dsa-PS"])
def test_a_no_connect_or_a_serial_select_net_carries_no_rf(tmp_path, net):
    from edaloop import describe
    # As atopile joins two parts' NC pins, or a step attenuator's parallel/serial select pins, on one net.
    parts = {"C1": "100pF", "U1": "LNA", "U2": "AMP", "C3": "100pF"}
    nets = {"RF_IN": ["C1.1"], "A": ["C1.2", "U1.1"], net: ["U1.4", "U2.4"], "B": ["U2.3", "C3.1"], "RF_OUT": ["C3.2"], "GND": ["U1.2", "U2.2"]}
    with pytest.raises(describe.DescribeError, match="no path between the ports"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])


def test_a_series_inductor_in_a_filter_ladder_is_on_the_path_but_a_bias_choke_is_not(tmp_path):
    from edaloop import describe
    # U1 into a ladder (L1, shunt C2, L2, shunt C4, series C5) into U2, whose output is fed through L3 from a supply
    # node with a decoupling capacitor and a resistor to VDD.
    parts = {"C1": "100pF", "U1": "LNA", "L1": "8.2nH", "C2": "2.2pF", "L2": "8.2nH", "C4": "2.2pF", "C5": "100pF", "U2": "AMP",
             "C3": "100pF", "L3": "56nH", "C6": "100nF", "R5": "10"}
    nets = {"RF_IN": ["C1.1"], "A": ["C1.2", "U1.1"], "out": ["U1.3", "L1.1"], "n1": ["L1.2", "C2.1", "L2.1"], "n2": ["L2.2", "C4.1", "C5.1"],
            "B": ["C5.2", "U2.1"], "D": ["U2.3", "C3.1", "L3.1"], "feed": ["L3.2", "C6.1", "R5.1"], "VDD": ["R5.2", "U1.4", "U2.4"],
            "RF_OUT": ["C3.2"], "GND": ["C2.2", "C4.2", "C6.2", "U1.2", "U2.2"]}
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])
    assert [c[1:] for c in d["chain"]] == [["C1.2", "U1.1"], ["U1.3", "L1.1"], ["L1.2", "L2.1"], ["L2.2", "C5.1"], ["C5.2", "U2.1"], ["U2.3", "C3.1"]]
    # Cut the ladder after L1, and feed L2 from the rail: L1 then has nothing in series beyond its shunt, and L2 is a choke, so
    # U1 reaches U2 no way at all.
    nets["n1"] = ["L1.2", "C2.1"]
    nets["VDD"] = [*nets["VDD"], "L2.1"]
    with pytest.raises(describe.DescribeError, match="no path"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]])


def test_a_modules_ground_by_another_name_is_described_as_gnd(tmp_path):
    from edaloop import describe
    nets, parts = _module()
    nets["lv"] = nets.pop("GND")        # as an atopile power interface names it
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]], ground="lv")
    assert "lv" not in d["nets"] and d["nets"]["GND"] == ["R1.2", "U1.2", "C3.2"]
    assert "nets: lv is the ground, renamed GND" in d["assumed"]
    with pytest.raises(describe.DescribeError, match="isn't a net"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [900, 1500], ports=[["RF_IN", "RF_OUT"]], ground="VSS_X")


def test_the_ports_cli_option_and_a_ports_file(tmp_path, monkeypatch):
    from edaloop import describe
    from edaloop.cli import main
    (tmp_path / "p.yaml").write_text("[[RF_IN, RF_OUT]]\n")
    assert describe.load_pairs(tmp_path / "p.yaml", "ports") == [["RF_IN", "RF_OUT"]]
    seen = {}
    monkeypatch.setattr(describe, "describe_schematic", lambda *a, **k: seen.update(k) or {})
    assert main(["describe", str(tmp_path / "m.kicad_pcb"), "-o", str(tmp_path / "d.yaml"), "--band-mhz", "900", "1500",
                 "--ports", "A", "B", "--ports-file", str(tmp_path / "p.yaml"), "--ground", "lv"]) == 0
    assert seen["ports"] == [["A", "B"], ["RF_IN", "RF_OUT"]] and seen["ground"] == "lv"
    (tmp_path / "p.yaml").write_text("[RF_IN, RF_OUT]\n")
    with pytest.raises(describe.DescribeError, match="ports file .* list of net pairs"):
        describe.load_pairs(tmp_path / "p.yaml", "ports")


def test_describe_refuses_a_board_with_one_connector(tmp_path):
    from edaloop import describe
    with pytest.raises(describe.DescribeError):
        describe.describe(_netlist(tmp_path, {"A": ["J1.1", "C1.1"]}, {"J1": "in", "C1": "100nF"}), "x", [1, 2])


def test_a_build_refuses_an_unknown_current(tmp_path):
    import yaml

    from edaloop import boardgen, testbench
    bench = yaml.safe_load((testbench.BENCHES / "gain_block_demo.yaml").read_text())
    bench["project"]["rails"][0]["loads"]["R1.1"] = "REQUIRED"
    path = tmp_path / "d.yaml"
    path.write_text(yaml.safe_dump(bench))
    with pytest.raises(boardgen.BuildError, match="R1.1"):
        boardgen.build(path, tmp_path / "board", [])


def test_describe_gives_up_on_a_search_too_large_rather_than_hanging(tmp_path, monkeypatch):
    from edaloop import describe
    monkeypatch.setattr(describe, "SEARCH_LIMIT", 3)
    parts = {"J1": "in", "C1": "1nF", "C2": "1nF", "C3": "1nF", "J2": "out"}
    nets = {"A": ["J1.1", "C1.1", "C2.1", "C3.1"], "B": ["C1.2", "C2.2", "C3.2", "J2.1"]}
    with pytest.raises(describe.DescribeError, match="searched"):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [1, 2])


def test_describe_separates_channels_and_ignores_a_shared_control_bus(tmp_path):
    from edaloop import describe
    parts = {"J1": "i", "U1": "a", "J2": "o", "J3": "i", "U2": "a", "J4": "o", "J5": "h", "U3": "c", "U4": "c", "U5": "c", "U6": "c", "U7": "c"}
    nets = {"A": ["J1.1", "U1.1"], "B": ["U1.2", "J2.1"], "C": ["J3.1", "U2.1"], "D": ["U2.2", "J4.1"],
            "CTRL": ["U1.3", "U2.3", "U3.1", "U4.1", "U5.1", "U6.1", "U7.1", "J5.1"], "GND": ["U1.4", "U2.4"]}
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [1, 2])
    assert [r[0] for r in d["chain"]] == ["A", "B", "C", "D"] or [r[0] for r in d["chain"]] == ["C", "D", "A", "B"]


def test_channel_parts_found_from_nets():
    from edaloop.channel_groups import channel_owners, spread_bypass

    pins = {
        "U1": {"1": "CTL_A", "2": "SCL", "3": "GND"}, "U2": {"1": "CTL_B", "2": "SCL", "3": "GND"},
        "R1": {"1": "CTL_A", "2": "SET_A"}, "R2": {"1": "CTL_B", "2": "SET_B"},
        "Q1": {"1": "SET_A", "2": "VBUS", "3": "GND"}, "Q2": {"1": "SET_B", "2": "VBUS", "3": "GND"},
        # The expander drives both channels, so it belongs to neither, however near it is to the first.
        "X1": {"1": "SET_A", "2": "SET_B", "3": "SCL", "4": "GND"},
        "C1": {"1": "VBUS", "2": "GND"}, "C2": {"1": "VBUS", "2": "GND"},
        "C9": {"1": "VBOARD", "2": "GND"},
    }
    rows = [{"U1"}, {"U2"}]
    owners = channel_owners(pins, rows)
    assert owners == {"R1": 0, "Q1": 0, "R2": 1, "Q2": 1}
    # One capacitor per row on the shared rail, so one each. A rail's lone capacitor stays with the shared parts.
    assert spread_bypass(pins, rows, owners) == {"C1": 0, "C2": 1}
    # Two over stay shared, rather than the whole rail staying at the far end of the board.
    pins.update({"C3": {"1": "VBUS", "2": "GND"}, "C4": {"1": "VBUS", "2": "GND"}, "C5": {"1": "VBUS", "2": "GND"}})
    assert spread_bypass(pins, rows, owners) == {"C1": 0, "C2": 0, "C3": 1, "C4": 1}


def test_a_dsas_per_pin_caps_sit_beside_their_pins_in_pin_order():
    from edaloop.channel_groups import beside_pins, pin_caps

    # A DSA's ACG pins 7-12, each with its own cap to ground; C9 decouples a supply shared with U1, so it isn't per-pin.
    pins = {"U3": {**{str(i): f"ACG{i - 6}" for i in range(7, 13)}, "1": "VDD", "4": "RFIN", "15": "RFOUT", "25": "GND"},
            **{f"C{20 + i}": {"1": f"ACG{i + 1}", "2": "GND"} for i in range(6)},
            "C9": {"1": "VDD", "2": "GND"}, "U1": {"1": "VDD", "2": "GND", "3": "X", "4": "Y", "5": "Z"}}
    caps = pin_caps(pins, {"U3", "U1"})
    assert caps == {"U3": [(f"C{20 + i}", str(7 + i), "1") for i in range(6)]}
    assert pin_caps(pins, {"U1"}) == {}                  # the IC isn't down yet
    # A 0402 lying along x has pads at -0.5 and +0.5; turned 90 degrees, along y. Its box with a small margin.
    def shapes():
        return {0.0: {"box": (-0.95, -0.45, 0.95, 0.45), "pads": [("P", -0.5, 0.0), ("G", 0.5, 0.0)]},
                90.0: {"box": (-0.45, -0.95, 0.45, 0.95), "pads": [("P", 0.0, -0.5), ("G", 0.0, 0.5)]},
                180.0: {"box": (-0.95, -0.45, 0.95, 0.45), "pads": [("P", 0.5, 0.0), ("G", -0.5, 0.0)]},
                270.0: {"box": (-0.45, -0.95, 0.45, 0.95), "pads": [("P", 0.0, 0.5), ("G", 0.0, -0.5)]}}
    # The pins sit on the IC's bottom edge, 0.5 mm apart, listed out of order.
    entries = [(f"C{20 + i}", (1.25 + 0.5 * i, 4.0), shapes()) for i in (3, 0, 5, 1, 4, 2)]
    spots = beside_pins((0.0, 0.0, 4.0, 4.0), entries)
    xs = [spots[f"C{20 + i}"][0] for i in range(6)]
    # Below the IC, upright with the pin's pad towards it, in pin order a box apart, centred on the pins.
    assert all(spots[r][1] == pytest.approx(4.0 + 0.95 + 0.01) and spots[r][2] == 90.0 for r in spots)
    assert xs == sorted(xs) and all(b - a == pytest.approx(0.9) for a, b in zip(xs, xs[1:]))
    assert sum(xs) / 6 == pytest.approx(sum(1.25 + 0.5 * i for i in range(6)) / 6)
    # A pin on the left side puts its cap to the left, lying along x with the pin's pad nearest the IC.
    left = beside_pins((0.0, 0.0, 4.0, 4.0), [("C30", (0.0, 2.0), shapes())])
    assert left == {"C30": (pytest.approx(-0.96), 2.0, 180.0)}


def test_seat_takes_the_cheapest_free_place():
    from edaloop.channel_groups import seat, seating_order

    shapes = {0.0: {"box": (-1, -1, 1, 1), "pads": [("N", 0, 0)]}}
    # Free ground puts it right on its target.
    assert seat(shapes, [], {"N": [(5, 5)]}, (0, 0, 10, 10)) == (5, 5, 0.0)
    # With the target occupied it stops at the obstacle's edge, not somewhere arbitrary.
    x, y, _ = seat(shapes, [(4, 4, 6, 6)], {"N": [(5, 5)]}, (0, 0, 10, 10))
    assert abs(x - 5) + abs(y - 5) == 2
    # A full region says so rather than overlapping.
    assert seat(shapes, [(0, 0, 10, 10)], {"N": [(5, 5)]}, (0, 0, 10, 10)) is None
    # Growing the row costs board length across every channel, so free room inside it is preferred.
    x, y, _ = seat(shapes, [], {"N": [(5, 9.5)]}, (0, 0, 10, 20), stack_high=10.0)
    assert y + 1 <= 10.0
    pins = {"A": {"1": "N1"}, "B": {"1": "N1", "2": "N2"}, "C": {"1": "N2"}}
    assert seating_order(["C", "B"], pins, {"A"}) == ["B", "C"]


def test_pad_on_no_net_is_visible(tmp_path):
    from edaloop.pcbfile import Board

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229)
 (footprint "x" (at 0 0) (property "Reference" "U1")
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "A"))
  (pad "7" smd rect (at 1 0) (size 1 1) (layers "F.Cu"))
  (pad "" smd rect (at 2 0) (size 1 1) (layers "F.Cu"))))
""")
    names = {x["name"]: x["net"] for x in Board(f).all_pads()}
    assert names["U1.7"] == ""
    assert sorted(n for n, net in names.items() if not net and not n.endswith(".")) == ["U1.7"]


def test_a_pad_at_an_odd_angle_reads_as_the_box_round_it(tmp_path):
    """lna915's SAW filter sits at 69.9 degrees in its rebuild. Its 0.25 x 0.4 mm pads read as 0.4 mm squares, 0.03 mm short of
    their turned corners, and the router laid its RF line 0.107 mm from pad 5 under a 0.126 mm rule. The box round the turned
    pad holds every corner; a circle keeps its own size, and a quarter turn swaps the sides."""
    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229)
 (footprint "x" (at 0 0 69.9) (property "Reference" "U4")
  (pad "5" smd rect (at 0 0 69.9) (size 0.25 0.4) (layers "F.Cu") (net "GND"))
  (pad "6" smd circle (at 1 0 69.9) (size 0.4 0.4) (layers "F.Cu"))
  (pad "7" smd rect (at 2 0 90) (size 0.25 0.4) (layers "F.Cu"))
  (pad "8" smd rect (at 3 0 180) (size 0.25 0.4) (layers "F.Cu"))))
""")
    pads = {x["name"]: x for x in Board(f).all_pads()}
    c, s = math.cos(math.radians(69.9)), math.sin(math.radians(69.9))
    for corner in ((0.125, 0.2), (0.125, -0.2), (-0.125, 0.2), (-0.125, -0.2)):
        # Each corner of pad 5, turned, falls inside its box.
        x, y = corner[0] * c + corner[1] * s, -corner[0] * s + corner[1] * c
        assert abs(x) <= pads["U4.5"]["hw"] + 1e-9 and abs(y) <= pads["U4.5"]["hh"] + 1e-9
    assert pads["U4.5"]["hw"] == pytest.approx((0.25 * c + 0.4 * s) / 2) and pads["U4.5"]["hw"] > 0.2
    assert (pads["U4.6"]["hw"], pads["U4.6"]["hh"]) == (0.2, 0.2)
    assert (pads["U4.7"]["hw"], pads["U4.7"]["hh"]) == (0.2, 0.125)
    assert (pads["U4.8"]["hw"], pads["U4.8"]["hh"]) == (0.125, 0.2)


def test_describe_leaves_out_footprints_that_share_a_reference(tmp_path):
    from edaloop import describe

    def fp(ref, pads):
        body = "".join(f'(pad "{n}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net {i}))' for n, i in pads)
        return f'(footprint "Lib:{ref}" (at 0 0) (property "Reference" "{ref}") (property "Value" "x") {body})'
    f = tmp_path / "b.kicad_pcb"
    # Stitching vias drawn as footprints, all called GND_VIA, on different nets.
    f.write_text('(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "B") (net 3 "GND") '
                 + fp("J1", [("1", 1), ("2", 3)]) + fp("U1", [("1", 1), ("2", 2), ("3", 3)]) + fp("J2", [("1", 2), ("2", 3)])
                 + fp("GND_VIA", [("1", 3)]) + fp("GND_VIA", [("1", 1)]) + fp("GND_VIA", [("1", 2)]) + ')')
    shared: dict = {}
    parts, nets = describe.read_board(f, shared)
    assert set(parts) == {"J1", "U1", "J2"} and shared == {"GND_VIA": 3}
    assert not any(m.startswith("GND_VIA") for ms in nets.values() for m in ms)


def test_describe_reads_a_board_with_no_schematic(tmp_path):
    from edaloop import describe

    def fp(ref, value, pads):
        body = "".join(f'(pad "{n}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") {f"(net {i})" if i else ""})' for n, i in pads)
        return f'(footprint "Lib:{ref}" (at 0 0) (property "Reference" "{ref}") (property "Value" "{value}") {body})'
    f = tmp_path / "b.kicad_pcb"
    f.write_text('(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "B") (net 3 "GND") '
                 + fp("J1", "in", [("1", 1), ("2", 3)]) + fp("U1", "LNA", [("1", 1), ("2", 2), ("3", 3), ("4", 0), ("3", 3)])
                 + fp("J2", "out", [("1", 2), ("2", 3)]) + ')')
    parts, nets = describe.read_board(f)
    assert parts["U1"] == {"value": "LNA", "footprint": "Lib:U1"}
    # A pad repeated for a thermal paddle counts once, and an empty pad is an open pin.
    assert nets["GND"] == ["J1.2", "U1.3", "J2.2"]
    assert nets["unconnected-(U1-Pad4)"] == ["U1.4"]
    d = describe.describe(f, "x", [900, 1500])
    assert [c[1:] for c in d["chain"]] == [["J1.1", "U1.1"], ["U1.2", "J2.1"]]
    assert d["open_pins"] == ["U1.4"]


def test_describe_reads_a_board_saved_before_kicad_8(tmp_path):
    from edaloop import describe
    # KiCad 6 and 7 keep a footprint's reference and value as fp_text, and KiCad 5 calls the footprint a module. Read as properties
    # only, such a board had no parts, and so seemed to have no connectors.
    f = tmp_path / "b.kicad_pcb"
    f.write_text('(kicad_pcb (version 20211014) (net 0 "") (net 1 "A") (net 2 "GND") '
                 '(footprint "Lib:SMA" (at 0 0) (fp_text reference "J1" (at 0 0)) (fp_text value "SMA" (at 0 0)) '
                 '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A")) (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "GND")))'
                 '(module "Lib:C0402" (at 0 0) (fp_text reference "C1" (at 0 0)) (fp_text value "100nF" (at 0 0)) '
                 '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A")))'
                 ')')
    parts, nets = describe.read_board(f)
    assert parts == {"J1": {"value": "SMA", "footprint": "Lib:SMA"}, "C1": {"value": "100nF", "footprint": "Lib:C0402"}}
    assert nets["A"] == ["J1.1", "C1.1"]


def test_regenerate_with_no_description_doesnt_say_the_board_has_no_rf_path(tmp_path):
    from edaloop import evaluate
    # describe can stop short of a path, as when its search runs out, so no description isn't a board with no RF on it.
    row, = evaluate.regenerate({}, tmp_path / "b.kicad_pcb", None, {}, tmp_path, "b")
    assert row["result"] == "gap" and "no RF path was described" in row["text"] and "board has none" not in row["text"]


def test_chain_oip3_is_unknown_when_a_stage_gives_none():
    stages = [{"loss_db": [[1, 1.0]]}, {"gain_db": [[1, 20.0]], "nf_db": [[1, 1.0]], "oip3_dbm": [[1, 30.0]]}]
    assert checks.friis(stages, 1)["oip3_dbm"] is not None
    stages.append({"gain_db": [[1, 10.0]], "nf_db": [[1, 2.0]]})
    r = checks.friis(stages, 1)
    # Gain and noise still come out; only the figure that can't be known is withheld.
    assert r["oip3_dbm"] is None and r["gain_db"] == 29.0


def _tiny_project(tmp_path, extra=""):
    (tmp_path / "b.kicad_pcb").write_text(PCB)
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\n" + extra)
    return Project(tmp_path)


def test_finish_strips_beside_every_net_the_plane_check_judges(tmp_path):
    from edaloop import ground

    p = _tiny_project(tmp_path, "rf:\n  chains: c.yaml\n")
    (tmp_path / "c.yaml").write_text("chains:\n  - {net: RF1, entry: J1.1, exit: U1.1}\n  - {net: RF2, entry: U1.2, exit: J2.1}\n"
                                     "  - {net: LO_P, entry: U3.1, exit: U4.1}\n")
    bench = {"chain": [["RF1", "J1.1", "U1.1"], ["RF2", "U1.2", "J2.1"]]}
    # The fence follows the description's chain, as rf_layout's fence audit does; the inner pads come off beside every
    # chains-file net too, because rf_layout's plane check judges LO_P and an antipad under it is a plane error.
    assert ground.rf_nets(p, bench) == ({"RF1", "RF2"}, {"RF1", "RF2", "LO_P"})
    assert ground.rf_nets(p, {"chain": []}) == ({"RF1", "RF2", "LO_P"},) * 2
    (tmp_path / "c.yaml").unlink()
    assert ground.rf_nets(p, bench) == ({"RF1", "RF2"},) * 2


def test_finish_stops_rather_than_replace_a_board_changed_after_the_route(tmp_path):
    import json
    import os

    from edaloop import ground, route_classes

    p = _tiny_project(tmp_path)
    (tmp_path / "board_description.yaml").write_text("layout: {}\nchain: []\n")
    work = tmp_path / ".edaloop" / "route_classes"
    work.mkdir(parents=True)
    routed = work / "3_signal.kicad_pcb"
    routed.write_text(PCB + "\n; routed\n")
    record = work / route_classes.SOURCE
    record.write_text(json.dumps({"board_sha256": route_classes.file_sha256(p.board)}))
    # As the route left it, or already the route: nothing would be lost.
    assert not ground.board_changed_since_route(p.board, routed)
    (tmp_path / "b.kicad_pcb").write_text(PCB + "\n; routed\n")
    assert not ground.board_changed_since_route(p.board, routed)
    # Changed by hand after the route (a script that routed what it left, a swapped part): finish says so and stops.
    (tmp_path / "b.kicad_pcb").write_text(PCB + "\n; hand-routed the nets it left\n")
    assert ground.board_changed_since_route(p.board, routed)
    with pytest.raises(ground.FinishRefused, match=r"b.kicad_pcb has changed since `edaloop route --by-class` read it.*"
                                           r"3_signal.kicad_pcb.*edaloop finish --as-is"):
        ground.finish(p)
    assert "hand-routed" in (tmp_path / "b.kicad_pcb").read_text()
    # The board finish wrote, or one it stopped partway through, can be finished again.
    record.write_text(json.dumps({"board_sha256": "x", "finished_sha256": route_classes.file_sha256(p.board)}))
    assert not ground.board_changed_since_route(p.board, routed)
    record.write_text(json.dumps({"board_sha256": "x", "finishing": True}))
    assert not ground.board_changed_since_route(p.board, routed)
    # A route made before the record: the board is changed if it was written after the route.
    record.unlink()
    os.utime(routed, (1_000_000, 1_000_000))
    assert ground.board_changed_since_route(p.board, routed)
    os.utime(p.board, (999_000, 999_000))
    assert not ground.board_changed_since_route(p.board, routed)


def test_no_rails_is_not_a_pass(tmp_path):
    p = _tiny_project(tmp_path, "power:\n  rails: []\n")
    o = checks.power_rails(p)
    assert [f.id for f in o.findings] == ["power:no_rails"] and o.findings[0].severity == "error"
    o = checks.thermal_field(p)
    assert [f.id for f in o.findings] == ["thermal_field:no_rails"]


def test_retries_stop_when_a_long_attempt_gains_nothing():
    from edaloop.route_classes import RETRY_WITHOUT_GAIN_S, keep_retrying

    assert keep_retrying(False, 60)                         # quick board: order is luck, so try again
    assert keep_retrying(True, RETRY_WITHOUT_GAIN_S * 3)    # slow but still gaining
    assert not keep_retrying(False, RETRY_WITHOUT_GAIN_S + 1)


def test_one_unsolved_hop_fails_without_losing_the_others(tmp_path, monkeypatch):
    from edaloop import em_hops, route_classes

    p = _tiny_project(tmp_path, "rf:\n  chains: c.yaml\nem_hops:\n  band_ghz: [1, 2]\n")
    (tmp_path / "c.yaml").write_text("")
    monkeypatch.setattr(route_classes, "_load_chains", lambda path: ([("A", ("U1", "1"), ("U2", "1")), ("B", ("U2", "2"), ("U3", "1"))], 0.36, {}))
    monkeypatch.setattr(em_hops, "run", lambda *a, **k: {
        "A": {"rl_db": 30.0, "il_max_db": 0.1}, "B": {"unsolved": "no field", "digest": "x"}})
    o = checks.em_hops(p)
    assert o.metrics["worst_rl_db"] == 30.0 and o.metrics["unsolved"] == ["B"]
    assert [(f.id, f.severity) for f in o.findings] == [("em_hops:B:unsolved", "error")]


def test_losses_add_along_a_path_and_not_across_paths():
    from edaloop.checks import _hop_loss_table, series_groups

    chains = [("A", ("J1", "1"), ("U1", "1")), ("B", ("U1", "2"), ("J2", "1")), ("C", ("J3", "1"), ("U2", "1")), ("D", ("U2", "2"), ("J4", "1"))]
    assert series_groups(chains) == [["A", "B"], ["C", "D"]]
    hops = {n: {"il_by_ghz": {"1": v}} for n, v in {"A": 0.1, "B": 0.2, "C": 0.1, "D": 0.5}.items()}
    ev = Evidence("em_hops", "pass", "", {}, {"hops": hops, "channels": [["A", "B"], ["C", "D"]]})
    # Four hops on two paths: the worst path's loss, not all four added up.
    assert _hop_loss_table(ev) == [[1000.0, 0.6]]


def test_many_channels_draw_on_their_own_pages():
    from edaloop import schematic as s

    parts = {r: {"value": "x"} for r in ("J1", "U1", "J2", "R1", "J3", "U2", "J4", "R2", "X1")}
    nets = {"A": ["J1.1", "U1.1"], "B": ["U1.2", "J2.1"], "C": ["J3.1", "U2.1"], "D": ["U2.2", "J4.1"], "CTL1": ["U1.3", "R1.1"], "CTL2": ["U2.3", "R2.1"],
            "S1": ["R1.2", "X1.1"], "S2": ["R2.2", "X1.2"], "GND": ["U1.4", "U2.4", "X1.3"]}
    bench = {"name": "t", "parts": parts, "nets": nets, "chain": [["A", "J1.1", "U1.1"], ["B", "U1.2", "J2.1"], ["C", "J3.1", "U2.1"], ["D", "U2.2", "J4.1"]],
             "layout": {"footprints": {r: "L:" + r for r in parts}}, "summary": "s"}
    plan = s.page_plan(bench)
    assert [p["title"] for p in plan] == ["Channel 1", "Channel 2", "Shared"]
    assert plan[0]["refs"] == {"J1", "U1", "J2", "R1"} and plan[2]["refs"] == {"X1"}
    out = s.project_sheets(bench, "t")
    assert list(out["files"]) == ["t.kicad_sch", "t_ch1.kicad_sch", "t_ch2.kicad_sch", "t_shared.kicad_sch"]
    # The board's footprints have to name the page's sheet as well as the symbol, or parity fails.
    assert out["uuids"]["U1"].count("/") == 1 and out["placed"]["U1"]["file"] == "t_ch1.kicad_sch"
    # Every net crosses pages by name, so a net split across two pages has the same global label on each.
    assert 'global_label "S2"' in out["files"]["t_shared.kicad_sch"] and 'global_label "S2"' in out["files"]["t_ch2.kicad_sch"]
    assert '"edaloop:U1"' in out["library"].replace('(symbol "U1"', '"edaloop:U1"')
    bench["layout"]["schematic_pages"] = "one"
    assert s.page_plan(bench) == []


def test_parts_where_paths_meet_are_drawn_once_on_the_shared_page():
    from edaloop import schematic as s

    # Two arms meet at a star resistor R6 and leave through J2, so both paths end R6 -> J2.
    parts = {r: {"value": "x"} for r in ("J1", "U1", "J3", "U2", "R6", "J2", "C1")}
    nets = {"A": ["J1.1", "U1.1"], "B": ["U1.2", "R6.1"], "C": ["J3.1", "U2.1"], "D": ["U2.2", "R6.2"], "OUT": ["R6.3", "J2.1", "C1.1"],
            "GND": ["U1.3", "U2.3", "J1.2", "J2.2", "J3.2", "C1.2"]}
    chain = [["A", "J1.1", "U1.1"], ["B", "U1.2", "R6.1"], ["OUT", "R6.3", "J2.1"],
             ["C", "J3.1", "U2.1"], ["D", "U2.2", "R6.2"], ["OUT", "R6.3", "J2.1"]]
    bench = {"name": "t", "parts": parts, "nets": nets, "chain": chain, "layout": {"footprints": {r: "L:" + r for r in parts}}, "summary": "s"}
    plan = s.page_plan(bench)
    assert [(p["title"], p["refs"]) for p in plan] == [("Channel 1", {"J1", "U1"}), ("Channel 2", {"J3", "U2"}), ("Shared", {"R6", "J2", "C1"})]
    assert plan[0]["chain"] == chain[:2] and plan[0]["note"] == "J1 to R6"
    out = s.project_sheets(bench, "t")
    drawn = [r for text in out["files"].values() for r in parts if f'(property "Reference" "{r}"' in text]
    assert sorted(drawn) == sorted(parts)    # each part once, or KiCad's parity check finds duplicates
    # A channel's row stops at the net into the Shared page, which joins it by name.
    assert 'global_label "B"' in out["files"]["t_ch1.kicad_sch"] and 'global_label "B"' in out["files"]["t_shared.kicad_sch"]


def test_describe_takes_stackup_and_width_from_a_board(tmp_path):
    from edaloop import describe

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "B")
 (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) (layer "d" (type "core") (thickness 0.5) (epsilon_r 3.5) (loss_tangent 0.004))
  (layer "B.Cu" (type "copper") (thickness 0.035))))
 (footprint "L:J" (at 0 0) (property "Reference" "J1") (property "Value" "in") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1)))
 (footprint "L:U" (at 5 0) (property "Reference" "U1") (property "Value" "x") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1))
  (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2)))
 (footprint "L:J" (at 9 0) (property "Reference" "J2") (property "Value" "out") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2)))
 (segment (start 0 0) (end 5 0) (width 0.9) (layer "F.Cu") (net 1)))
""")
    d = describe.describe(f, "x", [1, 2])
    assert d["stackup"] == {"copper_um": [35.0, 35.0], "dielectric_mm": [0.5], "epsilon_r": 3.5, "loss_tangent": 0.004}
    assert d["rf_line_width_mm"] == 0.9 and d["assumed"] == []
    assert "clearance_mm" not in d["layout"]
    # lna915's SAW filter has pads 0.145 mm apart, so its rebuild failed DRC at edaloop's 0.2 mm whatever the placement. The
    # board's project drew it to 0.127 mm: the description carries that, says so, and the built project keeps it.
    from edaloop import boardgen
    f.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {"classes": [{"name": "Default", "clearance": 0.127}]}}))
    d = describe.describe(f, "x", [1, 2])
    assert d["layout"]["clearance_mm"] == 0.127 and any("clearance_mm 0.127 from the board's project" in a for a in d["assumed"])
    assert {c["name"]: c["clearance"] for c in boardgen.project_file(d, "x")["net_settings"]["classes"]} == {"Default": 0.127, "RF": 0.127}
    f.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}}))
    assert "clearance_mm" not in describe.describe(f, "x", [1, 2])["layout"]
    assert boardgen.clearance_problems({"layout": {"clearance_mm": 0}}) and boardgen.clearance_problems({"layout": {"clearance_mm": "0.1"}})
    assert boardgen.clearance_problems({"layout": {"clearance_mm": 0.1}}) == [] and boardgen.clearance_problems({}) == []


def test_describe_says_what_it_assumed(tmp_path):
    from edaloop import describe

    d = describe.describe(_netlist(tmp_path, {"A": ["J1.1", "U1.1"], "B": ["U1.2", "J2.1"], "GND": ["U1.3"]}, {"J1": "i", "U1": "a", "J2": "o"}), "x", [1, 2])
    assert d["assumed"] == ["stackup", "rf_line_width_mm"]


def test_compare_says_when_boards_differ_and_by_how_much(tmp_path):
    from edaloop.compare import compare

    def board(name, end, via, other):
        f = tmp_path / f"{name}.kicad_pcb"
        f.write_text(f"""(kicad_pcb (version 20241229) (net 0 "") (net 1 "RF") (net 2 "{other}")
 (gr_rect (start 0 0) (end 20 {end}) (layer "Edge.Cuts"))
 (footprint "x" (at 0 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1)) (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2)))
 (footprint "x" (at 9 0) (property "Reference" "U2") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1)))
 (segment (start 0 0) (end {end} 0) (width 0.3) (layer "F.Cu") (net 1))
 {via})""")
        return f
    a = board("a", 10, "", "N")
    b = board("b", 14, '(via (at 3 3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))', "RENAMED")
    r = compare(a, b, ["RF"])
    # A renamed net joins the same pads, so it's the same design.
    assert r["same_connections"]
    assert r["difference"]["rf_mm"] == -4.0 and r["difference"]["rf_vias"] == -1 and r["rf_net_changes_mm"] == {"RF": -4.0}
    c = board("c", 10, "", "N")
    c.write_text(c.read_text().replace('(pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2))', ""))
    assert not compare(a, c, ["RF"])["same_connections"]


def test_hops_solve_at_once_and_a_failure_stays_with_its_hop(tmp_path):
    import threading

    from edaloop.em_hops import solve_unique

    entered = threading.Barrier(2, timeout=5)

    def solve(ws):
        # Waits for its partner, so this only finishes if both run at the same time.
        entered.wait()
        if ws.name == "bad":
            raise RuntimeError("no field")
        return (ws, 1.0)
    jobs = {"a": tmp_path / "good", "b": tmp_path / "bad"}
    out = solve_unique(jobs, solve, 2)
    assert out["a"] == (tmp_path / "good", 1.0) and out["b"] == "no field"


def test_a_hop_killed_for_memory_gets_one_more_go_alone(tmp_path):
    from edaloop import em_hops

    tries = {"a": 0, "b": 0, "c": 0}

    def solve(ws):
        tries[ws.name] += 1
        if ws.name == "a" and tries["a"] == 1:
            raise RuntimeError(f"emerge: solver produced no result: the solver was {em_hops.KILLED} (code 137), most likely out of memory")
        if ws.name == "b":
            raise RuntimeError("no field")
        if ws.name == "c":
            raise RuntimeError(f"the solver was {em_hops.KILLED}")
        return (ws, 1.0)
    out = em_hops.solve_unique({k: tmp_path / k for k in tries}, solve, 3)
    assert out["a"] == (tmp_path / "a", 1.0) and tries["a"] == 2
    # Any other failure isn't repeated, and one that fails alone as well says so.
    assert out["b"] == "no field" and tries["b"] == 1
    assert tries["c"] == 2 and out["c"].endswith("(also when run alone)")


@pytest.mark.parametrize("args", [["status"], ["next"], ["checks"]])
def test_every_project_command_starts(tmp_path, monkeypatch, capsys, args):
    # A function-level import in main() once shadowed a module for every other command, and nothing noticed.
    from edaloop import cli

    _tiny_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    code = cli.main(args)
    out = capsys.readouterr()
    assert code in (0, 1) and "Traceback" not in out.err and "UnboundLocalError" not in out.err


def test_plane_voids_go_under_taps_and_not_under_the_path(tmp_path):
    from shapely.geometry import box

    from edaloop import em_hops
    from edaloop.ground import tap_voids

    def pad(ref, n, net, w, h=None):
        return {"ref": ref, "pad": n, "net": net, "x": 5.0, "y": 0.0, "w": w, "h": h or w, "rot": 0}
    pads = [pad("U1", "1", "A", 0.9), pad("L1", "1", "A", 0.9), pad("R1", "1", "A", 0.3), pad("U2", "1", "A", 0.9), pad("L2", "1", "B", 0.9)]
    voids = tap_voids(pads, [["A", "U1.1", "U2.1"]], 0.15, 0.36)
    # Only the wide tap: not the ends of the hop, not a pad no wider than the line, and not another net.
    assert [v["pad"] for v in voids] == ["L1.1"]
    xs = [p[0] for p in voids[0]["pts"]]
    assert max(xs) - min(xs) == pytest.approx(1.2)

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229)
 (zone (net 0) (layer "In1.Cu") (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))
  (polygon (pts (xy 1 1) (xy 2 1) (xy 2 2) (xy 1 2))))
 (zone (net 0) (layer "In2.Cu") (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))
  (polygon (pts (xy 1 1) (xy 2 1) (xy 2 2) (xy 1 2))))
 (zone (net 1) (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 9 0) (xy 9 9)))))
""")
    found = em_hops.plane_voids(Board(f), "In1.Cu")
    assert len(found) == 1 and found[0].area == pytest.approx(1.0)
    entry, leave = pad("U1", "1", "A", 0.5), pad("U2", "1", "A", 0.5)
    entry["x"], leave["x"] = 0.0, 10.0
    def planes(**k):
        shapes = em_hops.cut_shapes("A", [], [], [], [], box(-3, -3, 13, 3), 1, 2, entry, leave, **k)
        return [s["Layer"]["Layer"] for s in shapes if s["$type"] == "Poly"]
    assert planes() == [2]
    hole = box(4, -1, 6, 1)
    # A hole makes the plane more than one piece, and brings in the plane underneath it.
    with_hole = planes(voids=[hole], below=3)
    assert with_hole.count(2) > 1 and with_hole.count(3) == 1


def test_escape_stubs_only_beside_rf_and_only_where_they_fit(tmp_path):
    from edaloop.route_classes import ESCAPE_WIDTH_MM, escape_stubs

    pads = "".join(f'(pad "{i + 1}" smd rect (at -2 {-1 + i * 0.5}) (size 0.8 0.25) (layers "F.Cu") (net "{n}"))'
                   for i, n in enumerate(["A", "RF", "B", "C", "D"]))
    pads += "".join(f'(pad "{i + 6}" smd rect (at 2 {-1 + i * 0.5}) (size 0.8 0.25) (layers "F.Cu") (net "E{i}"))' for i in range(5))
    f = tmp_path / "b.kicad_pcb"
    f.write_text(f'(kicad_pcb (version 20241229) (footprint "x" (at 10 10) (property "Reference" "U1") {pads}))')
    made = escape_stubs(Board(f), ["B"], {"RF"}, 0.1)
    # All signal pins within two pitches of the RF pin on its side, not the far pin and not the other side.
    assert sorted(s["net"] for s in made) == ["A", "B", "C"]
    assert all(s["width"] == ESCAPE_WIDTH_MM and s["end"][0] < s["start"][0] and s["start"][1] == s["end"][1] for s in made)
    # A part with no failed pin is left alone.
    assert escape_stubs(Board(f), ["Z"], {"RF"}, 0.1) == []
    # With no room at any length, there's no stub rather than a short.
    blocked = f.read_text().replace('(footprint "x" (at 10 10)', '(segment (start 7.65 8) (end 7.65 12) (width 0.1) (layer "F.Cu") (net "Q")) (footprint "x" (at 10 10)')
    f.write_text(blocked)
    assert all(abs(s["end"][0] - 7.65) > 0.25 for s in escape_stubs(Board(f), ["B"], {"RF"}, 0.1))


def test_only_stubs_kicad_calls_dangling_are_trimmed():
    from edaloop.route_classes import dangling_stubs

    stubs = [{"net": "A", "start": [0, 0], "end": [2, 0]}, {"net": "B", "start": [0, 1], "end": [2, 1]}, {"net": "C", "start": [0, 2], "end": [2, 2]}]
    def dangling(desc, x, y):
        return {"type": "track_dangling", "items": [{"description": desc, "pos": {"x": x, "y": y}}]}
    drc = {"violations": [dangling("Track [A] on F.Cu, length 2 mm", 0, 0), dangling("Track [B] on F.Cu, length 9 mm", 7, 7),
                          {"type": "clearance", "items": [{"description": "Track [C] on F.Cu", "pos": {"x": 2, "y": 2}}]}]}
    # A's is its own stub. B's dangling track is some other copper, and C's report isn't about dangling at all.
    assert [s["net"] for s in dangling_stubs(drc, stubs)] == ["A"]
    assert dangling_stubs({}, stubs) == []


def test_a_stub_is_cut_back_to_its_last_join(tmp_path):
    from edaloop.route_classes import stub_cut

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229)
 (segment (start 0 0) (end 2 0) (width 0.15) (layer "F.Cu") (net "A"))
 (segment (start 1.2 0) (end 5 5) (width 0.2) (layer "F.Cu") (net "A"))
 (segment (start 0 1) (end 2 1) (width 0.15) (layer "F.Cu") (net "B"))
 (segment (start 0 1) (end 0 9) (width 0.2) (layer "F.Cu") (net "B"))
 (segment (start 0 2) (end 2 2) (width 0.15) (layer "F.Cu") (net "C"))
 (via (at 2 2) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "C")))
""")
    b = Board(f)
    assert stub_cut(b, {"net": "A", "start": [0, 0], "end": [2, 0]}) == [1.2, 0.0]   # the tail past the join goes
    assert stub_cut(b, {"net": "B", "start": [0, 1], "end": [2, 1]}) is None         # left the pad another way: nothing to keep
    assert stub_cut(b, {"net": "C", "start": [0, 2], "end": [2, 2]}) == [2.0, 2.0]   # in use to its end


def test_describe_lists_nets_that_look_like_supplies():
    from edaloop.describe import likely_rails

    nets = {"RF1": ["J1.1", "C1.1"], "GND": ["C2.2", "C3.2", "U1.9"], "VBULK": ["C2.1", "U1.1"], "+5V": ["U1.2", "U2.2"],
            "SCL": ["U1.3", "U2.3"], "SEEN": ["C3.1", "U2.4"], "LONE": ["C9.1"]}
    # A capacitor to ground or a supply's name makes a rail. RF nets, signals and rails already known don't count.
    assert likely_rails(nets, [["RF1", "J1.1", "C1.1"]], ["SEEN"]) == ["+5V", "VBULK"]


def test_tidy_finds_short_tails_but_leaves_rf_alone(tmp_path):
    from edaloop.route_classes import dangling_tails

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229)
 (segment (start 1 1) (end 1 1.05) (width 0.2) (layer "F.Cu") (net "A"))
 (segment (start 2 2) (end 4 2) (width 0.3) (layer "F.Cu") (net "RF")))
""")
    def item(desc, x, y):
        return {"type": "track_dangling", "items": [{"description": desc, "pos": {"x": x, "y": y}}]}
    drc = {"violations": [item("Track [A] on F.Cu, length 0.0500 mm", 1, 1), item("Track [RF] on F.Cu, length 2.0000 mm", 2, 2)]}
    assert dangling_tails(drc, Board(f), {"RF"}) == [{"net": "A", "start": [1.0, 1.0], "end": [1.0, 1.05]}]


def test_part_heat_follows_each_load_to_the_part_using_it():
    from edaloop.thermal import heated_parts, part_heat

    def pad(name, net, x=0.0):
        return {"name": name, "net": net, "x": x, "y": 0.0, "hw": 0.2, "hh": 0.2, "layers": [0]}
    pads = [pad("R1.1", "VDD"), pad("R1.2", "BIAS"), pad("L1.1", "BIAS"), pad("L1.2", "OUT"), pad("U2.6", "OUT", 1.0), pad("U2.2", "GND", 3.0), pad("C2.1", "OUT"),
            pad("C5.1", "BIAS"), pad("C5.2", "GND"), pad("RT1.1", "VDD"), pad("RT1.2", "GND"), pad("R3.1", "VDD"), pad("R3.2", "B2"), pad("U3.1", "B2", 9.0), pad("U3.2", "GND", 9.0)]
    # The same 58 mA listed on the supply and on the bias it feeds is one current, not two.
    rails = [{"net": "VDD", "loads": {"R1.1": 0.058, "R3.1": 0.06, "RT1.1": 0.002}}, {"net": "BIAS", "loads": {"L1.1": 0.058}}]
    heat = part_heat(pads, rails, 5.0)
    assert heat["U2"]["watts"] == pytest.approx(0.29) and heat["U3"]["watts"] == pytest.approx(0.3)
    # A divider that reaches no active part dissipates in itself. It doesn't vanish.
    assert heat["RT1"]["watts"] == pytest.approx(0.01)
    assert set(heat) == {"U2", "U3", "RT1"}
    # A person's number wins, and 0 leaves a part out.
    given = part_heat(pads, rails, 5.0, {"U2": 0.18, "RT1": 0})
    assert given["U2"] == {"amps": None, "watts": 0.18, "source": "given"} and "RT1" not in given
    box = heated_parts(pads, {"U2": heat["U2"]})[0]
    assert box["name"] == "U2" and box["x"] == pytest.approx(2.0) and box["hw"] == pytest.approx(1.2)
    with pytest.raises(ValueError):
        heated_parts(pads, {"U9": heat["U2"]})


def test_part_heat_charges_each_rail_its_volts_a_regulator_its_drop_and_not_current_that_leaves():
    from edaloop.thermal import part_heat

    def pad(name, net):
        return {"name": name, "net": net, "x": 0.0, "y": 0.0, "hw": 0.2, "hh": 0.2, "layers": [0]}
    # 6 V in. U1, an LDO, makes 3.3 V for U2's 100 mA, taking 2 mA more itself. L5 is a bias-T choke feeding 50 mA out
    # through J1 to an active antenna.
    pads = [pad("U1.1", "VIN"), pad("U1.2", "V3"), pad("U1.3", "GND"), pad("U2.1", "V3"), pad("U2.2", "GND"),
            pad("L5.1", "VIN"), pad("L5.2", "ANT"), pad("J1.1", "ANT"), pad("J1.2", "GND")]
    rails = [{"net": "VIN", "source": "J2.1", "loads": {"U1.1": 0.102, "L5.1": 0.05}},
             {"net": "V3", "source": "U1.2", "volts": 3.3, "loads": {"U2.1": 0.1}}]
    heat = part_heat(pads, rails, 6.0)
    assert heat["U2"]["watts"] == pytest.approx(0.33)                     # at its rail's 3.3 V, not the input's 6 V
    assert heat["U1"]["watts"] == pytest.approx(2.7 * 0.1 + 0.002 * 6)    # its drop, plus its own 2 mA
    assert heat["J1"] == {"amps": 0.05, "watts": 0.0, "source": "leaves the board"}
    assert "L5" not in heat
    # 0.612 W in all, where charging every load the supply's 6 V made it 1.512 W.
    assert sum(h["watts"] for h in heat.values()) == pytest.approx(0.612)
    # A rail that gives no volts is charged the supply's, as before.
    rails[1].pop("volts")
    assert part_heat(pads, rails, 6.0)["U2"]["watts"] == pytest.approx(0.6)


def test_no_supply_voltage_is_said_out_loud(tmp_path, monkeypatch):
    from edaloop import thermal

    p = _tiny_project(tmp_path, "power:\n  rails:\n  - {net: RF, source: x.1, loads: {y.1: 0.1}}\nthermal: {}\n")
    outcome = {"hotspot": {"rise_c": 1.0, "layer": "F.Cu", "x": 0, "y": 0}, "converged": True, "energy_error_pct": 0.0, "rails": [], "backend": "cpu", "device": "t", "grid": [1, 1, 1], "timing": {"total_s": 0.1}}
    calls = []
    monkeypatch.setattr(thermal, "fill_copy", lambda board, out: board)
    monkeypatch.setattr(thermal, "export_problem", lambda *a, **k: {"pads": [], "parts": []})
    monkeypatch.setattr(thermal, "run_field", lambda problem, work, *a, **k: (calls.append(problem), outcome)[1])
    o = checks.thermal_field(p)
    assert [f.id for f in o.findings] == ["thermal_field:no_part_heat"] and len(calls) == 1 and "part_rise_c" not in o.metrics


def test_rf_path_to_a_radio_through_a_matching_inductor(tmp_path):
    from edaloop import describe

    parts = {"X1": "2.4GHz", "L2": "3.3nH", "C9": "1pF", "C7": "1.2pF", "U1": "ESP32", "JP1": "header"}
    nets = {"N1": ["X1.FP", "L2.1", "C9.1"], "LNA": ["C7.1", "U1.2", "L2.2"], "D": ["U1.3", "JP1.1"], "E": ["U1.4", "JP1.2"], "GND": ["C9.2", "C7.2", "U1.1"]}
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [2400, 2500])
    assert [c[1:] for c in d["chain"]] == [["X1.FP", "L2.1"], ["L2.2", "U1.2"]]
    # The matching inductor's far side is the RF path, not a supply it hangs from.
    assert d["project"]["rails"] == []


def test_a_header_is_not_an_rf_port(tmp_path):
    from edaloop import describe

    # The X parts here are a USB connector and a crystal. Neither says it's RF, and JP isn't a J.
    parts = {"X1": "USB TYPE C", "X2": "12MHz", "JP1": "header", "U1": "MCU"}
    nets = {"D": ["X1.1", "U1.1"], "C": ["X2.1", "U1.2"], "P": ["JP1.1", "U1.3"]}
    with pytest.raises(describe.DescribeError):
        describe.describe(_netlist(tmp_path, nets, parts), "x", [1, 2])


def test_eagle_reading_and_repair(tmp_path):
    from edaloop import evaluate

    f = tmp_path / "b.brd"
    f.write_text("""<eagle><drawing><board><designrules><param name="mdWireWire" value="6mil"/><param name="msWidth" value="0.2mm"/></designrules>
    <signals><signal name="A"><contactref element="U1" pad="1"/><contactref element="R1" pad="2"/><wire layer="1"/><wire layer="16"/><wire layer="21"/><via/></signal>
    <signal name="B"><contactref element="U1" pad="2"/></signal></signals></board></drawing></eagle>""")
    e = evaluate.read_eagle(f)
    assert e["groups"] == [frozenset({"U1.1", "R1.2"})] and e["tracks"] == 2 and e["vias"] == 1 and e["copper_layers"] == 2
    assert evaluate.to_mm(e["rules"]["mdWireWire"], 0) == pytest.approx(0.1524) and evaluate.to_mm("bad", 0.2) == 0.2
    pcb = '(kicad_pcb (layers\n\t\t(0 "F.Cu" signal)\n\t\t(4 "In1.Cu" signal)\n\t\t(6 "In2.Cu" signal)\n\t\t(2 "B.Cu" signal)\n) (setup\n) (gr_line (layer "UNDEFINED")) (segment (layer "In2.Cu")))'
    fixed = evaluate.repair(pcb, {"copper_um": [35, 35], "dielectric_mm": [1.5], "epsilon_r": 4.5})
    assert '"UNDEFINED"' not in fixed and '"In1.Cu" signal' not in fixed and '"In2.Cu" signal' in fixed and "(setup (stackup" in fixed
    stack, guessed = evaluate.stack_for({"known": {"copper_um": [70, 70]}, "assumed": {"dielectric_mm": [1.5]}}, 2)
    assert stack["copper_um"] == [70, 70] and "copper_um" not in guessed and "dielectric_mm" in guessed


def test_every_sample_is_pinned():
    from edaloop import evaluate

    samples = evaluate.load_samples()
    assert len(samples) == 20
    for name, s in samples.items():
        assert re.fullmatch(r"[0-9a-f]{40}", s["commit"]), name
        assert s["file"].endswith((".brd", ".kicad_pcb")), name
        # An Eagle sample states its RF path. A native KiCad one may have none verified yet, which must read as info and never as "no RF path".
        assert "rf_path" in s["known"] or s["file"].endswith(".kicad_pcb"), name
        assert s.get("licence") or s.get("owner", "adafruit") == "adafruit", name


def test_import_score_knows_kicads_reference_renames(tmp_path):
    from edaloop import evaluate

    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229) (net 0 "") (net 1 "V")
 (footprint "L:A" (at 0 0) (property "Reference" "VBAT0") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1)))
 (footprint "L:B" (at 5 0) (property "Reference" "U1") (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1))))""")
    rows = evaluate.import_score(f, {"groups": [frozenset({"VBAT.1", "U1.2"})], "tracks": 0, "vias": 0, "elements": {"VBAT", "U1"}})
    assert [r["result"] for r in rows] == ["pass", "pass"]


def test_import_nets_leaves_out_footprints_that_share_a_reference_on_both_sides(tmp_path):
    from edaloop import evaluate

    # LimeRFE draws its stitching and transition vias as footprints all called GND_VIA or TRANS_VIA. describe.read_board leaves
    # those out, so the released file's reading must too, or every net one of them sits on reads as changed by the upgrade.
    f = tmp_path / "b.kicad_pcb"
    f.write_text("""(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "B")
 (footprint "L:R" (at 0 0) (property "Reference" "R1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A"))
  (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2 "B")))
 (footprint "L:C" (at 5 0) (property "Reference" "C1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A"))
  (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 2 "B")))
 (footprint "L:V" (at 9 0) (property "Reference" "TRANS_VIA") (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "A")))
 (footprint "L:V" (at 9 5) (property "Reference" "TRANS_VIA") (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 2 "B"))))""")
    facts = evaluate.read_kicad(f)
    assert sorted(map(sorted, facts["groups"])) == [["C1.1", "R1.1"], ["C1.2", "R1.2"]] and facts["shared"] == {"TRANS_VIA": 2}
    rows = evaluate.import_score(f, facts)
    assert [r["result"] for r in rows] == ["pass", "pass"] and "TRANS_VIA x2" in rows[1]["text"]


def test_an_eagle_hole_keeps_no_copper_ring():
    from edaloop import evaluate

    # KiCad's importer widens an Eagle <hole> of 0.65 mm by twice rlMinPadTop (10 mil) to 1.158 mm. A plated pad keeps its size.
    pcb = """(footprint "USB"
		(pad "" np_thru_hole circle
			(at -2.89 -2.47 180)
			(size 1.158 1.158)
			(drill 0.65)
			(layers "*.Cu" "*.Mask")
		)
		(pad "3" thru_hole circle
			(at -2.54 0 180)
			(size 1.778 1.778)
			(drill 1)
			(layers "*.Cu" "*.Mask")
		)
	)"""
    fixed, _ = evaluate.eagle_holes(pcb)
    assert "(size 0.65 0.65)" in fixed and "(size 1.158 1.158)" not in fixed and "(size 1.778 1.778)" in fixed
    tree = parse_sexpr(fixed)
    assert [x[0] for x in tree if isinstance(x, list)] == ["pad", "pad"]


def test_drc_names_both_items_so_copper_on_no_net_counts_apart(tmp_path, monkeypatch):
    from edaloop import evaluate

    p = make(tmp_path)
    report = {"kicad_version": "10", "unconnected_items": [], "schematic_parity": [], "violations": [
        {"type": "clearance", "severity": "error", "description": "Clearance violation",
         "items": [{"description": "Pad GND@1 [GND] of X1 on F.Cu"}, {"description": "Polygon [<no net>] of X1 on F.Cu"}]},
        {"type": "clearance", "severity": "error", "description": "Clearance violation",
         "items": [{"description": "Track [A] on F.Cu"}, {"description": "Track [B] on F.Cu"}]}]}

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def drc(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(report))
        return Done()
    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": "kicad-cli"})
    monkeypatch.setattr(toolchain, "run", drc)
    ev = checks.run_check(p, "drc")
    assert "Track [A] on F.Cu and Track [B] on F.Cu" in ev.findings[1]["message"]
    rows = {r["item"]: r for r in evaluate.drc_rows(ev)}
    assert rows["known.drc"]["result"] == "gap" and rows["known.drc"]["text"].startswith("1 rule errors") and "and 1 more from footprint copper" in rows["known.drc"]["text"]


def test_a_rebuilt_board_is_judged_on_its_finished_drc():
    from edaloop import evaluate

    no_net = {"id": "drc:shorting_items", "message": "Items shorting two nets - Polygon [<no net>] of X1 on F.Cu and Pad 1 [GND] of X1", "severity": "error"}
    ev = Evidence("drc", "fail", "", {}, {"unconnected": 0}, [no_net])
    row = evaluate.regen_connects(ev, True)
    assert row["result"] == "pass" and row["text"].startswith("0 opens, 0 errors and 1 more")
    ev.findings.append({"id": "drc:clearance", "message": "Clearance violation - Track [A] and Track [B]", "severity": "error"})
    assert evaluate.regen_connects(ev, True)["result"] == "gap"
    # No evidence, or a check that crashed, is never read as a whole board.
    assert evaluate.regen_connects(None, True)["result"] == "gap"
    assert evaluate.regen_connects(Evidence("drc", "error", "RuntimeError: x", {}), True)["result"] == "gap"


def test_a_rebuild_takes_only_the_loads_a_sample_states():
    """lna915's described VCC rail has ten loads marked REQUIRED, which stopped its rebuild before placing anything. The rebuild
    takes the rails samples.yaml states, as the checks level does, and otherwise none, and says power isn't judged; it never
    fills in a load."""
    from edaloop import evaluate
    d = {"chain": [["A", "J1.1", "J2.1"]], "layout": {"footprints": {"J1": "x:SMA"}},
         "project": {"eps_eff": 3.25, "rails": [{"net": "VCC", "source": "L1.2", "loads": {"U1.1": "REQUIRED", "U1.2": "REQUIRED"}}]}}
    bench, rows = evaluate.regen_bench({"known": {}}, d, {"copper_um": [35, 35]})
    assert bench["project"]["rails"] == [] and bench["project"]["eps_eff"] == 3.25 and bench["layout"]["unlisted_pads"] == "open"
    assert d["project"]["rails"][0]["loads"]["U1.1"] == "REQUIRED"
    assert [r["result"] for r in rows] == ["info"] and "power isn't judged" in rows[0]["text"] and "VCC (2 loads unstated)" in rows[0]["text"]
    stated = [{"net": "VCC", "source": "L1.2", "loads": {"U1.1": 0.01}}]
    bench, rows = evaluate.regen_bench({"known": {"rails": stated}}, d, {})
    assert bench["project"]["rails"] == stated and rows[0]["result"] == "info"
    bench, rows = evaluate.regen_bench({}, {**d, "project": {"rails": []}}, {})
    assert rows == [] and bench["project"]["rails"] == []


def test_a_missing_rule_pack_says_where_to_set_it(tmp_path):
    p = make(tmp_path, f"rules: {{pack: {tmp_path / 'gone'}}}\n")
    ev = checks.run_check(p, "rules")
    assert ev.status == "error" and "ToolMissing" in ev.summary and "rule_pack" in ev.summary


def test_a_hop_on_the_bottom_layer_is_referenced_to_the_plane_above_it():
    from types import SimpleNamespace as T

    from edaloop import em_hops

    four = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    end = {"front": False, "back": True, "drill": 0.0}
    on_back = [T(kind="segment", layer="B.Cu")]
    assert em_hops.hop_layers("A", [T(kind="segment", layer="F.Cu")], (end, end), four, {}) == ("F.Cu", "In1.Cu", "In2.Cu", False)
    # The mirror of the top's reference is an assumption, and says so. A stated one isn't.
    assert em_hops.hop_layers("A", on_back, (end, end), four, {}) == ("B.Cu", "In2.Cu", "In1.Cu", True)
    assert em_hops.hop_layers("A", on_back, (end, end), four, {"bottom_reference_layer": "In1.Cu"}) == ("B.Cu", "In1.Cu", "F.Cu", False)
    assert em_hops.hop_layers("A", on_back, (end, end), ["F.Cu", "B.Cu"], {}) == ("B.Cu", "F.Cu", None, True)
    # Pads abutting with no track still say which side they're on.
    assert em_hops.hop_layers("A", [], (end, end), four, {})[0] == "B.Cu"
    # A hop with a via of its own is planned elsewhere. One that changes layer without one goes through a drilled pad, which isn't drawn.
    with pytest.raises(ValueError, match="plan_via_hop"):
        em_hops.hop_layers("A", [*on_back, T(kind="via", layer="F.Cu")], (end, end), four, {})
    with pytest.raises(em_hops.OffLayer, match="no via of its own"):
        em_hops.hop_layers("A", [*on_back, T(kind="segment", layer="F.Cu")], (end, end), four, {})
    with pytest.raises(em_hops.OffLayer, match="In1.Cu"):
        em_hops.hop_layers("A", [T(kind="segment", layer="In1.Cu")], (end, end), four, {})
    assert em_hops.on_layer(end, "B.Cu") and not em_hops.on_layer(end, "F.Cu") and em_hops.on_layer({"drill": 0.3}, "F.Cu")


def test_hop_ground_vias_are_drawn_on_the_stackups_via_layer():
    from shapely.geometry import box

    from edaloop import em_hops

    tech = {"Stackup": {"Layers": [{"Name": "F.Cu", "Kind": "Conductor"}, {"Name": "d", "Kind": "Dielectric"}, {"Name": "B.Cu", "Kind": "Conductor"},
                                   {"Name": "Via F.Cu-B.Cu", "Kind": "Via", "DrawingLayers": [{"Layer": -12, "Datatype": 0}], "SpanFromLayer": "F.Cu", "SpanToLayer": "B.Cu"}]}}
    assert em_hops.via_layer(tech, "B.Cu", "F.Cu") == -12
    tech["Stackup"]["Layers"][-1]["SpanToLayer"] = "F.Cu"
    with pytest.raises(em_hops.OffLayer):
        em_hops.via_layer(tech, "F.Cu", "B.Cu")
    entry = {"ref": "U1", "pad": "1", "net": "A", "x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5, "rot": 0}
    leave = {**entry, "ref": "U2", "x": 10.0}
    # A via on a layer no via entry claims is inert in the solver, so the hop would be solved with no ground vias at all.
    with pytest.raises(ValueError):
        em_hops.cut_shapes("A", [], [], [], [(5.0, 1.0)], box(-3, -3, 13, 3), -4, -6, entry, leave)
    shapes = em_hops.cut_shapes("A", [], [], [], [(5.0, 1.0)], box(-3, -3, 13, 3), -4, -6, entry, leave, vias_on=-12)
    assert [s["Layer"]["Layer"] for s in shapes if s["$type"] == "Via"] == [-12]


_FOUR = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
_FOUR_KEYS = {"F.Cu": -2, "In1.Cu": -6, "In2.Cu": -5, "B.Cu": -4}


def _four_tech(*spans):
    layers = []
    for name in _FOUR:
        layers += [{"Name": name, "Kind": "Conductor", "DrawingLayers": [{"Layer": _FOUR_KEYS[name], "Datatype": 0}]}, {"Name": "d", "Kind": "Dielectric"}]
    for i, (a, b) in enumerate(spans or [("F.Cu", "B.Cu")]):
        layers.append({"Name": f"Via {a}-{b}", "Kind": "Via", "DrawingLayers": [{"Layer": -11 - i, "Datatype": 0}], "SpanFromLayer": a, "SpanToLayer": b})
    return {"Stackup": {"Layers": layers}}


def _via_hop(tmp_path, via_layers='"F.Cu" "B.Cu"', flags="(remove_unused_layers yes) (keep_end_layers yes)", far="B.Cu"):
    """A line on F.Cu that drops through a via at x = 5 to run on `far` to a part on the back, as the board file and board facts give it."""
    f = tmp_path / "b.kicad_pcb"
    f.write_text(f"""(kicad_pcb (version 20241229)
 (segment (start 0 0) (end 5 0) (width 0.36) (layer "F.Cu") (net "A"))
 (via (at 5 0) (size 0.6) (drill 0.3) (layers {via_layers}) {flags} (net "A"))
 (segment (start 5 0) (end 10 0) (width 0.36) (layer "{far}") (net "A"))
 (via (at 5 1.2) (size 0.61) (drill 0.254) (layers "F.Cu" "B.Cu") (net "GND"))
 (zone (net "GND") (layer "In2.Cu") (connect_pads yes (clearance 0.25)) (polygon (pts (xy 0 0) (xy 9 0) (xy 9 9)))))
""")
    board = Board(f)
    entry = {"ref": "U1", "pad": "1", "net": "A", "x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5, "rot": 0, "front": True, "back": False, "drill": 0.0}
    leave = {**entry, "ref": "U2", "x": 10.0, "front": far != "B.Cu", "back": far == "B.Cu"}
    return board, (entry, leave)


def test_a_hop_through_a_via_is_planned_on_both_layers_with_each_ones_own_plane(tmp_path):
    from shapely.geometry import Point, box

    from edaloop import em_hops

    board, ends = _via_hop(tmp_path)
    vias = em_hops.signal_vias(board, "A")
    assert vias == [{"x": 5.0, "y": 0.0, "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "type": "through",
                     "remove_unused": True, "keep_end": True, "padstack": False}]
    assert em_hops.zone_clearances(board) == {"In2.Cu": 0.25}
    window = box(-3, -3, 13, 3)
    # In1.Cu's fill has its own hole round the via, which is measured. In2.Cu has no fill to measure, so its antipad is the pour's clearance
    # past the hole, the via having no ring there, and says it's assumed.
    fills = {"In1.Cu": window.difference(Point(5, 0).buffer(0.55))}
    tracks = [t for t in board.tracks if t.net == "A"]
    plan = em_hops.plan_via_hop(tracks, ends, _FOUR, {}, vias, _four_tech(), fills, [(5.0, 1.2)], em_hops.zone_clearances(board), 2.5)
    assert plan["signals"] == ["F.Cu", "B.Cu"] and plan["ports"] == ("F.Cu", "B.Cu")
    assert plan["references"] == {"F.Cu": ["In1.Cu"], "B.Cu": ["In2.Cu"]} and plan["planes"] == ["In1.Cu", "In2.Cu"] and plan["passed"] == []
    v = plan["vias"][0]
    assert v["span"] == _FOUR and v["drawn_on"] == -11 and v["joined"] == ["F.Cu", "B.Cu"] and v["pads_on"] == ["F.Cu", "B.Cu"]
    assert v["antipad_mm"] == {"In1.Cu": pytest.approx(0.55, abs=1e-3), "In2.Cu": pytest.approx(0.15 + 0.25)}
    assert v["antipad_measured"] == {"In1.Cu": True, "In2.Cu": False} and v["return_moves"] and v["return_via_mm"] == pytest.approx(1.2)
    assert len(plan["assumed"]) == 2 and "mirror" in plan["assumed"][0] and "antipad on In2.Cu" in plan["assumed"][1]
    # Stated planes are no assumption.
    stated = em_hops.plan_via_hop(tracks, ends, _FOUR, {"bottom_reference_layer": "In2.Cu"}, vias, _four_tech(),
                                  {**fills, "In2.Cu": fills["In1.Cu"]}, [(5.0, 1.2)], {}, 2.5)
    assert stated["assumed"] == []

    shapes = em_hops.cut_via_hop("A", tracks, list(ends), {}, [(5.0, 1.2)], window, plan, _FOUR_KEYS, *ends, {}, -11)
    def on(kind, net=None):
        return sorted({s["Layer"]["Layer"] for s in shapes if s["$type"] == kind and (net is None or s.get("Net") == net)})
    # The track on each signal layer, the via's rings where KiCad keeps them, and a whole plane on each reference, flagged nowhere else.
    assert on("Path") == [-4, -2] and on("Poly", "A") == [-4, -2] and on("Poly", "GND") == [-6, -5]
    signal = [s for s in shapes if s["$type"] == "Via" and s["Net"] == "A"]
    assert len(signal) == 1 and signal[0]["Layer"]["Layer"] == -11 and signal[0]["DrillSize"] == 300000 and signal[0]["PadSize"] == 600000
    assert [s["Layer"]["Layer"] for s in shapes if s["$type"] == "Via" and s["Net"] == "GND"] == [-11]
    assert {s["Text"]: s["Layer"]["Layer"] for s in shapes if s["$type"] == "Label"} == {"1": -2, "2": -4}
    # Each plane's antipad is cut round the barrel, and the rest of the window is plane.
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    for key, r in ((-6, 0.55), (-5, 0.4)):
        plane = unary_union([Polygon([(s["Xy"][i] / 1e6, -s["Xy"][i + 1] / 1e6) for i in range(0, len(s["Xy"]), 2)])
                             for s in shapes if s["$type"] == "Poly" and s["Net"] == "GND" and s["Layer"]["Layer"] == key])
        assert not plane.contains(Point(5, 0)) and plane.distance(Point(5, 0)) == pytest.approx(r, rel=0.01)
        assert plane.area == pytest.approx(window.area - math.pi * r * r, rel=1e-3)


def test_a_via_keeps_its_rings_on_every_layer_unless_told_not_to(tmp_path):
    from shapely.geometry import box

    from edaloop import em_hops

    board, ends = _via_hop(tmp_path, flags="")
    vias = em_hops.signal_vias(board, "A")
    plan = em_hops.plan_via_hop([t for t in board.tracks if t.net == "A"], ends, _FOUR, {}, vias, _four_tech(), {}, [(5.0, 1.2)], {}, 2.5)
    v = plan["vias"][0]
    # An unused ring stays on the inner layers, and the antipad clears it, by the net class clearance as no pour states one on In1.Cu.
    assert v["pads_on"] == _FOUR and v["antipad_mm"]["In1.Cu"] == pytest.approx(0.3 + 0.2)
    shapes = em_hops.cut_via_hop("A", board.tracks, list(ends), {}, [(5.0, 1.2)], box(-3, -3, 13, 3), plan, _FOUR_KEYS, *ends, {}, -11)
    assert sorted({s["Layer"]["Layer"] for s in shapes if s["$type"] == "Poly" and s["Net"] == "A"}) == [-6, -5, -4, -2]


def test_a_hop_to_an_inner_layer_keeps_the_through_vias_stub(tmp_path):
    from edaloop import em_hops

    board, ends = _via_hop(tmp_path, far="In2.Cu")
    tracks = [t for t in board.tracks if t.net == "A"]
    # A through via used to reach In2.Cu leaves a stub to B.Cu. Its barrel is drawn to B.Cu and B.Cu's own ground copper is in the model.
    ends[1]["front"] = ends[1]["back"] = False
    ends[1]["drill"] = 0.8
    plan = em_hops.plan_via_hop(tracks, ends, _FOUR, {}, em_hops.signal_vias(board, "A"), _four_tech(), {}, [], {}, 2.5)
    assert plan["signals"] == ["F.Cu", "In2.Cu"] and plan["ports"] == ("F.Cu", "In2.Cu")
    assert plan["references"] == {"F.Cu": ["In1.Cu"], "In2.Cu": ["In1.Cu"]} and plan["passed"] == ["B.Cu"]
    assert plan["vias"][0]["span"] == _FOUR and not plan["vias"][0]["return_moves"]
    assert any("inner layers either side" in a for a in plan["assumed"])
    stated = em_hops.plan_via_hop(tracks, ends, _FOUR, {"inner_reference_layers": {"In2.Cu": ["In1.Cu"]}}, em_hops.signal_vias(board, "A"),
                                  _four_tech(), {}, [], {}, 2.5)
    assert not any("inner" in a for a in stated["assumed"])
    # A blind via is drawn to its own span when the stackup has an entry of exactly that span.
    board, ends = _via_hop(tmp_path, via_layers='"F.Cu" "In2.Cu"', far="In2.Cu")
    ends[1].update(front=False, back=False, drill=0.8)
    plan = em_hops.plan_via_hop([t for t in board.tracks if t.net == "A"], ends, _FOUR, {}, em_hops.signal_vias(board, "A"),
                                _four_tech(("F.Cu", "B.Cu"), ("F.Cu", "In2.Cu")), {}, [], {}, 2.5)
    assert plan["vias"][0]["span"] == _FOUR[:3] and plan["vias"][0]["drawn_on"] == -12 and plan["passed"] == []


def test_a_hop_through_a_via_is_refused_where_the_model_cant_hold_it(tmp_path):
    from shapely.geometry import box

    from edaloop import em_hops

    board, ends = _via_hop(tmp_path)
    tracks = [t for t in board.tracks if t.net == "A"]
    vias = em_hops.signal_vias(board, "A")

    def plan(**k):
        args = {"names": _FOUR, "cfg": {}, "vias": vias, "tech": _four_tech(), "fills": {}, "ground_vias": [(5.0, 1.2)], "clearances": {}, "reach_mm": 2.5}
        args.update(k)
        return em_hops.plan_via_hop(tracks, ends, **args)
    plan()
    # The return current changes plane at the via, so with no ground via near it the model has no path for it.
    with pytest.raises(em_hops.OffLayer, match="no ground via within 2.5 mm"):
        plan(ground_vias=[])
    with pytest.raises(em_hops.OffLayer, match="nearest is 4.00 mm"):
        plan(ground_vias=[(5.0, 4.0)])
    # A fill that runs over the via would short it.
    with pytest.raises(em_hops.OffLayer, match="ground fill on In1.Cu reaches"):
        plan(fills={"In1.Cu": box(-3, -3, 13, 3)})
    # No entry of the via's span: a through entry would draw a blind via's barrel too long.
    with pytest.raises(em_hops.OffLayer, match="no via entry from F.Cu to In1.Cu"):
        plan(vias=[{**vias[0], "layers": ["F.Cu", "In1.Cu"]}])
    with pytest.raises(em_hops.OffLayer, match="padstack"):
        plan(vias=[{**vias[0], "padstack": True}])
    # On two layers the bottom's plane is the top layer, which carries the hop.
    with pytest.raises(em_hops.OffLayer, match="carries the hop's own copper"):
        plan(names=["F.Cu", "B.Cu"])
    with pytest.raises(em_hops.OffLayer, match="In3.Cu"):
        plan(cfg={"bottom_reference_layer": "In3.Cu"})


def test_a_hops_assumptions_are_in_its_findings(tmp_path, monkeypatch):
    from edaloop import em_hops, route_classes

    p = _tiny_project(tmp_path, "rf:\n  chains: c.yaml\nem_hops:\n  band_ghz: [1, 2]\n")
    (tmp_path / "c.yaml").write_text("")
    monkeypatch.setattr(route_classes, "_load_chains", lambda path: ([("A", ("U1", "1"), ("U2", "1")), ("B", ("U2", "2"), ("U3", "1"))], 0.36, {}))
    monkeypatch.setattr(em_hops, "run", lambda *a, **k: {"A": {"rl_db": 30.0, "il_max_db": 0.1, "assumed": ["the antipad is 0.8 mm"]},
                                                         "B": {"rl_db": 18.0, "il_max_db": 0.1, "assumed": ["the plane is In2.Cu"]}})
    found = {f.id: f for f in checks.em_hops(p).findings}
    assert found["em_hops:A:assumed"].severity == "warning" and "antipad is 0.8 mm" in found["em_hops:A:assumed"].message
    assert "the plane is In2.Cu" in found["em_hops:B:return_loss"].message


def test_still_air_depends_on_the_board():
    from edaloop.thermal import still_air_h

    small, large = still_air_h(0.54, 168e-6), still_air_h(0.53, 1110e-6)
    # Balance: the average rise is the power over both faces' area and the coefficient.
    for air, w, a in ((small, 0.54, 168e-6), (large, 0.53, 1110e-6)):
        assert air["average_rise_c"] == pytest.approx(w / (2 * a * air["h_w_m2k"]), rel=0.02)
        assert air["h_w_m2k"] == pytest.approx(air["convection"] + air["radiation"], abs=0.02)
    # A small hot plate sheds heat faster per area than a large cool one, and radiation grows with temperature.
    assert small["h_w_m2k"] > large["h_w_m2k"] > 10 and small["radiation"] > large["radiation"]
    # Nearly no heat still radiates, at about 5.4 W/m2K near room temperature.
    assert 5.0 < still_air_h(1e-4, 1e-3)["radiation"] < 6.0


def test_a_port_follows_the_track_off_a_land():
    from types import SimpleNamespace as NS

    from edaloop.em_hops import leaving_direction

    pad = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0, "rot": 0}
    chord = (0.7071, 0.7071)
    # The far end is off at 45 degrees, but this track leaves straight along x.
    assert leaving_direction(pad, [NS(start=(0.0, 0.0), end=(3.0, 0.0))], chord) == (1.0, 0.0)
    assert leaving_direction(pad, [NS(start=(3.0, 0.0), end=(0.0, 0.0))], chord) == (1.0, 0.0)
    # A track that agrees with the line, or none at all, leaves the port on the line.
    assert leaving_direction(pad, [NS(start=(0.0, 0.0), end=(2.0, 2.0))], (0.70711, 0.70711)) == (0.70711, 0.70711)
    assert leaving_direction(pad, [], chord) == chord
    # With a tap on the land, two tracks leave it. The hop follows the one heading for its far end, whichever the file lists first.
    tap, line = NS(start=(0.0, 0.0), end=(0.0, -3.0)), NS(start=(0.0, 0.0), end=(2.0, 2.0))
    assert leaving_direction(pad, [tap, line], (0.6, 0.8)) == pytest.approx((0.70711, 0.70711), abs=1e-4)
    assert leaving_direction(pad, [line, tap], (0.6, 0.8)) == pytest.approx((0.70711, 0.70711), abs=1e-4)


def test_a_port_sits_on_a_track_that_leaves_a_wide_land_off_centre():
    from types import SimpleNamespace as NS

    from edaloop import em_hops

    # A connector land 1.5 mm wide, with the track drawn out of it a third of a millimetre off its centre line.
    pad = {"x": 0.0, "y": 0.0, "w": 1.5, "h": 1.6, "rot": 0}
    track = NS(start=(0.333, -0.333), end=(1.4, -0.333), width=0.29)
    at = em_hops.land_edge(pad, (1.0, 0.0), [track])
    assert at[0] == pytest.approx(0.755) and at[1] == pytest.approx(-0.333)
    # A track on the centre line keeps the port where it always was.
    assert em_hops.land_edge(pad, (1.0, 0.0), [NS(start=(0.0, 0.0), end=(1.4, 0.0), width=0.29)]) == pytest.approx((0.755, 0.0))


def test_a_hop_reading_as_open_is_flagged(tmp_path, monkeypatch):
    from edaloop import em_hops, route_classes

    p = _tiny_project(tmp_path, "rf:\n  chains: c.yaml\nem_hops:\n  band_ghz: [1, 2]\n")
    (tmp_path / "c.yaml").write_text("")
    monkeypatch.setattr(route_classes, "_load_chains", lambda path: ([("A", ("U1", "1"), ("U2", "1"))], 0.36, {}))
    monkeypatch.setattr(em_hops, "run", lambda *a, **k: {"A": {"rl_db": 0.0, "il_max_db": 66.9}})
    assert [f.id for f in checks.em_hops(p).findings][0] == "em_hops:A:open"


def _mech_facts():
    def pad(ref, n, net, x, y, w=1.0, h=1.0, drill=0.0, back=False):
        return {"ref": ref, "pad": n, "net": net, "x": x, "y": y, "w": w, "h": h, "rot": 0.0, "drill": drill, "back": back, "front": True}
    return {"outline": [0.0, 0.0, 40.0, 20.0],
            "courtyards": [{"ref": r, "rot": 0.0, "back": False, "value": ""} for r in ("U1", "J1", "J2", "C1", "H1", "FID1", "R9")] ,
            "pads": [pad("U1", "1", "A", 18, 9), pad("U1", "2", "GND", 22, 11), pad("J1", "1", "A", 1.5, 10), pad("J1", "2", "GND", 3, 10),
                     pad("J2", "1", "B", 20, 16, drill=0.8), pad("J2", "2", "GND", 20, 14, drill=0.8), pad("C1", "1", "A", 30, 5), pad("C1", "2", "GND", 31, 5),
                     pad("H1", "1", "", 4, 4, 3.2, 3.2, drill=3.2), pad("FID1", "1", "", 35, 15), pad("R9", "1", "VIN", 28, 15), pad("R9", "2", "A", 29, 15, back=True)]}


def test_mechanical_reads_what_the_board_needs():
    from edaloop import mechanical as m

    f = _mech_facts()
    parts = m.part_boxes(f, {"U1": 2.4})
    refs = {p["ref"]: p for p in parts}
    # A mounting hole and a fiducial have no body to clear, and a given height beats the rough one.
    assert "H1" not in refs and "FID1" not in refs and refs["U1"]["tall"] == 2.4 and refs["U1"]["height_given"] and not refs["C1"]["height_given"]
    assert [(h["ref"], h["d"]) for h in m.holes(f)] == [("H1", 3.2)]
    edges = m.edge_openings(parts, f["outline"])
    assert [(e["ref"], e["side"]) for e in edges] == [("J1", "left")]
    lids = m.lid_openings(parts, edges)
    assert [o["ref"] for o in lids] == ["J2"]
    # A drilled or underside pad meets a pin from below, and a top-side pad from above. A pad that isn't there is named.
    found, missing = m.probes(f, [{"net": "B", "source": "J2.1", "loads": {"C1.1": 0.1, "R9.2": 0.1, "Z9.1": 0.1}}])
    assert [(x["pad"], x["from"]) for x in found] == [("J2.1", "below"), ("C1.1", "above"), ("R9.2", "below"), ("J2.2", "below")] and missing == ["Z9.1"]
    # Pegs press near each corner, on clear ground.
    corners = m.press_points(parts, f["outline"])
    assert len(corners) == 4
    for x, y in corners:
        assert all(abs(p["x"] - x) > m._extent(p)[0] or abs(p["y"] - y) > m._extent(p)[1] for p in parts if not p["back"])


def test_mechanical_fit_problems_are_named():
    from edaloop import mechanical as m

    mounts = [{"ref": "H1", "x": 0.5, "y": 10, "d": 3.2}, {"ref": "H2", "x": 20, "y": 10, "d": 3.2}]
    under = [{"ref": "U9", "x": 20, "y": 10, "w": 2, "h": 2, "rot": 0, "back": True}, {"ref": "U8", "x": 30, "y": 10, "w": 2, "h": 2, "rot": 0, "back": True}]
    problems = m.check_fit(under, mounts, [0, 0, 40, 20])
    assert any("H1" in x and "off the board" in x for x in problems) and any("U9" in x for x in problems) and not any("U8" in x for x in problems)


def test_mechanical_scad_uses_the_board_frame():
    from edaloop import mechanical as m

    f = _mech_facts()
    parts = m.part_boxes(f)
    text = m.scad_text("t", f["outline"], 1.6, parts, m.holes(f), m.edge_openings(parts, f["outline"]), [], [], True)
    # Board y runs down and OpenSCAD's runs up, so a hole 4 mm from the top edge of a 20 mm board sits at y 16.
    assert "holes = [[4.0, 16.0, 3.2]]" in text and "board = [40.0, 20.0];" in text and 'part = "assembly"' in text
    for name in ("module test_mount", "module case_bottom", "module case_top"):
        assert name in text


def test_a_mesh_with_a_hole_is_not_closed(tmp_path):
    from edaloop import mechanical as m

    v = {"a": "0 0 0", "b": "1 0 0", "c": "0 1 0", "d": "0 0 1"}
    def stl(faces):
        return "solid x\n" + "".join(f"facet normal 0 0 1\nouter loop\nvertex {v[p]}\nvertex {v[q]}\nvertex {v[r]}\nendloop\nendfacet\n" for p, q, r in faces) + "endsolid x\n"
    tet = [("a", "c", "b"), ("a", "b", "d"), ("b", "c", "d"), ("c", "a", "d")]
    f = tmp_path / "s.stl"
    f.write_text(stl(tet))
    assert m.closed_solid(f) == (True, 4)
    f.write_text(stl(tet[:3]))
    assert m.closed_solid(f)[0] is False


def test_fritzing_part_round_trip_and_agreement(tmp_path):
    from edaloop import fritzing as f

    parts = [{"ref": "U1", "x": 5.0, "y": 5.0, "w": 2.0, "h": 2.0, "rot": 0.0, "back": False}]
    pins = [{"pad": "J1.1", "net": "VIN", "x": 1.0, "y": 2.0, "w": 1.0, "h": 1.0}, {"pad": "J1.2", "net": "GND", "x": 3.54, "y": 2.0, "w": 1.0, "h": 1.0}]
    path = f.write_part("demo", [0.0, 0.0, 10.0, 8.0], parts, pins, tmp_path)
    back = f.read_part(path)
    assert back["title"] == "demo" and [c["name"] for c in back["connectors"]] == ["VIN", "GND"]
    assert back["size_mm"] == [10.0, 8.0] and back["pads"]["connector1"] == pytest.approx([3.54, 2.0], abs=0.01)
    # Pin names survive KiCad's marks and common spellings, and a pin the board lacks is named.
    nets = {"~{RESET}": [], "UNK3V3": [], "GND": [], "3.3V": [], "CS_5V": [], "unconnected-(U1-Pad3)": []}
    part = {"connectors": [{"name": "RST"}, {"name": "RESET"}, {"name": "3V"}, {"name": "GND"}, {"name": "SDA"}, {"name": "CS"}]}
    agree = f.pin_agreement(part, nets)
    assert agree["found"] == 4 and agree["missing"] == ["RST", "SDA"]
    # Pads agree whatever way round the part was drawn, and a wrong layout doesn't.
    board = [[10.0, 10.0], [12.54, 10.0], [15.08, 10.0]]
    assert f.pad_agreement([[0.0, 0.0], [0.0, 2.54], [0.0, 5.08]], board)["share"] == 1.0
    assert f.pad_agreement([[0.0, 0.0], [7.0, 7.0], [20.0, 1.0]], board)["share"] < 0.5


def test_withdrawn_waiver_makes_evidence_stale(tmp_path):
    p = make(tmp_path, "waivers:\n  - {match: 'project_files:*', any_reading: true, by: Pat, reason: reviewed}\n")
    p.cfg["gate"] = ["project_files"]
    ev = checks.run_check(p, "project_files")
    assert ev.status == "pass" and ev.findings
    assert checks.withdrawn_waivers(p, ev) == []
    assert checks.gate_state(p)[0]["state"] == "pass"
    p.cfg["waivers"] = []
    assert checks.withdrawn_waivers(p, ev)
    row = checks.gate_state(p)[0]
    assert row["state"] == "stale" and "no longer in edaloop.yaml" in row["summary"]
    assert not controller.status(p)["ready_to_release"]
    assert controller.next_action(p)["action"] == "run_check"


def test_impedance_section_names_the_pad_it_sits_on(tmp_path, monkeypatch):
    class Fake:
        def __init__(self, path):
            pass

        def all_pads(self):
            return [{"name": "L1.2", "net": "OUT", "x": 13.0, "y": 29.86}, {"name": "J1.1", "net": "ANT", "x": 13.0, "y": 30.0}]

    monkeypatch.setattr(checks, "Board", Fake)
    p = make(tmp_path)
    assert checks._pad_land(p, "OUT", 13000, -30115.7) == ", on the land of L1.2"
    assert checks._pad_land(p, "OUT", 20000, -30115.7) == ""


def test_impedance_section_from_a_long_pads_edge_is_on_that_pad(tmp_path, monkeypatch):
    """operacake: circuitRF put a 15.9 ohm section 'from (65210, -149125) um', the far edge of PA1's 4.19 mm edge-launch
    pad, 2.095 mm from its centre. That's the pad, and the finding must say so."""
    class Fake:
        def __init__(self, path):
            pass

        def all_pads(self):
            return [{"name": "C5.2", "net": "RF", "x": 66.9666, "y": 149.125, "hw": 0.254, "hh": 0.2794},
                    {"name": "PA1.1", "net": "RF", "x": 63.115, "y": 149.125, "hw": 2.095, "hh": 0.89}]

    monkeypatch.setattr(checks, "Board", Fake)
    p = make(tmp_path)
    assert checks._pad_land(p, "RF", 65210, -149125) == ", on the land of PA1.1"
    # Off the pad's end by more than rounding, and more than 1 mm from any centre: on no pad.
    assert checks._pad_land(p, "RF", 65400, -149125) == ""


def test_solver_refusal_is_said_first_not_cut_off_mid_word():
    """operacake's em_hops: the summary showed 'rder elements (EMerge.ElementOrder: 1), which move...', the start of the
    log's last 800 characters, and the reason the solver wrote nothing was cut off the end."""
    log = ("[0] Meshing (EMerge)\n" + "x" * 2000 + "\nwarning: python reached 9.7 GB\nRefused: EMerge was stopped while solving: it "
           "reached 10.8 GB, this machine's memory limit for a solver (10.8 GB). Nothing was written. The problem is larger than this machine "
           "can solve without swapping; in order of effect: first-order elements\n")
    lead = checks._solver_refusal(log)
    assert lead.startswith("Refused: EMerge was stopped while solving: it reached 10.8 GB") and "Nothing was written" in lead
    assert lead.endswith("Log: ")
    assert checks._solver_refusal("[0] Meshing\nTraceback: boom\n") == ""


def test_released_kicad_file_is_read_before_any_upgrade(tmp_path):
    from edaloop import evaluate

    f = tmp_path / "old.kicad_pcb"
    f.write_text("""(kicad_pcb (version 4)
  (layers (0 F.Cu signal) (31 B.Cu signal) (44 Edge.Cuts user))
  (setup (trace_clearance 0.1524) (trace_min 0.2) (edge_clearance 0.1))
  (net 0 "") (net 1 GND) (net 2 RF)
  (net_class Default "x" (clearance 0.127) (trace_width 0.1524))
  (module a (layer F.Cu) (fp_text reference P1 (at 0 0) (layer F.SilkS))
    (pad 1 smd rect (at 0 0) (size 1 1) (layers F.Cu) (net 2 RF)))
  (module b (layer F.Cu) (fp_text reference C1 (at 0 0) (layer F.SilkS))
    (pad 1 smd rect (at 0 0) (size 1 1) (layers F.Cu) (net 2 RF))
    (pad 2 smd rect (at 0 0) (size 1 1) (layers F.Cu) (net 1 GND)))
  (segment (start 0 0) (end 1 0) (width 0.2) (layer F.Cu) (net 2))
  (via (at 1 0) (size 0.6) (drill 0.3) (layers F.Cu B.Cu) (net 2)))
""")
    facts = evaluate.read_kicad(f)
    assert facts["tracks"] == 1 and facts["vias"] == 1 and facts["copper_layers"] == 2
    assert facts["groups"] == [frozenset({"P1.1", "C1.1"})] and facts["elements"] == {"P1", "C1"}
    assert facts["rules"] == {"clearance": 0.127, "width": 0.1524, "edge": 0.1}


def test_an_evaluation_fetches_a_projects_custom_rules_when_it_has_them(tmp_path, monkeypatch):
    import io
    import urllib.error

    from edaloop import evaluate
    asked = []

    def urlopen(url, timeout=None):
        asked.append(url.rsplit("/", 1)[-1])
        if url.endswith(".kicad_dru") and "norules" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return io.BytesIO(b"(version 1)")
    monkeypatch.setattr(evaluate, "CACHE", tmp_path)
    monkeypatch.setattr(evaluate.urllib.request, "urlopen", urlopen)
    sample = {"owner": "o", "repo": "r", "commit": "c", "file": "hw/VNA.kicad_pcb", "project": "hw/VNA.kicad_pro"}
    board = evaluate.fetch(sample)
    assert board.with_suffix(".kicad_dru").read_bytes() == b"(version 1)" and "VNA.kicad_dru" in asked
    # A project with none is recorded as having none, not refetched, and is no error.
    other = evaluate.fetch({**sample, "repo": "norules"})
    assert not other.with_suffix(".kicad_dru").exists() and other.with_name("board.kicad_dru.absent").exists()
    asked.clear()
    evaluate.fetch({**sample, "repo": "norules"})
    assert asked == []


def test_eval_keeps_the_description_it_judged(tmp_path, monkeypatch):
    import yaml

    from edaloop import evaluate
    d = {"name": "x", "chain": [["RF", "J1.1", "J2.1"]], "layout": {"axis": "x"}}
    for name, value in {"fetch": lambda s: tmp_path / "x.kicad_pcb", "read_kicad": lambda s: {"copper_layers": 2},
                        "copy_kicad_board": lambda sample, source, eagle, out, name: out.mkdir(parents=True) or out / "x.kicad_pcb", "import_score": lambda *a: [],
                        "describe_score": lambda *a: ([], d), "fritzing_score": lambda *a: []}.items():
        monkeypatch.setattr(evaluate, name, value)
    sample = {"title": "t", "class": "c", "product": "p"}
    assert not [r for r in evaluate.evaluate_one("s", sample, tmp_path / "work", "describe")["rows"] if r["item"] == "crash"]
    assert yaml.safe_load((tmp_path / "work" / "s" / "description.yaml").read_text()) == d


def test_unstated_rf_path_reads_as_info_not_as_none(tmp_path, monkeypatch):
    from edaloop import evaluate

    def refuse(*a, **k):
        raise evaluate.described.DescribeError("too many routes")

    monkeypatch.setattr(evaluate.described, "describe", refuse)
    rows, d = evaluate.describe_score({"known": {"band_mhz": [1, 2]}}, tmp_path, "x")
    assert rows[0]["result"] == "info" and d is None
    rows, _ = evaluate.describe_score({"known": {"rf_path": ["J1", "J2"]}}, tmp_path, "x")
    assert rows[0]["result"] == "gap"
    rows, _ = evaluate.describe_score({"known": {"rf_path": None}}, tmp_path, "x")
    assert rows[0]["result"] == "pass"


def test_an_evaluation_passes_a_samples_chains_hint_and_reports_each_path_apart(tmp_path, monkeypatch):
    from edaloop import evaluate
    asked = {}

    def describe(board, name, band, pairs=None):
        asked["pairs"] = pairs
        return {"chain": [["a", "J1.1", "U1.1"], ["b", "U1.2", "J3.1"], ["c", "J2.1", "C1.1"], ["d", "C1.2", "J4.1"]],
                "assumed": ["chains: J1 to J3 is the most direct route, as there were too many routes to try every one", "stackup"]}

    monkeypatch.setattr(evaluate.described, "describe", describe)
    rows, d = evaluate.describe_score({"known": {"band_mhz": [1, 2], "chains_hint": [["J3", "J1"], ["J2", "J4"]]}}, tmp_path, "x")
    assert asked["pairs"] == [["J3", "J1"], ["J2", "J4"]] and rows[0]["result"] == "info"
    # Two paths, not one path running J1 to J3 and on to J4, and what the search had to settle for is said.
    assert "J1 > U1 > J3; J2 > C1 > J4" in rows[0]["text"] and "most direct route" in rows[0]["text"] and "stackup" not in rows[0]["text"]


def _track(net, a, b, width=0.3, layer="F.Cu", kind="segment"):
    from types import SimpleNamespace
    return SimpleNamespace(net=net, start=a, end=b, width=width, layer=layer, kind=kind)


def _pad(ref, pad, net, x, y, w=0.6, h=0.6):
    return {"ref": ref, "pad": pad, "net": net, "x": x, "y": y, "w": w, "h": h, "rot": 0.0, "front": True, "back": False}


def test_makers_ground_patterns_and_fence_pitch():
    from edaloop import rf_rules

    assert rf_rules.land_pattern("PSA4-5043+")["pins"] == {"2": 2, "4": 2}
    assert rf_rules.land_pattern("RLM-63-2W+")["under"]
    assert rf_rules.land_pattern("0603HP-12N") is None and rf_rules.land_pattern(None) is None
    assert rf_rules.fence_pitch(1.2) == pytest.approx(1.778)          # 70 mil holds through C-band
    assert rf_rules.fence_pitch(10.0) < 1.0                            # and a higher band tightens it


def test_a_footprints_own_plated_ground_holes_count_as_ground_vias():
    # KiCad's TT1224 PL-258 footprint carries the maker's vias under the body as GND pads with a drill. Once ground stopped
    # stacking its own vias on them, the audit read the rows as empty.
    from edaloop import rf_rules
    pads = [_pad("U1", "1", "IN", 0.0, 0.0), _pad("U1", "6", "GND", 0.0, 2.0), _pad("U1", "3", "OUT", 2.0, 0.0), _pad("U1", "4", "GND", 2.0, 2.0)]
    parts = {"U1": {"mpn": "RLM-63-2W+"}}
    metrics, _ = rf_rules.audit([], {"pads": pads}, [], [], parts, (1.0, 2.0), "In1.Cu", {}, 4)
    assert any("between pads 1 and 6" in s for s in metrics["ground_pattern_short"])
    holes = [{**_pad("U1", "2", "GND", 0.0, 1.0), "drill": 0.3}, {**_pad("U1", "2", "GND", 2.0, 1.0), "drill": 0.3}]
    metrics, _ = rf_rules.audit([], {"pads": pads + holes}, [], [], parts, (1.0, 2.0), "In1.Cu", {}, 4)
    assert not any("row under the body" in s for s in metrics["ground_pattern_short"])
    # An unplated hole has no net and reaches nothing.
    npth = [{**h, "net": ""} for h in holes]
    metrics, _ = rf_rules.audit([], {"pads": pads + npth}, [], [], parts, (1.0, 2.0), "In1.Cu", {}, 4)
    assert any("between pads 1 and 6" in s for s in metrics["ground_pattern_short"])


def test_a_real_capacitor_has_inductance():
    from edaloop import rf_rules

    assert rf_rules.capacitance_f("4.7pF") == pytest.approx(4.7e-12) and rf_rules.capacitance_f("100nF") == pytest.approx(1e-7)
    assert rf_rules.capacitance_f("1uF") == pytest.approx(1e-6) and rf_rules.capacitance_f("0R") is None and rf_rules.capacitance_f(None) is None
    # An ideal 20 pF would look like a better block across C-band, but with a chip's inductance it's above its resonance there.
    assert rf_rules.srf_ghz(4.7e-12, 0.35) == pytest.approx(3.92, abs=0.02)
    assert rf_rules.series_cap(20e-12, 0.35, 4.2e9) > 6
    assert abs(rf_rules.series_cap(4.7e-12, 0.35, 4.2e9)) < 1.5
    assert rf_rules.series_rl_db(0.0) > 100 and rf_rules.series_rl_db(50.0) < 10


def test_fence_gaps_are_judged_at_two_pitches_and_count_ground_pads():
    from edaloop import rf_rules

    line = _track("RF", (0.0, 0.0), (10.0, 0.0))
    via = lambda x, y: _track("GND", (x, y), (x, y), 0.6, kind="via")
    both_sides = [via(x, s * 0.9) for x in (2.0, 4.0, 6.0, 8.0) for s in (1, -1)]
    assert rf_rules.fence_gaps([line, *both_sides], [], {"RF"}, 1.778, 1.5) == []
    # One side bare: a single 10 mm gap there, and none on the other.
    one_side = [via(x, 0.9) for x in (2.0, 4.0, 6.0, 8.0)]
    gaps = rf_rules.fence_gaps([line, *one_side], [], {"RF"}, 1.778, 1.5)
    assert [(g["side"], g["length_mm"]) for g in gaps] == [(-1, 10.0)]
    # A ground pad beside the line ties the ground down as a via does.
    pads = [_pad("U9", str(i), "GND", x, -1.0, 0.6, 0.6) for i, x in enumerate((2.0, 4.0, 6.0, 8.0))]
    assert rf_rules.fence_gaps([line, *one_side], pads, {"RF"}, 1.778, 1.5) == []
    # A gap under two pitches isn't one, and a via further off than the band doesn't count.
    assert rf_rules.fence_gaps([line, via(3.3, 0.9), via(6.6, 0.9), via(3.3, -0.9), via(6.6, -0.9)], [], {"RF"}, 1.778, 1.5) == []
    far = [via(x, s * 3.0) for x in (2.0, 4.0, 6.0, 8.0) for s in (1, -1)]
    assert len(rf_rules.fence_gaps([line, *far], [], {"RF"}, 1.778, 1.5)) == 2


def test_fence_holes_catch_short_hops_and_skip_courtyards():
    from edaloop import rf_rules

    hop = _track("RF", (0.0, 0.0), (3.0, 0.0))          # shorter than two pitches, so the gap test can't see it
    assert rf_rules.fence_gaps([hop], [], {"RF"}, 1.778, 1.5) == []
    holes = rf_rules.fence_holes([hop], [], [], {"RF"}, 1.778, 0.58)
    assert sorted(h["side"] for h in holes) == [-1, 1]
    # A part's courtyard over the fence line is the part's business.
    yard = {"ref": "U1", "x1": -1.0, "y1": -2.0, "x2": 4.0, "y2": 2.0, "back": False}
    assert rf_rules.fence_holes([hop], [], [yard], {"RF"}, 1.778, 0.58) == []
    vias = [_track("GND", (x, s * 0.9), (x, s * 0.9), 0.6, kind="via") for x in (0.5, 2.5) for s in (1, -1)]
    assert rf_rules.fence_holes([hop, *vias], [], [], {"RF"}, 1.778, 0.58) == []


def test_fill_closes_the_fence_where_a_via_is_legal_and_reports_the_rest():
    from types import SimpleNamespace

    from edaloop import ground, rf_rules

    def filled(extra_tracks, field_tracks):
        line = _track("RF", (2.0, 5.0), (14.0, 5.0))
        board = SimpleNamespace(tracks=[line, *extra_tracks])
        facts = {"pads": [], "courtyards": [], "outline": [0.0, 0.0, 16.0, 10.0]}
        field = ground.Field(facts, [((2.0, 5.0), (14.0, 5.0), 0.15), *field_tracks], [], [])
        placed = []
        added = ground.fill_fence(field, board, facts, {"RF"}, 1.778, placed)
        extra = [(x, y, ground.RADIUS) for x, y in placed]
        left = rf_rules.fence_gaps(board.tracks, [], {"RF"}, 1.778, 1.5, extra) + rf_rules.fence_holes(board.tracks, [], [], {"RF"}, 1.778, 0.58, extra)
        return added, placed, left

    # A bare line: every gap and hole closes, and each via sits where it was judged legal.
    added, placed, left = filled([], [])
    assert added == len(placed) > 0 and left == []
    # Another net beside one side leaves no legal site there at any distance inside the band. That stretch stays open and is
    # reported, as the project's method says: fill what can be filled, then move copper where a fill can't reach.
    blocker = _track("SIG", (6.0, 4.0), (10.0, 4.0), 0.2)
    added, placed, left = filled([blocker], [((6.0, 4.0), (10.0, 4.0), 0.1)])
    assert left and {g["side"] for g in left} == {-1}
    assert all(5.0 <= g["at"][0] <= 11.0 for g in left)
    assert all(ground._seg_gap((x, y), (6.0, 4.0), (10.0, 4.0)) >= ground.RADIUS + ground.CLEAR + 0.1 for x, y in placed)

def test_parallel_run_and_top_layer_run():
    from edaloop import rf_rules

    rf = _track("RF", (0.0, 0.0), (10.0, 0.0))
    beside = _track("DATA", (1.0, 0.6), (6.0, 0.6), 0.15)
    away = _track("OTHER", (1.0, 5.0), (6.0, 5.0), 0.15)
    inner = _track("INNER", (1.0, 0.6), (6.0, 0.6), 0.15, "In2.Cu")
    crossing = _track("CROSS", (5.0, -3.0), (5.0, 3.0), 0.15)
    runs = rf_rules.parallel_runs([rf, beside, away, inner, crossing], {"RF"}, 1.0)
    assert runs == {("DATA", "RF"): pytest.approx(5.0)}
    join = [_track("V", (0.0, 0.0), (3.0, 0.0)), _track("V", (3.0, 0.0), (5.0, 0.0)), _track("V", (9.0, 0.0), (10.0, 0.0)), _track("V", (0.0, 1.0), (9.0, 1.0), layer="In2.Cu")]
    assert rf_rules.longest_top_run(join, "V") == (6.0, 5.0)


def test_audit_finds_what_drc_cannot(tmp_path):
    from edaloop import rf_rules

    pads = [_pad("J1", "1", "A", 0.0, 0.0), _pad("U1", "1", "A", 10.0, 0.0), _pad("U1", "2", "GND", 10.0, 1.0), _pad("U1", "3", "OUT", 12.0, 1.0), _pad("U1", "4", "GND", 12.0, 0.0),
            _pad("L1", "1", "A", 5.0, 6.0), _pad("L1", "2", "BIAS", 5.0, 8.0), _pad("C1", "1", "BIAS", 5.0, 18.0), _pad("C1", "2", "GND", 5.0, 19.0),
            _pad("C2", "1", "BIAS", 6.0, 8.5), _pad("C2", "2", "GND", 6.0, 9.5)]
    facts = {"pads": pads, "courtyards": [{"ref": "C1", "value": "3.3pF"}, {"ref": "C2", "value": "100nF"}]}
    tracks = [_track("A", (0.0, 0.0), (10.0, 0.0)), _track("V", (4.0, 7.0), (6.0, 7.0)), _track("V", (11.0, -1.0), (11.0, 2.0), layer="In2.Cu")]
    rails = [{"net": "V"}]
    parts = {"U1": {"value": "limiter", "mpn": "RLM-63-2W+"}}
    metrics, found = rf_rules.audit(tracks, facts, [("A", "J1.1", "U1.1")], rails, parts, (1.0, 2.0), "In1.Cu", {"A": {"coverage": 0.67, "at": [1.0, 2.0]}}, 4)
    ids = {f[0]: f[2] for f in found}
    assert ids["rf_layout:plane:A"] == "error"
    assert "rf_layout:pad_gap:L1" in ids and "rf_layout:limiter:U1" in ids and "rf_layout:tap:L1.1" in ids
    assert "rf_layout:bypass_far:L1" in ids and "rf_layout:bypass_order:L1" in ids
    assert "rf_layout:ground_pattern" in ids and metrics["ground_pattern_short"]
    fenced = [_track("GND", (x, s * 0.9), (x, s * 0.9), 0.6, kind="via") for x in (0.0, 1.0) for s in (1, -1)]
    clean, none = rf_rules.audit([_track("A", (0.0, 0.0), (1.0, 0.0)), *fenced], {"pads": [_pad("J1", "1", "A", 0.0, 0.0), _pad("J2", "1", "A", 1.0, 0.0)]}, [("A", "J1.1", "J2.1")], [], {}, (1.0, 2.0), "In1.Cu", {"A": {"coverage": 1.0, "at": [0, 0]}}, 4)
    assert none == [] and clean["plane_coverage_min"] == 1.0


def test_a_shunt_inductor_to_ground_has_no_bypass_to_check():
    from edaloop import rf_rules

    pads = [_pad("J1", "1", "A", 0, 0), _pad("J2", "1", "A", 9, 0), _pad("L1", "1", "A", 4, 0.5), _pad("L1", "2", "GND", 4, 2), _pad("C1", "1", "VDD", 20, 20), _pad("C1", "2", "GND", 20, 21)]
    metrics, found = rf_rules.audit([], {"pads": pads, "courtyards": [{"ref": "C1", "value": "3.3pF"}]}, [("A", "J1.1", "J2.1")], [], {}, (1.0, 2.0), "In1.Cu", {}, 4)
    assert metrics["bypass"] == {} and not [f for f in found if "bypass" in f[0]]


def test_filters_tied_at_a_node_are_named():
    from edaloop import rf_rules

    pads = [_pad("FL1", "1", "SUM", 0, 0), _pad("FL2", "1", "SUM", 1, 0), _pad("FL3", "1", "SUM", 2, 0), _pad("J1", "1", "SUM", 3, 0)]
    _, found = rf_rules.audit([], {"pads": pads}, [("SUM", "J1.1", "FL1.1")], [], {}, (1.0, 2.0), "In1.Cu", {}, 4)
    assert any(f[0] == "rf_layout:tee:SUM" for f in found)


def test_maker_patterns_only_ground_real_ground_pads():
    from edaloop import ground

    pads = [_pad("U2", "1", "RFIN", 0, 0), _pad("U2", "2", "GND", 1, 0), _pad("U2", "3", "RFOUT", 2, 0), _pad("U2", "4", "GND", 3, 0),
            _pad("U1", "1", "A", 0, 5), _pad("U1", "6", "GND", 2, 5), _pad("U1", "3", "GND", 0, 7), _pad("U1", "4", "B", 2, 7)]
    bench = {"parts": {"U2": {"mpn": "PSA4-5043+"}, "U1": {"mpn": "RLM-63-2W+"}}}
    got = ground.maker_patterns(bench, {"pads": pads}, {"per_pad": {"U2.4": 3}})
    assert got["counts"]["U2.2"] == 2 and got["counts"]["U2.4"] == 3     # the description wins
    assert "U2.1" not in got["counts"] and got["counts"]["U1.6"] == 2
    where = [at for name, at in got["under"]]
    assert (2.0, 0.0) in where and (1.0, 5.0) in where                    # a limiter's row runs between RF and ground pads


def test_layer_costs_reach_the_router():
    assert route_classes_args(["F.Cu", "In2.Cu"], {"F.Cu": 6.0}) == ["--layers", "F.Cu", "In2.Cu", "--layer-costs", "6.0", "1.0"]
    assert route_classes_args(["F.Cu"], None) == ["--layers", "F.Cu"] and route_classes_args([], {"F.Cu": 6.0}) == []


def route_classes_args(layers, costs):
    from edaloop import route_classes
    return route_classes._layer_args(layers, costs)


def test_rf_path_script_ships_with_edaloop(tmp_path):
    import subprocess
    import sys

    board = tmp_path / "b.kicad_pcb"
    board.write_text("""(kicad_pcb (version 20240108) (generator test)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "RF")
  (footprint "a" (layer "F.Cu") (at 0 0)
    (property "Reference" "J1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "RF")))
  (footprint "b" (layer "F.Cu") (at 10 0)
    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "RF")))
  (segment (start 0 0) (end 12 0) (width 0.3) (layer "F.Cu") (net "RF"))
  (via (at 12 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "RF")))
""")
    chains = tmp_path / "chains.yaml"
    chains.write_text('chains:\n  - {net: RF, entry: J1.1, exit: U1.1}\n')
    scripts = Path(checks.__file__).with_name("scripts")
    out = subprocess.run([sys.executable, "-c", checks._RF_PATH_DRIVER, str(scripts), str(board), str(chains)], capture_output=True, text=True, check=True)
    row = json.loads(out.stdout)[0]
    assert row["floor"] == pytest.approx(10.0) and row["routed"] == pytest.approx(12.0) and row["vias"] == 1 and row["off"] == 0.0
    assert "skills" not in str(scripts)


def test_kicad6_board_keeps_its_geometry_in_the_older_syntax(tmp_path):
    from edaloop import export_kicad6

    board = tmp_path / "new.kicad_pcb"
    board.write_text("""(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (net 0 "") (net 1 "RF")
  (segment (start 0 0) (end 12 0) (width 0.3) (layer "F.Cu") (net "RF") (uuid "11111111-2222-3333-4444-555555555555"))
  (via (at 12 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "RF") (uuid "11111111-2222-3333-4444-666666666666")))
""")
    out = tmp_path / "old.kicad_pcb"
    export_kicad6.convert_pcb(str(board), str(out))
    text = out.read_text()
    assert "generator_version" not in text and "(uuid" not in text and "tstamp" in text
    before, after = export_kicad6.pcb_geometry(str(board)), export_kicad6.pcb_geometry(str(out))
    assert sum(before.values()) == sum(after.values()) == 2


def test_kicad6_library_tables_have_no_version_line():
    from edaloop import export_kicad6

    table = export_kicad6._table("fp_lib_table", ["RF_FP"], ".pretty")
    assert "(version" not in table and '${KIPRJMOD}/RF_FP.pretty' in table


def test_export_says_when_a_format_cant_run(tmp_path):
    from edaloop import export

    p = make(tmp_path)
    p.cfg.pop("schematic", None)
    done = export.run(p, ["kicad6"], tmp_path / "out")
    assert done["ok"] is False and "no schematic" in done["formats"]["kicad6"]["problems"][0]
    with pytest.raises(ValueError):
        export.run(p, ["altium"], tmp_path / "out")


def test_eagle_exporter_ships_with_its_dtd():
    from edaloop import export

    assert export.EAGLE.exists()
    dtd = export.EAGLE.with_name("data") / "eagle-7.7.0.dtd"
    assert "CC BY-ND 3.0" in dtd.read_text()
    source = export.EAGLE.read_text()
    assert "/Users/" not in source and 'CLI = sys.argv[4]' in source


# ---------------------------------------------------------------- evidence goes stale when anything it read changes

CHAINS = 'chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n'
PROFILE = """manufacturer: {name: Test fab}
published_capabilities:
  mechanical_drill: {minimum_in: 0.008, preferred_design_mm: 0.3}
  annular_ring: {class_2_min_in: 0.002}
engineering_defaults: {min_trace_mm: 0.1}
"""


def _rules_project(tmp_path):
    placed = PCB.replace('(footprint "x"', '(footprint "x" (at 0 0)').replace(
        'smd rect (net', 'smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net')
    (tmp_path / "pack").mkdir()
    (tmp_path / "pack" / "fab.yaml").write_text(PROFILE)
    (tmp_path / "c.yaml").write_text(CHAINS)
    p = make(tmp_path, f"rf: {{chains: c.yaml}}\nrules: {{pack: {tmp_path / 'pack'}, profile: fab.yaml}}\n")
    (tmp_path / "b.kicad_pcb").write_text(placed)
    return p


def test_changing_the_rule_profile_makes_rules_stale(tmp_path):
    p = _rules_project(tmp_path)
    ev = checks.run_check(p, "rules")
    assert ev.status != "error" and checks.current_inputs(p, ev)
    (tmp_path / "pack" / "fab.yaml").write_text(PROFILE.replace("min_trace_mm: 0.1", "min_trace_mm: 0.5"))
    assert not checks.current_inputs(p, ev)


def test_changing_rf_settings_or_chains_makes_rules_stale(tmp_path):
    p = _rules_project(tmp_path)
    ev = checks.run_check(p, "rules")
    assert ev.status != "error"
    p.cfg["rf"]["impedance"] = {"max_freq_ghz": 6}
    assert not checks.current_inputs(p, ev)
    p.cfg["rf"].pop("impedance")
    assert checks.current_inputs(p, ev)
    (tmp_path / "c.yaml").write_text(CHAINS + '  - {net: RF2, entry: J2.1, exit: J3.1}\n')
    assert not checks.current_inputs(p, ev)


@pytest.mark.parametrize("name", ["rf_reference", "rf_preserved"])
def test_changing_the_chain_list_makes_rf_checks_stale(tmp_path, name):
    (tmp_path / "c.yaml").write_text(CHAINS)
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    ev = checks.run_check(p, name)
    assert ev.status == "pass" and checks.current_inputs(p, ev)
    (tmp_path / "c.yaml").write_text(CHAINS + '  - {net: GND, entry: J2.2, exit: J3.2}\n')
    assert not checks.current_inputs(p, ev)


def test_deleted_rf_baseline_is_not_quietly_re_recorded(tmp_path):
    (tmp_path / "c.yaml").write_text(CHAINS)
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    assert "baseline recorded" in checks.run_check(p, "rf_preserved").summary
    # A router moves RF copper, and the baseline that would have caught it goes missing.
    (tmp_path / "b.kicad_pcb").write_text(PCB.replace("(end 10 5)", "(end 10 6)"))
    (tmp_path / "rf_baseline.json").unlink()
    for _ in range(2):                          # running it again mustn't clear it either
        ev = checks.run_check(p, "rf_preserved")
        assert ev.status == "fail" and any(f["id"] == "rf_preserved:baseline_changed" for f in ev.findings)
    # A person can accept the new baseline, on the record.
    p.cfg["waivers"] = [{"match": "rf_preserved:baseline_changed", "any_reading": True, "by": "Pat", "reason": "re-laid the output match"}]
    assert checks.run_check(p, "rf_preserved").status == "pass"


def test_an_input_that_appears_later_makes_evidence_stale(tmp_path):
    p = make(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    ev = checks.run_check(p, "project_files")
    assert ev.status == "warn" and ev.inputs["fp-lib-table"] == checks.ABSENT
    assert checks.current_inputs(p, ev)
    (tmp_path / "fp-lib-table").write_text("")
    assert not checks.current_inputs(p, ev)


def test_drc_settings_are_inputs(tmp_path):
    p = make(tmp_path)
    ev = Evidence("drc", "pass", "", {"drc_config": checks._config(p, "drc_config"), **checks.check_identity("drc")})
    assert checks.current_inputs(p, ev)
    p.cfg["drc"] = {"refill_zones": False}
    assert not checks.current_inputs(p, ev)


def test_unknown_or_unreadable_inputs_are_stale(tmp_path):
    p = make(tmp_path)
    assert not checks.current_inputs(p, Evidence("x", "pass", "", {"no_such_key": "abc"}))
    p.cfg["rules"] = {"pack": str(tmp_path / "gone"), "profile": "fab.yaml"}
    assert not checks.current_inputs(p, Evidence("rules", "pass", "", {"rule_profile": "abc"}))


def test_every_config_digest_can_be_worked_out(tmp_path):
    p = make(tmp_path)
    skip = {"rule_profile", "spice_config"}      # these need a rule pack and kicad-cli
    for key in set(checks.CONFIG_DIGESTS) - skip:
        checks._config(p, key)


def test_requirement_goes_stale_when_its_evidence_does(tmp_path):
    p = make(tmp_path, "requirements:\n  - {id: R1, metric: project_files.x, max: 1}\n")
    p.ledger.append(Evidence("project_files", "pass", "", {"b.kicad_pcb": sha_file(tmp_path / "b.kicad_pcb"), **checks.check_identity("project_files")}, {"x": 0}))
    ev = checks.run_check(p, "requirements")
    assert ev.status == "pass" and checks.current_inputs(p, ev)
    p.ledger.append(Evidence("project_files", "pass", "", {"b.kicad_pcb": sha_file(tmp_path / "b.kicad_pcb"), **checks.check_identity("project_files")}, {"x": 5}))
    assert not checks.current_inputs(p, ev)     # newer evidence for the metric
    ev = checks.run_check(p, "requirements")
    assert ev.status == "fail"
    with open(tmp_path / "b.kicad_pcb", "a") as f:
        f.write("\n")
    assert not checks.current_inputs(p, ev)     # the evidence it read went stale


# ---------------------------------------------------------------- the gate

def test_an_empty_gate_never_releases(tmp_path):
    p = make(tmp_path)
    p.cfg["gate"] = []
    assert not controller.status(p)["ready_to_release"]
    assert controller.next_action(p)["action"] == "ask_person"
    assert controller.run_all(p) == []
    assert not checks.release(p)["released"] and not (tmp_path / "release").exists()


def test_a_gated_check_that_does_not_exist_blocks(tmp_path):
    p = make(tmp_path)
    p.cfg["gate"] = ["project_files", "no_such_check"]
    rows = checks.gate_state(p)
    assert rows[1]["state"] == "unknown"
    assert not checks.release(p)["released"]


def test_release_refused_if_the_board_changes_during_export(tmp_path, monkeypatch):
    p = make(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    (tmp_path / "fp-lib-table").write_text("")
    assert checks.run_check(p, "project_files").status == "pass"

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def edit_while_exporting(cmd, **kw):
        with open(tmp_path / "b.kicad_pcb", "a") as f:
            f.write("\n")
        return Done()

    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": "kicad-cli"})
    monkeypatch.setattr(toolchain, "run", edit_while_exporting)
    result = checks.release(p)
    assert not result["released"] and result["blockers"][0]["state"] == "stale"
    assert not (tmp_path / "release").exists() and not (tmp_path / "t_release.zip").exists()


def test_rf_baseline_lives_beside_the_project_and_survives_a_lost_ledger(tmp_path):
    (tmp_path / "c.yaml").write_text(CHAINS)
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    checks.run_check(p, "rf_preserved")
    assert (tmp_path / "rf_baseline.json").exists()
    # A fresh clone has no .edaloop/, but the committed baseline still holds the copper.
    shutil.rmtree(tmp_path / ".edaloop")
    (tmp_path / "b.kicad_pcb").write_text(PCB.replace("(end 10 5)", "(end 10 6)"))
    ev = checks.run_check(Project(tmp_path), "rf_preserved")
    assert ev.status == "fail" and any(f["id"] == "rf_preserved:RF:lost" for f in ev.findings)


def test_a_baseline_in_the_old_place_moves_without_counting_as_changed(tmp_path):
    (tmp_path / "c.yaml").write_text(CHAINS)
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    checks.run_check(p, "rf_preserved")
    old = tmp_path / ".edaloop" / "rf_baseline.json"
    (tmp_path / "rf_baseline.json").rename(old)
    # Rewrite the earlier evidence as an older edaloop recorded it, under the old path.
    ledger = p.ledger.path
    ledger.write_text(ledger.read_text().replace('"rf_baseline.json"', '".edaloop/rf_baseline.json"'))
    ev = checks.run_check(p, "rf_preserved")
    assert ev.status == "pass", ev.findings
    assert (tmp_path / "rf_baseline.json").read_bytes() == old.read_bytes()


# ---------------------------------------------------------------- exports

def _export_eagle(monkeypatch):
    return _under_kicad_python(monkeypatch, "export_eagle")


def _under_kicad_python(monkeypatch, name):
    """Scripts that run under KiCad's Python import pcbnew. A stand-in lets their pure parts be tested anywhere."""
    import importlib.util
    import sys
    import types
    class Pcbnew(types.ModuleType):
        def __getattr__(self, name):           # layer ids and other constants: any distinct number will do
            return hash(name) % 1000

    fake = Pcbnew("pcbnew")
    fake.ToMM = lambda v: v / 1e6
    monkeypatch.setitem(sys.modules, "pcbnew", fake)
    monkeypatch.syspath_prepend(str(Path(checks.__file__).parent))
    path = Path(checks.__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eagle_export_reads_the_boards_clearance(monkeypatch):
    ee = _export_eagle(monkeypatch)

    class NetClass:
        def GetClearance(self):
            return 150_000                     # nm

    class Settings:
        class m_NetSettings:
            @staticmethod
            def GetDefaultNetclass():
                return NetClass()

    class Board:
        def GetDesignSettings(self):
            return Settings()

    report = {}
    assert ee.clearance_mm(Board(), report) == pytest.approx(0.15)
    assert report == {}


def test_eagle_export_marks_an_assumed_clearance(monkeypatch):
    ee = _export_eagle(monkeypatch)

    class Board:
        def GetDesignSettings(self):
            return object()                    # no route to a clearance

    report = {}
    assert ee.clearance_mm(Board(), report) == ee.ASSUMED_CLEARANCE_MM
    assert any(k.startswith("ASSUMED") for k in report)


SCH_V10 = """(kicad_sch (version 20260306) (generator "eeschema") (generator_version "10.0")
 (uuid "aaaa-root") (paper "A4")
 (lib_symbols)
 (symbol (lib_id "Device:R") (at 10 10 0) (unit 1) (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)
  (fields_autoplaced yes)
  (uuid "bbbb-r1")
  (property "Reference" "R1" (at 10 8 0) (effects (font (size 1.27 1.27))))
  (property "Value" "49.9" (at 10 12 0) (effects (font (size 1.27 1.27))))
  (property "Footprint" "R_0402" (at 10 12 0) (hide yes) (effects (font (size 1.27 1.27))))
  (property "MPN" "RC0402" (at 10 12 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (instances (project "demo" (path "/aaaa-root" (reference "R1") (unit 1))))))
"""


def test_kicad6_schematic_moves_instances_and_speaks_only_6_0(tmp_path):
    from edaloop import export_kicad6 as k6
    src, out = tmp_path / "new.kicad_sch", tmp_path / "old.kicad_sch"
    src.write_text(SCH_V10)
    k6.convert_sch(str(src), str(out), k6.root_uuid_of(str(src)))
    text = out.read_text()
    assert k6.conformance(str(out)) == {}                         # no token 6.0 never had
    assert "(version 20211123)" in text and "(uuid bbbb-r1)" in text and "(generator eeschema)" in text
    node, _ = k6.read(text)
    # The instance moves to the end, keyed by the SYMBOL's path, without the root sheet.
    rows = k6.kids(k6.kid(node, "symbol_instances"), "path")
    assert [str(r[1]) for r in rows] == ["/bbbb-r1"]
    assert str(k6.kid(rows[0], "reference")[1]) == "R1" and str(k6.kid(rows[0], "footprint")[1]) == "R_0402"
    sym = k6.kid(node, "symbol")
    assert k6.kid(sym, "instances") is None
    props = {str(p[1]): p for p in k6.kids(sym, "property")}
    assert [str(k6.kid(props[n], "id")[1]) for n in ("Reference", "Value", "Footprint")] == ["0", "1", "2"]
    # hide is a bare flag inside effects, wherever 10.0 put it.
    for name in ("Footprint", "MPN"):
        assert "hide" in [str(x) for x in k6.kid(props[name], "effects")]
        assert k6.kid(props[name], "hide") is None
    assert "(fields_autoplaced)" in text and "(fields_autoplaced yes)" not in text


def test_a_part_with_no_value_shows_the_same_one_on_sheet_and_board():
    from edaloop import schematic

    assert schematic.shown_value("JP1", {"value": ""}) == "JP1" and schematic.shown_value("JP1", {}) == "JP1"
    assert schematic.shown_value("C1", {"value": "100n"}) == "100n" and schematic.shown_value("D1", {"value": "  NSR0320"}) == "NSR0320"
    assert schematic.shown_value("D1", {"value": "   "}) == "D1"
    sheet = schematic.Sheet("x", "x")
    schematic.add_part(sheet, "JP1", {"value": ""}, "lib:fp", (0.0, 0.0), {"1": (0.0, 0.0, 0)}, "box", w=5.08, h=5.08)
    assert '(property "Value" "JP1"' in sheet.items[-1]
    # The board side is written under KiCad's Python, so hold its source to the same rule.
    assert 'fp.SetValue(str(part.get("value") or "").strip() or ref)' in Path(schematic.__file__).with_name("kicad_ops.py").read_text()


def test_a_chips_rf_pad_faces_along_the_line_from_its_own_side(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")

    class Part:
        def __init__(self, pads):
            self.pads = pads

        def Pads(self):
            return list(self.pads)
    # A QFN's second pin, on its left side and well off the middle of it: the centre-to-pad line is 33.5 degrees off the side.
    qfn = Part({str(i): (0.0, 0.0) for i in range(1, 49)} | {"2": (-3.4, -2.25)})
    resistor = Part({"1": (-0.5, -0.3), "2": (0.5, 0.3)})
    monkeypatch.setattr(ops, "_pose", lambda *a: None)
    monkeypatch.setattr(ops, "_pad_xy", lambda fp, pad: fp.pads[pad])
    # The last part in a chain faces upstream, along -x, so its left side needs no turn.
    assert ops._rot_for(qfn, None, "2", (-1.0, 0.0)) == 0.0
    assert ops._rot_for(qfn, None, "2", (0.0, 1.0)) == 90.0
    # A two-pad part is still aimed pad to pad, and on its centre line.
    assert ops._rot_for(resistor, "1", "2", (1.0, 0.0)) == pytest.approx(31.0, abs=0.1)
    assert ops._rot_for(resistor, None, "2", (1.0, 0.0)) == pytest.approx(31.0, abs=0.1)


class _FakeBox:
    def __init__(self, x1, y1, x2, y2):
        self.box = [round(v * 1e6) for v in (x1, y1, x2, y2)]

    def GetLeft(self):
        return self.box[0]

    def GetTop(self):
        return self.box[1]

    def GetRight(self):
        return self.box[2]

    def GetBottom(self):
        return self.box[3]


class _FakePart:
    """A footprint in its own millimetres: pads as (x, y, w, h). Turned as KiCad turns one, counterclockwise on a screen whose y runs down."""

    def __init__(self, ref, pads):
        self.ref, self.local, self.rot, self.at = ref, pads, 0.0, (0.0, 0.0)

    def turned(self, x, y):
        r = math.radians(self.rot)
        return self.at[0] + x * math.cos(r) + y * math.sin(r), self.at[1] - x * math.sin(r) + y * math.cos(r)

    def GetReference(self):
        return self.ref

    def GetOrientationDegrees(self):
        return self.rot

    def SetOrientationDegrees(self, rot):
        self.rot = rot

    def Pads(self):
        part = self

        class Pad:
            def __init__(self, number):
                self.number = number

            def GetNumber(self):
                return self.number

            def GetBoundingBox(self):
                x, y, w, h = part.local[self.number]
                corners = [part.turned(x + u, y + v) for u in (-w / 2, w / 2) for v in (-h / 2, h / 2)]
                return _FakeBox(min(c[0] for c in corners), min(c[1] for c in corners), max(c[0] for c in corners), max(c[1] for c in corners))
        return [Pad(n) for n in self.local]


def _fake_placement(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")

    def pose(fp, x, y, rot):
        fp.rot, fp.at = rot, (x, y)
    monkeypatch.setattr(ops, "_pose", pose)
    monkeypatch.setattr(ops, "_pad_xy", lambda fp, n: fp.turned(*fp.local[n][:2]))
    monkeypatch.setattr(ops, "_reach", lambda fp, rot, pad, direction: 0.5)
    monkeypatch.setattr(ops, "_hit", lambda fp, others, gap: None)
    return ops


def _tap_spec(axis, stub):
    # An 0603 land, 0.8 mm across the line by 0.95 mm along it once it stands up off the line. Pads 1.55 mm apart.
    chip = {"1": (-0.775, 0.0, 0.8, 0.95), "2": (0.775, 0.0, 0.8, 0.95)}
    parts = {r: _FakePart(r, dict(chip)) for r in ("U1", "U2", "L1", "L2", "C1")}
    pins = {"U1": {"1": "IN", "2": "A"}, "U2": {"1": "A", "2": "OUT"}, "L1": {"1": "A", "2": "BIAS"}, "L2": {"1": "A", "2": "GND"},
            "C1": {"1": "BIAS", "2": "GND"}}
    nets = {"A": ["U1.2", "L1.1", "L2.1", "U2.1"], "BIAS": ["L1.2", "C1.1"], "IN": ["U1.1"], "OUT": ["U2.2"], "GND": ["L2.2", "C1.2"]}
    spec = {"layout": {"axis": axis, "line": 10.0, "start": 2.0}, "pins": pins, "nets": nets, "chain": [["A", "U1.2", "U2.1"]],
            "parts": {r: {"value": "100nF" if r == "C1" else ""} for r in parts}, "outline": None, "rf_line_width_mm": 0.36,
            "rf_layout": {"tap_stub_mm": stub}}
    return parts, spec


@pytest.mark.parametrize("axis", ["x", "y"])
def test_a_shunt_taps_pad_sits_beside_the_line_a_stub_from_its_edge(monkeypatch, axis):
    ops = _fake_placement(monkeypatch)
    fps, spec = _tap_spec(axis, 0.1)
    rows, attach = ops._derive_layout(fps, spec)
    walk = rows[0]
    assert [w[0] for w in walk] == ["U1", "L1", "L2", "U2"]
    ops._solve_row(fps, {**spec["layout"], "walk": walk, "attach": attach})
    across = 1 if axis == "x" else 0
    up = -1 if axis == "x" else 1                 # as _derive_layout has it: -y for a line along x, +x for one along y
    for ref, side in (("L1", up), ("L2", -up)):   # a rail's choke rises, and a choke to ground hangs below
        x1, y1, x2, y2 = (v / 1e6 for v in next(p for p in fps[ref].Pads() if p.GetNumber() == "1").GetBoundingBox().box)
        near, far = ((y1, y2) if axis == "x" else (x1, x2))[::side]
        # The pad's edge facing the line is the stub's length from the line's edge, and the whole land is clear of the line.
        assert abs(near - 10.0) - 0.18 == pytest.approx(0.1, abs=1e-6), ref
        assert (fps[ref].turned(*fps[ref].local["1"][:2])[across] - 10.0) * side > 0
        assert abs(far - 10.0) > abs(near - 10.0)
    # The bias capacitor still stacks from the choke's far pad, away from the line.
    assert attach["L1"][0]["ref"] == "C1" and attach["L1"][0]["to"] == "L1.2"


def test_a_tap_stub_of_none_puts_the_pad_back_on_the_line(monkeypatch):
    ops = _fake_placement(monkeypatch)
    fps, spec = _tap_spec("x", None)
    rows, attach = ops._derive_layout(fps, spec)
    ops._solve_row(fps, {**spec["layout"], "walk": rows[0], "attach": attach})
    assert fps["L1"].turned(*fps["L1"].local["1"][:2])[1] == pytest.approx(10.0)
    assert ops.tap_offset(0.18, None, 0.4) == 0.0 and ops.tap_offset(0.18, 0.1, 0.4) == pytest.approx(0.68)


def test_a_described_rotation_overrides_the_derived_one(monkeypatch):
    # cband_element's TT1224 limiter has its RF pads on opposite corners. Derived, it turns 49.6 degrees to put both on the line, and the
    # board no longer fits its outline. layout.rotation lets a person set it; with nothing set, the derived rotation stands.
    ops = _fake_placement(monkeypatch)
    fps, spec = _tap_spec("x", None)
    derived = {w[0]: w[1] for w in ops._derive_layout(fps, spec)[0][0]}
    fps, spec = _tap_spec("x", None)
    spec["layout"]["rotation"] = {"U2": 90}
    turned = {w[0]: w[1] for w in ops._derive_layout(fps, spec)[0][0]}
    assert turned["U2"] == 90.0
    assert {r: v for r, v in turned.items() if r != "U2"} == {r: v for r, v in derived.items() if r != "U2"}


class _FakeLandPattern(_FakePart):
    """A footprint whose pads may share a number, as a land pattern's ground pads and plated holes do: (number, x, y, w, h)."""

    def __init__(self, ref, pads):
        super().__init__(ref, {})
        self.all = pads
        for number, x, y, w, h in pads:
            self.local.setdefault(number, (x, y, w, h))

    def Pads(self):
        part = self

        class Pad:
            def __init__(self, number, x, y, w, h):
                self.number, self.shape = number, (x, y, w, h)

            def GetNumber(self):
                return self.number

            def GetBoundingBox(self):
                x, y, w, h = self.shape
                corners = [part.turned(x + u, y + v) for u in (-w / 2, w / 2) for v in (-h / 2, h / 2)]
                return _FakeBox(min(c[0] for c in corners), min(c[1] for c in corners), max(c[0] for c in corners), max(c[1] for c in corners))
        return [Pad(*p) for p in self.all]


def _tt1224(ref="U1"):
    """KiCad's TT1224 PL-258 land pattern, as bundled: RF in on pad 1 and out on pad 4, at opposite corners, ground all round."""
    holes = [(-2.54, 0), (-2.54, 1.651), (-2.54, 4.318), (-1.27, 0), (-1.27, 1.651), (-1.27, 4.318), (0, -4.318), (0, -1.651), (0, 0),
             (0, 1.651), (0, 4.318), (1.27, -4.318), (1.27, -1.651), (1.27, 0), (2.54, -4.318), (2.54, -1.651), (2.54, 0)]
    pads = [("1", -2.54, -2.9845, 1.524, 1.651), ("2", 0.0, -2.9845, 1.524, 1.651), ("3", 2.54, -2.9845, 1.524, 1.651),
            ("4", 2.54, 2.9845, 1.524, 1.651), ("5", 0.0, 2.9845, 1.524, 1.651), ("6", -2.54, 2.9845, 1.524, 1.651),
            ("2", -1.27, 2.7305, 4.064, 4.191), ("2", 1.27, -2.7305, 4.064, 4.191), ("2", 0.0, 0.0, 6.604, 1.27),
            *[("2", x, y, 1.016, 1.016) for x, y in holes]]
    return _FakeLandPattern(ref, pads)


def _limiter_spec():
    chip = {"1": (-0.5, 0.0, 0.6, 0.6), "2": (0.5, 0.0, 0.6, 0.6)}
    fps = {"A": _FakePart("A", dict(chip)), "U1": _tt1224(), "B": _FakePart("B", dict(chip)), "C": _FakePart("C", dict(chip))}
    pins = {"A": {"1": "X", "2": "IN"}, "U1": {"1": "IN", "4": "OUT", "2": "GND", "3": "GND", "5": "GND", "6": "GND"},
            "B": {"1": "OUT", "2": "MID"}, "C": {"1": "MID", "2": "Y"}}
    nets = {"IN": ["A.2", "U1.1"], "OUT": ["U1.4", "B.1"], "MID": ["B.2", "C.1"], "X": ["A.1"], "Y": ["C.2"],
            "GND": ["U1.2", "U1.3", "U1.5", "U1.6"]}
    spec = {"layout": {"axis": "x", "line": 10.0, "start": 2.0}, "pins": pins, "nets": nets,
            "chain": [["IN", "A.2", "U1.1"], ["OUT", "U1.4", "B.1"], ["MID", "B.2", "C.1"]],
            "parts": {r: {"value": ""} for r in fps}, "outline": None, "rf_line_width_mm": 0.36, "rf_layout": {}}
    return fps, spec


def test_a_part_with_its_rf_pads_on_opposite_corners_sits_square_with_each_pad_facing_along_the_row(monkeypatch):
    ops = _fake_placement(monkeypatch)
    fps, spec = _limiter_spec()
    # Aimed pad to pad, the TT1224 turns 49.6 degrees, which made cband_element's row overflow its outline.
    assert ops._rot_for(fps["U1"], "1", "4", (1.0, 0.0)) == pytest.approx(49.6, abs=0.1)
    # Derived as before, it still does: a board that fits is never changed. Asked for square, as build_board asks when the row overflows.
    assert {w[0]: w[1] for w in ops._derive_layout(fps, spec)[0][0]}["U1"] == pytest.approx(49.6, abs=0.1)
    rows, _ = ops._derive_layout(fps, spec, square=True)
    assert {w[0]: w[1] for w in rows[0]}["U1"] == 90.0
    # At 90 degrees pad 1 leaves backwards along the row and pad 4 forwards, past nothing of the part's own.
    nets = spec["pins"]["U1"]
    assert ops._exit_clear(fps["U1"], 90.0, "1", (-1.0, 0.0), nets, 0.38) and ops._exit_clear(fps["U1"], 90.0, "4", (1.0, 0.0), nets, 0.38)
    # Pointed the other way, pad 1's line would run straight into ground pad 2.
    assert not ops._exit_clear(fps["U1"], 180.0, "1", (-1.0, 0.0), nets, 0.38)
    # At 0 degrees both pads face the row too, but they sit further apart across it, 5.97 mm against 5.08, so 90 ranks first and 0 next.
    assert ops._exit_clear(fps["U1"], 0.0, "1", (-1.0, 0.0), nets, 0.38) and ops._exit_clear(fps["U1"], 0.0, "4", (1.0, 0.0), nets, 0.38)
    ranked = [ops._square_rot(fps["U1"], "1", "4", (1.0, 0.0), nets, 0.38, 49.6, k) for k in range(4)]
    assert ranked == [90.0, 0.0, 0.0, 0.0]
    # A part with no square rotation that faces both pads along the row keeps its pad-to-pad turn.
    assert ops._square_rot(fps["U1"], "1", "4", (1.0, 0.0), {**nets, "4": "IN"}, 9.0, 49.6) == 49.6


def _sky13322(ref="U3"):
    """operacake's SKY13322-375LF land, as its imported footprint has it: pins 1-5 down the left, 6-10 up the right, 0.5 mm
    pitch, 0.8 by 0.25 mm pads, and a ground paddle with its vias."""
    pads = {str(n): (-1.0, -1.0 + 0.5 * (n - 1), 0.8, 0.25) for n in range(1, 6)}
    pads.update({str(n): (1.0, 1.0 - 0.5 * (n - 6), 0.8, 0.25) for n in range(6, 11)})
    return _FakeLandPattern(ref, [(n, x, y, w, h) for n, (x, y, w, h) in pads.items()] + [("0", 0.0, 0.0, 0.76, 2.4)]
                            + [("0", 0.0, y, 0.4572, 0.4572) for y in (-0.9, -0.3, 0.3, 0.9)])


def test_a_part_whose_pad_to_pad_turn_runs_the_line_over_its_own_pin_is_set_square_even_when_the_row_fits(monkeypatch):
    """operacake's U3 takes RF in on pin 8, mid-side, and out on pin 1, at the far corner of the other side. Aimed pad to pad it
    turned -153.4 degrees, and the line into pin 8 ran over pin 7 (/U3V3): the RF class route shorted there, and the rebuild
    stopped. Set square, both pads face along the row and the line jogs 1 mm across it instead."""
    ops = _fake_placement(monkeypatch)
    chip = {"1": (-0.5, 0.0, 0.6, 0.6), "2": (0.5, 0.0, 0.6, 0.6)}
    fps = {"A": _FakePart("A", dict(chip)), "U3": _sky13322(), "B": _FakePart("B", dict(chip))}
    u3 = {"8": "IN", "1": "OUT", "7": "V3", "9": "V4", "6": "P6", "10": "P10", "2": "V2", "3": "NC", "4": "V1", "5": "P5", "0": "GND"}
    pins = {"A": {"1": "X", "2": "IN"}, "U3": u3, "B": {"1": "OUT", "2": "Y"}}
    nets = {"IN": ["A.2", "U3.8"], "OUT": ["U3.1", "B.1"], "X": ["A.1"], "Y": ["B.2"]}
    spec = {"layout": {"axis": "x", "line": 10.0, "start": 2.0}, "pins": pins, "nets": nets,
            "chain": [["IN", "A.2", "U3.8"], ["OUT", "U3.1", "B.1"]],
            "parts": {r: {"value": ""} for r in fps}, "outline": None, "rf_line_width_mm": 0.327, "rf_layout": {}}
    aimed = ops._rot_for(fps["U3"], "8", "1", (1.0, 0.0))
    assert not ops._is_square(aimed)
    half = 0.327 / 2 + ops.EXIT_CLEARANCE_MM
    assert not ops._exit_clear(fps["U3"], aimed, "8", (-1.0, 0.0), u3, half)
    rot = {w[0]: w[1] for w in ops._derive_layout(fps, spec)[0][0]}["U3"]
    assert ops._is_square(rot)
    assert ops._aimed_clear(fps["U3"], rot, "8", "1", (1.0, 0.0), u3, half)
    walk = ops._derive_layout(fps, spec)[0][0]
    lines = ops._row_lines(fps, walk, {}, 10.0, "x")
    assert abs(lines[-1] - lines[0]) == pytest.approx(1.0)


def test_a_switch_with_its_rf_pads_on_two_sides_that_meet_is_set_square_and_sends_its_output_out_across(monkeypatch):
    """LimeRFE's SKYA21003 switch U10 takes RF in on pin 2, mid-left, and out on pin 5, mid-bottom. No square rotation faces both
    pads along the row, so it kept its pad-to-pad turn of 36.9 degrees, and the line out of pin 5 ran over ground pin 6: the
    rebuild's RF route shorted there. Set square, pin 2 faces back along the row and pin 5 sends its line straight out across it."""
    ops = _fake_placement(monkeypatch)
    pads = [(n, x, y, 0.44, 0.2) for n, x, y in [("1", -0.96, -0.5), ("2", -0.96, 0.0), ("3", -0.96, 0.5), ("7", 0.96, 0.5), ("8", 0.96, 0.0), ("9", 0.96, -0.5)]]
    pads += [(n, x, y, 0.2, 0.44) for n, x, y in [("4", -0.5, 0.96), ("5", 0.0, 0.96), ("6", 0.5, 0.96), ("10", 0.5, -0.96), ("11", 0.0, -0.96), ("12", -0.5, -0.96)]]
    u10 = _FakeLandPattern("U10", pads + [("1", 0.0, 0.0, 0.7, 0.7)])
    chip = {"1": (-0.5, 0.0, 0.6, 0.6), "2": (0.5, 0.0, 0.6, 0.6)}
    fps = {"A": _FakePart("A", dict(chip)), "U10": u10, "B": _FakePart("B", dict(chip))}
    nets_of = {"2": "IN", "5": "OUT", "7": "C1", "8": "P8", "9": "V", "11": "P11"} | {n: "GND" for n in ("1", "3", "4", "6", "10", "12")}
    pins = {"A": {"1": "X", "2": "IN"}, "U10": nets_of, "B": {"1": "OUT", "2": "Y"}}
    nets = {"IN": ["A.2", "U10.2"], "OUT": ["U10.5", "B.1"], "X": ["A.1"], "Y": ["B.2"]}
    spec = {"layout": {"axis": "x", "line": 10.0, "start": 2.0}, "pins": pins, "nets": nets,
            "chain": [["IN", "A.2", "U10.2"], ["OUT", "U10.5", "B.1"]],
            "parts": {r: {"value": ""} for r in fps}, "outline": None, "rf_line_width_mm": 0.349, "rf_layout": {}}
    half = 0.349 / 2 + ops.EXIT_CLEARANCE_MM
    aimed = ops._rot_for(u10, "2", "5", (1.0, 0.0))
    assert not ops._is_square(aimed) and not ops._aimed_clear(u10, aimed, "2", "5", (1.0, 0.0), nets_of, half)
    item = next(w for w in ops._derive_layout(fps, spec)[0][0] if w[0] == "U10")
    assert ops._is_square(item[1]) and ops._exit_clear(u10, item[1], "2", (-1.0, 0.0), nets_of, half)
    # Pin 5 leaves across the row, away from the body, and clear of pins 4 and 6.
    assert len(item) > 5 and item[5] and item[5][0] == 0.0 and ops._exit_clear(u10, item[1], "5", tuple(item[5]), nets_of, half)


def test_a_part_already_aimed_square_keeps_its_derived_rotation(monkeypatch):
    # A filter or an LNA with its RF pads on opposite sides, level with each other: nothing changes for it.
    ops = _fake_placement(monkeypatch)
    fps, spec = _tap_spec("x", None)
    before = [list(w) for w in ops._derive_layout(fps, spec)[0][0]]
    assert all(ops._is_square(w[1]) for w in before)
    assert [list(w) for w in ops._derive_layout(fps, spec, square=True)[0][0]] == before
    lines = ops._row_lines(fps, before, {}, 10.0, "x")
    assert lines == [10.0] * len(before)


def test_the_line_jogs_at_a_square_limiter_and_the_longer_stretch_keeps_the_stated_line(monkeypatch):
    ops = _fake_placement(monkeypatch)
    fps, spec = _limiter_spec()
    rows, attach = ops._derive_layout(fps, spec, square=True)
    walk = rows[0]
    assert [w[0] for w in walk] == ["A", "U1", "B", "C"]
    # Pad 4 sits 5.08 mm up the board from pad 1 at 90 degrees. Two parts each side: a tie keeps the first stretch on the line.
    assert ops._row_lines(fps, walk, attach, 10.0, "x") == [10.0, 10.0, pytest.approx(4.92), pytest.approx(4.92)]
    # A bias stack off C makes the second stretch the longer, so B and C stay on y = 10 and A and U1 move down the board.
    lines = ops._row_lines(fps, walk, {"C": [{"ref": "Z"}]}, 10.0, "x")
    assert lines == [pytest.approx(15.08), pytest.approx(15.08), 10.0, 10.0]
    ops._solve_row(fps, {**spec["layout"], "walk": walk, "attach": attach, "lines": lines})

    def at(ref, pad):
        return fps[ref].turned(*fps[ref].local[pad][:2])
    # Every hop is on its pads' common axis, so rf_path reads it as on axis, and the line between them is straight.
    for (ra, pa), (rb, pb) in ((("A", "2"), ("U1", "1")), (("U1", "4"), ("B", "1")), (("B", "2"), ("C", "1"))):
        assert at(ra, pa)[1] == pytest.approx(at(rb, pb)[1], abs=1e-6)
        assert at(rb, pb)[0] > at(ra, pa)[0]


def test_a_row_fits_its_outline_only_inside_the_margin(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")
    # cband_element's first try: the turned limiter took the row to x = 61.87 on a 61.7 mm board.
    assert not ops.fits((0.90, 61.87, 2.54, 16.48), (61.7, 18))
    assert ops.fits((0.90, 61.0, 2.54, 16.48), (61.7, 18)) and ops.fits((-5, 500, -5, 500), None)


def test_the_keepout_along_a_jogging_line_follows_each_stretch(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")
    boxes = [(0, 9, 2, 11), (3, 6, 13, 14), (14, 9.5, 15, 10.5), (16, 9.5, 17, 10.5)]
    bands = ops._line_bands(boxes, [12.0, 12.0, 10.0, 10.0], 1.2, "x", 0, 6, 17, 14)
    # The first stretch from before the row; the second from the part the line jogged at, so that its hop out is covered.
    assert bands == [(-1, 10.8, 13, 13.2), (3, 8.8, 18, 11.2)]


def test_an_rf_hop_leaves_a_corner_pad_past_its_own_part_before_it_bends():
    from edaloop.route_classes import Obstacles, _seg_rect, _turn_allowed, own_pads, pad_exit, plan_hop

    # A TT1224 at 90 degrees, centred at (15, 10), with pad 4 at its top right corner. The next pad is well below it, as where the line
    # turns down the board.
    cx, cy = 15.0, 10.0

    def turned(x, y):
        return cx + y, cy - x
    pads = []
    for number, x, y, w, h in _tt1224().all:
        px, py = turned(x, y)
        net = {"1": "IN", "4": "OUT"}.get(number, "GND")
        pads.append({"name": f"U1.{number}", "net": net, "x": px, "y": py, "hw": h / 2, "hh": w / 2, "fx": cx, "fy": cy, "layers": ["F.Cu"]})
    out = next(p for p in pads if p["name"] == "U1.4")
    assert (out["x"], out["y"]) == pytest.approx((17.9845, 7.46))
    target = {"name": "C1.1", "net": "OUT", "x": 24.0, "y": 20.0, "hw": 0.3, "hh": 0.3, "fx": 24.0, "fy": 20.5, "layers": ["F.Cu"]}
    courtyards = {(cx, cy): (cx - 5.08, cy - 4.19, cx + 5.08, cy + 4.19)}
    obstacles = Obstacles(_NoBoard([*pads, target]), "F.Cu", 0.2)
    # As the RF class laid it, the hop runs straight down the part's right-hand column of ground pads.
    plain, escaped = plan_hop("OUT", out, target, 0.36, [0.2], obstacles)
    assert not escaped and any(_seg_rect(s["start"], s["end"], q) < 0.38 for s in plain for q in own_pads(pads, out))
    # Pad 4 leaves along +x, and runs past the courtyard's edge at x = 20.08 before it may turn.
    direction, length = pad_exit(out, own_pads(pads, out), courtyards[(cx, cy)], 0.36, 0.2, (6.0, 12.5))
    assert direction == (1.0, 0.0) and out["x"] + length >= 20.08
    run, escaped = plan_hop("OUT", out, target, 0.36, [0.2], obstacles, pads=[*pads, target], courtyards=courtyards)
    assert escaped
    points = [tuple(run[0]["start"]), *(tuple(s["end"]) for s in run)]
    assert points[0] == (out["x"], out["y"]) and points[-1] == (24.0, 20.0)
    assert points[1][1] == pytest.approx(out["y"]) and points[1][0] >= 20.08 - 1e-6
    assert all(_turn_allowed(*points[i:i + 3]) for i in range(len(points) - 2))
    for s in run:
        assert all(_seg_rect(s["start"], s["end"], q) >= 0.2 + s["width"] / 2 for q in own_pads(pads, out))


def test_an_rf_hop_that_clears_its_pads_is_laid_as_before():
    from edaloop.route_classes import Obstacles, _spine, plan_hop

    a = {"name": "A.2", "net": "N", "x": 0.0, "y": 0.0, "hw": 0.3, "hh": 0.3, "fx": -0.5, "fy": 0.0, "layers": ["F.Cu"]}
    b = {"name": "B.1", "net": "N", "x": 4.0, "y": 1.0, "hw": 0.3, "hh": 0.3, "fx": 4.5, "fy": 1.0, "layers": ["F.Cu"]}
    others = [{**a, "name": "A.1", "net": "X", "x": -1.0}, {**b, "name": "B.2", "net": "Y", "x": 5.0}]
    obstacles = Obstacles(_NoBoard([a, b, *others]), "F.Cu", 0.2)
    run, escaped = plan_hop("N", a, b, 0.36, [0.2], obstacles, pads=[a, b, *others], courtyards={})
    assert not escaped
    assert [tuple(s["start"]) for s in run] + [tuple(run[-1]["end"])] == _spine((0.0, 0.0), (4.0, 1.0))


def test_a_board_reads_each_courtyard_turned_with_its_footprint(tmp_path):
    path = tmp_path / "b.kicad_pcb"
    path.write_text('(kicad_pcb (net 0 "") (footprint "x:y" (at 10 20 90) (property "Reference" "U1")'
                    ' (fp_rect (start -4.19 -5.08) (end 4.19 5.08) (layer "F.CrtYd"))'
                    ' (fp_line (start -9 -9) (end 9 9) (layer "F.SilkS"))))')
    (x1, y1, x2, y2), = Board(path).courtyards().values()
    assert (x1, y1, x2, y2) == pytest.approx((10 - 5.08, 20 - 4.19, 10 + 5.08, 20 + 4.19))


def test_the_project_states_the_tap_rule_only_when_the_description_sets_it():
    import yaml

    from edaloop import boardgen, rf_rules

    assert rf_rules.DEFAULTS["tap_stub_mm"] is None       # off: measured worse on gain_block_demo, see docs/rf-layout-rules.md
    bench = yaml.safe_load((Path(checks.__file__).parents[2] / "testbenches" / "gain_block_demo.yaml").read_text())
    assert "rf_layout" not in boardgen.project_yaml(bench, "demo", "chains.yaml")
    bench["project"]["rf_layout"] = {"tap_stub_mm": 0.2}
    assert boardgen.project_yaml(bench, "demo", "chains.yaml")["rf_layout"] == {"tap_stub_mm": 0.2}


def test_a_line_through_a_taps_land_is_measured_and_reported_only_when_the_rule_asks_for_it_beside():
    from edaloop import rf_rules

    def board(choke_y, tracks, cfg=None):
        pads = [_pad("J1", "1", "A", 0.0, 0.0), _pad("J2", "1", "A", 10.0, 0.0),
                _pad("L1", "1", "A", 5.0, choke_y, 0.95, 0.8), _pad("L1", "2", "BIAS", 5.0, choke_y - 1.55, 0.95, 0.8)]
        return rf_rules.audit(tracks, {"pads": pads}, [("A", "J1.1", "J2.1")], [], {}, (1.0, 2.0), "In1.Cu", {}, 4, cfg)
    line = _track("A", (0.0, 0.0), (10.0, 0.0), 0.36)
    on, found = board(0.0, [line])
    # By default the pad belongs on the line, so it's a measurement and not a finding.
    assert on["taps_through_land"] == ["L1.1"] and not any("tap_land" in f[0] for f in found)
    on, found = board(0.0, [line], {"tap_stub_mm": 0.1})
    assert any(f[0] == "rf_layout:tap_land:L1.1" for f in found)
    # Split at the pad's centre, the line still enters and leaves the land.
    on, _ = board(0.0, [_track("A", (0.0, 0.0), (5.0, 0.0), 0.36), _track("A", (5.0, 0.0), (10.0, 0.0), 0.36)])
    assert on["taps_through_land"] == ["L1.1"]
    beside, found = board(-0.68, [line, _track("A", (5.0, -0.68), (5.0, 0.0), 0.36)], {"tap_stub_mm": 0.1})
    assert beside["taps_through_land"] == [] and not any("tap_land" in f[0] for f in found)


def test_the_planned_stub_of_a_tap_beside_the_line_meets_it_square_on():
    from edaloop import ground

    pads = [{"ref": r, "pad": n, "x": x, "y": y} for r, n, x, y in (("U1", "2", 0.0, 0.0), ("U2", "1", 10.0, 0.0), ("L1", "1", 3.0, -0.68))]
    bench = {"rf_line_width_mm": 0.36, "chain": [["A", "U1.2", "U2.1"]], "nets": {"A": ["U1.2", "L1.1", "U2.1"]}}
    lines = ground._planned_lines(bench, {"pads": pads})
    assert lines[1][0] == (3.0, -0.68) and lines[1][1] == pytest.approx((3.0, 0.0))


@pytest.mark.parametrize("value, farads", [("100n", 100e-9), ("100nF", 100e-9), ("100n 50V", 100e-9), ("4u7", 4.7e-6),
                                           ("1\u00b5F", 1e-6), ("2.2uF", 2.2e-6), ("10p", 10e-12), ("DNP", 1e9)])
def test_bypass_capacitor_values_are_read_as_written(monkeypatch, value, farads):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")
    assert ops._farads(value) == pytest.approx(farads)


# ---------------------------------------------------------------- staleness, across every check that runs here

OFFLINE = ["project_files", "rf_reference", "rf_path", "rf_preserved", "power", "thermal_field", "rules", "cascade", "requirements"]


@pytest.fixture
def offline_project(tmp_path):
    p = _rules_project(tmp_path)
    (tmp_path / "b.kicad_pro").write_text("{}")
    p.cfg["cascade"] = {"stages": [{"name": "amp", "gain_db": [[1, 20.0]], "nf_db": [[1, 1.0]]}], "freq_mhz": [1]}
    p.cfg["requirements"] = [{"id": "R1", "metric": "rules.min_track_mm", "min": 0.1}]
    for name in OFFLINE:
        checks.run_check(p, name)
    return p


@pytest.mark.parametrize("name", OFFLINE)
def test_each_check_goes_stale_when_any_file_it_recorded_changes(offline_project, name):
    p = offline_project
    ev = p.ledger.latest()[name]
    assert ev.status != "error", ev.summary           # the list above must keep running without tools
    # Recording and recomputing agree, so fresh evidence reads as current.
    assert checks.current_inputs(p, ev)
    files = [k for k in ev.inputs if k not in checks.CONFIG_DIGESTS and not k.startswith("@")]
    # cascade with no line loss reads only its stage table, so it records no file.
    assert files or name == "cascade", f"{name} recorded no files"
    for key in files:
        path = p.root / key
        before = path.read_bytes() if path.exists() else None
        if before is None:
            path.write_text("")                         # an input that appears
        else:
            path.write_bytes(before + b"\n")            # an input that changes
        try:
            assert not checks.current_inputs(p, ev), f"{name} stayed current after {key} changed"
        finally:
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        assert checks.current_inputs(p, ev), f"restoring {key} didn't make {name} current again"


@pytest.mark.parametrize("script", ["kicad_ops.py", "export_eagle.py", "channel_groups.py", "pcbfile.py"])
def test_scripts_for_kicads_python_stay_python_3_9(script):
    import ast
    # KiCad ships its own Python 3.9, and these run under it. CI's Python is newer and would accept 3.10 syntax.
    ast.parse(Path(checks.__file__).with_name(script).read_text(), feature_version=(3, 9))


# ---------------------------------------------------------------- the chain spec is data, not code

def test_a_python_chain_spec_is_refused_not_run(tmp_path):
    from edaloop.scripts.kicad_pcb import ChainSpecError, load_chains
    marker = tmp_path / "ran"
    (tmp_path / "c.py").write_text(f"open({str(marker)!r}, 'w').write('x')\nCHAINS = []\n")
    with pytest.raises(ChainSpecError, match="convert-chains"):
        load_chains(tmp_path / "c.py")
    assert not marker.exists()
    p = make(tmp_path, "rf: {chains: c.py}\n")
    ev = checks.run_check(p, "rf_reference")
    assert ev.status == "error" and "convert-chains" in ev.summary and not marker.exists()


@pytest.mark.parametrize("body, why", [
    ("chains: []\n", "non-empty"),
    ("chains:\n  - {net: RF, entry: J1, exit: J2.1}\n", "REF.PIN"),
    ("chains:\n  - {net: RF, entry: J1.1}\n", "net, entry and exit"),
    ("chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\nwidth: 0.3\n", "unknown key"),
])
def test_a_malformed_chain_spec_says_what_is_wrong(tmp_path, body, why):
    from edaloop.scripts.kicad_pcb import ChainSpecError, load_chains
    (tmp_path / "c.yaml").write_text(body)
    with pytest.raises(ChainSpecError, match=why):
        load_chains(tmp_path / "c.yaml")


def test_convert_chains_reads_back_the_same_and_never_overwrites(tmp_path):
    from edaloop.scaffold import convert_chains
    from edaloop.scripts.kicad_pcb import load_chains
    old = tmp_path / "chains_demo.py"
    old.write_text('WIDTH = 0.36\nNET_WIDTH = {"BIAS": 0.3}\n'
                   'CHAINS = [("RF", ("J1", "1"), ("U1", "2")), ("BIAS", ("L1", "2"), ("R1", "2"))]\n')
    done = convert_chains(old)
    assert done["written"].endswith("chains_demo.yaml") and done["chains"] == 2
    assert load_chains(tmp_path / "chains_demo.yaml") == (
        [("RF", ("J1", "1"), ("U1", "2")), ("BIAS", ("L1", "2"), ("R1", "2"))], 0.36, {"BIAS": 0.3})
    with pytest.raises(FileExistsError):
        convert_chains(old)


def test_init_points_at_a_python_chain_spec_it_cannot_use(tmp_path):
    (tmp_path / "chains.py").write_text("CHAINS = []\n")
    assert init(tmp_path)["convert"] == ["edaloop convert-chains chains.py"]


def test_a_missing_tool_is_named_not_a_raw_traceback(monkeypatch, tmp_path):
    monkeypatch.setattr(toolchain, "paths", lambda: {"circuitrf": str(tmp_path / "nope" / "CircuitRF.Cli")})
    with pytest.raises(toolchain.ToolMissing, match="circuitrf isn't installed.*edaloop doctor"):
        toolchain.run([str(tmp_path / "nope" / "CircuitRF.Cli"), "--version"])
    # Still a FileNotFoundError, so handlers written for that keep working.
    assert issubclass(toolchain.ToolMissing, FileNotFoundError)
    # Inside a check it's an error with the message, never a pass.
    monkeypatch.setitem(checks.REGISTRY["project_files"], "fn",
                        lambda p: toolchain.run([str(tmp_path / "nope" / "CircuitRF.Cli")]))
    p = make(tmp_path)
    ev = checks.run_check(p, "project_files")
    assert ev.status == "error" and "circuitrf isn't installed" in ev.summary


def test_rf_checks_with_no_rf_copper_say_so_rather_than_pass(tmp_path):
    # An RF net in the chain spec with no copper on the board: a placed but unrouted board.
    (tmp_path / "c.yaml").write_text('chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n  - {net: RF2, entry: J2.2, exit: J3.1}\n')
    p = make(tmp_path, "rf: {chains: c.yaml}\n")
    ev = checks.run_check(p, "rf_reference")
    assert ev.status == "fail" and any(f["id"] == "rf_reference:unrouted" and "RF2" in f["message"] for f in ev.findings)
    assert checks._no_rf_copper("x", {"RF"}, Board(tmp_path / "b.kicad_pcb").tracks) == []


def test_heat_svg_carries_a_scale_in_absolute_temperature_and_the_parts(tmp_path):
    import base64

    from edaloop import thermal
    board = tmp_path / "b.kicad_pcb"
    board.write_text(PCB.replace('(footprint "x"', '(footprint "x" (at 0 0) (property "Reference" "U1" (at 0 0 0))').replace(
        'smd rect (net', 'smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net'))
    png = tmp_path / "heat.png"     # a 1x1 PNG: the renderer embeds whatever boardfield drew
    png.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"))
    result = {"png_rise_range_c": [2.0, 12.0], "hotspot": {"x": 0.0, "y": 0.0, "temp_c": 37.0, "rise_c": 12.0}}
    svg = thermal.heat_svg(png, result, [-5, -5, 5, 5], board, tmp_path / "heat.svg", "demo").read_text()
    assert "37.0 C" in svg and "27.0 C" in svg and "rise 2.0" in svg          # ambient 25 C plus the rise, both shown
    assert ">U1<" in svg and "data:image/png;base64," in svg and "not a measurement" in svg
    del result["png_rise_range_c"]
    assert "no scale" in thermal.heat_svg(png, result, [-5, -5, 5, 5], board, tmp_path / "h2.svg", "demo").read_text()


def test_cascade_with_no_stage_table_says_so_rather_than_crash(tmp_path):
    p = make(tmp_path, "cascade: {freq_mhz: [], stages: []}\n")
    ev = checks.run_check(p, "cascade")
    assert ev.status == "fail" and ev.findings[0]["id"] == "cascade:no_stages" and "stages and freq_mhz" in ev.findings[0]["message"]

# ---------------------------------------------------------------- RF connector ground pads

UFL = "Connector_Coaxial:U.FL_Hirose_U.FL-R-SMT-1_Vertical"


def _ufl_pads(ref="J1", x0=5.0, y0=5.0):
    """The U.FL-R-SMT land as KiCad 10's footprint draws it: the centre pin, and two 2.2 x 1.05 mm ground pads."""
    return [_pad(ref, "1", "RF", x0 - 1.525, y0, 1.05, 1.0),
            _pad(ref, "2", "GND", x0, y0 - 1.475, 2.2, 1.05), _pad(ref, "2", "GND", x0, y0 + 1.475, 2.2, 1.05)]


def _ufl_keepout(ref="J1", x0=5.0, y0=5.0):
    """The footprint's own top_keepout rule area between the ground pads: no vias, tracks or pour."""
    return {"ref": ref, "name": "top_keepout", "pts": [[x0 + 1.1, y0 - 0.95], [x0 - 0.99, y0 - 0.95], [x0 - 0.99, y0 + 0.95], [x0 + 1.1, y0 + 0.95]]}


def test_rf_connectors_are_recognised_by_footprint_part_number_or_value():
    from edaloop import rf_rules
    assert rf_rules.is_rf_connector({"footprint": UFL})
    assert rf_rules.is_rf_connector({"value": "SMA edge launch"}) and rf_rules.is_rf_connector({"mpn": "U.FL-R-SMT-1(10)"})
    assert not rf_rules.is_rf_connector({"footprint": "Capacitor_SMD:C_0603_1608Metric", "value": "100n"})
    assert not rf_rules.is_rf_connector({"value": "SMAJ5.0A"})       # a TVS diode, not a connector


def test_connector_ground_pads_are_filled_unless_the_description_says_otherwise():
    from edaloop import ground
    pads = _ufl_pads() + [_pad("U1", "2", "GND", 9, 9)]
    bench = {"parts": {"J1": {"value": "U.FL input"}, "U1": {}}, "layout": {"footprints": {"J1": UFL}}}
    got = ground.maker_patterns(bench, {"pads": pads}, {})["counts"]
    assert got["J1.2"] == "fill" and "J1.1" not in got and "U1.2" not in got
    assert ground.maker_patterns(bench, {"pads": pads}, {"per_pad": {"J1": 1}})["counts"]["J1"] == 1     # a person's count wins
    assert "J1.2" not in ground.maker_patterns(bench, {"pads": pads}, {"per_pad": {"J1": 1}})["counts"]
    assert ground.maker_patterns(bench, {"pads": pads}, {}, {"connector_ground_vias": 4})["counts"]["J1.2"] == 4


def test_pad_vias_puts_as_many_vias_as_fit_on_a_connector_ground_pad(tmp_path, monkeypatch):
    from edaloop import ground
    p = make(tmp_path)
    pads = _ufl_pads()
    bench = {"parts": {"J1": {"value": "U.FL input"}}, "layout": {"footprints": {"J1": UFL}}}
    written = {}
    monkeypatch.setattr(ground, "_load", lambda p: (bench, {}))
    keepout = _ufl_keepout()
    monkeypatch.setattr(ground, "_facts", lambda board, work: {"pads": pads, "outline": [0, 0, 20, 20], "keepouts": [keepout]})
    monkeypatch.setattr(ground, "_planned_lines", lambda bench, facts, board=None: [])
    monkeypatch.setattr(ground, "_write_vias", lambda board, points, locked, work: written.setdefault("vias", points))
    out = ground.pad_vias(p)
    assert out["short_of_target"] == []
    vias = written["vias"]
    for pad in pads[1:]:
        mine = [v for v in vias if ground.pad_gap(pad, *v) <= ground.RADIUS]
        assert len(mine) >= 4, f"only {len(mine)} vias on a 2.2 x 1.05 mm ground pad"
    # Nothing in, or touching, the footprint's keepout between the pads: KiCad's DRC would object to every one.
    assert all(not ground._in_polygon(*v, keepout["pts"]) and ground._polygon_gap(*v, keepout["pts"]) >= ground.RADIUS for v in vias)
    # Every via clears the centre pin and keeps its hole pitch: filling never breaks a rule to fit one more.
    assert all(ground.pad_gap(pads[0], *v) >= ground.RADIUS + ground.CLEAR for v in vias)
    assert all(math.dist(a, b) >= ground.HOLE_PITCH for i, a in enumerate(vias) for b in vias[i + 1:])


def test_a_lone_via_on_a_connector_ground_pad_is_reported():
    from edaloop import rf_rules
    pads = _ufl_pads()
    parts = {"J1": {"value": "U.FL input", "footprint": UFL}}
    lone = [_track("GND", (5.0, 5.0 - 1.475 - 0.6), (5.0, 5.0 - 1.475 - 0.6), 0.61, kind="via"),
            _track("GND", (5.0, 5.0 + 1.475 + 0.6), (5.0, 5.0 + 1.475 + 0.6), 0.61, kind="via")]
    metrics, found = rf_rules.audit(lone, {"pads": pads}, [], [], parts, (1.0, 2.0), "In1.Cu", {}, 4)
    assert len(metrics["connector_ground_thin"]) == 2 and any(f[0] == "rf_layout:connector_ground" for f in found)
    _, found = rf_rules.audit(lone, {"pads": pads}, [], [], parts, (1.0, 2.0), "In1.Cu", {}, 4, {"connector_ground_min_vias": 1})
    assert not any(f[0] == "rf_layout:connector_ground" for f in found)       # the floor is a person's setting


def test_no_via_is_placed_in_a_keepout_rule_area():
    from edaloop import ground
    field = ground.Field({"pads": [], "outline": [0, 0, 20, 20], "keepouts": [_ufl_keepout()]}, [], [], [])
    assert not field.clear(5.0, 5.0)                     # inside
    assert not field.clear(5.0, 5.0 - 0.95 - 0.2)         # outside, but the ring would overlap the edge
    assert field.clear(5.0, 5.0 - 0.95 - ground.RADIUS - 0.01)


def test_no_via_is_placed_on_a_footprints_own_ground_hole():
    # lband_element's TT1224 land pattern carries its own ground vias as pads, and its filters have plated ground holes.
    # ground placed vias on top of them (holes co-located) and 0.16 mm from them (hole to hole), as only other nets' pads were obstacles.
    from edaloop import ground
    hole = {"ref": "U1", "pad": "2", "net": "GND", "x": 10.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0, "drill": 0.3}
    field = ground.Field({"pads": [hole], "outline": [0, 0, 20, 20]}, [], [], [])
    assert not field.clear(10.0, 10.0)                                   # co-located
    gap = ground.HOLE_PITCH - ground.DRILL                               # the gap two of its own vias keep
    edge = (ground.DRILL + 0.3) / 2 + gap
    assert not field.clear(10.0 + edge - 0.01, 10.0)
    assert field.clear(10.0 + edge + 0.01, 10.0)
    # An SMD ground pad has no hole, so a via may still weld to it.
    smd = {**hole, "drill": 0}
    assert ground.Field({"pads": [smd], "outline": [0, 0, 20, 20]}, [], [], []).clear(10.0 + 0.5, 10.0)


def test_no_via_is_placed_inside_a_pads_own_clearance():
    # KiCad's TT1224 PL-258 land pattern asks for 0.94 mm round its RF pads. ground used the 0.2 mm net class, so a via landed
    # 0.56 mm from lband_element's limiter output.
    from edaloop import ground
    rf = {"ref": "U1", "pad": "4", "net": "LIM", "x": 10.0, "y": 10.0, "w": 0.6, "h": 0.6, "rot": 0, "drill": 0, "clearance": 0.9398}
    field = ground.Field({"pads": [rf], "outline": [0, 0, 20, 20]}, [], [], [])
    at = 10.0 + 0.3 + ground.RADIUS
    assert not field.clear(at + 0.5, 10.0)
    assert field.clear(at + 0.9398 + 0.01, 10.0)
    # With no override, the net class still rules.
    plain = ground.Field({"pads": [{**rf, "clearance": None}], "outline": [0, 0, 20, 20]}, [], [], [])
    assert plain.clear(at + ground.CLEAR + 0.01, 10.0)


def test_make_names_missing_tools_before_it_places_anything(tmp_path, monkeypatch):
    from edaloop import boardgen
    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": str(tmp_path / "kicad-cli"), "kicad_python": str(tmp_path / "py"),
                                                     "kicad_backend": "swig", "circuitrf": str(tmp_path / "crf"), "krt": str(tmp_path / "krt")})
    (tmp_path / "kicad-cli").write_text("")
    (tmp_path / "py").write_text("")
    out = tmp_path / "board"
    got = boardgen.make(Path("unused.yaml"), out, [])
    assert got["made"] is False and got["stopped_at"] == "preflight"
    assert {m["tool"] for m in got["missing"]} == {"circuitRF", "KiCadRoutingTools"}
    assert not out.exists()                     # nothing placed, nothing written


def test_power_reaches_loads_through_a_through_hole_source_on_an_inner_layer():
    from types import SimpleNamespace

    from edaloop import power
    seg = lambda a, b, layer: SimpleNamespace(net="VDD", start=a, end=b, width=0.3, layer=layer, kind="segment", drill=0)
    via = SimpleNamespace(net="VDD", start=(5.0, 0.0), end=(5.0, 0.0), width=0.6, layer="F.Cu", kind="via", drill=0.3)
    # The supply leaves a through-hole header pin on In2.Cu, then comes up by a via to the load on top.
    tracks = [seg((0.0, 0.0), (5.0, 0.0), "In2.Cu"), via, seg((5.0, 0.0), (8.0, 0.0), "F.Cu")]
    pads = {"P1.1": (0.0, 0.0, 0.8, 0.8), "L1.2": (8.0, 0.0, 0.4, 0.4)}
    layers = power.pad_layers([{"name": "P1.1", "layers": ["*.Cu"]}, {"name": "L1.2", "layers": ["F.Cu"]}],
                              ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    assert layers["P1.1"] == ("B.Cu", "F.Cu", "In1.Cu", "In2.Cu") and layers["L1.2"] == ("F.Cu",)
    kw = dict(thickness_um={"F.Cu": 35, "In2.Cu": 35, "B.Cu": 35}, board_height_mm=1.6)
    assert power.solve_rail("VDD", tracks, pads, "P1.1", {"L1.2": 0.2}, pad_layer_map=layers, **kw).connected
    # Without the pad's real layers, the header pin never meets its own inner track.
    assert not power.solve_rail("VDD", tracks, pads, "P1.1", {"L1.2": 0.2}, **kw).connected


def test_power_is_sized_wider_when_it_may_run_on_an_inner_layer():
    from edaloop.route_classes import power_widths
    rails = [{"net": "VDD", "loads": {"L1.2": 2.0}}]      # enough current that neither width sits on the 0.2 mm floor
    outer = power_widths(rails, 35.0, 10.0)["VDD"]
    inner = power_widths(rails, 35.0, 10.0, outer=False)["VDD"]
    assert inner > outer * 2       # IPC-2221's inner constant is half the outer one, and width goes roughly as its square


def test_an_eagle_hole_imports_without_copper():
    from edaloop import evaluate

    # KiCad's Eagle import makes a bare <hole> an unplated pad wider than its drill on every copper layer, which DRC reads as copper.
    pcb = """(kicad_pcb (footprint "L:PI"
\t\t(pad "" np_thru_hole circle
\t\t\t(at -22.86 0)
\t\t\t(size 2.508 2.508)
\t\t\t(drill 2)
\t\t\t(layers "*.Cu" "*.Mask"))
\t\t(pad "" np_thru_hole circle
\t\t\t(at 0 0)
\t\t\t(size 3 3)
\t\t\t(drill 3)
\t\t\t(layers "*.Cu" "*.Mask"))
\t\t(pad "1" thru_hole circle
\t\t\t(at -24.13 1.27)
\t\t\t(size 1.408 1.408)
\t\t\t(drill 0.9)
\t\t\t(layers "*.Cu" "*.Mask"))))"""
    fixed, n = evaluate.eagle_holes(pcb)
    assert n == 1
    assert "(size 2 2)" in fixed and "(size 2.508 2.508)" not in fixed
    assert "(size 3 3)" in fixed and "(size 1.408 1.408)" in fixed     # a bare hole and a plated pad are left alone
    # The general repair also runs on native KiCad copies, where a ring round an unplated hole may be meant, so it mustn't do this.
    assert "(size 2.508 2.508)" in evaluate.repair(pcb, None)


def test_eagle_approvals_are_counted_not_waived(tmp_path):
    from edaloop import evaluate

    f = tmp_path / "b.brd"
    f.write_text('<eagle><drawing><board><signals/><errors><approved hash="4,1,a"/><approved hash="4,16,b"/></errors></board></drawing></eagle>')
    assert evaluate.read_eagle(f)["approved"] == 2


def _fake_drc(monkeypatch, violations, unconnected=()):
    def run(cmd, **kw):
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_text(json.dumps({"violations": violations, "unconnected_items": list(unconnected), "schematic_parity": [], "kicad_version": "test"}))

        class Done:
            returncode, stdout, stderr = 0, "", ""
        return Done()
    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": "kicad-cli"})
    monkeypatch.setattr(toolchain, "run", run)


def test_drc_finding_names_every_item(tmp_path, monkeypatch):
    p = make(tmp_path)
    _fake_drc(monkeypatch, [{"type": "clearance", "severity": "error", "description": "Clearance violation (actual 0.0000 mm)",
                             "items": [{"description": "Pad 1 [GND] of SJ6 on F.Cu"}, {"description": "Pad WIRE [<no net>] of SJ6 on F.Cu"}]}])
    ev = checks.run_check(p, "drc")
    msg = next(f["message"] for f in ev.findings if f["id"] == "drc:clearance")
    # The second item decides what this is: copper inside a footprint that the import left on no net.
    assert "[GND] of SJ6" in msg and "[<no net>]" in msg


def test_known_drc_sets_footprint_copper_apart_and_reports_approvals(tmp_path, monkeypatch):
    from edaloop import evaluate

    make(tmp_path)
    _fake_drc(monkeypatch, [
        {"type": "clearance", "severity": "error", "description": "Clearance violation", "items": [{"description": "Pad 1 [GND] of SJ6"}, {"description": "Pad WIRE [<no net>] of SJ6"}]},
        {"type": "hole_clearance", "severity": "error", "description": "Hole clearance violation", "items": [{"description": "PTH pad 1 [3.3V] of RPI1"}, {"description": "NPTH pad of RPI1"}]}])
    rows = {r["item"]: r for r in evaluate.checks_score({}, tmp_path, None, approved=16)}
    assert rows["known.opens"]["result"] == "pass"
    drc = rows["known.drc"]
    assert drc["result"] == "gap"           # an Eagle approval has no name or reason, so it can't make a pass
    assert drc["text"].startswith("1 rule errors") and "hole_clearance" in drc["text"] and "1 more from footprint copper" in drc["text"]
    assert "approves 16 DRC errors" in drc["text"]
    assert "Warnings: {}" in drc["text"]     # both findings are errors, so neither is counted as a warning


def test_drc_marks_what_the_kicad_project_excludes_but_never_waives_it(tmp_path, monkeypatch):
    from edaloop import evaluate

    p = make(tmp_path)
    # The designer excluded a hole clearance inside a USB connector's own footprint. A later KiCad puts the marker elsewhere, so it no
    # longer applies the exclusion, but the items are the same two. Another error, on items nobody excluded, stays as it is.
    (tmp_path / "b.kicad_pro").write_text(json.dumps({"board": {"design_settings": {"drc_exclusions": [
        ["hole_clearance|154450000|49505000|b42565bd|ff04c100", ""], "copper_edge_clearance|1|2|aaaa|00000000-0000-0000-0000-000000000000"]}}}))
    hole = {"type": "hole_clearance", "severity": "error", "description": "Hole clearance violation",
            "items": [{"description": "Pad B12 [GND] of J4 on F.Cu", "uuid": "ff04c100"}, {"description": "NPTH pad of J4", "uuid": "b42565bd"}]}
    edge = {"type": "copper_edge_clearance", "severity": "error", "excluded": True, "description": "Board edge clearance violation",
            "items": [{"description": "Segment on Edge.Cuts", "uuid": "aaaa"}]}
    zones = {"type": "zones_intersect", "severity": "error", "description": "Copper zones intersect",
             "items": [{"description": "Zone [+6V] on In4.Cu", "uuid": "z1"}, {"description": "Zone [+6V] on In4.Cu", "uuid": "z2"}]}
    _fake_drc(monkeypatch, [hole, edge, zones])
    ev = checks.run_check(p, "drc")
    assert ev.status == "fail" and ev.metrics["excluded_in_project"] == 2 and ev.metrics["exclusions_kicad_missed"] == 1
    marked = [f for f in ev.findings if f["message"].endswith(checks.PROJECT_EXCLUDED)]
    assert sorted(f["id"] for f in marked) == ["drc:copper_edge_clearance", "drc:hole_clearance"]
    assert all(f["severity"] == "error" and not f["waived_by"] for f in ev.findings)
    assert checks.project_drc_exclusions(tmp_path / "b.kicad_pro") == {("hole_clearance", frozenset({"b42565bd", "ff04c100"})),
                                                                       ("copper_edge_clearance", frozenset({"aaaa"}))}
    assert checks.project_drc_exclusions(tmp_path / "missing.kicad_pro") == set()
    drc = next(r for r in evaluate.checks_score({}, tmp_path, None) if r["item"] == "known.drc")
    assert drc["result"] == "gap" and drc["text"].startswith("1 rule errors") and "zones_intersect" in drc["text"]
    assert "2 more the released project excludes in KiCad" in drc["text"] and "1 of them matched by their items" in drc["text"]
    _fake_drc(monkeypatch, [hole, edge])
    drc = next(r for r in evaluate.checks_score({}, tmp_path, None) if r["item"] == "known.drc")
    assert drc["result"] == "pass" and drc["text"].startswith("0 rule errors")


def test_known_opens_sets_apart_only_pads_under_their_own_footprint_copper(tmp_path, monkeypatch):
    from edaloop import evaluate

    make(tmp_path)
    def violation(a, b):
        return {"type": "clearance", "severity": "error", "description": "Clearance violation", "items": [{"description": a}, {"description": b}]}
    def gap(pad):
        return {"description": "Missing connection between items", "items": [{"description": pad}, {"description": "Zone [GND] on F.Cu, priority 6"}]}
    _fake_drc(monkeypatch, [violation("Pad 61 [GND] of U6 on F.Cu", "Polygon [<no net>] of U6 on F.Cu"),
                            violation("Pad 3 [GND] of U7 on F.Cu", "Polygon [<no net>] of U9 on F.Cu")],     # someone else's copper
              [gap("Pad 61 [GND] of U6 on F.Cu"), gap("Pad 3 [GND] of U7 on F.Cu"), gap("Pad 1 [VBUS] of J1 on F.Cu")])
    opens = next(r for r in evaluate.checks_score({}, tmp_path, None) if r["item"] == "known.opens")
    assert opens["result"] == "gap" and opens["text"].startswith("2 open connections")
    assert "1 more at pads under footprint copper" in opens["text"] and "U6.61" in opens["text"] and "U7.3" not in opens["text"]
    _fake_drc(monkeypatch, [violation("Pad 61 [GND] of U6 on F.Cu", "Polygon [<no net>] of U6 on F.Cu")], [gap("Pad 61 [GND] of U6 on F.Cu")])
    opens = next(r for r in evaluate.checks_score({}, tmp_path, None) if r["item"] == "known.opens")
    assert opens["result"] == "pass" and opens["text"].startswith("0 open connections") and "U6.61" in opens["text"]


def test_a_missing_rule_pack_says_where_to_point(tmp_path, monkeypatch):
    p = make(tmp_path)
    monkeypatch.setattr(toolchain, "paths", lambda: {"rule_pack": str(tmp_path / "no-pack")})
    ev = checks.run_check(p, "rules")
    assert ev.status == "error" and "summit_standard.yaml" in ev.summary
    assert "Set rule_pack in the toolchain config" in ev.summary      # where to point edaloop, not a bare FileNotFoundError


def test_em_hops_plots_each_hops_sparameters(tmp_path):
    import numpy as np
    import skrf

    from edaloop import em_hops
    freq = skrf.Frequency(0.9, 1.6, 8, "GHz")
    paths = {}
    for net, gamma in (("IN", 0.004), ("OUT", 0.035)):
        s = np.zeros((8, 2, 2), complex)
        s[:, 0, 0] = s[:, 1, 1] = gamma
        s[:, 0, 1] = s[:, 1, 0] = 0.998
        paths[net] = tmp_path / f"{net}.s2p"
        skrf.Network(frequency=freq, s=s).write_touchstone(str(paths[net].with_suffix("")))
    svg = em_hops.sparams_svg(paths, 1.0e9, 1.5e9, tmp_path / "s.svg", "demo").read_text()
    assert svg.count("<polyline") == 4 and ">IN<" in svg and ">OUT<" in svg     # S11 and S21 for each hop
    assert not re.search(r">-0\.0+<", svg) and "not a measurement" in svg     # no negative zero on a tick


def test_a_hierarchical_nets_touchstone_file_stays_in_its_folder(tmp_path):
    from edaloop import checks

    # LimeRFE's nets are named like /RX_H/RF_4_OUT. Joined to the folder as they stood, they named /RX_H/RF_4_OUT.s2p, outside it.
    taken: set[str] = set()
    names = [checks.net_file_name(n, ".s2p", taken) for n in ("/RX_H/RF_4_OUT", "RX_H_RF_4_OUT", "Net-(C3-Pad2)", "..", "IN")]
    assert names[0] == "RX_H_RF_4_OUT.s2p" and names[1].startswith("RX_H_RF_4_OUT-") and names[1] != names[0]
    assert names[2] == "Net-_C3-Pad2.s2p" and names[3] == "net.s2p" and names[4] == "IN.s2p"
    for name in names:
        assert (tmp_path / name).resolve().parent == tmp_path.resolve()


def test_a_kicad_copy_closes_outline_gaps_that_are_only_rounding():
    from edaloop import evaluate

    def line(a, b):
        return f'\t(gr_line\n\t\t(start {a[0]} {a[1]})\n\t\t(end {b[0]} {b[1]})\n\t\t(stroke\n\t\t\t(width 0.2)\n\t\t)\n\t\t(layer "Edge.Cuts")\n\t)\n'

    def arc(a, m, b):
        return f'\t(gr_arc\n\t\t(start {a[0]} {a[1]})\n\t\t(mid {m[0]} {m[1]})\n\t\t(end {b[0]} {b[1]})\n\t\t(layer "Edge.Cuts")\n\t)\n'
    # LimeRFE's outline, drawn in KiCad 4, has ends that miss the next by 10 to 57 um. KiCad 10 calls it open and refills no pour.
    # A footprint's own Edge.Cuts drawing, a fab-layer line and a real 2 mm gap are left alone.
    pcb = ("(kicad_pcb\n" + line((0, 0), (10.0254, 0)) + line((10, 0), (10, 9)) + arc((10, 9), (9.7, 9.7), (9, 10.03))
           + line((9, 10), (0, 10)) + line((0, 10), (0, 0))
           + line((20, 0), (30, 0)) + line((32, 0), (32, 5))
           + '\t(footprint "x"\n\t\t(gr_line\n\t\t\t(start 50 0)\n\t\t\t(end 51 0)\n\t\t\t(layer "Edge.Cuts")\n\t\t)\n\t)\n'
           + '\t(gr_line\n\t\t(start 60 0)\n\t\t(end 61 0)\n\t\t(layer "F.Fab")\n\t)\n' + ")\n")
    fixed, gaps = evaluate.close_outline(pcb)
    assert sorted(gaps) == [0.0254, 0.03]
    assert "(end 10.000000 0.000000)" in fixed and "(start 9.000000 10.030000)" in fixed       # lines move, the arc stays as drawn
    assert "(end 30 0)" in fixed and "(start 32 0)" in fixed     # 2 mm is a real gap
    assert "(start 50 0)" in fixed and "(start 60 0)" in fixed and parse_sexpr(fixed)


def test_an_eagle_wire_lying_on_the_outline_is_dropped():
    from edaloop import evaluate

    def line(a, b, layer="Edge.Cuts"):
        return f'\t(gr_line\n\t\t(start {a[0]} {a[1]})\n\t\t(end {b[0]} {b[1]})\n\t\t(stroke\n\t\t\t(width 0.05)\n\t\t)\n\t\t(layer "{layer}")\n\t)\n'
    # Eagle's Dimension layer can carry a short wire over a longer edge. Eagle cuts the same board, and KiCad reads the outline as open.
    pcb = ("(kicad_pcb\n" + line((0, -27.7), (0, -3)) + line((0, -19.558), (0, -19.685)) + line((3, 0), (62, 0)) + line((3, 0), (62, 0))
           + line((0, -10), (0, -5), "F.SilkS") + line((0, -2), (0, -1)) + ")\n")
    fixed, n = evaluate.eagle_outline(pcb)
    assert n == 2              # the short wire on the left edge, and one of two identical edges
    assert "(start 0 -19.558)" not in fixed and fixed.count("(start 3 0)") == 1
    assert "(start 0 -27.7)" in fixed and "(start 0 -10)" in fixed      # the edge it lay on, and silk, stay
    assert "(start 0 -2)" in fixed                                      # a wire beyond the edge's end isn't on it
    assert fixed.count("(gr_line") == 4 and parse_sexpr(fixed)


def test_shipped_testbenches_find_their_land_patterns_with_nothing_fetched():
    # lband_element and cband_element name RFLib_FP and CBandLib_FP. The bundled stand-ins cover every one, and say where they came from.
    import re

    import yaml

    from edaloop import boardgen
    for bench in ("lband_element", "cband_element"):
        spec = yaml.safe_load((Path(__file__).parents[1] / "testbenches" / f"{bench}.yaml").read_text())
        for ref, fp in spec["layout"]["footprints"].items():
            lib, name = fp.split(":")
            if lib in ("RFLib_FP", "CBandLib_FP"):
                f = boardgen.BUNDLED_FOOTPRINTS / f"{lib}.pretty" / f"{name}.kicad_mod"
                assert f.is_file(), f"{bench} {ref}: no bundled {fp}"
                text = f.read_text()
                assert text.startswith(f'(footprint "{name}"') and "edaloop stand-in. From " in text
    # The FV1206's plated ground holes keep a 0.178 mm ring on their 0.61 mm pads.
    fv = (boardgen.BUNDLED_FOOTPRINTS / "RFLib_FP.pretty" / "LFCN_FV1206.kicad_mod").read_text()
    assert re.findall(r"\(drill ([0-9.]+)\)", fv) == ["0.254", "0.254"]


def test_a_description_can_set_em_hops_settings():
    import yaml

    from edaloop import boardgen
    bench = yaml.safe_load((Path(__file__).parents[1] / "testbenches" / "cband_element.yaml").read_text())
    hops = boardgen.project_yaml(bench, "cband_element", "chains_cband_element.yaml")["em_hops"]
    assert hops["solver"] == {"solver": "emerge", "quality": "Standard"}
    assert hops["min_rl_db"] == 15 and hops["nets"]
    demo = yaml.safe_load((Path(__file__).parents[1] / "testbenches" / "gain_block_demo.yaml").read_text())
    assert boardgen.project_yaml(demo, "gain_block_demo", "chains_gain_block_demo.yaml")["em_hops"]["solver"]["quality"] == "Accurate"


# ---------------------------------------------------------------- what evidence is tied to, beyond the design

def test_evidence_without_a_check_identity_is_stale(tmp_path):
    # Written before identities were recorded, or by hand: nothing says which logic produced it.
    p = make(tmp_path)
    ev = Evidence("project_files", "pass", "", {"b.kicad_pcb": sha_file(tmp_path / "b.kicad_pcb")})
    assert not checks.current_inputs(p, ev)
    ev.inputs.update(checks.check_identity("project_files"))
    assert checks.current_inputs(p, ev)


def test_a_new_check_version_makes_its_old_evidence_stale(tmp_path, monkeypatch):
    p = make(tmp_path)
    ev = checks.run_check(p, "project_files")
    assert ev.inputs[checks.CHECK_KEY] == "project_files v1" and checks.current_inputs(p, ev)
    monkeypatch.setitem(checks.REGISTRY["project_files"], "version", 2)
    assert not checks.current_inputs(p, ev)
    assert checks.gate_state(p)[0]["state"] == "stale"


def test_a_reinstalled_or_new_tool_makes_evidence_stale(tmp_path, monkeypatch):
    p = make(tmp_path)
    tool = tmp_path / "kicad-cli"
    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": str(tool)})
    ev = Evidence("drc", "pass", "", {"drc_config": checks._config(p, "drc_config"), **checks.check_identity("drc")})
    assert ev.inputs[checks.TOOL_KEY + "kicad_cli"] == checks.ABSENT and checks.current_inputs(p, ev)
    tool.write_text("v10")                              # installed since
    assert not checks.current_inputs(p, ev)
    ev.inputs.update(checks.check_identity("drc"))
    assert checks.current_inputs(p, ev)
    os.utime(tool, ns=(1, 1))                           # upgraded in place
    assert not checks.current_inputs(p, ev)


def test_a_crash_stays_an_error_to_fix_not_a_stale_result_to_rerun(tmp_path, monkeypatch):
    p = make(tmp_path)
    def boom(_):
        raise RuntimeError("tool fell over")
    monkeypatch.setitem(checks.REGISTRY["project_files"], "fn", boom)
    assert checks.run_check(p, "project_files").status == "error"
    assert checks.gate_state(p)[0]["state"] == "error"
    assert controller.next_action(p)["action"] == "fix"


def test_every_check_tells_an_agent_what_to_do_about_it():
    assert sorted(set(checks.REGISTRY) - set(controller.REMEDY)) == []
    assert all(controller.REMEDY[name].strip() for name in checks.REGISTRY)


# ---------------------------------------------------------------- waivers

@pytest.mark.parametrize("match", ["*", "*:x", "rf_*:fence", "no_such_check:x", "drc", "drc:"])
def test_a_waiver_must_name_one_real_check(tmp_path, match):
    p = make(tmp_path, f"waivers:\n  - {{match: '{match}', any_reading: true, by: Pat, reason: reviewed}}\n")
    with pytest.raises(ProjectError, match="exact name"):
        p.waivers()


@pytest.mark.parametrize("binding", ["", "message: x, any_reading: true,"])
def test_a_waiver_is_bound_to_a_reading_or_says_it_accepts_any(tmp_path, binding):
    p = make(tmp_path, f"waivers:\n  - {{match: 'project_files:x', {binding} by: Pat, reason: reviewed}}\n")
    with pytest.raises(ProjectError, match="any_reading"):
        p.waivers()


def test_a_waiver_bound_to_a_reading_lapses_when_the_reading_changes(tmp_path):
    p = make(tmp_path)
    found = checks.run_check(p, "project_files").findings[0]
    p.cfg["waivers"] = [{"match": found["id"], "message": found["message"], "by": "Pat", "reason": "reviewed"}]
    ev = checks.run_check(p, "project_files")
    assert ev.findings[0]["waived_by"] == "Pat" and checks.withdrawn_waivers(p, ev) == []
    ev.findings[0]["message"] += ", and worse"          # what a re-run on a changed board would report
    assert checks.withdrawn_waivers(p, ev)
    assert not p.apply_waivers([checks.Finding(found["id"], found["message"] + ", and worse")])[0].waived_by


def test_a_dated_waiver_lapses_after_its_date(tmp_path):
    p = make(tmp_path, "waivers:\n  - {match: 'project_files:*', any_reading: true, until: 2026-01-31, by: Pat, reason: until rev B}\n")
    w = p.waivers()[0]
    import datetime
    assert w.applies("project_files:x", "m", datetime.date(2026, 1, 31))
    assert not w.applies("project_files:x", "m", datetime.date(2026, 2, 1))
    ev = checks.run_check(p, "project_files")           # run after the date, so nothing is waived
    assert not any(f["waived_by"] for f in ev.findings)
    p.cfg["waivers"][0]["until"] = "next spring"
    with pytest.raises(ProjectError, match="until must be a date"):
        p.waivers()


def test_a_suggested_waiver_quotes_each_reading_and_the_requirement_it_misses():
    project = type("P", (), {"section": lambda self, name: {"max_spread_pct": 2},
                             "cfg": {"requirements": [{"id": "R6", "metric": "em_crosscheck.spread_pct", "max": 2},
                                                      {"id": "R1", "metric": "drc.errors", "max": 0}]}})()
    ev = type("E", (), {"metrics": {"spread_pct": 7.4, "reference": {"z0_ohm": 50.1, "backs": ["a", "b"]},
                                    "diagnosis": {"verdict": "outlier", "outliers": ["c"], "agreeing": ["a", "b"]}}})()
    step = controller._needs_person(project, "em_crosscheck", ev, [{"id": "em_crosscheck:c:outlier", "message": "c reads 54 ohm"}])
    waivers = step["if_waived"]["add_to_edaloop_yaml"]["waivers"]
    assert [(w["match"], w["message"]) for w in waivers] == [("em_crosscheck:c:outlier", "c reads 54 ohm"),
                                                            ("requirements:R6", "R6: em_crosscheck.spread_pct = 7.4, limit [None, 2]")]


# ----------------------------------------------------------------------------------------------- placement critic

def _fp(ref, x, y, pads, value=""):
    """A footprint: pads as (num, dx, dy, w, h, net)."""
    body = "".join(f' (pad "{n}" smd rect (at {dx} {dy}) (size {w} {h}) (layers "F.Cu") (net "{net}"))' for n, dx, dy, w, h, net in pads)
    return f' (footprint "x" (at {x} {y}) (property "Reference" "{ref}") (property "Value" "{value}"){body})\n'


def _critique(tmp_path, footprints, chains=(), parts=None, **kw):
    from edaloop.placement import critique
    from edaloop.scripts.kicad_pcb import Board as Geo
    (tmp_path / "p.kicad_pcb").write_text("(kicad_pcb (version 20241229)\n" + "".join(footprints) + ")\n")
    return critique(Geo(str(tmp_path / "p.kicad_pcb")), list(chains), 0.3, {}, parts=parts, **kw)


def _ends(a, z):
    return tuple(a.split(".")), tuple(z.split("."))


def test_critic_passes_a_clear_rf_hop_and_reports_one_a_part_blocks(tmp_path):
    hop = [_fp("U1", 0, 0, [("1", 0, 0, 1, 1, "RF")]), _fp("U2", 10, 0, [("1", 0, 0, 1, 1, "RF")])]
    clear = _critique(tmp_path, hop, [("RF", *_ends("U1.1", "U2.1"))])
    assert not clear.findings and clear.metrics["rf_hops_over"] == 0
    # A 4 mm wide pad on another net square across the line: the shortest way round is well over 5%.
    blocked = _critique(tmp_path, hop + [_fp("R1", 5, 0, [("1", 0, 0, 1, 4, "X"), ("2", 0, 5, 1, 1, "X")])],
                        [("RF", *_ends("U1.1", "U2.1"))])
    over = [f for f in blocked.findings if f[0] == "placement:rf:RF:over_floor"]
    assert over and over[0][2] == "error" and "in the way" in over[0][1]
    assert blocked.metrics["rf_estimate_mm"] > 10.5 and blocked.cost > clear.cost
    # The finding names the parts a fix would move or turn, so no reader has to map the net to them.
    assert "parts U1, U2" in over[0][1] and blocked.metrics["rf_parts_by_net"] == {"RF": ["U1", "U2"]}
    assert clear.metrics["rf_parts_by_net"] == {} and clear.hops[0]["parts"] == ["U1", "U2"]


def test_critic_routes_a_net_named_on_several_rows_as_one_tree(tmp_path):
    star = [_fp("A", 0, 0, [("1", 0, 0, 1, 1, "SUM")]), _fp("B", 0, 10, [("1", 0, 0, 1, 1, "SUM")]),
            _fp("J", 10, 5, [("1", 0, 0, 1, 1, "SUM")])]
    c = _critique(tmp_path, star, [("SUM", *_ends("A.1", "J.1")), ("SUM", *_ends("B.1", "J.1"))])
    assert c.metrics["rf_hops"] == 1
    # The second arm joins the first part way along, as a router would: shorter than two separate arms of
    # sqrt(125) = 11.2 each, and no shorter than the Steiner tree of the three pads (about 19.3).
    assert 19.0 < c.metrics["rf_estimate_mm"] < 22.0


def _qfn_row(net_of):
    """Pins 1-4 along the bottom of a 4 mm part at 0.5 mm pitch, pointing down, and a pad on the far side."""
    pins = [(str(i + 1), -0.75 + 0.5 * i, 2.0, 0.25, 0.8, net_of[i]) for i in range(4)]
    return pins + [(str(i + 5), -0.75 + 0.5 * i, -2.0, 0.25, 0.8, f"N{i + 5}") for i in range(4)]


def test_critic_reports_dedicated_caps_out_of_pin_order(tmp_path):
    ic = _fp("U1", 0, 0, _qfn_row(["A1", "A2", "A3", "A4"]))
    in_order = [_fp(f"C{i + 1}", -1.5 + 1.0 * i, 4.0, [("1", 0, -0.4, 0.5, 0.5, f"A{i + 1}"), ("2", 0, 0.4, 0.5, 0.5, "GND")])
                for i in range(4)]
    good = _critique(tmp_path, [ic, *in_order])
    assert good.metrics["escape_problems"] == 0
    swapped = [_fp("C1", 1.5, 4.0, [("1", 0, -0.4, 0.5, 0.5, "A1"), ("2", 0, 0.4, 0.5, 0.5, "GND")]),
               *in_order[1:3], _fp("C4", -1.5, 4.0, [("1", 0, -0.4, 0.5, 0.5, "A4"), ("2", 0, 0.4, 0.5, 0.5, "GND")])]
    bad = _critique(tmp_path, [ic, *swapped])
    assert bad.metrics["escape_problems"] > 0
    assert any("out of pin order" in f[1] and "C1" in f[1] and "C4" in f[1] for f in bad.findings)
    # A cap on the far side of the part: its escape has to cross the part's other pins.
    far = _critique(tmp_path, [ic, _fp("C9", 0.6, -4.0, [("1", 0, 0.4, 0.5, 0.5, "A1"), ("2", 0, -0.4, 0.5, 0.5, "GND")])])
    assert any(f[0] == "placement:escape:U1.1" for f in far.findings)


def test_critic_reports_a_net_crossing_an_rf_line_beside_a_limiter(tmp_path):
    rf = [_fp("J1", 0, 0, [("1", 0, 0, 1, 1, "RF")]), _fp("U7", 10, 0, [("1", 0, 0, 1, 1, "RF"), ("2", 0, 1.5, 1, 1, "GND")])]
    crossing = [_fp("R1", 9.0, -4, [("1", 0, 0, 0.6, 0.6, "SDA"), ("2", 1, 0, 0.6, 0.6, "Y")]),
                _fp("R2", 9.0, 4, [("1", 0, 0, 0.6, 0.6, "SDA"), ("2", 1, 0, 0.6, 0.6, "Z")])]
    chains = [("RF", *_ends("J1.1", "U7.1"))]
    c = _critique(tmp_path, rf + crossing, chains, parts={"U7": {"value": "RLM-33+ limiter"}})
    assert c.metrics["rf_crossings"] >= 1 and c.metrics["limiter_crossings"] == 1
    assert any(f[0] == "placement:limiter:U7:SDA" for f in c.findings)
    away = [_fp(r[0], 2.0, y, [("1", 0, 0, 0.6, 0.6, "SDA"), ("2", 1, 0, 0.6, 0.6, r[1])]) for r, y in ((("R1", "Y"), -4), (("R2", "Z"), 4))]
    assert _critique(tmp_path, rf + away, chains, parts={"U7": {"value": "RLM-33+ limiter"}}).metrics["limiter_crossings"] == 0


def test_critic_congestion_reads_demand_against_supply(tmp_path):
    # Forty nets each spanning the same 2 mm box: 40 mm of wire per 4 mm2 against a 1-layer supply of 2.5 mm per mm2.
    crowd = [_fp(f"R{i}", 0, 0, [("1", 0, 0, 0.1, 0.1, f"N{i}"), ("2", 2, 2, 0.1, 0.1, f"N{i}")]) for i in range(40)]
    c = _critique(tmp_path, crowd, route_layers=1)
    assert c.metrics["peak_utilisation"] > 1 and c.metrics["overflow"] > 0
    assert any(f[0].startswith("placement:congestion") for f in c.findings)
    assert _critique(tmp_path, crowd[:2], route_layers=1).metrics["overflow"] == 0


def test_placement_check_runs_in_the_place_stage_and_goes_stale_with_its_config(tmp_path):
    (tmp_path / "b.kicad_pcb").write_text("(kicad_pcb (version 20241229)\n" + _fp("U1", 0, 0, [("1", 0, 0, 1, 1, "RF")])
                                          + _fp("U2", 10, 0, [("1", 0, 0, 1, 1, "RF")]) + ")\n")
    (tmp_path / "c.yaml").write_text("chains:\n  - {net: RF, entry: U1.1, exit: U2.1}\n")
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\ngate: [placement]\nrf: {chains: c.yaml}\n")
    p = Project(tmp_path)
    assert checks.REGISTRY["placement"]["stage"] == "place"
    ev = checks.run_check(p, "placement")
    assert ev.status == "pass" and "placement_config" in ev.inputs and ev.metrics["rf_hops"] == 1
    assert checks.current_inputs(p, ev)
    p.cfg["placement"] = {"clearance_mm": 0.3}
    assert not checks.current_inputs(p, ev)


def test_an_inner_track_end_off_a_vias_centre_moves_onto_it_before_the_strip(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")
    ends = [("near", 10.304, 10.0, 0.2), ("centre", 10.0, 10.0, 0.2), ("inside", 10.2, 10.0, 0.2), ("edge", 10.405, 10.0, 0.2),
            ("away", 10.41, 10.0, 0.2)]
    # A 0.61 mm via: an end whose 0.2 mm track reaches the ring (within 0.405 mm) moves; one already central, or clear of it, doesn't.
    assert ops.ends_to_centre((10.0, 10.0), 0.61, ends) == ["near", "inside", "edge"]


_STRIP_BOARD = '''
import pcbnew, sys
b = pcbnew.BOARD(); b.SetCopperLayerCount(4)
net = pcbnew.NETINFO_ITEM(b, "N"); b.Add(net)
def mm(x, y): return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
for layer, a, c, locked in ((pcbnew.F_Cu, (5, 10), (10, 10), False), (pcbnew.In2_Cu, (10 + float(sys.argv[2]), 10), (15, 10), sys.argv[3] == "1")):
    t = pcbnew.PCB_TRACK(b); t.SetLayer(layer); t.SetStart(mm(*a)); t.SetEnd(mm(*c)); t.SetWidth(pcbnew.FromMM(0.2)); t.SetNet(net)
    t.SetLocked(locked); b.Add(t)
v = pcbnew.PCB_VIA(b); v.SetPosition(mm(10, 10)); v.SetWidth(pcbnew.FromMM(0.61)); v.SetDrill(pcbnew.FromMM(0.3)); v.SetNet(net); b.Add(v)
pcbnew.SaveBoard(sys.argv[1], b)
'''


@pytest.mark.parametrize("locked", ["0", "1"])
def test_strip_inner_pads_never_opens_a_net(tmp_path, locked):
    kp = Path(toolchain.paths()["kicad_python"])
    if not kp.exists():
        pytest.skip("no KiCad Python")
    import json
    import subprocess
    ops = Path(checks.__file__).with_name("kicad_ops.py")
    (tmp_path / "make.py").write_text(_STRIP_BOARD)
    board, out = tmp_path / "b.kicad_pcb", tmp_path / "s.kicad_pcb"
    # The In2.Cu track ends 0.304 mm from the centre of a via with a 0.305 mm ring. Stripped as it was, KiCad dropped
    # the via's In2.Cu pad and the net opened.
    subprocess.run([kp, tmp_path / "make.py", board, "0.304", locked], check=True, capture_output=True)
    r = subprocess.run([kp, ops, "strip_inner_pads", board, "N", "1.0", out], check=True, capture_output=True, text=True)
    report = json.loads(r.stdout.strip().splitlines()[-1])
    assert report["unconnected_before"] == report["unconnected_after"] == 0
    if locked == "0":
        # Its end is moved onto the centre, and the pad that's still unused comes off.
        assert report["track_ends_centred"] == 1 and report["changed"] == 1 and report["kept_pads"] == []
    else:
        # Locked copper isn't moved, so the via keeps its pads, and says so.
        assert report["track_ends_centred"] == 0 and report["changed"] == 0 and report["kept_pads"] == [{"net": "N", "at": [10.0, 10.0]}]


def _balanced_feed():
    """Feed studs J1 into a 4:1 balun T1 with a GDT across the pair, a limiter LIM1 and an amplifier U1 out to J2."""
    parts = {"J1": "300R studs", "GDT1": "GDT", "T1": "balun", "LIM1": "limiter", "U1": "LNA", "C1": "100pF", "J2": "N female"}
    nets = {"P": ["J1.1", "GDT1.1", "T1.1"], "N": ["J1.2", "GDT1.2", "T1.2"], "BAL": ["T1.3", "LIM1.1"], "LIM": ["LIM1.2", "U1.1"],
            "OUT": ["U1.2", "C1.1"], "COAX": ["C1.2", "J2.1"], "GND": ["GDT1.3", "T1.4", "LIM1.3", "U1.4", "J2.2"]}
    return parts, nets


def test_describe_takes_a_limiter_named_lim_for_a_signal_part_not_a_choke(tmp_path):
    from edaloop import describe
    parts, nets = _balanced_feed()
    d = describe.describe(_netlist(tmp_path, nets, parts), "x", [470, 600])
    assert [c[1].split(".")[0] for c in d["chain"]] == ["J1", "T1", "LIM1", "U1", "C1"]
    assert describe._blocks_rf("L3", {"value": "100nH"}, {"1": "A", "2": "B"})
    assert not describe._blocks_rf("LIM1", {"value": "limiter"}, {"1": "A", "2": "B", "3": "GND"})


def test_describe_doesnt_route_the_path_through_a_part_across_a_balanced_pair():
    from edaloop import describe
    parts, nets = _balanced_feed()
    chain = describe.find_chains({r: {"value": v} for r, v in parts.items()}, nets)[0]
    assert "GDT1" not in {x.split(".")[0] for row in chain for x in row[1:]}
    assert chain[0][1:] in (["J1.1", "T1.1"], ["J1.2", "T1.2"])


def test_describe_keeps_the_rf_path_off_logic_clocks_and_control_headers(tmp_path):
    from edaloop import describe
    # A transmitter: a modulator U2 into a PA U1 and out at J1. The modulator's LO comes from a clock chip U3, disciplined from
    # an antenna at J2; the clock also feeds an FPGA U4, which mutes the PA and keys a second radio U5 on its own antenna J3.
    # Through the clock, the FPGA and the mute line, J1 reaches J3 the long way round, but none of that is RF.
    parts = {"J1": "SMA_OUT", "U1": "SAW+PA", "U2": "DAC+IQ_MOD", "U3": "LMK04832+OCXO", "U4": "XC7A35T_FPGA", "U5": "SX1262",
             "J2": "SMA_GNSS", "J3": "SMA_ISM"}
    nets = {"TX_OUT": ["J1.1", "U1.3"], "RF_MOD": ["U2.3", "U1.1"], "PA_MUTE_CTRL": ["U4.4", "U1.2"], "LVDS_IQ": ["U2.1", "U4.3"],
            "LO": ["U2.2", "U3.3"], "GNSS_ANT": ["J2.1", "U3.1"], "CLK_PRN": ["U3.2", "U4.1"], "RADIO_MUTE_N": ["U4.2", "U5.2"],
            "RADIO_ANT": ["U5.1", "J3.1"], "GND": ["J1.2", "J2.2", "J3.2", "U1.4", "U2.4", "U3.4", "U4.5", "U5.3"]}
    chains = describe.find_chains({r: {"value": v} for r, v in parts.items()}, nets)
    assert [row[1:] for row in chains[0]] == [["J1.1", "U1.3"], ["U1.1", "U2.3"]]
    assert not {"U3", "U4"} & {x.split(".")[0] for c in chains for row in c for x in row[1:]}
    assert ("J3", "U5") in _chain_ends(chains)
    # Two channels and a control header: each DSA's serial lines run out to the header J9 and on through a shift register U9,
    # which would join J1 to J4 through J9 if a path could run along a clock or a data line.
    parts = {"J1": "SMA", "C1": "100pF", "U1": "DSA", "C2": "100pF", "J2": "SMA", "J3": "SMA", "C3": "100pF", "U2": "DSA",
             "C4": "100pF", "J4": "SMA", "J9": "control header", "U9": "74LVC164A"}
    nets = {"A": ["J1.1", "C1.1"], "B": ["C1.2", "U1.1"], "C": ["U1.2", "C2.1"], "D": ["C2.2", "J2.1"],
            "E": ["J3.1", "C3.1"], "F": ["C3.2", "U2.1"], "G": ["U2.2", "C4.1"], "H": ["C4.2", "J4.1"],
            "DSA_CLK": ["U1.4", "J9.3"], "DSA_DATA": ["J9.1", "U9.1"], "DSA_LE_2": ["U9.2", "U2.4"],
            "GND": ["J1.2", "J2.2", "J3.2", "J4.2", "U1.3", "U2.3", "J9.2", "J9.4", "U9.3"]}
    chains = describe.find_chains({r: {"value": v} for r, v in parts.items()}, nets)
    assert sorted(_chain_ends(chains)) == [("J1", "J2"), ("J3", "J4")]
    for logic in ("TC74HC04AF", "SN74LVC1G04", "XC6SLX9-TQG144", "LMK04832", "10MHz OCXO"):
        assert describe.DIGITAL_PART.search(logic), logic
    for rf in ("ESP32-C3", "SX1262", "HMC544AE", "ADL5801", "MAX2871", "PE43711"):
        assert not describe.DIGITAL_PART.search(rf), rf
    for net in ("DSA_CLK", "/SPI_MOSI", "LO1_CE", "RADIO_MUTE_N", "PA_EN", "I2C_SCL"):
        assert describe.DIGITAL_NET.search(net), net
    for net in ("TX_OUT", "RF_MOD", "LO_OUT", "Net-(C136-Pad1)", "COAX_CH1", "D_LIMOUT"):
        assert not describe.DIGITAL_NET.search(net), net


def _sdr_front_end():
    """HackRF One's shape, cut down: an antenna port P4 into a switch U1 that either amplifies (U2) or bypasses to a second switch U4,
    and on to a transceiver U3. A processor U23 drives both switches' control pins on TX_AMP, and reaches the I2S header P22, whose pins
    also carry the two clock jacks P2 and P16. The transceiver's !ANT_BIAS output switches the antenna bias through Q1."""
    parts = {"P4": ("ANTENNA", "hackrf:GSG-SMA-73251-2120"), "C1": "100nF", "U1": "SKY13317", "C2": "100nF", "U2": "MGA-81563",
             "C3": "100nF", "U4": "SKY13317", "C4": "100nF", "U3": "MAX2837", "Q1": "MOSFET_P", "U23": "LPC4320FBD144",
             "P22": ("I2S", "hackrf:GSG-HEADER-2x13"), "P2": ("CLKOUT", "hackrf:GSG-SMA-73251-2120"),
             "P16": ("CLKIN", "hackrf:GSG-SMA-73251-2120")}
    parts = {r: {"value": v[0], "footprint": v[1]} if isinstance(v, tuple) else {"value": v} for r, v in parts.items()}
    nets = {"ANT": ["P4.1", "C1.1"], "N1": ["C1.2", "U1.1"], "RX_AMP_IN": ["U1.2", "C2.1"], "N2": ["C2.2", "U2.1"], "N3": ["U2.2", "C3.1"],
            "RX_AMP_OUT": ["C3.2", "U4.1"], "BYPASS": ["U1.3", "U4.2"], "N4": ["U4.3", "C4.1"], "N5": ["C4.2", "U3.1"],
            "TX_AMP": ["U1.4", "U4.4", "U23.1"], "/frontend/!ANT_BIAS": ["U3.2", "Q1.1"], "BIAS": ["Q1.2", "C9.1"],
            "CLKOUT": ["P2.1", "P22.1"], "CLKIN": ["P16.1", "P22.2"], "/mcu/SPIFI_CIPO": ["P22.3", "U23.2"],
            "GND": ["P4.2", "P2.2", "P16.2", "P22.4", "U1.9", "U2.9", "U3.9", "U4.9", "Q1.3", "U23.9"]}
    return parts, nets


def test_describe_keeps_the_rf_path_off_a_processors_control_lines_and_a_p_header():
    from edaloop import describe
    parts, nets = _sdr_front_end()
    notes = []
    chains = describe.find_chains(parts, nets, notes=notes)
    # Not from the antenna through the switch's control pin, the processor and the I2S header out to a clock jack: none of that is RF.
    on = {x.split(".")[0] for c in chains for row in c for x in row[1:]}
    assert not {"U23", "P22", "P2", "P16", "Q1"} & on
    assert [row[0] for row in chains[0]] == ["ANT", "N1", "RX_AMP_IN", "N2", "N3", "RX_AMP_OUT", "N4", "N5"]
    assert any("ends at the radio" in n for n in notes)
    assert describe.DIGITAL_PART.search("LPC4320FBD144") and describe.DIGITAL_PART.search("LPC1768")
    for net in ("/mcu/usb/power/SPIFI_CIPO", "SSP1_COPI", "!MIX_BYPASS", "/frontend/!ANT_BIAS", "~{RESET}"):
        assert describe.DIGITAL_NET.search(net), net
    for net in ("TX_IF", "RX_AMP_OUT", "/frontend/RX_AMP_IN", "Net-(C64-Pad2)"):
        assert not describe.DIGITAL_NET.search(net), net
    # A multi-pin header blocks a path whatever letter its reference starts with; a two-pin one and an RF jack don't.
    assert describe._digital_part("P22", parts["P22"], {"1": "A", "2": "B", "3": "C", "4": "GND"})
    assert describe._digital_part("CN3", {"value": "HDR"}, {"1": "A", "2": "B", "3": "C", "4": "GND"})
    assert not describe._digital_part("P4", parts["P4"], {"1": "A", "2": "B", "3": "C", "4": "GND"})


def test_describe_takes_the_most_direct_route_to_a_radio_when_there_are_too_many(monkeypatch):
    from edaloop import describe
    parts, nets = _sdr_front_end()
    monkeypatch.setattr(describe, "SEARCH_LIMIT", 5)
    notes = []
    chains = describe.find_chains(parts, nets, notes=notes)
    # No connector is reachable, so no search is spent looking for one, and the search toward the radios, cut short, takes the
    # fewest-part route to the radio furthest on rather than naming connector pairs that have no route between them.
    assert [row[0] for row in chains[0]] == ["ANT", "N1", "BYPASS", "N4", "N5"]
    assert any("P4 to U3 is the most direct route" in n for n in notes)


def test_describe_doesnt_spend_its_search_on_a_connector_that_reaches_no_other(monkeypatch):
    from edaloop import describe
    parts, nets = _sdr_front_end()
    # A pair of SMA jacks joined through one capacitor, beside the front end: their path is found though the search is all but spent.
    parts |= {"J5": {"value": "SMA"}, "C5": {"value": "1nF"}, "J6": {"value": "SMA"}}
    nets |= {"J5_RF": ["J5.1", "C5.1"], "J6_RF": ["C5.2", "J6.1"]}
    nets["GND"] += ["J5.2", "J6.2"]
    monkeypatch.setattr(describe, "SEARCH_LIMIT", 5)
    chains = describe.find_chains(parts, nets)
    assert _chain_ends(chains) == [("J5", "J6")]


def test_a_type_n_connector_is_an_rf_port_and_pairs_with_feed_studs(tmp_path):
    from edaloop import describe
    for word in ("N_Fem", "Type-N", "TypeN_50R", "N_BULKHEAD_44x86", "Amphenol_172100_N_Female"):
        assert describe.RF_PORT.search(word), word
    for word in ("PIN_JACK", "SMBJ15A", "NE555"):
        assert not describe.RF_PORT.search(word), word
    parts, nets = _balanced_feed()
    notes = []
    chains = describe.find_chains({r: {"value": v} for r, v in parts.items()}, nets, notes=notes)
    # J2 alone says it's RF; the path still runs to the studs rather than stopping at the amplifier as at a radio.
    assert {chains[0][0][1].split(".")[0], chains[0][-1][2].split(".")[0]} == {"J1", "J2"}
    assert any("taking J1 as RF" in n for n in notes)


def test_a_part_across_a_balanced_pair_is_a_tap_on_the_line(monkeypatch):
    ops = _under_kicad_python(monkeypatch, "kicad_ops")
    parts, nets = _balanced_feed()
    chain = [["P", "J1.1", "T1.1"], ["BAL", "T1.3", "LIM1.1"], ["LIM", "LIM1.2", "U1.1"], ["OUT", "U1.2", "C1.1"], ["COAX", "C1.2", "J2.1"]]
    legs = ops._pair_legs(nets, chain)
    assert legs == {"N"}
    assert ops._across_pair({"1": "P", "2": "N", "3": "GND"}, "1", legs)
    # A rail is never a leg, even one that joins the same two parts as a hop.
    rail = nets | {"V5": ["J1.3", "T1.5", "L9.1"]}
    assert "V5" not in ops._pair_legs(rail, chain)
    # A part with a second signal net that isn't the pair's other leg isn't across the pair.
    assert not ops._across_pair({"1": "P", "2": "CTRL", "3": "GND"}, "1", legs)


def test_freerouting_dsn_leaves_pour_joined_ground_pins_out_and_keeps_layer_types():
    from edaloop import route
    dsn = ('(pcb x\n  (structure\n    (layer F.Cu (type signal))\n    (layer In1.Cu (type power))\n    (layer In2.Cu (type power))\n  )\n'
           '  (network\n    (net GND\n      (pins U1-2 C1-2 J1-2)\n    )\n    (net VDD\n      (pins U1-1 C1-1)\n    )\n'
           '    (net "RF IN"\n      (pins J1-1 U1-3)\n    )\n  )\n'
           '  (wiring\n    (via "Via[0-3]_610:254_um" 100 200 (net GND)(type fix))\n  )\n)\n')
    text, report = route.dsn_for_freerouting(dsn, ["GND"])
    assert "(net GND\n      (pins)" in text                      # nothing on GND to connect: the pours join it
    assert "(pins U1-1 C1-1)" in text and "(pins J1-1 U1-3)" in text
    assert text.count("(type power)") == 2                     # a poured rail layer stays a plane
    assert "(net GND)(type fix)" in text                       # GND vias stay, as obstacles
    assert report == {"pins_left_to_pours": {"GND": 3}}
    assert route.dsn_for_freerouting(dsn, [])[0] == dsn


def test_a_pcbnew_result_is_read_even_when_swig_warnings_share_its_line():
    from edaloop import toolchain
    # KiCad 10's SWIG writes leak warnings from C at exit; one landed in front of export_dsn's result on a 151-part board.
    out = ("swig/python detected a memory leak of type 'PCB_TRACK *', no destructor found.\n"
           "swig/pytho{\"removed\": 1169, \"kept\": 799}\n"
           "not json {\n")
    assert toolchain.json_lines(out) == [{"removed": 1169, "kept": 799}]
    assert toolchain.json_lines('{"a": 1}\nchatter\n{"b": 2}') == [{"a": 1}, {"b": 2}]
    assert toolchain.json_lines("no result here") == []


def test_describe_reads_kicads_escaped_net_names_as_a_drawn_label_gives_them_back(tmp_path):
    from edaloop import describe
    from edaloop import schematic as drawing
    # KiCad saves a label typed "+5V/1" as "+5V{slash}1" and reads it back as "+5V/1": the description must hold the latter.
    parts = {"J1": "in", "C1": "100pF", "J2": "out"}
    nets = {"/Power Supply/VREG5V{slash}4": ["J1.1", "C1.1"], "+5V{slash}1": ["C1.2", "J2.1"], "GND": ["J1.2", "J2.2"]}
    _, got = describe.read_netlist(_netlist(tmp_path, nets, parts))
    assert set(got) == {"Power Supply/VREG5V/4", "+5V/1", "GND"}
    if not shutil.which(str(toolchain.paths()["kicad_cli"])):
        pytest.skip("needs kicad-cli for the round trip")
    bench = _loop_through(tmp_path)
    ren = {"A": "/Power Supply/VREG5V/4", "B": "+5V/1"}
    bench["nets"] = {ren.get(k, k): v for k, v in bench["nets"].items()}
    bench["chain"] = [[ren.get(r[0], r[0]), *r[1:]] for r in bench["chain"]]
    sheets = drawing.project_sheets(bench, "x")
    for name, text in sheets["files"].items():
        (tmp_path / name).write_text(text)
    (tmp_path / "edaloop.kicad_sym").write_text(sheets["library"])
    (tmp_path / "sym-lib-table").write_text('(sym_lib_table\n  (version 7)\n  (lib (name "edaloop")(type "KiCad")'
                                            '(uri "${KIPRJMOD}/edaloop.kicad_sym")(options "")(descr ""))\n)\n')
    r = toolchain.run([toolchain.paths()["kicad_cli"], "sch", "export", "netlist", "--format", "kicadxml", "-o", tmp_path / "n2.xml",
                       tmp_path / "x.kicad_sch"], timeout=120)
    assert r.returncode == 0
    assert drawing.check_netlist(tmp_path / "n2.xml", bench) == []


# ---------------------------------------------------------------- KiCad 11: the IPC API in place of pcbnew, and its file format

_POSED = '''(kicad_pcb (version {version})
  (net 0 "") (net 1 "N1")
  (footprint "Lib:R" (layer "F.Cu") {pose}
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at -1 0.5 30) (size 1 0.6) (layers "F.Cu") (net 1 "N1"))
    (pad "2" smd rect (at 1 -0.5 30) (size 1 0.6) (layers "F.Cu") (net 0 ""))
    (fp_rect (start -2 -1) (end 2 1) (layer "F.CrtYd") (stroke (width 0.05) (type solid)))))
'''


def _posed(path, pose, version="20260206"):
    path.write_text(_POSED.format(version=version, pose=pose))
    return path


def test_a_kicad_11_footprint_transform_reads_as_the_at_it_replaced(tmp_path):
    from edaloop.scripts.kicad_pcb import Board as Geometry
    old = _posed(tmp_path / "at.kicad_pcb", "(at 10 20 30)")
    new = _posed(tmp_path / "tr.kicad_pcb", "(transform (translate 10 20) (rotate 30) (scale 1 1))", "20261031")
    assert Board(old).all_pads() == Board(new).all_pads() and Board(old).courtyards() == Board(new).courtyards()
    assert [(p.x, p.y) for p in Geometry(str(old)).pads] == [(p.x, p.y) for p in Geometry(str(new)).pads]
    pad = Board(new).all_pads()[0]
    assert (pad["x"], pad["y"]) == (round(10 + -1 * math.cos(math.radians(30)) + 0.5 * math.sin(math.radians(30)), 5),
                                    round(20 + 1 * math.sin(math.radians(30)) + 0.5 * math.cos(math.radians(30)), 5))


@pytest.mark.parametrize("transform", ["(transform (translate 1 2) (rotate 0) (scale -1 1))",
                                       "(transform (translate 1 2) (skew 5))"])
def test_a_footprint_transform_this_reader_cant_apply_is_refused(tmp_path, transform):
    with pytest.raises(ValueError, match="can't apply"):
        Board(_posed(tmp_path / "x.kicad_pcb", transform, "20261031")).all_pads()


def test_the_kicad_6_export_writes_a_transform_back_as_at():
    from edaloop.export_kicad6 import pcb_v6, read, write
    node, _ = read(_POSED.format(version="20261031", pose="(transform (translate 10.5 20) (rotate -90) (scale 1 1))"))
    text = write(pcb_v6(node))
    assert "(at 10.5 20 -90)" in text and "transform" not in text


@pytest.mark.parametrize("rotate", ["0", "-90"])
def test_the_kicad_6_geometry_check_reads_a_transform_as_the_at_written_for_it(tmp_path, rotate):
    from edaloop import export_kicad6
    src = _posed(tmp_path / "k11.kicad_pcb", "(transform (translate 10.5 20) (rotate %s) (scale 1 1))" % rotate, "20261031")
    out = tmp_path / "k6.kicad_pcb"
    export_kicad6.convert_pcb(str(src), str(out))
    assert export_kicad6.pcb_geometry(str(src)) == export_kicad6.pcb_geometry(str(out))
    out.write_text(out.read_text().replace("(at 10.5 20", "(at 10.6 20"))
    assert export_kicad6.pcb_geometry(str(src)) != export_kicad6.pcb_geometry(str(out))


def _toolchain_with(monkeypatch, tmp_path, **over):
    paths = {**toolchain.DEFAULTS, "kicad_cli": str(tmp_path / "kicad-cli"), "kicad_python": str(tmp_path / "kpy"),
             "ipc_python": str(tmp_path / "ipy"), **over}
    monkeypatch.setattr(toolchain, "paths", lambda: paths)
    getattr(toolchain._imports, "cache_clear", lambda: None)()
    ran = []

    def fake_run(cmd, cwd=None, env=None, timeout=None):
        ran.append((list(map(str, cmd)), env or {}))
        import subprocess
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(toolchain, "run", fake_run)
    return ran


def test_board_edits_go_through_pcbnew_where_kicads_python_has_it_and_the_ipc_api_where_it_doesnt(tmp_path, monkeypatch):
    ran = _toolchain_with(monkeypatch, tmp_path)
    monkeypatch.setattr(toolchain, "_imports", lambda python, module: python.endswith("kpy") and module == "pcbnew")
    assert toolchain.kicad_backend() == "swig"
    toolchain.kicad_op("fill_zones", "a", "b")
    assert ran[-1][0][:2] == [str(tmp_path / "kpy"), str(toolchain.SWIG_OPS)]
    monkeypatch.setattr(toolchain, "_imports", lambda python, module: False)
    assert toolchain.kicad_backend() == "ipc"
    toolchain.kicad_op("fill_zones", "a", "b")
    cmd, env = ran[-1]
    assert cmd[:3] == [str(tmp_path / "ipy"), str(toolchain.IPC_OPS), "fill_zones"] and env["EDALOOP_KICAD_CLI"] == str(tmp_path / "kicad-cli")


def test_a_named_kicad_backend_is_kept_and_a_misspelt_one_refused(tmp_path, monkeypatch):
    _toolchain_with(monkeypatch, tmp_path, kicad_backend="ipc")
    monkeypatch.setattr(toolchain, "_imports", lambda python, module: True)
    assert toolchain.kicad_backend() == "ipc"
    _toolchain_with(monkeypatch, tmp_path, kicad_backend="swg")
    with pytest.raises(ValueError, match="auto, swig or ipc"):
        toolchain.kicad_backend()


def test_make_without_pcbnew_asks_for_kicad_python_not_kicads_python(tmp_path, monkeypatch):
    _toolchain_with(monkeypatch, tmp_path, krt=str(tmp_path))
    (tmp_path / "kicad-cli").write_text("")
    (tmp_path / "rust_router").mkdir()
    (tmp_path / "rust_router" / "grid_router.so").write_text("")
    monkeypatch.setattr(toolchain, "_imports", lambda python, module: False)
    missing = {m["tool"]: m for m in toolchain.missing_for_make() if m["tool"] != "circuitRF"}
    assert list(missing) == ["kicad-python"] and "IPC API" in missing["kicad-python"]["for"]


def test_the_ipc_ops_refuse_an_op_they_dont_have_by_name(tmp_path):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(toolchain.IPC_OPS), "no_such_op", "a", "b"], capture_output=True, text=True)
    assert r.returncode != 0 and "no such op: no_such_op" in r.stderr
    assert toolchain._unported() == []


def test_the_ipc_ops_take_the_same_ops_as_pcbnews(tmp_path):
    import ast
    def ops(path):
        tree = ast.parse(Path(path).read_text())
        found = [n for n in ast.walk(tree) if isinstance(n, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "fill_zones" for k in n.keys)]
        return {k.value for k in found[0].keys}
    assert ops(toolchain.IPC_OPS) | set(toolchain._unported()) == ops(toolchain.SWIG_OPS)


def _kicad_11_cli():
    cli = os.environ.get("EDALOOP_TEST_KICAD11_CLI") or toolchain.paths()["kicad_cli"]
    ok = toolchain.has_api_server(cli)
    try:
        import kipy  # noqa: F401
    except ImportError:
        ok = False
    return cli if ok else None


def test_kicad_10s_cli_isnt_taken_for_one_with_an_api_server(tmp_path, monkeypatch):
    import subprocess
    cli = tmp_path / "kicad-cli"
    cli.write_text("#!/bin/sh\necho 'Usage: kicad-cli [--version] [--help] {fp,jobset,pcb,sch,sym,version}'\n")
    cli.chmod(0o755)
    assert toolchain.has_api_server(str(cli)) is False
    cli.write_text("#!/bin/sh\necho 'Run the KiCad IPC API server in headless mode'\n")
    assert toolchain.has_api_server(str(cli)) is True
    assert subprocess.run([str(cli)]).returncode == 0


def test_an_ipc_session_leaves_no_api_server_behind_a_kicad_cli_wrapper_that_doesnt_exec(tmp_path, monkeypatch):
    # The nightly PPA's kicad-cli-nightly is a shell script that runs the real kicad-cli as a child, without exec. Stopping
    # the shell alone orphaned the server: 135 of them, 13 GB, built up in one session.
    import sys
    if os.name != "posix":
        pytest.skip("process groups are POSIX")
    pids = tmp_path / "pids"
    cli = tmp_path / "kicad-cli"
    # Stands in for the real server: makes the socket and outlives the wrapper unless it's killed too.
    cli.write_text(f'#!/bin/sh\n{sys.executable} -c "import os, time\n'
                   f'open(\'{pids}\', \'w\').write(str(os.getpid()))\nopen(\'$3\', \'w\').close()\ntime.sleep(300)"\n'
                   'echo server exited\n')
    cli.chmod(0o755)
    python = tmp_path / "python"            # kicad-python's interpreter: its readiness probe answers yes
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    monkeypatch.delenv("EDALOOP_IPC_SOCKET", raising=False)
    monkeypatch.setattr(toolchain, "kicad_backend", lambda: "ipc")
    monkeypatch.setattr(toolchain, "_imports", lambda python, module: True)
    monkeypatch.setattr(toolchain, "has_api_server", lambda c: True)
    monkeypatch.setattr(toolchain, "paths", lambda: {"kicad_cli": str(cli), "ipc_python": str(python)})

    def alive(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False
        except OSError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    with toolchain.ipc_session(timeout_s=10) as url:
        assert url and os.environ["EDALOOP_IPC_SOCKET"] == url
        server = int(pids.read_text())
        assert alive(server)
    assert "EDALOOP_IPC_SOCKET" not in os.environ
    assert not alive(server), "the api-server outlived its session"
    assert not Path(url.removeprefix("ipc://")).exists()


def test_the_ipc_api_adds_and_removes_a_via_and_reads_it_back(tmp_path):
    import subprocess
    import sys
    cli = _kicad_11_cli()
    if not cli:
        pytest.skip("needs KiCad 11's kicad-cli api-server and kicad-python")
    src = tmp_path / "b.kicad_pcb"
    src.write_text('(kicad_pcb (version 20260206) (generator "pcbnew") (general (thickness 1.6)) (paper "A4")\n'
                   '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
                   '  (net 0 "") (net 1 "GND")\n'
                   '  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts")))\n')
    (tmp_path / "v.json").write_text(json.dumps([{"x": 5.0, "y": 5.0, "size": 0.6, "drill": 0.3, "net": "GND", "locked": True}]))
    env = {**os.environ, "EDALOOP_KICAD_CLI": cli}

    def op(*args):
        r = subprocess.run([sys.executable, str(toolchain.IPC_OPS), *map(str, args)], capture_output=True, text=True, env=env, timeout=600)
        assert r.returncode == 0, r.stderr[-600:]
        return json.loads(r.stdout.strip().splitlines()[-1])
    assert op("add_vias", src, tmp_path / "v.json", tmp_path / "a.kicad_pcb") == {"added": 1}
    vias = [t for t in Board(tmp_path / "a.kicad_pcb").tracks if t.kind == "via"]
    assert [(v.start, v.net, v.locked) for v in vias] == [((5.0, 5.0), "GND", True)]
    (tmp_path / "p.json").write_text(json.dumps([[5.0, 5.0]]))
    assert op("remove_vias", tmp_path / "a.kicad_pcb", tmp_path / "p.json", tmp_path / "r.kicad_pcb") == {"removed": 1}
    assert not [t for t in Board(tmp_path / "r.kicad_pcb").tracks if t.kind == "via"]
    assert op("board_facts", tmp_path / "r.kicad_pcb", tmp_path / "f.json") == {"pads": 0}
    # The box takes in half the outline's 0.1 mm line, as pcbnew's GetBoardEdgesBoundingBox() does on this board.
    assert json.loads((tmp_path / "f.json").read_text())["outline"] == [-0.05, -0.05, 20.05, 10.05]


def test_a_kicad_11_board_goes_to_kicadroutingtools_and_circuitrf_with_its_poses_as_at(tmp_path):
    from edaloop.scripts.kicad_pcb import poses_as_at
    _krt_readable = toolchain.at_poses
    pose = "(transform\n\t\t\t(translate 10 20)\n\t\t\t(rotate -0)\n\t\t\t(scale 1 1)\n\t\t)"
    new = _posed(tmp_path / "b.kicad_pcb", pose, "20261031")
    (tmp_path / "b.kicad_pro").write_text("{}")
    handed = _krt_readable(new, tmp_path / "out" / "b.kicad_pcb")
    assert handed != new and "(at 10 20)" in handed.read_text() and "(transform" not in handed.read_text()
    assert handed.with_suffix(".kicad_pro").exists() and Board(handed).all_pads() == Board(new).all_pads()
    old = _posed(tmp_path / "a.kicad_pcb", "(at 1 2 90)")
    assert _krt_readable(old, tmp_path / "out" / "a.kicad_pcb") == old
    with pytest.raises(ValueError, match=r"can't be written as \(at"):
        poses_as_at(_POSED.format(version="20261031", pose="(transform (translate 1 2) (rotate 0) (scale -1 1))"))


# ---------------------------------------------------------------- #84: placement and silk with no pcbnew

def _fpmodel():
    import sys
    sys.path.insert(0, str(Path(checks.__file__).parent))
    import fpmodel
    return fpmodel


_LIB_FP = '''(footprint "T" (version 20240108) (generator "pcbnew") (layer "F.Cu")
  (property "Reference" "REF**" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
  (property "Value" "T" (at 0 1.5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
  (attr smd)
  (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))
  (pad "1" smd roundrect (at -1 0) (size 0.8 1) (layers "F.Cu" "F.Mask") (roundrect_rratio 0.25))
  (pad "2" smd rect (at 1 0.25 90) (size 0.6 0.4) (layers "F.Cu" "F.Mask"))
  (zone (layer "F.Cu") (hatch edge 0.5) (keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))
    (polygon (pts (xy 0 -0.5) (xy 0.5 -0.5) (xy 0.5 0.5) (xy 0 0.5)))))
'''


def test_fpmodel_places_pads_and_courtyards_as_kicad_does():
    fm = _fpmodel()
    fp = fm.FOOTPRINT("Lib", "T", _LIB_FP)
    fp.SetPosition(fm.VECTOR2I(fm.FromMM(10), fm.FromMM(5)))
    fp.SetOrientationDegrees(90)
    pads = {p.GetNumber(): p for p in fp.Pads()}
    # The pad transform: x' = fx + x cos t + y sin t, y' = fy - x sin t + y cos t.
    assert (pads["1"].GetPosition().x, pads["1"].GetPosition().y) == (fm.FromMM(10), fm.FromMM(6))
    assert (pads["2"].GetPosition().x, pads["2"].GetPosition().y) == (fm.FromMM(10.25), fm.FromMM(4))
    # A rect pad at 90 in its library, turned 90 with its footprint, lies at 180: 0.6 along x again.
    b = pads["2"].GetBoundingBox()
    assert (b.GetWidth(), b.GetHeight()) == (fm.FromMM(0.6), fm.FromMM(0.4))
    # The courtyard, turned, and shrunk 5 um a side as KiCad's BuildCourtyardCaches does.
    yard = fp.GetCourtyard(fm.F_CrtYd).BBox()
    assert (yard.GetLeft(), yard.GetTop(), yard.GetRight(), yard.GetBottom()) == (9005000, 3005000, 10995000, 6995000)
    fp.Rotate(fm.VECTOR2I(0, 0), fm.EDA_ANGLE(90, fm.DEGREES_T))
    assert (fp.GetPosition().x, fp.GetPosition().y, fp.GetOrientationDegrees()) == (fm.FromMM(5), fm.FromMM(-10), 180.0)


def test_fpmodel_refuses_a_courtyard_that_doesnt_close_and_a_part_on_the_back():
    fm = _fpmodel()
    open_lines = _LIB_FP.replace('(fp_rect (start -2 -1) (end 2 1)', '(fp_line (start -2 -1) (end 2 -1)')
    assert fm.FOOTPRINT("Lib", "T", open_lines).GetCourtyard(fm.F_CrtYd).OutlineCount() == 0
    with pytest.raises(SystemExit, match="front only"):
        fm.FOOTPRINT("Lib", "T", _LIB_FP.replace('(layer "F.Cu")\n', '(layer "B.Cu")\n', 1))


def test_a_placed_footprint_is_written_where_the_model_put_it(tmp_path):
    fm = _fpmodel()
    fp = fm.FOOTPRINT("Lib", "T", _LIB_FP)
    fp.SetReference("U7")
    fp.SetValue("thing")
    fp.SetPosition(fm.VECTOR2I(fm.FromMM(12.5), fm.FromMM(7)))
    fp.SetOrientationDegrees(-90)
    ids = iter("u%d" % i for i in range(9))
    text = fm.board_footprint(fp, {"1": "RF_IN", "2": "GND"}, lambda: next(ids), "/abc", "/", "x.kicad_sch", "PN-1", True)
    board = tmp_path / "b.kicad_pcb"
    board.write_text('(kicad_pcb (version 20260206) (generator "edaloop")\n' + text + "\n)\n")
    read = {p["name"]: p for p in Board(board).all_pads()}
    for pad in fp.Pads():
        q = read["U7." + pad.GetNumber()]
        assert math.isclose(q["x"], pad.GetPosition().x / 1e6, abs_tol=1e-6) and math.isclose(q["y"], pad.GetPosition().y / 1e6, abs_tol=1e-6)
    assert read["U7.1"]["net"] == "RF_IN" and read["U7.2"]["net"] == "GND"
    assert '(footprint "Lib:T"' in text and "(version" not in text and '"U7"' in text and '"thing"' in text and "(attr smd dnp)" in text
    assert '(property "MPN" "PN-1"' in text and '(path "/abc")' in text
    # Pad and text angles are on the board's axes: the library's plus the footprint's.
    assert "(at 1 0.25)" in text and "(at 0 -1.5 270)" in text
    # The footprint's own keepout is moved into the board's frame.
    assert "(xy 12 7)" in text and "(xy 13 7.5)" in text


def test_set_properties_changes_a_reference_and_nothing_else():
    from edaloop.scripts.kicad_pcb import set_properties
    board = ('(kicad_pcb (version 20260206)\n  (footprint "Lib:T" (layer "F.Cu") (at 5 5)\n'
             '    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS") (unlocked yes) (effects (font (size 1 1) (thickness 0.15))))\n'
             '    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))))\n')
    out = set_properties(board, {"R1": {"Reference": {"at": (0, -2.25, 90), "font": (0.8, 0.8, 0.12), "hide": False},
                                         "Value": {"hide": True}}})
    assert '(property "Reference" "R1" (at 0 -2.25 90) (layer "F.SilkS")  (effects (font (size 0.8 0.8) (thickness 0.12))))' in out
    assert '(property "Value" "10k" (at 0 1.5 0) (layer "F.Fab") (hide yes) (effects (font (size 1 1) (thickness 0.15))))' in out
    with pytest.raises(ValueError, match="no footprint with reference R9"):
        set_properties(board, {"R9": {"Value": {"hide": True}}})


def test_footprints_come_first_from_the_kicad_edaloop_is_set_up_with(monkeypatch, tmp_path):
    from edaloop import boardgen
    app = tmp_path / "KiCad-nightly.app" / "Contents"
    (app / "MacOS").mkdir(parents=True)
    (app / "SharedSupport" / "footprints").mkdir(parents=True)
    cli = app / "MacOS" / "kicad-cli"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    _toolchain_with(monkeypatch, tmp_path, kicad_cli=str(cli))
    libs = boardgen.standard_libs()
    assert libs[0] == str((app / "SharedSupport" / "footprints").resolve())
    assert libs[1:] == boardgen.STANDARD_LIBS
    _toolchain_with(monkeypatch, tmp_path, kicad_cli=str(tmp_path / "absent-kicad-cli"))
    assert boardgen.standard_libs() == boardgen.STANDARD_LIBS


def test_footprints_inside_kicads_docker_image_come_from_the_wrappers_cache(monkeypatch, tmp_path):
    # The Docker wrappers keep KiCad's libraries inside the image, where the placer can't see them, so it asks the wrapper
    # for the copy it keeps outside. A wrapper that can't make one adds nothing, and the usual places are still searched.
    from edaloop import boardgen
    tools = tmp_path / "kicad-docker"
    tools.mkdir()
    cached = tmp_path / "cache" / "footprints"
    cached.mkdir(parents=True)
    wrapper = tools / "kicad-docker"
    wrapper.write_text(f'#!/bin/sh\n[ "$1" = --edaloop-footprints ] && echo {cached}\n')
    wrapper.chmod(0o755)
    (tools / "kicad-cli").symlink_to("kicad-docker")
    boardgen._docker_footprints.cache_clear()
    _toolchain_with(monkeypatch, tmp_path, kicad_cli=str(tools / "kicad-cli"))
    assert boardgen.standard_libs() == [str(cached), *boardgen.STANDARD_LIBS]
    wrapper.write_text("#!/bin/sh\nexit 1\n")
    boardgen._docker_footprints.cache_clear()
    assert boardgen.standard_libs() == boardgen.STANDARD_LIBS
    boardgen._docker_footprints.cache_clear()


# ----------------------------------------------------------------------------------------------- P0 fixes

def test_toolchain_config_env_override_and_auto_ipc(monkeypatch, tmp_path):
    cfg = tmp_path / "custom_tc.yaml"
    cli = tmp_path / "kicad-cli"
    cli.write_text("#!/bin/sh\necho 'KiCad 11.0.0'\n")
    cfg.write_text(f"kicad_cli: {cli}\nkicad_backend: auto\nipc_python: python3\n")
    monkeypatch.setenv("EDALOOP_TOOLCHAIN_CONFIG", str(cfg))
    assert toolchain.config_path() == cfg
    assert toolchain.paths()["kicad_cli"] == str(cli)
    monkeypatch.setattr(toolchain, "has_api_server", lambda c: c == str(cli))
    monkeypatch.setattr(toolchain, "_imports", lambda py, mod: mod in ("pcbnew", "kipy"))
    assert toolchain.kicad_backend() == "ipc"
    monkeypatch.setattr(toolchain, "_imports", lambda py, mod: mod == "pcbnew")
    assert toolchain.kicad_backend() == "swig"


def test_doctor_board_edits_no_longer_warns_about_eagle(monkeypatch, tmp_path):
    _toolchain_with(monkeypatch, tmp_path, kicad_backend="ipc")
    monkeypatch.setattr(toolchain, "_imports", lambda py, mod: mod == "kipy")
    monkeypatch.setattr(toolchain, "has_api_server", lambda c: True)
    probe = toolchain._board_edits(toolchain.paths())
    assert probe.ok and "EAGLE" not in probe.detail


def test_kicad_footprint_var_reads_template_and_falls_back(monkeypatch, tmp_path):
    from edaloop import boardgen
    app = tmp_path / "KiCad11.app" / "Contents"
    (app / "MacOS").mkdir(parents=True)
    (app / "SharedSupport" / "template").mkdir(parents=True)
    (app / "SharedSupport" / "template" / "fp-lib-table").write_text('(lib (uri "${KICAD11_FOOTPRINT_DIR}/R.pretty"))')
    cli = app / "MacOS" / "kicad-cli"
    cli.write_text("#!/bin/sh\necho 11.0.0\n")
    cli.chmod(0o755)
    _toolchain_with(monkeypatch, tmp_path, kicad_cli=str(cli))
    assert boardgen._kicad_footprint_var() == "KICAD11_FOOTPRINT_DIR"
    _toolchain_with(monkeypatch, tmp_path, kicad_cli=str(tmp_path / "missing"))
    assert boardgen._kicad_footprint_var() == "KICAD10_FOOTPRINT_DIR"


def test_boardgen_make_syncs_em_width_um_and_build_spec_keeps_extra_chains(monkeypatch, tmp_path):
    import subprocess

    import yaml

    from edaloop import boardgen, checks, controller, ground, route_classes
    out = tmp_path / "proj"
    bench = tmp_path / "bench.yaml"
    bench.write_text(yaml.safe_dump({
        "name": "demo",
        "band_mhz": [400, 900],
        "rf_line_width_mm": 0.52,
        "stackup": {"copper_um": [35, 35], "dielectric_mm": [1.5], "epsilon_r": 4.4},
        "parts": {
            "J1": {"value": "SMA", "mpn": "SMA"},
            "R1": {"value": "0R", "mpn": "R"},
            "J2": {"value": "SMA", "mpn": "SMA"},
        },
        "nets": {"RF1": ["J1.1", "R1.1"], "RF2": ["R1.2", "J2.1"], "GND": ["J1.2", "J2.2"]},
        "chain": [["RF1", "J1.1", "R1.1"]],
        "extra_chains": [["RF2", "R1.2", "J2.1"]],
        "layout": {"footprints": {"J1": "edaloop:SMA", "R1": "Resistor_SMD:R_0402_1005Metric", "J2": "edaloop:SMA"},
                   "axis": "x"},
        "project": {"rails": []},
        "spice": {"models": {}, "bench": {"name": "dc", "stimulus": [], "analysis": [], "measure": []}},
    }))
    captured_spec = {}

    monkeypatch.setattr(boardgen, "unresolved_footprints", lambda *a, **k: [])
    monkeypatch.setattr(boardgen, "stand_ins", lambda *a, **k: [])
    monkeypatch.setattr(boardgen.drawing, "project_sheets", lambda b, n: {"files": {f"{n}.kicad_sch": "(kicad_sch)"}, "library": "(kicad_symbol_lib)", "uuids": {k: k for k in b["parts"]}, "placed": {}, "sheets": []})
    monkeypatch.setattr(boardgen.drawing, "pin_map", lambda b: {r: {} for r in b["parts"]})
    monkeypatch.setattr(boardgen.drawing, "check_netlist", lambda *a, **k: [])

    def fake_kicad_op(op, *args, **kw):
        if op == "build_board":
            captured_spec.update(json.loads(Path(args[1]).read_text()))
            Path(args[2]).write_text("(kicad_pcb)")
        return subprocess.CompletedProcess([], 0, '{"parts": 3, "unlisted_pads": 0, "set_square": [], "span_mm": [0,0,10,10], "outline_mm": [10,10]}', "")

    def fake_cli(cmd, **kw):
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text("<export/>")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(boardgen.toolchain, "missing_for_make", lambda: [])
    monkeypatch.setattr(boardgen.toolchain, "kicad_op", fake_kicad_op)
    monkeypatch.setattr(boardgen.toolchain, "run", fake_cli)
    monkeypatch.setattr(ground, "pad_vias", lambda p: {"vias": 2})
    monkeypatch.setattr(ground, "finish", lambda p: {"vias": 4})
    monkeypatch.setattr(route_classes, "route", lambda *a, **k: {"final_drc": 0, "rf_width_loop": [{"width_mm": 0.474, "z0_ohm": 50.1}], "stopped_at": None})
    monkeypatch.setattr(controller, "run_all", lambda *a, **k: [])
    monkeypatch.setattr(controller, "next_action", lambda p: {"action": "release"})
    monkeypatch.setattr(checks, "review_pack", lambda p: {"ready_to_release": True})

    res = boardgen.make(bench, out, [], quick=True)
    assert res["made"] is True
    assert captured_spec["extra_chains"] == [["RF2", "R1.2", "J2.1"]]
    proj_yaml = yaml.safe_load((out / "edaloop.yaml").read_text())
    assert proj_yaml["em"]["width_um"] == 474


def test_ground_maker_patterns_matches_value_and_finish_uses_rf_layout_pitch(tmp_path, monkeypatch):
    import yaml

    from edaloop import ground
    pads = [_pad("U1", "1", "A", 0, 5), _pad("U1", "6", "GND", 2, 5), _pad("U1", "3", "GND", 0, 7), _pad("U1", "4", "B", 2, 7)]
    bench = {"parts": {"U1": {"value": "RLM-63-2W+"}}}
    got = ground.maker_patterns(bench, {"pads": pads}, {})
    assert got["counts"]["U1.6"] == 2
    assert (1.0, 5.0) in [at for _, at in got["under"]]

    # ground.finish forwards rf_layout.fence_pitch_mm rather than ignoring it.
    (tmp_path / "edaloop.yaml").write_text("name: p\nboard: p.kicad_pcb\nrf: {chains: c.yaml}\nrf_layout: {fence_pitch_mm: 2.2}\n")
    (tmp_path / "c.yaml").write_text("chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n")
    (tmp_path / "p.kicad_pcb").write_text("(kicad_pcb (version 20241229)\n (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))\n (net 0 \"\") (net 1 \"RF\") (net 2 \"GND\")\n (segment (start 0 0) (end 10 0) (width 0.3) (layer \"F.Cu\") (net \"RF\"))\n)")
    (tmp_path / "board_description.yaml").write_text(yaml.safe_dump({"name": "p", "band_mhz": [400, 900], "rf_line_width_mm": 0.3, "chain": [["RF", "J1.1", "J2.1"]], "layout": {}}))
    p = Project(tmp_path)
    seen = {}

    def fake_op(*args, **kwargs):
        if args[0] == "fill_zones":
            shutil.copy(args[1], args[2])
        return {"changed": 0, "hidden": []}

    monkeypatch.setattr(ground, "_facts", lambda b, w: {"pads": [], "courtyards": [], "keepouts": [], "outline": [0, -5, 10, 5]})
    monkeypatch.setattr(ground, "fill_fence", lambda field, board, facts, nets, pitch, placed, **kw: seen.setdefault("pitch", pitch) or 0)
    monkeypatch.setattr(ground, "_write_vias", lambda *a, **k: None)
    monkeypatch.setattr(ground, "_prune", lambda *a, **k: {"removed": 0, "errors": 0, "unconnected": 0})
    monkeypatch.setattr(ground, "_op", fake_op)
    ground.finish(p, as_is=True)
    assert seen["pitch"] == pytest.approx(2.2)


def test_em_crosscheck_spread_uses_agreeing_when_outlier_diagnosed(monkeypatch, tmp_path):
    (tmp_path / "c.yaml").write_text("chains:\n  - {net: RF, entry: J1.1, exit: J2.1}\n")
    p = make(tmp_path, "rf: {chains: c.yaml}\nem:\n  width_um: 500\n  length_um: 10000\n  solvers:\n    - {solver: emerge, quality: Accurate}\n    - {solver: palace, quality: Standard}\n    - {solver: openems, cells_per_wavelength: 40}\n")
    monkeypatch.setattr(checks.toolchain, "em_solvers_missing", lambda s: [])
    monkeypatch.setattr(checks, "_em_workspace", lambda *a: tmp_path)
    vals = {"emerge_Accurate": (49.8, 3.25, 0.1), "palace_Standard": (50.1, 3.26, 0.1), "openems_40": (54.0, 3.25, 0.1)}
    monkeypatch.setattr(checks, "_em_run", lambda p, cfg, ws, label, layout, s, **kw: (tmp_path / f"{label}.s2p", 0.1))
    monkeypatch.setattr(checks, "_zc", lambda s2p, *a: vals[s2p.stem.split(".")[0]])
    monkeypatch.setattr(checks, "_em_reference", lambda *a: {"z0_ohm": 50.0})
    ev = checks.run_check(p, "em_crosscheck")
    assert ev.metrics["diagnosis"]["verdict"] == "outlier"
    assert ev.metrics["spread_pct"] < 1.0
    assert ev.metrics["all_spread_pct"] > 5.0


def test_kicad_ipc_courtyard_box_reads_back_courtyard():
    pytest.importorskip("kipy")
    from kipy.proto.board.board_types_pb2 import BoardLayer

    from edaloop import kicad_ipc_ops as ipc

    class Box:
        def __init__(self, x, y, w, h):
            self.pos = type("V", (), {"x": x, "y": y})()
            self.size = type("V", (), {"x": w, "y": h})()

    def shape(lyr):
        stroke = type("S", (), {"width": 100_000})()
        attrs = type("A", (), {"stroke": stroke})()
        return type("Sh", (), {"layer": lyr, "attributes": attrs})()

    fp = type("FP", (), {
        "layer": BoardLayer.BL_B_Cu,
        "definition": type("D", (), {"shapes": [shape(BoardLayer.BL_B_CrtYd)], "pads": []})(),
    })()
    board = type("B", (), {"get_item_bounding_box": lambda self, s: Box(1_000_000, 2_000_000, 4_000_000, 6_000_000)})()
    assert ipc._courtyard_box(board, fp) == (1_050_000, 2_050_000, 4_950_000, 7_950_000)


# ----------------------------------------------------------------------------------------------- P1 fixes

def test_ipc_session_noop_on_swig_and_reentrant(monkeypatch):
    _toolchain_with(monkeypatch, Path("/tmp"), kicad_backend="swig")
    with toolchain.ipc_session() as sock:
        assert sock is None
    monkeypatch.setenv("EDALOOP_IPC_SOCKET", "ipc:///tmp/already.sock")
    monkeypatch.setattr(toolchain, "kicad_backend", lambda: "ipc")
    with toolchain.ipc_session() as sock:
        assert sock is None


def test_ipc_session_live_multi_op_leaves_no_process(tmp_path):
    import subprocess
    import sys

    cli = _kicad_11_cli()
    if not cli:
        pytest.skip("KiCad 11 IPC not installed")
    cfg = tmp_path / "tc.yaml"
    cfg.write_text(f"kicad_cli: {cli}\nkicad_backend: ipc\nipc_python: {sys.executable}\n")
    board = tmp_path / "b.kicad_pcb"
    board.write_text(
        PCB.rstrip().removesuffix(")")
        + ' (gr_rect (start 0 0) (end 20 10) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts")))\n'
    )
    (tmp_path / "b.kicad_pro").write_text("{}")
    env = {**os.environ, "EDALOOP_TOOLCHAIN_CONFIG": str(cfg)}
    code = (
        "from edaloop import toolchain\n"
        "with toolchain.ipc_session() as u:\n"
        "  assert u and u.startswith('ipc://')\n"
        f"  r1 = toolchain.kicad_op('board_facts', {str(board)!r}, {str(tmp_path / 'f1.json')!r})\n"
        f"  r2 = toolchain.kicad_op('fill_zones', {str(board)!r}, {str(tmp_path / 'out.kicad_pcb')!r})\n"
        "  assert r1.returncode == 0 and r2.returncode == 0\n"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_global_coupon_cache_reuses_identical_coupon_across_projects(monkeypatch, tmp_path):
    import subprocess

    cache_root = tmp_path / "coupon_cache"
    monkeypatch.setenv("EDALOOP_COUPON_CACHE", str(cache_root))
    (tmp_path / "p1").mkdir()
    (tmp_path / "p2").mkdir()
    p1 = make(tmp_path / "p1")
    p2 = make(tmp_path / "p2")
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    for ws in (ws1, ws2):
        (ws / "em").mkdir(parents=True)
        (ws / "results").mkdir(parents=True)
    calls = []

    def fake_crf(cmd, cwd=None, **kw):
        calls.append(Path(cwd))
        (Path(cwd) / "results" / "emerge_Accurate.1.s2p").write_text("# Hz S RI R 50\n3e9 0.9 0 0.1 0 0.1 0 0.9 0\n")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(checks.toolchain, "run", fake_crf)
    cfg = {"length_um": 10000, "width_um": 500, "gap_um": 300, "side_um": 3000,
           "signal_layer": "F.Cu", "ground_layer": "In1.Cu", "fmin_ghz": 1, "fmax_ghz": 5}
    solver = {"solver": "emerge", "quality": "Accurate"}
    cdir = checks._coupon_cache_dir(cfg, Board(p1.board))
    s2p1, secs1 = checks._em_run(p1, cfg, ws1, "emerge_Accurate", "cells/COUPON/layout/COUPON.clay", solver, cache_dir=cdir)
    assert len(calls) == 1 and secs1 is not None and s2p1.exists()
    s2p2, secs2 = checks._em_run(p2, cfg, ws2, "emerge_Accurate", "cells/COUPON/layout/COUPON.clay", solver, cache_dir=cdir)
    assert len(calls) == 1 and secs2 is None and s2p2.read_text() == s2p1.read_text()


def test_placement_search_cap_bounds_grid_search(tmp_path):
    from edaloop.placement import critique
    from edaloop.scripts.kicad_pcb import Board as Geo

    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20241229)\n'
        + _fp("J1", 0, 0, [("1", 0, 0, 0.5, 0.5, "RF")])
        + _fp("J2", 12, 0, [("1", 0, 0, 0.5, 0.5, "RF")])
        + ")\n"
    )
    chains = [("RF", ("J1", "1"), ("J2", "1"))]
    assert critique(Geo(tmp_path / "b.kicad_pcb"), chains, cfg={"search_cap": 2}).metrics["rf_hops_blocked"] == 1
    assert critique(Geo(tmp_path / "b.kicad_pcb"), chains, cfg={"search_cap": 50000}).metrics["rf_hops_blocked"] == 0


def test_spice_ngspice47_ground_aliases_klu_and_templates(tmp_path):
    from edaloop import spice as sp

    parts = [
        sp.Part("R1", "1k", "1k", {"1": "IN", "2": "AGND"}),
        sp.Part("R2", "1k", "1k", {"1": "IN", "2": "GND_RF"}),
    ]
    models = {p.ref: sp.resolve(p, {}, {}) for p in parts}
    deck = sp.build_deck("t", parts, models, sp.bench_template("sequencer", stimulus=["V1 IN 0 PWL(0 0 1u 5)"]))
    assert ".option noacct klu" in deck
    assert ".save nointernals v(rail1) v(rail2)" in deck
    assert "RR1 IN 0 1k" in deck and "RR2 IN 0 1k" in deck

    noise_deck = sp.build_deck(
        "n", [], {},
        sp.bench_template("noise", table={"name": "E1", "out": "out", "ctrl": "mid", "points": [(-1, -2), (0, 0), (1, 2)]}),
        spice_cfg={"klu": True},
    )
    assert "klu" not in noise_deck.lower()
    assert "TABLE {V(mid)}" in noise_deck

    pss_deck = sp.build_deck("pss", [], {}, sp.bench_template("pss", node="out"))
    assert "pss 1Meg 1u out" in pss_deck and ".save v(out)" in pss_deck


@pytest.mark.skipif(shutil.which("ngspice") is None, reason="ngspice not installed")
def test_ngspice47_live_klu_sequencer_and_table_noise(tmp_path):
    from edaloop import spice as sp

    parts = [
        sp.Part("R1", "1k", "1k", {"1": "IN", "2": "RAIL1"}),
        sp.Part("C1", "1n", "1n", {"1": "RAIL1", "2": "PGND"}),
    ]
    models = {p.ref: sp.resolve(p, {}, {}) for p in parts}
    seq = sp.bench_template(
        "sequencer",
        rails=["RAIL1"],
        tstep="100n",
        tstop="10u",
        stimulus=["V1 IN 0 PWL(0 0 1u 5 10u 5)"],
        measure=[".meas tran v_final find v(RAIL1) at=9u"],
    )
    r_seq = sp.run_deck(sp.build_deck("seq", parts, models, seq), tmp_path, "seq")
    assert r_seq["values"]["v_final"] == pytest.approx(5.0, abs=0.05)

    noise_bench = sp.bench_template(
        "noise",
        output="out",
        source="V1",
        sweep="dec 5 1Meg 100Meg",
        table={"name": "E1", "out": "out", "ctrl": "mid", "points": [(-1, -2), (0, 0), (1, 2)]},
        stimulus=["V1 in 0 DC 0 AC 1", "Rsrc in mid 50", "Rload out 0 50"],
    )
    r_noise = sp.run_deck(sp.build_deck("noise", [], {}, noise_bench), tmp_path, "noise")
    assert r_noise["values"]["onoise_rms"] > 0.0


# ----------------------------------------------------------------------------------------------- P2 HDI parity

_HDI_BOARD = """(kicad_pcb (version 20261031) (generator "test")
  (layers
    (0 "F.Cu" signal)
    (4 "In1.Cu" power)
    (6 "In2.Cu" signal)
    (2 "B.Cu" signal)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "prepreg") (thickness 0.08) (material "FR4"))
      (layer "In1.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 2" (type "core") (thickness 0.25) (material "FR4"))
      (layer "In2.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 3" (type "prepreg") (thickness 0.08) (material "FR4"))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "") (net 1 "GND") (net 2 "LVDS_A_P") (net 3 "LVDS_A_N") (net 4 "LVDS_B_P") (net 5 "LVDS_B_N") (net 6 "VDD")
  (via micro (at 5 5) (size 0.25) (drill 0.1) (layers "F.Cu" "In1.Cu") (net 2))
  (via micro (at 5 5) (size 0.25) (drill 0.1) (layers "In1.Cu" "In2.Cu") (net 2))
  (via micro (at 8 5) (size 0.25) (drill 0.1) (layers "F.Cu" "In2.Cu") (net 3))
  (via blind (at 12 5) (size 0.4) (drill 0.2) (layers "In1.Cu" "In2.Cu") (net 1))
  (segment (start 0 0) (end 10 0) (width 0.15) (layer "F.Cu") (net 2))
  (segment (start 0 1) (end 12 1) (width 0.15) (layer "F.Cu") (net 3))
  (segment (start 0 4) (end 20 4) (width 0.15) (layer "F.Cu") (net 4))
  (segment (start 0 5) (end 20 5) (width 0.15) (layer "F.Cu") (net 5))
  (zone (net 1) (net_name "GND") (layer "In1.Cu") (priority 1)
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (zone (net 6) (net_name "VDD") (layer "In1.Cu") (priority 1)
    (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15))))
)"""


def test_hdi_pcbfile_and_boardread_parse_micro_blind_and_zone_priority(tmp_path):
    from edaloop import boardread

    pcb = tmp_path / "hdi.kicad_pcb"
    pcb.write_text(_HDI_BOARD)
    b = Board(pcb)
    assert b.copper_layers() == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    vias = [t for t in b.tracks if t.kind == "via"]
    assert [(v.via_type, v.layers) for v in vias[:4]] == [
        ("micro", ("F.Cu", "In1.Cu")),
        ("micro", ("In1.Cu", "In2.Cu")),
        ("micro", ("F.Cu", "In2.Cu")),
        ("blind", ("In1.Cu", "In2.Cu")),
    ]
    assert b.zones()[0]["priority"] == 1
    br = boardread.BOARD(str(pcb))
    br_vias = [t for t in br.GetTracks() if t.GetClass() == "PCB_VIA"]
    assert br_vias[0].GetViaType() == boardread.VIATYPE_MICROVIA
    assert br_vias[3].GetViaType() == boardread.VIATYPE_BLIND_BURIED
    assert br.Zones()[0].GetAssignedPriority() == 1


def test_hdi_audits_detect_via_span_aspect_stacking_skew_and_zone_priority(tmp_path):
    from edaloop import hdi

    pcb = tmp_path / "hdi.kicad_pcb"
    pcb.write_text(_HDI_BOARD)
    b = Board(pcb)
    cfg = {
        "max_microvia_aspect": 1.0,
        "max_stacked_microvias": 1,
        "max_via_diff": 0,
        "max_group_skew_mm": 2.0,
        "diff_pairs": [
            {"name": "LVDS_A", "pos": "LVDS_A_P", "neg": "LVDS_A_N", "max_skew_mm": 0.5, "group": "LVDS"},
            {"name": "LVDS_B", "pos": "LVDS_B_P", "neg": "LVDS_B_N", "max_skew_mm": 0.5, "group": "LVDS"},
        ],
    }
    metrics, findings = hdi.audit(b, cfg)
    ids = {fid for fid, _, _ in findings}
    assert "hdi:via:micro_span" in ids
    assert "hdi:via:micro_aspect" in ids      # (0.08 + 0.25) / 0.1 = 3.3 > 1.0
    assert "hdi:via:stacked_depth" in ids     # depth 2 at (5, 5) > 1
    assert "hdi:diff_pair:LVDS_A:skew" in ids
    assert "hdi:diff_pair:LVDS_A:via_mismatch" in ids
    assert "hdi:diff_pair:group:LVDS" in ids
    assert any(fid.startswith("hdi:zone_priority:") for fid in ids)

    # Distinguishing zone priorities resolves zone_priority collision cleanly.
    fixed_zones = _HDI_BOARD.replace('(net 6) (net_name "VDD") (layer "In1.Cu") (priority 1)',
                                     '(net 6) (net_name "VDD") (layer "In1.Cu") (priority 2)')
    pcb.write_text(fixed_zones)
    z_metrics, z_find = hdi.audit_zone_priorities(Board(pcb))
    assert z_metrics["collision_count"] == 0 and z_find == []

    # Auto-discovery without explicit diff_pairs finds LVDS_A and LVDS_B.
    d_metrics, _ = hdi.audit_diff_pairs(Board(pcb))
    assert set(d_metrics["pairs"]) == {"LVDS_A", "LVDS_B"}


def test_hdi_coupled_pair_plan_and_skew_tuning_and_check_staleness(tmp_path):
    from edaloop import hdi

    plan = hdi.plan_coupled_pair(
        "ETH_P", "ETH_N",
        (0.0, 1.0), (0.0, 0.0),
        (10.0, 1.0), (10.0, 0.0),
        width_mm=0.15, gap_mm=0.15, layer="F.Cu", via_layers=("F.Cu", "In1.Cu"),
    )
    assert len(plan["vias"]) == 4 and all(v["type"] == "micro" for v in plan["vias"])
    assert math.isclose(plan["pos_length_mm"], plan["neg_length_mm"], abs_tol=0.05)

    tuned = hdi.tune_pair_skew({"net": "ETH_P", "start": [0.0, 0.0], "end": [10.0, 0.0], "width": 0.15, "layer": "F.Cu"}, delta_mm=1.6)
    assert tuned["added_mm"] == pytest.approx(1.6, abs=1e-4)
    assert len(tuned["segments"]) >= 5

    # @check("hdi") ledger integration & hdi_config staleness.
    (tmp_path / "b.kicad_pcb").write_text(_HDI_BOARD)
    (tmp_path / "edaloop.yaml").write_text("name: h\nboard: b.kicad_pcb\ngate: [hdi]\nhdi: {max_microvia_aspect: 5.0, max_stacked_microvias: 4}\n")
    p = Project(tmp_path)
    ev = checks.run_check(p, "hdi")
    assert checks.current_inputs(p, ev)
    (tmp_path / "edaloop.yaml").write_text("name: h\nboard: b.kicad_pcb\ngate: [hdi]\nhdi: {max_microvia_aspect: 1.0, max_stacked_microvias: 4}\n")
    assert not checks.current_inputs(Project(tmp_path), ev)
