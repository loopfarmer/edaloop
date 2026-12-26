"""Testbench: the open (public web) house rulesets, built from the houses' live pages and run through every consumer.

Needs the network, so it is skipped unless EDALOOP_FETCH_TESTS=1. CI runs it weekly (.github/workflows/house-rules.yml):
a failure there most often means a house changed its page, and the recipe needs a person to look at it.

For each bundled recipe it fetches the pages, builds the package and checks:
  - the build reads every value the recipe places, and misses only what is known to be missing (anything new
    missing is drift), with no value it couldn't parse and a package that passes `check_package`;
  - every value a build gives is a draft, and lengths are within physical bounds for their key;
  - every tier, IPC class and process resolves, and the via geometry it implies is drillable (pad over drill);
  - the KiCad DRU it emits is well formed, and KiCad itself reads it (when kicad-cli is installed);
  - the board validator, the `rules` and `house_rules` checks and the HDI audit all run on a made-up board with it,
    and every finding they make carries a citation.
The packages are built into a temporary folder; nothing is written to the user's own house-rules folder.
"""
from __future__ import annotations

import os
import shutil

import pytest
import yaml
from test_house_rules import BOARD

from edaloop import checks, hdi
from edaloop.houserules import cli as hcli
from edaloop.houserules import kicad, kicad_mcp, model, validate
from edaloop.houserules import recipe as R
from edaloop.pcbfile import Board
from edaloop.project import Project

pytestmark = pytest.mark.skipif(os.environ.get("EDALOOP_FETCH_TESTS") != "1",
                                reason="fetches the houses' public pages; set EDALOOP_FETCH_TESTS=1 to run")

OPEN = R.list_recipes(bundled_only=True)

# Values the recipe can't place yet, as of the recipe's own review. Anything else missing means the page changed.
KNOWN_MISSING = {
    "pcbway": {"copper.outer.weight_oz", "copper.inner.weight_oz"},
    "eurocircuits": {"drill.hole_to_hole"},
    "advancedpcb": {"copper.to_edge_vscore", "panel.board_spacing"},
}

# Physical bounds (mm) for minimum-feature keys: a value outside them is a misread unit or the wrong cell.
BOUNDS = {"mask.min_clearance": (0.0, 0.5),   # zero is real: "1:1" mask, no expansion
          "copper.": (0.02, 1.0), "drill.mech": (0.05, 1.0), "drill.laser": (0.03, 0.3), "ring.": (0.01, 0.6),
          "drill.to_copper": (0.05, 1.0), "drill.hole_to_hole": (0.05, 1.5), "mask.": (0.01, 0.5), "silk.": (0.03, 3.0)}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """{house: (package dict, build report)}, every open recipe built from freshly fetched pages."""
    cache = tmp_path_factory.mktemp("house-docs")
    out = tmp_path_factory.mktemp("house-rules")
    keep = hcli.CACHE
    hcli.CACHE = cache
    try:
        res = {}
        for name in OPEN:
            rec = R.load_recipe(name)
            try:
                docs = hcli._fetch(rec, {})
            except hcli.FetchError as e:
                if e.gone:
                    raise           # the page moved: the recipe is out of date, which is what this bench is for
                res[name] = str(e)  # the site is down: not the recipe's fault, so its tests skip and say why
                continue
            pkg, rep = R.build(rec, docs)
            R.write_package(pkg, out)
            res[name] = (pkg, rep)
    finally:
        hcli.CACHE = keep
    os.environ["EDALOOP_HOUSE_RULES_PATH"] = str(out)
    yield res
    del os.environ["EDALOOP_HOUSE_RULES_PATH"]


def _house(built, name):
    got = built[name]
    if isinstance(got, str):
        pytest.skip(got)
    return got


def _key(missing: str) -> str:
    """The rule key in a build report's "missing" line ("rules/drill.mech.min/tiers/x (why)" or "drill.mech.min (why)")."""
    return next(part for part in missing.split()[0].split("/") if "." in part)


@pytest.mark.parametrize("name", OPEN)
def test_the_page_still_builds(built, name):
    pkg, rep = _house(built, name)
    assert rep["unparsed"] == [], f"{name}: values found but not read (page format changed?): {rep['unparsed']}"
    missing = {_key(m) for m in rep["missing"]}
    new = missing - KNOWN_MISSING.get(name, set())
    assert not new, f"{name}: no longer found on the page: {sorted(new)}"
    assert model.check_package(pkg) == []
    assert pkg["default_status"] == "draft"
    assert all(lf.get("status") != "confirmed" for _, sp in R._all_specs(pkg) for _, lf in R._leaves(sp))


