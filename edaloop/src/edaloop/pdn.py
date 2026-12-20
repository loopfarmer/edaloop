"""Frequency-domain Power Delivery Network (PDN) impedance and decoupling loop-inductance solver.

Extends DC IPC-2221/IR-drop checking with AC Z_PDN(f) vs Z_target analysis from 10 kHz to 500 MHz:
- Computes per-capacitor loop inductance L_loop = L_pkg + L_vias(h, d) + L_trace from actual board geometry.
- Combines VRM RL stage, parallel MLCC/bulk RLC branches, and plane-pair spreading cavity impedance.
- Flags target-impedance exceedances, anti-resonance peaks, and high-inductance mounting loops.
"""
from __future__ import annotations

import html
import math
import re
from pathlib import Path

import numpy as np

from .pcbfile import Board, _child, _val
from .rf_rules import capacitance_f

# Typical package self-inductance (ESL, nH) and ESR (ohm) defaults by EIA SMD footprint code.
PKG_PARASITICS = {
    "0201": (0.30, 0.035),
    "0402": (0.42, 0.025),
    "0603": (0.58, 0.020),
    "0805": (0.78, 0.015),
    "1206": (1.05, 0.012),
    "1210": (1.15, 0.010),
    "D": (1.80, 0.050),
}


# Empirical Class-II MLCC DC-bias derating parameters for C_eff = C0 / (1 + alpha * (V / V_rated)^beta).
# Clearly tagged as empirical estimates (use vendor SimSurfing/SPICE curves for sign-off).
_DC_BIAS_PARAMS: dict[tuple[str, str], tuple[float, float]] = {
    ("X7R", "0201"): (2.4, 2.0),
    ("X7R", "0402"): (1.6, 2.0),
    ("X7R", "0603"): (1.0, 2.0),
    ("X7R", "0805"): (0.65, 2.0),
    ("X7R", "1206"): (0.40, 2.0),
    ("X5R", "0201"): (3.2, 1.8),
    ("X5R", "0402"): (2.2, 1.8),
    ("X5R", "0603"): (1.4, 1.8),
    ("X5R", "0805"): (0.90, 1.8),
    ("X5R", "1206"): (0.55, 1.8),
    ("X6S", "0402"): (2.0, 1.9),
    ("X6S", "0603"): (1.3, 1.9),
}


def mlcc_dc_bias_factor(dielectric: str, package: str, v_dc: float, v_rated: float | None) -> float:
    """Empirical MLCC capacitance retention factor under DC bias (1.0 for C0G/NP0)."""
    diel = str(dielectric or "").upper()
    if diel in ("C0G", "NP0"):
        return 1.0
    if not v_rated or v_rated <= 0 or v_dc <= 0:
        return 1.0
    ratio = min(max(float(v_dc) / float(v_rated), 0.0), 1.5)
    pkg = "0603"
    for code in ("0201", "0402", "0603", "0805", "1206", "1210"):
        if code in str(package or ""):
            pkg = "1206" if code == "1210" else code
            break
    alpha, beta = _DC_BIAS_PARAMS.get((diel, pkg), _DC_BIAS_PARAMS.get(("X7R", pkg), (1.0, 2.0)))
    return round(1.0 / (1.0 + alpha * (ratio ** beta)), 4)


