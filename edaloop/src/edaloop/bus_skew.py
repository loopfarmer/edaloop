"""Skew groups for single-ended source-synchronous buses: RGMII, parallel ADC data, SPI, SDIO.

`hdi.audit_diff_pairs` matches differential pairs. A bus like RGMII is single-ended: four data lines and a
control line launched against one clock, and what matters is each line's flight time against that clock,
in picoseconds, not millimetres. A 1000BASE-T PHY on a carrier board was routed with RX_CTL 17 mm longer
than RX_CLK (about 115 ps), found only by measuring by hand.

Each bus in `hdi: buses:` names its clock and its lines, and a budget:

    hdi:
      buses:
        RGMII_RX:
          clock: GBE_RX_CLK
          nets: ["GBE_RXD*", GBE_RX_CTL]   # names or shell patterns
          max_skew_ps: 50                  # each line against the clock
          max_spread_ps: 30                # optional: lines against each other
          package_delay_ps: {GBE_RX_CTL: 4.2}   # optional: in-package flight, added to the board's

Flight time is the routed length on each layer over that layer's speed. The speed comes from the stackup's
epsilon_r: a stripline layer (copper on both sides) runs at c / sqrt(er), an outer microstrip layer at
c / sqrt(0.64 er + 0.36), an ESTIMATE of the effective permittivity for typical width-to-height ratios.
Vias add their barrel at the slower of the two layers' speeds when `include_via_barrel` is set.
"""
from __future__ import annotations

import fnmatch
import math

C_MM_PER_PS = 0.299792458
DEFAULT_ER = 4.0   # ASSUMED when the stackup carries no epsilon_r


def layer_er(board) -> dict[str, float]:
    """Each copper layer's dielectric constant: the mean of the dielectrics either side of it, from the stackup."""
    from .pcbfile import _child, _val
    setup = _child(board.tree, "setup")
    stackup = _child(setup, "stackup") if setup else None
    items = []
    for item in stackup or ():
        if not (isinstance(item, list) and len(item) > 1 and item[0] == "layer"):
            continue
        typ = str(_val(item, "type", "")).lower()
        if typ == "copper":
            items.append(("cu", str(item[1])))
        elif any(k in typ for k in ("core", "prepreg", "dielectric")):
            er = _val(item, "epsilon_r")
            items.append(("d", float(er) if er not in (None, "") else None))
    out: dict[str, float] = {}
    for k, (kind, val) in enumerate(items):
        if kind != "cu":
            continue
        side = [items[j][1] for j in (k - 1, k + 1) if 0 <= j < len(items) and items[j][0] == "d"]
        known = [x for x in side if x is not None]
        out[val] = sum(known) / len(known) if known else DEFAULT_ER
    return out


def layer_speed_mm_per_ps(board) -> dict[str, float]:
    """Propagation speed on each copper layer (mm/ps). Outer layers are microstrip, inner ones stripline."""
    ers = layer_er(board)
    layers = list(ers)
    out = {}
    for lyr, er in ers.items():
        outer = lyr in ("F.Cu", "B.Cu") or (layers and lyr in (layers[0], layers[-1]))
        eff = 0.64 * er + 0.36 if outer else er
        out[lyr] = C_MM_PER_PS / math.sqrt(eff)
    return out


def _expand(patterns, nets: set[str]) -> list[str]:
    out: list[str] = []
    for pat in patterns or ():
        pat = str(pat)
        hits = sorted(n for n in nets if fnmatch.fnmatchcase(n, pat)) if any(ch in pat for ch in "*?[") else [pat]
        out += [h for h in hits if h not in out]
    return out


