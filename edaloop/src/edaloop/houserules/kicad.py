"""KiCad design rules from one house-rules selection: a `.kicad_dru` and the `.kicad_pro` design_settings.rules.

Every DRU rule is named `house:<key>` (or `house:<key>:<what>` when one key makes several) and carries the
citation of the number it enforces as a comment above it, so a DRC violation leads back to the page.
A key the house doesn't publish is written as a comment that says so; KiCad's own default then stays in force.
Values marked anything other than confirmed say their status in the comment.

    from edaloop.houserules import select, kicad
    rules = select("summit/advanced/class2")
    Path("board.kicad_dru").write_text(kicad.emit_dru(rules, board_thickness_mm=1.6))
    kicad.apply_to_project(Path("board.kicad_pro"), rules)
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .model import Rules

THROUGH_VIA = "A.Type == 'Via' && A.Via_Type == 'Through'"
MICRO_VIA = "A.Type == 'Via' && A.Via_Type == 'Micro'"
BLIND_BURIED_VIA = "A.Type == 'Via' && (A.Via_Type == 'Blind' || A.Via_Type == 'Buried')"
PAD_HOLE = "A.Type == 'Pad' && A.Pad_Type == 'Through-hole'"
PREFIX = "house:"


@dataclass
class DruRule:
    name: str
    constraints: list[str]
    keys: list[str]
    condition: str = ""
    layer: str = ""
    comments: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [f"# {c}" for c in self.comments]
        lines.append(f'(rule "{self.name}"')
        if self.layer:
            lines.append(f"  (layer {self.layer})")
        if self.condition:
            lines.append(f'  (condition "{self.condition}")')
        lines += [f"  {c}" for c in self.constraints]
        lines.append(")")
        return "\n".join(lines)


def _mm(x: float) -> str:
    return f"{x:.4f}mm"


def _say(rules: Rules, key: str) -> list[str]:
    r = rules.get(key)
    if r is None:
        return []
    out = [f"{key}: {r.raw or r.value} -> {r.citation()}"]
    if r.note:
        out.append(f"  note: {' '.join(str(r.note).split())}")
    return out


def dru_rules(rules: Rules, *, board_thickness_mm: float | None = None) -> tuple[list[DruRule], list[str]]:
    """(rules, notes): the DRU rules this selection makes, and what it couldn't enforce, as comments."""
    out: list[DruRule] = []
    unenforced: list[str] = []

    def length(key, constraint, *, condition="", layer="", suffix=""):
        v = rules.mm(key)
        r = rules.get(key)
        if r is not None and r.status == "not_published":
            unenforced.append(f"{key}: not published by {rules.package.name}; KiCad's own setting stays in force. {r.note}".strip())
            return
        if v is None:
            return
        out.append(DruRule(f"{PREFIX}{key}{suffix}", [f"(constraint {constraint} (min {_mm(v)}))"], [key], condition, layer, _say(rules, key)))

    length("copper.outer.min_width", "track_width", layer="outer")
    length("copper.inner.min_width", "track_width", layer="inner")
    length("copper.outer.min_space", "clearance", layer="outer")
    length("copper.inner.min_space", "clearance", layer="inner")
    length("copper.to_edge", "edge_clearance")
    length("drill.to_copper", "hole_clearance")
    length("drill.hole_to_hole", "hole_to_hole")

    # through vias: the drill floor, raised by the aspect ratio when the board's thickness is known
    d = rules.mm("drill.mech.min")
    if d is not None:
        comments = _say(rules, "drill.mech.min")
        keys = ["drill.mech.min"]
        ar = rules.number("drill.mech.aspect_ratio") or rules.number("drill.blind_buried.aspect_ratio")
        if ar and board_thickness_mm:
            by_ar = board_thickness_mm / float(ar)
            if by_ar > d:
                d = by_ar
                comments.append(f"raised to board thickness {board_thickness_mm:g} mm / aspect ratio {float(ar):g}:1")
                keys.append("drill.mech.aspect_ratio")
                comments += _say(rules, "drill.mech.aspect_ratio")
        out.append(DruRule(f"{PREFIX}drill.mech.min:via", [f"(constraint hole_size (min {_mm(d)}))"], keys, THROUGH_VIA, comments=comments))
        out.append(DruRule(f"{PREFIX}drill.mech.min:pad", [f"(constraint hole_size (min {_mm(rules.mm('drill.mech.min'))}))"],
                           ["drill.mech.min"], PAD_HOLE, comments=_say(rules, "drill.mech.min")))
    length("ring.mech.min", "annular_width", condition=THROUGH_VIA, suffix=":via")
    ring_pad = "ring.component.min" if rules.mm("ring.component.min") is not None else "ring.mech.min"
    length(ring_pad, "annular_width", condition=PAD_HOLE, suffix=":pad")

    # microvias and blind/buried vias
    length("drill.laser.min", "hole_size", condition=MICRO_VIA)
    length("ring.laser.min", "annular_width", condition=MICRO_VIA)
    length("drill.blind_buried.min", "hole_size", condition=BLIND_BURIED_VIA)
    if rules.mm("drill.blind_buried.min") is not None and rules.mm("ring.mech.min") is not None:
        length("ring.mech.min", "annular_width", condition=BLIND_BURIED_VIA, suffix=":blind_buried")

    length("silk.to_pad", "silk_clearance", condition="B.Type == 'Pad'")
    length("silk.min_text_height", "text_height", layer='"?.Silkscreen"')
    length("silk.min_line_width", "text_thickness", layer='"?.Silkscreen"')

    for key in ("drill.laser.aspect_ratio", "via.max_stacked_microvias", "mask.min_web", "mask.min_clearance", "data.max_net_name_length"):
        r = rules.get(key)
        if r is None:
            continue
        if r.status == "not_published":
            unenforced.append(f"{key}: not published by {rules.package.name}. {r.note}".strip())
        else:
            unenforced.append(f"{key}: {r.raw or r.value}, checked by `edaloop rules validate`, not by KiCad DRC ({r.citation()})")
    for r in rules.rules.values():
        if r.status == "not_published" and not any(r.key in u for u in unenforced):
            unenforced.append(f"{r.key}: not published by {rules.package.name}. {r.note}".strip())
    return out, unenforced


