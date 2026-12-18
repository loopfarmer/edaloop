import pytest

from edaloop import thermal


def fixture(tmp_path, vias):
    path = tmp_path / "hdi.kicad_pcb"
    path.write_text(f"""(kicad_pcb
      (layers (0 "F.Cu" signal) (2 "In1.Cu" signal) (4 "In2.Cu" signal) (31 "B.Cu" signal))
      (setup (stackup (layer "F.Cu" (type "copper") (thickness .035))
        (layer "d1" (type "prepreg") (thickness .1))
        (layer "In1.Cu" (type "copper") (thickness .018))
        (layer "d2" (type "core") (thickness 1.2))
        (layer "In2.Cu" (type "copper") (thickness .018))
        (layer "d3" (type "prepreg") (thickness .1))
        (layer "B.Cu" (type "copper") (thickness .035))))
      (gr_rect (start 0 0) (end 5 5) (layer "Edge.Cuts"))
      {vias})""")
    return path


def via(kind, start, end):
    return f'(via {kind} (at 2 2) (size .3) (drill .1) (layers "{start}" "{end}") (net "P"))'


def test_hdi_spans_and_process(tmp_path):
    path = fixture(tmp_path, via("micro", "In1.Cu", "F.Cu") + via("blind", "In1.Cu", "In2.Cu")
                   + via("blind", "B.Cu", "In2.Cu") + via("", "F.Cu", "B.Cu"))
    settings = {"via_construction": {"micro": {"copper_filled": True}, "buried": {"plating_um": 15}}}
    problem = thermal.export_problem(path, [], settings=settings)
    assert thermal.via_counts(problem) == {"micro": 1, "buried": 1, "blind": 1, "through": 1}
    assert [v["span"] for v in problem["vias"]] == [[0, 1], [1, 2], [2, 3], [0, 3]]
    assert [v["plating_um"] for v in problem["vias"]] == [25, 15, 25, 25]
    assert [v["copper_filled"] for v in problem["vias"]] == [True, False, False, False]


@pytest.mark.parametrize("end", ["F.Cu", "In2.Cu", "In8.Cu"])
def test_invalid_microvia(tmp_path, end):
    with pytest.raises(ValueError, match="span"):
        thermal.export_problem(fixture(tmp_path, via("micro", "F.Cu", end)), [])


def test_old_solver_cannot_certify_hdi(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = fixture(tmp_path, via("micro", "F.Cu", "In1.Cu"))
    problem = thermal.export_problem(path, [])
    monkeypatch.setattr(thermal.toolchain, "paths", lambda: {"boardfield": str(path)})

    def old_solver(cmd, timeout):
        (tmp_path / "field_result.json").write_text('[{"converged":true}]')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(thermal.toolchain, "run", old_solver)
    with pytest.raises(RuntimeError, match="rebuild boardfield"):
        thermal.run_field(problem, tmp_path)


@pytest.mark.parametrize("spec", [{"plating_um": 0}, {"copper_filled": "false"}, {"filled": True}])
def test_invalid_process(tmp_path, spec):
    path = fixture(tmp_path, via("micro", "F.Cu", "In1.Cu"))
    with pytest.raises(ValueError, match="construction"):
        thermal.export_problem(path, [], settings={"via_construction": {"micro": spec}})


def test_missing_dielectric(tmp_path):
    path = fixture(tmp_path, via("blind", "In1.Cu", "In2.Cu"))
    path.write_text(path.read_text().replace("(thickness 1.2)", "(thickness 0)"))
    with pytest.raises(ValueError, match="dielectric"):
        thermal.export_problem(path, [])
