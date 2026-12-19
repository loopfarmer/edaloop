"""Copper slivers between same-net tracks: find them with a position, and fix them.

KiCad's DRC reports a copper sliver with no coordinates on some boards, which leaves a person bisecting
tracks and vias to find it. The shape behind it is almost always the same: two same-net tracks on one
layer that meet at an acute angle, so the copper between them (or the zone fill that can't reach into
the notch) narrows to a spike thinner than any feature the fab can make.

`find_slivers` names every such wedge with its vertex, angle and the length of the thin notch.
`merge_near_collinear` fixes the common case, where a short track doubles back along a longer one: it
splits the long track at the foot of the short one's far end and joins them with a perpendicular stub,
so no acute angle is left. A stub that leaves the old copper is only added if it clears every other net.

The limits (25 degrees, 0.40 mm offset, 0.12 mm clearance) are the ones that closed a 14-layer carrier
board's sliver with KiCad 10's DRC. They are settings, not measured fab limits.
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULTS = {
    "max_angle_deg": 25.0,      # wedges sharper than this are listed and the fixer works on them
    "sliver_angle_deg": 20.0,   # an open notch sharper than this is a sliver candidate (ASSUMED to be KiCad's default sliver angle)
    "min_sliver_width_mm": 0.08,  # notch narrower than this is a sliver (KiCad's default minimum sliver width)
    "max_offset_mm": 0.40,      # the fixer only moves copper this far
    "clearance_mm": 0.12,       # a stub that leaves old copper keeps this to other nets
    "end_margin_mm": 0.05,      # the foot must land this far inside the long track
}


def _key(pt) -> tuple[float, float]:
    return (round(float(pt[0]), 3), round(float(pt[1]), 3))


def point_seg(pt, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    ll = dx * dx + dy * dy
    t = 0.0 if ll < 1e-12 else max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / ll))
    return math.dist(pt, (a[0] + t * dx, a[1] + t * dy))


def _angle_deg(v1, v2) -> float:
    n1, n2 = math.hypot(*v1), math.hypot(*v2)
    if n1 < 1e-9 or n2 < 1e-9:
        return 180.0
    c = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(c))


def _norm(seg: dict) -> dict:
    return {"net": str(seg["net"]), "layer": str(seg["layer"]), "a": tuple(map(float, seg["a"])),
            "b": tuple(map(float, seg["b"])), "w": float(seg["w"])}


def find_slivers(segments: list[dict], cfg: dict | None = None) -> list[dict]:
    """Every acute same-net wedge: two tracks on one layer leaving a shared point less than `max_angle_deg` apart.

    `segments` are dicts with net, layer, a, b (end points in mm) and w (width). Each result names the net,
    layer, the vertex, the angle, and `notch_mm`: how far from the vertex the gap between the two tracks'
    edges stays narrower than `min_sliver_width_mm`. Exact overlaps (angle ~0, the same line) are not
    reported: they leave no notch.
    """
    c = {**DEFAULTS, **(cfg or {})}
    segs = [_norm(s) for s in segments]
    by_end: dict[tuple, list[tuple[int, tuple, tuple]]] = defaultdict(list)
    for i, s in enumerate(segs):
        if math.dist(s["a"], s["b"]) < 1e-6:
            continue
        by_end[(s["layer"], s["net"], _key(s["a"]))].append((i, s["a"], s["b"]))
        by_end[(s["layer"], s["net"], _key(s["b"]))].append((i, s["b"], s["a"]))
    found = []
    seen = set()
    for (layer, net, vk), legs in by_end.items():
        for x in range(len(legs)):
            for y in range(x + 1, len(legs)):
                (i, p, q), (j, p2, r) = legs[x], legs[y]
                if i == j:
                    continue
                ang = _angle_deg((q[0] - p[0], q[1] - p[1]), (r[0] - p2[0], r[1] - p2[1]))
                if ang < 0.5 or ang >= c["max_angle_deg"]:
                    continue
                w = 0.5 * (segs[i]["w"] + segs[j]["w"])
                half = math.radians(ang) / 2.0
                # The edges facing each other part at distance d from the vertex once 2 d sin(half) exceeds w;
                # the notch stays thinner than min_sliver_width_mm until 2 d sin(half) = w + min_sliver_width_mm.
                notch = (w + c["min_sliver_width_mm"]) / (2.0 * math.sin(half)) - w / (2.0 * math.sin(half))
                key = (layer, net, vk, tuple(sorted((i, j))))
                if key in seen:
                    continue
                seen.add(key)
                found.append({"net": net, "layer": layer, "at": vk, "angle_deg": round(ang, 2),
                              "notch_mm": round(notch, 3), "segments": sorted((i, j))})
    # T-joins: an end point that lands inside another same-net track at an acute angle.
    for i, s in enumerate(segs):
        for end, other in ((s["a"], s["b"]), (s["b"], s["a"])):
            for j, t in enumerate(segs):
                if i == j or t["net"] != s["net"] or t["layer"] != s["layer"]:
                    continue
                if _key(end) in (_key(t["a"]), _key(t["b"])) or point_seg(end, t["a"], t["b"]) > 1e-3:
                    continue
                v = (other[0] - end[0], other[1] - end[1])
                ang = min(_angle_deg(v, (t["a"][0] - end[0], t["a"][1] - end[1])),
                          _angle_deg(v, (t["b"][0] - end[0], t["b"][1] - end[1])))
                if 0.5 <= ang < c["max_angle_deg"]:
                    half = math.radians(ang) / 2.0
                    found.append({"net": s["net"], "layer": s["layer"], "at": _key(end), "angle_deg": round(ang, 2),
                                  "notch_mm": round(c["min_sliver_width_mm"] / (2.0 * math.sin(half)), 3),
                                  "segments": sorted((i, j)), "t_join": True})
    return found


def _clear(stub_a, stub_b, w, net, layer, segs, pads, vias, clearance) -> bool:
    samples = [(stub_a[0] + (stub_b[0] - stub_a[0]) * k / 8.0, stub_a[1] + (stub_b[1] - stub_a[1]) * k / 8.0) for k in range(9)]
    for s in segs:
        if s["net"] == net or s["layer"] != layer:
            continue
        if min(point_seg(pt, s["a"], s["b"]) for pt in samples) < (w + s["w"]) * 0.5 + clearance:
            return False
    for pd in pads or ():
        if pd.get("net") == net or (pd.get("layers") and layer not in pd["layers"] and "*.Cu" not in pd["layers"]):
            continue
        for x, y in samples:
            dx = max(abs(x - pd["x"]) - pd["hw"], 0.0)
            dy = max(abs(y - pd["y"]) - pd["hh"], 0.0)
            if math.hypot(dx, dy) < w * 0.5 + clearance:
                return False
    for v in vias or ():
        if v.get("net") == net:
            continue
        if point_seg((v["x"], v["y"]), stub_a, stub_b) < float(v.get("r", 0.3)) + w * 0.5 + clearance:
            return False
    return True


def _corner_used(pt, net, layer, segs, pads, vias) -> bool:
    k = _key(pt)
    if any(s["net"] == net and s["layer"] == layer and k in (_key(s["a"]), _key(s["b"])) for s in segs):
        return True
    if any(v.get("net") == net and _key((v["x"], v["y"])) == k for v in vias or ()):
        return True
    return any(pd.get("net") == net and (not pd.get("layers") or layer in pd["layers"] or "*.Cu" in pd["layers"])
               and abs(pt[0] - pd["x"]) <= pd["hw"] + 1e-3 and abs(pt[1] - pd["y"]) <= pd["hh"] + 1e-3
               for pd in pads or ())


def merge_near_collinear(segments: list[dict], pads: list[dict] | None = None, vias: list[dict] | None = None,
                         cfg: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Replace each short same-net track that doubles back along a longer one with a perpendicular stub.

    Returns the new segment list and one change record per fix (net, layer, vertex, foot, offset). A wedge
    is left alone when the stub would come closer than `clearance_mm` to another net's track, pad or via,
    or when its far end sits more than `max_offset_mm` off the long track. Pads are dicts with x, y, hw,
    hh, net and layers; vias have x, y, r and net.
    """
    c = {**DEFAULTS, **(cfg or {})}
    segs = [_norm(s) for s in segments]
    changes: list[dict] = []
    cos_lim = math.cos(math.radians(c["max_angle_deg"]))
    progress = True
    while progress:
        progress = False
        ends: dict[tuple, list[int]] = defaultdict(list)
        for i, s in enumerate(segs):
            ends[(s["layer"], s["net"], _key(s["a"]))].append(i)
            ends[(s["layer"], s["net"], _key(s["b"]))].append(i)
        for (layer, net, pk), idxs in ends.items():
            hit = None
            for ia in idxs:
                for ib in idxs:
                    if ia >= ib:
                        continue
                    cand = []
                    for ii in (ia, ib):
                        s = segs[ii]
                        near, far = (s["a"], s["b"]) if _key(s["a"]) == pk else (s["b"], s["a"])
                        cand.append((ii, near, far, math.dist(near, far), s["w"]))
                    (i_s, _p_s, q_s, l_s, w_s), (i_l, p_l, r_l, l_l, w_l) = sorted(cand, key=lambda t: t[3])
                    if l_s < 1e-3 or l_l < 1e-3 or w_s > w_l + 1e-6:
                        continue
                    ux, uy = (r_l[0] - p_l[0]) / l_l, (r_l[1] - p_l[1]) / l_l
                    t_p = (q_s[0] - p_l[0]) * ux + (q_s[1] - p_l[1]) * uy
                    if not (c["end_margin_mm"] < t_p < l_l - c["end_margin_mm"]) or t_p / l_s < cos_lim:
                        continue
                    foot = (round(p_l[0] + ux * t_p, 4), round(p_l[1] + uy * t_p, 4))
                    off = math.dist(q_s, foot)
                    if off < 1e-3 or off > c["max_offset_mm"]:
                        continue
                    if off > w_l * 0.5 and not _clear(q_s, foot, w_s, net, layer, segs, pads, vias, c["clearance_mm"]):
                        continue
                    hit = (i_s, i_l, p_l, q_s, r_l, foot, w_s, w_l, off)
                    break
                if hit:
                    break
            if not hit:
                continue
            i_s, i_l, p_l, q_s, r_l, foot, w_s, w_l, off = hit
            for ii in sorted((i_s, i_l), reverse=True):
                segs.pop(ii)
            # A corner that only turned a backtrack would leave the corner-to-foot piece dangling.
            if _corner_used(p_l, net, layer, segs, pads, vias):
                segs.append({"net": net, "layer": layer, "a": p_l, "b": foot, "w": w_l})
            segs.append({"net": net, "layer": layer, "a": foot, "b": r_l, "w": w_l})
            segs.append({"net": net, "layer": layer, "a": q_s, "b": foot, "w": w_s})
            changes.append({"net": net, "layer": layer, "vertex": pk, "foot": foot, "offset_mm": round(off, 4)})
            progress = True
            break
    return segs, changes


