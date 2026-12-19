"""What RF layout reviews keep finding, as rules a board can be built to and measured against.

DRC passes all of it. Each rule below moved a real board in review: a supply run through a choke's pad gap, a via's antipad under an RF
line, a limiter whose ground is split by a bias trace. `audit` reads a board and reports. `ground.py` and the router build to the same
numbers. Every threshold can be changed under `rf_layout:` in edaloop.yaml, and a reading is a measurement, not a verdict on the part.
"""
from __future__ import annotations

import math
import re

from shapely.geometry import LineString, MultiPoint, Polygon

FENCE_PITCH_MM = 1.778      # 70 mil centre to centre, which is under a twentieth of a guided wavelength through C-band
C_M_S = 299_792_458.0

# Ground vias from each maker's suggested layout. `pins` is vias at a pin's outer end, `paddle` a grid in an exposed pad, `mid` one via under
# the body between two pads, and `under` a row under the body, midway between pairs of pads. Only pads that are really on GND get a via.
LAND_PATTERNS = [
    (r"^PSA4-5043\+?", {"pins": {"2": 2, "4": 2}, "mid": [("2", "4")], "drawing": "Mini-Circuits MMM1362"}),
    (r"^PMA2-63LN\+?", {"pins": {"2": 1, "4": 2, "5": 2, "7": 1, "8": 2}, "paddle": {"9": (1, 2)}, "drawing": "Mini-Circuits MC1631-1"}),
    (r"^PMA3-83LN\+?", {"pins": {"1": 1, "3": 1, "4": 1, "5": 1, "6": 1, "7": 1, "9": 1, "10": 1}, "paddle": {"13": (2, 3)}, "drawing": "Mini-Circuits PL-456"}),
    (r"^RLM-(33|63)", {"under": [(("1", "6"), ("3", "4"))], "per_ground_pin": 2, "drawing": "Mini-Circuits PL-258"}),
    (r"^HFCN-3100\+?", {"mid": [("2", "5")], "drawing": "Mini-Circuits PL-158"}),
    (r"^QPL9547", {"paddle": {"9": (2, 2)}, "per_ground_pin": 1, "drawing": "Qorvo QPL9547 2x2mm DFN-8"}),
    (r"^TQP3M9037", {"paddle": {"9": (2, 2)}, "per_ground_pin": 1, "drawing": "Qorvo TQP3M9037 2x2mm DFN-8"}),
    (r"^PGA-103\+?", {"paddle": {"4": (2, 2)}, "per_ground_pin": 1, "drawing": "Mini-Circuits SOT-89 Thermal Tab"}),
    (r"^PHA-1H\+?", {"paddle": {"4": (2, 2)}, "per_ground_pin": 1, "drawing": "Mini-Circuits SOT-89 High-Power LNA"}),
    (r"^PE4371(1|2)", {"paddle": {"25": (3, 3)}, "per_ground_pin": 1, "drawing": "pSemi PE4371x 4x4mm QFN-24"}),
    (r"^DG1677", {"paddle": {"9": (2, 2)}, "per_ground_pin": 1, "drawing": "Skyworks/Broadcom RF Limiter 2x2mm DFN"}),
    (r"^LFCN-(530|630)\+?", {"per_ground_pin": 2, "drawing": "Mini-Circuits FV1206-7 LTCC Lowpass"}),
    (r"^TPS7B81", {"paddle": {"7": (2, 2)}, "per_ground_pin": 1, "drawing": "TI TPS7B81 2x2mm WSON-6"}),
]
# An RF connector, by its footprint, part number or value. Its ground pads are where the cable's shield meets the
# board, so they get as many vias as fit. General RF practice, not a maker's drawing: no connector here has one
# that counts vias, which is why this isn't a LAND_PATTERNS entry.
RF_CONNECTOR = re.compile(r"Connector_Coaxial|\b[UWH]\.?FL\b|\bIPEX\b|\bMHF|\bSMA\b|\bSMB\b|\bSMP\b|\bMMCX\b|\bMCX\b|\bBNC\b", re.I)
HS_CONNECTOR = re.compile(r"QSFP|FMC|ASP-134486|SFP|PCIe|Mezzanine|Samtec", re.I)
EP_MIN_AREA_MM2 = 1.0
LIMITER = re.compile(r"^(RLM|VLM)-|limiter", re.I)
FILTER = re.compile(r"^FL\d|(high|low|band)pass|^(HFCN|LFCN|BFCN)-", re.I)
SERIES_L_NH = {"0201": 0.25, "0402": 0.35, "0603": 0.45, "0805": 0.6}      # a chip capacitor's own inductance, typical
VIA_L_NH = 0.25             # a bypass's via to the plane

DEFAULTS = {"fence_band_mm": 1.5, "fence_line_mm": 0.58, "fence_min_seg_mm": 0.25, "coverage_warn": 1.0, "coverage_error": 0.9, "parallel_gap_mm": 1.0, "parallel_max_mm": 3.0,
            "top_run_max_mm": 5.0, "tap_max_mm": 3.0, "bypass_max_mm": 3.0, "series_rl_min_db": 20.0, "bypass_max_ohm": 25.0,
            # An RF connector's ground pads: "fill" places as many vias as fit, or give a number. Fewer than the minimum is reported.
            "connector_ground_vias": "fill", "connector_ground_min_vias": 2,
            # Automatic exposed-pad thermal via grid & power-scaled thermal welding
            "thermal_ep_min_mm": 1.5, "thermal_via_pitch_mm": 1.0, "thermal_watts_per_via": 0.2,
            # Option-1 Hybrid Via-Welding & VIPPO policy (locked across R3.1 4L vs 12L/14L HDI):
            # - "option1_hybrid": zero non-VIPPO drills inside small SMD pads; twin outer-edge tangent annulus welds
            #   with >= 0.18 mm LPI solder-mask dam on 4L RF; open 0.20-0.26 mm paddle arrays with 40-60% segmented paste.
            "via_policy": "option1_hybrid",
            "via_weld_hole_gap_mm": 0.18,
            "via_mask_dam_error_mm": 0.10,
            "via_mask_dam_warn_mm": 0.15,
            "small_pad_minor_max_mm": 1.25,
            "small_pad_area_max_mm2": 0.65,
            "ep_min_area_mm2": EP_MIN_AREA_MM2,
            "shunt_twin_weld_vias": True,
            "shunt_min_gnd_vias": 2,
            "via_tangent_max_mm": 0.05,
            "hs_connector_gnd_via_max_mm": 0.60,
            "paddle_paste_min_ratio": 0.40,
            "paddle_paste_max_ratio": 0.60,
            "paddle_paste_drill_clearance_mm": 0.10,
            "bias_shunt_stub_max_mm": 0.30,
            "inductor_reach_mm": 3.0,
            "inductor_axis_offset_mm": 0.25,
            "inductor_angle_tol_deg": 5.0,
            "port_esd_max_pf": 0.5,
            "bias_t_vrwm_margin_ratio": 1.0,
            # A number puts a shunt tap's RF pad beside the line, this far from the line's edge to the pad's edge, on a stub of the line.
            # {REF: mm} does it for the taps named only, as `describe` writes for a board with some taps beside the line and some on it.
            # 0.1 mm is a common fabricator's minimum solder-mask web, which keeps the land's opening off the line: an assumption, so check
            # yours. Off by default: on gain_block_demo it lowered the choke hops' return loss from 28.7 to 25.0 dB in em_hops, since the
            # whole land then loads the line, where on it the line's own copper is part of the land. See docs/rf-layout-rules.md.
            "tap_stub_mm": None}


def is_rf_connector(part: dict | None) -> bool:
    """True for a coax connector, read from its footprint, part number or value."""
    part = part or {}
    return any(RF_CONNECTOR.search(str(part.get(k) or "")) for k in ("footprint", "mpn", "value"))