def _measure_plane_geometry(board: Board, net: str) -> tuple[float | None, float | None, str | None]:
    """Measure overlapping (rail zone ∩ GND zone) area in mm² and nearest dielectric gap h_plane_mm."""
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union
    except ImportError:
        return None, None, None
    zones = board.zones()
    rail_polys: dict[str, list] = {}
    gnd_polys: dict[str, list] = {}
    for z in zones:
        if z.get("is_keepout") or len(z.get("outline") or ()) < 3:
            continue
        poly = Polygon(z["outline"]).buffer(0)
        if poly.is_empty or poly.area <= 0:
            continue
        if z["net"] == net:
            for lyr in z["layers"]:
                rail_polys.setdefault(lyr, []).append(poly)
        elif str(z["net"]).upper() == "GND":
            for lyr in z["layers"]:
                gnd_polys.setdefault(lyr, []).append(poly)
    if not rail_polys or not gnd_polys:
        return None, None, None
    best_dist = math.inf
    best_area = 0.0
    best_layer = None
    for r_lyr, r_list in rail_polys.items():
        r_u = unary_union(r_list)
        for g_lyr, g_list in gnd_polys.items():
            if g_lyr == r_lyr:
                continue
            dist = board.layer_distance_mm(r_lyr, g_lyr)
            if dist is None or dist <= 0:
                continue
            ov_area = float(r_u.intersection(unary_union(g_list)).area)
            if ov_area > 1.0 and (dist < best_dist - 1e-6 or (abs(dist - best_dist) <= 1e-6 and ov_area > best_area)):
                best_dist = dist
                best_area = ov_area
                best_layer = r_lyr
    if best_layer is None:
        return None, None, None
    return round(best_area, 2), round(best_dist, 4), best_layer


def _pkg_esl_esr(footprint: str, c_f: float) -> tuple[float, float]:
    fp = str(footprint or "")
    for code, (esl, esr) in PKG_PARASITICS.items():
        if code in fp:
            if c_f >= 9.9e-6:
                return esl * 1.1, max(esr, 0.008)
            return esl, esr
    return (0.55, 0.025) if c_f < 4.7e-6 else (1.1, 0.015)


def _extract_part_info(board: Board, parts_meta: dict | None = None) -> dict[str, dict]:
    info: dict[str, dict] = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fpid = str(fp[1]) if len(fp) > 1 else ""
        ref = val = ""
        for ch in fp:
            if isinstance(ch, list) and ch and ch[0] == "property" and len(ch) >= 3:
                if ch[1] == "Reference":
                    ref = str(ch[2])
                elif ch[1] == "Value":
                    val = str(ch[2])
            elif isinstance(ch, list) and ch and ch[0] == "fp_text" and len(ch) >= 3:
                if ch[1] == "reference" and not ref:
                    ref = str(ch[2])
                elif ch[1] == "value" and not val:
                    val = str(ch[2])
        if ref:
            meta = dict((parts_meta or {}).get(ref) or {})
            info[ref] = {
                "value": str(meta.get("value") or val),
                "footprint": str(meta.get("footprint") or fpid),
                **meta,
            }
    return info


def decoupling_loop_inductance_nh(
    cap_pads: list[dict],
    gnd_vias: list[tuple[float, float]],
    pwr_vias: list[tuple[float, float]],
    h_plane_mm: float = 0.2,
    trace_w_mm: float = 0.25,
    pkg_esl_nh: float = 0.45,
) -> float:
    """Estimate mounting + via + trace loop inductance (nH) for one decoupling capacitor."""
    if not cap_pads:
        return round(pkg_esl_nh + 1.5, 3)
    h_mm = max(float(h_plane_mm), 0.05)
    # Closest via distance from each pad determines breakout trace inductance (~0.35-0.55 nH/mm).
    pad_traces_mm = []
    for p in cap_pads:
        pts = gnd_vias if str(p.get("net", "")).upper().startswith("GND") else pwr_vias
        if pts:
            d = min(math.hypot(p["x"] - vx, p["y"] - vy) for vx, vy in pts)
        else:
            d = 3.0
        # Subtract half pad span so via-in-pad or touching via reads ~0 breakout trace.
        reach = min(p.get("hw", 0.25), p.get("hh", 0.25))
        pad_traces_mm.append(max(0.0, d - reach))
    l_trace = 0.42 * (sum(pad_traces_mm) / max(len(pad_traces_mm), 1)) * (0.25 / max(trace_w_mm, 0.1)) ** 0.25
    # Two-via mutual loop inductance: (mu0 * h / pi) * ln(s / r), scaled to nH.
    sep = math.hypot(cap_pads[0]["x"] - cap_pads[-1]["x"], cap_pads[0]["y"] - cap_pads[-1]["y"]) if len(cap_pads) >= 2 else 0.8
    sep = max(sep, 0.35)
    l_vias = max(0.08, 0.4 * h_mm * math.log(max(sep / 0.125, 1.5)))
    return round(float(pkg_esl_nh) + l_vias + l_trace, 3)


