"""Ground vias for a generated board: welded to ground pads before routing, fence and stitching after.

Positions come from true pad shapes and angles, read through pcbnew. KiCad's DRC has the last word: a via it
objects to is removed and the objection doesn't reach the board. A pad left without its via is reported.
"""
from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import yaml

from . import rf_rules, route_classes, toolchain
from .pcbfile import Board

VIA, DRILL = 0.62, 0.254     # 0.183 mm annular ring: outer annulus welds cleanly while drill wall keeps >= 0.18 mm LPI dam
RADIUS = VIA / 2
CLEAR = 0.2                 # copper to copper, the net class
STUB = 0.25                 # short full-width bridge strap for tangent annulus weld / fine-pitch stub
WELD_HOLE_GAP_MM = 0.18     # minimum LPI solder-mask dam between SMD pad copper edge and open via drill wall
# Historical name kept as alias: positive overlap when hole_gap < annular_ring; slightly <= 0 when hole_gap >= annular_ring
WELD = RADIUS - DRILL / 2 - WELD_HOLE_GAP_MM
HOLE_PITCH = 0.6            # via to via, centres


def tangent_weld_offset_mm(via_d: float = VIA, drill_d: float = DRILL, hole_gap_mm: float = WELD_HOLE_GAP_MM) -> float:
    """Center offset beyond an SMD pad edge so the drill wall stays >= hole_gap_mm behind the LPI mask dam."""
    return float(drill_d) / 2.0 + float(hole_gap_mm)


def paddle_paste_windows(
    pad_w: float,
    pad_h: float,
    via_offsets: list[tuple[float, float]] | None = None,
    *,
    via_drill: float = DRILL,
    target_ratio: float = 0.50,
    clearance_mm: float = 0.15,
) -> list[dict]:
    """Return 40-60% segmented paste stencil windows inside an exposed paddle avoiding open thermal via barrels."""
    pad_w, pad_h = float(pad_w), float(pad_h)
    margin = 0.08
    usable_w = max(0.0, pad_w - 2.0 * margin)
    usable_h = max(0.0, pad_h - 2.0 * margin)
    if usable_w < 0.25 or usable_h < 0.25:
        return []
    keepout_r = float(via_drill) / 2.0 + float(clearance_mm)
    vias = list(via_offsets or ())
    nx = 2 if usable_w >= 1.1 else 1
    ny = 2 if usable_h >= 1.1 else 1
    if usable_w >= 2.2:
        nx = 3
    if usable_h >= 2.2:
        ny = 3
    cell_w = usable_w / nx
    cell_h = usable_h / ny
    scale = math.sqrt(max(0.40, min(0.60, float(target_ratio))))
    windows = []
    for ix in range(nx):
        for iy in range(ny):
            cx = -usable_w / 2.0 + (ix + 0.5) * cell_w
            cy = -usable_h / 2.0 + (iy + 0.5) * cell_h
            ww = max(0.20, cell_w * scale)
            wh = max(0.20, cell_h * scale)
            # Shrink/skip any pane overlapped by a thermal via drill + pull-back clearance
            if any(abs(cx - vx) < ww / 2.0 + keepout_r and abs(cy - vy) < wh / 2.0 + keepout_r for vx, vy in vias):
                # Pull pane slightly inward away from nearest via center if room remains, else split/shrink
                ww2, wh2 = cell_w * 0.52, cell_h * 0.52
                if ww2 >= 0.20 and wh2 >= 0.20 and not any(
                    abs(cx - vx) < ww2 / 2.0 + keepout_r * 0.7 and abs(cy - vy) < wh2 / 2.0 + keepout_r * 0.7
                    for vx, vy in vias
                ):
                    ww, wh = ww2, wh2
                else:
                    continue
            windows.append({"cx": round(cx, 4), "cy": round(cy, 4), "w": round(ww, 4), "h": round(wh, 4)})
    if not windows:
        # Single edge-recessed window pair along perimeter when central drills pack tightly
        ww = round(min(usable_w * 0.35, usable_w), 4)
        wh = round(min(usable_h * 0.72, usable_h), 4)
        if ww >= 0.20 and wh >= 0.20:
            windows.append({"cx": 0.0, "cy": 0.0, "w": ww, "h": wh})
    return windows
PLACEMENT_FAULTS = {"clearance", "hole_clearance", "hole_to_hole", "shorting_items", "items_not_allowed",
                    "copper_edge_clearance", "tracks_crossing", "track_dangling"}


def _op(*args) -> dict:
    r = toolchain.kicad_op(*args, timeout=600)
    lines = toolchain.json_lines(r.stdout)
    if r.returncode != 0 or not lines:
        raise RuntimeError(f"{args[0]} failed: {(r.stdout + r.stderr).strip()[-300:]}")
    return lines[-1]


def _facts(board: Path, work: Path) -> dict:
    out = work / "board_facts.json"
    _op("board_facts", board, out)
    return json.loads(out.read_text())


def _to_pad(pad: dict, x: float, y: float) -> tuple[float, float]:
    """A board point in the pad's own axes. KiCad's angles run clockwise on screen, with y down."""
    t = math.radians(pad["rot"])
    dx, dy = x - pad["x"], y - pad["y"]
    return dx * math.cos(t) - dy * math.sin(t), dx * math.sin(t) + dy * math.cos(t)


def _from_pad(pad: dict, u: float, v: float) -> tuple[float, float]:
    t = math.radians(pad["rot"])
    return pad["x"] + u * math.cos(t) + v * math.sin(t), pad["y"] - u * math.sin(t) + v * math.cos(t)


def pad_gap(pad: dict, x: float, y: float) -> float:
    u, v = _to_pad(pad, x, y)
    du, dv = max(abs(u) - pad["w"] / 2, 0.0), max(abs(v) - pad["h"] / 2, 0.0)
    return math.hypot(du, dv)


