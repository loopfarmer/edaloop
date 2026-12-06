"""Field-solve each RF hop as routed: its own copper, the pours and ground vias around it, and the reference plane.

The coupon check proves the line's impedance. It says nothing about a neck, a choke's pad on the line or the pad at
each end. This cuts a window around each hop from the routed board and solves it as a 2-port, so that those show up as
return loss and insertion loss. A hop is cached on its geometry: an edit elsewhere doesn't repeat its solve.

What this isn't: parts aren't modelled, so a choke is only its pad, and a port is a lumped sheet where the track leaves each
end land. Read the results as what the routing adds to the parts' datasheet figures, not as the assembled chain.
"""
from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import skrf
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from . import em_reference, ground, toolchain

UM = 1000       # clay's database units per micron


MESH_FAULTS = ("volume is 0", "MeshError")
WINDOW_RETRIES_MM = (0.37, 0.71)   # not round numbers, so the new edge doesn't land on the same copper
DEFAULT_WORKERS = 3      # each solver uses several threads itself, so more than this mostly contends
KILLED = "killed by the system"     # what _em_run says when the solver died to SIGKILL, which is most often the kernel out of memory


def hop_cache_dir(digest: str) -> Path:
    """Global content-addressed EM hop result directory (overridable with EDALOOP_HOP_CACHE)."""
    base = Path(os.environ["EDALOOP_HOP_CACHE"]).expanduser() if os.environ.get("EDALOOP_HOP_CACHE") else (toolchain.CACHE / "em_hops")
    return base / digest


