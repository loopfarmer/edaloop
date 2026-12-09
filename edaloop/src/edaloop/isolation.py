"""Isolation barriers: the copper gap between two groups of nets, held on every layer, with the parts that bridge it named.

A carrier board's Ethernet isolation moat (cable side against everything else, 2 mm for a 1500 Vrms
rating) lived in its builder as a private function, and the router had its own notion of a moat corridor.
Neither was a check: a hand edit after the build could close the gap and every other check would pass.
This is the one authority, and edaroute reads the same section.

    isolation:
      barriers:
        - name: ETH_1500VRMS
          side_a: ["GBE_MDI_*", "GBE_CT_*", CHASSIS_SHIELD]   # net names or shell patterns: one side
          side_b: ["*"]                                       # the other side (default: every other net)
          gap_mm: 2.0                                         # a person's requirement, from the standard they design to
          allowed_refs: ["^T1$", "^J2$", "^C525$"]            # parts that cross the barrier (magnetics, Bob Smith cap)
          rect: [0, 0, 44.5, 52.0]                            # optional: the moat corridor, for placement

The gap is measured edge to edge between copper of the two sides on each layer: tracks, pads, vias and
zone fills. A via joins every layer it spans. `min_gap_mm` is the closest approach found within
`gap_mm + report_margin_mm` (1 mm by default); None means nothing came that close. Pads of `allowed_refs` are left out, since they cross by
design. No gap is built in: the number is the design's requirement, and a barrier with none is an error.
"""
from __future__ import annotations

import fnmatch
import math
import re
from collections import defaultdict

from .geometry import point_rect, seg_rect, seg_seg


def _match(net: str, pats) -> bool:
    for p in pats or ():
        p = str(p)
        if net == p or (any(ch in p for ch in "*?[") and fnmatch.fnmatchcase(net, p)):
            return True
    return False


def _items(board, allowed: list[str]) -> list[dict]:
    """Copper as (kind, net, layers, geometry, bbox): segments, pads, vias and zone-fill edges."""
    from .copper_hygiene import zone_fills
    cu = board.copper_layers() or ["F.Cu", "B.Cu"]
    out = []
    for t in board.tracks:
        if not t.net:
            continue
        if t.kind == "via":
            layers = set(cu)
            if len(t.layers) >= 2 and t.layers[0] in cu and t.layers[1] in cu:
                i, j = sorted((cu.index(t.layers[0]), cu.index(t.layers[1])))
                layers = set(cu[i:j + 1])
            r = t.width / 2
            out.append({"kind": "via", "net": t.net, "layers": layers, "pt": t.start, "r": r,
                        "bbox": (t.start[0] - r, t.start[1] - r, t.start[0] + r, t.start[1] + r)})
        else:
            h = t.width / 2
            (x1, y1), (x2, y2) = t.start, t.end
            out.append({"kind": "seg", "net": t.net, "layers": {t.layer}, "a": t.start, "b": t.end, "hw": h,
                        "bbox": (min(x1, x2) - h, min(y1, y2) - h, max(x1, x2) + h, max(y1, y2) + h)})
    for p in board.all_pads():
        ref = p["name"].split(".")[0]
        if not p["net"] or any(re.search(a, ref) for a in allowed):
            continue
        layers = set(cu) if "*.Cu" in p["layers"] else set(p["layers"]) & set(cu)
        out.append({"kind": "pad", "net": p["net"], "layers": layers, "rect": p, "ref": ref,
                    "bbox": (p["x"] - p["hw"], p["y"] - p["hh"], p["x"] + p["hw"], p["y"] + p["hh"])})
    for z in zone_fills(board):
        for lyr, pts in z["fills"]:
            for k in range(len(pts)):
                a, b = pts[k], pts[(k + 1) % len(pts)]
                out.append({"kind": "fill", "net": z["net"], "layers": {lyr}, "a": a, "b": b, "hw": 0.0,
                            "bbox": (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))})
    return out


def _dist(i: dict, j: dict) -> float:
    """Edge-to-edge distance between two copper items (0 when they touch)."""
    def core(x, y):
        if x["kind"] in ("seg", "fill") and y["kind"] in ("seg", "fill"):
            return seg_seg(x["a"], x["b"], y["a"], y["b"]) - x["hw"] - y["hw"]
        if x["kind"] in ("seg", "fill") and y["kind"] == "pad":
            return seg_rect(x["a"], x["b"], y["rect"]) - x["hw"]
        if x["kind"] in ("seg", "fill") and y["kind"] == "via":
            from .copper_hygiene import point_seg
            return point_seg(y["pt"], x["a"], x["b"]) - x["hw"] - y["r"]
        if x["kind"] == "pad" and y["kind"] == "pad":
            a, b = x["rect"], y["rect"]
            dx = max(abs(a["x"] - b["x"]) - a["hw"] - b["hw"], 0.0)
            dy = max(abs(a["y"] - b["y"]) - a["hh"] - b["hh"], 0.0)
            return math.hypot(dx, dy)
        if x["kind"] == "pad" and y["kind"] == "via":
            return point_rect(y["pt"][0], y["pt"][1], x["rect"]) - y["r"]
        if x["kind"] == "via" and y["kind"] == "via":
            return math.dist(x["pt"], y["pt"]) - x["r"] - y["r"]
        return None
    d = core(i, j)
    return core(j, i) if d is None else d