def plane_cavity_impedance(
    freq_hz: np.ndarray,
    area_mm2: float,
    h_mm: float,
    er: float = 4.3,
    cu_um: float = 35.0,
    tan_d: float = 0.02,
) -> np.ndarray:
    """First-order lumped/spreading impedance of a power/ground plane pair (complex array in ohms)."""
    eps0 = 8.8541878128e-12
    mu0 = 4.0e-7 * math.pi
    area_m2 = max(float(area_mm2), 4.0) * 1e-6
    h_m = max(float(h_mm), 0.05) * 1e-3
    c_plane = eps0 * max(er, 1.0) * area_m2 / h_m
    l_spread = mu0 * h_m / (2.0 * math.pi)
    r_plane = 1.72e-8 / (max(cu_um, 5.0) * 1e-6) * 0.25
    w = 2.0 * math.pi * freq_hz
    g_diel = w * c_plane * tan_d
    y_plane = g_diel + 1j * w * c_plane
    z_spread = r_plane + 1j * w * l_spread
    return z_spread + 1.0 / np.where(np.abs(y_plane) > 1e-12, y_plane, 1e-12 + 0j)


def _voltage_hint(net: str, rail_cfg: dict) -> float:
    if rail_cfg.get("voltage_v") is not None:
        return float(rail_cfg["voltage_v"])
    m = re.search(r"(\d+)[PV](\d+)", net, re.I)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    m2 = re.match(r"^[+-]?(\d+(?:\.\d+)?)V", net, re.I)
    if m2:
        return float(m2.group(1))
    return 3.3