def board_segments(board) -> list[dict]:
    """The straight tracks of an `edaloop.pcbfile.Board` in the form these functions take."""
    return [{"net": t.net, "layer": t.layer, "a": t.start, "b": t.end, "w": t.width}
            for t in board.tracks if t.kind == "segment"]


def board_vias(board) -> list[dict]:
    return [{"x": t.start[0], "y": t.start[1], "r": t.width / 2.0, "net": t.net} for t in board.tracks if t.kind == "via"]


def zone_fills(board) -> list[dict]:
    """Each zone's filled polygons (what KiCad last poured) and outline, by net and layer."""
    from .pcbfile import _child, _children, _val
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    out = []
    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] == "zone") or _child(node, "keepout") is not None:
            continue
        net = str(_val(node, "net_name") or numbered.get(_val(node, "net", ""), _val(node, "net", "")) or "")
        lyrs_node = _child(node, "layers")
        layers = [str(x) for x in lyrs_node[1:]] if lyrs_node else ([str(_val(node, "layer"))] if _val(node, "layer") else [])
        poly = _child(node, "polygon")
        pts = _child(poly, "pts") if poly else None
        outline = [(float(q[1]), float(q[2])) for q in (pts or [])[1:] if isinstance(q, list) and q[0] == "xy"]
        fills = []
        for fp in _children(node, "filled_polygon"):
            fpts = _child(fp, "pts")
            lyr = str(_val(fp, "layer", layers[0] if layers else ""))
            fills.append((lyr, [(float(q[1]), float(q[2])) for q in (fpts or [])[1:] if isinstance(q, list) and q[0] == "xy"]))
        out.append({"net": net, "layers": layers, "outline": outline, "fills": fills})
    return out