def land_pattern(mpn: str | None) -> dict | None:
    for pattern, rule in LAND_PATTERNS:
        if mpn and re.search(pattern, mpn, re.I):
            return rule
    return None


def fence_pitch(high_ghz: float | None, eps_eff: float = 3.25) -> float:
    """70 mil, or a twentieth of a guided wavelength at the top of the band if that's tighter."""
    if not high_ghz:
        return FENCE_PITCH_MM
    return min(FENCE_PITCH_MM, C_M_S / (high_ghz * 1e9 * math.sqrt(eps_eff)) / 20 * 1000)


def capacitance_f(value: str | None) -> float | None:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([pnu])\s*F?\b", str(value or ""), re.I) or re.match(r"^\s*(\d+)([pnu])(\d+)\b", str(value or ""), re.I)
    if not m:
        return None
    number = float(f"{m[1]}.{m[3]}") if m.re.groups == 3 else float(m[1])
    return number * {"p": 1e-12, "n": 1e-9, "u": 1e-6}[m[2].lower()]


def series_cap(c_f: float, esl_nh: float, f_hz: float) -> float:
    """A chip capacitor's reactance with its own inductance, in ohm. Below its resonance it's a capacitor, and above it an inductor."""
    w = 2 * math.pi * f_hz
    return w * esl_nh * 1e-9 - 1 / (w * c_f)


def series_rl_db(x_ohm: float, z0: float = 50.0) -> float:
    return -20 * math.log10(max(abs(x_ohm) / math.hypot(2 * z0, x_ohm), 1e-6))


def srf_ghz(c_f: float, esl_nh: float) -> float:
    return 1 / (2 * math.pi * math.sqrt(esl_nh * 1e-9 * c_f)) / 1e9


def _seg_distance(p: tuple, a: tuple, b: tuple) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _crosses(a: tuple, b: tuple, c: tuple, d: tuple) -> bool:
    return LineString([a, b]).intersects(LineString([c, d]))


def _pad_edge_distance(pad: dict, x: float, y: float) -> float:
    t = math.radians(-pad.get("rot", 0.0))
    dx, dy = x - pad["x"], y - pad["y"]
    u, v = dx * math.cos(t) + dy * math.sin(t), -dx * math.sin(t) + dy * math.cos(t)
    return math.hypot(max(abs(u) - pad["w"] / 2, 0.0), max(abs(v) - pad["h"] / 2, 0.0))


def pad_outline(pad: dict) -> Polygon:
    """A pad's rectangle in board millimetres, at its own angle."""
    t = math.radians(-pad.get("rot", 0.0))
    w, h = pad["w"] / 2, pad["h"] / 2
    return Polygon([(pad["x"] + u * math.cos(t) - v * math.sin(t), pad["y"] + u * math.sin(t) + v * math.cos(t))
                    for u, v in ((w, h), (-w, h), (-w, -h), (w, -h))])


def line_through_land(pad: dict, tracks: list, layer: str) -> bool:
    """Whether a net's own track runs through a pad: its centrelines cross the pad's edge twice or more, entering and leaving. A stub
    that ends on or in the pad crosses once."""
    edge = pad_outline(pad).exterior
    crossings = 0
    for t in tracks:
        if t.kind == "via" or t.net != pad["net"] or t.layer != layer or math.dist(t.start, t.end) < 1e-6:
            continue
        hit = LineString([t.start, t.end]).intersection(edge)
        if hit.is_empty:
            continue
        points = {(round(g.x, 4), round(g.y, 4)) for g in getattr(hit, "geoms", [hit]) if g.geom_type == "Point"}
        # An end that stops on the edge doesn't cross it.
        crossings += sum(1 for q in points if min(math.dist(q, t.start), math.dist(q, t.end)) > 1e-3)
    return crossings >= 2


def parallel_runs(tracks: list, rf_nets: set, gap_mm: float, angle_deg: float = 10.0) -> dict:
    """How far each other net runs alongside each RF net on one layer, edge to edge within `gap_mm`."""
    total: dict[tuple, float] = {}
    rf = [t for t in tracks if t.net in rf_nets and t.kind != "via"]
    for other in (t for t in tracks if t.kind != "via" and t.net not in rf_nets and t.net != "GND"):
        ox, oy = other.end[0] - other.start[0], other.end[1] - other.start[1]
        length = math.hypot(ox, oy)
        if length < 0.1:
            continue
        for line in (t for t in rf if t.layer == other.layer):
            lx, ly = line.end[0] - line.start[0], line.end[1] - line.start[1]
            run = math.hypot(lx, ly)
            if run < 0.1 or abs(ox * ly - oy * lx) / (length * run) > math.sin(math.radians(angle_deg)):
                continue
            ux, uy = lx / run, ly / run
            s = sorted(((p[0] - line.start[0]) * ux + (p[1] - line.start[1]) * uy) for p in (other.start, other.end))
            overlap = min(s[1], run) - max(s[0], 0.0)
            mid = ((other.start[0] + other.end[0]) / 2, (other.start[1] + other.end[1]) / 2)
            edge = _seg_distance(mid, line.start, line.end) - (other.width + line.width) / 2
            if overlap > 0 and edge <= gap_mm:
                key = (other.net, line.net)
                total[key] = total.get(key, 0.0) + overlap
    return total


def longest_top_run(tracks: list, net: str, layer: str = "F.Cu") -> tuple[float, float]:
    """A net's total length on a layer, and its longest connected stretch."""
    segs = [t for t in tracks if t.net == net and t.kind != "via" and t.layer == layer]
    total = sum(math.dist(t.start, t.end) for t in segs)
    group = list(range(len(segs)))

    def find(i: int) -> int:
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i

    for i, a in enumerate(segs):
        for j in range(i):
            b = segs[j]
            if min(math.dist(x, y) for x in (a.start, a.end) for y in (b.start, b.end)) < 0.01:
                group[find(i)] = find(j)
    sums: dict[int, float] = {}
    for i, t in enumerate(segs):
        sums[find(i)] = sums.get(find(i), 0.0) + math.dist(t.start, t.end)
    return round(total, 2), round(max(sums.values(), default=0.0), 2)


def _ground_points(tracks: list, pads: list, extra_vias: list | None = None) -> tuple[list, list]:
    """What ties the coplanar ground down beside a line: GND vias, and GND pads on the top layer, whose own vias take them to the plane."""
    vias = [(t.start[0], t.start[1], t.width / 2) for t in tracks if t.kind == "via" and t.net == "GND"]
    vias += [(x, y, r) for x, y, r in (extra_vias or [])]
    return vias, [p for p in pads if p["net"] == "GND" and p.get("front", True)]


def _rf_segments(tracks: list, nets: set) -> list:
    return [t for t in tracks if t.kind != "via" and t.layer == "F.Cu" and t.net in nets and math.dist(t.start, t.end) >= 0.05]


def fence_gaps(tracks: list, pads: list, nets: set, pitch: float, band: float, extra_vias: list | None = None) -> list[dict]:
    """Along each side of each top-layer RF segment, the runs between ground connections longer than two pitches.

    A ground connection is a GND via, or a GND pad whose edge lies within `band` of the trace's edge, since a part's ground pad beside the line
    ties the coplanar ground as well as a via does. A segment shorter than two pitches can't hold a gap, so `fence_holes` covers those.
    """
    vias, ground_pads = _ground_points(tracks, pads, extra_vias)
    points = vias + [(p["x"], p["y"], min(p["w"], p["h"]) / 2) for p in ground_pads]
    out = []
    for t in _rf_segments(tracks, nets):
        (x1, y1), (x2, y2) = t.start, t.end
        length = math.hypot(x2 - x1, y2 - y1)
        if length < 2 * pitch:
            continue
        ux, uy = (x2 - x1) / length, (y2 - y1) / length
        for side in (1, -1):
            stops = [0.0, length]
            for vx, vy, r in points:
                along = (vx - x1) * ux + (vy - y1) * uy
                lateral = ((vx - x1) * -uy + (vy - y1) * ux) * side
                if -0.5 <= along <= length + 0.5 and 0 < lateral - r < t.width / 2 + band:
                    stops.append(min(max(along, 0.0), length))
            stops.sort()
            for a, c in zip(stops, stops[1:]):
                if c - a > 2 * pitch:
                    out.append({"net": t.net, "side": side, "kind": "gap", "length_mm": round(c - a, 2), "s": (a, c), "start": (x1, y1), "dir": (ux, uy),
                                "width": t.width, "at": (round(x1 + ux * (a + c) / 2, 3), round(y1 + uy * (a + c) / 2, 3))})
    return out


