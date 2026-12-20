"""Board current and temperature fields: from a .kicad_pcb to boardfield and back.

`power` screens each rail with a resistor network and IPC-2221. It can't see pours, current crowding or
neighbouring copper. This rasterises every layer of the board and solves the fields directly. The board is never written: zones are filled on a copy, since a stored fill can be stale.
"""
from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

from . import toolchain
from .pcbfile import Board, _child, _val


def _edge_bbox(board: Board) -> list[float]:
    xs, ys = [], []
    for node in board.tree:
        if isinstance(node, list) and node and node[0] in ("gr_line", "gr_rect", "gr_arc", "gr_poly", "gr_circle"):
            if _val(node, "layer") != "Edge.Cuts":
                continue
            for key in ("start", "end", "mid", "center"):
                c = _child(node, key)
                if c:
                    xs.append(float(c[1]))
                    ys.append(float(c[2]))
            pts = _child(node, "pts")
            for xy in (x for x in (pts or []) if isinstance(x, list) and x[0] == "xy"):
                xs.append(float(xy[1]))
                ys.append(float(xy[2]))
    if not xs:
        for t in board.tracks:
            xs += [t.start[0], t.end[0]]
            ys += [t.start[1], t.end[1]]
        for p in board.all_pads():
            xs.append(p["x"])
            ys.append(p["y"])
    if not xs:
        raise ValueError("the board has no outline and no copper")
    return [min(xs), min(ys), max(xs), max(ys)]


def _extract_outline_polys(board: Board) -> list[list[list[float]]]:
    """Extract closed Edge.Cuts polygon contours (gr_poly or chained gr_line loops)."""
    polys: list[list[list[float]]] = []
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for node in board.tree:
        if not (isinstance(node, list) and node and _val(node, "layer") == "Edge.Cuts"):
            continue
        if node[0] == "gr_poly":
            pts_n = _child(node, "pts")
            pts = [[float(xy[1]), float(xy[2])] for xy in (pts_n or []) if isinstance(xy, list) and xy[0] == "xy"]
            if len(pts) >= 3:
                polys.append(pts)
        elif node[0] == "gr_line":
            s = _child(node, "start")
            e = _child(node, "end")
            if s and e:
                segs.append(((round(float(s[1]), 4), round(float(s[2]), 4)), (round(float(e[1]), 4), round(float(e[2]), 4))))
    # Chain closed gr_line loops only when non-rectangular (more than 4 segments or not axis-aligned rect).
    if len(segs) > 4:
        used = [False] * len(segs)
        for i in range(len(segs)):
            if used[i]:
                continue
            used[i] = True
            loop = [list(segs[i][0]), list(segs[i][1])]
            while True:
                cur = (loop[-1][0], loop[-1][1])
                nxt = None
                for j, (a, b) in enumerate(segs):
                    if used[j]:
                        continue
                    if math.hypot(a[0] - cur[0], a[1] - cur[1]) < 0.02:
                        nxt = (j, b)
                        break
                    if math.hypot(b[0] - cur[0], b[1] - cur[1]) < 0.02:
                        nxt = (j, a)
                        break
                if nxt is None:
                    break
                used[nxt[0]] = True
                if math.hypot(nxt[1][0] - loop[0][0], nxt[1][1] - loop[0][1]) < 0.02:
                    if len(loop) >= 3:
                        polys.append(loop)
                    break
                loop.append([nxt[1][0], nxt[1][1]])
    return polys


def _stack(board: Board) -> tuple[list[dict], list[float]]:
    """Copper layers top to bottom, and the laminate between each pair, from the board's stackup."""
    setup = _child(board.tree, "setup")
    stackup = _child(setup, "stackup") if setup else None
    layers, gaps, gap = [], [], 0.0
    for item in (x for x in (stackup or []) if isinstance(x, list) and x[0] == "layer"):
        kind = str(_val(item, "type") or "")
        thick = float(_val(item, "thickness") or 0.0)
        if kind == "copper":
            if layers:
                gaps.append(gap)
            gap = 0.0
            layers.append({"name": item[1], "thickness_um": thick * 1000})
        elif layers and thick > 0:
            gap += thick
    if not layers:
        layers = [{"name": "F.Cu", "thickness_um": 35.0}, {"name": "B.Cu", "thickness_um": 35.0}]
        gaps = [1.5]
    return layers, gaps