def _inside(pt, poly) -> bool:
    x, y, inside = pt[0], pt[1], False
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _acute_tips(pts: list[tuple[float, float]], max_deg: float) -> list[tuple[float, float]]:
    """Convex corners of a polygon sharper than `max_deg`: the spikes a copper sliver is made of."""
    n = len(pts)
    if n < 3:
        return []
    area = sum(pts[k][0] * pts[(k + 1) % n][1] - pts[(k + 1) % n][0] * pts[k][1] for k in range(n))
    out = []
    for k in range(n):
        a, v, b = pts[k - 1], pts[k], pts[(k + 1) % n]
        e1, e2 = (a[0] - v[0], a[1] - v[1]), (b[0] - v[0], b[1] - v[1])
        if _angle_deg(e1, e2) >= max_deg:
            continue
        turn = (v[0] - a[0]) * (b[1] - v[1]) - (v[1] - a[1]) * (b[0] - v[0])
        if turn * area > 0:          # turning the same way as the outline: a convex corner of copper
            out.append(v)
    return out


def _in_sector(pt, v, d1, d2, ang_deg, radius) -> bool:
    r = math.dist(pt, v)
    if r < 1e-6 or r > radius:
        return False
    u = (pt[0] - v[0], pt[1] - v[1])
    return _angle_deg(u, d1) <= ang_deg + 1e-6 and _angle_deg(u, d2) <= ang_deg + 1e-6


