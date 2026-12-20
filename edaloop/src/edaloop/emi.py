"""Analytical EMI pre-compliance audit (NOT a full-wave radiated-emissions chamber test).

Screens a routed KiCad PCB across six physical EMI mechanisms:
1. SMPS switching hot-loop area (`placement.smps_hot_loop_mm2`) and inner-layer switch nodes (`copper_hygiene.find_inner_switch_nodes`).
2. Split-plane / slot-antenna crossings on RF, clock, and differential-pair nets (`hdi.audit_hsi_integrity`).
3. Perimeter ground-stitching via spacing against ``lambda_eff / 20`` at ``max_freq_ghz``.
4. High-speed via-stub quarter-wave resonance (`hdi.audit_vias`).
5. Board-edge radiation setback (``20H`` / outer-dielectric clearance rule of thumb).
6. Isolation-moat boundary crossings for non-bridge nets.

Every numeric result is explicitly tagged ``model: "analytical_emi_prescan"``.
"""
from __future__ import annotations

import math
import re
from typing import Any

from . import copper_hygiene, hdi, placement, thermal
from .pcbfile import Board

_C0_M_S = 299_792_458.0
_SWITCH_RE = re.compile(r"(?i)(?:^|_)(?:SW|LX|PH|PHASE)(?:_|$|[0-9])")
_CLK_RE = re.compile(r"(?i)(?:CLK|CLOCK|SCLK|MCLK|BCLK|SYSREF|REFCLK|OSCO|OSCI)")
_PWR_NET_RE = re.compile(r"(?i)(?:^|_)(?:P?\d+V\d*|VDD|VCC|PWR|BUCK|LDO|VADJ)(?:_|$)")
_REF_NET_RE = re.compile(r"(?i)(?:^|[_-])(?:gnd|vss|shield|chassis|earth|rtn|0v)(?:$|[_-]|[0-9])")

DEFAULTS: dict[str, Any] = {
    "max_freq_ghz": 1.0,
    "er": None,
    "max_hot_loop_mm2": 25.0,
    "perimeter_band_mm": 3.5,
    "min_perimeter_vias": 4,
    "max_stub_mm": 0.30,
    "edge_setback_mm": None,  # default: max(0.5, 3 * h_outer_mm)
    "ground_nets": None,
}


def _estimate_er(board: Board, cfg_er: float | None) -> float:
    if cfg_er is not None and float(cfg_er) > 0:
        return float(cfg_er)
    vals: list[float] = []
    for line in board.path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "epsilon_r" in line:
            m = re.search(r"\(epsilon_r\s+([0-9.]+)\)", line)
            if m:
                vals.append(float(m.group(1)))
    return sum(vals) / len(vals) if vals else 4.0


def _ground_nets(board: Board, cfg: dict[str, Any]) -> set[str]:
    if cfg.get("ground_nets"):
        return {str(n) for n in cfg["ground_nets"]}
    out = {"GND"}
    for n in board.net_names():
        if n and _REF_NET_RE.search(n):
            out.add(n)
    return out


def _outer_dielectric_mm(board: Board) -> float:
    layers = board.copper_layers()
    gaps = board.dielectric_gaps_mm()
    if len(layers) >= 2:
        g = gaps.get((layers[0], layers[1]))
        if g and g > 0:
            return float(g)
    return 0.2


def _perimeter_param(x: float, y: float, bbox: list[float]) -> float:
    """Clockwise arc-length parameter around an axis-aligned rectangle [x0, y0, x1, y1]."""
    x0, y0, x1, y1 = bbox
    w, h = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    dists = [
        (abs(y - y0), 0, x - x0),            # top edge
        (abs(x - x1), 1, y - y0),            # right edge
        (abs(y - y1), 2, x1 - x),            # bottom edge
        (abs(x - x0), 3, y1 - y),            # left edge
    ]
    _, side, offset = min(dists, key=lambda t: t[0])
    if side == 0:
        return max(0.0, min(w, offset))
    if side == 1:
        return w + max(0.0, min(h, offset))
    if side == 2:
        return w + h + max(0.0, min(w, offset))
    return 2.0 * w + h + max(0.0, min(h, offset))


