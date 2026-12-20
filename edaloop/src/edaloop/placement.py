"""The placement critic: what a placed board will cost to route, read before anything is routed.

Every number here is an estimate from the pads alone, made in seconds, so that a placement can be judged (or a placer can
search) before a router spends an hour finding out. Four readings:

  rf_hops     each RF hop's shortest path on its own layer around every other pad, against its floor. A router can't beat
              the shortest path on the layer without a via, and an RF line shouldn't take one, so a hop already over its
              limit here will be over it after routing. Found on a 0.1 mm grid, then pulled straight between corners.
  escapes     a part's dedicated pins (a pin whose net goes only to one two-pad part, such as a decoupling or ACG cap):
              the straight escape from each pin to its part, and whether it crosses the IC's other pins or another
              escape. Caps out of pin order are a crossing, and a crossing is a via or a pin that doesn't route.
  rf_crossings  every other net's spanning tree against the RF lines. Each crossing is a layer change on both sides of
              an RF line; one beside a limiter puts supply or control copper in the ground the limiter is referenced to.
  congestion  RUDY (Spindler and Johannes, 2007): each routed net's half-perimeter wire spread over its bounding box,
              summed per tile and divided by the tile's track supply. RUDY reads low, since half-perimeter is the least
              wire a net can use, so a tile over 1 here is over for certain.

`critique` returns readings, findings and one `cost`, a single number a placement search can minimise.
"""
from __future__ import annotations

import fnmatch
import heapq
import math
import re
from dataclasses import dataclass, field

import numpy as np

from .scripts.kicad_pcb import Board

LIMITER = re.compile(r"^(RLM|VLM)-|limiter", re.I)

DEFAULTS = {
    "rf_layer": "F.Cu",             # the layer the RF lines are laid on
    "clearance_mm": 0.2,            # copper to copper
    "grid_mm": 0.1,                 # the search grid for an RF hop's path
    "neck_mm": 0.6,                 # within this of its own pad a line may neck down to clear a fine-pitch neighbour
    "window_mm": 3.0,               # how far past a hop's own pads its path may wander, before the window is doubled once
    "escape_width_mm": 0.15,        # the track a dedicated pin escapes with
    "min_ic_pads": 6,               # a part with at least this many pads has dedicated pins worth checking
    "limiter_band_mm": 1.5,         # a crossing this near a limiter's pads is in its ground
    "tile_mm": 2.0,                 # RUDY tile
    "track_pitch_mm": 0.4,          # track plus clearance, for a tile's supply
    "max_utilisation": 1.0,         # RUDY demand over supply before a tile is reported
    "ground_nets": ["GND"],         # nets the pours connect; never routed as tracks
    "search_cap": None,             # optional max heap pops per A* search (None = uncapped)
    "thermal_spacing_mm": 8.0,      # desired separation between hot dissipative parts
    "thermal_min_w": 0.25,          # minimum wattage for thermal crowding checks
    "decoupling_max_mm": 3.0,       # max distance from power decoupling cap to IC power pin
    "cost_weights": {
        "rf_excess_mm": 1.0,
        "escape": 5.0,
        "rf_crossing": 0.2,
        "limiter_crossing": 5.0,
        "overflow": 2.0,
        "hsi_length_mm": 0.5,
        "hsi_skew_mm": 3.0,
        "power_ir_mm_a": 1.0,
        "thermal_crowding": 2.0,
        "decoupling_mm": 1.5,
        "inductor_t_coupling": 4.0,
    },
}


@dataclass
class Critique:
    metrics: dict = field(default_factory=dict)
    findings: list = field(default_factory=list)      # (id, message, severity)
    hops: list = field(default_factory=list)
    cost: float = 0.0


# ----------------------------------------------------------------------------------------------- geometry

def _rect_distance(xs, ys, pad) -> np.ndarray:
    """Distance from each point to a pad's rotated rectangle, 0 inside. The same test as kicad_pcb.pt_rect, over arrays."""
    a = math.radians(pad.ang)
    dx, dy = xs - pad.x, ys - pad.y
    lx = dx * math.cos(a) - dy * math.sin(a)
    ly = dx * math.sin(a) + dy * math.cos(a)
    return np.hypot(np.maximum(np.abs(lx) - pad.hx, 0.0), np.maximum(np.abs(ly) - pad.hy, 0.0))


def _reach(pad) -> float:
    return math.hypot(pad.hx, pad.hy)


def _seg_distance(px, py, x1, y1, x2, y2):
    vx, vy = x2 - x1, y2 - y1
    L2 = vx * vx + vy * vy
    t = np.clip(((px - x1) * vx + (py - y1) * vy) / L2, 0.0, 1.0) if L2 > 1e-12 else 0.0
    return np.hypot(px - (x1 + t * vx), py - (y1 + t * vy))


def _cross(a, b, c, d) -> tuple | None:
    """The point where segments ab and cd cross, not counting a shared end."""
    r = (b[0] - a[0], b[1] - a[1])
    s = (d[0] - c[0], d[1] - c[1])
    den = r[0] * s[1] - r[1] * s[0]
    if abs(den) < 1e-12:
        return None
    t = ((c[0] - a[0]) * s[1] - (c[1] - a[1]) * s[0]) / den
    u = ((c[0] - a[0]) * r[1] - (c[1] - a[1]) * r[0]) / den
    eps = 1e-6
    if eps < t < 1 - eps and eps < u < 1 - eps:
        return (a[0] + t * r[0], a[1] + t * r[1])
    return None


def _mst_edges(points: list[tuple]) -> list[tuple]:
    if len(points) < 2:
        return []
    inside, out, edges = [0], list(range(1, len(points))), []
    while out:
        best = min(((math.dist(points[i], points[j]), i, j) for j in out for i in inside))
        edges.append((points[best[1]], points[best[2]]))
        inside.append(best[2])
        out.remove(best[2])
    return edges


# ----------------------------------------------------------------------------------------------- RF hops