def fence_holes(tracks: list, pads: list, courtyards: list, nets: set, pitch: float, line_mm: float, extra_vias: list | None = None) -> list[dict]:
    """Points on the fence line, at the trace's edge plus `line_mm`, more than one pitch from any ground connection. Walked in 0.2 mm steps on
    segments of any length, so it catches what the gap test misses on short hops between parts. A point inside a part's courtyard is the part's own
    business and is skipped. One hole per side per segment, since one via there closes it."""
    vias, ground_pads = _ground_points(tracks, pads, extra_vias)
    yards = [c for c in courtyards if "x1" in c and not c.get("back")]
    out = []
    for t in _rf_segments(tracks, nets):
        (x1, y1), (x2, y2) = t.start, t.end
        length = math.hypot(x2 - x1, y2 - y1)
        ux, uy = (x2 - x1) / length, (y2 - y1) / length
        off = t.width / 2 + line_mm
        for side in (1, -1):
            for k in range(int(length / 0.2) + 1):
                s = k * 0.2
                x, y = x1 + ux * s - uy * off * side, y1 + uy * s + ux * off * side
                if any(c["x1"] <= x <= c["x2"] and c["y1"] <= y <= c["y2"] for c in yards):
                    continue
                near = min([math.hypot(x - vx, y - vy) for vx, vy, _ in vias] + [_pad_edge_distance(p, x, y) for p in ground_pads] + [99.0])
                if near > pitch:
                    out.append({"net": t.net, "side": side, "kind": "hole", "length_mm": 0.0, "s": (s - 1.2, s + 1.2), "start": (x1, y1), "dir": (ux, uy),
                                "width": t.width, "at": (round(x, 3), round(y, 3))})
                    break
    return out