def _drills(board: Board) -> dict[str, float]:
    out = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        props = [x for x in fp if isinstance(x, list) and x[0] == "property" and len(x) > 2 and x[1] == "Reference"]
        ref = props[0][2] if props else "?"
        for pad in (x for x in fp if isinstance(x, list) and x[0] == "pad"):
            drill = _child(pad, "drill")
            if drill:
                sizes = [v for v in drill[1:] if not isinstance(v, list) and v != "oval"]
                if sizes:
                    out[f"{ref}.{pad[1]}"] = float(sizes[0])
    return out


def _zones(board: Board, index: dict[str, int]) -> list[dict]:
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    polys = []
    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] == "zone"):
            continue
        net = _val(node, "net_name") or numbered.get(_val(node, "net", ""), _val(node, "net", "")) or ""
        for fill in (x for x in node if isinstance(x, list) and x and x[0] == "filled_polygon"):
            layer = _val(fill, "layer")
            pts = _child(fill, "pts")
            if layer not in index or not pts:
                continue
            xy = [[float(p[1]), float(p[2])] for p in pts if isinstance(p, list) and p[0] == "xy"]
            if len(xy) >= 3:
                polys.append({"layer": index[layer], "net": net, "pts": xy})
    return polys


SINKS = ("U", "IC", "Q", "A")      # parts that use a rail's current, rather than pass it on
OFF_BOARD = ("J", "P")             # connectors: current that reaches one (a bias-T feeding an active antenna) leaves the board


def _ref(pad_name: str) -> str:
    return pad_name.rsplit(".", 1)[0]


def _sink_of(load: str, pads: list[dict], rail_net: str) -> str:
    """The active part a load's current ends in, followed through series resistors and chokes. A connector if it reaches
    no active part but one (the current leaves the board), else the load's own part."""
    sink = _sink_through(load, pads, rail_net, SINKS)
    if sink == _ref(load) and not sink.startswith(SINKS):
        return _sink_through(load, pads, rail_net, OFF_BOARD)
    return sink


def _sink_through(load: str, pads: list[dict], rail_net: str, ends: tuple) -> str:
    on_net: dict[str, list[str]] = {}
    nets_of: dict[str, list[tuple[str, str]]] = {}
    for p in pads:
        if p["net"]:
            on_net.setdefault(p["net"], []).append(p["name"])
            nets_of.setdefault(_ref(p["name"]), []).append((p["name"], p["net"]))
    start = _ref(load)
    if start.startswith(ends):
        return start
    seen, frontier = {start}, [(start, load)]
    while frontier:
        following = []
        for ref, entry in frontier:
            for name, net in nets_of.get(ref, []):
                if name == entry or net == rail_net or net.upper() in ("GND", "AGND", "DGND", "PGND"):
                    continue
                for other in on_net.get(net, []):
                    who = _ref(other)
                    if who in seen:
                        continue
                    if who.startswith(ends):
                        return who
                    if who[0] in "RL" and len(nets_of.get(who, [])) == 2:
                        seen.add(who)
                        following.append((who, other))
        frontier = following
    return start


def part_heat(pads: list[dict], rails: list[dict], supply_v: float, overrides: dict | None = None) -> dict[str, dict]:
    """The DC power each part takes from the stated load currents, all of it counted as heat, which errs on the hot side.

    A part's current is charged at its rail's `volts`, or at `supply_v` for a rail that doesn't say. Currents add within
    a rail. The same current can be listed on two rails in series, such as a supply and the bias net it feeds, so a part
    takes the largest across rails rather than the sum. A regulator whose output rail gives `volts` is charged what it
    drops, (V_in - V_out) x I_out, plus any current it takes beyond what it passes on, at V_in: its output's power is
    already charged to the parts that use it. Current that reaches a connector leaves the board (a bias-T feeding an
    active antenna) and isn't heat here; it's listed under the connector with no watts. `overrides` gives a part's watts
    directly, and 0 leaves it out.
    """
    per_rail: list[dict[str, float]] = []
    volts = [float(rail["volts"]) if rail.get("volts") is not None else float(supply_v) for rail in rails]
    for rail in rails:
        here: dict[str, float] = {}
        for load, amps in rail["loads"].items():
            sink = _sink_of(load, pads, rail["net"])
            here[sink] = here.get(sink, 0.0) + float(amps)
        per_rail.append(here)
    out = {}
    for ref in {r for here in per_rail for r in here}:
        k = max(range(len(rails)), key=lambda i: per_rail[i].get(ref, 0.0) * volts[i])
        amps = per_rail[k].get(ref, 0.0)
        if ref.startswith(OFF_BOARD):
            out[ref] = {"amps": round(amps, 6), "watts": 0.0, "source": "leaves the board"}
            continue
        out[ref] = {"amps": round(amps, 6), "watts": round(amps * volts[k], 5), "volts": volts[k], "source": "stated current"}
    for i, rail in enumerate(rails):
        regulator = _ref(str(rail.get("source", "")))
        if rail.get("volts") is None or not regulator.startswith(SINKS):
            continue
        i_out = sum(float(a) for a in rail["loads"].values())
        feeds = [k for k in range(len(rails)) if k != i and per_rail[k].get(regulator)]
        v_in = max((volts[k] for k in feeds), default=float(supply_v))
        i_in = max((per_rail[k][regulator] for k in feeds), default=i_out)
        watts = max(v_in - volts[i], 0.0) * i_out + max(i_in - i_out, 0.0) * v_in
        out[regulator] = {"amps": round(i_in, 6), "watts": round(watts, 5), "source": f"regulator, {v_in:g} V to {volts[i]:g} V"}
    for ref, watts in (overrides or {}).items():
        out[ref] = {"amps": None, "watts": float(watts), "source": "given"}
    return {r: v for r, v in out.items() if v["watts"] > 0 or v["source"] == "leaves the board"}