def _open_mm(segs: list[dict], w: dict) -> float:
    """How far the two legs' facing edges part at the shorter leg's far end (negative: they still overlap)."""
    i, j = w["segments"]
    v = w["at"]

    def far(s):
        return s["b"] if _key(s["a"]) == v else s["a"]
    if w.get("t_join"):
        s_i, s_j = segs[i], segs[j]
        end = s_i["a"] if point_seg(s_i["a"], s_j["a"], s_j["b"]) < 1e-3 else s_i["b"]
        other = s_i["b"] if end is s_i["a"] else s_i["a"]
        return point_seg(other, s_j["a"], s_j["b"]) - 0.5 * (s_i["w"] + s_j["w"])
    (fa, wa), (fb, wb) = sorted([(far(segs[i]), segs[i]["w"]), (far(segs[j]), segs[j]["w"])], key=lambda t: math.dist(v, t[0]))
    return point_seg(fa, v, fb) - 0.5 * (wa + wb)


def kicad_sliver_layers(drc_report: dict | None) -> dict[str, int]:
    """Layers KiCad's DRC names in its copper_sliver violations, with how many on each."""
    out: dict[str, int] = {}
    for v in (drc_report or {}).get("violations") or ():
        if v.get("type") != "copper_sliver":
            continue
        desc = str(v.get("description", ""))
        layer = desc[desc.rfind("(") + 1:desc.rfind(")")] if "(" in desc else "?"
        out[layer] = out.get(layer, 0) + 1
    return out