def _host_memory_gb() -> float | None:
    try:
        if os.uname().sysname == "Darwin":
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2).strip()
            return int(out) / (1024 ** 3)
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemAvailable:") or line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024 ** 2)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def effective_workers(requested: int, solver_kind: str = "emerge") -> int:
    """Memory-aware cap on parallel 3D EM workers so large sweeps avoid SIGKILL OOM."""
    req = max(1, int(requested))
    avail_gb = _host_memory_gb()
    if avail_gb is None:
        return req
    per_worker = 2.0 if "openems" in str(solver_kind).lower() else 6.0
    fit = max(1, int(avail_gb // per_worker))
    return max(1, min(req, fit))


def _layer(n: int) -> dict:
    return {"Layer": n, "Datatype": 0}


def _no_holes(poly) -> list:
    """Clay polygons have no holes, so a polygon with one is split through it until none are left."""
    if poly.is_empty:
        return []
    if poly.geom_type in ("MultiPolygon", "GeometryCollection"):
        return [x for g in poly.geoms for x in _no_holes(g)]
    if poly.geom_type != "Polygon" or poly.area < 1e-6:
        return []
    if not poly.interiors:
        return [poly]
    cx = Polygon(poly.interiors[0]).centroid.x
    x1, y1, x2, y2 = poly.bounds
    return _no_holes(poly.intersection(box(x1 - 1, y1 - 1, cx, y2 + 1))) + _no_holes(poly.intersection(box(cx, y1 - 1, x2 + 1, y2 + 1)))


def pad_polygon(pad: dict) -> Polygon:
    """A pad's true outline in board millimetres."""
    w, h = pad["w"] / 2, pad["h"] / 2
    return Polygon([ground._from_pad(pad, u, v) for u, v in ((w, h), (-w, h), (-w, -h), (w, -h))])


def _snapped(points) -> list[tuple[float, float]]:
    """To 10 um. A rotated part's pad lands under a micron off the line, and a track that tilted makes a solver cut its port to half
    the width, on what it reads as a curved edge. That makes the answer depend on the mesh. Ten microns can't change a line's impedance."""
    return [(round(p[0], 2), round(p[1], 2)) for p in points]


def land_edge(pad: dict, into: tuple[float, float], tracks: list = ()) -> tuple[float, float]:
    """Where the track leaves a land, heading along the line, stepped just onto the track so that a solver reads it as on the metal.

    The line through the land's centre is used when the track is on it. A track can leave from off centre, as one drawn from a corner of a
    wide connector land does, and then the port goes where that track crosses the land's edge, since anywhere else it's on no metal."""
    land = pad_polygon(pad)
    reach = pad["w"] + pad["h"]
    ray = LineString([(pad["x"], pad["y"]), (pad["x"] + into[0] * reach, pad["y"] + into[1] * reach)])
    hit = ray.intersection(land.exterior)
    point = hit if hit.geom_type == "Point" else min(hit.geoms, key=lambda g: g.distance(Point(pad["x"], pad["y"])))
    step = 0.005
    at = (point.x + into[0] * step, point.y + into[1] * step)
    if tracks and not any(LineString([t.start, t.end]).distance(Point(at)) < t.width / 2 for t in tracks):
        crossing = _track_leaves(land, tracks, into)
        if crossing is not None:
            at = (crossing[0] + into[0] * step, crossing[1] + into[1] * step)
    return at


def _track_leaves(land: Polygon, tracks: list, into: tuple[float, float]) -> tuple[float, float] | None:
    """Where a track heading `into` crosses out of the land, or None if no track does."""
    for t in tracks:
        for near, far in ((t.start, t.end), (t.end, t.start)):
            span = math.dist(near, far)
            if span < 1e-9 or land.distance(Point(near)) >= 1e-3 or land.contains(Point(far)):
                continue
            if ((far[0] - near[0]) * into[0] + (far[1] - near[1]) * into[1]) / span < 0.9998:
                continue
            hit = LineString([near, far]).intersection(land.exterior)
            points = [hit] if hit.geom_type == "Point" else [g for g in getattr(hit, "geoms", []) if g.geom_type == "Point"]
            if points:
                p = max(points, key=lambda g: g.distance(Point(near)))
                return p.x, p.y
    return None


def leaving_direction(pad: dict, tracks: list, chord: tuple[float, float]) -> tuple[float, float]:
    """Which way the track leaves a land. On a hop that bends, the straight line to the far end misses the copper, and so would a port put on it."""
    land = pad_polygon(pad)
    leaving = []
    for t in tracks:
        for near, far in ((t.start, t.end), (t.end, t.start)):
            if land.distance(Point(near)) < 1e-3 and not land.contains(Point(far)):
                span = math.dist(near, far)
                leaving.append(((far[0] - near[0]) / span, (far[1] - near[1]) / span))
    if not leaving:
        return chord
    # A land with a tap on it has more than one track leaving. The hop runs along the one heading most towards its other end.
    d = max(leaving, key=lambda v: v[0] * chord[0] + v[1] * chord[1])
    # Keep the straight line when the track agrees with it, so that a straight hop's port doesn't move.
    return chord if d[0] * chord[0] + d[1] * chord[1] > 0.9998 else d


def direction_label(d: tuple[float, float]) -> str:
    """A port's direction points into the copper. Board y runs down and clay y runs up."""
    angle = math.degrees(math.atan2(-d[1], d[0])) % 360
    return f"R{int(round(angle / 90) * 90) % 360}"


def plane_voids(board, layer: str) -> list[Polygon]:
    """Rule areas keeping pours off a layer. The hop's reference plane has to have the same holes as the board's."""
    from .pcbfile import _child, _val
    out = []
    for zone in (x for x in board.tree if isinstance(x, list) and x and x[0] == "zone"):
        keepout = _child(zone, "keepout")
        if not keepout or _val(zone, "layer") != layer or _val(keepout, "copperpour") != "not_allowed":
            continue
        pts = _child(_child(zone, "polygon"), "pts")
        out.append(Polygon([(float(q[1]), float(q[2])) for q in pts if isinstance(q, list) and q[0] == "xy"]))
    return out


def _xy(points) -> list[int]:
    return [int(round(v)) for p in points for v in (p[0] * 1000 * UM, -p[1] * 1000 * UM)]


def _poly(p, layer: int, name: str) -> dict:
    return {"$type": "Poly", "Xy": _xy(list(p.exterior.coords)[:-1]), "Layer": _layer(layer), "Net": name}


def _track_paths(net: str, tracks: list, lands, layer: int) -> list[dict]:
    """A part's own lands are left out: its datasheet was measured on them, so counting them here counts them twice.
    The track is cut where it enters each land."""
    shapes = []
    for t in tracks:
        kept = LineString([t.start, t.end]).difference(lands) if not lands.is_empty else LineString([t.start, t.end])
        for piece in ([kept] if kept.geom_type == "LineString" else list(getattr(kept, "geoms", []))):
            if piece.length > 1e-3:
                shapes.append({"$type": "Path", "Xy": _xy(_snapped(piece.coords)), "Width": int(round(t.width * 1000 * UM)), "End": "Flush",
                               "Layer": _layer(layer), "Net": net})
    return shapes


def _ground_copper(pads: list, pours: list[Polygon], window, vias: list[tuple], layer: int) -> list[dict]:
    """Ground copper on a layer: the fill, plus ground pads in the window, which the fill may only touch."""
    grounds = [pad_polygon(x) for x in pads if x["net"] == "GND" and pad_polygon(x).intersects(window)]
    merged = unary_union([*[p.intersection(window) for p in pours], *[g.intersection(window) for g in grounds]])
    # The window can cut a patch off from its vias. Left in, it floats and resonates, which the real board doesn't do.
    return [_poly(piece, layer, "GND") for piece in _no_holes(merged) if any(piece.distance(Point(v)) < ground.RADIUS for v in vias)]


def _via(x: float, y: float, pad_mm: float, drill_mm: float, landing: int, drawn_on: int, net: str) -> dict:
    return {"$type": "Via", "X": int(round(x * 1000 * UM)), "Y": int(round(-y * 1000 * UM)), "PadSize": int(pad_mm * 1000 * UM),
            "DrillSize": int(drill_mm * 1000 * UM), "LandingLayer": _layer(landing), "Layer": _layer(drawn_on), "Net": net}


def _port_labels(entry: dict, leave: dict, tracks: tuple[list, list], layers: tuple[int, int]) -> list[dict]:
    """A port label where the track leaves each end land, on that end's own layer, with the tracks on that layer."""
    shapes = []
    span = math.dist((entry["x"], entry["y"]), (leave["x"], leave["y"])) or 1.0
    d = ((leave["x"] - entry["x"]) / span, (leave["y"] - entry["y"]) / span)
    for text, pad, chord, own, layer in (("1", entry, d, tracks[0], layers[0]), ("2", leave, (-d[0], -d[1]), tracks[1], layers[1])):
        into = leaving_direction(pad, own, chord)
        at = _snapped([land_edge(pad, into, own)])[0]
        # Snapping can pull a port that sat a few microns past the edge back onto the land, which is cut out of the model. Step it on again.
        for _ in range(3):
            if pad_polygon(pad).distance(Point(at)) > 1e-3:
                break
            at = _snapped([(at[0] + into[0] * 0.01, at[1] + into[1] * 0.01)])[0]
        shapes.append({"$type": "Label", "Layer": _layer(layer), "X": int(round(at[0] * 1000 * UM)), "Y": int(round(-at[1] * 1000 * UM)),
                       "Text": text, "Height": 400000, "IsPort": True, "PortDirection": direction_label(into)})
    return shapes


def cut_shapes(net: str, tracks: list, pads: list, pours: list[Polygon], vias: list[tuple], window, signal: int, reference: int,
               entry: dict, leave: dict, voids: list[Polygon] | None = None, below: int | None = None, vias_on: int | None = None) -> list[dict]:
    """Clay shapes for one hop on one layer. Coordinates in, board mm. Coordinates out, clay database units with y flipped. `vias_on` is the
    via drawing layer from `via_layer`, and is needed whenever there are vias."""
    if vias and vias_on is None:
        raise ValueError("ground vias need the stackup's via layer, or the solver reads them as inert")
    # Tap pads stay, since the routing put them on the line.
    shapes = _track_paths(net, tracks, unary_union([pad_polygon(entry), pad_polygon(leave)]), signal)
    for pad in pads:
        if pad["net"] == net and pad is not entry and pad is not leave:
            shapes.append(_poly(pad_polygon(pad), signal, net))
    shapes += _ground_copper(pads, pours, window, vias, signal)
    holes = [v for v in voids or [] if v.intersects(window)]
    if holes:
        for piece in _no_holes(window.difference(unary_union(holes))):
            shapes.append(_poly(piece, reference, "GND"))
        # Through a void the pad sees the next plane down. Leaving it out would flatter the result.
        if below is not None:
            shapes.append(_poly(window, below, "GND"))
    else:
        shapes.append(_poly(window, reference, "GND"))
    for x, y in vias:
        shapes.append(_via(x, y, ground.VIA, ground.DRILL, signal, vias_on, "GND"))
    return shapes + _port_labels(entry, leave, (tracks, tracks), (signal, signal))


_PALETTE = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22"]


def sparams_svg(hops: dict[str, Path], low_hz: float, high_hz: float, out: Path, title: str) -> Path:
    """Each hop's |S11| and |S21| in dB against frequency, the band shaded. Solver results for the copper alone, without the parts."""
    import html
    nets = list(hops)
    data = {net: skrf.Network(str(path)) for net, path in hops.items()}
    f_lo = min(float(n.f.min()) for n in data.values()) / 1e9
    f_hi = max(float(n.f.max()) for n in data.values()) / 1e9
    w, h, left, top, gap = 640, 220, 60, 56, 60
    panels = [("|S11|, dB (return loss)", lambda n: 20 * np.log10(np.maximum(np.abs(n.s[:, 0, 0]), 1e-6))),
              ("|S21|, dB (insertion loss)", lambda n: 20 * np.log10(np.maximum(np.abs(n.s[:, 1, 0]), 1e-6)))]
    body = [f'<rect width="{w + left + 170}" height="{top + 2 * h + gap + 50}" fill="#fff"/>',
            f'<text x="{left}" y="24" font-size="15" font-weight="600">{html.escape(title)}</text>']
    for k, (label, fn) in enumerate(panels):
        y0 = top + k * (h + gap)
        curves = {net: (data[net].f / 1e9, fn(data[net])) for net in nets}
        lo = min(float(c[1].min()) for c in curves.values())
        hi = max(float(c[1].max()) for c in curves.values())
        # A little room round the curves, and at least 0.2 dB of span, so a near-lossless line isn't drawn as flat noise.
        pad = max(0.05 * (hi - lo), (0.2 - (hi - lo)) / 2, 0.0)
        lo, hi = lo - pad, hi + pad
        def x(f):
            return left + (f - f_lo) / max(f_hi - f_lo, 1e-9) * w

        def y(v, y0=y0, lo=lo, hi=hi):
            return y0 + (hi - v) / (hi - lo) * h
        body.append(f'<rect x="{x(low_hz / 1e9):.1f}" y="{y0}" width="{x(high_hz / 1e9) - x(low_hz / 1e9):.1f}" height="{h}" fill="#000" fill-opacity="0.05"/>')
        body.append(f'<rect x="{left}" y="{y0}" width="{w}" height="{h}" fill="none" stroke="#222"/>')
        body.append(f'<text x="{left}" y="{y0 - 6}" font-size="12">{label}</text>')
        for t in range(5):
            v = lo + (hi - lo) * t / 4
            places = 2 if hi - lo < 1 else 1 if hi - lo < 10 else 0
            body.append(f'<text x="{left - 6}" y="{y(v) + 4:.1f}" font-size="10" text-anchor="end">{round(v, places) + 0.0:.{places}f}</text>')
            body.append(f'<line x1="{left}" x2="{left + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#ddd"/>')
        for t in range(5):
            f = f_lo + (f_hi - f_lo) * t / 4
            body.append(f'<text x="{x(f):.1f}" y="{y0 + h + 14}" font-size="10" text-anchor="middle">{f:.2f}</text>')
        for i, (fs, vs) in enumerate(curves.values()):
            pts = " ".join(f"{x(float(a)):.1f},{y(float(b)):.1f}" for a, b in zip(fs, vs))
            body.append(f'<polyline points="{pts}" fill="none" stroke="{_PALETTE[i % len(_PALETTE)]}" stroke-width="1.6"/>')
    for i, net in enumerate(nets):
        body.append(f'<line x1="{left + w + 16}" x2="{left + w + 36}" y1="{top + 10 + 18 * i}" y2="{top + 10 + 18 * i}" stroke="{_PALETTE[i % len(_PALETTE)]}" stroke-width="2"/>')
        body.append(f'<text x="{left + w + 42}" y="{top + 14 + 18 * i}" font-size="11">{html.escape(net)}</text>')
    body.append(f'<text x="{left}" y="{top + 2 * h + gap + 34}" font-size="11" fill="#444">GHz. Shaded: the band. Each hop solved alone, copper without its parts: a solver result, not a measurement</text>')
    out.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="{w + left + 170}" height="{top + 2 * h + gap + 50}" font-family="sans-serif">{"".join(body)}</svg>\n')
    return out


def hop_metrics(s2p: Path, low_hz: float, high_hz: float) -> dict:
    n = skrf.Network(str(s2p))
    use = (n.f >= low_hz * 0.999) & (n.f <= high_hz * 1.001)
    if not use.any():
        raise RuntimeError(f"{s2p.name} has no points in the band")
    s11 = np.abs(n.s[use, 0, 0])
    s22 = np.abs(n.s[use, 1, 1])
    il = -20 * np.log10(np.abs(n.s[use, 1, 0]))
    worst = np.maximum(s11, s22)
    return {"rl_db": round(float(-20 * np.log10(max(worst.max(), 1e-6))), 1), "il_max_db": round(float(il.max()), 3),
            "il_by_ghz": {f"{f / 1e9:.3f}": round(float(v), 3) for f, v in zip(n.f[use], il)}}


def _pours_and_vias(p) -> tuple[dict[int, list[Polygon]], list[tuple], dict]:
    """Ground fills by clay layer, vias and technology as circuitRF imports them (cached per board SHA)."""
    board_sha = hashlib.sha256(Path(p.board).read_bytes()).hexdigest()[:16]
    cache_json = p.work / "hop_cells_cache" / f"{board_sha}.json"
    if cache_json.is_file():
        cached = json.loads(cache_json.read_text())
        pours = {
            int(k): [Polygon(pts).buffer(0) for pts in poly_list]
            for k, poly_list in cached["pours"].items()
        }
        vias = [tuple(v) for v in cached["vias"]]
        return pours, vias, cached["meta"]

    tp = toolchain.paths()
    cells = p.work / "hop_cells"
    shutil.rmtree(cells, ignore_errors=True)
    toolchain.run([tp["circuitrf"], "convert", toolchain.at_poses(p.board, p.work / "at_poses"), "-o", cells, "--to", "clay"],
                  env=toolchain.circuitrf_env(), timeout=600)
    clay = cells / p.board.stem / "layout" / f"{p.board.stem}.clay"
    tech_file = cells / f"{p.board.stem}.ctech"
    if not clay.exists() or not tech_file.exists():
        raise RuntimeError("circuitRF couldn't import the board")
    data = json.loads(clay.read_text())
    tech = json.loads(tech_file.read_text())
    pours, vias = {}, []
    pours_raw: dict[str, list[list[list[float]]]] = {}
    keys = {x["Name"]: x["DrawingLayers"][0]["Layer"] for x in tech["Stackup"]["Layers"] if x.get("Kind") == "Conductor"}
    for shape in data["Shapes"]:
        if shape["$type"] == "Poly" and shape.get("Net") == "GND":
            q = shape["Xy"]
            coords = [[q[i] / UM / 1000, -q[i + 1] / UM / 1000] for i in range(0, len(q), 2)]
            poly = Polygon(coords).buffer(0)
            lyr = shape["Layer"]["Layer"]
            pours.setdefault(lyr, []).append(poly)
            pours_raw.setdefault(str(lyr), []).append(coords)
        elif shape["$type"] == "Via" and shape.get("Net") == "GND":
            vias.append((shape["X"] / UM / 1000, -shape["Y"] / UM / 1000))
    meta = {"tech": tech, "keys": keys}
    cache_json.parent.mkdir(parents=True, exist_ok=True)
    cache_json.write_text(json.dumps({"pours": pours_raw, "vias": vias, "meta": meta}))
    return pours, vias, meta


class OffLayer(Exception):
    """A hop this model can't represent."""


def via_layer(tech: dict, signal: str, reference: str) -> int:
    """The drawing layer of a via that joins the signal layer to its reference plane. circuitRF reads a via by its drawing layer, and one drawn
    on a layer no via entry claims is inert in EM extraction, so a guessed layer number would solve the hop with no ground vias at all."""
    conductors = [x["Name"] for x in tech["Stackup"]["Layers"] if x.get("Kind") == "Conductor"]
    want = {conductors.index(signal), conductors.index(reference)}
    for entry in (x for x in tech["Stackup"]["Layers"] if x.get("Kind") == "Via" and x.get("DrawingLayers")):
        span = [conductors.index(n) for n in (entry.get("SpanFromLayer"), entry.get("SpanToLayer")) if n in conductors]
        if len(span) == 2 and min(span) <= min(want) and max(want) <= max(span):
            return entry["DrawingLayers"][0]["Layer"]
    raise OffLayer(f"the stackup has no via joining {signal} to {reference}, so its ground vias can't be modelled")


def on_layer(pad: dict, layer: str) -> bool:
    """Whether a pad has copper on a layer. A drilled pad has it on every layer, and a surface pad only on its own outer one."""
    if layer not in ("F.Cu", "B.Cu"):
        return bool(pad.get("drill"))
    return bool(pad.get("drill")) or bool(pad.get("back") if layer == "B.Cu" else pad.get("front", True))


def hop_layers(net: str, tracks: list, ends: tuple[dict, dict], names: list[str], cfg: dict) -> tuple[str, str, str | None, bool]:
    """The hop's signal layer, its reference plane, the plane past that, and whether the reference is assumed rather than configured.

    The model is one outer signal layer over a plane. A hop on F.Cu is referenced to `reference_layer`, In1.Cu by default on a board with
    inner layers. A hop wholly on B.Cu is the same picture upside down: `bottom_reference_layer` if set, otherwise the mirror of the top's,
    which is an assumption about the stackup and is marked as one."""
    layers = {t.layer for t in tracks if t.kind != "via"}
    if any(t.kind == "via" for t in tracks):
        raise ValueError("a hop with a via of its own is planned by plan_via_hop, which draws the barrel")
    if len(layers) > 1:
        # Without a via of its own the layers are joined through a drilled pad, whose barrel this model doesn't draw. Drawn anyway, the two
        # layers' copper would be two pieces with an open between them.
        raise OffLayer(f"it changes layer ({', '.join(sorted(layers))}) with no via of its own, through a drilled pad, and this model only joins "
                       "layers through a via")
    if not layers:
        layers = {"B.Cu"} if all(on_layer(x, "B.Cu") and not on_layer(x, "F.Cu") for x in ends) else {"F.Cu"}
    signal = next(iter(layers))
    if names[0] != "F.Cu" or names[-1] != "B.Cu" or signal not in ("F.Cu", "B.Cu"):
        raise OffLayer(f"it runs on {signal}, and this model only has an outer signal layer over a plane")
    top = cfg.get("reference_layer") or ("In1.Cu" if "In1.Cu" in names else "B.Cu")
    if signal == "F.Cu":
        i = names.index(top)
        return signal, top, names[i + 1] if i + 1 < len(names) else None, False
    reference = cfg.get("bottom_reference_layer") or names[len(names) - 1 - names.index(top)]
    if reference == signal:
        raise OffLayer(f"its reference plane would be {reference}, the layer it runs on")
    i = names.index(reference)
    return signal, reference, names[i - 1] if i > 0 else None, not cfg.get("bottom_reference_layer")


# ---------------------------------------------------------------- hops through a via
#
# A hop that changes layer through a via of its own is solved as one model: the track on each layer, the via's barrel over the span its stackup
# entry gives it, its pads, the antipad it has in each plane it passes, each signal layer's own reference planes, and the ground vias around it,
# which are what carry the return current from one plane to the other.

DISC_QUAD_SEGS = 8          # a round pad or antipad is drawn as a 32-gon with its corners on the circle. Its edge midpoints are 0.5% inside it


def signal_vias(board, net: str) -> list[dict]:
    """The net's own vias as the board file states them: where, how big, which two layers the hole joins, and which layers keep a pad."""
    from .pcbfile import _child, _val
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    out = []

    def flag(node, name) -> bool:
        # KiCad 6.0 writes these as an empty list, and later versions as yes or no.
        c = _child(node, name)
        return c is not None and (len(c) == 1 or str(c[1]) != "no")
    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] == "via"):
            continue
        name = _val(node, "net", "")
        if numbered.get(name, name) != net:
            continue
        at, layers, stack = _child(node, "at"), _child(node, "layers"), _child(node, "padstack")
        bare = [str(x) for x in node[1:] if not isinstance(x, list)]
        out.append({"x": float(at[1]), "y": float(at[2]), "size": float(_val(node, "size", 0)), "drill": float(_val(node, "drill", 0)),
                    "layers": [str(x) for x in layers[1:3]] if layers else [],
                    "type": str(_val(node, "type") or next((b for b in bare if b in ("blind", "buried", "micro")), "through")),
                    "remove_unused": flag(node, "remove_unused_layers"), "keep_end": flag(node, "keep_end_layers"),
                    # A padstack other than KiCad's normal one gives the pad a different size on some layers, which this doesn't read.
                    "padstack": stack is not None and str(_val(stack, "mode", "normal")) != "normal"})
    return out