def still_air_h(watts: float, area_m2: float, ambient_c: float = 25.0, emissivity: float = 0.9) -> dict:
    """Natural convection plus radiation for a board in still air, at the rise its own heat would drive. Both sides, in W/m2K.

    One fixed coefficient can't serve every board: convection is stronger on a small plate, and radiation grows with temperature. A figure
    of 10 put a 168 mm2 buck rated for 2 A continuous well past any silicon limit. Conduction out through connectors and wires isn't
    included, so a small board still reads somewhat hot.
    """
    side = area_m2 ** 0.5
    rise = 20.0
    h = 10.0
    for _ in range(40):
        kelvin, ambient = ambient_c + rise + 273.15, ambient_c + 273.15
        convection = 1.42 * (max(rise, 0.1) / side) ** 0.25         # laminar natural convection on a vertical plate
        radiation = emissivity * 5.67e-8 * (kelvin ** 2 + ambient ** 2) * (kelvin + ambient)
        h = convection + radiation
        rise = 0.5 * rise + 0.5 * watts / (2 * area_m2 * h)
    return {"h_w_m2k": round(h, 2), "convection": round(convection, 2), "radiation": round(radiation, 2), "average_rise_c": round(rise, 1)}


def heated_parts(pads: list[dict], heat: dict[str, dict]) -> list[dict]:
    """Each heated part as boardfield takes it: a box over its pads."""
    parts = []
    for ref, h in sorted(heat.items()):
        own = [p for p in pads if _ref(p["name"]) == ref]
        if not own:
            raise ValueError(f"thermal part {ref} isn't on the board")
        x1, x2 = min(p["x"] - p["hw"] for p in own), max(p["x"] + p["hw"] for p in own)
        y1, y2 = min(p["y"] - p["hh"] for p in own), max(p["y"] + p["hh"] for p in own)
        parts.append({"name": ref, "layer": min(own[0]["layers"]), "x": (x1 + x2) / 2, "y": (y1 + y2) / 2, "hw": (x2 - x1) / 2, "hh": (y2 - y1) / 2, "watts": h["watts"]})
    return parts