def _nearest_on_seg(p: tuple, a: tuple, b: tuple) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / max(dx * dx + dy * dy, 1e-12)))
    return a[0] + t * dx, a[1] + t * dy


def _seg_gap(p: tuple, a: tuple, b: tuple) -> float:
    ax, ay, bx, by = *a, *b
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / max(dx * dx + dy * dy, 1e-12)))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


class Field:
    """What a new ground via must stay clear of."""

    def __init__(self, facts: dict, tracks: list, vias: list[tuple], lines: list[tuple]):
        self.foreign = [p for p in facts["pads"] if p["net"] != "GND"]
        self.tracks = tracks        # (a, b, half width)
        self.vias = list(vias)
        self.lines = lines          # planned copper that isn't laid yet: (a, b, half width)
        self.x1, self.y1, self.x2, self.y2 = facts["outline"]
        self.keepouts = [k["pts"] for k in facts.get("keepouts") or [] if len(k["pts"]) >= 3]
        # Every drilled pad is a hole, whatever its net. A footprint's own ground holes (a land pattern's vias, a filter's
        # plated ground holes) aren't foreign copper, but a new via's drill must still keep its distance from them.
        self.holes = [(p["x"], p["y"], p["drill"]) for p in facts["pads"] if (p.get("drill") or 0) > 0]

    def clear(self, x: float, y: float) -> bool:
        reach = RADIUS + CLEAR
        margin = RADIUS + 0.55
        if not (self.x1 + margin <= x <= self.x2 - margin and self.y1 + margin <= y <= self.y2 - margin):
            return False
        # A pad's own clearance, where its land pattern sets one, replaces the net class's.
        if any(pad_gap(p, x, y) < RADIUS + max(CLEAR, p.get("clearance") or 0.0) for p in self.foreign):
            return False
        # KiCad flags a via that so much as overlaps a rule area forbidding vias, so the whole ring must stay out.
        if any(_in_polygon(x, y, pts) or _polygon_gap(x, y, pts) < RADIUS for pts in self.keepouts):
            return False
        if any(_seg_gap((x, y), a, b) < reach + hw for a, b, hw in self.tracks + self.lines):
            return False
        # The same edge-to-edge gap as two of these vias at their pitch.
        if any(math.hypot(x - hx, y - hy) < (DRILL + d) / 2 + HOLE_PITCH - DRILL for hx, hy, d in self.holes):
            return False
        return all(math.hypot(x - vx, y - vy) >= HOLE_PITCH for vx, vy in self.vias)


def _in_polygon(x: float, y: float, pts: list) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _polygon_gap(x: float, y: float, pts: list) -> float:
    return min(_seg_gap((x, y), a, b) for a, b in zip(pts, pts[1:] + pts[:1]))


def _stub_clear(field: Field, a: tuple, b: tuple) -> bool:
    """A stub's sampled points clear foreign pads and the planned runs."""
    reach = STUB / 2 + CLEAR
    for k in range(9):
        q = (a[0] + (b[0] - a[0]) * k / 8, a[1] + (b[1] - a[1]) * k / 8)
        if any(pad_gap(x, *q) < STUB / 2 + max(CLEAR, x.get("clearance") or 0.0) for x in field.foreign):
            return False
        if any(_seg_gap(q, s, e) < reach + hw for s, e, hw in field.lines):
            return False
    return True


def _planned_lines(bench: dict, facts: dict, board: Board | None = None) -> list[tuple]:
    """The straight RF and bias runs the router will lay, and each tap's stub onto them.

    Given the board, an RF hop that `route_classes.plan_hop` must lead out of a pad, past its own part, before it bends is planned as
    those runs, so that no via lands where the line will go."""
    at = {f"{p['ref']}.{p['pad']}": (p["x"], p["y"]) for p in facts["pads"]}
    hw = bench["rf_line_width_mm"] / 2
    lines = []
    escapes = {}
    if board is not None:
        pads = board.all_pads()
        by_name = {p["name"]: p for p in pads}
        obstacles = route_classes.Obstacles(board, "F.Cu", CLEAR)
        courtyards = board.courtyards()
        for net, entry, leave in bench["chain"]:
            if entry in by_name and leave in by_name:
                run, escaped = route_classes.plan_hop(net, by_name[entry], by_name[leave], 2 * hw, [0.3, 0.25, 0.2], obstacles,
                                                      pads=pads, courtyards=courtyards, clearance=CLEAR)
                if escaped:
                    escapes[(net, entry, leave)] = [(tuple(x["start"]), tuple(x["end"])) for x in run]
    for net, entry, leave in [*bench["chain"], *(bench.get("extra_chains") or [])]:
        a, b = at[entry], at[leave]
        for start, end in escapes.get((net, entry, leave), [(a, b)]):
            lines.append((start, end, hw))
        for pin in bench["nets"][net]:
            if pin not in (entry, leave):
                # A tap beside the line joins it square on, as `route_classes.plan_tap` lays it, at the nearest point of the run.
                lines.append((at[pin], _nearest_on_seg(at[pin], a, b), hw))
    return lines