def solve_pdn_rail(
    net: str,
    board: Board,
    rail_cfg: dict,
    parts_meta: dict | None = None,
    f_min_hz: float = 1e4,
    f_max_hz: float = 5e8,
    n_points: int = 180,
) -> dict:
    """Solve Z_PDN(f) vs Z_target across frequency for one rail using board decoupling geometry."""
    freqs = np.logspace(math.log10(max(f_min_hz, 1.0)), math.log10(max(f_max_hz, f_min_hz * 10.0)), max(20, int(n_points)))
    w = 2.0 * math.pi * freqs
    all_pads = board.all_pads()
    by_ref: dict[str, list[dict]] = {}
    for p in all_pads:
        ref = p["name"].split(".", 1)[0]
        by_ref.setdefault(ref, []).append(p)
    part_info = _extract_part_info(board, parts_meta)

    gnd_vias = [t.start for t in board.tracks if t.kind == "via" and t.net.upper() == "GND"]
    pwr_vias = [t.start for t in board.tracks if t.kind == "via" and t.net == net]

    voltage_v = _voltage_hint(net, rail_cfg)
    measured_area, measured_h, measured_layer = _measure_plane_geometry(board, net)
    gaps = board.dielectric_gaps_mm()
    layers = board.copper_layers() or ["F.Cu", "B.Cu"]
    if measured_h is not None:
        h_plane_mm = measured_h
    else:
        h_plane_mm = gaps.get((layers[0], layers[1]), 0.2) if len(layers) >= 2 else 1.5
    thick = board.copper_thickness_um()
    er = 4.3
    setup = _child(board.tree, "setup")
    stackup = _child(setup, "stackup") if setup else None
    if stackup:
        ers = [float(_val(x, "epsilon_r")) for x in stackup if isinstance(x, list) and x and x[0] == "layer" and _val(x, "epsilon_r")]
        if ers:
            er = ers[0]

    # Discover decoupling capacitors bridging `net` and a GND net.
    explicit_caps = {str(c.get("ref")): dict(c) for c in (rail_cfg.get("caps") or []) if isinstance(c, dict) and c.get("ref")}
    cap_branches: list[dict] = []
    derating_violations: list[dict] = []
    for ref, rpads in sorted(by_ref.items()):
        nets_on = {p["net"] for p in rpads}
        if net not in nets_on or not any(n.upper() == "GND" for n in nets_on):
            continue
        if not (ref.startswith("C") or ref in explicit_caps):
            continue
        meta = part_info.get(ref, {})
        over = explicit_caps.get(ref, {})
        val_str = str(over.get("value") or meta.get("value") or "")
        c_f = float(over["c_f"]) if over.get("c_f") is not None else capacitance_f(val_str)
        if not c_f or c_f <= 0:
            continue
        fp_name = meta.get("footprint", "")
        pkg_esl, esr = _pkg_esl_esr(fp_name, c_f)
        if over.get("esl_nh") is not None:
            pkg_esl = float(over["esl_nh"])
        if over.get("esr_ohm") is not None:
            esr = float(over["esr_ohm"])
        diel_raw = str(over.get("dielectric") or meta.get("dielectric") or "").upper()
        derating_assumed = not bool(diel_raw)
        diel = diel_raw or ("C0G" if c_f < 1e-8 else "X7R")
        v_rated_raw = over.get("voltage_v") or meta.get("voltage_v") or meta.get("v_rated")
        v_rated = float(v_rated_raw) if v_rated_raw is not None else None
        if v_rated is not None and voltage_v > 0.80 * v_rated + 1e-9:
            derating_violations.append({"ref": ref, "v_dc": voltage_v, "v_rated": v_rated})
        dc_factor = mlcc_dc_bias_factor(diel, fp_name, voltage_v, v_rated)
        c_eff = c_f * dc_factor
        loop_esl_nh = float(over["loop_esl_nh"]) if over.get("loop_esl_nh") is not None else decoupling_loop_inductance_nh(
            rpads, gnd_vias, pwr_vias, h_plane_mm=h_plane_mm, pkg_esl_nh=pkg_esl,
        )
        srf_hz = 1.0 / (2.0 * math.pi * math.sqrt(max(c_eff, 1e-15) * loop_esl_nh * 1e-9))
        cap_branches.append({
            "ref": ref,
            "value": val_str or f"{c_f * 1e6:.3g}uF",
            "dielectric": diel,
            "c_f": c_eff,
            "c_nom_f": c_f,
            "c_eff_f": c_eff,
            "dc_bias_factor": dc_factor,
            "derating_assumed": derating_assumed,
            "esr_ohm": round(esr, 4),
            "loop_esl_nh": loop_esl_nh,
            "srf_mhz": round(srf_hz / 1e6, 2),
        })

    # VRM model + total PDN admittance across frequency.
    vrm_r = float(rail_cfg.get("vrm_r_ohm", 0.015))
    vrm_l_nh = float(rail_cfg.get("vrm_l_nh", 40.0))
    y_total = 1.0 / (vrm_r + 1j * w * (vrm_l_nh * 1e-9))
    for cap in cap_branches:
        l_h = cap["loop_esl_nh"] * 1e-9
        z_cap = cap["esr_ohm"] + 1j * w * l_h + 1.0 / (1j * w * cap["c_f"])
        y_total = y_total + 1.0 / z_cap

    # Power-ground cavity capacitance & spreading impedance (real overlapping zone area when available).
    plane_area_assumed = measured_area is None and rail_cfg.get("plane_area_mm2") is None
    zone_area_mm2 = float(rail_cfg.get("plane_area_mm2") if rail_cfg.get("plane_area_mm2") is not None else (measured_area if measured_area is not None else 120.0))
    z_cavity = plane_cavity_impedance(freqs, zone_area_mm2, h_plane_mm, er=er, cu_um=min(thick.values(), default=35.0))
    y_total = y_total + 1.0 / z_cavity
    z_mag = np.abs(1.0 / y_total)

    loads = rail_cfg.get("loads") or {}
    total_a = sum(float(v) for v in loads.values())
    ripple_pct = float(rail_cfg.get("ripple_pct", 5.0))
    step_a = float(rail_cfg.get("transient_a") or max(0.5 * total_a, 0.25))
    z_target = float(rail_cfg.get("z_target_ohm") or (voltage_v * (ripple_pct / 100.0)) / max(step_a, 1e-6))

    peak_idx = int(np.argmax(z_mag))
    z_max = float(z_mag[peak_idx])
    z_max_freq = float(freqs[peak_idx])

    # Local anti-resonance peaks (z[i] > z[i-1] and z[i] > z[i+1])
    anti = []
    for i in range(1, len(z_mag) - 1):
        if z_mag[i] > z_mag[i - 1] and z_mag[i] > z_mag[i + 1] and z_mag[i] > z_target * 0.8:
            anti.append({"freq_mhz": round(float(freqs[i]) / 1e6, 3), "z_ohm": round(float(z_mag[i]), 4)})

    return {
        "net": net,
        "voltage_v": round(voltage_v, 3),
        "total_a": round(total_a, 3),
        "transient_a": round(step_a, 3),
        "z_target_ohm": round(z_target, 4),
        "z_max_ohm": round(z_max, 4),
        "z_max_freq_mhz": round(z_max_freq / 1e6, 3),
        "cap_count": len(cap_branches),
        "worst_loop_esl_nh": round(max((c["loop_esl_nh"] for c in cap_branches), default=0.0), 3),
        "plane_area_mm2": zone_area_mm2,
        "plane_area_assumed": plane_area_assumed,
        "plane_layer": measured_layer,
        "h_plane_mm": h_plane_mm,
        "voltage_derating_violations": derating_violations,
        "caps": cap_branches,
        "anti_resonances": anti,
        "freqs_hz": [float(f) for f in freqs[::4]],
        "z_ohm": [round(float(z), 5) for z in z_mag[::4]],
    }