def zone_clearances(board) -> dict[str, float]:
    """Each layer's ground pour clearance, mm, from the zone itself. The smallest where several pours share a layer."""
    from .pcbfile import _child, _val
    out: dict[str, float] = {}
    for zone in (x for x in board.tree if isinstance(x, list) and x and x[0] == "zone"):
        if _child(zone, "keepout") or _val(zone, "net_name", _val(zone, "net")) != "GND":
            continue
        pads = _child(zone, "connect_pads")
        clearance = _val(pads, "clearance") if pads else None
        layers = _child(zone, "layers")
        for layer in ([str(x) for x in layers[1:]] if layers else [str(_val(zone, "layer", ""))]):
            if clearance is not None:
                out[layer] = min(out.get(layer, math.inf), float(clearance))
    return out


def via_entry(tech: dict, a: str, b: str) -> int:
    """The drawing layer of the via entry whose span is exactly a to b. A signal via's barrel length is part of its reflection, a stub
    included, so a longer entry that merely covers the span won't do."""
    for entry in (x for x in tech["Stackup"]["Layers"] if x.get("Kind") == "Via" and x.get("DrawingLayers")):
        if {entry.get("SpanFromLayer"), entry.get("SpanToLayer")} == {a, b}:
            return entry["DrawingLayers"][0]["Layer"]
    raise OffLayer(f"the stackup circuitRF read has no via entry from {a} to {b}, so a via of that span can't be drawn to its own length")