def net_delays_ps(board, include_via_barrel: bool = False) -> tuple[dict[str, float], dict[str, float]]:
    """Each net's routed flight time (ps) and length (mm) over every track it has."""
    speed = layer_speed_mm_per_ps(board)
    default_v = C_MM_PER_PS / math.sqrt(DEFAULT_ER)
    delay: dict[str, float] = {}
    length: dict[str, float] = {}
    span = {}
    if include_via_barrel:
        from .hdi import _layer_index_map, _span_gap_mm
        idx, gaps = _layer_index_map(board), board.dielectric_gaps_mm()
        span = {"idx": idx, "gaps": gaps, "fn": _span_gap_mm}
    for t in board.tracks:
        if not t.net:
            continue
        if t.kind == "via":
            if span and len(t.layers) >= 2:
                gap = span["fn"](t.layers[0], t.layers[1], span["idx"], span["gaps"])
                if gap:
                    v = min(speed.get(t.layers[0], default_v), speed.get(t.layers[1], default_v))
                    delay[t.net] = delay.get(t.net, 0.0) + gap / v
                    length[t.net] = length.get(t.net, 0.0) + gap
            continue
        d = math.dist(t.start, t.end)
        delay[t.net] = delay.get(t.net, 0.0) + d / speed.get(t.layer, default_v)
        length[t.net] = length.get(t.net, 0.0) + d
    return delay, length


def audit_buses(board, cfg: dict | None = None) -> tuple[dict, list[tuple]]:
    """Each bus line's flight time against its clock, and the lines' spread, against the budgets in `buses`."""
    c = dict(cfg or {})
    buses = c.get("buses") or {}
    if not buses:
        return {"buses": {}}, []
    sev = str(c.get("bus_severity", c.get("diff_pair_severity", "error")))
    delay, length = net_delays_ps(board, bool(c.get("include_via_barrel", False)))
    names = board.net_names() | set(delay)
    out, findings = {}, []
    for bus, spec in sorted(buses.items()):
        spec = dict(spec or {})
        clock = str(spec.get("clock") or "")
        lines = [n for n in _expand(spec.get("nets"), names) if n != clock]
        pkg = {str(k): float(v) for k, v in (spec.get("package_delay_ps") or {}).items()}

        def t_ps(net, pkg=pkg):
            return delay.get(net, 0.0) + pkg.get(net, 0.0)
        if not lines:
            findings.append((f"hdi:bus:{bus}:no_nets", f"bus {bus}: none of {spec.get('nets')} is a net on this board", sev))
            continue
        missing = [n for n in ([clock] if clock else []) + lines if length.get(n, 0.0) <= 0.0]
        for n in missing:
            findings.append((f"hdi:bus:{bus}:{n}:unrouted", f"bus {bus}: {n} has no routed copper, so its skew can't be read", sev))
        rows = {}
        for n in lines:
            rows[n] = {"length_mm": round(length.get(n, 0.0), 3), "delay_ps": round(t_ps(n), 2)}
            if clock and n not in missing and clock not in missing:
                rows[n]["skew_ps"] = round(t_ps(n) - t_ps(clock), 2)
        routed = [n for n in lines if n not in missing]
        lim = spec.get("max_skew_ps")
        if lim is not None and clock and clock not in missing:
            for n in routed:
                sk = rows[n]["skew_ps"]
                if abs(sk) > float(lim) + 1e-9:
                    mm = rows[n]["length_mm"] - round(length.get(clock, 0.0), 3)
                    findings.append((f"hdi:bus:{bus}:{n}:skew",
                                     f"bus {bus}: {n} arrives {sk:+.1f} ps against {clock} ({mm:+.2f} mm), over the "
                                     f"{float(lim):g} ps budget. Tune {n if sk < 0 else clock} longer", sev))
        spread = round(max(t_ps(n) for n in routed) - min(t_ps(n) for n in routed), 2) if len(routed) >= 2 else 0.0
        slim = spec.get("max_spread_ps")
        if slim is not None and spread > float(slim) + 1e-9:
            slow = max(routed, key=t_ps)
            fast = min(routed, key=t_ps)
            findings.append((f"hdi:bus:{bus}:spread",
                             f"bus {bus}: lines spread {spread:.1f} ps ({fast} to {slow}), over the {float(slim):g} ps budget", sev))
        out[bus] = {"clock": clock, "clock_delay_ps": round(t_ps(clock), 2) if clock else None,
                    "lines": rows, "spread_ps": spread,
                    "max_abs_skew_ps": max((abs(r.get("skew_ps", 0.0)) for r in rows.values()), default=0.0)}
    return {"buses": out}, findings
