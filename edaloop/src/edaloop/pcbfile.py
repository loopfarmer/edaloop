"""Read-only facts out of a .kicad_pcb, with no dependency on pcbnew."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path

try:
    from .scripts.kicad_pcb import footprint_pose
except ImportError:      # export_eagle.py imports this file as a top-level module, under KiCad's Python
    from scripts.kicad_pcb import footprint_pose


def parse_sexpr(text: str):
    """Parse KiCad's s-expression format into nested lists of strings."""
    stack, current, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "(":
            stack.append(current)
            current = []
            i += 1
        elif c == ")":
            parent = stack.pop()
            parent.append(current)
            current = parent
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while text[j] != '"':
                if text[j] == "\\":
                    j += 1
                buf.append(text[j])
                j += 1
            current.append("".join(buf))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"':
                j += 1
            current.append(text[i:j])
            i = j
    return current[0]


def compare_copper(baseline: dict, now: dict) -> dict:
    """What happened to baseline copper. Lost copper is a real move; added copper is measured."""
    lost, added_mm = {}, 0.0
    for net, items in baseline.items():
        current = [tuple(x) for x in now.get(net, [])]
        old = {tuple(x) for x in items}
        gone = old - set(current)
        if gone:
            lost[net] = len(gone)
        for x in current:
            if x not in old and x[0] != "via":
                added_mm += math.dist(x[2:4], x[4:6])
    new_vias = sum(tuple(x) not in {tuple(y) for y in baseline[n]} and x[0] == "via"
                   for n in baseline for x in now.get(n, []))
    return {"lost": lost, "added_mm": round(added_mm, 4), "new_vias": new_vias}


def _child(node, name):
    return next((x for x in node if isinstance(x, list) and x and x[0] == name), None)


def _children(node, name):
    return [x for x in node if isinstance(x, list) and x and x[0] == name]


def _val(node, name, default=None):
    c = _child(node, name)
    return c[1] if c and len(c) > 1 else default


def _arc_length_mm(start: tuple, mid: tuple, end: tuple) -> float:
    """Return exact circular arc length passing through start -> mid -> end."""
    x1, y1 = float(start[0]), float(start[1])
    x2, y2 = float(mid[0]), float(mid[1])
    x3, y3 = float(end[0]), float(end[1])
    det = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(det) < 1e-12:
        return math.dist((x1, y1), (x2, y2)) + math.dist((x2, y2), (x3, y3))
    s1 = x1 * x1 + y1 * y1
    s2 = x2 * x2 + y2 * y2
    s3 = x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / det
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / det
    r = math.hypot(x1 - cx, y1 - cy)
    tau = 2.0 * math.pi
    a1 = math.atan2(y1 - cy, x1 - cx)
    am = math.atan2(y2 - cy, x2 - cx)
    a3 = math.atan2(y3 - cy, x3 - cx)
    ccw_mid = (am - a1) % tau
    ccw_end = (a3 - a1) % tau
    sweep = ccw_end if ccw_mid < ccw_end else (tau - ccw_end)
    return r * sweep


def sample_arc_points(start: tuple, mid: tuple, end: tuple, max_chord_mm: float = 0.25) -> list[tuple[float, float]]:
    """Sample circular arc passing through start -> mid -> end into polyline points."""
    x1, y1 = float(start[0]), float(start[1])
    x2, y2 = float(mid[0]), float(mid[1])
    x3, y3 = float(end[0]), float(end[1])
    det = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(det) < 1e-12:
        return [(x1, y1), (x2, y2), (x3, y3)]
    s1 = x1 * x1 + y1 * y1
    s2 = x2 * x2 + y2 * y2
    s3 = x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / det
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / det
    r = math.hypot(x1 - cx, y1 - cy)
    tau = 2.0 * math.pi
    a1 = math.atan2(y1 - cy, x1 - cx)
    am = math.atan2(y2 - cy, x2 - cx)
    a3 = math.atan2(y3 - cy, x3 - cx)
    ccw_mid = (am - a1) % tau
    ccw_end = (a3 - a1) % tau
    sweep = ccw_end if ccw_mid < ccw_end else -(tau - ccw_end)
    arc_len = r * abs(sweep)
    steps = max(2, min(64, math.ceil(arc_len / max(float(max_chord_mm), 0.05))))
    return [(cx + r * math.cos(a1 + sweep * i / steps), cy + r * math.sin(a1 + sweep * i / steps)) for i in range(steps + 1)]