def classify(board, cfg: dict | None = None) -> list[dict]:
    """Each same-net wedge on the board, once per vertex, with what makes it a sliver or not.

    `kind` is
      - `sliver` when another net's poured copper has a convex corner sharper than `sliver_angle_deg` inside the
        notch: a spike of fill;
      - `candidate` when the notch opens (the legs' edges part) at under `sliver_angle_deg`. KiCad flagged
        such a wedge on a carrier board and passed others of the same shape, so this is a likely place, not a
        verdict;
      - `unfilled` when another net's zone covers the vertex but holds no fill there to read;
      - `wedge` otherwise: the legs overlap to their ends, or the angle is wide enough.
    """
    c = {**DEFAULTS, **(cfg or {})}
    segs = [_norm(x) for x in board_segments(board)]
    zones = zone_fills(board)
    out, seen = [], set()
    for w in find_slivers(segs, c):
        key = (w["net"], w["layer"], w["at"])
        if key in seen:
            continue
        seen.add(key)
        i, j = w["segments"]
        v = w["at"]

        def leg(s, v=v):
            far = s["b"] if _key(s["a"]) == v else s["a"]
            return (far[0] - v[0], far[1] - v[1]), math.dist(v, far)
        (d1, l1), (d2, l2) = leg(segs[i]), leg(segs[j])
        if w.get("t_join"):
            d2, l2 = d1, l1
        half = math.radians(max(w["angle_deg"], 0.5)) / 2.0
        width = 0.5 * (segs[i]["w"] + segs[j]["w"])
        radius = min((width + float(c.get("fill_reach_mm", 1.5))) / (2.0 * math.sin(half)), max(l1, l2))
        open_mm = _open_mm(segs, w)
        kind, tip, by = "wedge", None, ""
        for z in zones:
            if z["net"] == w["net"] or w["layer"] not in z["layers"]:
                continue
            for lyr, pts in z["fills"]:
                if lyr != w["layer"]:
                    continue
                hit = next((q for q in _acute_tips(pts, c["sliver_angle_deg"])
                            if _in_sector(q, v, d1, d2, w["angle_deg"], radius)), None)
                if hit:
                    kind, tip, by = "sliver", hit, z["net"]
                    break
            if kind == "sliver":
                break
            if kind == "wedge" and not z["fills"] and len(z["outline"]) >= 3 and _inside(v, z["outline"]):
                kind, by = "unfilled", z["net"]
        if kind == "wedge" and open_mm > 1e-3 and w["angle_deg"] < c["sliver_angle_deg"]:
            kind = "candidate"
        out.append({**w, "kind": kind, "tip": tip, "zone_net": by, "open_mm": round(open_mm, 3)})
    return out


