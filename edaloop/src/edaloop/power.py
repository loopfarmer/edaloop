"""Power nets as their own concern: voltage drop and heating on the copper actually laid.

DRC passes a 0.2 mm trace carrying an amp, since no rule knows the current. This
builds each rail's tracks and vias into a resistor network, drives it with the
stated load currents, and reports the drop at each load and the temperature rise
of each segment.

The rise uses IPC-2221's curve fit, which is a first-order, usually conservative
estimate for a single trace. It's a screen for routing, not a thermal simulation:
it ignores neighbouring heat sources and pours. A pour on the rail counts as
carrying current only if a track reaches it, so a rail fed mainly by a pour reads
pessimistic, and the result says so.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

COPPER_RHO_OHM_MM = 1.72e-5
COPPER_ALPHA = 0.00393
IPC_K_OUTER, IPC_K_INNER = 0.048, 0.024
PLATING_UM = 25.0
WELD_MM = 0.002
DEFAULT_CURRENT_MARGIN = 1.5


def ipc2221_rise_c(current_a: float, width_mm: float, thickness_um: float, outer: bool) -> float:
    """IPC-2221 temperature rise: I = k * dT^0.44 * A^0.725, with A in square mils."""
    if current_a <= 0:
        return 0.0
    area_mil2 = (width_mm / 0.0254) * (thickness_um / 25.4)
    k = IPC_K_OUTER if outer else IPC_K_INNER
    return (current_a / (k * area_mil2 ** 0.725)) ** (1 / 0.44)


def ipc2221_min_width_mm(current_a: float, rise_c: float, thickness_um: float, outer: bool) -> float:
    """The narrowest track that stays within a temperature rise."""
    if current_a <= 0:
        return 0.0
    k = IPC_K_OUTER if outer else IPC_K_INNER
    area_mil2 = (current_a / (k * rise_c ** 0.44)) ** (1 / 0.725)
    return area_mil2 / (thickness_um / 25.4) * 0.0254


def ipc2152_area_mil2(current_a: float, rise_c: float) -> float:
    """Cross-section (square mils) for `current_a` at `rise_c`, from a curve fit to IPC-2152's baseline chart.

    ESTIMATE: A = (117.555 dT^-0.913 + 1.15) I^(0.84 dT^-0.018 + 1.159), the fit common track calculators use for the
    baseline (internal, no plane) chart. It has not been compared against the standard's chart here. IPC-2152 doesn't
    split inner and outer layers the way IPC-2221 does; its baseline is the conservative case for both.
    """
    if current_a <= 0:
        return 0.0
    dt = max(float(rise_c), 0.1)
    return (117.555 * dt ** -0.913 + 1.15) * current_a ** (0.84 * dt ** -0.018 + 1.159)


def ipc2152_min_width_mm(current_a: float, rise_c: float, thickness_um: float) -> float:
    """The narrowest track (mm) that stays within `rise_c` by the IPC-2152 baseline fit (an ESTIMATE, see above)."""
    if current_a <= 0:
        return 0.0
    return ipc2152_area_mil2(current_a, rise_c) / (thickness_um / 25.4) * 0.0254


def ipc2152_rise_c(current_a: float, width_mm: float, thickness_um: float) -> float:
    """Temperature rise by the IPC-2152 baseline fit, solved for dT by bisection (the fit isn't invertible in closed form)."""
    if current_a <= 0:
        return 0.0
    area = (width_mm / 0.0254) * (thickness_um / 25.4)
    lo, hi = 0.01, 500.0
    if ipc2152_area_mil2(current_a, hi) > area:
        return hi
    for _ in range(80):
        mid = math.sqrt(lo * hi)
        if ipc2152_area_mil2(current_a, mid) > area:
            lo = mid
        else:
            hi = mid
    return hi


def track_min_width_mm(current_a: float, rise_c: float, thickness_um: float, outer: bool, method: str = "ipc2221") -> float:
    """Minimum track width by the named method: `ipc2221` (default, conservative on inner layers) or `ipc2152`."""
    if method == "ipc2152":
        return ipc2152_min_width_mm(current_a, rise_c, thickness_um)
    return ipc2221_min_width_mm(current_a, rise_c, thickness_um, outer)


def track_rise_c(current_a: float, width_mm: float, thickness_um: float, outer: bool, method: str = "ipc2221") -> float:
    """Temperature rise of a track by the named method: `ipc2221` (default) or `ipc2152`."""
    if method == "ipc2152":
        return ipc2152_rise_c(current_a, width_mm, thickness_um)
    return ipc2221_rise_c(current_a, width_mm, thickness_um, outer)


def ir_drop_min_width_mm(current_a: float, length_mm: float, max_drop_mv: float, thickness_um: float) -> float:
    """Minimum trace width (mm) so resistance rho * L / (W * t) drops at most `max_drop_mv` at `current_a`."""
    if current_a <= 0 or length_mm <= 0 or max_drop_mv <= 0 or thickness_um <= 0:
        return 0.0
    drop_v = max_drop_mv / 1000.0
    t_mm = thickness_um / 1000.0
    return (COPPER_RHO_OHM_MM * current_a * length_mm) / (drop_v * t_mm)


def via_ampacity_a(drill_mm: float = 0.254, rise_c: float = 10.0, plating_um: float = PLATING_UM) -> float:
    """Safe continuous current (A) for a plated through-hole via barrel using IPC-2221 inner/barrel cross-section."""
    plating_mm = plating_um / 1000.0
    area_mm2 = math.pi * ((drill_mm / 2.0 + plating_mm) ** 2 - (drill_mm / 2.0) ** 2)
    area_mil2 = area_mm2 / (0.0254 ** 2)
    return IPC_K_INNER * (rise_c ** 0.44) * (area_mil2 ** 0.725)


def min_power_vias(
    current_a: float,
    drill_mm: float = 0.254,
    rise_c: float = 10.0,
    current_margin: float = DEFAULT_CURRENT_MARGIN,
    plating_um: float = PLATING_UM,
) -> int:
    """Minimum number of parallel vias needed to carry `current_a * current_margin` within `rise_c`."""
    if current_a <= 0:
        return 1
    cap = via_ampacity_a(drill_mm=drill_mm, rise_c=rise_c, plating_um=plating_um)
    return max(1, math.ceil((current_a * current_margin) / max(cap, 1e-6)))


def recommended_rail_width_mm(
    current_a: float,
    thickness_um: float,
    outer: bool,
    max_rise_c: float = 10.0,
    max_drop_mv: float | None = None,
    est_length_mm: float | None = None,
    current_margin: float = DEFAULT_CURRENT_MARGIN,
    min_width_mm: float = 0.3,
    method: str = "ipc2221",
) -> float:
    """Recommended trace width (mm) combining thermal (IPC-2221, or the IPC-2152 fit) and IR-drop margins at `current_a * current_margin`."""
    design_a = max(0.0, float(current_a)) * max(1.0, float(current_margin))
    w_therm = track_min_width_mm(design_a, float(max_rise_c), float(thickness_um), outer, method)
    w_ir = 0.0
    if max_drop_mv is not None and est_length_mm is not None and float(max_drop_mv) > 0 and float(est_length_mm) > 0:
        w_ir = ir_drop_min_width_mm(design_a, float(est_length_mm), float(max_drop_mv), float(thickness_um))
    return round(max(float(min_width_mm), w_therm, w_ir), 3)


def via_resistance_ohm(drill_mm: float, height_mm: float) -> float:
    plating = PLATING_UM / 1000
    area = math.pi * ((drill_mm / 2 + plating) ** 2 - (drill_mm / 2) ** 2)
    return COPPER_RHO_OHM_MM * height_mm / area


def _joined_without(edges: list, k: int) -> bool:
    """Whether edge k's two ends are still joined with edge k left out."""
    a, b = edges[k][0], edges[k][1]
    adjacency: dict[int, list] = {}
    for i, (u, v, _, _) in enumerate(edges):
        if i != k:
            adjacency.setdefault(u, []).append(v)
            adjacency.setdefault(v, []).append(u)
    seen, stack = {a}, [a]
    while stack:
        for m in adjacency.get(stack.pop(), []):
            if m not in seen:
                seen.add(m)
                stack.append(m)
    return b in seen


@dataclass
class RailResult:
    net: str
    connected: bool
    unreached: list
    drops_mv: dict
    worst_drop_mv: float
    worst_rise_c: float
    worst_segment: dict | None
    min_width_mm: float
    total_a: float
    segments: int
    vias: int
    edge_vias: list = field(default_factory=list)    # vias joined to a pad only through copper over its edge
    worst_via_a: float = 0.0
    worst_via_rise_c: float = 0.0
    via_ampacity_ok: bool = True


def pad_layers(all_pads: list[dict], copper_layers: list[str]) -> dict[str, tuple]:
    """Each pad's copper layers, as solve_rail needs them. `*.Cu` is every copper layer: a through-hole pad joins copper on
    each one, so a supply that leaves its connector on an inner layer still reaches it."""
    out = {}
    for p in all_pads:
        layers = set()
        for lyr in p.get("layers") or []:
            layers |= set(copper_layers) if lyr == "*.Cu" else {lyr}
        out[p["name"]] = tuple(sorted(layers))
    return out


def solve_rail(net: str, tracks: list, pads: dict, source: str, loads: dict, *, thickness_um: dict,
               board_height_mm: float, outer_layers=("F.Cu", "B.Cu"), pad_layer_map: dict | None = None,
               method: str = "ipc2221") -> RailResult:
    """Solve one rail. pads: "REF.PIN" -> (x, y, half_w, half_h). loads: "REF.PIN" -> amps."""
    nodes: list[tuple] = []

    def node(x, y, layer):
        for i, (nx, ny, nl) in enumerate(nodes):
            if nl == layer and abs(nx - x) < WELD_MM and abs(ny - y) < WELD_MM:
                return i
        nodes.append((x, y, layer))
        return len(nodes) - 1

    from .pcbfile import Track

    edges = []                 # (a, b, resistance, segment or via_meta or None)
    segs: list[Track] = []
    for t in tracks:
        if t.kind == "via":
            continue
        if t.kind == "arc" and t.mid is not None:
            for a, b in t.to_chords(max_chord_mm=0.25):
                segs.append(Track("segment", t.net, t.layer, a, b, t.width, 0.0, t.locked, t.via_type, t.layers))
        else:
            segs.append(t)
    vias = [t for t in tracks if t.kind == "via"]
    layers = sorted({t.layer for t in segs})
    # A segment is split wherever another item lands on it, so tee junctions conduct.
    breaks: dict[int, list] = {i: [] for i in range(len(segs))}
    # A via's pad joins any track it touches, so a via landing beside a track still conducts.
    points = [(p[0], p[1], t.layer, 0.0) for t in segs for p in (t.start, t.end)]
    points += [(v.start[0], v.start[1], lyr, v.width / 2) for v in vias for lyr in layers]
    for i, s in enumerate(segs):
        ax, ay = s.start
        dx, dy = s.end[0] - ax, s.end[1] - ay
        length2 = dx * dx + dy * dy or 1e-12
        for px, py, lyr, radius in points:
            if lyr != s.layer:
                continue
            u = ((px - ax) * dx + (py - ay) * dy) / length2
            if 1e-6 < u < 1 - 1e-6 and math.hypot(ax + u * dx - px, ay + u * dy - py) < s.width / 2 + radius:
                breaks[i].append(u)
    for i, s in enumerate(segs):
        ax, ay = s.start
        dx, dy = s.end[0] - ax, s.end[1] - ay
        cuts = [0.0, *sorted(set(breaks[i])), 1.0]
        previous = node(ax, ay, s.layer)
        for u0, u1 in zip(cuts, cuts[1:]):
            here = node(ax + u1 * dx, ay + u1 * dy, s.layer)
            length = math.hypot(dx, dy) * (u1 - u0)
            t_um = thickness_um.get(s.layer, 35.0)
            area = s.width * t_um / 1000
            edges.append((previous, here, max(COPPER_RHO_OHM_MM * length / area, 1e-9), s))
            previous = here
    node_halfwidth: dict[int, float] = {}
    for a, b, _, seg in edges:
        if seg is not None:
            node_halfwidth[a] = max(node_halfwidth.get(a, 0.0), seg.width / 2)
            node_halfwidth[b] = max(node_halfwidth.get(b, 0.0), seg.width / 2)
    via_ends = []
    via_barrel_edges: list[tuple[int, int, float, float]] = []
    for v in vias:
        ends = [node(v.start[0], v.start[1], lyr) for lyr in layers]
        via_ends.append(ends)
        for i, (nx, ny, nl) in enumerate(list(nodes)):
            if nl in layers and i not in ends:
                reach = v.width / 2 + node_halfwidth.get(i, 0.0)
                if math.hypot(nx - v.start[0], ny - v.start[1]) <= reach:
                    edges.append((ends[layers.index(nl)], i, 1e-9, None))
        drill = v.drill or 0.2
        r = via_resistance_ohm(drill, board_height_mm)
        per_span_r = max(r / max(len(ends) - 1, 1), 1e-9)
        for a, b in zip(ends, ends[1:]):
            edges.append((a, b, per_span_r, None))
            via_barrel_edges.append((a, b, per_span_r, drill))
    # Copper touching a pad is joined through the pad, which is treated as a perfect conductor.
    def pad_layers(name):
        return (pad_layer_map or {}).get(name, ("F.Cu", "B.Cu"))

    pad_nodes: dict[str, int] = {}
    for name, (x, y, hw, hh) in pads.items():
        pad_nodes[name] = len(nodes)
        nodes.append((x, y, f"pad:{name}"))
        for i, (nx, ny, nl) in enumerate(nodes[:-1]):
            if not str(nl).startswith("pad:") and nl in pad_layers(name) and abs(nx - x) <= hw + WELD_MM and abs(ny - y) <= hh + WELD_MM:
                edges.append((pad_nodes[name], i, 1e-9, None))
    # A via whose ring overlaps a pad joins it, as KiCad counts it, though its centre is off the pad. The barrel reaches
    # every layer, so it joins at the via's end on one of the pad's layers if it has one there.
    edge_vias = []
    for v, ends in zip(vias, via_ends):
        vx, vy = v.start
        for name, (x, y, hw, hh) in pads.items():
            gap = math.hypot(max(abs(vx - x) - hw, 0.0), max(abs(vy - y) - hh, 0.0))
            if gap > v.width / 2 or not ends:
                continue
            on_pad = [e for e, lyr in zip(ends, layers) if lyr in pad_layers(name)]
            edges.append((pad_nodes[name], (on_pad or ends)[0], 1e-9, None))
            if abs(vx - x) > hw + WELD_MM or abs(vy - y) > hh + WELD_MM:
                edge_vias.append(({"pad": name, "via": [round(vx, 3), round(vy, 3)],
                                   "off_pad_mm": round(math.hypot(max(abs(vx - x) - hw, 0.0), max(abs(vy - y) - hh, 0.0)), 3)},
                                  len(edges) - 1))
    # Only a via that is the pad's sole joint counts: one whose ring merely grazes a pad a track already runs into
    # joins nothing the track doesn't, and is where a router leaves most vias.
    edge_vias = [info for info, k in edge_vias if not _joined_without(edges, k)]
    n = len(nodes)
    if source not in pad_nodes:
        raise ValueError(f"{net}: source {source} is not a pad on this net")
    for name in loads:
        if name not in pad_nodes:
            raise ValueError(f"{net}: load {name} is not a pad on this net")
    # Reachability from the source decides what can be solved.
    adjacency: dict[int, list] = {i: [] for i in range(n)}
    for a, b, _, _ in edges:
        adjacency[a].append(b)
        adjacency[b].append(a)
    seen, stack = {pad_nodes[source]}, [pad_nodes[source]]
    while stack:
        for nb in adjacency[stack.pop()]:
            if nb not in seen:
                seen.add(nb)
                stack.append(nb)
    unreached = [name for name in loads if pad_nodes[name] not in seen]
    index = {node_id: k for k, node_id in enumerate(sorted(seen - {pad_nodes[source]}))}
    G = np.zeros((len(index), len(index)))
    I = np.zeros(len(index))
    for a, b, r, _ in edges:
        if a not in seen or b not in seen:
            continue
        g = 1.0 / r
        if a in index:
            G[index[a], index[a]] += g
        if b in index:
            G[index[b], index[b]] += g
        if a in index and b in index:
            G[index[a], index[b]] -= g
            G[index[b], index[a]] -= g
    for name, amps in loads.items():
        if pad_nodes[name] in index:
            I[index[pad_nodes[name]]] += amps
    volts = np.linalg.solve(G, I) if len(index) else np.zeros(0)     # drop below the source

    def v(i):
        return float(volts[index[i]]) if i in index else 0.0
    worst_rise, worst_seg = 0.0, None
    for a, b, r, seg in edges:
        if seg is None or a not in seen or b not in seen:
            continue
        current = abs(v(a) - v(b)) / r
        t_um = thickness_um.get(seg.layer, 35.0)
        rise = track_rise_c(current, seg.width, t_um, seg.layer in outer_layers, method)
        if rise > worst_rise:
            worst_rise = rise
            worst_seg = {"layer": seg.layer, "width_mm": seg.width, "current_a": round(current, 3),
                         "start": seg.start, "end": seg.end}
    worst_via_a, worst_via_rise = 0.0, 0.0
    via_ok = True
    for a, b, vr, drill in via_barrel_edges:
        if a not in seen or b not in seen:
            continue
        va = abs(v(a) - v(b)) / vr
        if va > worst_via_a:
            worst_via_a = va
        cap10 = via_ampacity_a(drill_mm=drill, rise_c=10.0)
        v_area_mil2 = (math.pi * ((drill / 2.0 + PLATING_UM / 1000.0) ** 2 - (drill / 2.0) ** 2)) / (0.0254 ** 2)
        vrise = (va / (IPC_K_INNER * (v_area_mil2 ** 0.725))) ** (1.0 / 0.44) if va > 0 else 0.0
        worst_via_rise = max(worst_via_rise, vrise)
        if va > cap10:
            via_ok = False
    drops = {name: round(v(pad_nodes[name]) * 1000, 3) for name in loads if pad_nodes[name] in seen}
    return RailResult(net, not unreached, unreached, drops, max(drops.values(), default=0.0), round(worst_rise, 2),
                      worst_seg, min((s.width for s in segs), default=0.0), round(sum(loads.values()), 4),
                      len(segs), len(vias), edge_vias, round(worst_via_a, 3), round(worst_via_rise, 2), via_ok)


def plan_power_pours(
    board,
    rails: list[dict],
    layer: str = "In2.Cu",
    clearance_mm: float = 0.25,
    margin_mm: float = 0.6,
    current_margin: float = DEFAULT_CURRENT_MARGIN,
    max_rise_c: float = 10.0,
    pour_threshold_a: float = 1.0,
    outline: tuple[float, float, float, float] | None = None,
) -> dict:
    """Synthesize non-overlapping power pour zones and parallel pad stitching vias on `layer`."""
    from shapely.geometry import Polygon, box

    from .geometry import point_rect, point_seg

    all_pads = board.all_pads()
    by_net_pads: dict[str, list[dict]] = {}
    for p in all_pads:
        if p.get("net"):
            by_net_pads.setdefault(p["net"], []).append(p)

    if outline is None:
        xs = [p["x"] for p in all_pads] + [t.start[0] for t in board.tracks]
        ys = [p["y"] for p in all_pads] + [t.start[1] for t in board.tracks]
        if xs and ys:
            outline = (min(xs) - 1.0, min(ys) - 1.0, max(xs) + 1.0, max(ys) + 1.0)
        else:
            outline = (0.0, 0.0, 50.0, 50.0)
    ox0, oy0, ox1, oy1 = outline
    board_box = box(ox0 + 0.5, oy0 + 0.5, ox1 - 0.5, oy1 - 0.5)

    selected = []
    for r in rails:
        net = str(r.get("net") or "")
        if not net:
            continue
        total_a = sum(float(v) for v in (r.get("loads") or {}).values())
        if r.get("pour") is True or (r.get("pour") is not False and total_a >= pour_threshold_a):
            if by_net_pads.get(net):
                selected.append(r)

    if not selected:
        return {"zones": [], "vias": [], "poured_nets": []}

    raw_polys: dict[str, Polygon] = {}
    centroids: dict[str, tuple[float, float]] = {}
    for r in selected:
        net = str(r["net"])
        pads = by_net_pads[net]
        xs = [p["x"] for p in pads]
        ys = [p["y"] for p in pads]
        poly = box(min(xs) - margin_mm, min(ys) - margin_mm, max(xs) + margin_mm, max(ys) + margin_mm).intersection(board_box)
        raw_polys[net] = poly
        centroids[net] = (sum(xs) / len(xs), sum(ys) / len(ys))

    # Partition overlaps between poured rails via shifted Voronoi bisector half-planes with >= clearance_mm gap.
    half_gap = clearance_mm / 2.0 + 0.02
    span_clip = max(ox1 - ox0, oy1 - oy0, 50.0) * 2.0
    final_polys: dict[str, Polygon] = {}
    net_order = sorted(raw_polys)
    for net in net_order:
        poly = raw_polys[net]
        cx, cy = centroids[net]
        for other in net_order:
            if other == net:
                continue
            if not poly.intersects(raw_polys[other]):
                continue
            ocx, ocy = centroids[other]
            dx, dy = ocx - cx, ocy - cy
            d = math.hypot(dx, dy)
            if d < 1e-6:
                continue
            ux, uy = dx / d, dy / d
            mx, my = (cx + ocx) / 2.0 - ux * half_gap, (cy + ocy) / 2.0 - uy * half_gap
            nx, ny = -uy, ux
            # Keep half-plane on `net` side of bisector shifted by half_gap.
            pts = [
                (mx - ux * span_clip - nx * span_clip, my - uy * span_clip - ny * span_clip),
                (mx - nx * span_clip, my - ny * span_clip),
                (mx + nx * span_clip, my + ny * span_clip),
                (mx - ux * span_clip + nx * span_clip, my - uy * span_clip + ny * span_clip),
            ]
            poly = poly.intersection(Polygon(pts))
        if not poly.is_empty:
            final_polys[net] = poly

    zones: list[dict] = []
    vias: list[dict] = []
    poured_nets: list[str] = []
    existing_vias = [(t.start[0], t.start[1], t.width) for t in board.tracks if t.kind == "via"]
    segs = [t for t in board.tracks if t.kind != "via"]
    via_size, via_drill = 0.56, 0.254
    v_rad = via_size / 2.0

    def via_clear(vx: float, vy: float, net: str, own_pad: dict) -> bool:
        if not (ox0 + 0.5 <= vx <= ox1 - 0.5 and oy0 + 0.5 <= vy <= oy1 - 0.5):
            return False
        for ex, ey, es in existing_vias:
            if math.hypot(vx - ex, vy - ey) < v_rad + es / 2.0 + 0.2:
                return False
        for p in all_pads:
            if p is own_pad or p.get("net") == net:
                continue
            if point_rect(vx, vy, p) < v_rad + 0.18:
                return False
        for t in segs:
            if t.net != net and point_seg(vx, vy, t.start, t.end) < v_rad + t.width / 2.0 + 0.18:
                return False
        return True

    for r in selected:
        net = str(r["net"])
        poly = final_polys.get(net)
        if poly is None or poly.is_empty:
            continue
        geoms = [poly] if poly.geom_type == "Polygon" else [g for g in getattr(poly, "geoms", []) if g.geom_type == "Polygon"]
        largest = max(geoms, key=lambda g: g.area, default=None)
        if largest is None or largest.area < 0.25:
            continue
        coords = [[round(float(x), 3), round(float(y), 3)] for x, y in list(largest.exterior.coords)[:-1]]
        if len(coords) < 3:
            continue
        poured_nets.append(net)
        zones.append({
            "net": net,
            "layer": layer,
            "priority": int(r.get("pour_priority", 2)),
            "clearance_mm": clearance_mm,
            "min_thickness_mm": 0.2,
            "pts": coords,
        })
        # Place parallel stitching vias at source & load pads of this poured rail.
        pad_currents: dict[str, float] = {str(r["source"]): sum(float(v) for v in (r.get("loads") or {}).values())}
        for lpad, cur in (r.get("loads") or {}).items():
            pad_currents[str(lpad)] = max(pad_currents.get(str(lpad), 0.0), float(cur))
        for pad in by_net_pads.get(net, []):
            pname = pad["name"]
            cur_a = pad_currents.get(pname, 0.5)
            need_n = min_power_vias(cur_a, drill_mm=via_drill, rise_c=max_rise_c, current_margin=current_margin)
            placed_here = 0
            cands = [(pad["x"], pad["y"])] + [
                (pad["x"] + rad * math.cos(k * math.pi / 4.0), pad["y"] + rad * math.sin(k * math.pi / 4.0))
                for rad in (0.45, 0.75, 1.05, 1.35)
                for k in range(8)
            ]
            for cx, cy in cands:
                if placed_here >= need_n:
                    break
                vx, vy = round(cx, 3), round(cy, 3)
                if via_clear(vx, vy, net, pad):
                    vias.append({
                        "x": vx, "y": vy, "size": via_size, "drill": via_drill,
                        "net": net, "type": "through", "layers": ["F.Cu", "B.Cu"], "locked": True,
                    })
                    existing_vias.append((vx, vy, via_size))
                    placed_here += 1

    return {"zones": zones, "vias": vias, "poured_nets": poured_nets}