def port_layer(pad: dict, tracks: list) -> str:
    """Which layer a hop leaves an end land on: the layer of the track that touches it, else the pad's own side."""
    land = pad_polygon(pad)
    for t in tracks:
        if t.kind != "via" and on_layer(pad, t.layer) and LineString([t.start, t.end]).distance(land) < 1e-3:
            return t.layer
    return "B.Cu" if on_layer(pad, "B.Cu") and not on_layer(pad, "F.Cu") else "F.Cu"


def _references(signal: str, names: list[str], cfg: dict) -> tuple[list[str], str | None]:
    """A signal layer's reference planes, and the assumption behind them if a person didn't state them."""
    top = cfg.get("reference_layer") or ("In1.Cu" if "In1.Cu" in names else "B.Cu")
    if signal == names[0]:
        return [top], None
    if signal == names[-1]:
        stated = cfg.get("bottom_reference_layer")
        mirror = names[len(names) - 1 - names.index(top)]
        return [stated or mirror], None if stated else (f"{signal}'s reference plane is taken to be {mirror}, the mirror of {names[0]}'s {top}. "
                                                         "Set em_hops.bottom_reference_layer to state it")
    stated = (cfg.get("inner_reference_layers") or {}).get(signal)
    if stated:
        return list(stated), None
    i = names.index(signal)
    either = [names[j] for j in (i - 1, i + 1) if 0 < j < len(names) - 1]
    if not either:
        raise OffLayer(f"it runs on {signal}, which has no inner layer beside it to be its plane. Set em_hops.inner_reference_layers")
    return either, (f"{signal}'s reference planes are taken to be {' and '.join(either)}, the inner layers either side of it. "
                    "Set em_hops.inner_reference_layers to state them")


