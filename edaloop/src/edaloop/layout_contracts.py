"""Opt-in PCB layout contracts. All coordinates and lengths are in millimetres."""
from __future__ import annotations

import math
from collections import defaultdict
from itertools import combinations, pairwise

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import linemerge, unary_union

from .copper_hygiene import zone_fills
from .geometry import point_rect
from .pcbfile import _children


def _routes(groups, pads, cfg):
    pitch = float(cfg["grid_mm"])
    ox, oy = cfg.get("origin_mm", [0, 0])
    if not math.isfinite(pitch) or pitch <= 0:
        raise ValueError("grid_mm must be positive")
    for net in sorted(set(cfg["nets"]) - {net for net, _ in groups}):
        yield "route_missing", f"{net} has no straight track geometry to check"
    anchors = {(p["net"], p["x"], p["y"]) for p in pads.values()}
    arc_anchors_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for _an, _ax, _ay in cfg.get("arc_anchors", ()):
        arc_anchors_by_net[_an].append((float(_ax), float(_ay)))
    for (net, layer), tracks in groups.items():
        if net not in cfg["nets"]:
            continue
        off_grid = set()
        net_arc_pts = arc_anchors_by_net.get(net, ())
        for t in tracks:
            dx, dy = t.end[0] - t.start[0], t.end[1] - t.start[1]
            angle = math.degrees(math.atan2(dy, dx))
            if abs(math.remainder(angle, 45)) > cfg.get("angle_tolerance_deg", 1):
                yield "non_octilinear_angle", f"{net} on {layer} at {t.start} runs at {angle:.2f} degrees"
            for x, y in (t.start, t.end):
                if (net, x, y) in anchors:
                    continue
                if net_arc_pts and any(math.hypot(x - ax, y - ay) <= 1e-3 for ax, ay in net_arc_pts):
                    continue
                if max(abs(math.remainder(x-ox, pitch)), abs(math.remainder(y-oy, pitch))) > 1e-6:
                    off_grid.add((x, y))
        for point in sorted(off_grid):
            yield "off_grid", f"{net} on {layer} at {point} misses the {pitch:g} mm grid"
        if net in cfg.get("tuned_nets", []):
            continue
        merged = linemerge([(t.start, t.end) for t in tracks])
        for line in getattr(merged, "geoms", [merged]):
            turns = []
            for a, b in pairwise(line.coords):
                if math.dist(a, b) >= cfg.get("short_mm", 0.635):
                    turns.clear()
                    continue
                angle = round(math.degrees(math.atan2(b[1]-a[1], b[0]-a[0])) / 45) % 8
                turns.append(angle)
                if len(turns) >= 4 and turns[-4:-2] == turns[-2:] and turns[-1] != turns[-2]:
                    yield "sawtooth_burst", f"{net} on {layer} has repeated short jogs near {b}"
                    break
    for name, direction in cfg.get("pad_exits", {}).items():
        pad = pads.get(name)
        if pad is None:
            yield "angled_pad_exit", f"Missing exit pad {name}"
            continue
        ux, uy = direction
        if (abs(ux), abs(uy)) not in ((1, 0), (0, 1)):
            raise ValueError(f"{name} requires an axial board-space unit vector")
        origin = (pad["x"], pad["y"])
        found = False
        for (net, layer), tracks in groups.items():
            if net != pad["net"] or layer not in pad["layers"]:
                continue
            for t in tracks:
                if origin not in (t.start, t.end):
                    continue
                found = True
                end = t.end if origin == t.start else t.start
                dx, dy = end[0] - origin[0], end[1] - origin[1]
                reach = abs(ux)*pad["hw"] + abs(uy)*pad["hh"] + t.width/2
                if abs(dx*uy - dy*ux) > 1e-6 or dx*ux + dy*uy < reach - 1e-6:
                    yield "angled_pad_exit", f"{name} on {layer} needs {reach:g} mm axial exit toward {direction}"
        if not found:
            yield "angled_pad_exit", f"{name} has no center-anchored escape"