def _top_forms(text: str) -> list[tuple[int, int]]:
    """Start and end offsets of each top-level s-expression, skipping strings and # comments."""
    spans, depth, start, i, n = [], 0, 0, 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif ch == "#" and depth == 0:
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                spans.append((start, i + 1))
        i += 1
    return spans


def board_own_rules(dru_text: str) -> str:
    """The rules in a `.kicad_dru` that aren't the house's: every top-level `(rule ...)` not named `house:...`,
    wherever it sits in the file. Read from the rules themselves rather than a marker comment, so a DRU edited
    by hand after `rules dru --write`, or written before the marker existed, keeps the board's own rules."""
    keep = []
    for a, b in _top_forms(dru_text):
        form = dru_text[a:b]
        m = re.match(r'\(\s*rule\s+"?([^"\s)]*)', form)
        if m and not m.group(1).startswith("house:"):
            keep.append(form)
    return "\n\n".join(keep)


def emit_dru(rules: Rules, *, board_thickness_mm: float | None = None, extra: str = "") -> str:
    """A complete `.kicad_dru`. `extra` (a board's own rules, without the version line) is appended after the house's."""
    body, unenforced = dru_rules(rules, board_thickness_mm=board_thickness_mm)
    head = [
        "(version 1)",
        f"# House rules {rules.selector} from `edaloop rules dru`. Every rule is named house:<key> and cites its source.",
        f"# Package {rules.package.id} digest {rules.package.digest()[:12]}.",
    ]
    head += [f"# {s}: {m.get('title', '')} {m.get('document_id', '')} Rev {m.get('revision', '-')}, sha256 {str(m.get('sha256', ''))[:12]}"
             for s, m in rules.package.sources.items()]
    text = "\n".join(head) + "\n\n" + "\n\n".join(r.text() for r in body) + "\n"
    if unenforced:
        text += "\n# Not enforced by these rules:\n" + "".join(f"#   {' '.join(u.split())}\n" for u in unenforced)
    if extra.strip():
        lines = [ln for ln in extra.strip().splitlines() if not ln.strip().startswith("(version")]
        text += "\n# Board rules\n" + "\n".join(lines) + "\n"
    return text


def project_rules(rules: Rules) -> dict:
    """`board.design_settings.rules` for a `.kicad_pro`: the global floors, the smallest of each per-layer value.

    Keys the house doesn't publish are left out, so KiCad's (or the project's) own value stays.
    """
    def lo(*keys):
        vals = [rules.mm(k) for k in keys if rules.mm(k) is not None]
        return round(min(vals), 4) if vals else None

    vg = rules.via_geometry()
    out = {
        "min_clearance": lo("copper.outer.min_space", "copper.inner.min_space"),
        "min_track_width": lo("copper.outer.min_width", "copper.inner.min_width"),
        "min_via_annular_width": lo("ring.mech.min", "ring.laser.min"),
        "min_via_diameter": (vg.get("through") or {}).get("pad"),
        "min_through_hole_diameter": lo("drill.mech.min"),
        "min_hole_clearance": lo("drill.to_copper"),
        "min_hole_to_hole": lo("drill.hole_to_hole"),
        "min_copper_edge_clearance": lo("copper.to_edge"),
        "min_microvia_diameter": (vg.get("micro") or {}).get("pad"),
        "min_microvia_drill": lo("drill.laser.min"),
        "solder_mask_min_width": lo("mask.min_web"),
        "min_text_height": lo("silk.min_text_height"),
        "min_text_thickness": lo("silk.min_line_width"),
        "min_silk_clearance": lo("silk.to_pad"),
    }
    micro = rules.get("via.micro")
    if micro is not None and isinstance(micro.value, bool):
        out["allow_microvias"] = micro.value
    bb = rules.get("via.blind")
    if bb is not None and isinstance(bb.value, bool):
        out["allow_blind_buried_vias"] = bb.value
    return {k: v for k, v in out.items() if v is not None}


def apply_to_project(pro_path: Path, rules: Rules) -> dict:
    """Merge `project_rules` into a `.kicad_pro`, leaving everything else as it was. Returns what was set."""
    pro_path = Path(pro_path)
    data = json.loads(pro_path.read_text()) if pro_path.exists() else {}
    ds = data.setdefault("board", {}).setdefault("design_settings", {})
    pr = project_rules(rules)
    ds.setdefault("rules", {}).update(pr)
    data.setdefault("meta", {}).setdefault("filename", pro_path.name)
    data.setdefault("edaloop", {})["house_rules"] = {"selector": rules.selector, "digest": rules.package.digest()[:12]}
    pro_path.write_text(json.dumps(data, indent=2) + "\n")
    return pr