def plan_via_hop(tracks: list, ends: tuple[dict, dict], names: list[str], cfg: dict, vias: list[dict], tech: dict,
                 fills: dict[str, object], ground_vias: list[tuple], clearances: dict[str, float], reach_mm: float) -> dict:
    """What a hop through one or more vias is modelled with, and what that rests on, or OffLayer saying why it can't be.

    `fills` is each layer's ground fill as one shape, `ground_vias` the ground via centres in the window, and `reach_mm` how near a ground
    via must be to a via that moves the return current from one plane to another."""
    if names[0] != "F.Cu" or names[-1] != "B.Cu":
        raise OffLayer("its board's copper layers aren't F.Cu to B.Cu, and this model names its planes from those")
    order = {n: i for i, n in enumerate(names)}
    copper = [t for t in tracks if t.kind != "via"]
    ports = (port_layer(ends[0], copper), port_layer(ends[1], copper))
    off = sorted({t.layer for t in copper} - set(names))
    if off:
        raise OffLayer(f"it has copper on {', '.join(off)}, which the stackup circuitRF read doesn't have")
    signals = sorted({t.layer for t in copper} | set(ports), key=order.get)
    assumed, references = [], {}
    for s in signals:
        refs, why = _references(s, names, cfg)
        for r in refs:
            if r not in order:
                raise OffLayer(f"its reference plane {r} for {s} isn't a copper layer of this board")
            if r in signals:
                # The plane would have the hop's own track in it. Cutting the track's clearance out of a whole plane is a guess at the pour.
                raise OffLayer(f"{s}'s reference plane {r} carries the hop's own copper, and this model draws a reference as a whole plane")
        references[s] = refs
        if why:
            assumed.append(why)
    planes = sorted({r for refs in references.values() for r in refs}, key=order.get)
    drawn_vias = []
    for v in vias:
        where = f"({v['x']:g}, {v['y']:g})"
        if len(v["layers"]) != 2 or any(x not in order for x in v["layers"]):
            raise OffLayer(f"its via at {where} names layers {v['layers']}, not two of this board's copper layers")
        if v["padstack"]:
            raise OffLayer(f"its via at {where} has a padstack that differs by layer, which this model doesn't read")
        lo, hi = sorted(order[x] for x in v["layers"])
        span = names[lo:hi + 1]
        drawn_on = via_entry(tech, names[lo], names[hi])
        joined = sorted({t.layer for t in copper if t.layer in span and LineString([t.start, t.end]).distance(Point(v["x"], v["y"])) < v["size"] / 2},
                        key=order.get)
        # KiCad keeps a via's ring on every layer it passes unless it's told to remove the unused ones. Then it keeps the layers a track
        # joins there, and the two ends if asked to.
        pads_on = span if not v["remove_unused"] else sorted(set(joined) | ({span[0], span[-1]} if v["keep_end"] else set()), key=order.get)
        antipads, measured = {}, {}
        for c in span:
            if c in joined:
                continue
            ring = v["size"] / 2 if c in pads_on else v["drill"] / 2
            fill = fills.get(c)
            centre = Point(v["x"], v["y"])
            if fill is not None and not fill.is_empty:
                gap = fill.distance(centre)
                if gap <= ring + 1e-3:
                    raise OffLayer(f"the ground fill on {c} reaches its via at {where}, which shorts it. Refill the zones")
                antipads[c], measured[c] = round(gap, 4), True
            else:
                stated = clearances.get(c)
                antipads[c], measured[c] = round(ring + (stated if stated is not None else ground.CLEAR), 4), False
                assumed.append(f"the antipad on {c} round the via at {where} is taken as {2 * antipads[c]:.3f} mm across, its "
                               f"{'pad' if c in pads_on else 'hole'} plus " + (f"the pour's {stated:g} mm clearance" if stated is not None else
                               f"{ground.CLEAR:g} mm, the net class clearance, since no ground pour on {c} states one") + ", since the board has no fill there to measure")
        # Where the layers it joins have no plane in common, the return current changes plane here, and only a ground via carries it across.
        groups = [set(references[s]) for s in joined if s in references]
        nearest = min((math.dist((v["x"], v["y"]), g) for g in ground_vias), default=None)
        moves = len(groups) > 1 and not set.intersection(*groups)
        if moves and (nearest is None or nearest > reach_mm):
            moved = " to ".join(sorted({r for g in groups for r in g}, key=order.get))
            raise OffLayer(f"its via at {where} moves the return current from {moved}, and no ground via within {reach_mm:g} mm carries it across"
                           + (f" (the nearest is {nearest:.2f} mm away)" if nearest is not None else "") + ". Put a stitching via beside it")
        drawn_vias.append({**v, "span": span, "drawn_on": drawn_on, "joined": joined, "pads_on": pads_on, "antipad_mm": antipads,
                           "antipad_measured": measured, "return_via_mm": None if nearest is None else round(nearest, 3), "return_moves": moves})
    lo = min(order[x] for x in [*signals, *planes, *(y for v in drawn_vias for y in v["span"])])
    hi = max(order[x] for x in [*signals, *planes, *(y for v in drawn_vias for y in v["span"])])
    passed = [c for c in names[lo:hi + 1] if c not in signals and c not in planes]
    # Through a rule-area void in a plane, a pad sees the next plane away from its signal layer.
    below = {}
    for s in signals:
        for r in references[s]:
            step = 1 if order[r] > order[s] else -1
            nxt = order[r] + step
            below[r] = names[nxt] if 0 <= nxt < len(names) and names[nxt] not in signals and names[nxt] not in planes and names[nxt] not in passed else None
    return {"signals": signals, "ports": ports, "references": references, "planes": planes, "passed": passed, "below": below,
            "vias": drawn_vias, "assumed": assumed, "extent": (names[lo], names[hi])}


def _disc(x: float, y: float, r: float) -> Polygon:
    return Point(x, y).buffer(r, quad_segs=DISC_QUAD_SEGS)


def cut_via_hop(net: str, tracks: list, pads: list, fills: dict[str, list[Polygon]], ground_vias: list[tuple], window, plan: dict,
                keys: dict[str, int], entry: dict, leave: dict, voids: dict[str, list[Polygon]], vias_on: int) -> list[dict]:
    """Clay shapes for a hop through vias, from `plan_via_hop`'s plan. Coordinates as `cut_shapes`."""
    shapes = []
    copper = [t for t in tracks if t.kind != "via"]
    for s in plan["signals"]:
        lands = unary_union([pad_polygon(x) for x in (entry, leave) if on_layer(x, s)])
        shapes += _track_paths(net, [t for t in copper if t.layer == s], lands, keys[s])
        for pad in pads:
            if pad["net"] == net and pad is not entry and pad is not leave and on_layer(pad, s):
                shapes.append(_poly(pad_polygon(pad), keys[s], net))
        shapes += _ground_copper([x for x in pads if on_layer(x, s)], fills.get(s, []), window, ground_vias, keys[s])
    for v in plan["vias"]:
        for c in v["pads_on"]:
            shapes.append(_poly(_disc(v["x"], v["y"], v["size"] / 2), keys[c], net))

    def plane(layer: str, rule_areas: list) -> list[dict]:
        cut = [*rule_areas, *(_disc(v["x"], v["y"], v["antipad_mm"][layer]) for v in plan["vias"] if layer in v["antipad_mm"])]
        return [_poly(piece, keys[layer], "GND") for piece in (_no_holes(window.difference(unary_union(cut))) if cut else [window])]
    drawn_below = set()
    for r in plan["planes"]:
        holes = [x for x in voids.get(r, []) if x.intersects(window)]
        shapes += plane(r, holes)
        nxt = plan["below"].get(r)
        if holes and nxt is not None and nxt not in drawn_below:
            drawn_below.add(nxt)
            shapes += plane(nxt, [])
    for c in plan["passed"]:
        shapes += _ground_copper([x for x in pads if on_layer(x, c)], fills.get(c, []), window, ground_vias, keys[c])
    for x, y in ground_vias:
        shapes.append(_via(x, y, ground.VIA, ground.DRILL, keys[plan["signals"][0]], vias_on, "GND"))
    for v in plan["vias"]:
        shapes.append(_via(v["x"], v["y"], v["size"], v["drill"], keys[v["span"][0]], v["drawn_on"], net))
    on = [[t for t in copper if t.layer == layer] for layer in plan["ports"]]
    return shapes + _port_labels(entry, leave, (on[0], on[1]), (keys[plan["ports"][0]], keys[plan["ports"][1]]))