def _candidates(pad: dict, bias_from: tuple, *, hole_gap_mm: float = WELD_HOLE_GAP_MM) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Points on each edge of a pad at tangent-annulus mask-dam distance, sorted away from the RF line first.

    Returns tuples of ((vx, vy), (edge_x, edge_y)) so callers can emit a copper bridge strap if off >= RADIUS.
    """
    out = []
    half_w, half_h = pad["w"] / 2, pad["h"] / 2
    off = tangent_weld_offset_mm(VIA, DRILL, hole_gap_mm)
    along_v = [0.0] + [s * d for d in (0.2, 0.4, 0.6, 0.8) if d < half_h for s in (1, -1)]
    along_u = [0.0] + [s * d for d in (0.2, 0.4, 0.6, 0.8) if d < half_w for s in (1, -1)]
    for v in along_v:
        out.append((_from_pad(pad, half_w + off, v), _from_pad(pad, half_w, v)))
        out.append((_from_pad(pad, -half_w - off, v), _from_pad(pad, -half_w, v)))
    for u in along_u:
        out.append((_from_pad(pad, u, half_h + off), _from_pad(pad, u, half_h)))
        out.append((_from_pad(pad, u, -half_h - off), _from_pad(pad, u, -half_h)))
    return sorted(out, key=lambda item: -min(_seg_gap(item[0], a, b) for a, b, _ in bias_from) if bias_from else 0)


def _load(p) -> tuple[dict, dict]:
    bench = yaml.safe_load((p.root / "board_description.yaml").read_text())
    return bench, bench["layout"].get("ground") or {}


def rf_nets(p, bench: dict) -> tuple[set[str], set[str]]:
    """The RF nets rf_layout judges, as (fenced, planed). Its fence and pad audits read the description's chain, or the
    chains file without one; its plane check reads every net in the chains file, which can list more (a board's LO
    distribution, say) than the description's chain."""
    listed: list[str] = []
    name = p.section("rf").get("chains")
    if name and (p.root / name).exists():
        from .scripts.kicad_pcb import load_chains
        listed = [c[0] for c in load_chains(p.root / name)[0]]
    fenced = {c[0] for c in bench.get("chain") or []} or set(listed)
    return fenced, fenced | set(listed)


def _write_vias(board: Path, points: list[tuple], locked: bool, work: Path) -> None:
    spec = work / "new_vias.json"
    spec.write_text(json.dumps([{"x": round(x, 4), "y": round(y, 4), "size": VIA, "drill": DRILL, "net": "GND", "locked": locked}
                                for x, y in points]))
    _op("add_vias", board, spec, board)


def maker_patterns(bench: dict, facts: dict, cfg: dict, rf_layout: dict | None = None) -> dict:
    """The ground vias each part's maker draws, from `rf_rules.LAND_PATTERNS`, and an RF connector's, which fill its
    ground pads. What the description says about a part wins."""
    parts = bench.get("parts") or {}
    footprints = (bench.get("layout") or {}).get("footprints") or {}
    per_pad = cfg.get("per_pad") or {}
    connector = {**rf_rules.DEFAULTS, **(rf_layout or {})}["connector_ground_vias"]
    by_ref: dict[str, dict] = {}
    for pad in facts["pads"]:
        by_ref.setdefault(pad["ref"], {})[pad["pad"]] = pad
    paddle, counts, under = dict(cfg.get("paddle") or {}), {}, []
    for ref, pads in by_ref.items():
        if ref not in per_pad and rf_rules.is_rf_connector({**(parts.get(ref) or {}), "footprint": footprints.get(ref, "")}):
            for number, pad in pads.items():
                if pad["net"] == "GND" and f"{ref}.{number}" not in per_pad:
                    counts[f"{ref}.{number}"] = connector
        part_info = parts.get(ref) or {}
        rule = rf_rules.land_pattern(part_info.get("mpn") or part_info.get("value"))
        if not rule:
            continue
        for number, grid in rule.get("paddle", {}).items():
            if number in pads and pads[number]["net"] == "GND":
                paddle.setdefault(f"{ref}.{number}", list(grid))
        for number, pad in pads.items():
            want = rule.get("pins", {}).get(number, rule.get("per_ground_pin"))
            if want and pad["net"] == "GND":
                counts[f"{ref}.{number}"] = want
        # A row under a limiter's body sits between an RF pad and a ground pad, so only `mid` needs both pads to be ground.
        pairs = [*[pair for pair in rule.get("mid", []) if pair[0] in pads and pair[1] in pads and pads[pair[0]]["net"] == "GND" == pads[pair[1]]["net"]],
                 *[pair for row in rule.get("under", []) for pair in row]]
        for a, b in pairs:
            if a in pads and b in pads:
                under.append((f"{ref} under the body", ((pads[a]["x"] + pads[b]["x"]) / 2, (pads[a]["y"] + pads[b]["y"]) / 2)))
    return {"paddle": paddle, "counts": {**counts, **per_pad}, "under": under}


def _part_watts_map(bench: dict) -> dict[str, float]:
    """Per-reference power dissipation estimate (W) from thermal.part_watts and high-current rails."""
    proj = bench.get("project") or {}
    watts: dict[str, float] = {}
    for ref, w in ((proj.get("thermal") or {}).get("part_watts") or {}).items():
        if isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0:
            watts[str(ref)] = float(w)
    # Estimate thermal need from rails when part_watts wasn't explicitly stated.
    for rail in proj.get("rails") or []:
        if not isinstance(rail, dict):
            continue
        volts = float(rail.get("volts") or 0.0)
        for pin, amps in (rail.get("loads") or {}).items():
            if not isinstance(amps, (int, float)) or amps < 0.25:
                continue
            ref = str(pin).split(".", 1)[0]
            est_w = float(amps) * max(volts * 0.25, 1.0)
            watts[ref] = max(watts.get(ref, 0.0), est_w)
    return watts