def pdn_svg(curves: dict[str, dict], out: Path, title: str) -> Path:
    """Plot log-log PDN |Z(f)| vs Z_target across 10 kHz..500 MHz."""
    palette = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf"]
    w, h, left, top = 640, 260, 65, 50
    all_z = [z for row in curves.values() for z in row["z_ohm"]] + [row["z_target_ohm"] for row in curves.values()]
    z_lo = math.log10(max(min(all_z, default=1e-3), 1e-4)) - 0.2
    z_hi = math.log10(max(all_z, default=1.0)) + 0.2
    f_lo, f_hi = 4.0, math.log10(5e8)
    body = [
        f'<rect width="{w + left + 180}" height="{top + h + 60}" fill="#fff"/>',
        f'<text x="{left}" y="26" font-size="14" font-weight="600">{html.escape(title)}</text>',
        f'<rect x="{left}" y="{top}" width="{w}" height="{h}" fill="none" stroke="#222"/>',
    ]

    def px(f):
        return left + (math.log10(max(f, 1.0)) - f_lo) / max(f_hi - f_lo, 1e-6) * w

    def py(z):
        return top + (z_hi - math.log10(max(z, 1e-5))) / max(z_hi - z_lo, 1e-6) * h

    for i, (net, row) in enumerate(curves.items()):
        col = palette[i % len(palette)]
        pts = " ".join(f"{px(f):.1f},{py(z):.1f}" for f, z in zip(row["freqs_hz"], row["z_ohm"]))
        body.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="1.8"/>')
        ty = py(row["z_target_ohm"])
        body.append(f'<line x1="{left}" x2="{left + w}" y1="{ty:.1f}" y2="{ty:.1f}" stroke="{col}" stroke-dasharray="5,4" stroke-width="1.2"/>')
        body.append(f'<text x="{left + w + 14}" y="{top + 16 + 18 * i}" font-size="11" fill="{col}">{html.escape(net)} (Zmax={row["z_max_ohm"]:.3f}R)</text>')
    body.append(f'<text x="{left}" y="{top + h + 32}" font-size="11" fill="#444">Frequency (10 kHz to 500 MHz) vs |Z_PDN(f)| (dashed = Z_target)</text>')
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="{w + left + 180}" height="{top + h + 60}" font-family="sans-serif">{"".join(body)}</svg>\n')
    return out


