"""Recipes: how to build a house-rules package from the house's own document, with none of its numbers in them.

A house's rules document (a PDF guideline, a capability web page) belongs to the house. edaloop doesn't
store it or anything copied from it. What edaloop keeps is a recipe: for every rule, where in the document
the number is printed (page, row label, column, or a sentence pattern), its unit, and a person's judgement
about it (status, note). `build` reads the user's own copy, fills the numbers in, and writes the package to
the user's own house-rules folder (`~/.config/edaloop/house-rules` by default), never into this repository.

A recipe leaf looks like a package leaf with no `value`, `low`, `high` or `raw`, plus an `extract` block:

    ring.mech.min:
      tiers:
        advanced:
          classes:
            "2": {unit: mm, cite: {source: guide, page: 3, label: "Annular ring, plated holes", column: Advanced},
                  extract: {label: "Annular ring, plated", pick: "Class 2"}}

`extract` keys (all optional):
  label     regex for the row label (default: the citation's label); matched at the start of a line
  occurrence which match of the label to take, from 1 (default 1)
  span      how many lines after the label line belong to the row (default 2)
  column    the column name (default: the citation's column); its index comes from the source's `columns`
  columns   the column names on this page, where they differ from the source's
  pick      take the cell in the column that starts with this text (e.g. "Class 3"), and drop the prefix
  regex     regex applied to the chosen cell, or to the row's text when there is no column; groups v, lo, hi
  find      regex over the whole page (or document) text, squashed to one line; groups v, lo, hi
  kind      value (default) | present (true when the row is there) | rows_yes (labels of rows whose cells read Yes,
            between `start` and `end` regexes, over `pages`) | text (the matched text as is)
  unit      the unit to read a bare number in, when the document prints the unit elsewhere (a column header)

A note may say `{raw}`, which becomes the text the number was read from. Recipe notes hold no numbers of
their own: `check_recipe` refuses digits in a note outside `{...}`.
"""
from __future__ import annotations

import copy
import datetime as _dt
import re
from pathlib import Path

import yaml

from . import extract as X
from . import keys as K
from . import model, units

RECIPE_SCHEMA = "edaloop.house-recipe/1"
RECIPE_DIR = Path(__file__).parent / "recipes"
USER_DIR = Path("~/.config/edaloop/house-rules").expanduser()
_VALUE_FIELDS = ("value", "low", "high", "raw")
_NUM = r"[-+]?(?:\d+\.\d*|\.\d+|\d+)"
_UNIT = r"(?P<u>mm|um|µm|μm|microns?|micro ?inch(?:es)?|inch(?:es)?|in\b|\"|mils?|thou|uin|oz\b|ounces?|%)"
_TOK = re.compile(rf"(?P<q>[<>≤≥]=?)?\s*(?P<n>\d+/\d+|{_NUM}|[¼½¾])\s*{_UNIT}?", re.I)


class BuildError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------------- recipes from packages

def strip_package(data: dict) -> dict:
    """A recipe skeleton from a package: every value removed, the citations kept as locators."""
    rec = copy.deepcopy(data)
    rec["schema"] = RECIPE_SCHEMA
    rec.pop("built", None)

    def walk(spec):
        if isinstance(spec, dict):
            for f in _VALUE_FIELDS:
                spec.pop(f, None)
            for v in spec.values():
                walk(v)
        elif isinstance(spec, list):
            for v in spec:
                walk(v)
    walk(rec.get("rules"))
    walk(rec.get("processes"))
    return rec


def recipe_dirs() -> list[Path]:
    """Where recipes are found: the user's own first (`recipes/` under each house-rules folder), then edaloop's.

    A recipe for a document the house marks confidential belongs in the user's folder, not in this repository:
    it holds no numbers, but it does map the document's layout.
    """
    return [*(d / "recipes" for d in model.search_path()), RECIPE_DIR]


def load_recipe(name_or_path) -> dict:
    p = Path(str(name_or_path)).expanduser()
    if not p.is_file():
        p = next((d / f"{name_or_path}.yaml" for d in recipe_dirs() if (d / f"{name_or_path}.yaml").is_file()), p)
    if not p.is_file():
        raise BuildError(f"no recipe {name_or_path!r}; found: {', '.join(list_recipes()) or 'none'}")
    data = yaml.safe_load(p.read_text())
    if data.get("schema") != RECIPE_SCHEMA:
        raise BuildError(f"{p}: schema is {data.get('schema')!r}, expected {RECIPE_SCHEMA}")
    return data


def list_recipes(bundled_only: bool = False) -> list[str]:
    dirs = [RECIPE_DIR] if bundled_only else recipe_dirs()
    return sorted({p.stem for d in dirs if d.is_dir() for p in d.glob("*.yaml")})


def _leaves(spec, path=""):
    """(path, leaf) for every leaf under a rule entry; a leaf is any mapping with `cite`."""
    if isinstance(spec, dict):
        if "cite" in spec:
            yield path, spec
            return
        for k, v in spec.items():
            if k == "when":
                continue
            yield from _leaves(v, f"{path}/{k}")
    elif isinstance(spec, list):
        for i, v in enumerate(spec):
            yield from _leaves(v, f"{path}/{i}")