def auto_thermal_paddles(bench: dict, facts: dict, existing_paddles: dict, rf_layout: dict) -> tuple[dict, dict]:
    """Automatically assign thermal/ground via arrays to GND exposed pads >= thermal_ep_min_mm
    and scale perimeter vias for high-dissipation non-EP parts.
    """
    min_ep = float(rf_layout.get("thermal_ep_min_mm", rf_rules.DEFAULTS["thermal_ep_min_mm"]))
    pitch = max(HOLE_PITCH + 0.1, float(rf_layout.get("thermal_via_pitch_mm", rf_rules.DEFAULTS["thermal_via_pitch_mm"])))
    w_per_via = max(0.05, float(rf_layout.get("thermal_watts_per_via", rf_rules.DEFAULTS["thermal_watts_per_via"])))
    watts_by_ref = _part_watts_map(bench)
    parts = bench.get("parts") or {}
    footprints = (bench.get("layout") or {}).get("footprints") or {}

    auto_paddles: dict[str, list[int]] = {}
    extra_counts: dict[str, int] = {}
    by_ref: dict[str, list[dict]] = {}
    for pad in facts["pads"]:
        by_ref.setdefault(pad["ref"], []).append(pad)

    for ref, own in by_ref.items():
        if rf_rules.is_rf_connector({**(parts.get(ref) or {}), "footprint": footprints.get(ref, "")}):
            continue
        watts = watts_by_ref.get(ref, 0.0)
        has_ep = False
        for pad in own:
            if pad["net"] != "GND":
                continue
            name = f"{ref}.{pad['pad']}"
            if name in existing_paddles:
                has_ep = True
                continue
            if pad["w"] >= min_ep and pad["h"] >= min_ep and (pad.get("drill") or 0) <= 0:
                has_ep = True
                usable_w = max(0.0, pad["w"] - VIA - 0.1)
                usable_h = max(0.0, pad["h"] - VIA - 0.1)
                max_cols = max(1, int(math.floor(usable_w / pitch)) + 1)
                max_rows = max(1, int(math.floor(usable_h / pitch)) + 1)
                need_vias = max(2 if (max_cols * max_rows >= 2) else 1, math.ceil(watts / w_per_via) if watts > 0 else 4)
                # Prefer a balanced cols x rows grid up to physical pad capacity.
                cols = min(max_cols, max(1, math.ceil(math.sqrt(need_vias * (pad["w"] / max(pad["h"], 1e-3))))))
                rows = min(max_rows, max(1, math.ceil(need_vias / cols)))
                while cols * rows < need_vias and (cols < max_cols or rows < max_rows):
                    if cols <= rows and cols < max_cols:
                        cols += 1
                    elif rows < max_rows:
                        rows += 1
                    else:
                        cols += 1
                auto_paddles[name] = [cols, rows]
        if watts >= 0.25 and not has_ep:
            want = max(2, min(4, math.ceil(watts / 0.25)))
            for pad in own:
                if pad["net"] == "GND" and (pad.get("drill") or 0) <= 0:
                    extra_counts[f"{ref}.{pad['pad']}"] = want
    return auto_paddles, extra_counts


def pad_vias(p) -> dict:
    """Vias at each ground pad (F.Cu, B.Cu, and thermal EPs), before routing, placed so that the RF and bias runs stay free."""
    bench, cfg = _load(p)
    work = p.root / ".edaloop"
    work.mkdir(exist_ok=True)
    facts = _facts(p.board, work)
    lines = _planned_lines(bench, facts, Board(p.board))
    field = Field(facts, [], [], lines)
    placed, bare, stubs = [], [], []
    rf_layout = {**rf_rules.DEFAULTS, **p.section("rf_layout")}
    hole_gap_mm = float(rf_layout.get("via_weld_hole_gap_mm", WELD_HOLE_GAP_MM))
    twin_shunts = bool(rf_layout.get("shunt_twin_weld_vias", True))
    shunt_gnd_pads: set[str] = set()
    if twin_shunts:
        pads_by_ref: dict[str, list[dict]] = {}
        for pad in facts["pads"]:
            pads_by_ref.setdefault(pad["ref"], []).append(pad)
        for ref, own in pads_by_ref.items():
            if len(own) == 2 and any(q["net"] == "GND" for q in own) and any(q["net"] and q["net"] != "GND" for q in own):
                for q in own:
                    if q["net"] == "GND" and (q.get("drill") or 0) <= 0:
                        shunt_gnd_pads.add(f"{ref}.{q['pad']}")
    patterned = maker_patterns(bench, facts, cfg, rf_layout)
    auto_paddles, extra_thermal = auto_thermal_paddles(bench, facts, patterned["paddle"], rf_layout)
    all_paddles = {**auto_paddles, **patterned["paddle"]}
    # Datasheet / thermal EP patterns first: vias inside a part's paddle, collision-checked against holes/keepouts/vias.
    for name, (cols, rows) in all_paddles.items():
        pad = next((x for x in facts["pads"] if f"{x['ref']}.{x['pad']}" == name), None)
        if pad is None:
            continue
        got_pad = 0
        for i in range(cols):
            for j in range(rows):
                u = (i - (cols - 1) / 2) * max((pad["w"] - VIA) / max(cols - 1, 1), HOLE_PITCH if cols > 1 else 0)
                v = (j - (rows - 1) / 2) * max((pad["h"] - VIA) / max(rows - 1, 1), HOLE_PITCH if rows > 1 else 0)
                x, y = _from_pad(pad, u, v)
                if field.clear(x, y):
                    placed.append((x, y))
                    field.vias.append((x, y))
                    got_pad += 1
        if got_pad < cols * rows:
            bare.append({"pad": name, "wanted": cols * rows, "placed": got_pad})
    # Vias the maker draws under the body, tented. A site that's taken slides a little before it's given up.
    for name, (x0, y0) in patterned["under"]:
        for dx, dy in ((0, 0), (0.15, 0), (-0.15, 0), (0, 0.15), (0, -0.15), (0.3, 0), (-0.3, 0), (0, 0.3), (0, -0.3)):
            if field.clear(x0 + dx, y0 + dy):
                placed.append((x0 + dx, y0 + dy))
                field.vias.append((x0 + dx, y0 + dy))
                break
        else:
            bare.append({"pad": name, "wanted": 1, "placed": 0})
    paddles = set(all_paddles)
    counts = dict(patterned["counts"])
    for k, v in extra_thermal.items():
        cur = counts.get(k)
        if cur is None or (isinstance(cur, int) and cur < v):
            counts[k] = v
    for pad in facts["pads"]:
        name = f"{pad['ref']}.{pad['pad']}"
        if pad["net"] != "GND" or name in paddles or not (pad.get("front") or pad.get("back")):
            continue
        default_ask = 2 if name in shunt_gnd_pads else 1
        asked = counts.get(name, counts.get(pad["ref"], default_ask))
        # "fill" takes every welded site that clears. Short of the floor, it's reported like any other count.
        fill = str(asked).lower() == "fill"
        want = math.inf if fill else int(asked)
        need = int(rf_layout["connector_ground_min_vias"]) if fill else (1 if name in shunt_gnd_pads and name not in counts else want)
        got = 0
        pad_layer = "F.Cu" if pad.get("front", True) else "B.Cu"
        off_now = tangent_weld_offset_mm(VIA, DRILL, hole_gap_mm)
        for (x, y), (ex, ey) in _candidates(pad, [(a, b, h) for a, b, h in lines], hole_gap_mm=hole_gap_mm):
            if got >= want:
                break
            if field.clear(x, y):
                placed.append((x, y))
                field.vias.append((x, y))
                if off_now >= RADIUS - 0.015:
                    stubs.append({"net": "GND", "start": [round(ex, 4), round(ey, 4)],
                                  "end": [round(x, 4), round(y, 4)], "width": STUB, "layer": pad_layer})
                got += 1
        if got < need:
            # A fine-pitch pin has no room for a welded via. Take a short stub off its end to the nearest via that fits.
            long_u = pad["w"] >= pad["h"]
            half = (pad["w"] if long_u else pad["h"]) / 2
            stub_layer = "F.Cu" if pad.get("front", True) else "B.Cu"
            for reach, sideways in sorted(((r, s) for r in (0.35, 0.45, 0.55, 0.7, 0.85) for s in (0.0, 0.1, -0.1, 0.2, -0.2, 0.3, -0.3, 0.4, -0.4)),
                                          key=lambda x: math.hypot(*x)):
                for sign in (1, -1):
                    u, v = (sign * (half + reach), sideways) if long_u else (sideways, sign * (half + reach))
                    a = _from_pad(pad, sign * half if long_u else 0.0, 0.0 if long_u else sign * half)
                    x, y = _from_pad(pad, u, v)
                    if got < need and field.clear(x, y) and _stub_clear(field, a, (x, y)):
                        placed.append((x, y))
                        field.vias.append((x, y))
                        stubs.append({"net": "GND", "start": [round(a[0], 4), round(a[1], 4)],
                                      "end": [round(x, 4), round(y, 4)], "width": STUB, "layer": stub_layer})
                        got += 1
        if got < need:
            bare.append({"pad": name, "wanted": "fill" if fill else want, "placed": got})
    _write_vias(p.board, placed, True, work)
    if stubs:
        spec = work / "ground_stubs.json"
        spec.write_text(json.dumps(stubs))
        _op("add_locked", p.board, spec, p.board)
    return {"vias": len(placed), "stubs": len(stubs), "thermal_paddles": sorted(all_paddles), "short_of_target": bare}


