"""Project-defined component identity and mechanical clearance contracts."""
from __future__ import annotations

import math
from pathlib import Path

from .pcbfile import _child, _children, _val, footprint_pose


def _intersects(corners, rect, dx, dy):
    """Separating-axis test between a rotated insertion box and a courtyard."""
    x0, y0, x1, y1 = rect
    other = [(x0, y0), (x0, y1), (x1, y0), (x1, y1)]
    for u, v in [(1, 0), (0, 1), (dx, dy), (-dy, dx)]:
        a = [x*u + y*v for x, y in corners]
        b = [x*u + y*v for x, y in other]
        if min(max(a), max(b)) - max(min(a), min(b)) <= 1e-9:
            return False
    return True


def mating_errors(connectors, bodies, outline):
    """Bodies map references to (side, board-space bounds, CCW degrees)."""
    for ref, spec in connectors.items():
        if ref not in bodies:
            yield "connector_missing", f"{ref} has no placement"
            continue
        side, bounds, rotation = bodies[ref]
        x0, y0, x1, y1 = bounds
        x, y = (x0 + x1) / 2, (y0 + y1) / 2
        angle = math.radians(rotation + float(spec["angle_deg"]))
        dx, dy = math.cos(angle), -math.sin(angle)
        depth, width = float(spec["depth_mm"]), float(spec["width_mm"])
        if not all(math.isfinite(n) and n > 0 for n in (depth, width)):
            raise ValueError(f"{ref} needs positive mating dimensions")
        if spec.get("outward", True):
            if outline is None:
                yield "connector_facing", f"{ref} needs a board outline"
                continue
            left, top, right, bottom = outline
            distances = [(x - left, -dx), (right - x, dx), (y - top, -dy), (bottom - y, dy)]
            nearest = min(d for d, _ in distances)
            if not any(d <= nearest + 1e-6 and dot >= math.sqrt(0.5) - 1e-9 for d, dot in distances):
                yield "connector_facing", f"{ref} faces away from the nearest edge at ({x:g}, {y:g})"
        elif not str(spec.get("reason", "")).strip():
            yield "connector_facing", f"{ref} requires a mounting reason for internal access"
        face = min(half / abs(v) for half, v in [((x1-x0)/2, dx), ((y1-y0)/2, dy)] if abs(v) > 1e-9)
        corridor = [(x + dx*t - dy*w, y + dy*t + dx*w)
                            for t, w in [(face, -width/2), (face+depth, -width/2),
                                         (face+depth, width/2), (face, width/2)]]
        for other, (other_side, rect, _) in bodies.items():
            if other != ref and other_side == side and _intersects(corridor, rect, dx, dy):
                yield "connector_access", f"{other} obstructs {ref} insertion over {depth:g} mm"


def _reference(fp):
    return next((str(p[2]) for p in _children(fp, "property") if p[1] == "Reference"), _val(fp, "fp_text"))


def _bodies(board, footprints, contracts):
    bodies = {}
    courtyards = board.courtyards()
    pads = {}
    for pad in board.all_pads():
        pads.setdefault(pad["name"].rsplit(".", 1)[0], []).append(pad)
    for ref, fp in footprints.items():
        x, y, angle = footprint_pose(fp)
        side = "bottom" if _val(fp, "layer") == "B.Cu" else "top"
        rect = courtyards.get((x, y)) if side == "top" else None
        if ref in pads and rect is None:
            rect = tuple(limit(p[axis] + sign*p[half] for p in pads[ref])
                         for limit, sign in [(min, -1), (max, 1)] for axis, half in [("x", "hw"), ("y", "hh")])
        envelope = contracts.get(ref, {}).get("body_mm")
        if envelope:
            w, h = map(float, envelope)
            if min(w, h) <= 0:
                raise ValueError(f"{ref} has an invalid body size")
            c, s = abs(math.cos(math.radians(angle))), abs(math.sin(math.radians(angle)))
            hx, hy = (w*c + h*s)/2, (w*s + h*c)/2
            rect = (x-hx, y-hy, x+hx, y+hy)
        if rect:
            bodies[ref] = side, rect, angle
    return bodies