def _via_geometry(board, index, gaps, construction):
    """Translate KiCad endpoints into inclusive, stack-ordered copper indices."""
    unknown = set(construction) - {"through", "blind", "buried", "micro"}
    if unknown:
        raise ValueError(f"unknown via construction types {sorted(unknown)}")
    for kind, spec in construction.items():
        if not isinstance(spec, dict) or set(spec) - {"plating_um", "copper_filled"}:
            raise ValueError(f"invalid {kind} via construction")
    vias = []
    stack_matches = list(index) == board.copper_layers() and bool(board.dielectric_gaps_mm())
    full = [0, len(index) - 1]
    for track in board.tracks:
        if track.kind != "via":
            continue
        endpoints = track.layers
        if not endpoints and track.via_type == "through":
            endpoints = ("F.Cu", "B.Cu")
        if len(endpoints) != 2 or any(layer not in index for layer in endpoints):
            raise ValueError(f"unknown via span {endpoints} at {track.start}")
        span = sorted(index[layer] for layer in endpoints)
        first, last = span
        if first == last or (track.via_type == "micro" and last != first + 1):
            raise ValueError(f"invalid {track.via_type} via span {endpoints} at {track.start}")
        kind = track.via_type
        if kind != "micro":
            if span == full:
                kind = "through"
            elif first > 0 and last < full[1]:
                kind = "buried"
            else:
                kind = "blind"
        if kind != "through" and not stack_matches:
            raise ValueError("HDI thermal modelling requires a declared copper stackup")
        if any(not math.isfinite(d) or d <= 0 for d in gaps[first:last]):
            raise ValueError(f"missing dielectric thickness for {endpoints}")
        spec = construction.get(kind, {})
        plating = float(spec.get("plating_um", 25))
        filled = spec.get("copper_filled", False)
        if not isinstance(filled, bool) or not math.isfinite(plating) or plating <= 0:
            raise ValueError(f"invalid {kind} via construction")
        if not 0 < track.drill <= track.width:
            raise ValueError(f"invalid via drill at {track.start}")
        vias.append({"net": track.net, "x": track.start[0], "y": track.start[1], "size": track.width,
                     "drill": track.drill, "span": span, "kind": kind, "plating_um": plating, "copper_filled": filled})
    return vias


def export_problem(board_path: Path, rails: list[dict], parts: list[dict] | None = None, settings: dict | None = None) -> dict:
    """The boardfield problem for a board file, as it stands. Pass a filled copy to include pours."""
    board = Board(board_path)
    layers, gaps = _stack(board)
    index = {x["name"]: i for i, x in enumerate(layers)}
    tracks = [
        {"layer": index[t.layer], "net": t.net, "a": list(a), "b": list(b), "w": t.width}
        for t in board.tracks
        if t.kind != "via" and t.layer in index
        for a, b in t.to_chords(max_chord_mm=0.25)
    ]
    settings = dict(settings or {})
    construction = settings.pop("via_construction", {})
    use_outline = bool(settings.pop("use_board_outline", False))
    thermal_sinks = list(settings.pop("sinks", []) or [])
    vias = _via_geometry(board, index, gaps, construction)
    drills = _drills(board)
    pads = []
    for p in board.all_pads():
        on = list(range(len(layers))) if "*.Cu" in p["layers"] else [index[x] for x in p["layers"] if x in index]
        if on:
            pads.append({"name": p["name"], "net": p["net"], "layers": on, "x": p["x"], "y": p["y"],
                         "hw": p["hw"], "hh": p["hh"], "drill": drills.get(p["name"], 0.0)})
    norm_parts = []
    for part in parts or []:
        lyr = part.get("layer", 0)
        if isinstance(lyr, str):
            lyr_idx = 0 if lyr == "*.Cu" else index.get(lyr, 0)
            norm_parts.append({**part, "layer": lyr_idx})
        else:
            norm_parts.append(part)
    outline_polys = _extract_outline_polys(board) if (use_outline or any(isinstance(n, list) and n and n[0] == "gr_poly" and _val(n, "layer") == "Edge.Cuts" for n in board.tree)) else []
    prob = {"bbox": _edge_bbox(board), "layers": layers, "dielectrics_mm": gaps, "tracks": tracks, "vias": vias,
            "pads": pads, "polys": _zones(board, index), "rails": rails, "parts": norm_parts,
            "settings": {"dx_mm": 0.1, **(settings or {})}}
    if outline_polys:
        prob["outline_polys"] = outline_polys
    if thermal_sinks:
        prob["thermal_sinks"] = thermal_sinks
    return prob


def fill_copy(board_path: Path, out: Path) -> Path:
    """A copy with zones filled now, so that pours match the copper. The original isn't touched."""
    for ext in (".kicad_pro", ".kicad_prl", ".kicad_dru"):
        if board_path.with_suffix(ext).exists():
            shutil.copy(board_path.with_suffix(ext), out.with_suffix(ext))
    r = toolchain.kicad_op("fill_zones", board_path, out, timeout=900)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"zone fill failed: {(r.stdout + r.stderr).strip()[-300:]}")
    return out