def solve_unique(jobs: dict[str, Path], solve, workers: int) -> dict:
    """Solve each distinct geometry once, several at a time. Each result is `solve`'s return, or the error text if it raised RuntimeError."""
    def one(ws):
        try:
            return solve(ws)
        except RuntimeError as e:
            return str(e)[:900]
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        out = dict(zip(jobs, pool.map(one, jobs.values())))
    # A solver the system killed most likely ran out of memory beside the others. Alone it may fit, so each gets one more go, one at a time.
    for key in [k for k, v in out.items() if isinstance(v, str) and KILLED in v]:
        again = one(jobs[key])
        out[key] = again if not isinstance(again, str) else f"{again[:820]} (also when run alone)"
    return out


def run(p, cfg: dict, board, chains: list, solver: dict, solver_label: str, run_solver) -> dict:
    """Solve each hop. Returns per-hop metrics. `run_solver` is the check's own workspace runner."""
    facts = ground._facts(p.board, p.work)
    pads = facts["pads"]
    named = {f"{x['ref']}.{x['pad']}": x for x in pads}
    pours, vias, tech = _pours_and_vias(p)
    margin = float(cfg.get("margin_mm", 2.5))
    low, high = float(cfg["band_ghz"][0]) * 1e9, float(cfg["band_ghz"][1]) * 1e9
    names = list(tech["keys"])
    keys = tech["keys"]

    clearances = zone_clearances(board)

    def one_layer(net, ends, own, reach) -> tuple:
        signal, reference, below, assumed = hop_layers(net, [t for t in board.tracks if t.net == net], ends, names, cfg)
        tracks = [t for t in board.tracks if t.net == net and t.kind != "via"]
        outline = unary_union([pad_polygon(x) for x in own])
        x1, y1, x2, y2 = outline.bounds
        window = box(x1 - reach, y1 - reach, x2 + reach, y2 + reach)
        keep = [v for v in vias if window.contains(Point(v))]
        # Only pads with copper on the signal layer: a ground pad on the far side isn't ground beside this track.
        near = [x for x in pads if on_layer(x, signal) and pad_polygon(x).intersects(window)]
        shapes = cut_shapes(net, tracks, near, pours.get(keys[signal], []), keep, window, keys[signal], keys[reference], *ends,
                            plane_voids(board, reference), keys[below] if below else None, via_layer(tech["tech"], signal, reference))
        layers = {"signal_layer": signal, "reference_layer": reference}
        if assumed:
            layers.update(reference_assumed=True, assumed=[f"{signal}'s reference plane is taken to be {reference}, the mirror of the top's. "
                                                           "Set em_hops.bottom_reference_layer to state it"])
        return shapes, window, keep, layers, [reference], []

    def through_vias(net, ends, own, own_vias, reach) -> tuple:
        tracks = [t for t in board.tracks if t.net == net]
        # The window holds the vias and every track too, since a hop that drops a layer can leave the line between its pads to do it.
        outline = unary_union([*(pad_polygon(x) for x in own), *(LineString([t.start, t.end]) for t in tracks if t.kind != "via"),
                               *(Point(v["x"], v["y"]) for v in own_vias)])
        x1, y1, x2, y2 = outline.bounds
        window = box(x1 - reach, y1 - reach, x2 + reach, y2 + reach)
        keep = [v for v in vias if window.contains(Point(v))]
        fills = {n: unary_union([q.intersection(window) for q in pours.get(keys[n], [])]) for n in names}
        plan = plan_via_hop(tracks, ends, names, cfg, own_vias, tech["tech"], fills, keep, clearances, float(cfg.get("return_via_mm", margin)))
        near = [x for x in pads if pad_polygon(x).intersects(window)]
        shapes = cut_via_hop(net, tracks, near, {n: pours.get(keys[n], []) for n in names}, keep, window, plan, keys, *ends,
                             {r: plane_voids(board, r) for r in plan["planes"]}, via_layer(tech["tech"], *plan["extent"]))
        layers = {"signal_layer": "+".join(plan["signals"]), "reference_layer": ", ".join(plan["planes"]), "signal_layers": plan["signals"],
                  "reference_layers": plan["references"], "port_layers": list(plan["ports"]),
                  "signal_vias": [{"at": [v["x"], v["y"]], "layers": [v["span"][0], v["span"][-1]], "pad_mm": v["size"], "drill_mm": v["drill"],
                                   "pads_on": v["pads_on"], "antipad_mm": {k: round(2 * r, 3) for k, r in v["antipad_mm"].items()},
                                   "antipad_from": {k: "fill" if v["antipad_measured"][k] else "assumed" for k in v["antipad_mm"]},
                                   "return_via_mm": v["return_via_mm"]} for v in plan["vias"]],
                  **({"reference_assumed": True, "assumed": plan["assumed"]} if plan["assumed"] else {})}
        return shapes, window, keep, layers, plan["planes"], [plan["planes"]]

    def prepare(net, entry, leave, reach) -> tuple:
        ends = (named[f"{entry[0]}.{entry[1]}"], named[f"{leave[0]}.{leave[1]}"])
        own = [x for x in pads if x["net"] == net]
        own_vias = signal_vias(board, net) if any(t.net == net and t.kind == "via" for t in board.tracks) else []
        shapes, window, keep, layers, references, extra = through_vias(net, ends, own, own_vias, reach) if own_vias else one_layer(net, ends, own, reach)
        # A hop through a via flags more than one plane as a ground reference, which isn't in its shapes, so it's in its digest. A hop on one
        # layer adds nothing, so that its cached solve still matches.
        digest = hashlib.sha256(json.dumps([shapes, tech["tech"]["Stackup"], solver, cfg.get("freq_points"), cfg["band_ghz"], *extra],
                                           sort_keys=True).encode()).hexdigest()[:14]
        ws = p.work / "hops" / digest
        if not (ws / ".cws").exists():
            shutil.rmtree(ws, ignore_errors=True)
            (ws / "cells" / "HOP" / "layout").mkdir(parents=True)
            (ws / "em").mkdir()
            t = json.loads(json.dumps(tech["tech"]))
            for layer in t["Stackup"]["Layers"]:
                layer["IsGroundReference"] = layer["Name"] in references
            (ws / "cells" / "tech.ctech").write_text(json.dumps(t))
            (ws / "cells" / "HOP" / ".ccell").write_text(json.dumps({"FormatVersion": 1, "Parameters": [], "PrimaryLayout": "HOP.clay",
                                                                      "IsTestBench": False, "Terminals": [], "NumPorts": 0}))
            (ws / "cells" / "HOP" / "layout" / "HOP.clay").write_text(json.dumps(
                {"FormatVersion": 1, "DbuPerMicron": 1000, "DisplayUnit": "Um", "SnapDbu": 0, "AngleMode": "AnyAngle",
                 "TechRef": "../../tech.ctech", "Shapes": shapes, "Instances": []}))
            (ws / ".cws").write_text(json.dumps({"FormatVersion": 2, "LibraryRefs": [], "KnownFiles": []}))
        x1, y1, x2, y2 = window.bounds
        return digest, ws, (round(x2 - x1, 2), round(y2 - y1, 2)), len(keep), layers

    def solve_all(todo: list, reach: float) -> dict:
        rows, found = [], {}
        for row in todo:
            try:
                rows.append((row[0], *prepare(*row, reach)))
            except OffLayer as e:
                found[row[0]] = {"unsolved": str(e), "digest": ""}

        solved: dict[str, object] = {}
        to_run: dict[str, Path] = {}
        cached_digests: set[str] = set()
        for _, digest, ws, _, _, _ in rows:
            if digest in to_run or digest in solved:
                continue
            cached_s2p = hop_cache_dir(digest) / f"{solver_label}.s2p"
            if cached_s2p.is_file():
                (ws / "results").mkdir(parents=True, exist_ok=True)
                dst = ws / "results" / f"{solver_label}.cached.s2p"
                shutil.copy2(cached_s2p, dst)
                cached_log = hop_cache_dir(digest) / f"{solver_label}.log"
                if cached_log.is_file():
                    shutil.copy2(cached_log, ws / f"{solver_label}.log")
                solved[digest] = (dst, 0.0)
                cached_digests.add(digest)
            else:
                to_run[digest] = ws

        if to_run:
            n_workers = effective_workers(int(cfg.get("parallel", DEFAULT_WORKERS)), str(solver.get("solver", "emerge")))
            fresh = solve_unique(to_run, lambda ws: run_solver(ws, "cells/HOP/layout/HOP.clay"), n_workers)
            for digest, res in fresh.items():
                solved[digest] = res
                if not isinstance(res, str):
                    s2p_path, _sec = res
                    cdir = hop_cache_dir(digest)
                    cdir.mkdir(parents=True, exist_ok=True)
                    tmp = cdir / f".{solver_label}.{os.getpid()}.tmp"
                    shutil.copy2(s2p_path, tmp)
                    os.replace(tmp, cdir / f"{solver_label}.s2p")
                    ws_log = to_run[digest] / f"{solver_label}.log"
                    if ws_log.is_file():
                        shutil.copy2(ws_log, cdir / f"{solver_label}.log")

        for net, digest, ws, size, via_count, layers in rows:
            result = solved[digest]
            if isinstance(result, str):
                # One unsolvable hop mustn't cost the readings of the others. The check still fails on it.
                found[net] = {"unsolved": result, "digest": digest}
                continue
            s2p, seconds = result
            kept_log = ws / f"{solver_label}.log"
            narrowed = kept_log.exists() and "curved edge" in kept_log.read_text()
            found[net] = {
                **hop_metrics(s2p, low, high),
                "seconds": seconds,
                "cached": digest in cached_digests,
                "port_narrowed": narrowed,
                "window_mm": list(size),
                "vias": via_count,
                "digest": digest,
                **layers,
                "s2p": str(s2p),
            }
        return found

    out = solve_all(chains, margin)
    # A window edge can leave a sliver of copper the mesher can't handle. It's a fault of the cut and not of the hop, so cut it elsewhere.
    for extra in WINDOW_RETRIES_MM:
        again = [row for row in chains if any(fault in out[row[0]].get("unsolved", "") for fault in MESH_FAULTS)]
        if not again:
            break
        for net, m in solve_all(again, margin + extra).items():
            out[net] = {**m, "window_retried": True}
    return out