def check_recipe(rec: dict) -> list[str]:
    """Problems with a recipe: values left in it, numbers in its notes, locators that can't work."""
    problems = []
    for section, rules in [("rules", rec.get("rules") or {})] + [
            (f"processes/{p}/rules", b.get("rules") or {}) for p, b in (rec.get("processes") or {}).items()]:
        for key, spec in rules.items():
            for path, leaf in _leaves(spec):
                where = f"{section}/{key}{path}"
                left = [f for f in _VALUE_FIELDS if f in leaf and not (leaf.get("extract") or {}).get("given")]
                if left:
                    problems.append(f"{where}: holds {', '.join(left)}; a recipe keeps locators only")
                note = _strip_refs(re.sub(r"\{[^}]*\}", "", str(leaf.get("note", ""))))
                if re.search(r"\d", note):
                    problems.append(f"{where}: note has a number: {leaf['note']!r}")
                ex = leaf.get("extract") or {}
                if leaf.get("status") == "not_published" or ex.get("given"):
                    continue
                if ex.get("unplaced"):
                    continue    # listed by `build` as not found; a person adds the locator
                if not (ex.get("find") or ex.get("label") or leaf["cite"].get("label") or ex.get("kind") == "rows_yes"):
                    problems.append(f"{where}: no label, find or rows_yes to locate the value")
    free = [("open_items", x) for x in rec.get("open_items") or []] + [("summary", rec.get("summary", ""))]
    free += [(f"tiers/{t}", (v or {}).get("text", "")) for t, v in (rec.get("tiers") or {}).items()]
    free += [(f"sources/{s}/note", (v or {}).get("note", "")) for s, v in (rec.get("sources") or {}).items()]
    free += [(f"processes/{p}/text", (v or {}).get("text", "")) for p, v in (rec.get("processes") or {}).items()]
    free += [("review/note", (rec.get("review") or {}).get("note", ""))]
    for where, text in free:
        if re.search(r"\d", _strip_refs(str(text))):
            problems.append(f"{where}: has a number: {text!r}")
    return problems


def _strip_refs(text: str) -> str:
    """Text without the figures that aren't the house's: page and section references, standards, classes, revisions."""
    return re.sub(r"\b(pages?|p\.|section|class|rev(ision)?|type|IPC-[A-Z]*-?|IPC-?|PG-|Tg|FR-?)\s*[\dA-Z][\d.\-A-Z]*", "", text, flags=re.I)


# --------------------------------------------------------------------------------------------- parsing

def _qual(q: str | None) -> str:
    return {"≤": "<=", "≥": ">="}.get(q or "", q or "")


def _parse_number(text: str, quantity: str, unit_default: str | None):
    """(value, unit, qualifier) from the first number in `text` that reads as this quantity."""
    t = X.squash(text).strip()
    word_q = ""
    m0 = re.match(r"^(greater than|more than|over|above)\b\s*", t, re.I)
    if m0:
        word_q, t = ">", t[m0.end():]
    m0 = re.match(r"^(less than|under|below)\b\s*", t, re.I)
    if m0:
        word_q, t = "<", t[m0.end():]
    if re.search(rf"{_NUM}\s*\+\s*$", t):
        word_q, t = ">", t.rstrip(" +")
    res = _parse_number_core(t, quantity, unit_default)
    if res is not None and word_q and not res[2]:
        res = (res[0], res[1], word_q)
    return res


def _parse_number_core(t: str, quantity: str, unit_default: str | None):
    if quantity == "ratio":
        m = re.search(rf"([<>≤≥]=?)?\s*({_NUM})\s*:\s*({_NUM})", t)
        if m:
            return float(m.group(2)) / float(m.group(3)), None, _qual(m.group(1))
        m = re.search(rf"([<>≤≥]=?)?\s*({_NUM})", t)
        if m:
            return float(m.group(2)), None, _qual(m.group(1))
        return None
    if quantity == "bool":
        low = t.lower()
        if re.match(r"^(yes|supported|available)\b", low):
            return True, None, ""
        if re.match(r"^(no|not supported|none)\b", low):
            return False, None, ""
        return None
    if quantity == "count":
        m = re.search(r"([<>≤≥]=?)?\s*(\d+)", t)
        return (int(m.group(2)), None, _qual(m.group(1))) if m else None
    m = _TOK.search(t)
    if not m:
        return None
    n = m.group("n").replace(" ", "")
    num = {"¼": 0.25, "½": 0.5, "¾": 0.75}.get(n) or (float(n.split("/")[0]) / float(n.split("/")[1]) if "/" in n else float(n))
    u = (m.group("u") or "").lower()
    canon = {'"': "in", "inch": "in", "inches": "in", "mils": "mil", "micron": "um", "microns": "um", "µm": "um", "μm": "um",
             "ounce": "oz", "ounces": "oz", "microinch": "uin", "micro inch": "uin", "microinches": "uin", "micro inches": "uin"}
    u = canon.get(u, u)
    if quantity == "percent":
        return num, None, _qual(m.group("q"))
    if quantity == "copper_oz":
        return num, "oz", _qual(m.group("q"))
    if u in ("", "%"):
        if not unit_default:
            return None
        u = unit_default
    if quantity == "length" and u not in units.LENGTH_UNITS and u != "uin":
        return None
    return num, u, _qual(m.group("q"))


