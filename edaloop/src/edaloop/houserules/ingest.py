"""A first draft of a house-rules package from a house's own document: for a person to review, never to use as is.

    edaloop rules ingest DOC.pdf --id myfab --name "My Fab" [--tiers Standard,Advanced] [--llm]

It reads the document a page at a time, finds the capability tables by their tier header rows (or the tiers
you name), matches each row's label against the vocabulary in `keys.KEYS`, and reads one value per tier
column. Every value cites its page, row label and column. Nothing is guessed:

  - a value printed as an open bound ("<.004", "Greater than 6") is kept with its qualifier and marked needs_review;
  - a bare number is read in the document's usual unit only when the key is a length, and marked needs_review;
  - one key printed twice with different values is marked conflict, with the other figures in its note;
  - a row whose label matches no key is listed under `unmapped`, for a person or for `--llm`.

`--llm` asks Claude to map the unmapped rows to keys (the Anthropic SDK and a sign-in are needed). Its
mappings are marked needs_review and say they came from the model. The draft goes to the user's own
folder, like a built package: it holds the house's numbers.

`diff(draft, reference)` lists what a draft got right, got wrong, and missed against a reviewed package.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from collections import Counter
from pathlib import Path

from . import extract as X
from . import keys as K
from . import model
from . import recipe as R

TIER_WORDS = {"standard", "advanced", "emerging", "premium", "custom", "normal", "medium", "high", "basic", "extended",
              "prototype", "production", "hdi", "regular", "special", "limit", "extreme", "preferred"}
LLM_MODEL = "claude-opus-5-5"


def _norm(label: str) -> str:
    return re.sub(r"\s+", " ", X.squash(label)).strip().lower()


def match_key(label: str) -> str | None:
    """The key whose label patterns match this row label best (the longest pattern that matches), or None."""
    lab = _norm(label)
    best, best_len = None, 0
    for k in K.KEYS.values():
        for pat in k.labels:
            if re.fullmatch(pat, lab, re.I) or re.match(pat + r"\b", lab, re.I):
                if len(pat) > best_len:
                    best, best_len = k.name, len(pat)
    return best


def _header(cells: list[str], tiers: list[str] | None) -> list[str] | None:
    if len(cells) < 2:
        return None
    if tiers:
        names = [c for c in cells if c.lower() in {t.lower() for t in tiers}]
        return names if len(names) >= 2 else None
    if all(c.lower() in TIER_WORDS for c in cells[-len(cells):]) and len(cells) <= 5:
        return cells
    if len(cells) >= 3 and all(c.lower() in TIER_WORDS for c in cells[1:]):
        return cells[1:]
    return None


def _doc_unit(pages: dict) -> str | None:
    """The length unit the document prints most: a bare number in it is probably in this unit."""
    c = Counter()
    for t in pages.values():
        for m in R._TOK.finditer(X.squash(t)):
            u = (m.group("u") or "").lower()
            u = {'"': "in", "inch": "in", "inches": "in", "mils": "mil", "µm": "um", "μm": "um"}.get(u, u)
            if u in ("in", "mm", "mil", "um"):
                c[u] += 1
    return c.most_common(1)[0][0] if c else None


def _value(key: K.Key, cell: str, unit_default: str | None) -> dict | None:
    """A leaf's value fields from one cell, with status and qualifier, or None if it holds no value for the key."""
    t = X.squash(cell).strip()
    if not t or t in ("-", "—", "n/a", "N/A"):
        return None
    if key.quantity in ("text", "list"):
        return {"value": t if key.quantity == "text" else [s.strip() for s in re.split(r",|;", t) if s.strip()]}
    if key.quantity == "bool":
        got = R._parse_number(t, "bool", None)
        return {"value": got[0]} if got else None
    out = {}
    if key.sense == "range":
        m = re.match(r"^\s*(.+?)\s*(?:to|-|–)\s*(.+)$", t)
        parts = [m.group(1), m.group(2)] if m else [None, t]
        lo = R._parse_number(parts[0], key.quantity, unit_default) if parts[0] else None
        hi = R._parse_number(parts[1], key.quantity, unit_default) if parts[1] else None
        if lo is None and hi is None:
            return None
        if hi and hi[2] in (">", ">="):
            out.update(low=lo[0] if lo else hi[0], high=None, qualifier=">")
        else:
            out.update(low=lo[0] if lo else None, high=hi[0] if hi else None)
        u = (lo or hi)[1]
    else:
        got = R._parse_number(t, key.quantity, unit_default)
        if got is None:
            return None
        out["value"], u, q = got
        if q:
            out["qualifier"] = q
            out["status"] = "needs_review"
            out["note"] = f"printed as an open bound: {t}"
        if key.quantity == "ratio" and ":" not in t:
            out["status"] = "needs_review"
            out["note"] = f"printed without a ratio sign: {t}"
    if key.quantity in ("length", "copper_oz"):
        if u is None and key.quantity == "length":
            return None
        bare = not re.search(R._UNIT, t, re.I)
        out["unit"] = u
        if bare and key.quantity == "length":
            out["status"] = "needs_review"
            out["note"] = (out.get("note", "") + f" printed with no unit; read in the document's usual unit ({u})").strip()
    return out