def audit(tracks: list, facts: dict, chains: list, rails: list, parts: dict, band_ghz: tuple, reference: str, coverage: dict, copper_layers: int, cfg: dict | None = None) -> tuple[dict, list[tuple]]:
    """Measure a board against the rules. Returns metrics, and findings as (id, message, severity)."""
    c = {**DEFAULTS, **(cfg or {})}
    pads = facts["pads"]
    by_name = {f"{p['ref']}.{p['pad']}": p for p in pads}
    by_ref: dict[str, list] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)
    yard = {y["ref"]: y for y in facts.get("courtyards", [])}
    rf_nets = {row[0] for row in chains}
    # A plated ground hole reaches the plane whether the router drew it or the footprint brought it: KiCad's TT1224 PL-258
    # land pattern carries its maker's vias as pads. An unplated hole has no net, so it isn't counted.
    ground_vias = [t.start for t in tracks if t.kind == "via" and t.net == "GND"] + \
        [(p["x"], p["y"]) for p in pads if p["net"] == "GND" and (p.get("drill") or 0) > 0]
    findings: list[tuple] = []
    metrics: dict = {}

    def value_of(ref: str) -> str:
        return str((parts.get(ref) or {}).get("value") or yard.get(ref, {}).get("value") or "")

    def identity(ref: str) -> str:
        return str((parts.get(ref) or {}).get("mpn") or value_of(ref))

    # Via fence
    pitch = float(c.get("fence_pitch_mm") or fence_pitch(band_ghz[1], float(c.get("eps_eff", 3.25))))
    # Read as a reviewer reads it: gaps over two pitches between ground connections, and fence-line points over one pitch from any.
    gaps = fence_gaps(tracks, pads, rf_nets, pitch, float(c["fence_band_mm"]))
    holes = fence_holes(tracks, pads, facts.get("courtyards") or [], rf_nets, pitch, float(c["fence_line_mm"]))
    metrics["fence"] = {"pitch_mm": round(pitch, 3), "gaps": len(gaps), "holes": len(holes), "longest_gap_mm": max((g["length_mm"] for g in gaps), default=0.0),
                        "open_at": [{"net": g["net"], "kind": g["kind"], "at": g["at"]} for g in (gaps + holes)[:12]]}
    for net in sorted({g["net"] for g in gaps + holes}):
        mine = [g for g in gaps + holes if g["net"] == net]
        worst = max((g["length_mm"] for g in mine if g["kind"] == "gap"), default=None)
        what = ", ".join(x for x in (f"{sum(g['kind'] == 'gap' for g in mine)} gap(s) up to {worst} mm" if worst else "",
                                     f"{sum(g['kind'] == 'hole' for g in mine)} hole(s)" if any(g["kind"] == "hole" for g in mine) else "") if x)
        findings.append((f"rf_layout:fence:{net}", f"{net}: {what} in the ground-via fence, against a {pitch:.2f} mm pitch, first near ({mine[0]['at'][0]}, {mine[0]['at'][1]}). "
                         "A gap is over two pitches between ground connections, and a hole is a fence-line point over one pitch from any", "warning"))

    # The plane under the line
    iso_nets = set(c.get("isolation_nets") or ())
    if coverage:
        active_cov = {net: row for net, row in coverage.items() if net not in iso_nets}
        if iso_nets & set(coverage):
            metrics["plane_coverage_exempt"] = sorted(iso_nets & set(coverage))
        if active_cov:
            worst = min(v["coverage"] for v in active_cov.values())
            metrics["plane_coverage_min"] = round(worst, 4)
        for net, row in active_cov.items():
            if row["coverage"] < float(c["coverage_warn"]):
                severity = "error" if row["coverage"] < float(c["coverage_error"]) else "warning"
                findings.append((f"rf_layout:plane:{net}", f"{net}: {reference} covers {row['coverage'] * 100:.1f}% of the trace's width near ({row['at'][0]}, {row['at'][1]}). Look for a via's antipad or a split there", severity))

    # Other nets through an RF part's pad gap
    through = []
    tapped = sorted({p["ref"] for p in pads if p["net"] in rf_nets and len(by_ref[p["ref"]]) == 2})
    for ref in tapped:
        a, b = by_ref[ref]
        if not (a["front"] and b["front"]):
            continue
        own = {a["net"], b["net"], "GND"}
        for t in tracks:
            if t.kind != "via" and t.layer == "F.Cu" and t.net not in own and _crosses(t.start, t.end, (a["x"], a["y"]), (b["x"], b["y"])):
                through.append(ref)
                findings.append((f"rf_layout:pad_gap:{ref}", f"{t.net} runs between the pads of {ref} on F.Cu. Keep other nets out of an RF part's pad gap: move it to an inner layer", "warning"))
                break
    metrics["pad_gap_runs"] = len(through)

    # A limiter's ground stays whole, on every layer
    split = []
    for ref, own_pads in by_ref.items():
        if not LIMITER.search(identity(ref)) or len(own_pads) < 3:
            continue
        field = MultiPoint([(p["x"], p["y"]) for p in own_pads]).convex_hull.buffer(0.2)
        own = {p["net"] for p in own_pads} | {"GND"}
        for t in tracks:
            if t.kind != "via" and t.net not in own and field.intersects(LineString([t.start, t.end])):
                split.append(ref)
                findings.append((f"rf_layout:limiter:{ref}", f"{t.net} on {t.layer} runs under the pad field of limiter {ref}, which splits the ground it's referenced to", "warning"))
                break
    metrics["limiters_split"] = len(split)

    # Coupling alongside the line
    runs = parallel_runs(tracks, rf_nets, float(c["parallel_gap_mm"]))
    metrics["parallel_longest_mm"] = round(max(runs.values(), default=0.0), 2)
    for (other, line), length in runs.items():
        if length > float(c["parallel_max_mm"]):
            findings.append((f"rf_layout:parallel:{other}:{line}", f"{other} runs {length:.1f} mm beside {line} within {c['parallel_gap_mm']} mm, on one layer. Angle it away or move it to an inner layer", "warning"))

    # Supply on an inner layer
    top = {}
    if copper_layers > 2:
        for rail in rails:
            net = rail["net"]
            if net in rf_nets:
                continue
            total, longest = longest_top_run(tracks, net)
            top[net] = {"total_mm": total, "longest_mm": longest}
            if longest > float(c["top_run_max_mm"]):
                findings.append((f"rf_layout:top_supply:{net}", f"{net} has a {longest} mm run on F.Cu. Supply belongs on an inner layer under whole ground, with a via beside each pad", "warning"))
    metrics["supply_on_top"] = top

    # Taps and bias
    taps, bypasses, through_land = {}, {}, []
    for row in chains:
        net, entry, leave = row[0], str(row[1]), str(row[2])
        if entry not in by_name or leave not in by_name:
            continue
        a, b = by_name[entry], by_name[leave]
        for p in pads:
            name = f"{p['ref']}.{p['pad']}"
            if p["net"] != net or name in (entry, leave) or p["net"] == "GND":
                continue
            stub = _seg_distance((p["x"], p["y"]), (a["x"], a["y"]), (b["x"], b["y"]))
            taps[name] = round(stub, 2)
            if stub > float(c["tap_max_mm"]):
                findings.append((f"rf_layout:tap:{name}", f"{name} sits {stub:.1f} mm off {net}, a stub that loads the line. Put the part at the junction, with its pad in the trace if it fits", "warning"))
            shunt = len(by_ref[p["ref"]]) == 2 and all(q["net"] != net for q in by_ref[p["ref"]] if q is not p)
            if shunt and line_through_land(p, tracks, "F.Cu" if p.get("front", True) else "B.Cu"):
                through_land.append(name)
                # A measurement either way. Only a board that was asked for taps beside the line and didn't get one is reported.
                asked = c["tap_stub_mm"].get(p["ref"]) if isinstance(c["tap_stub_mm"], dict) else c["tap_stub_mm"]
                if asked is not None:
                    findings.append((f"rf_layout:tap_land:{name}", f"{net} runs through the land of {name}, though rf_layout.tap_stub_mm asks for "
                                     f"the pad beside the line, {asked} mm from its edge", "warning"))
            if re.match(r"L\d", p["ref"]) and len(by_ref[p["ref"]]) == 2:
                cold = next(q for q in by_ref[p["ref"]] if q is not p)
                caps = []
                if cold["net"] == "GND":        # a shunt inductor to ground, part of a match, has no cold end to bypass
                    continue
                for q in pads:
                    if q["net"] == cold["net"] and q["ref"].startswith("C") and len(by_ref[q["ref"]]) == 2 and any(r["net"] == "GND" for r in by_ref[q["ref"]]):
                        farads = capacitance_f(value_of(q["ref"]))
                        if farads:
                            caps.append((farads, math.dist((q["x"], q["y"]), (cold["x"], cold["y"])), q["ref"]))
                if caps:
                    caps.sort()
                    near = min(caps, key=lambda x: x[1])
                    smallest = caps[0]
                    esl = _esl(parts, smallest[2])
                    worst = max(abs(series_cap(smallest[0], esl + VIA_L_NH, f * 1e9)) for f in band_ghz)
                    bypasses[p["ref"]] = {"smallest": smallest[2], "distance_mm": round(smallest[1], 2), "nearest": near[2], "worst_ohm": round(worst, 1)}
                    if smallest[2] != near[2]:
                        findings.append((f"rf_layout:bypass_order:{p['ref']}", f"{p['ref']}'s nearest bypass is {near[2]}, but its smallest is {smallest[2]}. Smallest goes nearest the cold end, then larger", "warning"))
                    if smallest[1] > float(c["bypass_max_mm"]):
                        findings.append((f"rf_layout:bypass_far:{p['ref']}", f"{smallest[2]} is {smallest[1]:.1f} mm from {p['ref']}'s cold pad", "warning"))
                    if worst > float(c["bypass_max_ohm"]):
                        findings.append((f"rf_layout:bypass_z:{p['ref']}", f"{smallest[2]} ({value_of(smallest[2])}) estimates {worst:.0f} ohm to ground at a band edge with its via. Check its measured S-parameters", "warning"))
    metrics["taps_mm"], metrics["bypass"], metrics["taps_through_land"] = taps, bypasses, through_land

    # Series capacitors, from a chip's typical inductance. Its measured S-parameters decide.
    blocks = {}
    for ref, own_pads in by_ref.items():
        if not ref.startswith("C") or len(own_pads) != 2 or not all(p["net"] in rf_nets for p in own_pads):
            continue
        farads = capacitance_f(value_of(ref))
        if not farads:
            continue
        esl = _esl(parts, ref)
        rl = min(series_rl_db(series_cap(farads, esl, f * 1e9)) for f in band_ghz)
        blocks[ref] = {"value": value_of(ref), "srf_ghz": round(srf_ghz(farads, esl), 2), "worst_rl_db": round(rl, 1)}
        if rl < float(c["series_rl_min_db"]):
            findings.append((f"rf_layout:series_cap:{ref}", f"{ref} ({value_of(ref)}) estimates {rl:.1f} dB return loss at a band edge, resonating at {srf_ghz(farads, esl):.2f} GHz. Check its measured S-parameters", "warning"))
        elif srf_ghz(farads, esl) < band_ghz[0] * 0.7:
            findings.append((f"rf_layout:series_cap:{ref}", f"{ref} ({value_of(ref)}) resonates at {srf_ghz(farads, esl):.2f} GHz, so it's an inductor across the band, and some parts have a parasitic resonance there. Check its measured S-parameters", "warning"))
    metrics["series_caps"] = blocks

    # Filters tied at a node
    for net in rf_nets:
        filters = {p["ref"] for p in pads if p["net"] == net and FILTER.search(p["ref"]) or (p["net"] == net and FILTER.search(identity(p["ref"])))}
        if len(filters) >= 3:
            findings.append((f"rf_layout:tee:{net}", f"{net} ties {len(filters)} filters together. A plain node reflects what each one rejects, so loss swings with phase. Use a multiplexer", "warning"))

    # Maker's ground patterns
    short = []
    radius_reach = 0.9
    for ref, own_pads in by_ref.items():
        rule = land_pattern(identity(ref))
        if not rule:
            continue
        named = {p["pad"]: p for p in own_pads}
        grounds = [p for p in own_pads if p["net"] == "GND"]
        for p in grounds:
            if p["pad"] in rule.get("paddle", {}):
                nx, ny = rule["paddle"][p["pad"]]
                got = sum(1 for v in ground_vias if _pad_edge_distance(p, *v) == 0)
                if got < nx * ny:
                    short.append(f"{ref}.{p['pad']}: {got} of {nx * ny} paddle vias")
                continue
            want = rule.get("pins", {}).get(p["pad"], rule.get("per_ground_pin", 0))
            got = sum(1 for v in ground_vias if _pad_edge_distance(p, *v) <= radius_reach)
            if got < want:
                short.append(f"{ref}.{p['pad']}: {got} of {want} vias")
        for x, y in rule.get("mid", []):
            if x in named and y in named and named[x]["net"] == "GND" == named[y]["net"]:
                at = ((named[x]["x"] + named[y]["x"]) / 2, (named[x]["y"] + named[y]["y"]) / 2)
                if not any(math.dist(at, v) <= 0.6 for v in ground_vias):
                    short.append(f"{ref}: no via under the body between pads {x} and {y}")
        for pairs in rule.get("under", []):
            for x, y in pairs:
                if x in named and y in named:
                    at = ((named[x]["x"] + named[y]["x"]) / 2, (named[x]["y"] + named[y]["y"]) / 2)
                    if not any(math.dist(at, v) <= 0.6 for v in ground_vias):
                        short.append(f"{ref}: no via in the row under the body, between pads {x} and {y}")
    metrics["ground_pattern_short"] = short

    # RF connectors: the shield's return reaches the plane through every via on the ground pads.
    floor = int(c["connector_ground_min_vias"])
    thin = []
    for ref, own_pads in by_ref.items():
        if not is_rf_connector({**(parts.get(ref) or {}), "value": value_of(ref)}):
            continue
        for p in own_pads:
            if p["net"] == "GND":
                got = sum(1 for v in ground_vias if _pad_edge_distance(p, *v) <= radius_reach)
                if got < floor:
                    thin.append(f"{ref}.{p['pad']}: {got}")
    metrics["connector_ground_thin"] = thin
    if thin:
        findings.append(("rf_layout:connector_ground", f"RF connector ground pads with fewer than {floor} vias: " + "; ".join(thin[:8])
                         + (f"; and {len(thin) - 8} more" if len(thin) > 8 else "") + ". The cable's return current reaches the plane through them", "warning"))
    if short:
        findings.append(("rf_layout:ground_pattern", "Short of the maker's ground-via pattern: " + "; ".join(short[:8]) + (f"; and {len(short) - 8} more" if len(short) > 8 else ""), "warning"))

    # Optional EL-19 / EL-20 / EL-23 extended RF checks (enabled via rf_layout config keys).
    if c.get("check_bias_shunt_stub"):
        bs_metrics, bs_find = audit_bias_shunt_stubs(pads, chains, max_stub_mm=float(c["bias_shunt_stub_max_mm"]))
        metrics["bias_shunt_stubs"] = bs_metrics
        findings.extend(bs_find)
    if c.get("check_continuous_fence"):
        cf_metrics, cf_find = continuous_cpwg_fence_gaps(
            tracks, pads, chains, pitch_mm=pitch, band_mm=float(c.get("fence_band_mm", 2.0)),
            max_gap_mm=float(c["fence_max_gap_mm"]) if c.get("fence_max_gap_mm") is not None else None,
        )
        metrics["continuous_fence"] = cf_metrics
        findings.extend(cf_find)
    if c.get("check_shunt_gnd_vias"):
        sv_metrics, sv_find = audit_shunt_gnd_vias(
            tracks, pads, rf_nets, min_vias=int(c["shunt_min_gnd_vias"]),
            max_tangent_mm=float(c["via_tangent_max_mm"]),
        )
        metrics["shunt_gnd_vias"] = sv_metrics
        findings.extend(sv_find)
    if c.get("hs_connectors") or c.get("check_hs_connector_gnd_vias"):
        hc_metrics, hc_find = audit_hs_connector_gnd_vias(
            tracks, pads, parts, connector_refs=c.get("hs_connectors"),
            max_mm=float(c["hs_connector_gnd_via_max_mm"]),
        )
        metrics["hs_connector_gnd_vias"] = hc_metrics
        findings.extend(hc_find)
    if c.get("unshielded_inductors") or c.get("check_orthogonal_inductors"):
        ind_refs = c.get("unshielded_inductors") if isinstance(c.get("unshielded_inductors"), (list, tuple, set)) else None
        in_metrics, in_find = audit_orthogonal_inductors(
            pads, inductor_refs=ind_refs,
            reach_mm=float(c["inductor_reach_mm"]),
            axis_offset_mm=float(c["inductor_axis_offset_mm"]),
            tolerance_deg=float(c["inductor_angle_tol_deg"]),
        )
        metrics["orthogonal_inductors"] = in_metrics
        findings.extend(in_find)
    if c.get("port_esd") or c.get("ports"):
        esd_metrics, esd_find = audit_port_esd_protection(
            pads, parts, c.get("port_esd") or c.get("ports"),
            max_pf=float(c["port_esd_max_pf"]),
            vrwm_margin_ratio=float(c["bias_t_vrwm_margin_ratio"]),
        )
        metrics["port_esd"] = esd_metrics
        findings.extend(esd_find)
    return metrics, findings