def _prune(board: Path, work: Path) -> dict:
    """KiCad's DRC decides. Any GND via it objects to goes, and the check repeats."""
    removed = 0
    for _ in range(6):
        summary = route_classes.drc_summary(board)
        data = json.loads(board.with_suffix(".drc.json").read_text())
        bad = []
        for v in data["violations"]:
            if v["severity"] != "error":
                continue
            # Objections to where a via sits. A size or rule objection means the project is wrong, and
            # removing vias would pass DRC by deleting the ground. That has to stay visible as an error.
            if v["type"] not in PLACEMENT_FAULTS:
                continue
            for item in v.get("items", []):
                if item["description"].startswith("Via") and "[GND]" in item["description"] and "pos" in item:
                    bad.append((item["pos"]["x"], item["pos"]["y"]))
                    break
        if not bad:
            return {"removed": removed, **summary}
        spec = work / "bad_vias.json"
        spec.write_text(json.dumps(bad))
        removed += _op("remove_vias", board, spec, board)["removed"]
    return {"removed": removed, **route_classes.drc_summary(board)}


def tap_voids(pads: list[dict], chain: list, grow_mm: float, line_width_mm: float) -> list[dict]:
    """Where to clear the plane under the pads of parts hanging off the RF line.

    A choke's pad is wider than the line, so over a near plane it's a shunt capacitor. Clearing the plane beneath it trades that for the
    plane below, which is much further away. A part's own lands on the path are left, since its datasheet was measured on them.
    """
    out = []
    for row in chain:
        net, entry, leave = row[0], str(row[1]), str(row[2])
        for pad in pads:
            name = f"{pad['ref']}.{pad['pad']}"
            if pad["net"] != net or name in (entry, leave) or min(pad["w"], pad["h"]) <= line_width_mm * 1.3:
                continue
            w, h = pad["w"] / 2 + grow_mm, pad["h"] / 2 + grow_mm
            out.append({"pad": name, "pts": [list(_from_pad(pad, u, v)) for u, v in ((w, h), (-w, h), (-w, -h), (w, -h))]})
    return out


def compute_pad_antipad_grow_mm(
    pad_w_mm: float,
    pad_h_mm: float,
    line_w_mm: float,
    h1_mm: float,
    h2_mm: float,
    er: float = 4.3,
    target_ohm: float = 50.0,
) -> float:
    """Analytical cutout margin around a wide RF pad over an upper reference plane (h1) dropping to (h1+h2)."""
    del er, target_ohm
    w_pad = max(min(float(pad_w_mm), float(pad_h_mm)), float(line_w_mm))
    excess = max(0.0, w_pad - float(line_w_mm))
    # Empirical fringing compensation proportional to deeper-plane span (h1 + h2) + pad excess width
    raw = 0.08 + 0.14 * max(0.0, float(h1_mm) + float(h2_mm)) * 0.5 + 0.15 * excess
    return round(max(0.08, min(0.35, raw)), 3)