def parse_sections(specs: list[str] | None) -> list[tuple[str | None, set | None]]:
    """`["3-7", "flex=8-11"]` -> [(None, {3..7}), ("flex", {8..11})]. No specs: the whole document, rigid."""
    out = []
    for spec in specs or []:
        proc, _, rng = spec.rpartition("=")
        pages = set()
        for part in rng.split(","):
            a, _, b = part.partition("-")
            pages |= set(range(int(a), int(b or a) + 1))
        out.append((proc or None, pages))
    return out or [(None, None)]


def ingest(path: Path, house_id: str, name: str, *, tiers: list[str] | None = None, source_id: str = "doc",
           title: str = "", sections: list[tuple[str | None, set | None]] | None = None,
           llm: bool = False, client=None) -> tuple[dict, dict]:
    """(draft package, report) from one document. `sections` gives page ranges, each for the rigid rules or a process."""
    path = Path(path).expanduser()
    all_pages = X.read_pages(path)
    unit_default = _doc_unit(all_pages)
    pkg, report = None, {"unit_default": unit_default, "sections": []}
    for proc, page_set in sections or [(None, None)]:
        pages = {p: t for p, t in all_pages.items() if page_set is None or p in page_set}
        part, rep = _ingest_pages(pages, unit_default, tiers, source_id, llm, client)
        report["sections"].append({"process": proc or "rigid", **rep})
        if pkg is None:
            pkg = _package(path, all_pages, house_id, name, title, source_id, tiers or rep["tiers"])
        if proc:
            pkg.setdefault("processes", {})[proc] = {"text": f"pages {min(page_set)}-{max(page_set)}", "rules": part}
        else:
            pkg["rules"].update(part)
    for k in ("unmapped", "conflicts"):
        report[k] = [x for s in report["sections"] for x in s[k]]
    report["keys"] = len(pkg["rules"]) + sum(len(p["rules"]) for p in (pkg.get("processes") or {}).values())
    return pkg, report


def _package(path, pages, house_id, name, title, source_id, tiers) -> dict:
    kind = {"pdf": "pdf", "html": "html", "htm": "html", "xlsx": "xlsx", "csv": "csv", "yaml": "yaml", "yml": "yaml"}.get(
        path.suffix.lstrip(".").lower(), "other")
    src = {"title": title or path.stem, "kind": kind, "sha256": X.sha256(path)}
    n = len([p for p in pages if p is not None])
    if n:
        src["pages"] = n
    return {"schema": model.SCHEMA_ID, "id": house_id, "name": name, "package_version": _dt.date.today().isoformat(),
            "tier_order": [t.lower() for t in tiers] or ["standard"], "ipc_classes": [2, 3], "sources": {source_id: src},
            "default_status": "draft",
            "review": {"note": f"Draft by `edaloop rules ingest` on {_dt.date.today().isoformat()}. Nothing in it has been reviewed."},
            "rules": {}}


