"""Check a `.kicad_pcb` against one house-rules selection. Every violation names the rule and the page it came from.

The checks are edaloop's own reading of the board file; no KiCad is needed. `kicad_drc()` adds KiCad's
DRC run with the house's DRU (from `kicad.emit_dru`) and maps each `house:<key>` violation to its citation.

A rule the house marks anything but confirmed reports as a warning, not an error: the number itself is in doubt.
A rule the house doesn't publish is listed under `not_checked`, never silently passed.
"""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ..pcbfile import Board, _child, _val
from .model import Rules

try:
    from ..scripts.kicad_pcb import footprint_pose
except ImportError:      # pragma: no cover
    from scripts.kicad_pcb import footprint_pose

EPS = 1e-4     # mm: a board file rounds to 1e-6, a converted inch to about this


@dataclass
class Violation:
    key: str
    message: str
    measured: object
    limit: object
    where: str
    citation: str
    status: str
    severity: str
    count: int = 1

    def as_dict(self) -> dict:
        return asdict(self)


def _outer(layer: str) -> bool:
    return layer in ("F.Cu", "B.Cu")


def _holes(board: Board) -> list[dict]:
    """Every drilled hole: vias, and footprint pads with a drill, with position, drill, pad size and whether plated."""
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    out = []
    for t in board.tracks:
        if t.kind == "via":
            out.append({"kind": "via", "via_type": t.via_type, "x": t.start[0], "y": t.start[1], "drill": t.drill,
                        "pad": t.width, "plated": True, "net": t.net, "layers": t.layers, "name": f"via {t.net}"})
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fx, fy, frot = footprint_pose(fp)
        th = math.radians(frot)
        ref = next((x[2] for x in fp if isinstance(x, list) and x[0] == "property" and len(x) > 2 and x[1] == "Reference"), "?")
        for pad in (x for x in fp if isinstance(x, list) and x[0] == "pad"):
            drill = _child(pad, "drill")
            if not drill:
                continue
            nums = [float(v) for v in drill[1:] if isinstance(v, str) and re.match(r"^[\d.]+$", v)]
            if not nums:
                continue
            size = _child(pad, "size")
            at = _child(pad, "at")
            px, py = float(at[1]), float(at[2])
            ptype = str(pad[2]) if len(pad) > 2 else ""
            out.append({"kind": "pad", "via_type": "", "drill": min(nums),
                        "x": fx + px * math.cos(th) + py * math.sin(th), "y": fy - px * math.sin(th) + py * math.cos(th),
                        "pad": min(float(size[1]), float(size[2])) if size else 0.0, "plated": ptype == "thru_hole",
                        "net": _pad_net(pad, numbered), "layers": (), "name": f"{ref}.{pad[1]}"})
    return out


def _pad_net(pad, numbered: dict) -> str:
    n = _child(pad, "net")
    name = str(n[-1]) if n else ""
    return str(numbered.get(name, name))


def _outline(board: Board):
    """The board outline as shapely geometry (a polygon when Edge.Cuts closes, else its lines), or None."""
    try:
        from shapely.geometry import LineString, Polygon, box
        from shapely.ops import polygonize, unary_union
    except ImportError:          # pragma: no cover
        return None
    lines = []
    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] in ("gr_line", "gr_rect", "gr_arc", "gr_poly", "gr_circle")):
            continue
        if _val(node, "layer") != "Edge.Cuts":
            continue
        def pt(n, node=node):
            return tuple(float(v) for v in _child(node, n)[1:3])
        if node[0] == "gr_line":
            lines.append(LineString([pt("start"), pt("end")]))
        elif node[0] == "gr_rect":
            (x0, y0), (x1, y1) = pt("start"), pt("end")
            lines.append(box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)).exterior)
        elif node[0] == "gr_arc":
            lines.append(LineString([pt("start"), pt("mid"), pt("end")]))
        elif node[0] == "gr_circle":
            c, e = pt("center"), pt("end")
            lines.append(Polygon([(c[0] + math.dist(c, e) * math.cos(a / 32 * math.pi), c[1] + math.dist(c, e) * math.sin(a / 32 * math.pi))
                                  for a in range(64)]).exterior)
        elif node[0] == "gr_poly":
            pts = _child(node, "pts")
            xy = [(float(p[1]), float(p[2])) for p in pts[1:] if isinstance(p, list) and p[0] == "xy"]
            if len(xy) > 2:
                lines.append(Polygon(xy).exterior)
    if not lines:
        return None
    merged = unary_union(lines)
    polys = list(polygonize(merged))
    return unary_union(polys).boundary if polys else merged