# --------------------------------------------------------------------------------------------- locating

def _label_re(label: str) -> re.Pattern:
    return re.compile(r"^\s*" + label, re.I)


def _flex(label: str) -> str:
    """A literal label as a regex that tolerates the document's own spacing and quote marks."""
    out = []
    for ch in label:
        if ch.isspace():
            out.append(r"\s*")
        elif ch in "\"”“'’":
            out.append(r"[\"”“'’]?")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _page_text(doc: dict, page) -> str:
    if page in (None, ""):
        return "\n".join(doc[k] for k in sorted(doc, key=lambda x: (x is None, x or 0)))
    try:
        return doc[int(page)]
    except (KeyError, ValueError, TypeError):
        raise BuildError(f"the document has no page {page}") from None


def _locate(leaf: dict, key: K.Key, docs: dict, src_meta: dict, columns_default: list | None):
    """The text a value is read from, and (for range) the low/high texts. None when not found."""
    cite = leaf["cite"]
    ex = leaf.get("extract") or {}
    doc = docs.get(cite["source"])
    if doc is None:
        raise BuildError(f"no document given for source {cite['source']!r}")
    kind = ex.get("kind", "value")

    if kind == "rows_yes":
        pages = ex.get("pages") or [cite.get("page")]
        text = "\n".join(_page_text(doc, p) for p in pages)
        m0 = re.search(ex["start"], text, re.I)
        if not m0:
            return None
        m1 = re.search(ex["end"], text[m0.end():], re.I)
        body = text[m0.end(): m0.end() + m1.start()] if m1 else text[m0.end():]
        furniture = re.compile(ex.get("skip", r"^(page \d|qs-|pg-|dfm|standard\b)|avenue|phone|fax|santa clara|confidential"), re.I)
        names, last_matched = [], False
        for line in body.splitlines():
            cs = X.cells(line)
            if not cs or furniture.search(cs[0]):
                last_matched = False if cs else last_matched
                continue
            vals = cs[1:]
            if vals and len(set(v.lower() for v in vals)) == 1 and re.match(r"^(yes|per ipc)", vals[0], re.I):
                names.append(cs[0])
                last_matched = True
            elif len(cs) == 1 and last_matched and names:
                names[-1] = f"{names[-1]} {cs[0]}"
            else:
                last_matched = False
        return {"list": names, "raw": "; ".join(names)} if names else None

    text = _page_text(doc, cite.get("page"))
    if ex.get("find"):
        m = re.search(ex["find"], X.squash(text), re.I)
        if not m:
            return None
        if "value_if_match" in ex:
            return {"const": ex["value_if_match"], "raw": m.group(0)[:160]}
        g = m.groupdict()
        return {"v": g.get("v"), "lo": g.get("lo"), "hi": g.get("hi"), "raw": m.group(0)[:160]}

    label = ex.get("label") or _flex(cite.get("label", ""))
    lines = text.splitlines()
    hits = [i for i, ln in enumerate(lines) if _label_re(label).search(ln)]
    occ = int(ex.get("occurrence", 1))
    if len(hits) < occ:
        return None
    i = hits[occ - 1]
    if kind == "present":
        return {"present": True, "raw": lines[i].strip()[:160]}
    span = int(ex.get("span", 2))
    window = lines[i: i + 1 + span]
    if ex.get("regex_row"):
        return _apply_regex(ex, " ".join(window))
    if any(k in ex for k in ("nth", "nth_lo", "nth_hi")):
        after = X.squash(" ".join([_label_re(label).sub("", window[0], count=1), *window[1:]]))
        toks = [m.group(0).strip() for m in _TOK.finditer(after)]
        pick = lambda k: toks[k] if k is not None and k < len(toks) else None
        if "nth" in ex and isinstance(ex["nth"], list):
            # a ring printed as a hole and a pad: (pad - hole) / 2
            a, b = pick(ex["nth"][0]), pick(ex["nth"][1])
            return None if a is None or b is None else {"pair": (a, b), "raw": X.squash(" ".join(window)).strip()[:160]}
        if "nth" in ex:
            v = pick(ex["nth"])
            return None if v is None else {"v": v, "raw": X.squash(" ".join(window)).strip()[:160]}
        lo, hi = pick(ex.get("nth_lo")), pick(ex.get("nth_hi"))
        if lo is None and hi is None:
            return None
        return {"lo": lo, "hi": hi, "raw": X.squash(" ".join(window)).strip()[:160]}
    colname = ex.get("column", cite.get("column"))
    cols = ex.get("columns") or columns_default
    if colname and cols:
        if colname not in cols:
            raise BuildError(f"column {colname!r} is not one of {cols}")
        idx, n = cols.index(colname), len(cols)
        pick = ex.get("pick")
        for ln in window:
            cs = X.cells(ln)
            if ln is not window[0] and cs and _label_re(label).search(ln) is None and len(cs) < n:
                continue
            if len(cs) < n:
                continue
            row = cs[-n:]
            cell = row[idx]
            if pick:
                if not cell.lower().startswith(pick.lower()):
                    continue
                cell = cell[len(pick):].strip()
            return _apply_regex(ex, cell)
        return None
    # no column: the row's own text after the label, then the following lines
    first = _label_re(label).sub("", window[0], count=1)
    body = "\n".join([first, *window[1:]])
    return _apply_regex(ex, body.strip(), whole=True)