def audit(board, rules, outline, resolve, digest):
    from shapely.geometry import box

    contracts = rules.get("components", {})
    connectors = rules.get("connectors", {})
    if not contracts and not connectors:
        return
    footprints = {}
    for fp in _children(board.tree, "footprint"):
        ref = _reference(fp)
        if ref in footprints and (ref in contracts or ref in connectors):
            yield "component_duplicate", f"{ref} occurs more than once"
        footprints[ref] = fp
    bodies = _bodies(board, footprints, contracts)
    yield from mating_errors(connectors, bodies, outline)
    for ref, spec in contracts.items():
        if ref not in footprints:
            yield "component_missing", f"Required footprint {ref} is absent"
            continue
        fp = footprints[ref]
        if "footprint" in spec and fp[1] != spec["footprint"]:
            yield "package", f"{ref} uses {fp[1]}, expected {spec['footprint']}"
        pads = [p for p in _children(fp, "pad") if p[1] and p[2] != "np_thru_hole"]
        pins = {str(p[1]) for p in pads}
        if "pin_count" in spec and len(pins) != int(spec["pin_count"]):
            yield "pin_count", f"{ref} has {len(pins)} distinct pins, expected {spec['pin_count']}"
        if "mount" in spec and (not pads or any(p[2] != spec["mount"] for p in pads)):
            yield "mount", f"{ref} requires {spec['mount']} pads"
        for pin, target in spec.get("terminals_mm", {}).items():
            positions = [tuple(map(float, _child(p, "at")[1:3])) for p in pads if p[1] == str(pin)]
            if not any(math.dist(pos, target) <= float(spec.get("tolerance_mm", 0.05)) for pos in positions):
                yield "terminal", f"{ref}.{pin} has no pad at local {target} mm"
        if "paste_window" in spec:
            paste = spec["paste_window"]
            target = [p for p in pads if p[1] == str(paste["pin"])]
            if len(target) != 1 or target[0][3] != "rect":
                yield "paste_window", f"{ref} needs a unique rectangular thermal pad"
            else:
                from shapely.ops import unary_union

                def rectangle(pad):
                    x, y = map(float, _child(pad, "at")[1:3])
                    w, h = map(float, _child(pad, "size")[1:3])
                    return box(x-w/2, y-h/2, x+w/2, y+h/2)

                land = rectangle(target[0])
                paste_layer = "B.Paste" if _val(fp, "layer") == "B.Cu" else "F.Paste"
                apertures = [p for p in _children(fp, "pad") if paste_layer in (_child(p, "layers") or [])]
                windows = [rectangle(p) for p in apertures if p[3] == "rect" and not p[1]]
                inside = [win for win in windows if land.covers(win)]
                merged = unary_union(inside)
                count = len(merged.geoms) if merged.geom_type == "MultiPolygon" else int(not merged.is_empty)
                fraction = merged.area / land.area
                if (target[0] in apertures or count < 2
                        or not paste["min_fraction"] <= fraction <= paste["max_fraction"]):
                    yield "paste_window", f"{ref}.{paste['pin']} has {count} separate paste apertures covering {fraction:.1%}"
        if "model" in spec:
            models = _children(fp, "model")
            required = spec["model"]
            if len(models) != 1 or Path(models[0][1]).name != required["file"]:
                yield "model_identity", f"{ref} requires one {required['file']} model"
            else:
                model = models[0]
                path = resolve(model[1])
                if not path or digest(path) != required["sha256"]:
                    yield "model_identity", f"{ref} model is missing or differs from the approved file"
                for field, default in [("offset", [0]*3), ("rotate", [0]*3), ("scale", [1]*3)]:
                    xyz = _child(_child(model, field) or [], "xyz")
                    actual = list(map(float, xyz[1:])) if xyz else default
                    if actual != required.get(field, default):
                        yield "model_transform", f"{ref} unexpected model {field} {actual}"
        if spec.get("body_mm"):
            side, rect, _ = bodies[ref]
            for other, (other_side, bounds, _) in bodies.items():
                if other == ref or side != other_side:
                    continue
                exact = rules.get("solid_clearance", {}).get("refs", [])
                if ref in exact and other in exact:
                    continue
                if other < ref and contracts.get(other, {}).get("body_mm"):
                    continue
                if box(*rect).intersection(box(*bounds)).area > 1e-9:
                    yield "body_overlap", f"{ref} assembly envelope overlaps {other}"