class _Grid:
    """Free cells for one net's line on one layer, in a window."""

    def __init__(self, board, net, layer, half_w, window, cfg, own_pads, obstacles, laid=()):
        x0, y0, x1, y1 = window
        g = cfg["grid_mm"]
        self.g, self.x0, self.y0 = g, x0, y0
        self.nx, self.ny = int((x1 - x0) / g) + 1, int((y1 - y0) / g) + 1
        xs = x0 + g * np.arange(self.nx)
        ys = y0 + g * np.arange(self.ny)
        X, Y = np.meshgrid(xs, ys, indexing="ij")
        need_full = cfg["clearance_mm"] + half_w
        # Near its own pads a line may neck down to the pad's own width, as a router does to leave a fine-pitch pin.
        near_own = np.zeros_like(X, dtype=bool)
        for p in own_pads:
            near_own |= _rect_distance(X, Y, p) < cfg["neck_mm"]
        need = np.where(near_own, cfg["clearance_mm"], need_full)
        blocked = np.zeros_like(X, dtype=bool)
        for p in obstacles:
            if p.x + _reach(p) + need_full < x0 or p.x - _reach(p) - need_full > x1 or \
               p.y + _reach(p) + need_full < y0 or p.y - _reach(p) - need_full > y1:
                continue
            blocked |= _rect_distance(X, Y, p) < need
        for s in board.segs:
            if s["net"] == net or s["layer"] != layer or not s.get("locked"):
                continue
            blocked |= _seg_distance(X, Y, s["x1"], s["y1"], s["x2"], s["y2"]) < need + s["w"] / 2
        for v in board.vias:
            if v["net"] == net:
                continue
            blocked |= np.hypot(X - v["x"], Y - v["y"]) < need + v["d"] / 2
        # RF lines already estimated: another RF line can't run through them either.
        for (ax, ay), (bx, by), w in laid:
            if max(ax, bx) + need_full + w < x0 or min(ax, bx) - need_full - w > x1 or \
               max(ay, by) + need_full + w < y0 or min(ay, by) - need_full - w > y1:
                continue
            blocked |= _seg_distance(X, Y, ax, ay, bx, by) < need + w / 2
        # A line can always stand on its own pads.
        for p in own_pads:
            blocked &= ~(_rect_distance(X, Y, p) < 1e-9)
        self.free = ~blocked

    def cell(self, x, y):
        return (min(max(int(round((x - self.x0) / self.g)), 0), self.nx - 1),
                min(max(int(round((y - self.y0) / self.g)), 0), self.ny - 1))

    def xy(self, c):
        return (self.x0 + c[0] * self.g, self.y0 + c[1] * self.g)

    def line_free(self, a, b) -> bool:
        n = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
        for k in range(n + 1):
            t = k / n if n else 0
            if not self.free[int(round(a[0] + t * (b[0] - a[0]))), int(round(a[1] + t * (b[1] - a[1])))]:
                return False
        return True

    def path(self, start, goals, search_cap: int | None = None) -> list | None:
        """Octile A* from a start cell to any goal cell, then pulled straight between corners that can see each other."""
        goals = set(goals)
        if not goals:
            return None
        gl = list(goals)

        def h(c):
            return min(max(abs(c[0] - q[0]), abs(c[1] - q[1])) + (math.sqrt(2) - 1) * min(abs(c[0] - q[0]), abs(c[1] - q[1])) for q in gl[:8])
        dist = {start: 0.0}
        prev = {}
        heap = [(h(start), 0.0, start)]
        steps = [(1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
                 (1, 1, math.sqrt(2)), (1, -1, math.sqrt(2)), (-1, 1, math.sqrt(2)), (-1, -1, math.sqrt(2))]
        end = None
        pops = 0
        while heap:
            pops += 1
            if search_cap and pops > search_cap:
                return None
            _, d, c = heapq.heappop(heap)
            if d > dist.get(c, math.inf):
                continue
            if c in goals:
                end = c
                break
            for dx, dy, w in steps:
                n = (c[0] + dx, c[1] + dy)
                if not (0 <= n[0] < self.nx and 0 <= n[1] < self.ny) or not self.free[n]:
                    continue
                nd = d + w
                if nd < dist.get(n, math.inf):
                    dist[n], prev[n] = nd, c
                    heapq.heappush(heap, (nd + h(n), nd, n))
        if end is None:
            return None
        cells = [end]
        while cells[-1] != start:
            cells.append(prev[cells[-1]])
        cells.reverse()
        pulled = [cells[0]]
        i = 0
        while i < len(cells) - 1:
            j = len(cells) - 1
            while j > i + 1 and not self.line_free(cells[i], cells[j]):
                j -= 1
            pulled.append(cells[j])
            i = j
        return [self.xy(c) for c in pulled]


def _net_paths(board, net, rows, width, cfg, layer_pads, laid=()) -> dict:
    """One RF net's shortest copper: its first row entry to exit, each later row from its entry to its exit or to the
    copper already laid (a combining node is one tree, not five lines), and each remaining pad by its shortest stub."""
    layer = cfg["rf_layer"]
    ends = [(board.index.get(a), board.index.get(z), a, z) for a, z in rows]
    missing = [f"{a[0]}.{a[1]} / {z[0]}.{z[1]}" for pa, pz, a, z in ends if not pa or not pz]
    if missing:
        return {"net": net, "missing": missing[0]}
    own = board.net_pads(net)
    a0, z0 = rows[0]
    if not own:
        return {"net": net, "missing": f"{a0[0]}.{a0[1]} / {z0[0]}.{z0[1]}"}
    floor = board.floor(net, a0, z0)
    xs, ys = [p.x for p in own], [p.y for p in own]
    span = max(max(xs) - min(xs), max(ys) - min(ys))
    obstacles = [p for p in layer_pads if p.net != net]
    margin = max(cfg["window_mm"], 0.25 * span)
    # A long net is searched on a coarser grid, so its window stays near a million cells.
    sub = {**cfg, "grid_mm": max(cfg["grid_mm"], (span + 2 * margin) / 1000)}
    lines = None
    for grow in (1, 2, 4):
        m = margin * grow
        grid = _Grid(board, net, layer, width / 2, (min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m), sub, own, obstacles, laid)
        X, Y = np.meshgrid(grid.x0 + grid.g * np.arange(grid.nx), grid.y0 + grid.g * np.arange(grid.ny), indexing="ij")
        lines, tree = [], set()
        for pa, pz, _, _ in ends:
            goal_mask = (_rect_distance(X, Y, pz) < 1e-9) & grid.free
            goals = {tuple(int(v) for v in g) for g in zip(*np.nonzero(goal_mask))} or {grid.cell(pz.x, pz.y)}
            pts = grid.path(grid.cell(pa.x, pa.y), goals | tree, search_cap=cfg.get("search_cap"))
            if not pts:
                lines = None
                break
            joined_tree = grid.cell(*pts[-1]) not in goals
            pts = [(pa.x, pa.y)] + pts[1:-1] + ([pts[-1]] if joined_tree else [(pz.x, pz.y)])
            lines.append(pts)
            for i in range(len(pts) - 1):
                n = max(1, int(math.dist(pts[i], pts[i + 1]) / grid.g))
                for k in range(n + 1):
                    t = k / n
                    tree.add(grid.cell(pts[i][0] + t * (pts[i + 1][0] - pts[i][0]), pts[i][1] + t * (pts[i + 1][1] - pts[i][1])))
        if lines is not None:
            break
    if lines is None:
        return {"net": net, "floor": round(floor, 3), "blocked": True, "paths": []}
    length = sum(math.dist(pts[i], pts[i + 1]) for pts in lines for i in range(len(pts) - 1))
    on_line = {id(p) for pa, pz, _, _ in ends for p in (pa, pz)}
    segs = [(pts[i], pts[i + 1]) for pts in lines for i in range(len(pts) - 1)]
    for p in own:
        if id(p) not in on_line:
            length += min(float(_seg_distance(p.x, p.y, *a, *b)) for a, b in segs)
    return {"net": net, "floor": round(floor, 3), "estimate": round(length, 3), "rows": len(rows),
            "paths": [[(round(x, 3), round(y, 3)) for x, y in pts] for pts in lines],
            "bends": sum(len(pts) - 2 for pts in lines)}


# ----------------------------------------------------------------------------------------------- the critique

def critique(board: Board, chains: list, width: float = 0.3, net_width: dict | None = None, *, max_over_pct: float = 5.0,
             parts: dict | None = None, route_layers: int = 3, cfg: dict | None = None) -> Critique:
    """Read a placed board. `chains` as load_chains gives them: (net, (ref, pin), (ref, pin)). `parts` (REF -> {value})
    names the limiters; `route_layers` is how many layers carry signal tracks, for RUDY's supply."""
    cfg = {**DEFAULTS, **(cfg or {})}
    weights = {**DEFAULTS["cost_weights"], **(cfg.get("cost_weights") or {})}
    out = Critique()
    ground = set(cfg["ground_nets"])
    rf_nets = {c[0] for c in chains}
    layer_pads = [p for p in board.pads if p.on(cfg["rf_layer"])]

    # 1. RF hops: the shortest path each can take, against its floor.
    rows_by_net = {}
    for net, a, z in chains:
        if (a, z) not in rows_by_net.setdefault(net, []):
            rows_by_net[net].append((a, z))
    excess_total = 0.0
    laid = []
    # Shortest first: a short hop has the least room to move, so it claims its line before the long ones go round it.
    order = sorted(rows_by_net, key=lambda n: board.floor(n, *rows_by_net[n][0]) if all(r in board.index for r in rows_by_net[n][0]) else 0)
    for net in order:
        rows = rows_by_net[net]
        w = (net_width or {}).get(net, width)
        hop = _net_paths(board, net, rows, w, cfg, layer_pads, laid)
        for pts in hop.get("paths") or []:
            laid += [(pts[i], pts[i + 1], w) for i in range(len(pts) - 1)]
        # The parts a fix would move or turn: every part with a pad on the hop. Named here so that no reader has to map net to parts.
        hop["parts"] = sorted({ref for pair in rows for ref, _pin in pair})
        out.hops.append(hop)
        if hop.get("missing"):
            out.findings.append((f"placement:rf:{net}:missing", f"{net}: pad {hop['missing']} not on the board", "error"))
            continue
        if hop.get("blocked"):
            out.findings.append((f"placement:rf:{net}:blocked",
                                 f"{net}: no path on {cfg['rf_layer']} between its pads, around the other pads and the shorter RF lines laid first "
                                 f"(parts {', '.join(hop['parts'])})", "error"))
            excess_total += 10 * hop["floor"]
            continue
        over = 100 * (hop["estimate"] / hop["floor"] - 1) if hop["floor"] > 0 else 0.0
        hop["over_pct"] = round(over, 1)
        excess = max(0.0, hop["estimate"] - hop["floor"] * (1 + max_over_pct / 100))
        excess_total += excess
        if over > max_over_pct:
            why = "no pad is in the way, so the pads are off the straight line" if hop["bends"] == 0 else \
                f"other pads are in the way: it bends {hop['bends']} time(s)"
            out.findings.append((f"placement:rf:{net}:over_floor",
                                 f"{net}: shortest path on {cfg['rf_layer']} is about {hop['estimate']:.2f} mm, {over:.0f}% over its "
                                 f"floor of {hop['floor']:.2f} mm ({why}; parts {', '.join(hop['parts'])})", "error"))

    # The RF lines as laid out above: what the other nets have to cross.
    rf_lines = []
    for hop in out.hops:
        for pts in hop.get("paths") or []:
            rf_lines += [(hop["net"], pts[i], pts[i + 1]) for i in range(len(pts) - 1)]

    # 2. Dedicated pins: escape order.
    by_net = {}
    for p in board.pads:
        if p.net:
            by_net.setdefault(p.net, []).append(p)
    by_ref = {}
    for p in board.pads:
        by_ref.setdefault(p.ref, []).append(p)
    escape_problems = 0
    for ref, pads in sorted(by_ref.items()):
        if len(pads) < cfg["min_ic_pads"]:
            continue
        escapes = []
        for pin in pads:
            if not pin.net or pin.net in ground or pin.net in rf_nets:
                continue
            members = by_net.get(pin.net, [])
            if len(members) != 2:
                continue
            other = members[0] if members[1] is pin else members[1]
            if other.ref == ref or len(by_ref.get(other.ref, [])) != 2:
                continue
            escapes.append((pin, other))
        half = cfg["escape_width_mm"] / 2 + cfg["clearance_mm"]
        cx, cy = sum(q.x for q in pads) / len(pads), sum(q.y for q in pads) / len(pads)

        def stub(pin, cx=cx, cy=cy, half=half):
            """Where an escape leaves its pin: straight out along the pad's long side, away from the part, past the pad's end."""
            a = math.radians(pin.ang)
            ux, uy = (math.cos(a), -math.sin(a)) if pin.hx >= pin.hy else (math.sin(a), math.cos(a))
            if ux * (pin.x - cx) + uy * (pin.y - cy) < 0:
                ux, uy = -ux, -uy
            reach = max(pin.hx, pin.hy) + half
            return (pin.x + ux * reach, pin.y + uy * reach)

        legs = {}
        for pin, sat in escapes:
            # From the stub's end straight to the part, sampled against the IC's own other pins.
            s = stub(pin)
            legs[id(pin)] = (s, (sat.x, sat.y))
            n = max(2, int(math.dist(s, (sat.x, sat.y)) / 0.05))
            ts = np.linspace(0, 1, n + 1)
            px, py = s[0] + ts * (sat.x - s[0]), s[1] + ts * (sat.y - s[1])
            hit = [q for q in pads if q is not pin and q.net != pin.net and bool(np.any(_rect_distance(px, py, q) < half))]
            if hit:
                escape_problems += 1
                names = ", ".join((q.num or "the exposed pad") + (f" ({q.net})" if q.net and q.num else "") for q in hit[:4])
                out.findings.append((f"placement:escape:{ref}.{pin.num}",
                                     f"{ref} pin {pin.num} ({pin.net}): the straight way to {sat.ref} crosses {ref} pin(s) {names}; "
                                     f"put {sat.ref} beside pin {pin.num}", "warning"))
        for i, (p1, s1) in enumerate(escapes):
            for p2, s2 in escapes[i + 1:]:
                (a1, b1), (a2, b2) = legs[id(p1)], legs[id(p2)]
                if _cross(a1, b1, a2, b2) or _cross((p1.x, p1.y), a1, a2, b2) or _cross((p2.x, p2.y), a2, a1, b1):
                    escape_problems += 1
                    out.findings.append((f"placement:escape:{ref}.{p1.num}x{p2.num}",
                                         f"{ref}: the escapes of pin {p1.num} ({p1.net}) to {s1.ref} and pin {p2.num} ({p2.net}) to {s2.ref} "
                                         f"cross, so {s1.ref} and {s2.ref} are out of pin order", "warning"))

    # 3. Other nets across the RF lines.
    limiters = [r for r, v in (parts or {}).items() if LIMITER.search(str((v or {}).get("value", "")) + " " + str((v or {}).get("mpn", "")))]
    limiter_pads = [p for r in limiters for p in by_ref.get(r, [])]
    crossings, near_limiter = {}, {}
    for net, members in by_net.items():
        if net in ground or net in rf_nets or len(members) < 2:
            continue
        for a, b in _mst_edges([(p.x, p.y) for p in members]):
            for rf_net, c, d in rf_lines:
                at = _cross(a, b, c, d)
                if not at:
                    continue
                crossings[net] = crossings.get(net, 0) + 1
                close = [p.ref for p in limiter_pads if float(_rect_distance(np.array(at[0]), np.array(at[1]), p)) < cfg["limiter_band_mm"]]
                if close:
                    near_limiter.setdefault((net, close[0]), (rf_net, at))
    for (net, ref), (rf_net, at) in sorted(near_limiter.items()):
        out.findings.append((f"placement:limiter:{ref}:{net}",
                             f"{net} has to cross {rf_net} beside limiter {ref}, near ({at[0]:.1f}, {at[1]:.1f}): its copper will run "
                             f"in the limiter's ground. Move {net}'s parts so it crosses away from {ref}", "warning"))

    # 4. RUDY.
    xs = [p.x for p in board.pads]
    ys = [p.y for p in board.pads]
    t = cfg["tile_mm"]
    x0, y0 = min(xs) - t, min(ys) - t
    nx, ny = int((max(xs) - x0) / t) + 2, int((max(ys) - y0) / t) + 2
    demand = np.zeros((nx, ny))
    contrib = {}
    for net, members in by_net.items():
        if net in ground or net in rf_nets or len(members) < 2:
            continue
        bx0, bx1 = min(p.x for p in members), max(p.x for p in members)
        by0, by1 = min(p.y for p in members), max(p.y for p in members)
        w, h = max(bx1 - bx0, t / 2), max(by1 - by0, t / 2)
        density = ((bx1 - bx0) + (by1 - by0)) / (w * h)       # mm of wire per mm2 over its box
        if density <= 0:
            continue
        cx0, cx1 = (bx0 + bx1 - w) / 2, (bx0 + bx1 + w) / 2
        cy0, cy1 = (by0 + by1 - h) / 2, (by0 + by1 + h) / 2
        for i in range(max(0, int((cx0 - x0) / t)), min(nx, int((cx1 - x0) / t) + 1)):
            ox = max(0.0, min(cx1, x0 + (i + 1) * t) - max(cx0, x0 + i * t))
            for j in range(max(0, int((cy0 - y0) / t)), min(ny, int((cy1 - y0) / t) + 1)):
                oy = max(0.0, min(cy1, y0 + (j + 1) * t) - max(cy0, y0 + j * t))
                if ox * oy > 0:
                    demand[i, j] += density * ox * oy / (t * t)
                    contrib.setdefault((i, j), []).append((density * ox * oy / (t * t), net))
    supply = route_layers / cfg["track_pitch_mm"]
    util = demand / supply
    hot = np.argwhere(util > cfg["max_utilisation"])
    overflow = float(np.sum(np.maximum(util - cfg["max_utilisation"], 0.0)))
    # Report the worst tiles, merged so one hot spot is one finding.
    reported = []
    for i, j in sorted(map(tuple, hot), key=lambda c: -util[c]):
        if any(abs(i - a) <= 2 and abs(j - b) <= 2 for a, b in reported):
            continue
        reported.append((i, j))
        top = ", ".join(n for _, n in sorted(contrib[(i, j)], reverse=True)[:4])
        out.findings.append((f"placement:congestion:{i}:{j}",
                             f"routing demand near ({x0 + (i + 0.5) * t:.1f}, {y0 + (j + 0.5) * t:.1f}) is {util[i, j]:.1f}x the "
                             f"{route_layers}-layer supply (RUDY estimate; most from {top})", "warning"))
        if len(reported) >= 10:
            break

    mixed_metrics, mixed_findings, mixed_cost = _evaluate_mixed_terms(board, by_net, by_ref, ground, cfg, weights)
    out.findings.extend(mixed_findings)
    ok = [h for h in out.hops if h.get("estimate") is not None]
    out.metrics = {
        "rf_hops": len(out.hops),
        "rf_hops_over": sum(f[0].endswith(":over_floor") for f in out.findings),
        "rf_hops_blocked": sum(f[0].endswith(":blocked") for f in out.findings),
        "rf_parts_by_net": {h["net"]: h["parts"] for h in out.hops if any(f[0] in (f"placement:rf:{h['net']}:over_floor",
                                                                                     f"placement:rf:{h['net']}:blocked") for f in out.findings)},
        "rf_floor_mm": round(sum(h["floor"] for h in ok), 2),
        "rf_estimate_mm": round(sum(h["estimate"] for h in ok), 2),
        "rf_excess_mm": round(excess_total, 2),
        "escape_problems": escape_problems,
        "rf_crossings": sum(crossings.values()),
        "rf_crossings_by_net": dict(sorted(crossings.items(), key=lambda kv: -kv[1])[:12]),
        "limiter_crossings": len(near_limiter),
        "peak_utilisation": round(float(util.max()), 2) if util.size else 0.0,
        "overflow": round(overflow, 2),
        **mixed_metrics,
        "estimate": "geometry only: shortest paths on a grid, straight escapes, spanning trees and RUDY; no router ran",
    }
    out.cost = round(weights["rf_excess_mm"] * excess_total + weights["escape"] * escape_problems +
                     weights["rf_crossing"] * sum(crossings.values()) + weights["limiter_crossing"] * len(near_limiter) +
                     weights["overflow"] * overflow + mixed_cost, 3)
    out.metrics["cost"] = out.cost
    return out


def _evaluate_mixed_terms(board: Board, by_net: dict, by_ref: dict, ground: set[str], cfg: dict, weights: dict) -> tuple[dict, list[tuple], float]:
    """Mixed-weighting physical & electrical placement guidelines (HSI, power IR, decoupling proximity, thermal crowding, ground-weld clearance)."""
    hsi_pairs = cfg.get("hsi_pairs") or []
    power_rails = cfg.get("power_rails") or []
    part_watts = cfg.get("part_watts") or {}
    proximity = cfg.get("proximity") or []
    moats = cfg.get("moats") or []
    weld_gap = cfg.get("via_weld_hole_gap_mm")
    weld_w = float(weights.get("ground_weld_blocked", 0.0) or 0.0)
    if not (
        hsi_pairs or power_rails or part_watts or proximity or moats
        or (weld_gap is not None and weld_w > 0.0)
        or cfg.get("unshielded_inductors") or cfg.get("check_inductor_t_coupling")
    ):
        return {}, [], 0.0

    findings: list[tuple] = []
    hsi_len_total = 0.0
    hsi_skew_excess = 0.0
    for row in hsi_pairs:
        pos_net, neg_net = str(row["pos"]), str(row["neg"])
        name = str(row.get("name") or f"{pos_net}/{neg_net}")
        p_pads = by_net.get(pos_net, [])
        n_pads = by_net.get(neg_net, [])
        if len(p_pads) < 2 or len(n_pads) < 2:
            continue
        p_len = sum(math.dist(a, b) for a, b in _mst_edges([(p.x, p.y) for p in p_pads]))
        n_len = sum(math.dist(a, b) for a, b in _mst_edges([(p.x, p.y) for p in n_pads]))
        hsi_len_total += 0.5 * (p_len + n_len)
        max_skew = float(row.get("max_skew_mm", 0.5))
        skew = abs(p_len - n_len)
        excess = max(0.0, skew - max_skew)
        hsi_skew_excess += excess
        if excess > 1e-6:
            findings.append((
                f"placement:hsi:{name}:skew",
                f"HSI pair {name} pad-to-pad length skew {skew:.2f} mm exceeds {max_skew:.2f} mm",
                "warning",
            ))

    power_ir_mm_a = 0.0
    decoupling_excess = 0.0
    dec_max = float(cfg.get("decoupling_max_mm", 3.0))
    seen_caps: set[str] = set()
    for rail in power_rails:
        r_net = str(rail.get("net") or "")
        src_str = str(rail.get("source") or "")
        s_ref, _, s_pin = src_str.partition(".")
        src_pad = next((p for p in by_ref.get(s_ref, []) if p.num == s_pin), None)
        if src_pad is not None:
            for load_pin, amps in (rail.get("loads") or {}).items():
                l_ref, _, l_num = str(load_pin).partition(".")
                l_pad = next((p for p in by_ref.get(l_ref, []) if p.num == l_num), None)
                if l_pad is not None:
                    power_ir_mm_a += float(amps) * math.dist((src_pad.x, src_pad.y), (l_pad.x, l_pad.y))
        ic_pwr_pads = [p for p in by_net.get(r_net, []) if len(by_ref.get(p.ref, [])) >= 4]
        if ic_pwr_pads:
            for p in by_net.get(r_net, []):
                ref = p.ref
                if ref in seen_caps or not ref.upper().startswith("C"):
                    continue
                own = by_ref.get(ref, [])
                if len(own) == 2 and any(q.net in ground for q in own):
                    seen_caps.add(ref)
                    d_ic = min(math.dist((p.x, p.y), (ip.x, ip.y)) for ip in ic_pwr_pads)
                    if d_ic > dec_max:
                        decoupling_excess += d_ic - dec_max
                        findings.append((
                            f"placement:decoupling:{ref}",
                            f"decoupling cap {ref} ({r_net}) sits {d_ic:.1f} mm from nearest IC power pin (limit {dec_max:.1f} mm)",
                            "warning",
                        ))

    thermal_crowding = 0.0
    t_min_w = float(cfg.get("thermal_min_w", 0.25))
    t_space = float(cfg.get("thermal_spacing_mm", 8.0))
    hot_parts = []
    for ref, w in part_watts.items():
        if float(w) >= t_min_w and by_ref.get(ref):
            ps = by_ref[ref]
            hot_parts.append((ref, float(w), (sum(q.x for q in ps) / len(ps), sum(q.y for q in ps) / len(ps))))
    for i, (r1, w1, c1) in enumerate(hot_parts):
        for r2, w2, c2 in hot_parts[i + 1:]:
            d = math.dist(c1, c2)
            if d < t_space:
                thermal_crowding += w1 * w2 * ((1.0 - d / t_space) ** 2)
                if d < t_space * 0.6:
                    findings.append((
                        f"placement:thermal:{r1}:{r2}",
                        f"hot parts {r1} ({w1:g} W) and {r2} ({w2:g} W) are {d:.1f} mm apart (desired >= {t_space:.1f} mm)",
                        "warning",
                    ))

    # Parts that must sit close: a PHY and its magnetics, say. The gap is between their nearest pads on a shared net
    # (the MDI pairs), or their nearest pads at all when they share none.
    proximity_excess = 0.0
    for row in proximity:
        ra, rb, max_mm = str(row["a"]), str(row["b"]), float(row["max_mm"])
        pa, pb = by_ref.get(ra, []), by_ref.get(rb, [])
        if not pa or not pb:
            continue
        shared = {p.net for p in pa if p.net and p.net not in ground} & {q.net for q in pb}
        pairs = [(p, q) for p in pa for q in pb if not shared or (p.net in shared and q.net == p.net)]
        d = min(math.dist((p.x, p.y), (q.x, q.y)) for p, q in pairs)
        if d > max_mm:
            proximity_excess += d - max_mm
            findings.append((f"placement:proximity:{ra}:{rb}",
                             f"{row.get('name') or ra + ' to ' + rb}: {ra} and {rb} are {d:.1f} mm apart (limit {max_mm:g} mm)", "warning"))

    # Isolation moats: a cable-side net's pad outside the moat, or another net's pad inside it, crosses the barrier,
    # unless the part is one that bridges it by design.
    moat_crossings = 0
    for m in moats:
        x0, y0, x1, y1 = (float(v) for v in m["rect"])
        rx0, rx1, ry0, ry1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        side_a = [str(x) for x in m.get("side_a") or ()]
        allowed = [str(x) for x in m.get("allowed_refs") or ()]
        name = str(m.get("name") or "moat")
        bad: dict[str, set[str]] = {}
        for ref, pads in by_ref.items():
            if any(re.search(a, ref) for a in allowed):
                continue
            for p in pads:
                inside = rx0 <= p.x <= rx1 and ry0 <= p.y <= ry1
                cable = bool(side_a) and any(p.net == pat or fnmatch.fnmatchcase(p.net or "", pat) for pat in side_a)
                if (inside and not cable) or (cable and not inside):
                    bad.setdefault(ref, set()).add(p.net or "(no net)")
        for ref, nets in sorted(bad.items()):
            moat_crossings += len(nets)
            findings.append((f"placement:moat:{name}:{ref}",
                             f"{ref} puts {', '.join(sorted(nets)[:4])} across the {name} isolation moat", "error"))

    ground_weld_blocked = 0
    if weld_gap is not None and weld_w > 0.0:
        via_r = float(cfg.get("via_pad_mm", 0.62)) * 0.5
        drill_r = float(cfg.get("via_drill_mm", 0.26)) * 0.5
        clr = float(cfg.get("clearance_mm", 0.20))
        off = drill_r + float(weld_gap)
        all_pads = [p for pads in by_ref.values() for p in pads]
        for _ref, own in by_ref.items():
            if len(own) != 2:
                continue
            gnd_pads = [p for p in own if p.net in ground]
            sig_pads = [p for p in own if p.net not in ground]
            if not gnd_pads or not sig_pads:
                continue
            gp = gnd_pads[0]
            foreign = [p for p in all_pads if p.net not in ground]
            ux, uy = gp.x - sig_pads[0].x, gp.y - sig_pads[0].y
            norm = math.hypot(ux, uy) or 1.0
            ux, uy = ux / norm, uy / norm
            vx_cands = [
                (gp.x + ux * (max(gp.hx, gp.hy) + off), gp.y + uy * (max(gp.hx, gp.hy) + off)),
                (gp.x - uy * (min(gp.hx, gp.hy) + off), gp.y + ux * (min(gp.hx, gp.hy) + off)),
                (gp.x + uy * (min(gp.hx, gp.hy) + off), gp.y - ux * (min(gp.hx, gp.hy) + off)),
            ]
            has_room = any(
                all(max(abs(cx - fp.x) - fp.hx, 0.0) ** 2 + max(abs(cy - fp.y) - fp.hy, 0.0) ** 2 >= (via_r + clr) ** 2 for fp in foreign)
                for cx, cy in vx_cands
            )
            if not has_room:
                ground_weld_blocked += 1
                findings.append((
                    f"placement:ground_weld:{gp.ref}.{gp.num}",
                    f"{gp.ref}.{gp.num}: outer-edge tangent-weld via site (>= {float(weld_gap):.2f} mm LPI dam) is blocked by adjacent non-GND copper",
                    "warning",
                ))

    inductor_t_coupling = 0
    if cfg.get("unshielded_inductors") or cfg.get("check_inductor_t_coupling"):
        ind_refs = cfg.get("unshielded_inductors") if isinstance(cfg.get("unshielded_inductors"), (list, tuple, set)) else None
        reach_mm = float(cfg.get("inductor_reach_mm", 3.0))
        axis_off = float(cfg.get("inductor_axis_offset_mm", 0.25))
        tol_deg = float(cfg.get("inductor_angle_tol_deg", 5.0))
        for a, b, dist, off in inductor_t_coupling_pairs(by_ref, inductor_refs=ind_refs, reach_mm=reach_mm, axis_offset_mm=axis_off, tolerance_deg=tol_deg):
            inductor_t_coupling += 1
            findings.append((
                f"placement:inductor_t_coupling:{a}:{b}",
                f"{a} and {b} are orthogonal unshielded inductors ({dist:.2f} mm apart, axis offset {off:.2f} mm); rotate or separate to avoid T-coupling",
                "warning",
            ))

    extra_cost = (
        float(weights.get("proximity_mm", 2.0)) * proximity_excess
        + float(weights.get("moat_crossing", 25.0)) * moat_crossings
        + float(weights.get("hsi_length_mm", 0.5)) * hsi_len_total
        + float(weights.get("hsi_skew_mm", 3.0)) * hsi_skew_excess
        + float(weights.get("power_ir_mm_a", 1.0)) * power_ir_mm_a
        + float(weights.get("thermal_crowding", 2.0)) * thermal_crowding
        + float(weights.get("decoupling_mm", 1.5)) * decoupling_excess
        + weld_w * ground_weld_blocked
        + float(weights.get("inductor_t_coupling", 4.0)) * inductor_t_coupling
    )
    extra_metrics = {
        "hsi_length_mm": round(hsi_len_total, 2),
        "hsi_skew_excess_mm": round(hsi_skew_excess, 2),
        "power_ir_mm_a": round(power_ir_mm_a, 2),
        "decoupling_excess_mm": round(decoupling_excess, 2),
        "thermal_crowding": round(thermal_crowding, 3),
        "proximity_excess_mm": round(proximity_excess, 2),
        "moat_crossings": moat_crossings,
        "ground_weld_blocked": ground_weld_blocked,
        "inductor_t_coupling": inductor_t_coupling,
    }
    return extra_metrics, findings, extra_cost


def inductor_t_coupling_pairs(
    by_ref: dict,
    *,
    inductor_refs: list[str] | set[str] | None = None,
    reach_mm: float = 3.0,
    axis_offset_mm: float = 0.25,
    tolerance_deg: float = 5.0,
) -> list[tuple[str, str, float, float]]:
    """Return `(ref_a, ref_b, distance_mm, axis_offset_mm)` for orthogonal unshielded inductor pairs in T-coupling."""
    explicit = set(inductor_refs) if inductor_refs is not None else None
    axes: list[tuple[str, tuple[float, float], tuple[float, float], float, bool]] = []
    for ref, own in sorted(by_ref.items()):
        if explicit is not None:
            if ref not in explicit:
                continue
        elif not re.match(r"^L\d", ref, re.I):
            continue
        if len(own) != 2:
            continue
        a, b = own[0], own[1]
        if math.hypot(b.x - a.x, b.y - a.y) < 1e-5:
            continue
        ang = math.degrees(math.atan2(b.y - a.y, b.x - a.x))
        axes.append((ref, (a.x, a.y), (b.x, b.y), ang, bool(a.on("F.Cu"))))

    hits: list[tuple[str, str, float, float]] = []
    for i, (ra, a0, a1, ta, fa) in enumerate(axes):
        for rb, b0, b1, tb, fb in axes[i + 1:]:
            if fa != fb or abs(math.remainder(ta - tb - 90.0, 180.0)) > tolerance_deg + 1e-6:
                continue
            for (s0, s1), (t0, t1) in (((a0, a1), (b0, b1)), ((b0, b1), (a0, a1))):
                cx, cy = (t0[0] + t1[0]) / 2.0, (t0[1] + t1[1]) / 2.0
                dx, dy = s1[0] - s0[0], s1[1] - s0[1]
                slen = math.hypot(dx, dy)
                off = abs(dx * (cy - s0[1]) - dy * (cx - s0[0])) / slen
                dist = float(_seg_distance(cx, cy, s0[0], s0[1], s1[0], s1[1]))
                if off <= axis_offset_mm + 1e-6 and dist <= reach_mm + 1e-6:
                    hits.append((ra, rb, round(dist, 3), round(off, 3)))
                    break
    return hits


def _assemble_critique(
    out: Critique,
    hops_list: list[dict],
    escape_items: list[tuple[str, list[tuple], int]],
    crossings: dict[str, int],
    near_limiter: dict[tuple[str, str], tuple[str, tuple[float, float]]],
    demand: np.ndarray,
    contrib: dict,
    x0: float,
    y0: float,
    t: float,
    route_layers: int,
    max_over_pct: float,
    cfg: dict,
    weights: dict,
    board: Board,
    by_net: dict,
    by_ref: dict,
    ground: set[str],
) -> Critique:
    excess_total = 0.0
    for hop in hops_list:
        out.hops.append(hop)
        net = hop["net"]
        if hop.get("missing"):
            out.findings.append((f"placement:rf:{net}:missing", f"{net}: pad {hop['missing']} not on the board", "error"))
            continue
        if hop.get("blocked"):
            out.findings.append((f"placement:rf:{net}:blocked",
                                 f"{net}: no path on {cfg['rf_layer']} between its pads, around the other pads and the shorter RF lines laid first "
                                 f"(parts {', '.join(hop['parts'])})", "error"))
            excess_total += 10 * hop["floor"]
            continue
        over = 100 * (hop["estimate"] / hop["floor"] - 1) if hop["floor"] > 0 else 0.0
        hop["over_pct"] = round(over, 1)
        excess = max(0.0, hop["estimate"] - hop["floor"] * (1 + max_over_pct / 100))
        excess_total += excess
        if over > max_over_pct:
            why = "no pad is in the way, so the pads are off the straight line" if hop["bends"] == 0 else \
                f"other pads are in the way: it bends {hop['bends']} time(s)"
            out.findings.append((f"placement:rf:{net}:over_floor",
                                 f"{net}: shortest path on {cfg['rf_layer']} is about {hop['estimate']:.2f} mm, {over:.0f}% over its "
                                 f"floor of {hop['floor']:.2f} mm ({why}; parts {', '.join(hop['parts'])})", "error"))

    escape_problems = 0
    for _ref, esc_findings, esc_cnt in sorted(escape_items, key=lambda x: x[0]):
        escape_problems += esc_cnt
        out.findings.extend(esc_findings)

    for (net, ref), (rf_net, at) in sorted(near_limiter.items()):
        out.findings.append((f"placement:limiter:{ref}:{net}",
                             f"{net} has to cross {rf_net} beside limiter {ref}, near ({at[0]:.1f}, {at[1]:.1f}): its copper will run "
                             f"in the limiter's ground. Move {net}'s parts so it crosses away from {ref}", "warning"))

    supply = route_layers / cfg["track_pitch_mm"]
    util = demand / supply
    hot = np.argwhere(util > cfg["max_utilisation"])
    overflow = float(np.sum(np.maximum(util - cfg["max_utilisation"], 0.0)))
    reported = []
    for i, j in sorted(map(tuple, hot), key=lambda c: -util[c]):
        if any(abs(i - a) <= 2 and abs(j - b) <= 2 for a, b in reported):
            continue
        reported.append((i, j))
        top = ", ".join(n for _, n in sorted(contrib[(i, j)], reverse=True)[:4])
        out.findings.append((f"placement:congestion:{i}:{j}",
                             f"routing demand near ({x0 + (i + 0.5) * t:.1f}, {y0 + (j + 0.5) * t:.1f}) is {util[i, j]:.1f}x the "
                             f"{route_layers}-layer supply (RUDY estimate; most from {top})", "warning"))
        if len(reported) >= 10:
            break

    mixed_metrics, mixed_findings, mixed_cost = _evaluate_mixed_terms(board, by_net, by_ref, ground, cfg, weights)
    out.findings.extend(mixed_findings)

    ok = [h for h in out.hops if h.get("estimate") is not None]
    out.metrics = {
        "rf_hops": len(out.hops),
        "rf_hops_over": sum(f[0].endswith(":over_floor") for f in out.findings),
        "rf_hops_blocked": sum(f[0].endswith(":blocked") for f in out.findings),
        "rf_parts_by_net": {h["net"]: h["parts"] for h in out.hops if any(f[0] in (f"placement:rf:{h['net']}:over_floor",
                                                                                     f"placement:rf:{h['net']}:blocked") for f in out.findings)},
        "rf_floor_mm": round(sum(h["floor"] for h in ok), 2),
        "rf_estimate_mm": round(sum(h["estimate"] for h in ok), 2),
        "rf_excess_mm": round(excess_total, 2),
        "escape_problems": escape_problems,
        "rf_crossings": sum(crossings.values()),
        "rf_crossings_by_net": dict(sorted(crossings.items(), key=lambda kv: -kv[1])[:12]),
        "limiter_crossings": len(near_limiter),
        "peak_utilisation": round(float(util.max()), 2) if util.size else 0.0,
        "overflow": round(overflow, 2),
        **mixed_metrics,
        "estimate": "geometry only: shortest paths on a grid, straight escapes, spanning trees and RUDY; no router ran",
    }
    base_cost = (weights["rf_excess_mm"] * excess_total + weights["escape"] * escape_problems +
                 weights["rf_crossing"] * sum(crossings.values()) + weights["limiter_crossing"] * len(near_limiter) +
                 weights["overflow"] * overflow + mixed_cost)
    out.cost = round(base_cost, 3)
    out.metrics["cost"] = out.cost
    return out


class CriticSession:
    """Cached incremental placement critic for fast candidate move scoring.

    Computes a full baseline once, then on speculative candidate evaluations only recomputes
    RF hops whose search windows touch moved pads (or changed upstream RF copper), IC escapes for
    moved parts or shared escape nets, and crossing/RUDY deltas for affected nets.
    """

    def __init__(
        self,
        board: Board,
        chains: list,
        width: float = 0.3,
        net_width: dict | None = None,
        *,
        max_over_pct: float = 5.0,
        parts: dict | None = None,
        route_layers: int = 3,
        cfg: dict | None = None,
    ):
        self.board = board
        self.chains = chains
        self.width = width
        self.net_width = net_width or {}
        self.max_over_pct = max_over_pct
        self.parts = parts
        self.route_layers = route_layers
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.weights = {**DEFAULTS["cost_weights"], **(self.cfg.get("cost_weights") or {})}
        self.ground = set(self.cfg["ground_nets"])
        self.rf_nets = {c[0] for c in chains}
        self.rows_by_net: dict[str, list] = {}
        for net, a, z in chains:
            if (a, z) not in self.rows_by_net.setdefault(net, []):
                self.rows_by_net[net].append((a, z))
        self.limiters = {
            r for r, v in (parts or {}).items()
            if LIMITER.search(str((v or {}).get("value", "")) + " " + str((v or {}).get("mpn", "")))
        }
        self._committed_sig: dict[int, tuple[float, float, float]] = {}
        self._ref_pads_cache: dict[str, list] = {}
        self._hop_cache: dict[str, dict] = {}
        self._hop_win: dict[str, tuple[float, float, float, float]] = {}
        self._hop_order: list[str] = []
        self._esc_cache: dict[str, tuple[list[tuple], int]] = {}
        self._mst_cache: dict[str, list[tuple]] = {}
        self._rudy_origin: tuple[float, float, int, int] = (0.0, 0.0, 1, 1)
        self._rudy_per_net: dict[str, list[tuple[int, int, float]]] = {}
        self._pad_pos_snapshot: dict[str, tuple[float, float, float, float]] = {}
        self.commit()

    def _refresh_indices(self):
        by_net, by_ref = {}, {}
        for p in self.board.pads:
            if p.net:
                by_net.setdefault(p.net, []).append(p)
            by_ref.setdefault(p.ref, []).append(p)
        return by_net, by_ref

    @staticmethod
    def _ref_box(pads: list) -> tuple[float, float, float, float]:
        if not pads:
            return (0.0, 0.0, 0.0, 0.0)
        pad_m = max(_reach(p) for p in pads) + 0.5
        return (min(p.x for p in pads) - pad_m, min(p.y for p in pads) - pad_m,
                max(p.x for p in pads) + pad_m, max(p.y for p in pads) + pad_m)

    @staticmethod
    def _hop_search_box(own: list, span: float, margin: float, pad_reach: float) -> tuple[float, float, float, float]:
        if not own:
            return (0.0, 0.0, 0.0, 0.0)
        m = margin * 4.0 + pad_reach
        xs, ys = [p.x for p in own], [p.y for p in own]
        return (min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m)

    @staticmethod
    def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return min(a[2], b[2]) >= max(a[0], b[0]) and min(a[3], b[3]) >= max(a[1], b[1])

    def _eval_escape_for_ref(self, ref: str, pads: list, by_net: dict, by_ref: dict) -> tuple[list[tuple], int]:
        if len(pads) < self.cfg["min_ic_pads"]:
            return [], 0
        escapes = []
        for pin in pads:
            if not pin.net or pin.net in self.ground or pin.net in self.rf_nets:
                continue
            members = by_net.get(pin.net, [])
            if len(members) != 2:
                continue
            other = members[0] if members[1] is pin else members[1]
            if other.ref == ref or len(by_ref.get(other.ref, [])) != 2:
                continue
            escapes.append((pin, other))
        half = self.cfg["escape_width_mm"] / 2 + self.cfg["clearance_mm"]
        cx, cy = sum(q.x for q in pads) / len(pads), sum(q.y for q in pads) / len(pads)

        def stub(pin):
            a = math.radians(pin.ang)
            ux, uy = (math.cos(a), -math.sin(a)) if pin.hx >= pin.hy else (math.sin(a), math.cos(a))
            if ux * (pin.x - cx) + uy * (pin.y - cy) < 0:
                ux, uy = -ux, -uy
            reach = max(pin.hx, pin.hy) + half
            return (pin.x + ux * reach, pin.y + uy * reach)

        legs, esc_findings, problems = {}, [], 0
        for pin, sat in escapes:
            s = stub(pin)
            legs[id(pin)] = (s, (sat.x, sat.y))
            n = max(2, int(math.dist(s, (sat.x, sat.y)) / 0.05))
            ts = np.linspace(0, 1, n + 1)
            px, py = s[0] + ts * (sat.x - s[0]), s[1] + ts * (sat.y - s[1])
            hit = [q for q in pads if q is not pin and q.net != pin.net and bool(np.any(_rect_distance(px, py, q) < half))]
            if hit:
                problems += 1
                names = ", ".join((q.num or "the exposed pad") + (f" ({q.net})" if q.net and q.num else "") for q in hit[:4])
                esc_findings.append((f"placement:escape:{ref}.{pin.num}",
                                     f"{ref} pin {pin.num} ({pin.net}): the straight way to {sat.ref} crosses {ref} pin(s) {names}; "
                                     f"put {sat.ref} beside pin {pin.num}", "warning"))
        for i, (p1, s1) in enumerate(escapes):
            for p2, s2 in escapes[i + 1:]:
                (a1, b1), (a2, b2) = legs[id(p1)], legs[id(p2)]
                if _cross(a1, b1, a2, b2) or _cross((p1.x, p1.y), a1, a2, b2) or _cross((p2.x, p2.y), a2, a1, b1):
                    problems += 1
                    esc_findings.append((f"placement:escape:{ref}.{p1.num}x{p2.num}",
                                         f"{ref}: the escapes of pin {p1.num} ({p1.net}) to {s1.ref} and pin {p2.num} ({p2.net}) to {s2.ref} "
                                         f"cross, so {s1.ref} and {s2.ref} are out of pin order", "warning"))
        return esc_findings, problems

    def commit(self) -> Critique:
        """Build/refresh full baseline cache from current `self.board` pad positions."""
        by_net, by_ref = self._refresh_indices()
        layer_pads = [p for p in self.board.pads if p.on(self.cfg["rf_layer"])]
        self._committed_sig = {id(p): (p.x, p.y, p.ang) for p in self.board.pads}
        self._pad_pos_snapshot = {r: self._ref_box(ps) for r, ps in by_ref.items()}

        self._hop_order = sorted(
            self.rows_by_net,
            key=lambda n: self.board.floor(n, *self.rows_by_net[n][0])
            if all(r in self.board.index for r in self.rows_by_net[n][0]) else 0,
        )
        self._hop_cache.clear()
        self._hop_win.clear()
        laid = []
        max_pad_r = max((_reach(p) for p in layer_pads), default=1.0) + self.cfg["clearance_mm"] + 1.0
        for net in self._hop_order:
            rows = self.rows_by_net[net]
            w = self.net_width.get(net, self.width)
            hop = dict(_net_paths(self.board, net, rows, w, self.cfg, layer_pads, laid))
            hop["parts"] = sorted({ref for pair in rows for ref, _ in pair})
            self._hop_cache[net] = hop
            for pts in hop.get("paths") or []:
                laid += [(pts[i], pts[i + 1], w) for i in range(len(pts) - 1)]
            own = self.board.net_pads(net)
            xs, ys = [p.x for p in own], [p.y for p in own]
            span = max(max(xs) - min(xs), max(ys) - min(ys)) if xs else 0.0
            margin = max(self.cfg["window_mm"], 0.25 * span)
            self._hop_win[net] = self._hop_search_box(own, span, margin, max_pad_r)

        self._esc_cache.clear()
        for ref, pads in by_ref.items():
            if len(pads) >= self.cfg["min_ic_pads"]:
                self._esc_cache[ref] = self._eval_escape_for_ref(ref, pads, by_net, by_ref)

        self._mst_cache.clear()
        for net, members in by_net.items():
            if net in self.ground or net in self.rf_nets or len(members) < 2:
                continue
            self._mst_cache[net] = _mst_edges([(p.x, p.y) for p in members])

        xs = [p.x for p in self.board.pads]
        ys = [p.y for p in self.board.pads]
        t = self.cfg["tile_mm"]
        x0, y0 = min(xs) - t, min(ys) - t
        nx, ny = int((max(xs) - x0) / t) + 2, int((max(ys) - y0) / t) + 2
        self._rudy_origin = (x0, y0, nx, ny)
        self._rudy_per_net.clear()
        for net, members in by_net.items():
            if net in self.ground or net in self.rf_nets or len(members) < 2:
                continue
            self._rudy_per_net[net] = self._net_rudy_cells(members, x0, y0, nx, ny, t)

        return self.evaluate(full=True)

    @staticmethod
    def _net_rudy_cells(members: list, x0: float, y0: float, nx: int, ny: int, t: float) -> list[tuple[int, int, float]]:
        bx0, bx1 = min(p.x for p in members), max(p.x for p in members)
        by0, by1 = min(p.y for p in members), max(p.y for p in members)
        w, h = max(bx1 - bx0, t / 2), max(by1 - by0, t / 2)
        density = ((bx1 - bx0) + (by1 - by0)) / (w * h)
        if density <= 0:
            return []
        cx0, cx1 = (bx0 + bx1 - w) / 2, (bx0 + bx1 + w) / 2
        cy0, cy1 = (by0 + by1 - h) / 2, (by0 + by1 + h) / 2
        cells = []
        for i in range(max(0, int((cx0 - x0) / t)), min(nx, int((cx1 - x0) / t) + 1)):
            ox = max(0.0, min(cx1, x0 + (i + 1) * t) - max(cx0, x0 + i * t))
            for j in range(max(0, int((cy0 - y0) / t)), min(ny, int((cy1 - y0) / t) + 1)):
                oy = max(0.0, min(cy1, y0 + (j + 1) * t) - max(cy0, y0 + j * t))
                if ox * oy > 0:
                    cells.append((i, j, density * ox * oy / (t * t)))
        return cells

    def evaluate(
        self,
        moved_refs: set[str] | None = None,
        weights_override: dict | None = None,
        full: bool = False,
    ) -> Critique:
        """Score current board state incrementally relative to committed baseline."""
        weights = {**self.weights, **(weights_override or {})}
        if moved_refs is None:
            moved = {p.ref for p in self.board.pads if self._committed_sig.get(id(p)) != (p.x, p.y, p.ang)}
        else:
            moved = set(moved_refs)

        by_net, by_ref = self._refresh_indices()
        layer_pads = [p for p in self.board.pads if p.on(self.cfg["rf_layer"])]

        # If a moved part is now outside original RUDY grid bounds or full recompute was requested, fall back cleanly.
        xs = [p.x for p in self.board.pads]
        ys = [p.y for p in self.board.pads]
        t = self.cfg["tile_mm"]
        x0, y0, nx, ny = self._rudy_origin
        if xs and (min(xs) < x0 or max(xs) >= x0 + nx * t or min(ys) < y0 or max(ys) >= y0 + ny * t):
            res = critique(
                self.board, self.chains, self.width, self.net_width,
                max_over_pct=self.max_over_pct, parts=self.parts, route_layers=self.route_layers,
                cfg={**self.cfg, "cost_weights": weights},
            )
            return res

        # 1. Incremental RF hops
        moved_boxes = [self._pad_pos_snapshot[r] for r in moved if r in self._pad_pos_snapshot] + [
            self._ref_box(by_ref[r]) for r in moved if r in by_ref
        ]
        # Note: floor ordering can change only if an RF net pad itself moved.
        rf_moved = any(p.net in self.rf_nets for r in moved for p in by_ref.get(r, []))
        order = (
            sorted(self.rows_by_net, key=lambda n: self.board.floor(n, *self.rows_by_net[n][0])
                   if all(r in self.board.index for r in self.rows_by_net[n][0]) else 0)
            if rf_moved else self._hop_order
        )
        dirty_segs_boxes: list[tuple[float, float, float, float]] = []
        hops_list: list[dict] = []
        laid: list[tuple] = []
        for net in order:
            rows = self.rows_by_net[net]
            w = self.net_width.get(net, self.width)
            cached = self._hop_cache.get(net)
            win = self._hop_win.get(net)
            need = full or cached is None or win is None or rf_moved
            if not need and moved_boxes:
                need = any(self._boxes_overlap(win, b) for b in moved_boxes)
            if not need and dirty_segs_boxes:
                need = any(self._boxes_overlap(win, b) for b in dirty_segs_boxes)
            if need:
                hop = dict(_net_paths(self.board, net, rows, w, self.cfg, layer_pads, laid))
                hop["parts"] = sorted({ref for pair in rows for ref, _ in pair})
                if cached is None or hop.get("paths") != cached.get("paths"):
                    pts_all = [pt for pts in (hop.get("paths") or []) for pt in pts] + [
                        pt for pts in ((cached or {}).get("paths") or []) for pt in pts
                    ]
                    if pts_all:
                        pad = w + self.cfg["clearance_mm"] + 0.5
                        dirty_segs_boxes.append((
                            min(q[0] for q in pts_all) - pad, min(q[1] for q in pts_all) - pad,
                            max(q[0] for q in pts_all) + pad, max(q[1] for q in pts_all) + pad,
                        ))
            else:
                hop = dict(cached)
            hops_list.append(hop)
            for pts in hop.get("paths") or []:
                laid += [(pts[i], pts[i + 1], w) for i in range(len(pts) - 1)]

        rf_lines = []
        for hop in hops_list:
            for pts in hop.get("paths") or []:
                rf_lines += [(hop["net"], pts[i], pts[i + 1]) for i in range(len(pts) - 1)]

        # 2. Incremental escapes
        touched_nets = {p.net for r in moved for p in by_ref.get(r, []) if p.net}
        dirty_ic_refs = set(moved)
        for ic_ref, ic_pads in by_ref.items():
            if len(ic_pads) >= self.cfg["min_ic_pads"] and any(p.net in touched_nets for p in ic_pads):
                dirty_ic_refs.add(ic_ref)
        escape_items: list[tuple[str, list[tuple], int]] = []
        for ref, pads in sorted(by_ref.items()):
            if len(pads) < self.cfg["min_ic_pads"]:
                continue
            if not full and ref not in dirty_ic_refs and ref in self._esc_cache:
                ef, ec = self._esc_cache[ref]
            else:
                ef, ec = self._eval_escape_for_ref(ref, pads, by_net, by_ref)
            escape_items.append((ref, ef, ec))

        # 3. Crossings (recompute MST only for touched nets; fast segment intersection across RF lines)
        limiter_pads = [p for r in self.limiters for p in by_ref.get(r, [])]
        crossings, near_limiter = {}, {}
        for net, members in by_net.items():
            if net in self.ground or net in self.rf_nets or len(members) < 2:
                continue
            edges = (
                self._mst_cache[net]
                if not full and net not in touched_nets and net in self._mst_cache
                else _mst_edges([(p.x, p.y) for p in members])
            )
            for a, b in edges:
                for rf_net, c, d in rf_lines:
                    at = _cross(a, b, c, d)
                    if not at:
                        continue
                    crossings[net] = crossings.get(net, 0) + 1
                    close = [p.ref for p in limiter_pads if float(_rect_distance(np.array(at[0]), np.array(at[1]), p)) < self.cfg["limiter_band_mm"]]
                    if close:
                        near_limiter.setdefault((net, close[0]), (rf_net, at))

        # 4. Incremental RUDY
        demand = np.zeros((nx, ny))
        contrib: dict[tuple[int, int], list[tuple[float, str]]] = {}
        for net, members in by_net.items():
            if net in self.ground or net in self.rf_nets or len(members) < 2:
                continue
            cells = (
                self._rudy_per_net[net]
                if not full and net not in touched_nets and net in self._rudy_per_net
                else self._net_rudy_cells(members, x0, y0, nx, ny, t)
            )
            for i, j, val in cells:
                demand[i, j] += val
                contrib.setdefault((i, j), []).append((val, net))

        return _assemble_critique(
            Critique(), hops_list, escape_items, crossings, near_limiter,
            demand, contrib, x0, y0, t, self.route_layers, self.max_over_pct,
            self.cfg, weights, self.board, by_net, by_ref, self.ground,
        )


def smps_hot_loop_mm2(
    board: Board,
    switch_nets: set[str] | list[str] | tuple[str, ...],
    *,
    input_cap_prefix: str = "C",
) -> dict[str, float]:
    """Estimate SMPS switching hot-loop bounding area (mm^2) across switch-node + input-cap pads."""
    sw_set = {str(n) for n in switch_nets if n}
    if not sw_set:
        return {}
    _AUX_SUFFIX_RE = re.compile(r"(?i)(?:_SS|_COMP|_ITH|_FB|_INT|_INTVCC|_RT|_BST|_BOOT|_SYNC|_EN|_PG|_MODE)$")
    pads = board.all_pads()
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        ref = p["name"].split(".", 1)[0]
        by_ref.setdefault(ref, []).append(p)
    out: dict[str, float] = {}
    for net in sorted(sw_set):
        sw_pads = [p for p in pads if p["net"] == net]
        if not sw_pads:
            continue
        sw_refs = {p["name"].split(".", 1)[0] for p in sw_pads}
        ic_refs = [
            r for r in sw_refs
            if re.match(r"^(?:U|Q|IC)", r, re.I)
        ]
        ic_rails: set[str] = set()
        for r in ic_refs:
            for p in by_ref.get(r, ()):
                pn = str(p.get("net") or "")
                if pn and pn != net and pn.upper() != "GND":
                    ic_rails.add(pn)
        # Prefer genuine power-rail nets over soft-start/comp/bootstrap auxiliary pins.
        power_rails = {rn for rn in ic_rails if not _AUX_SUFFIX_RE.search(rn)} or ic_rails
        if not ic_refs:
            # Fallback for minimal synthetic boards without a U*/Q*/IC* switch ref:
            # share any non-GND, non-SW net with parts on the switch node.
            for r in sw_refs:
                for p in by_ref.get(r, ()):
                    pn = str(p.get("net") or "")
                    if pn and pn != net and pn.upper() != "GND":
                        power_rails.add(pn)
        pts = [(p["x"], p["y"]) for p in sw_pads]
        cx = sum(x for x, _ in pts) / len(pts)
        cy = sum(y for _, y in pts) / len(pts)
        max_dist = 10.0 if ic_refs else 6.0
        candidates: list[tuple[float, list[dict]]] = []
        for ref, rpads in by_ref.items():
            if not ref.startswith(input_cap_prefix):
                continue
            nets_on = {str(p.get("net") or "") for p in rpads}
            if not any(n.upper() == "GND" for n in nets_on):
                continue
            if not (nets_on & power_rails):
                continue
            rx = sum(p["x"] for p in rpads) / len(rpads)
            ry = sum(p["y"] for p in rpads) / len(rpads)
            d = math.hypot(rx - cx, ry - cy)
            if d <= max_dist:
                candidates.append((d, rpads))
        # Include the nearest matching input-decoupling capacitor, plus a second parallel
        # Cin cap only when it sits within +2.5 mm of the nearest cap (same local bank).
        candidates.sort(key=lambda item: item[0])
        if candidates:
            d0 = candidates[0][0]
            selected = [candidates[0]]
            if len(candidates) > 1 and candidates[1][0] <= d0 + 2.5:
                selected.append(candidates[1])
            for _d, rpads in selected:
                pts.extend((p["x"], p["y"]) for p in rpads)
        xs = [x for x, _ in pts]
        ys = [y for _, y in pts]
        out[net] = round(max(0.0, max(xs) - min(xs)) * max(0.0, max(ys) - min(ys)), 2)
    return out


def bga_escape_pressure(
    board: Board,
    *,
    min_pins: int = 16,
    ring_mm: float = 3.0,
    sectors: int = 16,
) -> dict[str, dict]:
    """Measure fraction of a high-pin-count IC's perimeter escape ring blocked by neighboring parts."""
    pads = board.all_pads()
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        ref = p["name"].split(".", 1)[0]
        by_ref.setdefault(ref, []).append(p)
    boxes: dict[str, tuple[float, float, float, float]] = {}
    for ref, rpads in by_ref.items():
        x0 = min(p["x"] - p.get("hw", 0.25) for p in rpads)
        y0 = min(p["y"] - p.get("hh", 0.25) for p in rpads)
        x1 = max(p["x"] + p.get("hw", 0.25) for p in rpads)
        y1 = max(p["y"] + p.get("hh", 0.25) for p in rpads)
        boxes[ref] = (x0, y0, x1, y1)
    out: dict[str, dict] = {}
    for ref, rpads in sorted(by_ref.items()):
        if len(rpads) < min_pins:
            continue
        x0, y0, x1, y1 = boxes[ref]
        cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        r_probe = 0.5 * max(x1 - x0, y1 - y0) + ring_mm
        blocked = 0
        for s in range(sectors):
            ang = 2.0 * math.pi * s / sectors
            px = cx + r_probe * math.cos(ang)
            py = cy + r_probe * math.sin(ang)
            if any(
                oref != ref and (ox0 - 0.25 <= px <= ox1 + 0.25 and oy0 - 0.25 <= py <= oy1 + 0.25)
                for oref, (ox0, oy0, ox1, oy1) in boxes.items()
            ):
                blocked += 1
        frac = blocked / max(sectors, 1)
        out[ref] = {"pin_count": len(rpads), "blocked_fraction": round(frac, 3), "congested": frac > 0.75}
    return out