def audit_pdn(
    board: Board,
    power_cfg: dict,
    pdn_cfg: dict | None = None,
    parts_meta: dict | None = None,
    work: Path | None = None,
) -> tuple[dict, list[tuple[str, str, str]], list[Path]]:
    """Audit all declared power rails against Z_target(f), anti-resonance peaks, and decoupling loop ESL."""
    pc = dict(pdn_cfg or {})
    rails = list(power_cfg.get("rails") or [])
    max_esl_nh = float(pc.get("max_loop_esl_nh", 2.5))
    f_min = float(pc.get("f_min_hz", 1e4))
    f_max = float(pc.get("f_max_hz", 5e8))
    per_rail_cfg = {str(r["net"]): dict(r) for r in (pc.get("rails") or []) if isinstance(r, dict) and r.get("net")}

    rows: dict[str, dict] = {}
    curves: dict[str, dict] = {}
    findings: list[tuple[str, str, str]] = []
    if not rails:
        findings.append(("pdn:no_rails", "No power rails declared under power.rails for PDN impedance analysis", "warning"))
        return {"rails": {}, "worst_z_max_ohm": None}, findings, []

    for r in rails:
        net = str(r["net"])
        merged = {**r, **per_rail_cfg.get(net, {})}
        res = solve_pdn_rail(net, board, merged, parts_meta=parts_meta, f_min_hz=f_min, f_max_hz=f_max)
        curves[net] = res
        rows[net] = {k: v for k, v in res.items() if k not in ("freqs_hz", "z_ohm")}
        if res["z_max_ohm"] > res["z_target_ohm"] + 1e-9:
            findings.append((
                f"pdn:{net}:target_exceeded",
                f"{net}: |Z_PDN| peaks at {res['z_max_ohm']:.4f} ohm ({res['z_max_freq_mhz']:.2f} MHz), exceeding Z_target={res['z_target_ohm']:.4f} ohm",
                "error",
            ))
        for ar in res["anti_resonances"][:2]:
            if ar["z_ohm"] > res["z_target_ohm"] + 1e-9:
                findings.append((
                    f"pdn:{net}:anti_resonance",
                    f"{net}: capacitor-stage anti-resonance peak {ar['z_ohm']:.4f} ohm at {ar['freq_mhz']:.2f} MHz > Z_target={res['z_target_ohm']:.4f} ohm",
                    "warning",
                ))
                break
        if res["cap_count"] > 0 and res["worst_loop_esl_nh"] > max_esl_nh:
            findings.append((
                f"pdn:{net}:high_loop_esl",
                f"{net}: worst decoupling capacitor loop inductance {res['worst_loop_esl_nh']:.2f} nH > {max_esl_nh:.2f} nH; bring return via closer to pads",
                "warning",
            ))
        for dv in res.get("voltage_derating_violations") or ():
            findings.append((
                f"pdn:{net}:cap_voltage_derating",
                f"{net}: {dv['ref']} sees {dv['v_dc']:.2f} V > 80% of rated {dv['v_rated']:.2f} V (derating limit)",
                "warning",
            ))

    artifacts: list[Path] = []
    if work is not None and curves:
        svg_path = pdn_svg(curves, Path(work) / "pdn_impedance.svg", "PDN Impedance |Z(f)|")
        artifacts.append(svg_path)

    worst_z = max((v["z_max_ohm"] for v in rows.values()), default=None)
    return {"rails": rows, "worst_z_max_ohm": worst_z}, findings, artifacts