def _apply_regex(ex: dict, text: str, whole: bool = False):
    rx = ex.get("regex")
    if rx:
        m = re.search(rx, X.squash(text), re.I)
        if not m:
            return None
        g = m.groupdict()
        return {"v": g.get("v"), "lo": g.get("lo"), "hi": g.get("hi"), "raw": m.group(0)[:160]}
    if whole:
        first = next((c for c in (X.cells(ln) for ln in text.splitlines()) if c), None)
        if not first:
            return None
        return {"v": first[0], "raw": first[0][:160]}
    return {"v": text, "raw": text[:160]}


# --------------------------------------------------------------------------------------------- building

def _build_leaf(leaf: dict, key: K.Key, docs, src_meta, columns_default, where: str, report: dict) -> dict | None:
    out = {k: v for k, v in leaf.items() if k != "extract"}
    if leaf.get("status") == "not_published":
        return out
    ex = leaf.get("extract") or {}
    if ex.get("given"):
        out["note"] = (str(out.get("note", "")) + " (follows from the service itself, not read from the page)").strip()
        return out
    if ex.get("unplaced"):
        report["missing"].append(f"{where} (the recipe has no locator for it)")
        return None
    got = _locate(leaf, key, docs, src_meta, columns_default)
    if got is None:
        report["missing"].append(where)
        return None
    raw = got.get("raw", "")
    unit_default = ex.get("unit") or leaf.get("unit")
    kind = ex.get("kind", "value")
    if "const" in got:
        out["value"] = got["const"]
    elif "pair" in got:
        a = _parse_number(got["pair"][0], key.quantity, unit_default)
        b = _parse_number(got["pair"][1], key.quantity, unit_default)
        if a is None or b is None:
            report["unparsed"].append(f"{where}: {raw!r}")
            return None
        ua, ub = a[1] or unit_default, b[1] or unit_default
        out["value"] = round((units.to_mm(b[0], ub) - units.to_mm(a[0], ua)) / 2 / units.to_mm(1, unit_default or "mm"), 6)
    elif kind == "present":
        out["value"] = True
    elif kind == "rows_yes":
        out["value"] = got["list"]
    elif key.quantity in ("text",) or kind == "text":
        out["value"] = X.squash(got.get("v") or raw).strip()
    elif key.quantity == "list":
        v = X.squash(got.get("v") or raw).strip()
        out["value"] = [s.strip() for s in re.split(r",|;|\band\b", v) if s.strip()]
    elif key.sense == "range" or got.get("lo") is not None or got.get("hi") is not None:
        lo_t, hi_t = got.get("lo"), got.get("hi")
        if lo_t is None and hi_t is None and got.get("v"):
            hi_t = got["v"]
        lo = _parse_number(lo_t, key.quantity, unit_default) if lo_t else None
        hi = _parse_number(hi_t, key.quantity, unit_default) if hi_t else None
        if lo is None and hi is None:
            report["unparsed"].append(f"{where}: {raw!r}")
            return None
        if lo is not None:
            out["low"] = lo[0]
        elif ex.get("low_from_recipe") is not None:
            out["low"] = ex["low_from_recipe"]
        if hi is not None and hi[2] in (">", ">="):
            out["high"] = None          # "greater than N", "N+": no stated maximum
            out["qualifier"] = ">"
        elif hi is not None:
            out["high"] = hi[0]
            if hi[2]:
                out["qualifier"] = hi[2]
        else:
            out["high"] = None
        u = (lo or hi)[1]
        if u and key.quantity in ("length", "copper_oz"):
            out["unit"] = u
    else:
        parsed = _parse_number(got.get("v") or "", key.quantity, unit_default)
        if parsed is None:
            report["unparsed"].append(f"{where}: {raw!r}")
            return None
        out["value"], u, q = parsed
        if ex.get("exclusive") and key.quantity == "count":
            out["value"] = out["value"] - 1 if key.sense == "max" else out["value"] + 1
        if u and key.quantity in ("length", "copper_oz"):
            out["unit"] = u
        if q and "qualifier" not in leaf:
            out["qualifier"] = q
    out["raw"] = raw
    cite = dict(out["cite"])
    cite["raw"] = raw
    out["cite"] = cite
    if "note" in out:
        out["note"] = str(out["note"]).replace("{raw}", raw).replace("{row}", raw)
    return out