def validate(board_path: Path, rules: Rules, *, board_thickness_mm: float | None = None, limit_examples: int = 3) -> dict:
    """{selector, violations, not_checked, counts}: the board against the selection, each violation cited."""
    board = Board(Path(board_path))
    vios: dict[tuple, Violation] = {}
    not_checked: list[str] = []
    examples: dict[tuple, list[str]] = {}

    def rule_or_note(key):
        r = rules.get(key)
        if r is None:
            not_checked.append(f"{key}: {rules.package.name} publishes nothing for it in {rules.selector}")
            return None
        if r.status == "not_published" or r.value is None:
            not_checked.append(f"{key}: not published by {rules.package.name}. {r.note}".strip())
            return None
        return r

    def report(key, what, measured, limit, where, group=None):
        r = rules.get(key)
        sev = "error" if r.status == "confirmed" and not r.inherited_from else "warning"
        gk = (key, group or what)
        if gk in vios:
            v = vios[gk]
            v.count += 1
            if (isinstance(limit, (int, float)) and r.sense != "max" and measured < v.measured) or \
               (isinstance(limit, (int, float)) and r.sense == "max" and measured > v.measured):
                v.measured, v.where = measured, where
            if len(examples.setdefault(gk, [])) < limit_examples:
                examples[gk].append(where)
            return
        vios[gk] = Violation(key, what, measured, limit, where, r.citation(), r.status, sev)
        examples[gk] = [where]

    layers = board.copper_layers()
    # --- tracks
    for side, keyw in (("outer", "copper.outer.min_width"), ("inner", "copper.inner.min_width")):
        r = rule_or_note(keyw)
        if not r:
            continue
        for t in board.tracks:
            if t.kind == "via" or (_outer(t.layer) != (side == "outer")) or not t.layer.endswith(".Cu"):
                continue
            if t.width < r.value - EPS:
                report(keyw, f"{side} track narrower than the house minimum", round(t.width, 4), round(r.value, 4),
                       f"{t.net} on {t.layer} at ({t.start[0]:.3f}, {t.start[1]:.3f})")

    # --- holes
    holes = _holes(board)
    gaps = board.dielectric_gaps_mm()
    cu = board.copper_thickness_um()
    thick = board_thickness_mm or board.board_height_mm()
    checks = [
        ("drill.mech.min", lambda h: h["kind"] == "pad" or h["via_type"] == "through", "drill"),
        ("drill.laser.min", lambda h: h["via_type"] == "micro", "drill"),
        ("drill.blind_buried.min", lambda h: h["via_type"] in ("blind", "buried"), "drill"),
    ]
    for key, sel, _ in checks:
        r = rule_or_note(key) if any(sel(h) for h in holes) else None
        if not r:
            continue
        for h in holes:
            if sel(h) and h["drill"] < r.value - EPS:
                report(key, f"{h['kind']} drill under the house minimum", round(h["drill"], 4), round(r.value, 4),
                       f"{h['name']} at ({h['x']:.3f}, {h['y']:.3f})", group=f"{key}:{h['kind']}")
    ring_rules = [
        ("ring.mech.min", lambda h: h["kind"] == "via" and h["via_type"] in ("through", "blind", "buried")),
        ("ring.laser.min", lambda h: h["via_type"] == "micro"),
        ("ring.component.min" if rules.mm("ring.component.min") is not None else "ring.mech.min",
         lambda h: h["kind"] == "pad" and h["plated"]),
    ]
    for key, sel in ring_rules:
        r = rule_or_note(key) if any(sel(h) for h in holes) else None
        if not r:
            continue
        for h in holes:
            if sel(h) and h["pad"] > 0:
                ring = (h["pad"] - h["drill"]) / 2
                if ring < r.value - EPS:
                    report(key, f"{h['kind']} annular ring under the house minimum", round(ring, 4), round(r.value, 4),
                           f"{h['name']} at ({h['x']:.3f}, {h['y']:.3f}): pad {h['pad']:.3f} drill {h['drill']:.3f}",
                           group=f"{key}:{h['kind']}")

    # aspect ratios: a through hole spans the board; a microvia spans the dielectric between its two layers
    r = rules.get("drill.mech.aspect_ratio")
    if r is not None and r.value is not None and r.status != "not_published":
        for h in holes:
            if (h["kind"] == "pad" and h["plated"]) or h["via_type"] == "through":
                ar = thick / h["drill"] if h["drill"] else 0
                if ar > float(r.value) + 1e-6:
                    report("drill.mech.aspect_ratio", "through hole deeper than the house's aspect ratio allows",
                           round(ar, 2), float(r.value), f"{h['name']} drill {h['drill']:.3f} in a {thick:.3f} mm board", group="through")
    r = rules.get("drill.laser.aspect_ratio")
    micro = [h for h in holes if h["via_type"] == "micro"]
    if micro and (r is None or r.value is None or r.status == "not_published"):
        rule_or_note("drill.laser.aspect_ratio")
    elif micro:
        for h in micro:
            pair = tuple(h["layers"][:2])
            depth = gaps.get(pair)
            if depth is None:
                continue
            depth += cu.get(pair[1], 0) / 1000   # PG-001 counts the foil in the depth; the stricter reading for any house
            ar = depth / h["drill"] if h["drill"] else 0
            if ar > float(r.value) + 1e-6:
                report("drill.laser.aspect_ratio", "microvia deeper than the house's aspect ratio allows", round(ar, 3), float(r.value),
                       f"{h['name']} {pair[0]}-{pair[1]} depth {depth:.3f} drill {h['drill']:.3f}")
    if any(h["via_type"] == "micro" for h in holes):
        stacked = rules.get("via.max_stacked_microvias")
        if stacked is None or stacked.value is None:
            rule_or_note("via.max_stacked_microvias")

    # hole to hole (edge to edge), on a grid so a dense board stays quick
    r = rule_or_note("drill.hole_to_hole")
    if r:
        cell = 2.0
        grid: dict[tuple, list] = {}
        for i, h in enumerate(holes):
            grid.setdefault((int(h["x"] // cell), int(h["y"] // cell)), []).append(i)
        for i, h in enumerate(holes):
            gx, gy = int(h["x"] // cell), int(h["y"] // cell)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid.get((gx + dx, gy + dy), []):
                        if j <= i:
                            continue
                        g = holes[j]
                        if h["kind"] == "via" and g["kind"] == "via" and h["layers"] and g["layers"] and \
                                h["via_type"] == "micro" and g["via_type"] == "micro" and set(h["layers"]).isdisjoint(g["layers"]):
                            continue
                        edge = math.hypot(h["x"] - g["x"], h["y"] - g["y"]) - (h["drill"] + g["drill"]) / 2
                        if math.hypot(h["x"] - g["x"], h["y"] - g["y"]) < 1e-3:
                            continue     # one hole drawn twice (a via in a pad): KiCad's own DRC reports it
                        if edge < r.value - EPS:
                            report("drill.hole_to_hole", "holes closer than the house allows", round(edge, 4), round(r.value, 4),
                                   f"{h['name']} and {g['name']} at ({h['x']:.3f}, {h['y']:.3f})")

    # drill edge to copper of another net (tracks and pads), on the copper layers the hole passes
    r = rule_or_note("drill.to_copper")
    if r:
        from shapely.geometry import LineString, Point, box
        from shapely.strtree import STRtree
        items, geoms = [], []
        for t in board.tracks:
            if t.kind == "via":
                continue
            items.append((t.net, t.layer, t.width / 2, f"track {t.net} on {t.layer}"))
            geoms.append(LineString([t.start, t.end]) if t.start != t.end else Point(t.start))
        for pd in board.all_pads():
            for lyr in pd["layers"]:
                items.append((pd["net"], lyr, 0.0, f"pad {pd['name']}"))
                geoms.append(box(pd["x"] - pd["hw"], pd["y"] - pd["hh"], pd["x"] + pd["hw"], pd["y"] + pd["hh"]))
        tree = STRtree(geoms)
        all_layers = set(layers)
        for h in holes:
            if h["kind"] == "pad" and not h["plated"]:
                span = all_layers
            elif h["kind"] == "via" and h["via_type"] != "through" and h["layers"]:
                i0, i1 = (layers.index(x) if x in layers else 0 for x in h["layers"][:2])
                span = set(layers[min(i0, i1): max(i0, i1) + 1])
            else:
                span = all_layers
            c = Point(h["x"], h["y"])
            for idx in tree.query(c.buffer(h["drill"] / 2 + r.value + 1.0)):
                net, lyr, half, what = items[int(idx)]
                if lyr not in span or (h["net"] and net == h["net"]) or (h["kind"] == "pad" and what.startswith(f"pad {h['name']}")):
                    continue
                if h["kind"] == "pad" and not h["net"] and what.startswith("pad " + h["name"].split(".")[0] + "."):
                    continue    # a footprint's own pads: its land pattern, not the board's routing
                d = geoms[int(idx)].distance(c) - h["drill"] / 2 - half
                if d < r.value - EPS and d > -h["drill"]:
                    report("drill.to_copper", "copper of another net closer to a drilled hole than the house allows", round(d, 4),
                           round(r.value, 4), f"{h['name']} and {what} at ({h['x']:.3f}, {h['y']:.3f})")
        # pads are read as their bounding boxes and zones aren't read, so KiCad's DRC (--kicad) can find more
    not_checked.append("copper spacing (copper.*.min_space) and zone-to-hole clearance: measured by KiCad's DRC with the house DRU; run with --kicad")

    # copper to the board edge
    r = rule_or_note("copper.to_edge")
    edge = _outline(board) if r else None
    if r and edge is None:
        not_checked.append("copper.to_edge: the board has no Edge.Cuts outline to measure from")
    elif r:
        from shapely.geometry import LineString, Point
        for t in board.tracks:
            geom = Point(t.start) if t.kind == "via" else LineString([t.start, t.end]) if t.start != t.end else Point(t.start)
            d = geom.distance(edge) - t.width / 2
            if d < r.value - EPS:
                report("copper.to_edge", "copper closer to the board edge than the house allows", round(d, 4), round(r.value, 4),
                       f"{t.kind} {t.net} on {t.layer} at ({t.start[0]:.3f}, {t.start[1]:.3f})")
        for p in board.all_pads():
            d = Point(p["x"], p["y"]).distance(edge) - max(p["hw"], p["hh"])
            if d < r.value - EPS:
                report("copper.to_edge", "pad closer to the board edge than the house allows", round(d, 4), round(r.value, 4),
                       f"{p['name']} at ({p['x']:.3f}, {p['y']:.3f})", group="pad")

    # layer count and thickness
    r = rule_or_note("board.layer_count")
    if r and isinstance(r.value, tuple):
        lo, hi = r.value
        n = len(layers)
        if (lo is not None and n < lo) or (hi is not None and n > hi):
            report("board.layer_count", "layer count outside the house's range for this tier", n, [lo, hi], board.path.name)
    r = rule_or_note("board.thickness")
    if r and isinstance(r.value, tuple):
        lo, hi = r.value
        if (lo is not None and thick < lo - EPS) or (hi is not None and thick > hi + EPS):
            report("board.thickness", "board thickness outside the house's range for this tier", round(thick, 3), [lo, hi], "stackup")

    # net names (the netlist compare) and silkscreen text
    r = rule_or_note("data.max_net_name_length")
    if r:
        declared = {str(x[2]) for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
        for name in sorted((board.net_names() | declared | {t.net for t in board.tracks}) - {""}):
            if name.startswith("unconnected-") or name.startswith("Net-("):
                continue    # KiCad's own names for pads with no net; the netlist export renames them
            if len(name) > int(r.value):
                report("data.max_net_name_length", "net name longer than the house's netlist compare takes", len(name), int(r.value), name)
    for key, idx, what in (("silk.min_text_height", 1, "height"), ("silk.min_line_width", None, "stroke")):
        r = rule_or_note(key)
        if not r:
            continue
        for node in _texts(board.tree):
            if not str(_val(node, "layer", "")).endswith(("SilkS", "Silkscreen")) or _hidden(node):
                continue
            font = _child(_child(node, "effects") or [], "font")
            if not font:
                continue
            size = _child(font, "size")
            v = float(size[idx]) if idx and size else float(_val(font, "thickness", 0) or 0)
            if v and v < r.value - EPS:
                report(key, f"silkscreen text {what} under the house minimum", round(v, 4), round(r.value, 4),
                       f"{_text_of(node)!r} on {_val(node, 'layer')}")

    out = []
    for gk, v in vios.items():
        d = v.as_dict()
        d["examples"] = examples.get(gk, [])
        out.append(d)
    out.sort(key=lambda d: (d["severity"] != "error", d["key"]))
    signoffs = (rules.package.data.get("review") or {}).get("signoffs") or []
    return {"board": str(board_path), "selector": rules.selector, "package_digest": rules.package.digest()[:12],
            "signed_off": [f"{s['by']} {s['date']}" for s in signoffs],
            "draft_package": rules.package.data.get("default_status") == "draft",
            "violations": out, "not_checked": sorted(set(not_checked)),
            "counts": {"error": sum(1 for d in out if d["severity"] == "error"), "warning": sum(1 for d in out if d["severity"] == "warning")}}


def _texts(tree):
    for node in tree if isinstance(tree, list) else []:
        if isinstance(node, list) and node:
            if node[0] in ("gr_text", "fp_text") or (node[0] == "property" and _child(node, "layer")):
                yield node
            if node[0] == "footprint":
                yield from _texts(node)


def _hidden(node) -> bool:
    eff = _child(node, "effects") or []
    return "hide" in node or "hide" in eff or _val(node, "hide") == "yes" or _val(eff, "hide") == "yes"


def _text_of(node) -> str:
    return str(node[2] if node[0] in ("fp_text", "property") and len(node) > 2 else node[1] if len(node) > 1 else "")


def kicad_drc(board_path: Path, rules: Rules, *, board_thickness_mm: float | None = None, kicad_cli: str = "kicad-cli") -> dict:
    """KiCad's DRC with the house's DRU (the board's own rules appended), its house:<key> violations cited.

    Runs on a copy: the board's own `.kicad_dru` is left as it was.
    """
    from . import kicad
    exe = shutil.which(kicad_cli)
    if not exe:
        return {"ran": False, "reason": f"{kicad_cli} is not installed; the native checks above stand alone"}
    board_path = Path(board_path)
    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp) / board_path.name
        shutil.copy2(board_path, dst)
        pro = board_path.with_suffix(".kicad_pro")
        if pro.exists():
            shutil.copy2(pro, dst.with_suffix(".kicad_pro"))
        own = board_path.with_suffix(".kicad_dru")
        extra = own.read_text() if own.exists() else ""
        dst.with_suffix(".kicad_dru").write_text(kicad.emit_dru(rules, board_thickness_mm=board_thickness_mm, extra=extra))
        rep = Path(tmp) / "drc.json"
        proc = subprocess.run([exe, "pcb", "drc", "--format", "json", "--severity-all", "-o", str(rep), str(dst)],
                              capture_output=True, text=True)
        if not rep.exists():
            return {"ran": False, "reason": (proc.stderr or proc.stdout).strip()[-400:]}
        data = json.loads(rep.read_text())
    by_rule: dict[str, dict] = {}
    other = 0
    for v in data.get("violations", []):
        m = re.search(r"house:([\w.]+)(?::\w+)?", v.get("description", ""))
        if not m:
            other += 1
            continue
        key = m.group(1)
        r = rules.get(key)
        e = by_rule.setdefault(m.group(0), {"rule": m.group(0), "key": key, "type": v.get("type"), "count": 0,
                                            "example": v.get("description"), "citation": r.citation() if r else ""})
        e["count"] += 1
    return {"ran": True, "house_violations": sorted(by_rule.values(), key=lambda e: -e["count"]),
            "other_violations": other, "unconnected": len(data.get("unconnected_items", []))}