def _parallel_loops(tracks, max_gap):
    """Two parallel rails with direct copper ties at both ends form a closed loop."""
    neighbors = defaultdict(set)
    for track in tracks:
        neighbors[track.start].add(track.end)
        neighbors[track.end].add(track.start)
    for a, b in combinations(tracks, 2):
        if not (neighbors[a.start] & {b.start, b.end} and neighbors[a.end] & {b.start, b.end}):
            continue
        if {a.start, a.end} & {b.start, b.end}:
            continue
        ax, ay = a.end[0]-a.start[0], a.end[1]-a.start[1]
        bx, by = b.end[0]-b.start[0], b.end[1]-b.start[1]
        if abs(ax*by - ay*bx) > 1e-8:
            continue
        separation = LineString([a.start, a.end]).distance(LineString([b.start, b.end]))
        if 0 < separation <= max_gap and min(math.hypot(ax, ay), math.hypot(bx, by)) > separation:
            yield a, b


def _junctions(tracks):
    """Count distinct legs, including a branch ending in the middle of a run."""
    from shapely import STRtree

    ends = defaultdict(set)
    lines = []
    for track in tracks:
        ends[track.start].add(track.end)
        ends[track.end].add(track.start)
        lines.append(LineString([track.start, track.end]))
    index = STRtree(lines)
    for point, neighbors in ends.items():
        for i in index.query(Point(point), predicate="intersects"):
            track = tracks[i]
            if point not in (track.start, track.end):
                neighbors.update((track.start, track.end))
        if len(neighbors) >= 3:
            yield point, neighbors


def junction_pours(board, rails):
    """Generate additive local reinforcement only on explicitly enabled power nets."""
    from shapely.geometry import box

    groups = defaultdict(list)
    for track in board.tracks:
        if track.kind == "segment" and rails.get(track.net, {}).get("auto_pour"):
            groups[track.net, track.layer].append(track)
    existing = defaultdict(list)
    for zone in zone_fills(board):
        for layer, pts in zone["fills"]:
            if len(pts) >= 3:
                existing[zone["net"], layer].append(Polygon(pts).buffer(0))
    for (net, layer), tracks in groups.items():
        spec = rails[net]
        settings = spec["auto_pour"]
        radius = float(spec["junction_radius_mm"])
        margin = float(settings["margin_mm"])
        clearance = float(settings["clearance_mm"])
        if not all(math.isfinite(v) and v > 0 for v in (radius, margin, clearance)):
            raise ValueError(f"invalid pour dimensions on {net}")
        plane = unary_union(existing[net, layer])
        regions = []
        for point, _ in _junctions(tracks):
            if list(point) in spec.get("thermal_relief_mm", []) or plane.covers(Point(point).buffer(radius)):
                continue
            x, y = point
            half = radius + margin
            regions.append(box(x-half, y-half, x+half, y+half))
        if not regions:
            continue
        merged = unary_union(regions)
        for polygon in getattr(merged, "geoms", [merged]):
            if polygon.interiors:
                raise ValueError(f"{net} reinforcement would surround an undeclared void")
            yield {"net": net, "layer": layer, "pts": list(polygon.exterior.coords)[:-1],
                   "solid": True, "clearance_mm": clearance, "priority": int(settings["priority"])}


def _power(board, groups, rails):
    for net in sorted(set(rails) - {net for net, _ in groups}):
        yield "power_unverified", f"{net} has no routed tracks for a junction audit"
    fills = defaultdict(list)
    for zone in zone_fills(board):
        if zone["net"] in rails:
            for layer, points in zone["fills"]:
                if len(points) >= 3:
                    fills[zone["net"], layer].append(Polygon(points).buffer(0))
    for (net, layer), tracks in groups.items():
        if net not in rails:
            continue
        spec = rails[net]
        plane = unary_union(fills[net, layer])
        if "parallel_gap_mm" in spec:
            for a, b in _parallel_loops(tracks, spec["parallel_gap_mm"]):
                yield "parallel_redundant_trace", f"{net} on {layer} has a parallel loop at {a.start} and {b.start}"
        edges = set()
        for t in tracks:
            key = tuple(sorted((t.start, t.end)))
            if key in edges:
                yield "redundant_trace", f"{net} duplicates copper on {layer} from {t.start} to {t.end}"
            edges.add(key)
            if t.width < spec["min_width_mm"] and not plane.covers(
                LineString(key).buffer(spec["min_width_mm"]/2, cap_style=2)
            ):
                yield "power_width", f"{net} on {layer} at {t.start} has only {t.width:g} mm trace width"
        for point, legs in _junctions(tracks):
            if list(point) in spec.get("thermal_relief_mm", []):
                continue
            if not plane.covers(Point(point).buffer(spec["junction_radius_mm"])):
                yield "multi_spoke_fanout", f"{net} on {layer} lacks solid fill at {point} across {len(legs)} legs"