def _build_spec(spec, key, docs, src_meta, columns_default, where, report):
    if isinstance(spec, dict) and "cite" in spec:
        return _build_leaf(spec, key, docs, src_meta, columns_default, where, report)
    if isinstance(spec, dict):
        if "tiers" in spec or "classes" in spec:
            field = "tiers" if "tiers" in spec else "classes"
            built = {}
            for k, sub in spec[field].items():
                b = _build_spec(sub, key, docs, src_meta, columns_default, f"{where}/{field}/{k}", report)
                if b is not None:
                    built[k] = b
            return {field: built} if built else None
        if "cases" in spec:
            cases = []
            for i, case in enumerate(spec["cases"]):
                body = {k: v for k, v in case.items() if k != "when"}
                b = _build_spec(body, key, docs, src_meta, columns_default, f"{where}/cases/{i}", report)
                if b is not None:
                    cases.append({"when": case.get("when") or {}, **b})
            return {"cases": cases} if cases else None
    raise BuildError(f"{where}: can't read this recipe entry")


def build(recipe: dict, documents: dict[str, Path], *, today: str | None = None) -> tuple[dict, dict]:
    """(package, report) from a recipe and the user's copies of its sources, keyed by source id.

    A source whose copy differs from the one the recipe was written against (by SHA-256, where the recipe
    records one) still builds, but every value it gives is downgraded to needs_review and the report says so.
    """
    docs, report = {}, {"missing": [], "unparsed": [], "sources": {}, "warnings": []}
    for sid, meta in (recipe.get("sources") or {}).items():
        path = documents.get(sid)
        if path is None:
            report["warnings"].append(f"source {sid!r} ({meta.get('title')}) not given; its rules are left out")
            continue
        path = Path(path).expanduser()
        if not path.is_file():
            raise BuildError(f"{sid}: no file at {path}")
        digest = X.sha256(path)
        expected = meta.get("sha256")
        report["sources"][sid] = {"path": str(path), "sha256": digest, "expected": expected,
                                  "matches": (digest == expected) if expected else None}
        if expected and digest != expected:
            report["warnings"].append(f"{sid}: this copy is not the one the recipe was written against "
                                      f"(sha256 {digest[:12]} vs {expected[:12]}); every value from it is marked needs_review")
        docs[sid] = X.read_pages(path)

    pkg = {k: copy.deepcopy(v) for k, v in recipe.items() if k not in ("rules", "processes", "schema", "extract_defaults")}
    pkg["schema"] = model.SCHEMA_ID
    defaults = recipe.get("extract_defaults") or {}

    def build_rules(rules: dict, section: str, cols_override=None) -> dict:
        out = {}
        for key_name, spec in rules.items():
            key = K.KEYS.get(key_name) or K.Key(key_name, "text", "value", "house-specific")
            srcs = {leaf["cite"]["source"] for _, leaf in _leaves(spec)}
            if not srcs <= set(docs):
                continue
            src_id = next(iter(srcs))
            cols = cols_override or (defaults.get(src_id) or {}).get("columns")
            b = _build_spec(spec, key, docs, recipe.get("sources", {}).get(src_id, {}), cols, f"{section}/{key_name}", report)
            if b is not None:
                out[key_name] = b
        return out

    pkg["rules"] = build_rules(recipe.get("rules") or {}, "rules")
    if recipe.get("processes"):
        pkg["processes"] = {}
        for proc, body in recipe["processes"].items():
            pkg["processes"][proc] = {k: v for k, v in body.items() if k not in ("rules", "columns")}
            pkg["processes"][proc]["rules"] = build_rules(body.get("rules") or {}, f"processes/{proc}/rules", body.get("columns"))

    # Nothing a machine read is confirmed until a person has checked it against the document (`rules signoff`).
    # A recipe's own doubts (ambiguous, conflict, not_published, ...) are kept; everything else is a draft.
    pkg["default_status"] = "draft"
    bad = {sid for sid, s in report["sources"].items() if s["matches"] is False}
    for _, spec in _all_specs(pkg):
        for _, leaf in _leaves(spec):
            if leaf.get("status", "confirmed") in ("confirmed", "draft"):
                leaf["status"] = "needs_review" if leaf["cite"]["source"] in bad else "draft"
    pkg["built"] = {"recipe": recipe["id"], "date": today or _dt.date.today().isoformat(),
                    "sources": {sid: {"sha256": s["sha256"], "matches_recipe": s["matches"]} for sid, s in report["sources"].items()}}
    return pkg, report


def _all_specs(pkg: dict):
    """(path, spec) for every rule, rigid and per process."""
    for k, v in (pkg.get("rules") or {}).items():
        yield f"rules/{k}", v
    for proc, body in (pkg.get("processes") or {}).items():
        for k, v in (body.get("rules") or {}).items():
            yield f"processes/{proc}/rules/{k}", v


def _source_shas(pkg: dict) -> dict:
    return {sid: s.get("sha256") for sid, s in ((pkg.get("built") or {}).get("sources") or {}).items()}