def is_exposed_thermal_paddle(
    pad: dict,
    *,
    min_area_mm2: float = EP_MIN_AREA_MM2,
    ground_nets: tuple[str, ...] | set[str] = ("GND",),
) -> bool:
    """Separate `>= 1.0 mm²` ground exposed thermal paddles from `< 1.0 mm²` non-EP SMD pads."""
    if pad.get("net") not in ground_nets:
        return False
    w = float(pad.get("w", 2.0 * float(pad.get("hw", 0.0))))
    h = float(pad.get("h", 2.0 * float(pad.get("hh", 0.0))))
    return (w * h) >= float(min_area_mm2) - 1e-6


def _via_tenting_sides(via_node: list) -> set[str]:
    """Return the set of tented sides (`{'front', 'back'}`) declared on a KiCad `(via ...)` S-expression."""
    from .pcbfile import _child
    tent = _child(via_node, "tenting")
    if not tent:
        return set()
    sides: set[str] = set()
    for item in tent[1:]:
        if isinstance(item, str) and item in ("front", "back"):
            sides.add(item)
        elif isinstance(item, list) and len(item) >= 2 and item[0] in ("front", "back"):
            if str(item[1]).lower() not in ("no", "none", "false", "0"):
                sides.add(str(item[0]))
    return sides


