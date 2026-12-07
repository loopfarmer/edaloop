"""Rigid-flex and IPC-2223 bend-zone design rule verification.

Checks flexible bend zones declared in `edaloop.yaml` (`rigid_flex.bend_zones`) or annotated
on KiCad documentation layers (`User.Eco1`, `User.Comments` with `BEND:` metadata) for:
- IPC-2223 minimum bend radius ratio (`6×` 1L static, `10×` 2L static, `12×` ≥3L static, `20×`/`40×` dynamic),
- zero vias inside bend zones,
- zero SMD pads inside bend zones,
- tracks crossing bend zones within angular tolerance of perpendicular to the bend axis,
- staggered traces across opposite copper layers inside bend regions.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .pcbfile import Board, _child, _val


@dataclass
class BendZone:
    name: str
    bounds: tuple[float, float, float, float]   # (x0, y0, x1, y1) mm
    axis: str                                  # "H" (bend line runs horizontally along X) or "V"
    flex_thickness_mm: float = 0.12
    layer_count: int = 2
    bend_radius_mm: float = 1.5
    dynamic: bool = False

    def to_boardroute_dict(self) -> dict[str, Any]:
        return {
            "bounds": list(self.bounds),
            "axis": self.axis,
            "no_vias": True,
            "parallel_penalty": 40.0,
        }


def ipc2223_min_bend_radius_mm(flex_thickness_mm: float, layer_count: int, dynamic: bool = False) -> float:
    """Minimum allowable bend radius (mm) per IPC-2223 guidelines."""
    t = max(float(flex_thickness_mm), 0.01)
    lc = max(int(layer_count), 1)
    if dynamic:
        ratio = 20.0 if lc == 1 else 40.0
    else:
        ratio = 6.0 if lc == 1 else (10.0 if lc == 2 else 12.0)
    return round(t * ratio, 4)


def parse_bend_zones(board_path: Path, config_zones: list[dict] | None = None) -> list[BendZone]:
    """Read bend zones from config list and KiCad notation layers (`User.Eco1`, `User.Comments`)."""
    zones: list[BendZone] = []
    for idx, z in enumerate(config_zones or ()):
        b = tuple(float(v) for v in z["bounds"])
        zones.append(
            BendZone(
                name=str(z.get("name") or f"bend_{idx + 1}"),
                bounds=(min(b[0], b[2]), min(b[1], b[3]), max(b[0], b[2]), max(b[1], b[3])),
                axis=str(z.get("axis") or "H").strip().upper(),
                flex_thickness_mm=float(z.get("flex_thickness_mm", 0.12)),
                layer_count=int(z.get("layer_count", 2)),
                bend_radius_mm=float(z.get("bend_radius_mm", 1.5)),
                dynamic=bool(z.get("dynamic", False)),
            )
        )

    bp = Path(board_path)
    if not bp.exists():
        return zones
    board = Board(bp)
    rects: list[tuple[str, tuple[float, float, float, float]]] = []
    labels: list[tuple[float, float, dict[str, str]]] = []
    for node in board.tree:
        if not (isinstance(node, list) and node):
            continue
        lyr = str(_val(node, "layer", ""))
        if lyr not in ("User.Eco1", "User.Comments", "Eco1.User", "Cmts.User"):
            continue
        if node[0] == "gr_rect":
            st = _child(node, "start")
            en = _child(node, "end")
            if st and en:
                x0, y0 = float(st[1]), float(st[2])
                x1, y1 = float(en[1]), float(en[2])
                rects.append((lyr, (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))))
        elif node[0] == "gr_text" and len(node) >= 2:
            txt = str(node[1])
            if "BEND" in txt.upper():
                at = _child(node, "at")
                tx, ty = (float(at[1]), float(at[2])) if at else (0.0, 0.0)
                meta = {k.lower(): v for k, v in re.findall(r"([A-Za-z_]+)=([^\s,;]+)", txt)}
                labels.append((tx, ty, meta))

    for i, (_, rb) in enumerate(rects):
        matched = None
        for tx, ty, meta in labels:
            if rb[0] - 5.0 <= tx <= rb[2] + 5.0 and rb[1] - 5.0 <= ty <= rb[3] + 5.0:
                matched = meta
                break
        if matched is None:
            continue
        zones.append(
            BendZone(
                name=matched.get("name") or f"layer_bend_{i + 1}",
                bounds=rb,
                axis=matched.get("axis", "H").upper(),
                flex_thickness_mm=float(matched.get("thickness", 0.12)),
                layer_count=int(float(matched.get("layers", 2))),
                bend_radius_mm=float(matched.get("radius", 1.5)),
                dynamic=matched.get("dynamic", "false").lower() in ("1", "true", "yes"),
            )
        )
    return zones


def _seg_intersects_rect(ax: float, ay: float, bx: float, by: float, r: tuple[float, float, float, float]) -> bool:
    x0, y0, x1, y1 = r
    if max(ax, bx) < x0 or min(ax, bx) > x1 or max(ay, by) < y0 or min(ay, by) > y1:
        return False
    # Sample midpoint + endpoints; sufficient for straight tracks intersecting convex bend rectangles
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        px, py = ax + t * (bx - ax), ay + t * (by - ay)
        if x0 <= px <= x1 and y0 <= py <= y1:
            return True
    return False


def audit_rigid_flex(
    board_path: Path,
    bend_zones: list[BendZone],
    *,
    max_angle_deviation_deg: float = 15.0,
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """Audit IPC-2223 bend radius, via/pad prohibition, perpendicular crossing, and staggering."""
    if not bend_zones:
        return {"bend_zone_count": 0, "violations": 0}, []

    board = Board(board_path)
    pads = board.all_pads()
    findings: list[tuple[str, str, str]] = []

    for bz in bend_zones:
        req_r = ipc2223_min_bend_radius_mm(bz.flex_thickness_mm, bz.layer_count, bz.dynamic)
        if bz.bend_radius_mm + 1e-6 < req_r:
            findings.append((
                f"rigid_flex:{bz.name}:radius",
                f"{bz.name}: bend radius {bz.bend_radius_mm:.2f} mm < IPC-2223 minimum {req_r:.2f} mm "
                f"({bz.layer_count}L {'dynamic' if bz.dynamic else 'static'}, t={bz.flex_thickness_mm:.2f} mm)",
                "error",
            ))

        x0, y0, x1, y1 = bz.bounds
        for p in pads:
            if x0 <= p["x"] <= x1 and y0 <= p["y"] <= y1:
                findings.append((
                    f"rigid_flex:{bz.name}:pad:{p['name']}",
                    f"{bz.name}: pad {p['name']} lands inside rigid-flex bend zone",
                    "error",
                ))

        crossing_by_layer: dict[str, list] = {}
        for t in board.tracks:
            if t.kind == "via":
                vx, vy = t.start
                if x0 <= vx <= x1 and y0 <= vy <= y1:
                    findings.append((
                        f"rigid_flex:{bz.name}:via",
                        f"{bz.name}: via on {t.net} at ({vx:.2f}, {vy:.2f}) inside bend zone",
                        "error",
                    ))
                continue
            if not _seg_intersects_rect(t.start[0], t.start[1], t.end[0], t.end[1], bz.bounds):
                continue
            crossing_by_layer.setdefault(t.layer, []).append(t)
            dx = abs(t.end[0] - t.start[0])
            dy = abs(t.end[1] - t.start[1])
            # For H bend axis (horizontal crease), perpendicular crossing has dx small & dy large.
            dev_deg = math.degrees(math.atan2(dx, dy)) if bz.axis == "H" else math.degrees(math.atan2(dy, dx))
            if dev_deg > max_angle_deviation_deg and math.hypot(dx, dy) > 0.2:
                findings.append((
                    f"rigid_flex:{bz.name}:angle:{t.net}",
                    f"{bz.name}: {t.net} on {t.layer} crosses bend axis at {dev_deg:.1f}° off perpendicular (> {max_angle_deviation_deg}°)",
                    "error",
                ))

        # Check staggered tracks across 2+ layers inside the same bend zone
        lyrs = sorted(crossing_by_layer)
        if len(lyrs) >= 2:
            for i in range(len(lyrs)):
                for j in range(i + 1, len(lyrs)):
                    for sa in crossing_by_layer[lyrs[i]]:
                        mxa = (sa.start[0] + sa.end[0]) * 0.5
                        mya = (sa.start[1] + sa.end[1]) * 0.5
                        for sb in crossing_by_layer[lyrs[j]]:
                            mxb = (sb.start[0] + sb.end[0]) * 0.5
                            myb = (sb.start[1] + sb.end[1]) * 0.5
                            perp_dist = abs(mxa - mxb) if bz.axis == "H" else abs(mya - myb)
                            if perp_dist < (sa.width + sb.width) * 0.45:
                                findings.append((
                                    f"rigid_flex:{bz.name}:stacked",
                                    f"{bz.name}: stacked traces {sa.net} ({lyrs[i]}) & {sb.net} ({lyrs[j]}) overlap instead of staggering",
                                    "warning",
                                ))
                                break

    return {
        "bend_zone_count": len(bend_zones),
        "violations": sum(1 for _, _, s in findings if s == "error"),
        "warnings": sum(1 for _, _, s in findings if s == "warning"),
    }, findings