def signoff(pkg: dict, by: str, *, keys: list[str] | None = None, today: str | None = None) -> list[str]:
    """Mark draft values confirmed, on a person's word that they checked them against the document.

    `keys` limits it to those rule keys (every tier, class and process); none means every draft value. Values in
    any other status (ambiguous, conflict, needs_review, ...) are left alone: those need the house, or an edit,
    first. Returns the paths confirmed, and records who, when, which keys and which copies of the sources.
    """
    if not by.strip():
        raise BuildError("a sign-off needs a name: who checked these values against the document?")
    want = set(keys or [])
    unknown = want - {path.rsplit("/", 1)[1] for path, _ in _all_specs(pkg)}
    if unknown:
        raise BuildError(f"no such rule(s) in {pkg.get('id')}: {', '.join(sorted(unknown))}")
    done = []
    for path, spec in _all_specs(pkg):
        if want and path.rsplit("/", 1)[1] not in want:
            continue
        for sub, leaf in _leaves(spec):
            if leaf.get("status", pkg.get("default_status", "confirmed")) == "draft":
                leaf["status"] = "confirmed"
                done.append(f"{path}{sub}")
    rec = {"by": by.strip(), "date": today or _dt.date.today().isoformat(), "keys": sorted(want) or "all draft values",
           "confirmed": len(done), "sources": _source_shas(pkg)}
    pkg.setdefault("review", {}).setdefault("signoffs", []).append(rec)
    return done


def _comparable(spec):
    """A spec with statuses normalised, to tell whether a rebuild changed what a person signed off."""
    spec = copy.deepcopy(spec)
    for _, leaf in _leaves(spec):
        if leaf.get("status") in ("confirmed", "draft"):
            leaf.pop("status")
    return spec


def carry_signoff(new: dict, old: dict) -> dict:
    """Keep an earlier sign-off across a rebuild, rule by rule, where it still holds.

    It holds for a rule only if the old package was built from byte-identical copies of the same sources and the
    rule came out exactly the same. Anything else is a draft again, and the report says which.
    """
    signed = [s for s in ((old.get("review") or {}).get("signoffs") or [])]
    out = {"carried": [], "dropped": [], "reason": ""}
    if not signed:
        return out
    if _source_shas(old) != _source_shas(new):
        out["reason"] = "the source documents changed since the sign-off; every value is a draft again"
        out["dropped"] = sorted({p for p, sp in _all_specs(old) for _, lf in _leaves(sp) if lf.get("status") == "confirmed"})
        return out
    old_specs = dict(_all_specs(old))
    targets = {path: spec for path, spec in _all_specs(new)}
    for path, spec in targets.items():
        prev = old_specs.get(path)
        if prev is None or not any(lf.get("status") == "confirmed" for _, lf in _leaves(prev)):
            continue
        if _comparable(prev) == _comparable(spec):
            for (_, lf), (_, plf) in zip(_leaves(spec), _leaves(prev), strict=True):
                if plf.get("status") == "confirmed" and lf.get("status") == "draft":
                    lf["status"] = "confirmed"
            out["carried"].append(path)
        else:
            out["dropped"].append(path)
    if out["carried"]:
        new.setdefault("review", {})["signoffs"] = signed
    return out


def write_package(pkg: dict, out_dir: Path | None = None) -> Path:
    d = Path(out_dir).expanduser() if out_dir else USER_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{pkg['id']}.yaml"
    head = (f"# Built by `edaloop rules build {pkg['id']}` from the user's own copy of the house's document(s).\n"
            "# It holds numbers copied from that document: keep it out of version control and don't redistribute it.\n")
    p.write_text(head + yaml.safe_dump(pkg, sort_keys=False, allow_unicode=True, width=140))
    return p


def compare_records(built: dict, reference: dict, *, stand_in_tier: bool = False) -> list[dict]:
    """Where two packages disagree on a resolved value, for every tier and class, as records.

    Each record has `tier`, `ipc_class`, `process`, `key`, `built`, `reference` and `kind`: `differs`,
    `absent_in_built`, `absent_in_reference`, or `tier_missing` (a reference tier the built package lacks; `key`
    is None). With `stand_in_tier`, a missing tier is compared using the built package's first tier instead, and
    each record says so in `built_tier`: an ingested draft usually has one unnamed tier."""
    a, b = model.Package(built), model.Package(reference)
    out: list[dict] = []
    for t in b.tier_order:
        bt = t
        if t not in a.tier_order:
            if not stand_in_tier or not a.tier_order:
                out.append({"tier": t, "ipc_class": None, "process": None, "key": None, "built": None,
                            "reference": None, "kind": "tier_missing", "built_tier": None})
                continue
            bt = a.tier_order[0]
        for c in [c for c in b.ipc_classes if c in a.ipc_classes]:
            for proc in [None, *sorted(set(reference.get("processes") or {}) & set(built.get("processes") or {}))]:
                ra = a.resolve(bt, c, proc)
                rb = b.resolve(t, c, proc)
                for key in sorted(set(ra.rules) | set(rb.rules)):
                    x, y = ra.rules.get(key), rb.rules.get(key)
                    vx, vy = (x.value if x else None), (y.value if y else None)
                    # same number to the precision it was printed in (0.063 in is 1.6002 mm, printed beside it as 1.6 mm)
                    if isinstance(vx, (int, float)) and isinstance(vy, (int, float)) and _close(float(vx), float(vy)):
                        continue
                    if isinstance(vx, tuple) and isinstance(vy, tuple) and all(
                            (p is None and q is None) or (p is not None and q is not None and _close(p, q)) for p, q in zip(vx, vy)):
                        continue
                    if x is not None and y is not None and vx == vy:
                        continue
                    kind = "absent_in_built" if x is None else "absent_in_reference" if y is None else "differs"
                    out.append({"tier": t, "ipc_class": c, "process": proc, "key": key, "built": vx, "reference": vy,
                                "kind": kind, "built_tier": bt})
    return out