def audit_exposed_paddle_paste_and_tenting(
    board,
    *,
    min_area_mm2: float = EP_MIN_AREA_MM2,
    paste_min_ratio: float = 0.40,
    paste_max_ratio: float = 0.60,
    min_paste_drill_mm: float = 0.10,
    require_back_tenting: bool = False,
    ground_nets: tuple[str, ...] | set[str] = ("GND",),
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit `>= 1.0 mm²` exposed thermal paddles with internal vias for windowed paste, drill clearance, and tenting."""
    from shapely.geometry import Point
    from shapely.ops import unary_union

    from .pcbfile import _child, _children, _val, footprint_pose

    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    # Index raw via nodes with tenting flags alongside coordinates/drill.
    vias_raw: list[dict] = []
    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] == "via"):
            continue
        net = _val(node, "net", "")
        net = numbered.get(net, net)
        at = _child(node, "at")
        if not at or len(at) < 3:
            continue
        lyrs = _child(node, "layers")
        layer_pair = tuple(str(x) for x in (lyrs[1:] if lyrs else ()))
        vias_raw.append({
            "net": net,
            "x": float(at[1]),
            "y": float(at[2]),
            "size": float(_val(node, "size", 0) or 0),
            "drill": float(_val(node, "drill", 0) or 0),
            "layers": layer_pair,
            "tented": _via_tenting_sides(node),
        })

    def _to_board(fx: float, fy: float, frot: float, lx: float, ly: float) -> tuple[float, float]:
        th = math.radians(frot)
        return (fx + lx * math.cos(th) + ly * math.sin(th), fy - lx * math.sin(th) + ly * math.cos(th))

    def _rect_poly(cx: float, cy: float, w: float, h: float, rot_deg: float) -> Polygon:
        t = math.radians(-rot_deg)
        hw, hh = w / 2.0, h / 2.0
        return Polygon([
            (cx + u * math.cos(t) - v * math.sin(t), cy + u * math.sin(t) + v * math.cos(t))
            for u, v in ((hw, hh), (-hw, hh), (-hw, -hh), (hw, -hh))
        ])

    findings: list[tuple[str, str, str]] = []
    paddles_checked = 0
    paste_ratio_issues: list[str] = []
    drill_clr_issues: list[str] = []
    tenting_issues: list[str] = []

    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fx, fy, frot = footprint_pose(fp)
        props = {str(p[1]): str(p[2]) for p in _children(fp, "property") if len(p) >= 3}
        ref = props.get("Reference") or str(_val(fp, "fp_text") or "?")

        # Collect paste polygons on F.Paste and B.Paste from both paste pads and custom fp_poly / fp_rect graphics.
        paste_polys: dict[str, list[Polygon]] = {"F": [], "B": []}
        ep_pads: list[dict] = []
        for pad in _children(fp, "pad"):
            lyrs_nd = _child(pad, "layers")
            lyrs = [str(l) for l in (lyrs_nd[1:] if lyrs_nd else ())]
            at = _child(pad, "at")
            sz = _child(pad, "size")
            if not (at and sz and len(at) >= 3 and len(sz) >= 3):
                continue
            bx, by = _to_board(fx, fy, frot, float(at[1]), float(at[2]))
            prot = float(at[3]) if len(at) > 3 else frot
            w, h = float(sz[1]), float(sz[2])
            poly = _rect_poly(bx, by, w, h, prot)
            cu = [l for l in lyrs if l.endswith(".Cu")]
            if not cu:
                if "F.Paste" in lyrs:
                    paste_polys["F"].append(poly)
                if "B.Paste" in lyrs:
                    paste_polys["B"].append(poly)
                continue
            if ("F.Cu" in cu) == ("B.Cu" in cu):
                continue
            net_nd = _child(pad, "net")
            net_name = numbered.get(net_nd[-1], net_nd[-1]) if net_nd else ""
            side = "F" if "F.Cu" in cu else "B"
            if f"{side}.Paste" in lyrs:
                paste_polys[side].append(poly)
            pinfo = {
                "ref": ref, "name": f"{ref}.{pad[1]}", "net": net_name,
                "x": bx, "y": by, "w": w, "h": h, "rot": prot, "side": side,
                "poly": poly, "has_own_paste": f"{side}.Paste" in lyrs,
            }
            if is_exposed_thermal_paddle(pinfo, min_area_mm2=min_area_mm2, ground_nets=ground_nets):
                ep_pads.append(pinfo)

        for shape in fp:
            if not (isinstance(shape, list) and shape and shape[0] in ("fp_poly", "fp_rect")):
                continue
            lyr = str(_val(shape, "layer", ""))
            if lyr not in ("F.Paste", "B.Paste"):
                continue
            side = "F" if lyr == "F.Paste" else "B"
            if shape[0] == "fp_poly":
                pts_nd = _child(shape, "pts")
                pts = [_to_board(fx, fy, frot, float(q[1]), float(q[2]))
                       for q in (pts_nd[1:] if pts_nd else ()) if isinstance(q, list) and q[0] == "xy"]
                if len(pts) >= 3:
                    poly = Polygon(pts).buffer(0)
                    if not poly.is_empty:
                        paste_polys[side].append(poly)
            elif shape[0] == "fp_rect":
                st, en = _child(shape, "start"), _child(shape, "end")
                if st and en and len(st) >= 3 and len(en) >= 3:
                    x0, y0 = float(st[1]), float(st[2])
                    x1, y1 = float(en[1]), float(en[2])
                    pts = [_to_board(fx, fy, frot, cx, cy) for cx, cy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
                    poly = Polygon(pts).buffer(0)
                    if not poly.is_empty:
                        paste_polys[side].append(poly)

        for ep in ep_pads:
            cu_layer = f"{ep['side']}.Cu"
            inside_vias = [
                v for v in vias_raw
                if v["net"] in ground_nets
                and (not v["layers"] or cu_layer in v["layers"])
                and ep["poly"].buffer(1e-4).contains(Point(v["x"], v["y"]))
            ]
            if not inside_vias:
                continue
            paddles_checked += 1
            clipped = [p.intersection(ep["poly"]) for p in paste_polys[ep["side"]] if p.intersects(ep["poly"])]
            union_paste = unary_union(clipped) if clipped else Polygon()
            ratio = (union_paste.area / ep["poly"].area) if ep["poly"].area > 1e-9 else 0.0
            if ratio < paste_min_ratio - 1e-4 or ratio > paste_max_ratio + 1e-4:
                paste_ratio_issues.append(f"{ep['name']}({ratio:.1%})")
            if not union_paste.is_empty:
                for v in inside_vias:
                    gap = union_paste.distance(Point(v["x"], v["y"])) - v["drill"] / 2.0
                    if gap < min_paste_drill_mm - 1e-4:
                        drill_clr_issues.append(f"{ep['name']}@({v['x']:.2f},{v['y']:.2f})={gap:.3f}mm")
            if require_back_tenting:
                opp_side = "back" if ep["side"] == "F" else "front"
                untented = [v for v in inside_vias if opp_side not in v["tented"]]
                if untented:
                    tenting_issues.append(f"{ep['name']}({len(untented)}/{len(inside_vias)} missing {opp_side} tent)")

    if paste_ratio_issues:
        findings.append((
            "rules:paddle_paste_window",
            f"{len(paste_ratio_issues)} exposed thermal paddle(s) outside {paste_min_ratio:.0%}-{paste_max_ratio:.0%} paste window: "
            + ", ".join(paste_ratio_issues[:8]),
            "warning",
        ))
    if drill_clr_issues:
        findings.append((
            "rules:paddle_paste_drill_clearance",
            f"{len(drill_clr_issues)} exposed thermal paddle paste aperture(s) below {min_paste_drill_mm:.2f} mm paste-to-drill clearance: "
            + ", ".join(drill_clr_issues[:8]),
            "error",
        ))
    if tenting_issues:
        findings.append((
            "rules:paddle_back_tenting",
            f"{len(tenting_issues)} exposed thermal paddle(s) lack opposite-side via tenting: "
            + ", ".join(tenting_issues[:8]),
            "error",
        ))
    return {
        "paddles_checked": paddles_checked,
        "paste_ratio_issues": paste_ratio_issues,
        "drill_clearance_issues": drill_clr_issues,
        "tenting_issues": tenting_issues,
    }, findings


def audit_shunt_gnd_vias(
    tracks: list,
    pads: list[dict],
    rf_nets: set[str],
    *,
    min_vias: int = 2,
    max_tangent_mm: float = 0.05,
    reach_mm: float = 0.80,
    ground_net: str = "GND",
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Check 2-pad shunt components on `rf_nets` for `>= min_vias` GND vias and pad-edge tangency."""
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)
    gnd_vias = [(t.start[0], t.start[1], t.width / 2.0) for t in tracks if t.kind == "via" and t.net == ground_net]
    under_count: list[str] = []
    off_tangent: list[str] = []
    checked = 0
    for ref, own in sorted(by_ref.items()):
        if len(own) != 2:
            continue
        nets = {p["net"] for p in own}
        if ground_net not in nets or not (nets & rf_nets):
            continue
        gpad = next(p for p in own if p["net"] == ground_net)
        checked += 1
        near = [(vx, vy, vr, _pad_edge_distance(gpad, vx, vy)) for vx, vy, vr in gnd_vias]
        close = [item for item in near if item[3] <= reach_mm + 1e-6]
        if len(close) < min_vias:
            under_count.append(f"{ref}.{gpad['pad']}({len(close)}/{min_vias})")
        tangent = [item for item in close if max(0.0, item[3] - item[2]) <= max_tangent_mm + 1e-6]
        if close and not tangent:
            best_gap = min(max(0.0, item[3] - item[2]) for item in close)
            off_tangent.append(f"{ref}.{gpad['pad']}(gap={best_gap:.3f}mm)")
    findings: list[tuple[str, str, str]] = []
    if under_count:
        findings.append((
            "rf_layout:shunt_gnd_vias",
            f"{len(under_count)} RF shunt pad(s) have fewer than {min_vias} GND vias: {', '.join(under_count[:8])}",
            "error",
        ))
    if off_tangent:
        findings.append((
            "rf_layout:via_tangency",
            f"{len(off_tangent)} RF shunt pad(s) exceed {max_tangent_mm:.2f} mm pad-edge via tangency (inductive stub): {', '.join(off_tangent[:8])}",
            "warning",
        ))
    return {"checked": checked, "under_count": under_count, "off_tangent": off_tangent}, findings