def _ground(board, pads, specs):
    if not specs:
        return
    layers = board.copper_layers()
    planes = defaultdict(list)
    for zone in zone_fills(board):
        for layer, points in zone["fills"]:
            if len(points) >= 3:
                planes[zone["net"], layer].append(Polygon(points).buffer(0))
    for name, spec in specs.items():
        pad = pads.get(name)
        if not pad or pad["net"] != spec["net"]:
            yield "ground_pad", f"{name} must connect to {spec['net']}"
            continue
        sites = set()
        for via in board.tracks:
            if via.kind != "via" or via.net != pad["net"] or len(via.layers) != 2:
                continue
            if any(layer not in layers for layer in via.layers):
                continue
            lo, hi = sorted(layers.index(layer) for layer in via.layers)
            span = layers[lo:hi+1]
            if spec["reference_layer"] not in span or not set(pad["layers"]).intersection(span):
                continue
            if spec.get("require_fill", True):
                copper = planes[via.net, spec["reference_layer"]]
                if not any(poly.distance(Point(via.start)) < via.width/2 for poly in copper):
                    continue
            gap = point_rect(*via.start, pad) - via.width/2
            if "tangent_mm" in spec and abs(gap) > spec["tangent_mm"] + 1e-6:
                continue
            if math.dist(via.start, (pad["x"], pad["y"])) <= spec["max_mm"] + 1e-6:
                sites.add(via.start)
        if len(sites) < spec["count"]:
            yield "ground_vias", f"{name} has {len(sites)} of {spec['count']} required via sites to {spec['reference_layer']}"


def _protection(board, pads, groups, ports):
    """Require a direct port-to-clamp connection and match approved BOM ratings."""
    properties = {}
    for fp in _children(board.tree, "footprint"):
        fields = {p[1]: p[2] for p in _children(fp, "property") if len(p) >= 3}
        properties[fields.get("Reference")] = fields
    for name, spec in ports.items():
        port, signal, ground = (pads.get(key) for key in (name, spec["signal_pad"], spec["return_pad"]))
        ref = spec["signal_pad"].rsplit(".", 1)[0]
        if (not port or not signal or not ground or not port["net"] or port["net"] != signal["net"]
                or ground["net"] != spec["ground_net"] or ground["net"] == port["net"]
                or spec["return_pad"].rsplit(".", 1)[0] != ref):
            yield "port_esd_protection", f"{name} needs a signal and ground connection to {ref}"
            continue
        mpn = properties.get(ref, {}).get("MPN")
        rating = spec["ratings"].get(mpn)
        if (not rating or not 0 < rating["capacitance_pf"] <= spec["max_pf"]
                or not rating["vrwm_v"] > spec["bias_v"] or not rating.get("iec_61000_4_2")):
            yield "port_rating", f"{name} lacks qualifying protection data for {ref} ({mpn})"
        a, b = (port["x"], port["y"]), (signal["x"], signal["y"])
        path = LineString([a, b])
        connected = False
        for layer in set(port["layers"]) & set(signal["layers"]):
            tracks = groups.get((port["net"], layer), [])
            if not tracks:
                continue
            copper = unary_union([LineString([t.start, t.end]).buffer(t.width/2) for t in tracks])
            if copper.covers(path):
                connected = True
                break
        for other, pad in pads.items():
            if other in (name, spec["signal_pad"]) or pad["net"] != port["net"]:
                continue
            point = Point(pad["x"], pad["y"])
            if 0 < path.project(point) < path.length and path.distance(point) < 1e-6:
                connected = False
        if not connected or not 0 < path.length <= spec["max_mm"]:
            yield "port_path", f"{name} needs a direct run to {ref} within {spec['max_mm']} mm"