def check_perimeter_connector_facing(
    board,
    outline: tuple[float, float, float, float] | None,
    *,
    edge_reach_mm: float = 4.0,
    connectors_cfg: dict | None = None,
):
    """Audit perimeter/edge connectors so mating apertures face outward toward the nearest board edge.

    Explicit `connectors_cfg` entries delegate to `mating_errors`; any unconfigured perimeter
    connector (reference `J*` / `P*` or coax/RJ45/QSFP/USB/edge-launch FPID sitting within
    `edge_reach_mm` of an outline edge) with an asymmetric courtyard/body offset vs pad field is
    also checked so an inverted `180°` edge connector is caught automatically.
    """
    import re

    if outline is None:
        return
    cfg = dict(connectors_cfg or {})
    footprints = {}
    for fp in _children(board.tree, "footprint"):
        ref = _reference(fp)
        if ref:
            footprints[ref] = fp
    bodies = _bodies(board, footprints, {})
    if cfg:
        yield from mating_errors(cfg, bodies, outline)

    edge_conn_re = re.compile(r"SMA|SMB|SMP|BNC|MMCX|MCX|Coaxial|RJ45|QSFP|SFP|USB|HDMI|EdgeLaunch|Bulkhead", re.I)
    left, top, right, bottom = outline
    pads_by_ref: dict[str, list[dict]] = {}
    for pad in board.all_pads():
        pads_by_ref.setdefault(pad["name"].rsplit(".", 1)[0], []).append(pad)

    for ref, fp in sorted(footprints.items()):
        if ref in cfg or ref not in bodies:
            continue
        fpid = str(fp[1]) if len(fp) > 1 else ""
        if not (re.match(r"^(?:J|P)\d+", ref, re.I) or edge_conn_re.search(fpid)):
            continue
        _side, (x0, y0, x1, y1), _rot = bodies[ref]
        bx, by = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        dists = [
            (min(abs(x0 - left), abs(bx - left)), (-1.0, 0.0)),
            (min(abs(right - x1), abs(right - bx)), (1.0, 0.0)),
            (min(abs(y0 - top), abs(by - top)), (0.0, -1.0)),
            (min(abs(bottom - y1), abs(bottom - by)), (0.0, 1.0)),
        ]
        nearest, outward = min(dists, key=lambda item: item[0])
        if nearest > edge_reach_mm:
            continue
        ref_pads = pads_by_ref.get(ref) or []
        if not ref_pads:
            continue
        px = sum(p["x"] for p in ref_pads) / len(ref_pads)
        py = sum(p["y"] for p in ref_pads) / len(ref_pads)
        # On an edge-launch / overhanging connector, the body extends from the pad field toward the mating aperture.
        vx, vy = bx - px, by - py
        norm = math.hypot(vx, vy)
        if norm < 0.5:
            continue
        dot = (vx / norm) * outward[0] + (vy / norm) * outward[1]
        if dot < -0.5:
            yield "connector_facing", f"{ref} ({fpid}) mating body offset faces inward away from nearest board edge at ({bx:g}, {by:g})"
