"""The kicad_mcp_rules profile format (`rules/manufacture/<fab>.yaml`), to and from house rules.

edaloop's `rules` check reads that format (`published_capabilities`, `engineering_defaults`). When a project
sets `rules.house` in edaloop.yaml, `export_profile` makes the same dict from the house-rules selection, so
the check runs on the house's cited numbers instead of the pack's file.

`import_profile` goes the other way, for a profile someone already has: the result is a draft package whose
every value cites the profile file, marked needs_review, since the profile itself cites only web pages.
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

import yaml

from . import model
from .model import Rules

IN = 25.4

# How far above the house's minimum edaloop designs by default. These are edaloop's own figures, not the house's:
# a house minimum is what the fab can just make, and routing at it leaves no room for etch or registration
# tolerance. Override per project with rules.house_margin in edaloop.yaml ({} keys below, mm; 0 routes at the limit).
DEFAULT_MARGIN_MM = {"trace": 0.025, "clearance": 0.025, "drill": 0.05, "ring": 0.025, "edge": 0.1}


def export_profile(rules: Rules, margin: dict | None = None) -> dict:
    """A kicad_mcp_rules manufacture profile from one selection. Keys the house doesn't publish are left out.

    `published_capabilities` holds the house's minimums. `engineering_defaults`, which the AI router designs to,
    and the "preferred" drills hold the minimum plus `margin` (DEFAULT_MARGIN_MM, overridden key by key).
    """
    m = {**DEFAULT_MARGIN_MM, **{k: float(v) for k, v in (margin or {}).items()}}
    unknown = set(m) - set(DEFAULT_MARGIN_MM)
    if unknown:
        raise model.RulesError(f"rules.house_margin: unknown key(s) {sorted(unknown)}; use {sorted(DEFAULT_MARGIN_MM)}")

    def inch(key):
        v = rules.mm(key)
        return round(v / IN, 5) if v is not None else None

    vg = rules.via_geometry()
    cap: dict = {}
    lc = rules.get("board.layer_count")
    if lc is not None and isinstance(lc.value, tuple):
        cap["layers"] = {k: v for k, v in (("standard_min", lc.value[0]), ("standard_max", lc.value[1])) if v is not None}
    if inch("drill.mech.min") is not None:
        d = round(max(vg.get("through", {}).get("drill") or 0, rules.mm("drill.mech.min")) + m["drill"], 4)
        cap["mechanical_drill"] = {"minimum_in": inch("drill.mech.min"), "preferred_design_in": round(d / IN, 5), "preferred_design_mm": d}
    ring = {}
    for c in ("2", "3"):
        if c in rules.package.ipc_classes:
            r = rules if rules.ipc_class == c else rules.package.resolve(
                rules.tier, int(c), rules.process if rules.process != "rigid" else None, rules.context)
            if r.mm("ring.mech.min") is not None:
                ring[f"class_{c}_min_in"] = round(r.mm("ring.mech.min") / IN, 5)
    if ring:
        cap["annular_ring"] = ring
    if inch("drill.to_copper") is not None:
        cap["drill_to_metal"] = {"rigid_min_in": inch("drill.to_copper"), "rigid_min_mm": rules.mm("drill.to_copper")}
    if inch("mask.min_web") is not None:
        cap["green_soldermask_web_min_in"] = inch("mask.min_web")
    hdi = {}
    if rules.mm("drill.laser.min") is not None:
        hdi["microvia_drill_min_mm"] = rules.mm("drill.laser.min")
        hdi["preferred_drill_mm"] = round(rules.mm("drill.laser.min") + m["drill"], 4)
    if rules.mm("ring.laser.min") is not None:
        hdi["microvia_annular_min_mm"] = rules.mm("ring.laser.min")
    widths = [rules.mm(k) for k in ("copper.outer.min_width", "copper.inner.min_width") if rules.mm(k) is not None]
    if widths:
        hdi["min_trace_mm"] = min(widths)
    if hdi:
        cap["hdi"] = hdi
    eng = {}
    w = [rules.mm(k) for k in ("copper.outer.min_width", "copper.inner.min_width") if rules.mm(k) is not None]
    s_ = [rules.mm(k) for k in ("copper.outer.min_space", "copper.inner.min_space") if rules.mm(k) is not None]
    if w:
        eng["min_trace_mm"] = round(max(w) + m["trace"], 4)
    if s_:
        eng["min_clearance_mm"] = round(max(s_) + m["clearance"], 4)
    if "through" in vg:
        drill = round(vg["through"]["drill"] + m["drill"], 4)
        ring_ = round(vg["through"]["ring"] + m["ring"], 4)
        eng["preferred_via"] = {"drill_mm": drill, "pad_mm": round(max(vg["through"]["pad"], drill + 2 * ring_), 4),
                                "annular_ring_mm": ring_}
    if rules.mm("copper.to_edge") is not None:
        eng["preferred_board_edge_copper_clearance_mm"] = round(rules.mm("copper.to_edge") + m["edge"], 4)
    return {
        "schema_version": 1,
        "manufacturer": {"name": rules.package.name, "process_profile": rules.selector,
                         "source_date": next((m.get("date", "") for m in rules.package.sources.values()), "")},
        "published_capabilities": cap,
        "engineering_defaults": eng,
        "policy": {"use_engineering_defaults_for_ai_routing": True, "allow_relaxation_without_human_or_fab_approval": False},
        "sources": [f"{m.get('title', s)} {m.get('document_id', '')} Rev {m.get('revision', '-')}".strip()
                    for s, m in rules.package.sources.items()],
        "house_rules": {"selector": rules.selector, "digest": rules.package.digest()[:12], "margin_mm": m,
                        "note": "published_capabilities are the house's minimums; engineering_defaults add margin_mm (edaloop's)",
                        "citations": {k: rules.cite(k) for k in ("drill.mech.min", "ring.mech.min", "drill.to_copper", "drill.laser.min",
                                                                  "ring.laser.min", "copper.outer.min_width", "copper.to_edge")
                                      if rules.get(k) is not None}},
    }


def import_profile(path: Path, house_id: str | None = None) -> dict:
    """A draft package from a kicad_mcp_rules profile, every value citing the profile file and marked needs_review."""
    path = Path(path).expanduser()
    prof = yaml.safe_load(path.read_text())
    cap, eng = prof.get("published_capabilities") or {}, prof.get("engineering_defaults") or {}
    man = prof.get("manufacturer") or {}
    cite = lambda label: {"source": "profile", "section": label}
    leaf = lambda v, unit, label, note="": {"value": v, "unit": unit, "status": "needs_review", "cite": cite(label),
                                            **({"note": note} if note else {})}
    rules: dict = {}
    if (cap.get("mechanical_drill") or {}).get("minimum_in") is not None:
        rules["drill.mech.min"] = leaf(cap["mechanical_drill"]["minimum_in"], "in", "published_capabilities.mechanical_drill.minimum_in")
    ar = cap.get("annular_ring") or {}
    if ar:
        rules["ring.mech.min"] = {"classes": {c: leaf(ar[f"class_{c}_min_in"], "in", f"published_capabilities.annular_ring.class_{c}_min_in")
                                              for c in ("2", "3") if ar.get(f"class_{c}_min_in") is not None}}
    if (cap.get("drill_to_metal") or {}).get("rigid_min_in") is not None:
        rules["drill.to_copper"] = leaf(cap["drill_to_metal"]["rigid_min_in"], "in", "published_capabilities.drill_to_metal.rigid_min_in")
    if cap.get("green_soldermask_web_min_in") is not None:
        rules["mask.min_web"] = leaf(cap["green_soldermask_web_min_in"], "in", "published_capabilities.green_soldermask_web_min_in")
    for side in ("outer", "inner"):
        for oz, name in (("half", 0.5), ("one", 1)):
            pair = cap.get(f"{side}_{oz}_oz_trace_space_in")
            if pair:
                for i, k in enumerate(("min_width", "min_space")):
                    rules.setdefault(f"copper.{side}.{k}", {"cases": []})["cases"].append(
                        {"when": {"copper_oz": name}, **leaf(pair[i], "in", f"published_capabilities.{side}_{oz}_oz_trace_space_in[{i}]")})
    lay = cap.get("layers") or {}
    if lay:
        rules["board.layer_count"] = {"low": lay.get("standard_min"), "high": lay.get("standard_max"), "status": "needs_review",
                                      "cite": cite("published_capabilities.layers")}
    if eng.get("preferred_board_edge_copper_clearance_mm") is not None:
        rules["copper.to_edge"] = leaf(eng["preferred_board_edge_copper_clearance_mm"], "mm",
                                       "engineering_defaults.preferred_board_edge_copper_clearance_mm",
                                       "an engineering default in the profile, not a published limit")
    return {
        "schema": model.SCHEMA_ID, "id": house_id or path.stem, "name": man.get("name", path.stem),
        "package_version": _dt.date.today().isoformat(), "tier_order": ["standard"], "ipc_classes": [2, 3],
        "sources": {"profile": {"title": f"kicad_mcp_rules profile {path.name}", "kind": "yaml", "date": str(man.get("source_date", "")),
                                "note": "the profile cites: " + ", ".join(map(str, prof.get("sources") or []))}},
        "review": {"note": f"Imported from {path.name}; its numbers are second-hand. Check each against the house's own document."},
        "rules": rules,
    }