def _rf_corridors(board, pads, corridors):
    """Check both sides across component breaks along each declared straight run."""
    layers = board.copper_layers()
    for name, spec in corridors.items():
        start, end = spec["start_mm"], spec["end_mm"]
        axis = LineString([start, end])
        if not axis.length:
            raise ValueError(f"{name} requires a nonzero RF corridor")
        for pin in spec.get("shunts", []):
            pad = pads.get(pin)
            if not pad or spec["layer"] not in pad["layers"] or axis.distance(Point(pad["x"], pad["y"])) > spec["max_stub_mm"]:
                yield "bias_shunt_stub", f"{pin} misses the {name} RF spine by more than {spec['max_stub_mm']} mm"
        stops = {1: [0, axis.length], -1: [0, axis.length]}
        for via in board.tracks:
            if via.kind != "via" or via.net != spec["ground_net"] or len(via.layers) != 2:
                continue
            if any(layer not in layers for layer in via.layers):
                continue
            lo, hi = sorted(layers.index(layer) for layer in via.layers)
            if not {spec["layer"], spec["reference_layer"]} <= set(layers[lo:hi+1]):
                continue
            vx, vy = via.start
            lateral = ((end[0]-start[0])*(vy-start[1]) - (end[1]-start[1])*(vx-start[0])) / axis.length
            if 0 < abs(lateral) <= spec["band_mm"]:
                stops[1 if lateral > 0 else -1].append(axis.project(Point(via.start)))
        for side, positions in stops.items():
            gap, at = max((b-a, a) for a, b in pairwise(sorted(positions)))
            if gap > spec["max_gap_mm"] + 1e-6:
                yield "fence_gap", f"{name} side {side} has a {gap:g} mm gap starting at {at:g} mm"


def _inductor_pairs(pads, specs):
    """Use the two terminal centres as the axis of a declared unshielded winding."""
    for spec in specs:
        axes = []
        for ref in spec["refs"]:
            a, b = (pads.get(f"{ref}.{pin}") for pin in (1, 2))
            if not a or not b or (a["x"], a["y"]) == (b["x"], b["y"]):
                yield "inductor_unverified", f"{ref} needs distinct terminals 1 and 2"
                continue
            line = LineString([(a["x"], a["y"]), (b["x"], b["y"])])
            angle = math.degrees(math.atan2(b["y"]-a["y"], b["x"]-a["x"]))
            axes.append((ref, line, angle, set(a["layers"]) & set(b["layers"])))
        for (a, first, theta, top), (b, second, phi, bottom) in combinations(axes, 2):
            if not top.intersection(bottom) or abs(math.remainder(theta-phi-90, 180)) > spec.get("tolerance_deg", 5):
                continue
            for source, target in ((first, second), (second, first)):
                centre = target.centroid
                start, end = source.coords
                dx, dy = end[0]-start[0], end[1]-start[1]
                offset = abs(dx*(centre.y-start[1]) - dy*(centre.x-start[0])) / source.length
                if offset <= spec["axis_offset_mm"] and source.distance(centre) <= spec["reach_mm"]:
                    yield "inductor_t_coupling", f"{a} and {b} have perpendicular winding axes near a body midpoint"
                    break


def audit(board, rules):
    if not any(rules.get(k) for k in ("route_geometry", "power_copper", "ground_pads", "port_protection", "rf_corridors", "unshielded_inductors")):
        return
    pads = {}
    repeated = set()
    for pad in board.all_pads():
        name = pad["name"]
        if name in pads:
            repeated.add(name)
        pads[name] = pad
    referenced = set(rules.get("ground_pads", {})) | set(rules.get("route_geometry", {}).get("pad_exits", {}))
    for name, port in rules.get("port_protection", {}).items():
        referenced.update((name, port["signal_pad"], port["return_pad"]))
    for corridor in rules.get("rf_corridors", {}).values():
        referenced.update(corridor.get("shunts", []))
    for group in rules.get("unshielded_inductors", []):
        referenced.update(f"{ref}.{pin}" for ref in group["refs"] for pin in (1, 2))
    for name in sorted(repeated & referenced):
        yield "ambiguous_pad", f"{name} names multiple physical lands. Its location cannot be verified."
    groups = defaultdict(list)
    for track in board.tracks:
        if track.kind == "segment":
            groups[track.net, track.layer].append(track)
    if rules.get("route_geometry"):
        yield from _routes(groups, pads, rules["route_geometry"])
    if rules.get("power_copper"):
        yield from _power(board, groups, rules["power_copper"])
    yield from _ground(board, pads, rules.get("ground_pads", {}))
    yield from _protection(board, pads, groups, rules.get("port_protection", {}))
    yield from _rf_corridors(board, pads, rules.get("rf_corridors", {}))
    yield from _inductor_pairs(pads, rules.get("unshielded_inductors", []))