def run_field(problem: dict, work: Path, backend: str = "cpu", png: Path | None = None, timeout: int = 3600) -> dict:
    """Run boardfield. Returns its result. Raises if it can't run, so a crash can't read as a cool board."""
    binary = Path(toolchain.paths()["boardfield"])
    if not binary.exists():
        raise RuntimeError(f"boardfield isn't built at {binary}")
    work.mkdir(parents=True, exist_ok=True)
    src, out = work / "field_problem.json", work / "field_result.json"
    src.write_text(json.dumps(problem))
    out.unlink(missing_ok=True)
    cmd = [binary, src, "--backend", backend, "-o", out]
    if png:
        cmd += ["--png", png]
    r = toolchain.run(cmd, timeout=timeout)
    if r.returncode not in (0, 1) or not out.exists():
        raise RuntimeError(f"boardfield failed with exit {r.returncode}: {r.stderr.strip()[-300:]}")
    result = json.loads(out.read_text())[-1]
    if any("span" in via for via in problem.get("vias", [])) and result.get("via_model_version") != 1:
        raise RuntimeError("rebuild boardfield with HDI span support before using via results")
    return result


def _ramp(t: float) -> str:
    """boardfield's dark-to-hot ramp, so the scale matches the picture."""
    r, g, b = min(t * 2.2, 1.0), min(max((t - 0.4) * 2.0, 0.0), 1.0), min(max((t - 0.75) * 4.0, 0.0), 1.0)
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(20 + b * 235):02x}"