def _seg_rect_intersects(
    a: tuple[float, float], b: tuple[float, float], rect: tuple[float, float, float, float]
) -> bool:
    x0, y0, x1, y1 = rect
    # Liang-Barsky clipping check.
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                return False
        else:
            r = q / p
            if p < 0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def _pt_edge_dist(pt: tuple[float, float], bbox: list[float]) -> float:
    x, y = pt
    x0, y0, x1, y1 = bbox
    return min(x - x0, x1 - x, y - y0, y1 - y)


def audit(
    board: Board,
    cfg: dict[str, Any] | None = None,
    *,
    rf_nets: set[str] | None = None,
    clock_nets: set[str] | None = None,
    diff_pairs: list[dict] | None = None,
    moats: list[dict] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """Run analytical EMI pre-compliance checks on ``board``.

    Returns ``(metrics, findings)`` where each finding is ``(id, message, severity)``.
    """
    c = {**DEFAULTS, **(cfg or {})}
    max_freq_ghz = max(float(c["max_freq_ghz"]), 1e-3)
    er = _estimate_er(board, c.get("er"))
    gnd_nets = _ground_nets(board, c)
    all_nets = set(board.net_names()) | {t.net for t in board.tracks if t.net}

    # Auto-classify high-speed / RF / clock / switch nets.
    # Auto-detected switching nodes must attach to an inductor (L*) pad so RF/LO switch control lines aren't false-flagged as SMPS nodes.
    explicit_sw = [str(n) for n in (c.get("switch_nets") or []) if n]
    inductor_nets = {
        str(p.get("net") or "")
        for p in board.all_pads()
        if p.get("net") and re.match(r"^L\d", str(p.get("name", "")).split(".", 1)[0])
    }
    auto_sw = sorted(n for n in all_nets if n and _SWITCH_RE.search(n) and n in inductor_nets)
    switch_nets = sorted(set(explicit_sw) | set(auto_sw))

    rf_set = {str(n) for n in (rf_nets or set()) if n}
    if clock_nets is not None:
        clk_set = {str(n) for n in clock_nets if n}
    else:
        clk_set = {n for n in all_nets if n and _CLK_RE.search(n) and not _PWR_NET_RE.search(n)}

    pairs = list(diff_pairs) if diff_pairs is not None else hdi._discover_pairs(all_nets)
    dp_nets = {str(p.get("pos", "")) for p in pairs} | {str(p.get("neg", "")) for p in pairs}
    dp_nets.discard("")
    hs_nets = sorted((rf_set | clk_set | dp_nets) - gnd_nets)

    findings: list[tuple[str, str, str]] = []

    # 1. SMPS hot-loop area & inner-layer switch nodes.
    hot_loops: dict[str, float] = {}
    inner_sw_hits: list[dict] = []
    if switch_nets:
        max_loop = float(c["max_hot_loop_mm2"])
        hot_loops = placement.smps_hot_loop_mm2(board, switch_nets)
        for net, area in sorted(hot_loops.items()):
            if area > max_loop:
                sev = "error" if area > 2.0 * max_loop else "warning"
                findings.append((
                    f"emi:smps:{net}:hot_loop",
                    f"SMPS switch node {net} estimated hot-loop area {area:.1f} mm^2 exceeds limit {max_loop:.1f} mm^2",
                    sev,
                ))
        inner_sw_hits = copper_hygiene.find_inner_switch_nodes(board, switch_nets)
        for hit in inner_sw_hits:
            findings.append((
                f"emi:smps:{hit['net']}:inner_layer",
                f"SMPS switch node {hit['net']} carries {hit.get('kind', 'copper')} on {hit.get('layer', 'inner')}; keep switching nodes on outer layer",
                "error",
            ))

    # 2. Split-plane / slot-antenna crossings (reusing hdi.audit_hsi_integrity).
    slot_crossings: list[str] = []
    if hs_nets:
        hsi_cfg = {
            "diff_pairs": pairs,
            "hsi_clocks": sorted(clk_set),
            "ground_nets": sorted(gnd_nets),
            "auto_discover": False,
            "antipad_clearance_mm": float(c.get("antipad_clearance_mm", 0.0)),
        }
        _, hsi_findings = hdi.audit_hsi_integrity(board, hsi_cfg, rf_nets=rf_set)
        seen_slots: set[tuple[str, str]] = set()
        for fid, msg, _sev in hsi_findings:
            if "split_plane" in fid or "ref_gap" in fid or "reference" in fid:
                net_tag = fid.split(":")[1] if ":" in fid else fid
                if (net_tag, msg) not in seen_slots:
                    seen_slots.add((net_tag, msg))
                    slot_crossings.append(net_tag)
                    findings.append((
                        f"emi:slot_crossing:{net_tag}",
                        f"Potential slot-antenna return-path crossing: {msg}",
                        "error",
                    ))

    # 3. Perimeter GND stitching via spacing vs lambda_eff / 20.
    bbox = thermal._edge_bbox(board)
    lambda_eff_mm = (_C0_M_S / (max_freq_ghz * 1e9 * math.sqrt(er))) * 1000.0
    lambda_20_mm = lambda_eff_mm / 20.0
    band_mm = float(c["perimeter_band_mm"])
    min_vias = int(c["min_perimeter_vias"])
    perim_vias = [
        t for t in board.tracks
        if t.kind == "via" and t.net in gnd_nets and _pt_edge_dist(t.start, bbox) <= band_mm
    ]
    max_perim_gap = None
    if len(perim_vias) >= min_vias:
        w = max(bbox[2] - bbox[0], 1e-6)
        h = max(bbox[3] - bbox[1], 1e-6)
        perim_len = 2.0 * (w + h)
        params = sorted(_perimeter_param(v.start[0], v.start[1], bbox) for v in perim_vias)
        gaps = [params[i + 1] - params[i] for i in range(len(params) - 1)]
        gaps.append((params[0] + perim_len) - params[-1])
        max_perim_gap = round(max(gaps), 3)
        if max_perim_gap > lambda_20_mm:
            findings.append((
                "emi:stitching:perimeter_gap",
                f"Max perimeter GND stitching via gap {max_perim_gap:.2f} mm exceeds lambda_eff/20 ({lambda_20_mm:.2f} mm at {max_freq_ghz:g} GHz, er={er:.2f})",
                "warning",
            ))
    elif len(perim_vias) == 0 and hs_nets:
        findings.append((
            "emi:stitching:none",
            f"No perimeter GND stitching vias within {band_mm:.1f} mm of board edge (lambda_eff/20={lambda_20_mm:.2f} mm at {max_freq_ghz:g} GHz)",
            "warning",
        ))

    # 4. High-speed via-stub quarter-wave radiation (reusing hdi.audit_vias).
    stub_limit = float(c["max_stub_mm"])
    via_m: dict[str, Any] = {}
    if hs_nets:
        via_m, via_findings = hdi.audit_vias(board, {
            "max_stub_mm": stub_limit,
            "max_signal_ghz": max_freq_ghz,
            "hsi_nets": hs_nets,
            "ground_nets": sorted(gnd_nets),
        })
        strict_stub = bool(c.get("strict_stub_mm", False))
        for fid, msg, _sev in via_findings:
            if fid == "hdi:via:stub_length":
                m_f = re.search(r"f_res≈([0-9.]+)\s*GHz", msg)
                fres_ghz = float(m_f.group(1)) if m_f else None
                m_s = re.search(r"stub\s+([0-9.]+)\s*mm", msg)
                stub_mm = float(m_s.group(1)) if m_s else None
                if fres_ghz is not None and fres_ghz < 3.0 * max_freq_ghz:
                    out_sev = "error"
                elif fres_ghz is not None and fres_ghz < 5.0 * max_freq_ghz:
                    out_sev = "warning"
                elif strict_stub and stub_mm is not None and stub_mm > stub_limit:
                    out_sev = "warning"
                else:
                    continue
                # Extract net name from "through via on <NET> at ..."
                m = re.search(r"through via on (\S+)", msg)
                net_tag = m.group(1) if m else "via"
                findings.append((f"emi:via_stub:{net_tag}", msg, out_sev))

    # 5. Board-edge radiation setback (20H / 3*h_outer rule of thumb).
    h_outer = _outer_dielectric_mm(board)
    edge_setback = float(c["edge_setback_mm"]) if c.get("edge_setback_mm") is not None else max(0.5, 3.0 * h_outer)
    edge_violations: list[dict[str, Any]] = []
    seen_edge_nets: set[str] = set()
    hs_set = set(hs_nets)
    for t in board.tracks:
        if t.kind not in ("segment", "arc") or t.net not in hs_set:
            continue
        d = min(_pt_edge_dist(t.start, bbox), _pt_edge_dist(t.end, bbox))
        if d < edge_setback and t.net not in seen_edge_nets:
            seen_edge_nets.add(t.net)
            edge_violations.append({"net": t.net, "layer": t.layer, "edge_dist_mm": round(d, 3)})
            findings.append((
                f"emi:edge_setback:{t.net}",
                f"{t.net} ({t.layer}) passes {d:.3f} mm from board edge, inside {edge_setback:.2f} mm EMI setback",
                "warning",
            ))

    # 6. Isolation-moat boundary crossings.
    moat_violations: list[dict[str, Any]] = []
    for moat in moats or ():
        mname = str(moat.get("name") or "moat")
        rect_raw = moat.get("rect")
        if not rect_raw or len(rect_raw) != 4:
            continue
        rect = tuple(float(v) for v in rect_raw)
        allowed = {str(n) for n in (moat.get("allowed_nets") or ())} | {str(n) for n in (moat.get("side_a") or ())}
        seen_moat_nets: set[str] = set()
        for t in board.tracks:
            if t.kind not in ("segment", "arc") or not t.net or t.net in allowed:
                continue
            if _seg_rect_intersects(t.start, t.end, rect) and t.net not in seen_moat_nets:
                seen_moat_nets.add(t.net)
                moat_violations.append({"moat": mname, "net": t.net, "layer": t.layer})
                findings.append((
                    f"emi:moat:{mname}:crossing",
                    f"Net {t.net} ({t.layer}) crosses isolation moat '{mname}' boundary",
                    "error",
                ))

    metrics: dict[str, Any] = {
        "model": "analytical_emi_prescan",
        "max_freq_ghz": max_freq_ghz,
        "er": round(er, 3),
        "lambda_20_mm": round(lambda_20_mm, 3),
        "switch_nets": switch_nets,
        "hot_loops_mm2": {k: round(v, 3) for k, v in hot_loops.items()},
        "inner_switch_nodes": len(inner_sw_hits),
        "slot_crossings": len(slot_crossings),
        "perimeter_gnd_vias": len(perim_vias),
        "max_perimeter_via_gap_mm": max_perim_gap,
        "worst_stub_mm": via_m.get("worst_stub_mm"),
        "lowest_stub_res_ghz": via_m.get("lowest_stub_res_ghz"),
        "edge_setback_mm": round(edge_setback, 3),
        "edge_violations": len(edge_violations),
        "moat_violations": len(moat_violations),
        "high_speed_nets_checked": len(hs_nets),
        "finding_count": len(findings),
    }
    return metrics, findings