def audit(board, cfg: dict | None = None) -> tuple[dict, list[tuple[str, str, str]]]:
    c = dict(cfg or {})
    barriers = c.get("barriers") or []
    findings: list[tuple[str, str, str]] = []
    metrics: dict = {"barriers": {}}
    if not barriers:
        return metrics, findings
    for bar in barriers:
        name = str(bar.get("name") or "barrier")
        if bar.get("gap_mm") is None:
            findings.append((f"isolation:{name}:no_gap", f"barrier {name} states no gap_mm. The gap is the design's requirement: "
                             "give it from the standard the product is designed to", "error"))
            continue
        gap = float(bar["gap_mm"])
        allowed = [str(x) for x in bar.get("allowed_refs") or ()]
        side_a_p, side_b_p = bar.get("side_a") or [], bar.get("side_b") or ["*"]
        items = _items(board, allowed)
        a_items = [x for x in items if _match(x["net"], side_a_p)]
        b_items = [x for x in items if not _match(x["net"], side_a_p) and _match(x["net"], side_b_p)]
        if not a_items:
            findings.append((f"isolation:{name}:empty_side", f"barrier {name}: no copper matches side_a {side_a_p}", "error"))
            continue
        reach = gap + float(bar.get("report_margin_mm", 1.0))   # measure this far, to report the margin as well as faults
        cell = max(reach, 2.0)
        grid: dict[tuple, list[int]] = defaultdict(list)
        for k, x in enumerate(b_items):
            x0, y0, x1, y1 = x["bbox"]
            for gx in range(int(math.floor(x0 / cell)), int(math.floor(x1 / cell)) + 1):
                for gy in range(int(math.floor(y0 / cell)), int(math.floor(y1 / cell)) + 1):
                    grid[(gx, gy)].append(k)
        worst: dict[tuple, tuple] = {}
        min_gap = math.inf
        for a in a_items:
            x0, y0, x1, y1 = a["bbox"]
            seen = set()
            for gx in range(int(math.floor((x0 - reach) / cell)), int(math.floor((x1 + reach) / cell)) + 1):
                for gy in range(int(math.floor((y0 - reach) / cell)), int(math.floor((y1 + reach) / cell)) + 1):
                    for k in grid.get((gx, gy), ()):
                        if k in seen:
                            continue
                        seen.add(k)
                        b = b_items[k]
                        common = a["layers"] & b["layers"]
                        if not common:
                            continue
                        bx0, by0, bx1, by1 = b["bbox"]
                        if bx0 > x1 + reach or bx1 < x0 - reach or by0 > y1 + reach or by1 < y0 - reach:
                            continue
                        d = max(_dist(a, b), 0.0)
                        min_gap = min(min_gap, d)
                        if d < gap - 1e-6:
                            key = (a["net"], b["net"], sorted(common)[0])
                            where = a.get("pt") or a.get("a") or (a["rect"]["x"], a["rect"]["y"])
                            if key not in worst or d < worst[key][0]:
                                worst[key] = (d, where)
        for (na, nb, lyr), (d, where) in sorted(worst.items(), key=lambda kv: kv[1][0]):
            findings.append((f"isolation:{name}:{na}:{nb}:{lyr}",
                             f"barrier {name}: {na} comes {d:.3f} mm from {nb} on {lyr} near ({where[0]:.2f}, {where[1]:.2f}), "
                             f"inside the {gap:g} mm gap", "error"))
        crowd = []
        if bar.get("rect"):
            rx0, ry0, rx1, ry1 = (float(v) for v in bar["rect"])
            for p in board.all_pads():
                ref = p["name"].split(".")[0]
                if rx0 <= p["x"] <= rx1 and ry0 <= p["y"] <= ry1 and not any(re.search(a, ref) for a in allowed) \
                        and not _match(p["net"], side_a_p) and ref not in crowd:
                    crowd.append(ref)
            for ref in crowd:
                findings.append((f"isolation:{name}:in_corridor:{ref}",
                                 f"barrier {name}: {ref} has pads inside the moat corridor {bar['rect']} and isn't one of its allowed parts",
                                 "error"))
        metrics["barriers"][name] = {"gap_mm": gap, "min_gap_mm": None if min_gap is math.inf else round(min_gap, 4),
                                     "measured_to_mm": reach,
                                     "violations": len(worst), "side_a_items": len(a_items), "in_corridor": crowd}
    return metrics, findings