def heat_svg(png: Path, result: dict, bbox: list[float], board_path: Path, out: Path, title: str) -> Path:
    """The heat map with what makes it readable: the board edge, each part and its reference, the hotspot, and a scale in C.

    The colours are boardfield's own picture. The scale runs from the coolest cell to the hottest, as the picture does,
    so it reads only when boardfield reported that range.
    """
    import base64
    import html
    lo, hi = result.get("png_rise_range_c") or (None, None)
    ambient = float(result.get("hotspot", {}).get("temp_c", 0) - result.get("hotspot", {}).get("rise_c", 0))
    x1, y1, x2, y2 = bbox
    scale = 640 / max(x2 - x1, 1e-6)                     # px per mm
    w, h = (x2 - x1) * scale, (y2 - y1) * scale
    pad, bar = 40, 90
    width, height = w + 2 * pad + bar, h + 2 * pad + 30
    def at(x, y):
        return pad + (x - x1) * scale, pad + 30 + (y - y1) * scale
    image = base64.b64encode(Path(png).read_bytes()).decode()
    parts: dict[str, list] = {}
    for p in Board(board_path).all_pads():
        parts.setdefault(p["name"].split(".")[0], []).append(p)
    body = [f'<rect width="{width:.0f}" height="{height:.0f}" fill="#ffffff"/>',
            f'<text x="{pad}" y="24" font-size="15" font-weight="600">{html.escape(title)}</text>',
            f'<image x="{pad}" y="{pad + 30}" width="{w:.1f}" height="{h:.1f}" preserveAspectRatio="none" style="image-rendering:pixelated" '
            f'href="data:image/png;base64,{image}"/>',
            f'<rect x="{pad}" y="{pad + 30}" width="{w:.1f}" height="{h:.1f}" fill="none" stroke="#222" stroke-width="1.5"/>']
    for ref, pads in sorted(parts.items()):
        xs = [q["x"] - q["hw"] for q in pads] + [q["x"] + q["hw"] for q in pads]
        ys = [q["y"] - q["hh"] for q in pads] + [q["y"] + q["hh"] for q in pads]
        (ax, ay), (bx, by) = at(min(xs), min(ys)), at(max(xs), max(ys))
        body.append(f'<rect x="{ax:.1f}" y="{ay:.1f}" width="{bx - ax:.1f}" height="{by - ay:.1f}" fill="none" stroke="#fff" stroke-opacity="0.8" stroke-width="1"/>')
        body.append(f'<text x="{(ax + bx) / 2:.1f}" y="{ay - 3:.1f}" font-size="10" text-anchor="middle" fill="#fff" stroke="#000" stroke-width="2.5" paint-order="stroke">{html.escape(ref)}</text>')
    spot = result.get("hotspot") or {}
    if spot:
        sx, sy = at(spot["x"], spot["y"])
        body.append(f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="6" fill="none" stroke="#00e0ff" stroke-width="2"/>')
        body.append(f'<text x="{sx + 9:.1f}" y="{sy + 4:.1f}" font-size="11" fill="#00e0ff" stroke="#000" stroke-width="2.5" paint-order="stroke">'
                    f'{spot["temp_c"]:.1f} C, rise {spot["rise_c"]:.1f} C</text>')
    bx0, by0 = pad + w + 20, pad + 30
    stops = "".join(f'<stop offset="{k / 10:.1f}" stop-color="{_ramp(1 - k / 10)}"/>' for k in range(11))
    body.append(f'<defs><linearGradient id="ramp" x1="0" y1="0" x2="0" y2="1">{stops}</linearGradient></defs>')
    body.append(f'<rect x="{bx0}" y="{by0}" width="18" height="{h:.1f}" fill="url(#ramp)" stroke="#222"/>')
    if lo is not None:
        for k in range(5):
            t = k / 4
            y = by0 + h * (1 - t)
            rise = lo + (hi - lo) * t
            body.append(f'<text x="{bx0 + 24}" y="{y + 4:.1f}" font-size="11">{ambient + rise:.1f} C</text>')
            body.append(f'<text x="{bx0 + 24}" y="{y + 16:.1f}" font-size="9" fill="#666">rise {rise:.1f}</text>')
    else:
        body.append(f'<text x="{bx0 + 24}" y="{by0 + 12}" font-size="11">no scale: boardfield gave no range</text>')
    body.append(f'<text x="{pad}" y="{height - 10:.0f}" font-size="11" fill="#444">{x2 - x1:.1f} x {y2 - y1:.1f} mm, {ambient:.0f} C ambient. '
                f'Hottest layer at each point. A solver estimate, not a measurement</text>')
    out.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" font-family="sans-serif">{"".join(body)}</svg>\n')
    return out


def qualify_candidate(path, work, power, thermal_cfg, required_nets):
    """Check the saved, refilled candidate against explicit DC and steady-state limits."""
    def positive(value, name):
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} requires a positive finite value")
        return value

    rails = power.get("rails", [])
    limits = {rail["net"]: rail for rail in rails}
    if not rails or len(limits) != len(rails) or set(required_nets) - limits.keys():
        raise ValueError("each reinforced rail requires a unique source and load contract")
    rise_limit = positive(thermal_cfg["max_rise_c"], "max_rise_c")
    for rail in rails:
        positive(rail["max_drop_mv"], "max_drop_mv")
        if not rail["loads"] or rail["source"] in rail["loads"]:
            raise ValueError(f"invalid load endpoints on {rail['net']}")
        for load, current in rail["loads"].items():
            positive(current, load)
    board = Board(path)
    if not board.dielectric_gaps_mm():
        raise ValueError("thermal qualification requires a declared stackup")
    settings = {k: thermal_cfg[k] for k in ("dx_mm", "thermal_dx_mm", "sublayers", "h_w_m2k",
                "k_in_plane", "k_through", "ambient_c", "coupled", "via_construction") if k in thermal_cfg}
    problem = export_problem(path, rails, thermal_cfg.get("parts"), settings)
    layers = [layer["name"] for layer in problem["layers"]]
    if layers != board.copper_layers() or any(t["thickness_um"] <= 0 for t in problem["layers"]):
        raise ValueError("incomplete thermal stackup")
    for rail in rails:
        for name in [rail["source"], *rail["loads"]]:
            pads = [p for p in problem["pads"] if p["name"] == name]
            if len(pads) != 1 or pads[0]["net"] != rail["net"]:
                raise ValueError(f"ambiguous or disconnected rail endpoint {name}")
    result = run_field(problem, work)
    rise = result["hotspot"]["rise_c"]
    if not result["converged"] or not abs(result["energy_error_pct"]) <= 1:
        raise ValueError("thermal solve failed convergence or energy balance")
    if not 0 <= rise <= rise_limit:
        raise ValueError(f"thermal rise {rise} C exceeds {rise_limit} C or is invalid")
    if len(result["rails"]) != len(rails) or {r["net"] for r in result["rails"]} != set(limits):
        raise ValueError("incomplete boardfield rail results")
    for measured in result["rails"]:
        net = measured["net"]
        rail = limits[net]
        drops = measured["drops_mv"]
        if measured["unreached"] or set(drops) != set(rail["loads"]) or not abs(measured["balance_error_pct"]) <= 1:
            raise ValueError(f"{net} failed connectivity or power balance")
        if any(not 0 <= drop <= float(rail["max_drop_mv"]) for drop in drops.values()):
            raise ValueError(f"{net} exceeds voltage drop limit {drops}")
        if "max_a_per_mm" in rail and not 0 <= measured["peak_a_per_mm"] <= positive(rail["max_a_per_mm"], net):
            raise ValueError(f"{net} exceeds sheet current limit")
    return {"rise_c": rise, "rails": result["rails"], "grid": result["grid"], "via_counts": via_counts(problem)}


def via_counts(problem):
    from collections import Counter

    return dict(Counter(v["kind"] for v in problem.get("vias", [])))