def describe(rec: dict) -> str:
    """One compare record as a sentence."""
    if rec["kind"] == "tier_missing":
        return f"{rec['tier']}: tier missing from built"
    where = f"{rec['tier']}/class{rec['ipc_class']}{'@' + rec['process'] if rec['process'] else ''}"
    if rec.get("built_tier") and rec["built_tier"] != rec["tier"]:
        where += f" (built tier {rec['built_tier']})"
    vx = "absent" if rec["kind"] == "absent_in_built" else rec["built"]
    vy = "absent" if rec["kind"] == "absent_in_reference" else rec["reference"]
    return f"{where} {rec['key']}: built {vx!r}, reference {vy!r}"


def drift(new: dict, previous: dict) -> dict:
    """What a rebuild changed against the package it replaces: rules `lost` (keys the previous build had and
    this one doesn't) and values `changed`, as sentences. For web sources this is the only sign the page moved."""
    def keys(pkg):
        return {path for path, _ in _all_specs(pkg)}
    lost = sorted(keys(previous) - keys(new))
    changed = sorted({describe(r).replace("built", "now").replace("reference", "was")
                      for r in compare_records(new, previous) if r["kind"] == "differs"})
    return {"lost": lost, "changed": changed}


def compare(built: dict, reference: dict) -> list[str]:
    """`compare_records` as sentences, for people."""
    return sorted({describe(r) for r in compare_records(built, reference)})


# --------------------------------------------------------------------------------------------- deriving a recipe

def _close(a, b):
    return a is not None and b is not None and abs(a - b) <= 1e-6 + 1e-3 * abs(b)


def _tok_value(tok: str, key: K.Key, unit: str | None):
    """A number token read as this key's quantity and converted to the leaf's own unit, for comparing."""
    got = _parse_number(tok, key.quantity, unit)
    if got is None:
        return None
    v, u, _ = got
    if key.quantity == "length" and u and unit and u != unit:
        try:
            v = units.to_mm(v, u) / units.to_mm(1, unit)
        except units.UnitError:
            return None
    return v


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", t.lower()) if w not in {"the", "and", "for", "min", "max", "with", "minimum", "maximum"}}


def _anchor_by_words(lines: list[str], label: str, key: K.Key, unit: str | None, want: float) -> str | None:
    """The first cell of the row that prints `want` and shares the most words with `label`, or None."""
    lw = _words(re.sub(r"#\d+", "", label))
    if not lw:
        return None
    best, best_score = None, 0
    for i, ln in enumerate(lines):
        if not any(_close(_tok_value(m.group(0), key, unit), want) for m in _TOK.finditer(X.squash(ln))):
            continue
        for j in range(max(0, i - 3), i + 1):
            cs = X.cells(lines[j])
            if not cs:
                continue
            score = len(lw & _words(" ".join(cs[:2]))) - 0.1 * (i - j)
            if score > best_score:
                best, best_score = cs[0], score
    return best[:60] if best and best_score >= 1 else None