# ---------------------------------------------------------------- 2.5D fast screen (--quick)

@functools.lru_cache(maxsize=256)
def _cached_cpwg_z0(w_um: float, gap_um: float, cu_um: float, h_um: float, er: float) -> tuple[float, float]:
    res = em_reference.coplanar_z0(max(w_um, 20.0), max(gap_um, 40.0), max(cu_um, 5.0), max(h_um, 25.0), max(er, 1.0))
    return float(res["z0_ohm"]), float(res["eps_eff_static"])


def _abcd_tline(gamma: complex, z0: float, length_m: float) -> np.ndarray:
    gl = gamma * length_m
    ch, sh = np.cosh(gl), np.sinh(gl)
    return np.array([[ch, z0 * sh], [sh / z0, ch]], dtype=complex)


def _abcd_shunt_y(y: complex) -> np.ndarray:
    return np.array([[1.0 + 0j, 0j], [y, 1.0 + 0j]], dtype=complex)


def _abcd_series_z(z: complex) -> np.ndarray:
    return np.array([[1.0 + 0j, z], [0j, 1.0 + 0j]], dtype=complex)


def _abcd_to_s2p_row(m: np.ndarray, z_ref: float = 50.0) -> tuple[complex, complex, complex, complex]:
    a, b, c, d = m[0, 0], m[0, 1], m[1, 0], m[1, 1]
    den = a + b / z_ref + c * z_ref + d
    s11 = (a + b / z_ref - c * z_ref - d) / den
    s21 = 2.0 / den
    s12 = 2.0 * (a * d - b * c) / den
    s22 = (-a + b / z_ref - c * z_ref + d) / den
    return s11, s21, s12, s22