def audit_hs_connector_gnd_vias(
    tracks: list,
    pads: list[dict],
    parts: dict | None = None,
    *,
    connector_refs: list[str] | set[str] | None = None,
    max_mm: float = 0.60,
    ground_net: str = "GND",
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Verify every GND pin on high-speed connectors has a GND return via within `<= max_mm` (default 0.60 mm)."""
    parts = parts or {}
    explicit = set(connector_refs or ())
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)
    gnd_vias = [(t.start[0], t.start[1]) for t in tracks if t.kind == "via" and t.net == ground_net]
    gnd_vias += [(p["x"], p["y"]) for p in pads if p["net"] == ground_net and (p.get("drill") or 0) > 0]
    far_pins: list[str] = []
    checked = 0
    for ref, own in sorted(by_ref.items()):
        meta = parts.get(ref) or {}
        ident = " ".join(str(meta.get(k) or "") for k in ("footprint", "mpn", "value"))
        if explicit:
            if ref not in explicit:
                continue
        elif not HS_CONNECTOR.search(ident):
            continue
        for p in own:
            if p["net"] != ground_net:
                continue
            checked += 1
            nearest = min((_pad_edge_distance(p, vx, vy) for vx, vy in gnd_vias), default=math.inf)
            if nearest > max_mm + 1e-6:
                far_pins.append(f"{ref}.{p['pad']}({nearest:.2f}mm)")
    findings: list[tuple[str, str, str]] = []
    if far_pins:
        findings.append((
            "rf_layout:hs_connector_gnd_via",
            f"{len(far_pins)} high-speed connector GND pin(s) lack a return via within {max_mm:.2f} mm: {', '.join(far_pins[:8])}",
            "error",
        ))
    return {"checked": checked, "far_pins": far_pins, "max_mm": max_mm}, findings


def audit_bias_shunt_stubs(
    pads: list[dict],
    chains: list,
    *,
    max_stub_mm: float = 0.30,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit bias chokes and shunt passives for perpendicular stub offset `<= max_stub_mm` (0.30 mm) off the RF spine."""
    by_name = {f"{p['ref']}.{p['pad']}": p for p in pads}
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)
    stubs: dict[str, float] = {}
    findings: list[tuple[str, str, str]] = []
    for row in chains:
        net, entry, leave = row[0], str(row[1]), str(row[2])
        if entry not in by_name or leave not in by_name:
            continue
        a, b = by_name[entry], by_name[leave]
        for p in pads:
            name = f"{p['ref']}.{p['pad']}"
            if p["net"] != net or name in (entry, leave):
                continue
            own = by_ref.get(p["ref"], [])
            if len(own) != 2 or all(q["net"] == net for q in own):
                continue
            dist = _seg_distance((p["x"], p["y"]), (a["x"], a["y"]), (b["x"], b["y"]))
            stubs[name] = round(dist, 4)
            if dist > max_stub_mm + 1e-6:
                findings.append((
                    "rf:bias_shunt_stub",
                    f"{name} sits {dist:.3f} mm off {net} RF spine (max {max_stub_mm:.2f} mm)",
                    "error",
                ))
    return {"stubs_mm": stubs, "max_stub_mm": max_stub_mm, "violations": len(findings)}, findings


def continuous_cpwg_fence_gaps(
    tracks: list,
    pads: list[dict],
    chains: list,
    *,
    pitch_mm: float = FENCE_PITCH_MM,
    band_mm: float = 2.0,
    max_gap_mm: float | None = None,
    ground_net: str = "GND",
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit CPWG ground-via fence continuity across chained RF corridors including passive component bays."""
    by_name = {f"{p['ref']}.{p['pad']}": p for p in pads}
    limit = float(max_gap_mm) if max_gap_mm is not None else (2.0 * float(pitch_mm))
    gnd_pts = [(t.start[0], t.start[1], t.width / 2.0) for t in tracks if t.kind == "via" and t.net == ground_net]
    gnd_pts += [(p["x"], p["y"], min(p["w"], p["h"]) / 2.0) for p in pads if p["net"] == ground_net and p.get("front", True)]

    # Group contiguous chain hops into straight collinear corridors spanning component bays.
    corridors: list[list[tuple[str, tuple[float, float], tuple[float, float]]]] = []
    for row in chains:
        net, entry, leave = row[0], str(row[1]), str(row[2])
        if entry not in by_name or leave not in by_name:
            continue
        a = (by_name[entry]["x"], by_name[entry]["y"])
        b = (by_name[leave]["x"], by_name[leave]["y"])
        if math.dist(a, b) < 1e-4:
            continue
        ux, uy = (b[0] - a[0]) / math.dist(a, b), (b[1] - a[1]) / math.dist(a, b)
        merged = False
        if corridors:
            prev_net, pa, pb = corridors[-1][-1]
            p_len = math.dist(pa, pb)
            pux, puy = (pb[0] - pa[0]) / p_len, (pb[1] - pa[1]) / p_len
            # Same axis and small component bay gap (<= 6 mm) -> stitch into one continuous corridor.
            same_dir = (ux * pux + uy * puy) >= 0.985
            lateral = abs((a[0] - pa[0]) * (-puy) + (a[1] - pa[1]) * pux)
            if same_dir and lateral <= 0.5 and math.dist(pb, a) <= 6.0:
                corridors[-1].append((net, a, b))
                merged = True
        if not merged:
            corridors.append([(net, a, b)])

    gaps: list[dict] = []
    findings: list[tuple[str, str, str]] = []
    for idx, grp in enumerate(corridors):
        start, end = grp[0][1], grp[-1][2]
        length = math.dist(start, end)
        if length <= limit:
            continue
        ux, uy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
        nets_lbl = "->".join(dict.fromkeys(r[0] for r in grp))
        for side in (1, -1):
            stops = [0.0, length]
            for vx, vy, vr in gnd_pts:
                along = (vx - start[0]) * ux + (vy - start[1]) * uy
                lat = ((vx - start[0]) * (-uy) + (vy - start[1]) * ux) * side
                if -0.5 <= along <= length + 0.5 and 0 < lat - vr <= band_mm + 1e-6:
                    stops.append(min(max(along, 0.0), length))
            stops.sort()
            for s0, s1 in zip(stops, stops[1:]):
                span = s1 - s0
                if span > limit + 1e-6:
                    mid = (s0 + s1) / 2.0
                    at = (round(start[0] + ux * mid, 3), round(start[1] + uy * mid, 3))
                    gaps.append({"corridor": idx, "nets": nets_lbl, "side": side, "gap_mm": round(span, 3), "at": at})
                    findings.append((
                        "rf:cpwg_fence_gap",
                        f"CPWG corridor {nets_lbl} side {side} has {span:.2f} mm continuous fence gap (max {limit:.2f} mm) near {at}",
                        "warning",
                    ))
    return {"corridors": len(corridors), "max_gap_mm": limit, "gaps": gaps}, findings


def audit_orthogonal_inductors(
    pads: list[dict],
    *,
    inductor_refs: list[str] | set[str] | None = None,
    reach_mm: float = 3.0,
    axis_offset_mm: float = 0.25,
    tolerance_deg: float = 5.0,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Detect unshielded 2-pin inductors whose perpendicular winding axes aim end-to-midpoint (T-coupling)."""
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)
    explicit = set(inductor_refs) if inductor_refs is not None else None
    axes: list[tuple[str, LineString, float, bool]] = []
    for ref, own in sorted(by_ref.items()):
        if explicit is not None:
            if ref not in explicit:
                continue
        elif not re.match(r"^L\d", ref, re.I):
            continue
        if len(own) != 2:
            continue
        a, b = own[0], own[1]
        if math.dist((a["x"], a["y"]), (b["x"], b["y"])) < 1e-5:
            continue
        line = LineString([(a["x"], a["y"]), (b["x"], b["y"])])
        angle = math.degrees(math.atan2(b["y"] - a["y"], b["x"] - a["x"]))
        axes.append((ref, line, angle, bool(a.get("front", True))))

    pairs: list[dict] = []
    findings: list[tuple[str, str, str]] = []
    for i, (ra, la, ta, fa) in enumerate(axes):
        for rb, lb, tb, fb in axes[i + 1:]:
            if fa != fb or abs(math.remainder(ta - tb - 90.0, 180.0)) > tolerance_deg + 1e-6:
                continue
            for src, tgt in ((la, lb), (lb, la)):
                centre = tgt.centroid
                s0, s1 = src.coords[0], src.coords[1]
                dx, dy = s1[0] - s0[0], s1[1] - s0[1]
                offset = abs(dx * (centre.y - s0[1]) - dy * (centre.x - s0[0])) / src.length
                dist = src.distance(centre)
                if offset <= axis_offset_mm + 1e-6 and dist <= reach_mm + 1e-6:
                    pairs.append({"a": ra, "b": rb, "distance_mm": round(dist, 3), "axis_offset_mm": round(offset, 3)})
                    findings.append((
                        "rf:inductor_t_coupling",
                        f"unshielded inductors {ra} and {rb} are orthogonal ({dist:.2f} mm apart, axis offset {offset:.2f} mm); avoid end-to-midpoint T-coupling",
                        "warning",
                    ))
                    break
    return {"checked": len(axes), "coupled_pairs": pairs}, findings