def audit_route_geometry(board, cfg: dict | None = None) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit routed tracks for octilinear angles, sawtooth bursts, `0.025 mm` grid alignment, and axial pad exits.

    Returns `(metrics, findings)` with finding IDs `route:non_octilinear_angle`, `route:sawtooth_burst`,
    `route:off_grid`, and `route:angled_pad_exit`.
    """
    c = dict(cfg or {})
    grid_mm = float(c.get("grid_mm", 0.025))
    origin_mm = list(c.get("origin_mm", [0.0, 0.0]))
    short_mm = float(c.get("short_mm", 0.635))
    angle_tol = float(c.get("angle_tolerance_deg", 1.0))
    ground_nets = set(c.get("ground_nets") or ("GND",))
    tuned_nets = list(c.get("tuned_nets") or ())
    sev = str(c.get("severity", "error"))

    pads: dict[str, dict] = {}
    by_ref: dict[str, list[dict]] = defaultdict(list)
    for pad in board.all_pads():
        pads[pad["name"]] = pad
        by_ref[pad["name"].rsplit(".", 1)[0]].append(pad)

    groups: dict[tuple[str, str], list] = defaultdict(list)
    routed_nets: set[str] = set()
    arc_anchors: list[tuple[str, float, float]] = []
    for track in board.tracks:
        if track.kind == "segment" and track.net:
            groups[track.net, track.layer].append(track)
            routed_nets.add(track.net)
        elif track.kind == "arc" and track.net:
            arc_anchors.append((track.net, track.start[0], track.start[1]))
            arc_anchors.append((track.net, track.end[0], track.end[1]))

    nets = list(c["nets"]) if c.get("nets") is not None else sorted(routed_nets - ground_nets)
    explicit_exits = dict(c.get("pad_exits") or {})

    spec = {
        "grid_mm": grid_mm,
        "origin_mm": origin_mm,
        "short_mm": short_mm,
        "angle_tolerance_deg": angle_tol,
        "nets": nets,
        "tuned_nets": tuned_nets,
        "pad_exits": explicit_exits,
        "arc_anchors": arc_anchors,
    }
    findings: list[tuple[str, str, str]] = []
    counts = defaultdict(int)
    for code, msg in _routes(groups, pads, spec):
        counts[code] += 1
        findings.append((f"route:{code}", msg, sev))

    if bool(c.get("auto_pad_exits", False)):
        min_aspect = float(c.get("pad_exit_min_aspect", 1.25))
        net_set = set(nets)
        for _ref, ref_pads in sorted(by_ref.items()):
            if len(ref_pads) < 2:
                continue
            cx = sum(p["x"] for p in ref_pads) / len(ref_pads)
            cy = sum(p["y"] for p in ref_pads) / len(ref_pads)
            for pad in ref_pads:
                name = pad["name"]
                if name in explicit_exits or pad["net"] not in net_set:
                    continue
                hw, hh = float(pad["hw"]), float(pad["hh"])
                if max(hw, hh) / max(min(hw, hh), 1e-6) < min_aspect:
                    continue
                vx, vy = pad["x"] - cx, pad["y"] - cy
                ux, uy = (1 if vx >= 0 else -1, 0) if hw >= hh else (0, 1 if vy >= 0 else -1)
                origin = (pad["x"], pad["y"])
                for (net, layer), tracks in groups.items():
                    if net != pad["net"] or layer not in pad["layers"]:
                        continue
                    for t in tracks:
                        if origin not in (t.start, t.end):
                            continue
                        end = t.end if origin == t.start else t.start
                        dx, dy = end[0] - origin[0], end[1] - origin[1]
                        reach = abs(ux) * hw + abs(uy) * hh + t.width / 2.0
                        if abs(dx * uy - dy * ux) > 1e-6 or dx * ux + dy * uy < reach - 1e-6:
                            counts["angled_pad_exit"] += 1
                            findings.append((
                                "route:angled_pad_exit",
                                f"{name} on {layer} exits off-axis or short of {reach:.3f} mm toward {(ux, uy)}",
                                sev,
                            ))
    metrics = {
        "nets_checked": len(nets),
        "grid_mm": grid_mm,
        "short_mm": short_mm,
        "non_octilinear_angle": counts["non_octilinear_angle"],
        "sawtooth_burst": counts["sawtooth_burst"],
        "off_grid": counts["off_grid"],
        "angled_pad_exit": counts["angled_pad_exit"],
    }
    return metrics, findings