def rf_pad_antipads(
    pads: list[dict],
    chain: list,
    line_width_mm: float,
    stackup_gaps_mm: list[float] | dict[tuple[str, str], float],
    *,
    ref_layer: str = "In1.Cu",
    copper_layers: tuple[str, ...] = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"),
    grow_mm: float | None = None,
    include_series_pads: bool = False,
    width_ratio: float = 1.3,
) -> list[dict]:
    """Compute reference-plane ground cutouts under wide SMD pads hanging off RF traces when a lower plane exists."""
    layers = list(copper_layers)
    if ref_layer not in layers or len(layers) < 3:
        return []
    r_idx = layers.index(ref_layer)
    if r_idx == 0 or r_idx >= len(layers) - 1:
        return []
    if isinstance(stackup_gaps_mm, dict):
        h1_mm = float(stackup_gaps_mm.get((layers[0], ref_layer)) or stackup_gaps_mm.get((layers[r_idx - 1], ref_layer), 0.2))
        h2_mm = float(stackup_gaps_mm.get((ref_layer, layers[r_idx + 1]), 0.0))
    else:
        gaps = [float(x) for x in stackup_gaps_mm]
        h1_mm = sum(gaps[:r_idx]) if r_idx <= len(gaps) else 0.2
        h2_mm = gaps[r_idx] if r_idx < len(gaps) else 0.0
    if h2_mm <= 0.0:
        return []

    out = []
    seen: set[str] = set()
    for row in chain:
        net, entry, leave = row[0], str(row[1]), str(row[2])
        for pad in pads:
            if not pad.get("front", True):
                continue
            name = f"{pad['ref']}.{pad['pad']}"
            if name in seen or pad.get("net") != net:
                continue
            is_endpoint = name in (entry, leave)
            ratio = 1.5 if (is_endpoint and include_series_pads) else width_ratio
            if is_endpoint and not include_series_pads:
                continue
            if min(float(pad["w"]), float(pad["h"])) <= line_width_mm * ratio:
                continue
            seen.add(name)
            g = float(grow_mm) if grow_mm is not None else compute_pad_antipad_grow_mm(pad["w"], pad["h"], line_width_mm, h1_mm, h2_mm)
            w, h = pad["w"] / 2.0 + g, pad["h"] / 2.0 + g
            out.append({
                "pad": name,
                "net": net,
                "layer": ref_layer,
                "grow_mm": round(g, 3),
                "name": f"rf_pad_antipad:{name}",
                "pts": [list(_from_pad(pad, u, v)) for u, v in ((w, h), (-w, h), (-w, -h), (w, -h))],
            })
    return out


def fill_fence(field: Field, board: Board, facts: dict, nets: set, pitch: float, placed: list, rounds: int = 6,
               cfg: dict | None = None) -> int:
    """Close the fence: put a ground via in each gap and hole wherever one is legal, nearest the fence line first, until nothing changes.

    Sites are searched 0.02 mm apart along the line, since a legal site between two trunks can be 0.03 mm wide, and out from the trace's edge
    in 0.06 mm steps. One new via can close two gaps, so it runs again. KiCad's DRC still has the last word on each via, in `_prune`.
    """
    cfg = {**rf_rules.DEFAULTS, **(cfg or {})}
    added = 0
    for _ in range(rounds):
        extra = [(x, y, RADIUS) for x, y in placed]
        open_ = rf_rules.fence_gaps(board.tracks, facts["pads"], nets, pitch, float(cfg["fence_band_mm"]), extra) + \
            rf_rules.fence_holes(board.tracks, facts["pads"], facts["courtyards"], nets, pitch, float(cfg["fence_line_mm"]), extra)
        progress = False
        for g in open_:
            (x1, y1), (ux, uy), side, w = g["start"], g["dir"], g["side"], g["width"]
            a, c = g["s"]
            mid = (a + c) / 2
            sites = []
            for i in range(201):
                s = mid + (i // 2) * 0.02 * (1 if i % 2 else -1)
                if g["kind"] == "gap" and not (a + 0.3 <= s <= c - 0.3):
                    continue
                for k in range(16):
                    lateral = w / 2 + CLEAR + 0.01 + RADIUS + 0.02 + 0.06 * k
                    sites.append((abs(s - mid) + 0.5 * (lateral - w / 2), x1 + ux * s - uy * lateral * side, y1 + uy * s + ux * lateral * side))
            for _, x, y in sorted(sites):
                x, y = round(x, 2), round(y, 2)      # vias are written to 0.01 mm, so a site is judged where it will land
                if field.clear(x, y):
                    placed.append((x, y))
                    field.vias.append((x, y))
                    added += 1
                    progress = True
                    break
        if not progress:
            break
    return added


class FinishRefused(RuntimeError):
    """finish won't start: there's no route to adopt, or adopting it would throw away a change to the board."""


def board_changed_since_route(board: Path, routed: Path) -> bool:
    """Whether the board was changed after `route --by-class` read it, so adopting the route would throw the change away.

    The route records the board it started from, and finish records the board it wrote, so either can be replaced. A
    route made before that record falls back to the files' times."""
    from .route_classes import SOURCE, file_sha256
    now = file_sha256(board)
    if now == file_sha256(routed):
        return False
    record = routed.parent / SOURCE
    if record.exists():
        known = json.loads(record.read_text())
        # A finish that stopped partway left the board as finish wrote it, so the next finish may start it again.
        return not known.get("finishing") and now not in (known.get("board_sha256"), known.get("finished_sha256"))
    return board.stat().st_mtime > routed.stat().st_mtime


def _note_finish(routed: Path, **fields) -> None:
    from .route_classes import SOURCE
    record = routed.parent / SOURCE
    known = json.loads(record.read_text()) if record.exists() else {}
    record.write_text(json.dumps({**known, **fields}))


def finish(p, as_is: bool = False) -> dict:
    """Bring the by-class route back, then add the RF fence and stitching around the real copper.

    The route is copied over the board. If the board was changed since the route read it, finish stops rather than
    throw that away. `as_is` finishes the board as it is instead, for a board routed or edited after `route --by-class`."""
    with toolchain.ipc_session():
        return _finish_impl(p, as_is=as_is)


def _corner_guard_sites(segs: list, gap: float) -> list[tuple[float, float]]:
    """Inner & outer guard-via candidate points at bends (>10 deg) along same-net F.Cu RF traces."""
    out = []
    for i, a in enumerate(segs):
        for b in segs[i + 1:]:
            if a.net != b.net or a.layer != b.layer:
                continue
            for pa, qa in ((a.start, a.end), (a.end, a.start)):
                for pb, qb in ((b.start, b.end), (b.end, b.start)):
                    if math.dist(pa, pb) > 0.02:
                        continue
                    v1 = (qa[0] - pa[0], qa[1] - pa[1])
                    v2 = (qb[0] - pb[0], qb[1] - pb[1])
                    n1, n2 = math.hypot(*v1), math.hypot(*v2)
                    if n1 < 0.05 or n2 < 0.05:
                        continue
                    u1, u2 = (v1[0] / n1, v1[1] / n1), (v2[0] / n2, v2[1] / n2)
                    dot = max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1]))
                    # Straight continuation gives dot ~ -1 (vectors point opposite ways out of vertex).
                    if dot < -math.cos(math.radians(10.0)):
                        continue
                    bx, by = u1[0] + u2[0], u1[1] + u2[1]
                    bn = math.hypot(bx, by)
                    offset = max(a.width, b.width) / 2 + gap + RADIUS + 0.08
                    if bn > 1e-4:
                        ux, uy = bx / bn, by / bn
                        out.append((pa[0] + ux * offset, pa[1] + uy * offset))
                        out.append((pa[0] - ux * offset, pa[1] - uy * offset))
    return out


