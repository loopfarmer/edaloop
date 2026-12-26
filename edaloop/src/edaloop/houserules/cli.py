"""`edaloop rules ...`: house rules from the user's own copies of the houses' documents.

    edaloop rules list                                   recipes edaloop ships, and the packages you have built
    edaloop rules build summit --source pg001=PG-001.pdf  read your copy, write ~/.config/edaloop/house-rules/summit.yaml
    edaloop rules build jlcpcb --fetch                   download the house's public pages first (to ~/.cache/edaloop/house-docs)
    edaloop rules show summit/advanced/class2            the resolved rules, with a citation for every value
    edaloop rules derive my.yaml --source id=doc.pdf     write a recipe (locators, no values) from a package you curated
    edaloop rules check FILE                             validate a package or a recipe
    edaloop rules signoff summit --by NAME [--key K]     confirm draft values after checking them against the document
    edaloop rules dru summit/advanced/class2 --board B.kicad_pcb [--write] [--project]
                                                         KiCad rules (.kicad_dru, and .kicad_pro design_settings) with citations
    edaloop rules validate summit/advanced/class2 B.kicad_pcb [--kicad]
                                                         the board against the house, every violation cited
    edaloop rules ingest DOC.pdf --id myfab --name "My Fab" [--tiers A,B] [--section 3-7 --section flex=8-11] [--llm]
                                                         a first draft from a document, for review
    edaloop rules diff DRAFT.yaml REFERENCE.yaml          what a draft got right, wrong and missed
    edaloop rules profile summit/advanced/class2          the kicad_mcp_rules profile for a selection (--import FILE for the reverse)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from . import model
from . import recipe as R

CACHE = Path("~/.cache/edaloop/house-docs").expanduser()


def _sources(pairs: list[str]) -> dict[str, Path]:
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"--source wants ID=PATH, got {p!r}")
        k, v = p.split("=", 1)
        out[k] = Path(v).expanduser()
    return out


class FetchError(RuntimeError):
    """A house's page couldn't be read. `gone` is True when the site says it no longer exists (404, 410)."""

    def __init__(self, sid: str, url: str, why: str, gone: bool):
        super().__init__(f"{sid}: couldn't fetch {url}: {why}")
        self.gone = gone


def _get(sid: str, url: str, tries: int = 3) -> bytes:
    import time
    import urllib.error
    import urllib.request
    why = ""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "edaloop-house-rules"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                raise FetchError(sid, url, f"HTTP {e.code}: the page has moved or gone; the recipe needs its new address",
                                 True) from e
            why = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError) as e:
            why = str(getattr(e, "reason", e))
        if i + 1 < tries:
            time.sleep(2 * (i + 1))
    raise FetchError(sid, url, f"{why} after {tries} tries; the site may be down, so try again later", False)


def _fetch(rec: dict, have: dict) -> dict:
    """Download each public web source the user hasn't given, into the user's cache. PDFs are never fetched."""
    out = dict(have)
    CACHE.mkdir(parents=True, exist_ok=True)
    for sid, meta in (rec.get("sources") or {}).items():
        if sid in out:
            continue
        url = meta.get("url")
        if meta.get("kind") != "html" or not url:
            print(f"{sid}: not fetched ({meta.get('title')}); give your copy with --source {sid}=PATH", file=sys.stderr)
            continue
        dest = CACHE / f"{rec['id']}-{sid}.html"
        dest.write_bytes(_get(sid, url))
        print(f"{sid}: fetched {url} -> {dest}", file=sys.stderr)
        out[sid] = dest
    return out


def main(argv: list[str], as_json: bool = False) -> int:
    ap = argparse.ArgumentParser(prog="edaloop rules", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("list")
    b = sub.add_parser("build", help="build a package from a recipe and your copies of its sources")
    b.add_argument("recipe", help="a bundled recipe name or a recipe file")
    b.add_argument("--source", action="append", metavar="ID=PATH")
    b.add_argument("--fetch", action="store_true", help="download public web sources that weren't given")
    b.add_argument("--out", type=Path, help=f"folder to write to (default {R.USER_DIR})")
    b.add_argument("--compare", type=Path, help="a package to compare the build against, value by value")
    s = sub.add_parser("show")
    s.add_argument("selector", help="house[/tier][/classN][@process]")
    d = sub.add_parser("derive", help="write a recipe from a curated package and the documents it cites")
    d.add_argument("package", type=Path)
    d.add_argument("--source", action="append", metavar="ID=PATH", required=True)
    d.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("file", type=Path)
    so = sub.add_parser("signoff", help="confirm a built package's draft values after checking them against the document")
    so.add_argument("house")
    so.add_argument("--by", required=True, help="who checked them")
    so.add_argument("--key", action="append", help="only this rule key (repeatable); default every draft value")
    du = sub.add_parser("dru", help="KiCad custom rules and project rules for a selection")
    du.add_argument("selector")
    du.add_argument("--board", type=Path, help="the .kicad_pcb: its stackup gives the thickness, and its own .kicad_dru is kept")
    du.add_argument("--thickness", type=float, help="board thickness in mm, for the aspect-ratio drill floor")
    du.add_argument("--write", action="store_true", help="write the board's .kicad_dru (the board's own rules are appended)")
    du.add_argument("--project", action="store_true", help="also merge the rules into the board's .kicad_pro")
    va = sub.add_parser("validate", help="check a board against a selection")
    va.add_argument("selector")
    va.add_argument("board", type=Path)
    va.add_argument("--kicad", action="store_true", help="also run KiCad's DRC with the house's rules and cite its violations")
    ig = sub.add_parser("ingest", help="a draft package from a house's document")
    ig.add_argument("document", type=Path)
    ig.add_argument("--id", required=True)
    ig.add_argument("--name", required=True)
    ig.add_argument("--title", default="")
    ig.add_argument("--source-id", default="doc")
    ig.add_argument("--tiers", help="tier column names as printed, comma separated (default: found from the table headers)")
    ig.add_argument("--section", action="append", help="pages for the rigid rules (3-7) or a process (flex=8-11); repeatable")
    ig.add_argument("--llm", action="store_true", help="ask Claude to map the rows no label matched")
    ig.add_argument("--out", type=Path, help=f"where to write the draft (default {R.USER_DIR}/<id>.draft.yaml)")
    df = sub.add_parser("diff")
    df.add_argument("draft", type=Path)
    df.add_argument("reference", type=Path)
    pf = sub.add_parser("profile", help="kicad_mcp_rules profile for a selection, or --import one as a draft package")
    pf.add_argument("selector", nargs="?")
    pf.add_argument("--import", dest="import_file", type=Path)
    a = ap.parse_args(argv)

    def out(data, text):
        print(json.dumps(data, indent=1, default=str) if as_json else text(data))

    if a.op == "list":
        built = {p.id: str(p.path) for p in model.list_packages()} if hasattr(model, "list_packages") else {}
        data = {"recipes": R.list_recipes(), "built": built}
        out(data, lambda x: "recipes: " + ", ".join(x["recipes"]) + "\nbuilt:   "
            + (", ".join(f"{k} ({v})" for k, v in x["built"].items()) or "none yet; run `edaloop rules build <house>`"))
        return 0
    if a.op == "build":
        rec = R.load_recipe(a.recipe)
        docs = _sources(a.source)
        if a.fetch:
            docs = _fetch(rec, docs)
        pkg, rep = R.build(rec, docs)
        problems = model.check_package(pkg)
        dest = (Path(a.out).expanduser() if a.out else R.USER_DIR) / f"{pkg['id']}.yaml"
        previous = yaml.safe_load(dest.read_text()) if dest.is_file() else None
        carried = R.carry_signoff(pkg, previous) if previous else {"carried": [], "dropped": []}
        drift = R.drift(pkg, previous) if previous else {}
        path = R.write_package(pkg, a.out)
        data = {"package": str(path), "missing": rep["missing"], "unparsed": rep["unparsed"],
                "warnings": rep["warnings"], "sources": rep["sources"], "problems": problems, "signoff": carried,
                "drift": drift}
        if not carried["carried"]:
            rep["warnings"].append(f"every value is a draft until a person checks it against the document: "
                                   f"edaloop rules signoff {pkg['id']} --by NAME")
        # Web pages carry no fixed copy to hash against, so a changed page shows up here, as a changed build.
        if drift.get("lost"):
            rep["warnings"].append(f"{len(drift['lost'])} rule(s) the previous build had are gone (the source may have changed): "
                                   + ", ".join(drift["lost"]))
        if drift.get("changed"):
            rep["warnings"].append(f"{len(drift['changed'])} value(s) differ from the previous build: " + "; ".join(drift["changed"][:10])
                                   + (" ..." if len(drift["changed"]) > 10 else ""))
        if carried["dropped"]:
            rep["warnings"].append(f"sign-off no longer holds for {len(carried['dropped'])} rule(s)"
                                   + (f": {carried['reason']}" if carried.get("reason") else ", their values changed"))
        if a.compare:
            data["differences"] = R.compare(pkg, yaml.safe_load(a.compare.read_text()))
        out(data, lambda x: "\n".join([f"wrote {x['package']}"]
            + [f"warning: {w}" for w in x["warnings"]]
            + [f"not found: {m}" for m in x["missing"]] + [f"not read: {m}" for m in x["unparsed"]]
            + [f"problem: {m}" for m in x["problems"]] + [f"differs: {m}" for m in x.get("differences", [])]))
        return 1 if problems or rep["unparsed"] else 0
    if a.op == "show":
        rules = model.select(a.selector)
        out(rules.as_dict(), lambda x: yaml.safe_dump(x, sort_keys=False, width=140, allow_unicode=True))
        return 0
    if a.op == "derive":
        rec, rep = R.derive_recipe(yaml.safe_load(a.package.read_text()), _sources(a.source))
        a.out.write_text(yaml.safe_dump(rec, sort_keys=False, width=160, allow_unicode=True))
        out({"recipe": str(a.out), **rep}, lambda x: f"wrote {x['recipe']}: {x['placed']} placed, {len(x['unplaced'])} unplaced"
            + "".join(f"\n  unplaced: {u}" for u in x["unplaced"]))
        return 0
    if a.op == "signoff":
        pkg_obj = model.load_package(a.house)
        raw = yaml.safe_load(pkg_obj.path.read_text())
        head = "".join(ln + "\n" for ln in pkg_obj.path.read_text().splitlines() if ln.startswith("#"))
        done = R.signoff(raw, a.by, keys=a.key)
        problems = model.check_package(raw)
        if problems:
            raise SystemExit("not written: " + "; ".join(problems[:5]))
        pkg_obj.path.write_text(head + yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, width=140))
        left = sorted({f"{p}{s}: {lf.get('status')}" for p, sp in R._all_specs(raw) for s, lf in R._leaves(sp)
                       if lf.get("status") not in ("confirmed", "not_published", "draft")})
        drafts = sum(1 for _, sp in R._all_specs(raw) for _, lf in R._leaves(sp) if lf.get("status") == "draft")
        out({"package": str(pkg_obj.path), "confirmed": len(done), "still_draft": drafts, "still_in_doubt": left},
            lambda x: f"{x['package']}: {x['confirmed']} value(s) confirmed by {a.by}; {x['still_draft']} still draft"
            + "".join(f"\n  in doubt, needs the house or an edit first: {s}" for s in x["still_in_doubt"]))
        return 0
    if a.op == "dru":
        from ..pcbfile import Board
        from . import kicad
        rules = model.select(a.selector)
        thick = a.thickness or (Board(a.board).board_height_mm() if a.board else None)
        extra = ""
        own = a.board.with_suffix(".kicad_dru") if a.board else None
        if own and own.exists():
            # Every rule the board has that isn't one of ours, read rule by rule: no marker needed.
            extra = kicad.board_own_rules(own.read_text())
        text = kicad.emit_dru(rules, board_thickness_mm=thick, extra=extra)
        if a.write:
            if not a.board:
                raise SystemExit("--write needs --board")
            own.write_text(text)
            print(f"wrote {own}", file=sys.stderr)
            if a.project:
                print(json.dumps(kicad.apply_to_project(a.board.with_suffix(".kicad_pro"), rules), indent=1), file=sys.stderr)
        else:
            print(text)
        return 0
    if a.op == "validate":
        from . import validate
        rules = model.select(a.selector)
        res = validate.validate(a.board, rules)
        if a.kicad:
            res["kicad"] = validate.kicad_drc(a.board, rules)

        def text(x):
            lines = [f"{x['board']} against {x['selector']}: {x['counts']['error']} error(s), {x['counts']['warning']} warning(s)"]
            if not x["signed_off"] and x.get("draft_package"):
                lines.append("  nobody has signed this package off, so its values are drafts and every finding is a warning"
                             " (edaloop rules signoff)")
            for v in x["violations"]:
                lines.append(f"  {v['severity']:7} {v['key']}: {v['message']}, {v['measured']} against {v['limit']}"
                             f" ({v['count']}x, e.g. {v['where']})\n          {v['citation']}")
            lines += [f"  not checked: {n}" for n in x["not_checked"]]
            k = x.get("kicad")
            if k:
                lines.append("  KiCad DRC: " + (", ".join(f"{e['rule']} {e['count']}x" for e in k["house_violations"]) or "no house violations")
                             if k.get("ran") else f"  KiCad DRC not run: {k.get('reason')}")
            return "\n".join(lines)
        out(res, text)
        return 1 if res["counts"]["error"] else 0
    if a.op == "ingest":
        from . import ingest
        tiers = [t.strip() for t in a.tiers.split(",")] if a.tiers else None
        pkg, rep = ingest.ingest(a.document, a.id, a.name, tiers=tiers, source_id=a.source_id, title=a.title,
                                 sections=ingest.parse_sections(a.section), llm=a.llm)
        dest = a.out or (R.USER_DIR / f"{a.id}.draft.yaml")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("# Draft by `edaloop rules ingest`: unreviewed, and it holds numbers from the house's document. Don't commit it.\n"
                        + yaml.safe_dump(pkg, sort_keys=False, width=140, allow_unicode=True))
        out({"draft": str(dest), "keys": rep["keys"], "conflicts": rep["conflicts"], "unmapped": rep["unmapped"],
             "problems": model.check_package(pkg)},
            lambda x: f"wrote {x['draft']}: {x['keys']} keys, {len(x['conflicts'])} conflict(s), {len(x['unmapped'])} unmapped row(s)"
            + "".join(f"\n  unmapped p.{u['page']}: {u['label']} | {' | '.join(u['cells'][:3])}" for u in x["unmapped"][:40]))
        return 0
    if a.op == "diff":
        from . import ingest
        d = ingest.diff(yaml.safe_load(a.draft.read_text()), yaml.safe_load(a.reference.read_text()))
        out(d, lambda x: f"{x['keys_agreeing']} of {x['keys_in_both']} shared keys agree\n"
            + "".join(f"  differs: {s}\n" for s in x["differs"])
            + "".join(f"  missing from draft: {s}\n" for s in x["missing_from_draft"])
            + "".join(f"  only in draft: {s}\n" for s in x["only_in_draft"]))
        return 0
    if a.op == "profile":
        from . import kicad_mcp
        data = kicad_mcp.import_profile(a.import_file) if a.import_file else kicad_mcp.export_profile(model.select(a.selector))
        print(yaml.safe_dump(data, sort_keys=False, width=140, allow_unicode=True))
        return 0
    if a.op == "check":
        data = yaml.safe_load(a.file.read_text())
        probs = R.check_recipe(data) if data.get("schema") == R.RECIPE_SCHEMA else model.check_package(data)
        out(probs, lambda x: "\n".join(x) or "ok")
        return 1 if probs else 0
    return 2