def audit(board, cfg: dict | None = None, drc_report: dict | None = None) -> tuple[dict, list[tuple]]:
    """Findings for copper slivers, each with its position so nobody has to bisect for it.

    Another net's fill reaching into an acute notch is an error. When KiCad's own DRC report is given and it
    names a sliver on a layer (KiCad 10 gives no position), the candidates on that layer are errors, ranked
    sharpest first; if there are none, that is an error too, so the layer still gets looked at. Candidates
    KiCad didn't flag, or with no report to compare, are warnings. A wedge under an unfilled zone is a
    warning to refill and re-run. A plain wedge is only counted, unless `report_bare_wedges` is set.
    """
    c = {**DEFAULTS, **(cfg or {})}
    rows = classify(board, c)
    kicad_layers = kicad_sliver_layers(drc_report)
    findings = []
    for s in sorted(rows, key=lambda r: r["angle_deg"]):
        x, y = s["at"]
        where = f"{s['net']} on {s['layer']}: tracks meet at {s['angle_deg']} deg at ({x:.3f}, {y:.3f}) mm"
        fix = "`edaloop fix-slivers` replaces a doubled-back track with a perpendicular stub"
        tag = f"{s['net']}:{s['layer']}:{x:.3f},{y:.3f}"
        if s["kind"] == "sliver":
            tx, ty = s["tip"]
            findings.append((f"copper_hygiene:sliver:{tag}", f"{where}, and {s['zone_net']} fill reaches into the notch "
                             f"with a tip at ({tx:.3f}, {ty:.3f}) mm. {fix}", str(c.get("severity", "error"))))
        elif s["kind"] == "candidate":
            flagged = s["layer"] in kicad_layers
            msg = (f"{where}; the edges part by {s['open_mm']} mm at the short leg's end, leaving an open acute notch. "
                   + ("KiCad reports a copper sliver on this layer without a position, and this is a likely place. "
                      if flagged else "") + fix)
            findings.append((f"copper_hygiene:candidate:{tag}", msg, "error" if flagged else "warning"))
        elif s["kind"] == "unfilled":
            findings.append((f"copper_hygiene:unfilled:{tag}",
                             f"{where}, inside an unfilled {s['zone_net']} zone. Refill the zones and run again", "warning"))
        elif c.get("report_bare_wedges"):
            findings.append((f"copper_hygiene:wedge:{tag}",
                             f"{where}; the notch stays under {c['min_sliver_width_mm']} mm for {s['notch_mm']} mm (acid trap)",
                             "warning"))
    for layer, n in sorted(kicad_layers.items()):
        if not any(r["layer"] == layer and r["kind"] in ("sliver", "candidate") for r in rows):
            on_layer = [r for r in rows if r["layer"] == layer]
            listed = "; ".join(f"{r['net']} {r['angle_deg']} deg at ({r['at'][0]:.3f}, {r['at'][1]:.3f})" for r in on_layer[:8])
            findings.append((f"copper_hygiene:kicad_unlocated:{layer}",
                             f"KiCad reports {n} copper sliver(s) on {layer} and no same-net wedge there has an open notch. "
                             + (f"Wedges on that layer: {listed}" if listed else "There are no same-net wedges on that layer: "
                                "look at pads and vias of one net touching at a shallow angle"), "error"))
    counts = {k: sum(1 for r in rows if r["kind"] == k) for k in ("sliver", "candidate", "unfilled", "wedge")}
    positions = [{"net": r["net"], "layer": r["layer"], "at": list(r["at"]), "angle_deg": r["angle_deg"],
                  "open_mm": r["open_mm"], "kind": r["kind"]} for r in rows]

    # Extended copper hygiene checks: multi-spoke power fanouts, parallel redundant traces, and inner switch-node copper.
    power_nets = list(c.get("power_nets") or ())
    switch_nets = list(c.get("switch_nets") or ())
    if c.get("auto_detect_switch_nets"):
        import re as _re
        sw_re = _re.compile(r"(?:^|[/_-])SW(?:$|[\d_/-])", _re.I)
        all_nets = {t.net for t in board.tracks if t.net} | {z["net"] for z in zone_fills(board) if z["net"]}
        switch_nets = sorted(set(switch_nets) | {n for n in all_nets if sw_re.search(n)})

    multi_spokes: list[dict] = []
    parallel_loops: list[dict] = []
    inner_switch: list[dict] = []
    if power_nets:
        multi_spokes = find_multi_spoke_fanouts(
            board, power_nets,
            junction_radius_mm=float(c.get("multi_spoke_radius_mm", 0.5)),
            thermal_relief_mm=c.get("thermal_relief_mm") or (),
        )
        for ms in multi_spokes:
            findings.append((
                "copper:multi_spoke_fanout",
                f"{ms['net']} on {ms['layer']} has an uncovered {ms['legs']}-spoke junction at {ms['at']}; replace spoked traces with a copper pour",
                str(c.get("power_hygiene_severity", "error")),
            ))
        parallel_loops = find_parallel_redundant_traces(
            board, power_nets, max_gap_mm=float(c.get("parallel_gap_mm", 1.0)),
        )
        for pl in parallel_loops:
            findings.append((
                "copper:parallel_redundant_trace",
                f"{pl['net']} on {pl['layer']} has parallel redundant traces separated by {pl['gap_mm']:.3f} mm at {pl['a']} and {pl['b']}; merge into solid fill",
                str(c.get("power_hygiene_severity", "error")),
            ))
    if switch_nets:
        allowed_sw = tuple(c.get("switch_allowed_layers") or ("F.Cu",))
        inner_switch = find_inner_switch_nodes(board, switch_nets, allowed_layers=allowed_sw)
        for sw in inner_switch:
            findings.append((
                "copper:inner_switch_node",
                f"switch-node net {sw['net']} has {sw['kind']} copper on disallowed layer {sw['layer']} (allowed: {', '.join(allowed_sw)})",
                str(c.get("switch_node_severity", "error")),
            ))

    return {"slivers": counts["sliver"], "candidates": counts["candidate"], "unfilled": counts["unfilled"],
            "wedges": counts["wedge"], "kicad_sliver_layers": kicad_layers, "max_angle_deg": c["max_angle_deg"],
            "sliver_angle_deg": c["sliver_angle_deg"], "positions": positions[:200],
            "multi_spoke_fanouts": len(multi_spokes),
            "parallel_redundant_traces": len(parallel_loops),
            "inner_switch_nodes": len(inner_switch)}, findings