@dataclass(frozen=True)
class Track:
    kind: str                # segment | arc | via
    net: str
    layer: str
    start: tuple
    end: tuple
    width: float
    drill: float
    locked: bool
    via_type: str = "through"    # through | blind | micro
    layers: tuple = ()
    mid: tuple | None = None

    def length_mm(self) -> float:
        """Exact routed copper length (0.0 for via, R*theta for arc, Euclidean for segment)."""
        if self.kind == "via":
            return 0.0
        if self.kind == "arc" and self.mid is not None:
            return _arc_length_mm(self.start, self.mid, self.end)
        return math.dist(self.start, self.end)

    def to_chords(self, max_chord_mm: float = 0.25) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        """Expand a segment or circular arc into straight chords (empty list for vias)."""
        if self.kind == "via":
            return []
        if self.kind == "arc" and self.mid is not None:
            pts = sample_arc_points(self.start, self.mid, self.end, max_chord_mm=max_chord_mm)
            return list(zip(pts, pts[1:]))
        return [(self.start, self.end)]


class Board:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.tree = parse_sexpr(self.path.read_text())
        numbered = {x[1]: x[2] for x in self.tree if isinstance(x, list) and x[0] == "net" and len(x) > 2}
        self.tracks: list[Track] = []
        for node in self.tree:
            if not isinstance(node, list) or node[0] not in ("segment", "arc", "via"):
                continue
            net = _val(node, "net", "")
            net = numbered.get(net, net)
            if node[0] == "via":
                at = tuple(float(v) for v in _child(node, "at")[1:3])
                layers = _child(node, "layers")
                vtype = "through"
                if len(node) > 1 and isinstance(node[1], str) and node[1] in ("micro", "blind", "through"):
                    vtype = node[1]
                elif _val(node, "type") in ("micro", "blind", "through"):
                    vtype = str(_val(node, "type"))
                layer_pair = tuple(str(x) for x in layers[1:]) if layers else ()
                self.tracks.append(Track("via", net, layers[1] if layers else "", at, at,
                                         float(_val(node, "size", 0)), float(_val(node, "drill", 0)),
                                         _val(node, "locked") == "yes", vtype, layer_pair))
            else:
                _mid_node = _child(node, "mid") if node[0] == "arc" else None
                mid = tuple(float(v) for v in _mid_node[1:3]) if _mid_node else None
                self.tracks.append(Track(node[0], net, _val(node, "layer", ""),
                                         tuple(float(v) for v in _child(node, "start")[1:3]),
                                         tuple(float(v) for v in _child(node, "end")[1:3]),
                                         float(_val(node, "width", 0)), 0.0,
                                         _val(node, "locked") == "yes", mid=mid))

    def net_names(self) -> set[str]:
        names = set()
        for node in self.tree:
            if isinstance(node, list) and node[0] == "footprint":
                for pad in (x for x in node if isinstance(x, list) and x[0] == "pad"):
                    net = _child(pad, "net")
                    if net:
                        names.add(net[-1])
        return names - {""}

    def all_pads(self) -> list[dict]:
        """Every copper pad: name, net, centre, half sizes in board axes, footprint centre, and layers.

        Rotation is applied conservatively to the pad's box: a pad turned 90 degrees swaps its
        sides, and at other angles the box is the one round the turned pad, or a circle's own.
        The larger side both ways, as this once took, is short of a turned pad's corners: lna915's
        SAW filter at 69.9 degrees read 0.03 mm narrower than it is.
        """
        numbered = {x[1]: x[2] for x in self.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
        out = []
        for fp in self.tree:
            if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
                continue
            fx, fy, frot = footprint_pose(fp)
            props = [x for x in fp if isinstance(x, list) and x[0] == "property" and len(x) > 2 and x[1] == "Reference"]
            ref = props[0][2] if props else (_val(fp, "fp_text") or "?")
            th = math.radians(frot)
            for pad in (x for x in fp if isinstance(x, list) and x[0] == "pad"):
                layers = _child(pad, "layers")
                copper = [str(lyr) for lyr in (layers[1:] if layers else []) if str(lyr).endswith(".Cu")]
                if not copper:
                    continue
                n = _child(pad, "net")
                name = n[-1] if n else ""
                name = numbered.get(name, name)
                pat = _child(pad, "at")
                px, py = float(pat[1]), float(pat[2])
                prot = float(pat[3]) if len(pat) > 3 else frot   # a pad's angle in the file already includes the footprint's
                size = _child(pad, "size")
                w, h = float(size[1]), float(size[2])
                quarter = abs(prot) % 180
                if abs(quarter - 90) < 1:
                    w, h = h, w
                elif quarter > 1 and abs(quarter - 180) > 1 and str(pad[3] if len(pad) > 3 else "") != "circle":
                    c, sn = abs(math.cos(math.radians(prot))), abs(math.sin(math.radians(prot)))
                    w, h = w * c + h * sn, w * sn + h * c
                out.append({"name": f"{ref}.{pad[1]}", "net": name,
                            "x": round(fx + px * math.cos(th) + py * math.sin(th), 5),
                            "y": round(fy - px * math.sin(th) + py * math.cos(th), 5),
                            "hw": w / 2, "hh": h / 2, "fx": fx, "fy": fy, "layers": copper})
        return out

    def courtyards(self) -> dict[tuple, tuple]:
        """Each front footprint's courtyard as a box in board axes, keyed by its origin as `all_pads` gives it in fx, fy.

        The box holds every point of the courtyard's lines, rectangles, polygons and arcs, turned with the footprint. A circle adds its
        bounding square. A footprint with no courtyard is left out."""
        out = {}
        for fp in self.tree:
            if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
                continue
            fx, fy, rot = footprint_pose(fp)
            th = math.radians(rot)
            points = []
            for shape in fp:
                if not (isinstance(shape, list) and shape and str(shape[0]).startswith("fp_") and _val(shape, "layer") == "F.CrtYd"):
                    continue
                for key in ("start", "end", "mid", "center"):
                    node = _child(shape, key)
                    if node:
                        points.append((float(node[1]), float(node[2])))
                pts = _child(shape, "pts")
                points += [(float(x[1]), float(x[2])) for x in (pts or [])[1:] if isinstance(x, list) and x[0] == "xy"]
                if shape[0] == "fp_circle" and _child(shape, "center") and _child(shape, "end"):
                    (cx, cy), (ex, ey) = (float(v) for v in _child(shape, "center")[1:3]), (float(v) for v in _child(shape, "end")[1:3])
                    r = math.hypot(ex - cx, ey - cy)
                    points += [(cx - r, cy - r), (cx + r, cy + r), (cx - r, cy + r), (cx + r, cy - r)]
            if points:
                board = [(fx + px * math.cos(th) + py * math.sin(th), fy - px * math.sin(th) + py * math.cos(th)) for px, py in points]
                out[(fx, fy)] = (min(p[0] for p in board), min(p[1] for p in board), max(p[0] for p in board), max(p[1] for p in board))
        return out

    def net_pads(self, net: str) -> dict[str, tuple]:
        """Pads on a net: "REF.PIN" -> (x, y, half_width, half_height) in board coordinates."""
        return {p["name"]: (p["x"], p["y"], p["hw"], p["hh"]) for p in self.all_pads() if p["net"] == net}

    def copper_thickness_um(self) -> dict[str, float]:
        """Copper thickness per layer from the board's stackup. Empty if the file has none."""
        setup = _child(self.tree, "setup")
        stackup = _child(setup, "stackup") if setup else None
        out = {}
        for layer in (x for x in (stackup or []) if isinstance(x, list) and x[0] == "layer"):
            if _val(layer, "type") == "copper" and _val(layer, "thickness"):
                out[layer[1]] = float(_val(layer, "thickness")) * 1000
        return out

    def declared_thickness_mm(self) -> float | None:
        """Board thickness (mm) declared in `(general (thickness ...))`, or None if omitted."""
        general = _child(self.tree, "general")
        raw = _val(general, "thickness") if general else None
        return float(raw) if raw is not None else None

    def stackup_thickness_mm(self) -> float | None:
        """Sum of layer thicknesses (mm) from `(setup (stackup ...))`, or None if absent."""
        setup = _child(self.tree, "setup")
        stackup = _child(setup, "stackup") if setup else None
        vals = [
            float(_val(x, "thickness"))
            for x in (stackup or [])
            if isinstance(x, list) and x[0] == "layer" and _val(x, "thickness") is not None
        ]
        return round(sum(vals), 6) if vals else None

    def board_height_mm(self) -> float:
        return self.stackup_thickness_mm() or 1.6

    def copper_layers(self) -> list[str]:
        """Ordered copper layer names from the board's `(layers ...)` declaration."""
        table = _child(self.tree, "layers")
        if not table:
            return []
        return [str(row[1]) for row in table[1:] if isinstance(row, list) and len(row) > 1 and str(row[1]).endswith(".Cu")]

    def copper_layer_types(self) -> dict[str, str]:
        """Mapping of copper layer name to its declared KiCad type (`signal`, `power`, `mixed`, etc.)."""
        table = _child(self.tree, "layers")
        if not table:
            return {}
        out: dict[str, str] = {}
        for row in table[1:]:
            if isinstance(row, list) and len(row) > 1 and str(row[1]).endswith(".Cu"):
                out[str(row[1])] = str(row[2]).lower() if len(row) > 2 else "signal"
        return out

    def dielectric_gaps_mm(self) -> dict[tuple[str, str], float]:
        """Dielectric thickness (mm) between adjacent copper layers from the board stackup."""
        setup = _child(self.tree, "setup")
        stackup = _child(setup, "stackup") if setup else None
        if not stackup:
            return {}
        gaps: dict[tuple[str, str], float] = {}
        prev_cu, acc = None, 0.0
        for item in stackup:
            if not (isinstance(item, list) and len(item) > 1 and item[0] == "layer"):
                continue
            typ = str(_val(item, "type", "")).lower()
            thick = float(_val(item, "thickness", 0.0) or 0.0)
            if typ == "copper":
                name = str(item[1])
                if prev_cu is not None:
                    gaps[(prev_cu, name)] = acc
                    gaps[(name, prev_cu)] = acc
                prev_cu, acc = name, 0.0
            elif prev_cu is not None and ("prepreg" in typ or "core" in typ or "dielectric" in typ):
                acc += thick
        return gaps

    def layer_distance_mm(self, a: str, b: str) -> float | None:
        """Cumulative dielectric plus intervening copper distance (mm) between two copper layers."""
        if a == b:
            return 0.0
        setup = _child(self.tree, "setup")
        stackup = _child(setup, "stackup") if setup else None
        if not stackup:
            return self.dielectric_gaps_mm().get((a, b))
        cu_positions: dict[str, tuple[float, float]] = {}
        z = 0.0
        for item in stackup:
            if not (isinstance(item, list) and len(item) > 1 and item[0] == "layer"):
                continue
            typ = str(_val(item, "type", "")).lower()
            thick = float(_val(item, "thickness", 0.0) or 0.0)
            if typ == "copper":
                cu_positions[str(item[1])] = (z, z + thick)
            z += thick
        if a not in cu_positions or b not in cu_positions:
            return self.dielectric_gaps_mm().get((a, b))
        a0, a1 = cu_positions[a]
        b0, b1 = cu_positions[b]
        return max(b0 - a1, a0 - b1, 0.0)

    def zones(self) -> list[dict]:
        """Top-level zones and keepouts with net, layer list, priority, outline points (mm), and fill count."""
        numbered = {x[1]: x[2] for x in self.tree if isinstance(x, list) and x[0] == "net" and len(x) > 2}
        out = []
        for node in self.tree:
            if not (isinstance(node, list) and node and node[0] == "zone"):
                continue
            net = _val(node, "net_name") or numbered.get(_val(node, "net", ""), _val(node, "net", "")) or ""
            lyrs_node = _child(node, "layers")
            if lyrs_node:
                lyrs = [str(x) for x in lyrs_node[1:]]
            else:
                one = _val(node, "layer")
                lyrs = [str(one)] if one else []
            poly = _child(node, "polygon")
            pts_node = _child(poly, "pts") if poly else None
            outline = [(float(p[1]), float(p[2])) for p in (pts_node or [])[1:] if isinstance(p, list) and p[0] == "xy"]
            filled = sum(1 for c in node if isinstance(c, list) and c and c[0] == "filled_polygon")
            out.append({
                "net": str(net),
                "layers": lyrs,
                "priority": int(float(_val(node, "priority", 0) or 0)),
                "is_keepout": _child(node, "keepout") is not None,
                "name": str(_val(node, "name", "") or ""),
                "outline": outline,
                "filled_polygons": filled,
            })
        return out

    def zones_on_net(self, net: str) -> int:
        numbered = {x[1]: x[2] for x in self.tree if isinstance(x, list) and x[0] == "net" and len(x) > 2}
        count = 0
        for node in self.tree:
            if isinstance(node, list) and node[0] == "zone":
                name = _val(node, "net_name") or numbered.get(_val(node, "net", ""), _val(node, "net", ""))
                count += name == net
        return count

    def stats(self) -> dict:
        segs = [t for t in self.tracks if t.kind != "via"]
        return {"segments": len(segs), "vias": sum(t.kind == "via" for t in self.tracks),
                "track_mm": round(sum(t.length_mm() for t in segs), 2),
                "locked": sum(t.locked for t in self.tracks),
                "nets": len(self.net_names())}

    def stackup_digest(self) -> str:
        setup = _child(self.tree, "setup")
        stackup = _child(setup, "stackup") if setup else None
        return hashlib.sha256(repr(stackup).encode()).hexdigest()

    def copper_items(self, nets) -> dict[str, list]:
        """Copper per net, rounded to 0.1 um because a pcbnew save perturbs coordinates by about 1 nm."""
        def item(t):
            if t.kind == "arc" and t.mid is not None:
                pts = [round(v, 4) for v in (*t.start, *t.mid, *t.end)]
            else:
                pts = [round(v, 4) for v in (*t.start, *t.end)]
            return [t.kind, t.layer, *pts, round(t.width, 4), round(t.drill, 4)]
        return {n: sorted(item(t) for t in self.tracks if t.net == n) for n in nets}

    def ground_vias(self, nets=("GND",)) -> int:
        return sum(t.kind == "via" and t.net in nets for t in self.tracks)

    def right_angles(self, nets, *, ignore_meanders: bool = False) -> list[str]:
        """Junctions on the named nets where two segments of a net meet at 90 degrees or sharper."""
        found = []
        for name in nets:
            segs = [t for t in self.tracks if t.net == name and t.kind == "segment"]
            meander_corners: set[tuple[str, tuple[float, float]]] = set()
            if ignore_meanders:
                meander_corners = _meander_corners(segs)
            for i, a in enumerate(segs):
                for b in segs[i + 1:]:
                    if a.layer != b.layer:
                        continue
                    for pa, qa in ((a.start, a.end), (a.end, a.start)):
                        for pb, qb in ((b.start, b.end), (b.end, b.start)):
                            if math.dist(pa, pb) > 1e-4:
                                continue
                            v1 = (qa[0] - pa[0], qa[1] - pa[1])
                            v2 = (qb[0] - pb[0], qb[1] - pb[1])
                            n1, n2 = math.hypot(*v1), math.hypot(*v2)
                            if n1 < 1e-6 or n2 < 1e-6:
                                continue
                            cos = (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)
                            if cos >= -1e-6:
                                key = (a.layer, (round(pa[0], 3), round(pa[1], 3)))
                                if key not in meander_corners:
                                    found.append(f"{name} at ({pa[0]:.2f}, {pa[1]:.2f})")
        return found


def _meander_corners(segs: list[Track], max_bump_mm: float = 2.6) -> set[tuple[str, tuple[float, float]]]:
    """Identify the 4 corners of rectangular U-turn skew-tuning meanders so length-matching trombones aren't flagged."""
    corners: set[tuple[str, tuple[float, float]]] = set()
    by_layer: dict[str, list[Track]] = {}
    for s in segs:
        by_layer.setdefault(s.layer, []).append(s)
    for lyr, lsegs in by_layer.items():
        pts: dict[tuple[float, float], list[tuple[Track, tuple[float, float]]]] = {}
        for s in lsegs:
            p0 = (round(s.start[0], 3), round(s.start[1], 3))
            p1 = (round(s.end[0], 3), round(s.end[1], 3))
            if math.dist(p0, p1) < 1e-6:
                continue
            pts.setdefault(p0, []).append((s, p1))
            pts.setdefault(p1, []).append((s, p0))
        for top in lsegs:
            c0 = (round(top.start[0], 3), round(top.start[1], 3))
            c1 = (round(top.end[0], 3), round(top.end[1], 3))
            w_top = math.dist(c0, c1)
            if w_top < 1e-4 or w_top > max_bump_mm:
                continue
            ut = ((c1[0] - c0[0]) / w_top, (c1[1] - c0[1]) / w_top)
            for _, b0 in pts.get(c0, ()):
                if b0 == c1:
                    continue
                l0 = math.dist(c0, b0)
                if l0 < 1e-4 or l0 > max_bump_mm:
                    continue
                v0 = ((b0[0] - c0[0]) / l0, (b0[1] - c0[1]) / l0)
                if abs(ut[0] * v0[0] + ut[1] * v0[1]) > 0.05:
                    continue
                for _, b1 in pts.get(c1, ()):
                    if b1 == c0:
                        continue
                    l1 = math.dist(c1, b1)
                    if abs(l1 - l0) > 0.06:
                        continue
                    v1 = ((b1[0] - c1[0]) / l1, (b1[1] - c1[1]) / l1)
                    if v0[0] * v1[0] + v0[1] * v1[1] > 0.99:
                        corners.update(((lyr, c0), (lyr, c1), (lyr, b0), (lyr, b1)))
    return corners


class BoardEditor:
    """Batched in-memory KiCad `.kicad_pcb` S-expression mutator (segments, vias, zones, locks, atomic save)."""

    def __init__(self, path: Path):
        self.src = Path(path)
        self.text = self.src.read_text()
        self._appends: list[str] = []
        self._lock_targets: set[str] = set()
        self._removals: set[tuple] = set()
        self.tree = parse_sexpr(self.text)
        self.net_name_to_id: dict[str, int] = {}
        self.id_to_net_name: dict[str, str] = {}
        for x in self.tree:
            if isinstance(x, list) and x and x[0] == "net" and len(x) > 2:
                self.net_name_to_id[str(x[2])] = int(x[1])
                self.id_to_net_name[str(x[1])] = str(x[2])

    def _net_token(self, net_name: str) -> str:
        if net_name in self.net_name_to_id:
            return str(self.net_name_to_id[net_name])
        return f'"{net_name}"'

    def add_segments(self, segments: list[dict], locked: bool = False) -> int:
        """Queue `(segment ...)` blocks for atomic write on `save`."""
        import uuid
        for s in segments:
            (x1, y1), (x2, y2) = s["start"], s["end"]
            w = float(s["width"])
            lyr = str(s["layer"])
            net = str(s["net"])
            is_locked = bool(s.get("locked", locked))
            lock_tok = " (locked yes)" if is_locked else ""
            uid = str(uuid.uuid4())
            self._appends.append(
                f'\t(segment (start {x1:.6f} {y1:.6f}) (end {x2:.6f} {y2:.6f}) (width {w:.4f}) '
                f'(layer "{lyr}"){lock_tok} (net {self._net_token(net)}) (uuid "{uid}"))'
            )
        return len(segments)

    def add_arcs(self, arcs: list[dict], locked: bool = False) -> int:
        """Queue `(arc ...)` blocks for atomic write on `save`."""
        import uuid
        for a in arcs:
            (x1, y1), (xm, ym), (x2, y2) = a["start"], a["mid"], a["end"]
            w = float(a["width"])
            lyr = str(a["layer"])
            net = str(a["net"])
            is_locked = bool(a.get("locked", locked))
            lock_tok = " (locked yes)" if is_locked else ""
            uid = str(uuid.uuid4())
            self._appends.append(
                f'\t(arc (start {x1:.6f} {y1:.6f}) (mid {xm:.6f} {ym:.6f}) (end {x2:.6f} {y2:.6f}) '
                f'(width {w:.4f}) (layer "{lyr}"){lock_tok} (net {self._net_token(net)}) (uuid "{uid}"))'
            )
        return len(arcs)

    def add_vias(self, vias: list[dict], locked: bool = False) -> int:
        """Queue `(via ...)` blocks for atomic write on `save`."""
        import uuid
        for v in vias:
            x, y = float(v["x"]), float(v["y"])
            sz = float(v.get("size", 0.6096))
            dr = float(v.get("drill", 0.254))
            lyrs = v.get("layers") or ["F.Cu", "B.Cu"]
            vtype = str(v.get("type", "through"))
            type_tok = f" {vtype}" if vtype in ("blind", "micro") else ""
            net = str(v["net"])
            is_locked = bool(v.get("locked", locked))
            lock_tok = " (locked yes)" if is_locked else ""
            uid = str(uuid.uuid4())
            self._appends.append(
                f'\t(via{type_tok} (at {x:.6f} {y:.6f}) (size {sz:.4f}) (drill {dr:.4f}) '
                f'(layers "{lyrs[0]}" "{lyrs[-1]}"){lock_tok} (net {self._net_token(net)}) (uuid "{uid}"))'
            )
        return len(vias)

    def add_zones(self, zones: list[dict]) -> int:
        """Queue copper pour or keepout `(zone ...)` blocks for atomic write on `save`."""
        import uuid
        added = 0
        for z in zones:
            pts = z.get("pts") or []
            if len(pts) < 3:
                continue
            net = str(z.get("net", ""))
            lyr = str(z["layer"])
            prio = int(z.get("priority", 1))
            clr = float(z.get("clearance_mm", 0.25))
            thick = float(z.get("min_thickness_mm", 0.2))
            connection = " yes" if z.get("solid") else ""
            name_tok = f' (name "{z["name"]}")' if z.get("name") else ""
            xy_str = " ".join(f"(xy {float(x):.4f} {float(y):.4f})" for x, y in pts)
            uid = str(uuid.uuid4())
            self._appends.append(
                f'\t(zone (net {self._net_token(net)}) (net_name "{net}") (layer "{lyr}") '
                f'(uuid "{uid}"){name_tok} (hatch edge 0.5) (priority {prio}) '
                f'(connect_pads{connection} (clearance {clr:.4f})) (min_thickness {thick:.4f}) '
                f'(fill (thermal_gap {clr:.4f}) (thermal_bridge_width 0.5)) '
                f'(polygon (pts {xy_str})))'
            )
            added += 1
        return added

    @staticmethod
    def _segment_key(layer: str, net: str, a, b) -> tuple:
        pa = (round(float(a[0]), 4), round(float(a[1]), 4))
        pb = (round(float(b[0]), 4), round(float(b[1]), 4))
        return (str(layer), str(net), *sorted((pa, pb)))

    def remove_segments(self, segments: list[dict]) -> int:
        """Queue existing `(segment ...)` blocks for removal on `save`, matched by layer, net and end points (to 1e-4 mm).

        Each dict takes `a`/`b` or `start`/`end`, `layer` and `net`. A segment that isn't in the file is ignored.
        """
        for s in segments:
            a, b = s.get("a", s.get("start")), s.get("b", s.get("end"))
            self._removals.add(self._segment_key(s["layer"], s["net"], a, b))
        return len(segments)

    def lock_nets(self, nets: list[str] | set[str]) -> None:
        """Mark all existing and queued copper on `nets` as locked."""
        self._lock_targets.update(str(n) for n in nets if str(n).strip())

    def save(self, dst: Path | None = None) -> Path:
        """Apply queued locks & additions cleanly in a single atomic file write."""
        out = Path(dst) if dst is not None else self.src
        text = self.text
        if self._removals:
            from .scripts.kicad_pcb import spans
            root, _ = spans(text)
            cuts: list[tuple[int, int]] = []
            for ch in root[3]:
                if ch[0] != "segment":
                    continue
                node = parse_sexpr(text[ch[1]:ch[2]])
                net = str(_val(node, "net", ""))
                net = self.id_to_net_name.get(net, net)
                st, en = _child(node, "start"), _child(node, "end")
                if not (st and en):
                    continue
                if self._segment_key(_val(node, "layer", ""), net, st[1:3], en[1:3]) in self._removals:
                    a = ch[1]
                    while a > 0 and text[a - 1] in " \t":
                        a -= 1
                    b = ch[2] + 1 if ch[2] < len(text) and text[ch[2]] == "\n" else ch[2]
                    cuts.append((a, b))
            for a, b in sorted(cuts, reverse=True):
                text = text[:a] + text[b:]
        if self._lock_targets:
            from .scripts.kicad_pcb import spans
            root, _ = spans(text)
            edits: list[tuple[int, int, str]] = []
            for ch in root[3]:
                if ch[0] not in ("segment", "arc", "via"):
                    continue
                kids = ch[3]
                net_node = next((c for c in kids if c[0] == "net"), None)
                if net_node is None:
                    continue
                net_raw = text[net_node[1]:net_node[2]].strip("() \t\r\n").split()[-1].strip('"')
                net_name = self.id_to_net_name.get(net_raw, net_raw)
                if net_name not in self._lock_targets:
                    continue
                if any(c[0] == "locked" for c in kids):
                    continue
                edits.append((ch[2] - 1, ch[2] - 1, " (locked yes)"))
            for a, b, rep in sorted(edits, reverse=True):
                text = text[:a] + rep + text[b:]
        if self._appends:
            rpos = text.rfind(")")
            if rpos < 0:
                raise ValueError(f"{self.src}: missing closing ')' in kicad_pcb")
            text = text[:rpos].rstrip() + "\n" + "\n".join(self._appends) + "\n)\n"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        if out.resolve() != self.src.resolve():
            import shutil
            for ext in (".kicad_pro", ".kicad_prl", ".kicad_dru"):
                if self.src.with_suffix(ext).exists():
                    shutil.copy2(self.src.with_suffix(ext), out.with_suffix(ext))
        return out