@pytest.mark.parametrize("name", OPEN)
def test_every_selection_resolves_to_plausible_drillable_rules(built, name):
    pkg = model.Package(_house(built, name)[0])
    procs = [None, *(pkg.data.get("processes") or {})]
    for tier in pkg.tier_order:
        for cls in pkg.ipc_classes:
            for proc in procs:
                r = pkg.resolve(tier, cls, proc)
                for key, rr in r.rules.items():
                    if rr.quantity != "length" or rr.sense != "min" or isinstance(rr.value, tuple) or rr.value is None:
                        continue
                    lo, hi = next((b for p, b in BOUNDS.items() if key.startswith(p)), (0.005, 50.0))
                    assert lo <= rr.mm <= hi, f"{r.selector} {key} = {rr.mm} mm, outside {lo}..{hi} ({rr.cite.short()})"
                for kind, v in r.via_geometry().items():
                    if isinstance(v, dict) and "drill" in v:
                        assert v["pad"] > v["drill"] > 0, f"{r.selector} {kind} via {v}"


@pytest.mark.parametrize("name", OPEN)
def test_the_kicad_rules_are_well_formed(built, name, tmp_path):
    pkg = model.Package(_house(built, name)[0])
    for tier in pkg.tier_order:
        r = pkg.resolve(tier, pkg.ipc_classes[0])
        text = kicad.emit_dru(r, board_thickness_mm=1.6)
        body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        assert body.startswith("(version 1)") and body.count("(") == body.count(")"), r.selector
        rules_, _ = kicad.dru_rules(r, board_thickness_mm=1.6)
        assert rules_ and all(f'"{d.name}"' in text for d in rules_)
        pro = tmp_path / f"{tier}.kicad_pro"
        pro.write_text("{}")
        kicad.apply_to_project(pro, r)
        prof = kicad_mcp.export_profile(r)
        for k, v in prof["engineering_defaults"].items():
            if k == "min_trace_mm":
                assert v > r.mm("copper.outer.min_width") or r.mm("copper.inner.min_width") is not None


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="kicad-cli not installed")
@pytest.mark.parametrize("name", OPEN)
def test_kicad_reads_the_rules_and_cites_its_violations(built, name, tmp_path):
    pkg = model.Package(_house(built, name)[0])
    b = tmp_path / "b.kicad_pcb"
    b.write_text(BOARD)
    for tier in pkg.tier_order:
        r = pkg.resolve(tier, pkg.ipc_classes[0])
        res = validate.kicad_drc(b, r)
        assert res["ran"], f"{r.selector}: KiCad refused the rules: {res.get('reason')}"
        assert all(e["citation"] for e in res["house_violations"])


@pytest.mark.parametrize("name", OPEN)
def test_board_checks_run_and_cite(built, name, tmp_path):
    pkg = model.Package(_house(built, name)[0])
    (tmp_path / "b.kicad_pcb").write_text(BOARD)
    for tier in pkg.tier_order:
        r = pkg.resolve(tier, pkg.ipc_classes[0])
        res = validate.validate(tmp_path / "b.kicad_pcb", r)
        assert res["counts"]["error"] == 0, "a draft package's findings are warnings"
        assert all(v["citation"] for v in res["violations"])
        _, found = hdi.audit_vias(Board(tmp_path / "b.kicad_pcb"), {"house_rules": r})
        assert all(len(f) == 3 for f in found)
        (tmp_path / "edaloop.yaml").write_text(yaml.safe_dump(
            {"name": "t", "board": "b.kicad_pcb", "gate": ["rules", "house_rules"],
             "rules": {"house": r.selector, "pack": str(tmp_path / "no-pack")}}))
        p = Project(tmp_path)
        for check in ("rules", "house_rules"):
            ev = checks.run_check(p, check)
            assert ev.status != "error", f"{r.selector} {check}: {ev.summary}"
        ev = checks.run_check(p, "house_rules")
        assert any(f["id"] == "house:not_signed_off" for f in ev.findings)
