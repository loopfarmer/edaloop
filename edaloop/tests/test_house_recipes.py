"""House-rules recipes: values come only from the user's copy of a house's document.

Everything here uses a made-up house ("Examplefab") so that no real house's numbers live in this repository.
The bundled recipes are checked for locators only. When a copy of a real document is at hand, the
end-to-end builds below run against it; otherwise they say they were skipped and why.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path

import pytest
import yaml

from edaloop.houserules import model
from edaloop.houserules import recipe as R

PAGE = """<!doctype html><html><head><title>Examplefab capabilities</title><style>td{}</style></head><body>
<h1>Capabilities</h1>
<table>
<tr><th>Feature</th><th>Standard</th><th>Advanced</th></tr>
<tr><td>Min trace width</td><td>0.15 mm</td><td>0.1 mm</td></tr>
<tr><td>Min drill</td><td>0.3 mm</td><td>0.2 mm</td></tr>
<tr><td>Via</td><td>0.3 mm hole / 0.6 mm pad</td><td>-</td></tr>
<tr><td>Layers</td><td>1-8</td><td>up to 20</td></tr>
<tr><td>Blind vias</td><td>No</td><td>Yes</td></tr>
</table>
<p>Keep copper at least 0.25 mm from the board edge.</p>
</body></html>"""

PACKAGE = {
    "schema": model.SCHEMA_ID, "id": "examplefab", "name": "Examplefab", "package_version": "1",
    "tier_order": ["standard", "advanced"], "ipc_classes": [2],
    "sources": {"cap": {"title": "Capabilities", "publisher": "Examplefab", "kind": "html", "url": "https://example.invalid/cap"}},
    "rules": {
        "copper.outer.min_width": {"tiers": {
            "standard": {"value": 0.15, "unit": "mm", "cite": {"source": "cap", "label": "Min trace width"}},
            "advanced": {"value": 0.1, "unit": "mm", "note": "0.1 mm on request", "cite": {"source": "cap", "label": "Min trace width"}}}},
        "drill.mech.min": {"tiers": {
            "standard": {"value": 0.3, "unit": "mm", "cite": {"source": "cap", "label": "Min drill"}},
            "advanced": {"value": 0.2, "unit": "mm", "cite": {"source": "cap", "label": "Min drill"}}}},
        "ring.mech.min": {"value": 0.15, "unit": "mm", "cite": {"source": "cap", "label": "Via"}},
        "board.layer_count": {"tiers": {"standard": {"low": 1, "high": 8, "cite": {"source": "cap", "label": "Layers"}}}},
        "via.blind": {"tiers": {"standard": {"value": False, "cite": {"source": "cap", "label": "Blind vias"}},
                                "advanced": {"value": True, "cite": {"source": "cap", "label": "Blind vias"}}}},
        "copper.to_edge": {"value": 0.25, "unit": "mm", "cite": {"source": "cap", "section": "Edge"}},
    },
}


@pytest.fixture
def page(tmp_path):
    p = tmp_path / "cap.html"
    p.write_text(PAGE)
    return p


def _values(pkg, tier):
    r = model.Package(pkg).resolve(tier, 2)
    return {k: v.value for k, v in r.rules.items()}


def test_strip_leaves_no_values():
    rec = R.strip_package(PACKAGE)
    text = yaml.safe_dump(rec["rules"])
    assert "value:" not in text and "low:" not in text and "high:" not in text
    assert rec["schema"] == R.RECIPE_SCHEMA


def test_derive_then_build_reproduces_the_package(page):
    rec, rep = R.derive_recipe(PACKAGE, {"cap": page})
    # copper.to_edge has no label to anchor on: it stays unplaced and is reported, never guessed
    assert any("copper.to_edge" in u for u in rep["unplaced"])
    assert R.check_recipe(rec) == []
    assert "0.1 mm" not in yaml.safe_dump(rec), "a figure from a note leaked into the recipe"
    pkg, br = R.build(rec, {"cap": page})
    assert model.check_package(pkg) == []
    assert any("copper.to_edge" in m for m in br["missing"])
    want = copy.deepcopy(PACKAGE)
    del want["rules"]["copper.to_edge"]
    assert R.compare(pkg, want) == []
    assert _values(pkg, "standard")["ring.mech.min"] == pytest.approx(0.15)   # (pad - hole) / 2
    assert _values(pkg, "standard")["via.blind"] is False


def test_hand_locator_find(page):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    rec["rules"]["copper.to_edge"]["extract"] = {"find": r"at least (?P<v>[\d.]+ ?mm) from the board edge"}
    pkg, br = R.build(rec, {"cap": page})
    assert br["missing"] == [] and br["unparsed"] == []
    assert _values(pkg, "standard")["copper.to_edge"] == pytest.approx(0.25)
    assert pkg["rules"]["copper.to_edge"]["cite"]["raw"].startswith("at least")


def test_check_recipe_refuses_values_and_figures_in_notes():
    rec = R.strip_package(PACKAGE)
    rec["rules"]["drill.mech.min"]["tiers"]["standard"]["value"] = 0.3
    rec["rules"]["drill.mech.min"]["tiers"]["advanced"]["note"] = "smaller holes cost extra below 0.2 mm"
    probs = R.check_recipe(rec)
    assert any("holds value" in p for p in probs)
    assert any("note has a number" in p for p in probs)
    rec["rules"]["drill.mech.min"]["tiers"]["advanced"]["note"] = "page 17 says more; see IPC-6012 section 3.6"
    del rec["rules"]["drill.mech.min"]["tiers"]["standard"]["value"]
    assert not [p for p in R.check_recipe(rec) if "drill.mech.min" in p]


def test_a_different_copy_downgrades_every_value(page):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    rec["sources"]["cap"]["sha256"] = "0" * 64
    pkg, rep = R.build(rec, {"cap": page})
    assert rep["sources"]["cap"]["matches"] is False and rep["warnings"]
    statuses = {leaf.get("status", "confirmed") for _, spec in pkg["rules"].items() for _, leaf in R._leaves(spec)}
    assert "confirmed" not in statuses


def test_built_package_goes_to_the_user_folder_with_a_warning(page, tmp_path):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    pkg, _ = R.build(rec, {"cap": page})
    path = R.write_package(pkg, tmp_path / "rules")
    assert "don't redistribute" in path.read_text()
    os.environ["EDALOOP_HOUSE_RULES_PATH"] = str(tmp_path / "rules")
    try:
        assert model.select("examplefab/advanced").mm("drill.mech.min") == pytest.approx(0.2)
    finally:
        del os.environ["EDALOOP_HOUSE_RULES_PATH"]


@pytest.mark.parametrize("name", R.list_recipes(bundled_only=True))
def test_bundled_recipes_hold_locators_only(name):
    rec = R.load_recipe(name)
    assert R.check_recipe(rec) == []
    for sid, meta in rec["sources"].items():
        assert meta.get("title"), sid


def test_no_package_ships_with_edaloop():
    here = Path(R.__file__).parent
    assert not (here / "packages").exists() or not list((here / "packages").glob("*.y*ml"))


SUMMIT_PDF = os.environ.get("EDALOOP_SUMMIT_PG001")


@pytest.mark.skipif(not SUMMIT_PDF, reason="set EDALOOP_SUMMIT_PG001 to your copy of Summit's PG-001 to build it end to end")
def test_summit_builds_from_the_users_copy(tmp_path):
    rec = R.load_recipe("summit")
    pkg, rep = R.build(rec, {"pg001": SUMMIT_PDF})
    assert rep["missing"] == [] and rep["unparsed"] == [], rep
    assert model.check_package(pkg) == []
    rules = model.Package(pkg).resolve("advanced", 2)
    assert rules.rules["drill.mech.min"].value > 0 and rules.rules["drill.hole_to_hole"].status == "not_published"


def _statuses(pkg):
    return {f"{p}{s}": lf.get("status") for p, sp in R._all_specs(pkg) for s, lf in R._leaves(sp)}


def test_a_built_package_is_a_draft_until_a_person_signs_it_off(page):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    pkg, _ = R.build(rec, {"cap": page})
    assert pkg["default_status"] == "draft" and "confirmed" not in _statuses(pkg).values()
    assert model.Package(pkg).resolve("standard", 2).get("drill.mech.min").status == "draft"
    with pytest.raises(R.BuildError, match="needs a name"):
        R.signoff(pkg, " ")
    with pytest.raises(R.BuildError, match="no such rule"):
        R.signoff(pkg, "Pat", keys=["drill.nope"])
    done = R.signoff(pkg, "Pat", keys=["drill.mech.min"], today="2026-12-09")
    assert done and all("drill.mech.min" in d for d in done)
    r = model.Package(pkg).resolve("standard", 2)
    assert r.get("drill.mech.min").status == "confirmed" and r.get("copper.outer.min_width").status == "draft"
    R.signoff(pkg, "Pat")
    assert model.check_package(pkg) == []
    assert pkg["review"]["signoffs"][-1]["keys"] == "all draft values"
    assert "draft" not in _statuses(pkg).values()


def test_a_signoff_survives_an_identical_rebuild_and_nothing_else(page):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    old, _ = R.build(rec, {"cap": page})
    R.signoff(old, "Pat")
    same, _ = R.build(rec, {"cap": page})
    got = R.carry_signoff(same, old)
    assert got["carried"] and not got["dropped"] and _statuses(same) == _statuses(old)
    # the document changed: nothing carries
    page.write_text(page.read_text().replace("0.2 mm", "0.25 mm"))
    changed, _ = R.build(rec, {"cap": page})
    got = R.carry_signoff(changed, old)
    assert not got["carried"] and got["dropped"] and "changed" in got["reason"]
    assert "confirmed" not in _statuses(changed).values()
    # same document, but the recipe now reads one rule differently: only that rule drops
    page.write_text(PAGE)
    old2, _ = R.build(rec, {"cap": page})
    R.signoff(old2, "Pat")
    old2["rules"]["drill.mech.min"] = copy.deepcopy(old2["rules"]["drill.mech.min"])
    for _, lf in R._leaves(old2["rules"]["drill.mech.min"]):
        lf["note"] = "read differently last time"
    new2, _ = R.build(rec, {"cap": page})
    got = R.carry_signoff(new2, old2)
    assert got["dropped"] == ["rules/drill.mech.min"] and "rules/drill.mech.min" not in got["carried"]
    assert model.Package(new2).resolve("standard", 2).get("drill.mech.min").status == "draft"
    assert model.Package(new2).resolve("standard", 2).get("via.blind").status == "confirmed"


def test_a_changed_page_shows_as_drift(page):
    rec, _ = R.derive_recipe(PACKAGE, {"cap": page})
    old, _ = R.build(rec, {"cap": page})
    assert R.drift(old, old) == {"lost": [], "changed": []}
    page.write_text(page.read_text().replace("0.2 mm", "0.25 mm"))
    new, _ = R.build(rec, {"cap": page})
    d = R.drift(new, old)
    assert d["changed"] and all(": now " in c and ", was " in c for c in d["changed"])
    gone = copy.deepcopy(new)
    k = next(iter(gone["rules"]))
    del gone["rules"][k]
    assert R.drift(gone, old)["lost"] == [f"rules/{k}"]