def fast_screen_hop(
    net: str,
    tracks: list,
    pads: list[dict],
    ends: tuple[dict, dict],
    board,
    band_ghz: tuple[float, float] = (0.9, 1.5),
    gap_mm: float = 0.3,
    ref_layer: str = "In1.Cu",
    out_s2p: Path | None = None,
    n_points: int = 21,
) -> dict:
    """2.5D quasi-static ABCD screen for an RF hop: segment Z0 + wide-pad C_pad (with ref-plane voids) + vias."""
    from .thermal import _stack

    layers, gaps_mm = _stack(board)
    layer_names = [x["name"] for x in layers]
    thick_map = {x["name"]: float(x["thickness_um"]) for x in layers}
    if ref_layer not in layer_names:
        ref_layer = layer_names[1] if len(layer_names) > 1 else layer_names[-1]
    ref_idx = layer_names.index(ref_layer)
    h1_mm = max(sum(gaps_mm[:ref_idx]), 0.05) if ref_idx > 0 else 1.5
    h2_mm = gaps_mm[ref_idx] if ref_idx < len(gaps_mm) else 0.0
    below_layer = layer_names[ref_idx + 1] if ref_idx + 1 < len(layer_names) else None

    from .pcbfile import _child, _val
    setup = _child(board.tree, "setup")
    stackup = _child(setup, "stackup") if setup else None
    er = 4.3
    tan_d = 0.02
    if stackup:
        ers = [float(_val(x, "epsilon_r")) for x in stackup if isinstance(x, list) and x and x[0] == "layer" and _val(x, "epsilon_r")]
        tds = [float(_val(x, "loss_tangent")) for x in stackup if isinstance(x, list) and x and x[0] == "layer" and _val(x, "loss_tangent")]
        if ers:
            er = ers[0]
        if tds:
            tan_d = tds[0]

    def _norm_pad(p: dict) -> dict:
        if "ref" in p and "w" in p:
            return p
        ref, _, pnum = str(p.get("name", "")).partition(".")
        return {
            **p,
            "ref": ref,
            "pad": pnum or "1",
            "w": float(p.get("hw", 0.25)) * 2.0,
            "h": float(p.get("hh", 0.25)) * 2.0,
            "rot": float(p.get("ang", 0.0)),
        }

    ends = (_norm_pad(ends[0]), _norm_pad(ends[1]))
    voids = plane_voids(board, ref_layer)
    segs = [t for t in tracks if t.kind != "via" and t.net == net]
    vias = [t for t in tracks if t.kind == "via" and t.net == net]
    entry_name = f"{ends[0]['ref']}.{ends[0]['pad']}"
    leave_name = f"{ends[1]['ref']}.{ends[1]['pad']}"

    # Pre-order segments and tap pads along chord from entry to leave.
    ex, ey = ends[0]["x"], ends[0]["y"]
    lx, ly = ends[1]["x"], ends[1]["y"]
    chord = math.hypot(lx - ex, ly - ey) or 1.0
    ux, uy = (lx - ex) / chord, (ly - ey) / chord

    def proj(px: float, py: float) -> float:
        return (px - ex) * ux + (py - ey) * uy

    elements: list[tuple[float, str, object]] = []
    main_w_mm = max((s.width for s in segs), default=0.36)
    for s in segs:
        mid = ((s.start[0] + s.end[0]) / 2.0, (s.start[1] + s.end[1]) / 2.0)
        length_mm = math.dist(s.start, s.end)
        if length_mm > 1e-4:
            elements.append((proj(*mid), "seg", (s, length_mm)))
    for raw_p in pads:
        p = _norm_pad(raw_p)
        name = f"{p['ref']}.{p['pad']}"
        if p.get("net") != net or name in (entry_name, leave_name):
            continue
        if min(float(p["w"]), float(p["h"])) > main_w_mm * 1.2:
            elements.append((proj(p["x"], p["y"]), "pad", p))
    for v in vias:
        elements.append((proj(v.start[0], v.start[1]), "via", v))
    elements.sort(key=lambda item: item[0])

    freqs = np.linspace(float(band_ghz[0]) * 1e9, float(band_ghz[1]) * 1e9, max(3, int(n_points)))
    c0 = 299792458.0
    eps0 = 8.8541878128e-12
    lines_s2p = ["# HZ S RI R 50.0"]
    s11_arr, s21_arr = [], []

    for f in freqs:
        omega = 2.0 * math.pi * f
        mat = np.eye(2, dtype=complex)
        if not elements:
            mat = _abcd_tline(1j * omega * math.sqrt(3.2) / c0, 50.0, chord * 1e-3)
        for _, kind, obj in elements:
            if kind == "seg":
                s, length_mm = obj
                cu_um = thick_map.get(s.layer, 35.0)
                h_mm = h1_mm if s.layer in ("F.Cu", "B.Cu") else max(sum(gaps_mm) / max(len(gaps_mm), 1), 0.15)
                z0, eff = _cached_cpwg_z0(round(s.width * 1000, 1), round(gap_mm * 1000, 1), round(cu_um, 1), round(h_mm * 1000, 1), round(er, 3))
                # Conductor + dielectric attenuation nepers/m
                alpha_d = math.pi * f * math.sqrt(eff) / c0 * tan_d
                alpha_c = math.sqrt(max(omega * 4e-7 * math.pi / 5.8e7, 0.0)) / (2.0 * z0 * max(s.width * 1e-3, 1e-4))
                gamma = (alpha_d + alpha_c) + 1j * (omega * math.sqrt(eff) / c0)
                mat = mat @ _abcd_tline(gamma, z0, length_mm * 1e-3)
            elif kind == "pad":
                p = obj
                poly = pad_polygon(p)
                in_void = any(v.intersects(poly) for v in voids)
                h_eff_mm = (h1_mm + h2_mm) if (in_void and below_layer is not None and h2_mm > 0) else h1_mm
                area_m2 = float(p["w"]) * float(p["h"]) * 1e-6
                # Subtract nominal 50-ohm line capacitance over the same footprint span along the signal path
                c_pad = eps0 * er * 1.12 * area_m2 / (h_eff_mm * 1e-3)
                c_line = eps0 * er * 1.12 * (main_w_mm * max(float(p["w"]), float(p["h"])) * 1e-6) / (h1_mm * 1e-3)
                c_excess = max(0.0, c_pad - c_line)
                if c_excess > 0:
                    mat = mat @ _abcd_shunt_y(1j * omega * c_excess)
            elif kind == "via":
                v = obj
                # ~0.4 nH per mm of barrel
                l_via_h = max(h1_mm + h2_mm, 0.4) * 0.4e-9
                mat = mat @ _abcd_series_z(1j * omega * l_via_h)
        s11, s21, s12, s22 = _abcd_to_s2p_row(mat)
        s11_arr.append(abs(s11))
        s21_arr.append(abs(s21))
        lines_s2p.append(f"{f:.3f} {s11.real:.6f} {s11.imag:.6f} {s21.real:.6f} {s21.imag:.6f} {s12.real:.6f} {s12.imag:.6f} {s22.real:.6f} {s22.imag:.6f}")

    if out_s2p is not None:
        out_s2p.parent.mkdir(parents=True, exist_ok=True)
        out_s2p.write_text("\n".join(lines_s2p) + "\n")

    worst_s11 = max(s11_arr) if s11_arr else 0.0
    il_vals = [-20.0 * math.log10(max(v, 1e-9)) for v in s21_arr]
    return {
        "rl_db": round(float(-20.0 * math.log10(max(worst_s11, 1e-6))), 1),
        "il_max_db": round(max(il_vals, default=0.0), 3),
        "il_by_ghz": {f"{f / 1e9:.3f}": round(v, 3) for f, v in zip(freqs, il_vals)},
        "mode": "fast_2p5d",
        "assumed": ["2.5D quasi-static ABCD screen; run full 3D em_hops before release"],
        **({"s2p": str(out_s2p)} if out_s2p is not None else {}),
    }


def run_fast(p, cfg: dict, board, chains: list) -> dict:
    """Run fast 2.5D quasi-static hop screen across every configured chain hop."""
    facts = ground._facts(p.board, p.work)
    pads = facts["pads"]
    named = {f"{x['ref']}.{x['pad']}": x for x in pads}
    band = tuple(float(x) for x in cfg["band_ghz"])
    gap_mm = float(cfg.get("gap_mm", 0.3))
    ref_layer = str(cfg.get("reference_layer") or (p.section("route").get("reference_layers") or ["In1.Cu"])[0])
    out_dir = p.work / "em_hops_fast"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = {}
    for net, entry, leave in chains:
        ka, kb = f"{entry[0]}.{entry[1]}", f"{leave[0]}.{leave[1]}"
        if ka not in named or kb not in named:
            out[net] = {"unsolved": f"missing pad {ka if ka not in named else kb}", "digest": ""}
            continue
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in net)
        res = fast_screen_hop(
            net, list(board.tracks), pads, (named[ka], named[kb]), board,
            band_ghz=(band[0], band[1]), gap_mm=gap_mm, ref_layer=ref_layer, out_s2p=out_dir / f"{safe}.s2p",
        )
        res["seconds"] = 0.0
        out[net] = res
    return out