def place_rf_fence(
    board: Board,
    facts: dict,
    field: Field,
    rf_nets_set: set[str],
    pitch: float,
    gap: float,
    rf_layout: dict | None = None,
) -> tuple[list[tuple[float, float]], int, int]:
    """Place RF ground fence vias along every RF segment >= fence_min_seg_mm, at corners, and fill gaps/holes."""
    cfg = {**rf_rules.DEFAULTS, **(rf_layout or {})}
    min_seg = float(cfg.get("fence_min_seg_mm", 0.25))
    placed: list[tuple[float, float]] = []
    rf_segs = [t for t in board.tracks if t.kind != "via" and t.net in rf_nets_set and t.layer == "F.Cu"]
    for t in rf_segs:
        (ax, ay), (bx, by) = t.start, t.end
        length = math.hypot(bx - ax, by - ay)
        if length < min_seg:
            continue
        ux, uy = (bx - ax) / length, (by - ay) / length
        offset = t.width / 2 + gap + RADIUS + 0.05
        count = max(1, math.ceil(length / pitch))
        step = length / count
        for k in range(count):
            for side in (1, -1):
                # A site that's taken slides along the line, or out a little from the pour's edge, before it's given up.
                for slide, out in ((0, 0), (0.25, 0), (-0.25, 0), (0, 0.15), (0.25, 0.15), (-0.25, 0.15), (0.4, 0), (-0.4, 0), (0, 0.3)):
                    s = (k + 0.5 + slide) * step
                    x, y = ax + ux * s - side * uy * (offset + out), ay + uy * s + side * ux * (offset + out)
                    # A tented via beside the line can sit under a part's body, as long as it clears the pads.
                    if 0 <= s <= length and field.clear(x, y):
                        placed.append((x, y))
                        field.vias.append((x, y))
                        break
    for cx, cy in _corner_guard_sites(rf_segs, gap):
        cx_r, cy_r = round(cx, 2), round(cy, 2)
        if field.clear(cx_r, cy_r):
            placed.append((cx_r, cy_r))
            field.vias.append((cx_r, cy_r))
    fence = len(placed)
    filled_in = fill_fence(field, board, facts, rf_nets_set, pitch, placed, cfg=cfg)
    return placed, fence, filled_in


def fence_rf(
    board_path: Path,
    bench: dict,
    rf_layout: dict | None,
    rf_nets_set: set[str],
    work: Path,
    locked: bool = True,
) -> dict:
    """Place and lock RF ground-via fence right after Stage 1 RF routing so HSI/Power/Signal must route around it."""
    work.mkdir(parents=True, exist_ok=True)
    board = Board(board_path)
    facts = _facts(board_path, work)
    tracks = [((t.start[0], t.start[1]), (t.end[0], t.end[1]), t.width / 2) for t in board.tracks if t.kind != "via" and t.net != "GND"]
    foreign_vias = [t for t in board.tracks if t.kind == "via" and t.net != "GND"]
    tracks += [((t.start[0], t.start[1]), (t.start[0], t.start[1]), t.width / 2) for t in foreign_vias]
    ground = [(t.start[0], t.start[1]) for t in board.tracks if t.kind == "via" and t.net == "GND"]
    field = Field(facts, tracks, ground, [])
    cfg = {**rf_rules.DEFAULTS, **(rf_layout or {})}
    high_ghz = bench["band_mhz"][1] / 1000 if bench.get("band_mhz") else None
    g_cfg = (bench.get("layout") or {}).get("ground") or {}
    pitch = float(g_cfg.get("fence_pitch_mm") or cfg.get("fence_pitch_mm")
                  or rf_rules.fence_pitch(high_ghz, float((bench.get("project") or {}).get("eps_eff", 3.25))))
    gap = float((bench.get("layout") or {}).get("pour_clearance_mm", 0.3))
    placed, fence, filled_in = place_rf_fence(board, facts, field, rf_nets_set, pitch, gap, cfg)
    if placed:
        _write_vias(board_path, placed, locked, work)
        pruned = _prune(board_path, work)
    else:
        pruned = {"removed": 0}
    return {"fence_vias": fence, "fence_fill_vias": filled_in, **pruned}


