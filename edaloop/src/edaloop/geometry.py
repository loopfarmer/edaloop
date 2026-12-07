"""Public 2D PCB geometry and KiCad footprint AST helpers shared by routers, generators, and checks."""
from __future__ import annotations

import copy
import math
from typing import Any


def point_rect(px: float, py: float, r: dict) -> float:
    """Euclidean distance from point (px, py) to an axis-aligned pad rectangle dict {'x', 'y', 'hw', 'hh'}."""
    dx = max(abs(px - r["x"]) - r["hw"], 0.0)
    dy = max(abs(py - r["y"]) - r["hh"], 0.0)
    return math.hypot(dx, dy)


def point_seg(px: float, py: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    """Euclidean distance from point (px, py) to segment ab."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    u = max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / ((dx * dx + dy * dy) or 1e-12)))
    return math.hypot(a[0] + u * dx - px, a[1] + u * dy - py)


def seg_rect(a: tuple[float, float], b: tuple[float, float], r: dict) -> float:
    """Distance between a segment's centreline ab and a pad's rectangle r. Zero if they intersect."""
    x0, x1 = r["x"] - r["hw"], r["x"] + r["hw"]
    y0, y1 = r["y"] - r["hh"], r["y"] + r["hh"]
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    crosses = True
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                crosses = False
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
    if crosses and t0 <= t1:
        return 0.0
    ends = min(point_rect(*a, r), point_rect(*b, r))
    corners = ((x0, y0), (x0, y1), (x1, y0), (x1, y1))
    return min(ends, *(point_seg(c[0], c[1], a, b) for c in corners))


def seg_seg(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]) -> float:
    """Shortest distance between two line segments ab and cd. Zero if they cross."""
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    if cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0:
        return 0.0
    return min(
        point_seg(*a, c, d),
        point_seg(*b, c, d),
        point_seg(*c, a, b),
        point_seg(*d, a, b),
    )


def _node_head(node: Any) -> str | None:
    if isinstance(node, list) and node and isinstance(node[0], str):
        return node[0]
    return None


def _local_to_board(fx: float, fy: float, angle_deg: float, lx: float, ly: float) -> tuple[float, float]:
    """Transform footprint-local KiCad coordinates (y down, angle CCW in KiCad screen frame) to board coords."""
    th = math.radians(angle_deg)
    ca, sa = math.cos(th), math.sin(th)
    return (fx + lx * ca + ly * sa, fy - lx * sa + ly * ca)


def custom_pad_bbox(pad_ast: list, fx: float = 0.0, fy: float = 0.0, angle_deg: float = 0.0) -> dict[str, float]:
    """Extract an exact board-coordinate bounding box {'x', 'y', 'hw', 'hh', 'min_x', 'min_y', 'max_x', 'max_y'}
    from a KiCad footprint pad AST, including custom `(primitives (gr_poly ...) (gr_rect ...) (gr_circle ...))`.
    """
    lx, ly, prot = 0.0, 0.0, angle_deg
    sx, sy = 0.0, 0.0
    shape = str(pad_ast[3]) if len(pad_ast) > 3 else ""
    prims_node = None
    for sub in pad_ast[2:]:
        if not isinstance(sub, list) or not sub:
            continue
        h = _node_head(sub)
        if h == "at" and len(sub) >= 3:
            lx, ly = float(sub[1]), float(sub[2])
            if len(sub) >= 4:
                prot = float(sub[3])
        elif h == "size" and len(sub) >= 3:
            sx, sy = float(sub[1]), float(sub[2])
        elif h == "primitives":
            prims_node = sub

    pts: list[tuple[float, float]] = []
    if prims_node is not None or shape == "custom":
        local_pts: list[tuple[float, float]] = []

        def _collect(node: Any) -> None:
            if not isinstance(node, list) or not node:
                return
            h = _node_head(node)
            if h == "gr_circle":
                c = next((n for n in node[1:] if isinstance(n, list) and _node_head(n) == "center" and len(n) >= 3), None)
                e = next((n for n in node[1:] if isinstance(n, list) and _node_head(n) == "end" and len(n) >= 3), None)
                w_node = next((n for n in node[1:] if isinstance(n, list) and _node_head(n) == "width" and len(n) >= 2), None)
                if c and e:
                    cx, cy = float(c[1]), float(c[2])
                    ex, ey = float(e[1]), float(e[2])
                    r = math.hypot(ex - cx, ey - cy) + (float(w_node[1]) / 2.0 if w_node else 0.0)
                    local_pts.extend([(cx - r, cy - r), (cx + r, cy + r)])
                    return
            if h in ("xy", "start", "end", "center", "mid") and len(node) >= 3:
                try:
                    local_pts.append((float(node[1]), float(node[2])))
                except (TypeError, ValueError):
                    pass
                return
            for ch in node[1:]:
                _collect(ch)

        if prims_node is not None:
            _collect(prims_node)
        if local_pts:
            # Primitive coordinates in KiCad are pad-local around (lx, ly) rotated by pad/footprint frame.
            pad_ang = math.radians(prot)
            ca_p, sa_p = math.cos(pad_ang), math.sin(pad_ang)
            cx_b, cy_b = _local_to_board(fx, fy, angle_deg, lx, ly)
            for px, py in local_pts:
                bx = cx_b + px * ca_p + py * sa_p
                by = cy_b - px * sa_p + py * ca_p
                pts.append((bx, by))

    if not pts:
        # Standard pad shape: include rotated size box (plus anchor if not a circle).
        cx_b, cy_b = _local_to_board(fx, fy, angle_deg, lx, ly)
        quarter = abs(prot) % 180.0
        w, h = sx, sy
        if abs(quarter - 90.0) < 1.0:
            w, h = h, w
        elif quarter > 1.0 and abs(quarter - 180.0) > 1.0 and shape != "circle":
            c, sn = abs(math.cos(math.radians(prot))), abs(math.sin(math.radians(prot)))
            w, h = w * c + h * sn, w * sn + h * c
        hw, hh = w / 2.0, h / 2.0
        return {
            "x": round(cx_b, 5),
            "y": round(cy_b, 5),
            "hw": round(hw, 5),
            "hh": round(hh, 5),
            "min_x": round(cx_b - hw, 5),
            "min_y": round(cy_b - hh, 5),
            "max_x": round(cx_b + hw, 5),
            "max_y": round(cy_b + hh, 5),
        }

    # Include standard anchor size around pad origin too if nonzero
    if sx > 0 and sy > 0:
        cx_b, cy_b = _local_to_board(fx, fy, angle_deg, lx, ly)
        pts.extend([(cx_b - sx / 2.0, cy_b - sy / 2.0), (cx_b + sx / 2.0, cy_b + sy / 2.0)])
    min_x = min(p[0] for p in pts)
    max_x = max(p[0] for p in pts)
    min_y = min(p[1] for p in pts)
    max_y = max(p[1] for p in pts)
    return {
        "x": round((min_x + max_x) / 2.0, 5),
        "y": round((min_y + max_y) / 2.0, 5),
        "hw": round((max_x - min_x) / 2.0, 5),
        "hh": round((max_y - min_y) / 2.0, 5),
        "min_x": round(min_x, 5),
        "min_y": round(min_y, 5),
        "max_x": round(max_x, 5),
        "max_y": round(max_y, 5),
    }


def clamp_font_text(
    node: Any,
    min_h: float | None = None,
    max_h: float | None = None,
    max_thickness: float | None = None,
    _in_font: bool = False,
) -> Any:
    """Clamp `(size w h)` and `(thickness t)` strictly inside `(font ...)` AST blocks.

    Never touches `(pad ... (size ...))` or drill annular rings outside `(font ...)`.
    Returns a deep-copied AST with clamped font text sizes.
    """
    if not isinstance(node, list):
        return node
    head = _node_head(node)
    now_font = _in_font or (head == "font")
    if _in_font and head == "size" and len(node) >= 3:
        try:
            w = float(str(node[1]))
            h = float(str(node[2]))
            if min_h is not None:
                w = max(w, min_h)
                h = max(h, min_h)
            if max_h is not None:
                w = min(w, max_h)
                h = min(h, max_h)
            return ["size", f"{w:g}", f"{h:g}", *copy.deepcopy(node[3:])]
        except (TypeError, ValueError):
            return copy.deepcopy(node)
    if _in_font and head == "thickness" and len(node) >= 2 and max_thickness is not None:
        try:
            t = min(float(str(node[1])), max_thickness)
            return ["thickness", f"{t:g}", *copy.deepcopy(node[2:])]
        except (TypeError, ValueError):
            return copy.deepcopy(node)
    return [clamp_font_text(ch, min_h=min_h, max_h=max_h, max_thickness=max_thickness, _in_font=now_font) for ch in node]