def derive_recipe(reference: dict, documents: dict[str, Path], span: int = 10) -> tuple[dict, dict]:
    """A recipe from a curated package and the documents it was read from.

    For every numeric leaf with a label, find the label in the document and the number after it that
    equals the curated value, and record where it is (which occurrence of the label, which number after
    it). The recipe holds those positions and no values. Notes with figures in them are replaced by the
    row the value is read from (`{row}`), because a recipe may not carry the house's numbers.
    The report lists every leaf it could not place: those keep their citation and are left out of builds.
    """
    docs = {sid: X.read_pages(Path(p).expanduser()) for sid, p in documents.items()}
    rec = strip_package(reference)
    report = {"placed": 0, "unplaced": [], "notes_replaced": 0}

    def place(ref_leaf: dict, rec_leaf: dict, key: K.Key, where: str):
        cite = ref_leaf["cite"]
        note = str(ref_leaf.get("note", ""))
        if re.search(r"\d", re.sub(r"\b(pages?|p\.|section|class|rev|type|IPC-?[A-Z]*-?|Tg)\s*[\dA-Z][\d.\-A-Z]*", "", note, flags=re.I)):
            rec_leaf["note"] = "as printed: {row}"
            report["notes_replaced"] += 1
        if ref_leaf.get("status") == "not_published":
            return True
        doc = docs.get(cite["source"])
        label = cite.get("label")
        if doc is None or not label:
            report["unplaced"].append(f"{where}: no label or no document")
            rec_leaf["extract"] = {"unplaced": True}
            return False
        text = _page_text(doc, cite.get("page"))
        lines = text.splitlines()
        unit = ref_leaf.get("unit")
        want = ref_leaf.get("value")
        if key.quantity == "ratio" and isinstance(want, str):
            try:
                want = units.parse_ratio(want)
            except units.UnitError:
                pass
        lre = _label_re(_flex(label))
        hits = [i for i, ln in enumerate(lines) if lre.search(ln)]
        if not hits:
            lre = re.compile(_flex(label), re.I)
            hits = [i for i, ln in enumerate(lines) if lre.search(ln)]
        if not hits and isinstance(want, (int, float)) and not isinstance(want, bool):
            anchor = _anchor_by_words(lines, label, key, unit, float(want))
            if anchor:
                lre = _label_re(_flex(anchor))
                hits = [i for i, ln in enumerate(lines) if lre.search(ln)]
        if not hits:
            report["unplaced"].append(f"{where}: label {label!r} not on the page")
            rec_leaf["extract"] = {"unplaced": True}
            return False
        ex = {}
        if not lre.search(lines[hits[0]]) or _flex(label) not in lre.pattern:
            ex["label"] = lre.pattern
        if not lre.pattern.startswith(r"^\s*"):
            ex["label"] = r"^.*?" + lre.pattern
        if ref_leaf.get("value") is False:
            # "not offered": the row has to say so, so read its words rather than its presence
            rec_leaf["extract"] = {**ex, "occurrence": 1}
            return True
        if "value" in ref_leaf and isinstance(ref_leaf["value"], bool):
            ex["kind"] = "present"
            rec_leaf["extract"] = {**ex, "occurrence": 1} if len(hits) > 1 else ex
            return True
        if key.quantity in ("text", "list") or (isinstance(want, (str, list)) and key.quantity not in ("ratio", "percent")):
            rec_leaf["extract"] = {**ex, "kind": "text", "occurrence": 1}
            rec_leaf.setdefault("status", "needs_review")
            return True
        want_lo, want_hi = ref_leaf.get("low"), ref_leaf.get("high")
        for occ, i in enumerate(hits, 1):
            for sp in range(0, span + 1):
                window = lines[i: i + 1 + sp]
                lab = re.compile(ex.get("label", r"^\s*" + _flex(label)), re.I)
                after = X.squash(" ".join([lab.sub("", window[0], count=1), *window[1:]]))
                toks = [m.group(0).strip() for m in _TOK.finditer(after)]
                vals = [_tok_value(t, key, unit) for t in toks]
                if want is not None:
                    for n, v in enumerate(vals):
                        if _close(v, float(want)):
                            rec_leaf["extract"] = {**ex, "occurrence": occ, "span": sp, "nth": n}
                            return True
                    if key.name.startswith("ring.") and unit:
                        mm = [None if v is None else units.to_mm(v, unit) for v in vals]
                        for a in range(len(mm)):
                            for b in range(a + 1, len(mm)):
                                if mm[a] is not None and mm[b] is not None and _close((mm[b] - mm[a]) / 2, units.to_mm(float(want), unit)):
                                    rec_leaf["extract"] = {**ex, "occurrence": occ, "span": sp, "nth": [a, b]}
                                    note = str(rec_leaf.get("note", ""))
                                    rec_leaf["note"] = ("half the difference of a printed hole and pad; " + note).strip("; ")
                                    return True
                elif want_lo is not None or want_hi is not None:
                    lo_n = next((n for n, v in enumerate(vals) if want_lo is not None and _close(v, float(want_lo))), None)
                    hi_n = next((n for n, v in enumerate(vals) if want_hi is not None and _close(v, float(want_hi))
                                 and (n != lo_n or _close(float(want_hi), float(want_lo or -1)))), None)
                    if (want_lo is None or lo_n is not None) and (want_hi is None or hi_n is not None):
                        e = {**ex, "occurrence": occ, "span": sp}
                        if lo_n is not None:
                            e["nth_lo"] = lo_n
                        if hi_n is not None:
                            e["nth_hi"] = hi_n
                        if want_hi is None:
                            e["low_only"] = True
                        rec_leaf["extract"] = e
                        return True
        report["unplaced"].append(f"{where}: {label!r} found, but not the value")
        rec_leaf["extract"] = {"unplaced": True}
        return False

    def walk(ref_spec, rec_spec, key, where):
        if isinstance(ref_spec, dict) and "cite" in ref_spec:
            if place(ref_spec, rec_spec, key, where):
                report["placed"] += 1
            return
        if isinstance(ref_spec, dict):
            for f in ("tiers", "classes"):
                if f in ref_spec:
                    for k in ref_spec[f]:
                        walk(ref_spec[f][k], rec_spec[f][k], key, f"{where}/{f}/{k}")
            if "cases" in ref_spec:
                for i, (a, b) in enumerate(zip(ref_spec["cases"], rec_spec["cases"])):
                    walk(a, b, key, f"{where}/cases/{i}")

    sections = [("rules", reference.get("rules") or {}, rec.get("rules") or {})]
    for proc, body in (reference.get("processes") or {}).items():
        sections.append((f"processes/{proc}/rules", body.get("rules") or {}, rec["processes"][proc].get("rules") or {}))
    for sec, ref_rules, rec_rules in sections:
        for key_name, spec in ref_rules.items():
            key = K.KEYS.get(key_name) or K.Key(key_name, "text", "value", "house-specific")
            walk(spec, rec_rules[key_name], key, f"{sec}/{key_name}")
    # values that couldn't be placed are dropped from the recipe rather than shipped without a locator
    return rec, report