def find_multi_spoke_fanouts(
    board,
    power_nets: list[str] | set[str],
    *,
    junction_radius_mm: float = 0.5,
    thermal_relief_mm: list | tuple = (),
) -> list[dict]:
    """Find `>= 3`-spoke junctions on `power_nets` lacking covering filled copper zones."""
    from shapely import STRtree
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union

    targets = set(power_nets)
    if not targets:
        return []
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for t in board.tracks:
        if t.kind == "segment" and t.net in targets:
            groups[(t.net, t.layer)].append(t)
    fills: dict[tuple[str, str], list[Polygon]] = defaultdict(list)
    for z in zone_fills(board):
        if z["net"] in targets:
            for lyr, pts in z["fills"]:
                if len(pts) >= 3:
                    fills[(z["net"], lyr)].append(Polygon(pts).buffer(0))
    relief = {tuple(round(float(v), 4) for v in pt) for pt in thermal_relief_mm}
    hits: list[dict] = []
    for (net, layer), tracks in sorted(groups.items()):
        plane = unary_union(fills[(net, layer)]) if fills[(net, layer)] else Polygon()
        ends: dict[tuple[float, float], set[tuple[float, float]]] = defaultdict(set)
        lines = []
        for t in tracks:
            ends[t.start].add(t.end)
            ends[t.end].add(t.start)
            lines.append(LineString([t.start, t.end]))
        index = STRtree(lines) if lines else None
        for pt, nbrs in sorted(ends.items()):
            if index is not None:
                for i in index.query(Point(pt), predicate="intersects"):
                    t = tracks[i]
                    if pt not in (t.start, t.end):
                        nbrs.update((t.start, t.end))
            if len(nbrs) < 3:
                continue
            if (round(pt[0], 4), round(pt[1], 4)) in relief:
                continue
            if not plane.covers(Point(pt).buffer(junction_radius_mm)):
                hits.append({"net": net, "layer": layer, "at": pt, "legs": len(nbrs)})
    return hits