def _finish_impl(p, as_is: bool = False) -> dict:
    bench, cfg = _load(p)
    work = p.root / ".edaloop"
    routed = work / "route_classes" / "3_signal.kicad_pcb"
    if not as_is:
        if not routed.exists():
            raise FinishRefused("no by-class route to finish. Run `edaloop route --by-class` first, or `edaloop finish --as-is` "
                               "to finish the board as it is")
        if board_changed_since_route(p.board, routed):
            raise FinishRefused(f"{p.board.name} has changed since `edaloop route --by-class` read it, and finish would replace it "
                               f"with {routed.relative_to(p.root)}, losing the change. Route again, write the change to that file "
                               f"too, or run `edaloop finish --as-is` to finish {p.board.name} as it is")
        shutil.copy(routed, p.board)
        _note_finish(routed, finishing=True)
    board = Board(p.board)
    facts = _facts(p.board, work)
    tracks = [((t.start[0], t.start[1]), (t.end[0], t.end[1]), t.width / 2) for t in board.tracks if t.kind != "via" and t.net != "GND"]
    foreign_vias = [t for t in board.tracks if t.kind == "via" and t.net != "GND"]
    tracks += [((t.start[0], t.start[1]), (t.start[0], t.start[1]), t.width / 2) for t in foreign_vias]
    ground = [(t.start[0], t.start[1]) for t in board.tracks if t.kind == "via" and t.net == "GND"]
    field = Field(facts, tracks, ground, [])
    yards = facts["courtyards"]

    def under_part(x: float, y: float) -> bool:
        return any(c["x1"] - RADIUS < x < c["x2"] + RADIUS and c["y1"] - RADIUS < y < c["y2"] + RADIUS for c in yards)

    rf_layout = {**rf_rules.DEFAULTS, **p.section("rf_layout")}
    high_ghz = bench["band_mhz"][1] / 1000 if bench.get("band_mhz") else None
    pitch = float(cfg.get("fence_pitch_mm") or rf_layout.get("fence_pitch_mm") or rf_rules.fence_pitch(high_ghz, float((bench.get("project") or {}).get("eps_eff", 3.25))))
    gap = float(bench["layout"].get("pour_clearance_mm", 0.3))
    rf, planed = rf_nets(p, bench)
    placed, fence, filled_in = place_rf_fence(board, facts, field, rf, pitch, gap, rf_layout)
    grid = float(cfg.get("stitch_pitch_mm", 4.0))
    x1, y1, x2, y2 = facts["outline"]
    y = y1 + 1.2
    while y < y2 - 1.0:
        x = x1 + 1.2
        while x < x2 - 1.0:
            if not under_part(x, y) and field.clear(x, y):
                placed.append((x, y))
                field.vias.append((x, y))
            x += grid
        y += grid
    _write_vias(p.board, placed, False, work)
    pruned = _prune(p.board, work)
    voids = []
    if bench["layout"].get("tap_plane_void_mm") is not None:
        voids = tap_voids(facts["pads"], bench["chain"], float(bench["layout"]["tap_plane_void_mm"]), float(bench["rf_line_width_mm"]))
        spec = work / "plane_voids.json"
        spec.write_text(json.dumps({"layer": "In1.Cu", "voids": voids}))
        _op("add_voids", p.board, spec, p.board)
    elif bench["layout"].get("auto_pad_antipads", True):
        ref_layer = (cfg.get("reference_layers") or p.section("route").get("reference_layers") or ["In1.Cu"])[0]
        b_now = Board(p.board)
        voids = rf_pad_antipads(
            facts["pads"], bench["chain"], float(bench["rf_line_width_mm"]), b_now.dielectric_gaps_mm(),
            ref_layer=ref_layer, copper_layers=tuple(b_now.copper_layers() or ("F.Cu", "B.Cu")),
        )
        if voids:
            spec = work / "plane_voids.json"
            spec.write_text(json.dumps({"layer": ref_layer, "voids": voids}))
            _op("add_voids", p.board, spec, p.board)
    # An unused inner pad beside any line the plane check judges cuts an antipad into the plane under it.
    strip = _op("strip_inner_pads", p.board, ",".join(sorted(planed)), 1.0, p.board)
    stripped = strip["changed"]
    silk = _op("place_silk", p.board, p.board)
    filled = work / "filled.kicad_pcb"
    _op("fill_zones", p.board, filled)
    shutil.copy(filled, p.board)
    if not as_is:
        from .route_classes import file_sha256
        _note_finish(routed, finishing=False, finished_sha256=file_sha256(p.board))
    final = Board(p.board)
    layout = {**rf_rules.DEFAULTS, **p.section("rf_layout")}
    still = rf_rules.fence_gaps(final.tracks, facts["pads"], rf, pitch, float(layout["fence_band_mm"])) + \
        rf_rules.fence_holes(final.tracks, facts["pads"], facts["courtyards"], rf, pitch, float(layout["fence_line_mm"]))
    return {"fence_vias": fence, "fence_fill_vias": filled_in, "fence_still_open": [{"net": x["net"], "kind": x["kind"], "at": x["at"]} for x in still],
            "stitch_vias": len(placed) - fence - filled_in, "ground_vias_now": sum(
        1 for t in Board(p.board).tracks if t.kind == "via" and t.net == "GND"), "vias_with_inner_pads_stripped": stripped,
            "inner_track_ends_centred": strip.get("track_ends_centred", 0), "vias_kept_inner_pads_to_stay_connected": strip.get("kept_pads", []), "silk_hidden": silk["hidden"], "plane_voids": [v["pad"] for v in voids], **pruned}