def _ingest_pages(pages, unit_default, tiers, source_id, llm, client):
    found: dict[str, list[dict]] = {}       # key -> [{tier, cls, fields, cite}]
    unmapped, header_seen = [], []
    columns: list[str] | None = None
    for page, text in sorted(pages.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        for lineno, line in enumerate(text.splitlines(), 1):
            cells = X.cells(line)
            if not cells:
                continue
            h = _header(cells, tiers)
            if h:
                columns = h
                header_seen.append({"page": page, "columns": h})
                continue
            label, vals = cells[0], cells[1:]
            if not vals:
                continue
            key_name = match_key(label)
            if key_name is None:
                if any(re.search(r"\d", v) for v in vals):
                    unmapped.append({"page": page, "line": lineno, "label": label, "cells": vals, "columns": columns})
                continue
            _take(found, key_name, label, vals, columns, page, source_id, unit_default, line=lineno)
    report = {"headers": header_seen, "unmapped": unmapped, "llm": None}
    if llm and unmapped:
        mapped = llm_map(unmapped, client=client)
        report["llm"] = {"model": LLM_MODEL, "mapped": len(mapped)}
        for row, key_name in mapped:
            _take(found, key_name, row["label"], row["cells"], row["columns"], row["page"], source_id, unit_default, by_llm=True,
                  line=row.get("line"))
        report["unmapped"] = [r for r in unmapped if r not in [m[0] for m in mapped]]
    tier_order = [t.lower() for t in (tiers or (header_seen[0]["columns"] if header_seen else []))] or ["standard"]
    rules = _assemble(found, tier_order)
    report["tiers"] = tier_order
    report["conflicts"] = [k for k, spec in rules.items() for _, leaf in R._leaves(spec) if leaf.get("status") == "conflict"]
    return rules, report


def _take(found, key_name, label, vals, columns, page, source_id, unit_default, by_llm=False, line=None):
    key = K.KEYS[key_name]
    cite = {"source": source_id, "label": label}
    if page is not None:
        cite["page"] = page
    elif line is not None:
        cite["section"] = f"line {line} of the extracted text"
    entries = []
    if columns and len(vals) >= len(columns):
        for col, cell in zip(columns, vals[-len(columns):]):
            cls_cells = re.findall(r"Class\s*([23])\s*([^C]+)", cell)
            if cls_cells:
                for cls, sub in cls_cells:
                    entries.append((col.lower(), cls, sub, {**cite, "column": col}))
            else:
                entries.append((col.lower(), None, cell, {**cite, "column": col}))
    else:
        entries.append((None, None, " ".join(vals), cite))
    for tier, cls, cell, c in entries:
        fields = _value(key, cell, unit_default)
        if fields is None:
            continue
        leaf = {**fields, "cite": {**c, "raw": X.squash(cell).strip()[:160]}}
        leaf.setdefault("status", "draft")
        if by_llm:
            leaf["status"] = "needs_review"
            leaf["note"] = (leaf.get("note", "") + f" row mapped to this key by {LLM_MODEL}; check it").strip()
        found.setdefault(key_name, []).append({"tier": tier, "cls": cls, "leaf": leaf})


def _same(a: dict, b: dict) -> bool:
    return all(a.get(f) == b.get(f) for f in ("value", "low", "high", "unit"))


def _assemble(found: dict, tier_order: list[str]) -> dict:
    rules = {}
    for key_name, items in found.items():
        by_slot: dict[tuple, list[dict]] = {}
        for it in items:
            by_slot.setdefault((it["tier"], it["cls"]), []).append(it["leaf"])
        slots = {}
        for slot, leaves in by_slot.items():
            first = dict(leaves[0])
            others = [lf for lf in leaves[1:] if not _same(lf, first)]
            if others:
                key = K.KEYS[key_name]
                pick = R._close  # noqa: F841 (kept for symmetry with recipe)
                cand = [first, *others]
                if key.sense in ("min", "max") and all(isinstance(c.get("value"), (int, float)) for c in cand):
                    mm = [(model.units.normalise(key.quantity, c["value"], c.get("unit")), c) for c in cand]
                    first = dict((max if key.sense == "min" else min)(mm, key=lambda p: p[0])[1])
                first["status"] = "conflict"
                first["note"] = (first.get("note", "") + " the document prints this more than once: "
                                 + "; ".join(f"p.{c['cite'].get('page')} {c['cite'].get('raw')!r}" for c in cand)
                                 + ". The stricter is kept.").strip()
            slots[slot] = first
        tiers_present = {t for t, _ in slots}
        if tiers_present == {None}:
            classes = {c: lf for (t, c), lf in slots.items() if c}
            rules[key_name] = {"classes": classes} if classes else slots[(None, None)]
            continue
        tiers = {}
        for (t, c), lf in slots.items():
            if t is None:
                continue
            if c:
                tiers.setdefault(t, {"classes": {}})["classes"][c] = lf
            else:
                tiers[t] = lf
        rules[key_name] = {"tiers": {t: tiers[t] for t in tier_order if t in tiers} | {t: v for t, v in tiers.items() if t not in tier_order}}
    return rules


def llm_map(rows: list[dict], *, client=None) -> list[tuple[dict, str]]:
    """Ask Claude which vocabulary key each unmapped row holds. Returns (row, key) for the rows it could place."""
    if client is None:
        try:
            import anthropic
        except ImportError as e:
            raise RuntimeError("--llm needs the Anthropic SDK: `uv sync --extra llm` (or pip install anthropic), then set ANTHROPIC_API_KEY") from e
        client = anthropic.Anthropic()
    vocab = [{"key": k.name, "means": k.text, "quantity": k.quantity} for k in K.KEYS.values()]
    numbered = [{"i": i, "label": r["label"], "cells": r["cells"][:4]} for i, r in enumerate(rows)]
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"i": {"type": "integer"}, "key": {"type": ["string", "null"]}},
        "required": ["i", "key"], "additionalProperties": False}}}, "required": ["rows"], "additionalProperties": False}
    msg = client.messages.create(
        model=LLM_MODEL, max_tokens=8000,
        system="You map rows of a PCB fabricator's capability table to a fixed vocabulary of rule keys. "
               "Give a key only when the row plainly states that rule; otherwise null. Never invent keys.",
        messages=[{"role": "user", "content": "Vocabulary:\n" + json.dumps(vocab) + "\n\nRows:\n" + json.dumps(numbered)}],
        output_config={"format": {"type": "json_schema", "schema": schema}},
    )
    text = next(b.text for b in msg.content if getattr(b, "type", "") == "text")
    out = []
    for item in json.loads(text)["rows"]:
        k, i = item.get("key"), item.get("i")
        if k in K.KEYS and isinstance(i, int) and 0 <= i < len(rows):
            out.append((rows[i], k))
    return out


def diff(draft: dict, reference: dict) -> dict:
    """How a draft compares with a reviewed package, resolved tier by tier and class by class. A draft read from one
    table usually has a single tier: it stands in for each reference tier, and each difference says which."""
    recs = R.compare_records(draft, reference, stand_in_tier=True)
    differ = [r for r in recs if r["kind"] == "differs"]
    missing = sorted(set(reference.get("rules", {})) - set(draft.get("rules", {})))
    extra = sorted(set(draft.get("rules", {})) - set(reference.get("rules", {})))
    both = sorted(set(draft.get("rules", {})) & set(reference.get("rules", {})))
    wrong_keys = {r["key"] for r in differ}
    return {"keys_in_both": len(both), "keys_agreeing": len([k for k in both if k not in wrong_keys]),
            "differs": sorted({R.describe(r).replace("built", "draft") for r in differ}),
            "records": differ, "missing_from_draft": missing, "only_in_draft": extra,
            "tiers_missing": [r["tier"] for r in recs if r["kind"] == "tier_missing"]}