def audit_port_esd_protection(
    pads: list[dict],
    parts: dict | None,
    ports_cfg: dict | list | None,
    *,
    max_pf: float = 0.5,
    vrwm_margin_ratio: float = 1.0,
    ground_net: str = "GND",
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Check external/RF ports for low-C (`<= 0.5 pF`) ESD diode presence and Bias-T `V_RWM > V_DC_BIAS_MAX` margin."""
    parts = parts or {}
    by_name = {f"{p['ref']}.{p['pad']}": p for p in pads}
    by_ref: dict[str, list[dict]] = {}
    for p in pads:
        by_ref.setdefault(p["ref"], []).append(p)

    entries: list[tuple[str, dict]] = []
    if isinstance(ports_cfg, dict):
        entries = list(ports_cfg.items())
    elif isinstance(ports_cfg, list):
        entries = [(str(row.get("name") or row.get("port_pad") or row.get("net") or f"port_{i}"), row) for i, row in enumerate(ports_cfg)]

    findings: list[tuple[str, str, str]] = []
    checked: dict[str, dict] = {}
    esd_ref_re = re.compile(r"^(?:D|TVS|ESD|U_ESD)\w*\d", re.I)

    for port_name, spec in entries:
        gnd = str(spec.get("ground_net") or ground_net)
        port_pad = by_name.get(str(spec.get("port_pad") or port_name))
        port_net = str(spec.get("net") or (port_pad["net"] if port_pad else ""))
        p_max_pf = float(spec.get("max_pf", max_pf))
        bias_v = float(spec.get("v_dc_bias_max_v", spec.get("dc_bias_v", spec.get("bias_v", 0.0))) or 0.0)
        ratio = float(spec.get("vrwm_margin_ratio", vrwm_margin_ratio))
        max_dist = spec.get("max_distance_mm")

        if not port_net:
            findings.append(("rf:port_esd_protection", f"{port_name}: unable to resolve port net for ESD protection audit", "error"))
            checked[port_name] = {"ok": False, "reason": "no_net"}
            continue

        # Locate declared or auto-discovered shunt ESD clamp between `port_net` and `gnd`.
        cand_refs = [str(spec["esd_ref"])] if spec.get("esd_ref") else [
            ref for ref, own in sorted(by_ref.items())
            if esd_ref_re.match(ref) and any(p["net"] == port_net for p in own) and any(p["net"] == gnd for p in own)
        ]
        matched_ref = None
        matched_pad = None
        for ref in cand_refs:
            own = by_ref.get(ref) or []
            sig_p = next((p for p in own if p["net"] == port_net), None)
            gnd_p = next((p for p in own if p["net"] == gnd), None)
            if sig_p is not None and gnd_p is not None:
                matched_ref, matched_pad = ref, sig_p
                break

        if not matched_ref:
            findings.append((
                "rf:port_esd_protection",
                f"{port_name} ({port_net}): missing shunt low-C (<= {p_max_pf:g} pF) ESD protection diode to {gnd}",
                "error",
            ))
            checked[port_name] = {"ok": False, "net": port_net, "esd_ref": None}
            continue

        meta = parts.get(matched_ref) or {}
        mpn = str(spec.get("mpn") or meta.get("mpn") or meta.get("value") or "")
        ratings = spec.get("ratings") or {}
        rating = ratings.get(mpn) or ratings.get(matched_ref) or {}
        cap_pf = spec.get("capacitance_pf", rating.get("capacitance_pf", meta.get("capacitance_pf")))
        vrwm_v = spec.get("vrwm_v", rating.get("vrwm_v", meta.get("vrwm_v")))
        ok = True

        if cap_pf is None or not (0 < float(cap_pf) <= p_max_pf + 1e-9):
            ok = False
            findings.append((
                "rf:port_esd_protection",
                f"{port_name} ({matched_ref}): ESD capacitance {cap_pf} pF missing or exceeds {p_max_pf:g} pF limit",
                "error",
            ))
        if max_dist is not None and port_pad is not None and matched_pad is not None:
            d = math.dist((port_pad["x"], port_pad["y"]), (matched_pad["x"], matched_pad["y"]))
            if d > float(max_dist) + 1e-6:
                ok = False
                findings.append((
                    "rf:port_esd_protection",
                    f"{port_name} ({matched_ref}): ESD diode sits {d:.2f} mm from port pad (max {float(max_dist):.2f} mm)",
                    "error",
                ))
        if bias_v > 0.0:
            need_v = bias_v * ratio
            if vrwm_v is None or float(vrwm_v) <= bias_v + 1e-9 or float(vrwm_v) < need_v - 1e-9:
                ok = False
                findings.append((
                    "rf:bias_t_vrwm_margin",
                    f"{port_name} ({matched_ref}): Bias-T ESD V_RWM={vrwm_v} V does not exceed V_DC_BIAS_MAX={bias_v:g} V (need > {need_v:g} V)",
                    "error",
                ))
        checked[port_name] = {
            "ok": ok, "net": port_net, "esd_ref": matched_ref,
            "capacitance_pf": cap_pf, "vrwm_v": vrwm_v, "v_dc_bias_max_v": bias_v,
        }
    return {"ports": checked, "violations": len(findings)}, findings


def _esl(parts: dict, ref: str) -> float:
    footprint = str((parts.get(ref) or {}).get("footprint") or "")
    for size, nh in SERIES_L_NH.items():
        if size in footprint:
            return nh
    return SERIES_L_NH["0402"]