def find_parallel_redundant_traces(
    board,
    power_nets: list[str] | set[str],
    *,
    max_gap_mm: float = 1.0,
) -> list[dict]:
    """Find directly tied parallel redundant track pairs on `power_nets` (closed loops better replaced by fill)."""
    from itertools import combinations

    from shapely.geometry import LineString

    targets = set(power_nets)
    if not targets:
        return []
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for t in board.tracks:
        if t.kind == "segment" and t.net in targets:
            groups[(t.net, t.layer)].append(t)
    hits: list[dict] = []
    for (net, layer), tracks in sorted(groups.items()):
        nbrs: dict[tuple[float, float], set[tuple[float, float]]] = defaultdict(set)
        for t in tracks:
            nbrs[t.start].add(t.end)
            nbrs[t.end].add(t.start)
        for a, b in combinations(tracks, 2):
            if not (nbrs[a.start] & {b.start, b.end} and nbrs[a.end] & {b.start, b.end}):
                continue
            if {a.start, a.end} & {b.start, b.end}:
                continue
            ax, ay = a.end[0] - a.start[0], a.end[1] - a.start[1]
            bx, by = b.end[0] - b.start[0], b.end[1] - b.start[1]
            if abs(ax * by - ay * bx) > 1e-8:
                continue
            sep = LineString([a.start, a.end]).distance(LineString([b.start, b.end]))
            if 0 < sep <= max_gap_mm and min(math.hypot(ax, ay), math.hypot(bx, by)) > sep:
                hits.append({"net": net, "layer": layer, "a": a.start, "b": b.start, "gap_mm": round(sep, 4)})
    return hits


def find_inner_switch_nodes(
    board,
    switch_nets: list[str] | set[str],
    *,
    allowed_layers: tuple[str, ...] | set[str] = ("F.Cu",),
) -> list[dict]:
    """Audit switch-node nets for copper (`segment`, `arc`, `zone`, or `via` transitioning off `allowed_layers`)."""
    targets = set(switch_nets)
    if not targets:
        return []
    allowed = set(allowed_layers)
    hits: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for t in board.tracks:
        if t.net not in targets:
            continue
        if t.kind in ("segment", "arc") and t.layer not in allowed:
            key = (t.net, t.layer, t.kind)
            if key not in seen:
                seen.add(key)
                hits.append({"net": t.net, "layer": t.layer, "kind": t.kind, "at": t.start})
        elif t.kind == "via":
            bad_lyrs = [l for l in (t.layers or (t.layer,)) if l and l not in allowed]
            if bad_lyrs:
                key = (t.net, bad_lyrs[0], "via")
                if key not in seen:
                    seen.add(key)
                    hits.append({"net": t.net, "layer": bad_lyrs[0], "kind": "via", "at": t.start})
    for z in zone_fills(board):
        if z["net"] not in targets:
            continue
        bad_zone_lyrs = {lyr for lyr in z["layers"] if lyr not in allowed} | {lyr for lyr, pts in z["fills"] if pts and lyr not in allowed}
        for lyr in sorted(bad_zone_lyrs):
            key = (z["net"], lyr, "zone")
            if key not in seen:
                seen.add(key)
                hits.append({"net": z["net"], "layer": lyr, "kind": "zone"})
    return hits


def fix_board(src: Path, dst: Path | None = None, cfg: dict | None = None) -> dict:
    """Apply `merge_near_collinear` to a board file and write the result (to `dst`, or in place)."""
    from .pcbfile import Board, BoardEditor
    board = Board(src)
    before = board_segments(board)
    new, changes = merge_near_collinear(before, board.all_pads(), board_vias(board), cfg)
    if not changes:
        if dst and Path(dst) != Path(src):
            Path(dst).write_text(Path(src).read_text())
        return {"changed": 0, "changes": [], "out": str(dst or src)}
    old_keys = {_seg_key(s) for s in before}
    new_keys = {_seg_key(s) for s in new}
    ed = BoardEditor(src)
    ed.remove_segments([s for s in before if _seg_key(s) not in new_keys])
    ed.add_segments([{"start": s["a"], "end": s["b"], "width": s["w"], "layer": s["layer"], "net": s["net"]}
                     for s in new if _seg_key(s) not in old_keys])
    out = ed.save(dst)
    return {"changed": len(changes), "changes": changes, "out": str(out),
            "slivers_left": sum(1 for r in classify(Board(out), cfg) if r["kind"] in ("sliver", "candidate"))}


def _seg_key(s: dict[str, Any]) -> tuple:
    a, b = (round(s["a"][0], 4), round(s["a"][1], 4)), (round(s["b"][0], 4), round(s["b"][1], 4))
    return (s["layer"], s["net"], round(float(s["w"]), 4), *sorted((a, b)))
