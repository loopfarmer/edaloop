"""Pin-contract rules that need the parts around a pin, not just the pin's net.

`pin_contracts.audit_pin_contracts` checks a part's own pins: NC pins open, EN not on MODE, an RF port not
grounded. The review of a carrier and an FMC board found faults one step out, in the passives a datasheet
asks for, which ERC, DRC and parity all pass:

- an LDO (TPS7A53) whose datasheet requires 47 uF on OUT for stability, built with 22 uF;
- an eFuse (TPS25947) whose EN/UVLO pin, 6.5 V abs max, was tied to the 12 V input;
- a PHY's exposed pad checked as pad 57 when the footprint numbers it 49;
- supply pins with no local 1 uF + 0.1 uF pair, bias and strap resistors off the datasheet value.

Each rule is a key in a contract (built-in, from `edaloop.yaml`, or from Datasheets.md):

    ep_pad: "49"                       # the exposed pad's number, and it must be on ground
    roles: {supply: [...], float_ok: [...]}
    decoupling: {per_pin_uf: [1.0, 0.1], max_mm: 5.0}   # each supply pin, its own caps, within max_mm
    min_cap_uf: {pins: ["10", "11"], uf: 47.0}           # total ceramic on that net to ground
    pin_resistors: {"12": {to: GND, ohm: 11000, tol: 0.01}, "17": {to: SUPPLY, ohm: 2200, tol: 0.05, severity: warning}}
    straps: {"38": {allowed_modes: [3, 4], windows: {1: [0, 0.098], ...}, internal_pulldown_ohm: [6750, 11250]}}
    dividers: [{pin: "1", threshold_v: [1.183, 1.20, 1.223], abs_max_v: 6.5, name: "EN/UVLO rising"}]

`dividers` are checked by `check_dividers` (enable, UVLO and supervisor SENSE thresholds).
"""
from __future__ import annotations

import math
import re

GND_RE = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|GROUND)(?:_.*)?$", re.I)
_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "R": 1.0, "r": 1.0}


def parse_si(text: str | None, unit: str = "") -> float | None:
    """A component value as a number: 11k0, 1K50, 5k76, 2.49k, 1M, 0R, 100nF, 47uF, 4u7, 10µF, 27pF.

    `unit` (F or Ω) is only used to strip a trailing unit. Returns None for anything it can't read, so an
    unreadable value is reported rather than read as zero.
    """
    if not text:
        return None
    t = str(text).strip().replace(" ", "")
    t = re.sub(r"(?i)(ohms?|Ω|F|H)$", "", t) if unit else re.sub(r"(?i)(ohms?|Ω)$", "", t)
    t = t.split("/")[0].split("_")[0]
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([pnuµμmkKMGRr]?)(\d*)", t)
    if not m:
        return None
    whole, prefix, frac = m.groups()
    if frac and "." in whole:
        return None
    num = float(f"{whole}.{frac}") if frac else float(whole)
    return num * _SI.get(prefix, 1.0) if prefix else num


def passives(comps: dict) -> list[dict]:
    """Two-pad resistors and capacitors with their nets and value (ohms or farads)."""
    out = []
    for ref, info in comps.items():
        kind = "R" if re.match(r"^R\d", ref) else "C" if re.match(r"^C\d", ref) else None
        pins = {k: v for k, v in (info.get("pins") or {}).items() if k}
        if not kind or len(pins) != 2:
            continue
        (pa, na), (pb, nb) = sorted(pins.items())
        val = parse_si(info.get("value"), "F" if kind == "C" else "Ω")
        if val is None:
            val = parse_si(info.get("mpn"), "F" if kind == "C" else "Ω")
        out.append({"ref": ref, "kind": kind, "pads": {pa: na, pb: nb}, "nets": (na, nb), "value": val})
    return out


def _other(p: dict, net: str) -> str | None:
    a, b = p["nets"]
    if a == net:
        return b
    if b == net:
        return a
    return None


def _fmt(v: float, unit: str) -> str:
    if v is None:
        return "?"
    for scale, pre in ((1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n"), (1e-12, "p")):
        if abs(v) >= scale * 0.999:
            return f"{v / scale:.3g} {pre}{unit}"
    return f"{v:.3g} {unit}"


def _pad_xy(pads_by_name: dict, name: str):
    p = pads_by_name.get(name)
    return (p["x"], p["y"]) if p else None


def exposed_pad(ref: str, pads_by_name: dict) -> str | None:
    """The footprint's exposed pad: its largest pad, if that is at least four times the median pad and near its centre."""
    mine = [(n.split(".", 1)[1], p) for n, p in pads_by_name.items() if n.split(".", 1)[0] == ref and n.split(".", 1)[1]]
    if len(mine) < 3:
        return None
    areas = sorted(4 * p["hw"] * p["hh"] for _n, p in mine)
    median = areas[len(areas) // 2]
    num, big = max(mine, key=lambda t: t[1]["hw"] * t[1]["hh"])
    if 4 * big["hw"] * big["hh"] < 4 * median or math.dist((big["x"], big["y"]), (big["fx"], big["fy"])) > 0.6:
        return None
    return num


def check_component(ref: str, cname: str, spec: dict, comps: dict, pads_by_name: dict, caps_rs: list[dict]) -> list[tuple]:
    """Apply the contract's neighbourhood rules to one part. Returns (id, message, severity) findings."""
    pins = comps[ref]["pins"]
    roles = spec.get("roles") or {}
    findings: list[tuple] = []
    float_ok = {str(x) for x in roles.get("float_ok") or ()}

    # Exposed pad: the contract's number must be the footprint's, and it must be grounded.
    ep = spec.get("ep_pad")
    if ep is not None and pads_by_name:
        found = exposed_pad(ref, pads_by_name)
        if found is not None and str(found) != str(ep):
            findings.append((f"pin_contracts:ep_mismatch:{ref}",
                             f"{ref} ({cname}): the datasheet's exposed pad is {ep}, but the footprint's exposed pad is "
                             f"numbered {found}. A check or a net written against one misses the other", "error"))
        ep_net = pins.get(str(found if found is not None else ep), "")
        if str(found if found is not None else ep) in pins and not GND_RE.search(ep_net or ""):
            findings.append((f"pin_contracts:ep_not_ground:{ref}",
                             f"{ref} ({cname}): exposed pad is on '{ep_net or 'nothing'}', not ground", "error"))

    # Supply pins: connected, and each with its own local decoupling.
    dec = spec.get("decoupling") or {}
    per_pin = [float(x) * 1e-6 for x in dec.get("per_pin_uf") or ()]
    max_mm = float(dec.get("max_mm", 5.0))
    used: set[str] = set()
    for p in roles.get("supply") or ():
        p = str(p)
        net = pins.get(p, "")
        if p not in pins:
            continue
        if not net or net.startswith("unconnected"):
            if p not in float_ok:
                findings.append((f"pin_contracts:unpowered_pin:{ref}.{p}", f"{ref}.{p} ({cname}) supply pin is unconnected", "error"))
            continue
        if not per_pin:
            continue
        here = _pad_xy(pads_by_name, f"{ref}.{p}")
        for need in per_pin:
            best = None
            for c in caps_rs:
                if c["kind"] != "C" or c["ref"] in used or c["value"] is None:
                    continue
                other = _other(c, net)
                if other is None or not GND_RE.search(other or ""):
                    continue
                if abs(c["value"] - need) > 0.25 * need:
                    continue
                pad = next((pn for pn, pnet in c["pads"].items() if pnet == net), None)
                xy = _pad_xy(pads_by_name, f"{c['ref']}.{pad}")
                d = math.dist(here, xy) if (here and xy) else 0.0
                if d <= max_mm and (best is None or d < best[0]):
                    best = (d, c["ref"])
            if best:
                used.add(best[1])
            else:
                findings.append((f"pin_contracts:decoupling:{ref}.{p}:{_fmt(need, 'F').replace(' ', '')}",
                                 f"{ref}.{p} ({cname}) on {net} has no {_fmt(need, 'F')} capacitor to ground of its own within "
                                 f"{max_mm:g} mm; the datasheet asks for one per pin", str(dec.get("severity", "error"))))

    # Floating-only pins (e.g. a PHY's internal 1.8 V regulator pins): if connected, they must be decoupled as a supply.
    for p in roles.get("must_float") or ():
        net = pins.get(str(p), "")
        if net and not net.startswith("unconnected"):
            findings.append((f"pin_contracts:must_float:{ref}.{p}",
                             f"{ref}.{p} ({cname}) is wired to '{net}', but the datasheet says no connection may be made to it "
                             "unless an external supply is used", "error"))

    # Minimum total output capacitance (LDO stability).
    mc = spec.get("min_cap_uf")
    if mc:
        need = float(mc["uf"]) * 1e-6
        for net in sorted({pins.get(str(p), "") for p in mc.get("pins") or ()} - {""}):
            total = sum(c["value"] or 0.0 for c in caps_rs
                        if c["kind"] == "C" and GND_RE.search(_other(c, net) or "") and _other(c, net) is not None)
            if total < need * 0.999:
                findings.append((f"pin_contracts:min_cap:{ref}:{net}",
                                 f"{ref} ({cname}) needs at least {_fmt(need, 'F')} on {net} ({mc.get('why', 'datasheet minimum')}); "
                                 f"the capacitors to ground there total {_fmt(total, 'F')}", "error"))

    # Resistors a pin needs: bias, pull-up, pull-down.
    for p, rule in (spec.get("pin_resistors") or {}).items():
        net = pins.get(str(p), "")
        if not net:
            continue
        to = str(rule.get("to", "GND"))
        sev = str(rule.get("severity", "error"))

        def _matches(other: str, to=to, net=net) -> bool:
            if to == "GND":
                return bool(GND_RE.search(other or ""))
            if to == "SUPPLY":
                return bool(other) and not GND_RE.search(other) and other != net
            return other == to
        cands = [r for r in caps_rs if r["kind"] == "R" and _other(r, net) is not None and _matches(_other(r, net))]
        what = rule.get("what", "resistor")
        if not cands:
            findings.append((f"pin_contracts:pin_resistor:{ref}.{p}",
                             f"{ref}.{p} ({cname}) on {net} needs a {what} to {to.lower() if to in ('GND', 'SUPPLY') else to}, "
                             "and there is none", sev))
            continue
        lo = float(rule["ohm"]) * (1 - float(rule.get("tol", 0.01))) if "ohm" in rule else float(rule.get("min_ohm", 0))
        hi = float(rule["ohm"]) * (1 + float(rule.get("tol", 0.01))) if "ohm" in rule else float(rule.get("max_ohm", 1e12))
        if not any(r["value"] is not None and lo - 1e-9 <= r["value"] <= hi + 1e-9 for r in cands):
            vals = ", ".join(f"{r['ref']} {_fmt(r['value'], 'Ω')}" for r in cands)
            findings.append((f"pin_contracts:pin_resistor:{ref}.{p}",
                             f"{ref}.{p} ({cname}) {what} on {net} is {vals}; the datasheet calls for "
                             f"{_fmt(lo, 'Ω')} to {_fmt(hi, 'Ω')}", sev))

    # Multi-level straps: the divider's ratio against the pin's internal pull-down picks a mode.
    for p, rule in (spec.get("straps") or {}).items():
        net = pins.get(str(p), "")
        if not net:
            continue
        ups = [r for r in caps_rs if r["kind"] == "R" and _other(r, net) and not GND_RE.search(_other(r, net)) and r["value"]]
        downs = [r for r in caps_rs if r["kind"] == "R" and GND_RE.search(_other(r, net) or "") and r["value"]]
        r_int = [float(x) for x in rule.get("internal_pulldown_ohm") or (1e18, 1e18)]
        windows = {int(k): (float(v[0]), float(v[1])) for k, v in (rule.get("windows") or {}).items()}
        allowed = [int(x) for x in rule.get("allowed_modes") or windows]
        r_up = 1.0 / sum(1.0 / r["value"] for r in ups) if ups else None
        ratios = []
        for ri in r_int:
            r_dn = 1.0 / (sum(1.0 / r["value"] for r in downs) + 1.0 / ri)
            ratios.append(0.0 if r_up is None else r_dn / (r_up + r_dn))
        modes = {m for m, (a, b) in windows.items() if all(a - 1e-9 <= x <= b + 1e-9 for x in ratios)}
        where = f"ratio {min(ratios):.3f} to {max(ratios):.3f} of the I/O rail"
        if not modes:
            findings.append((f"pin_contracts:strap:{ref}.{p}",
                             f"{ref}.{p} ({cname}) strap on {net} sits at {where}, inside no strap mode's window", "error"))
        elif not modes & set(allowed):
            findings.append((f"pin_contracts:strap:{ref}.{p}",
                             f"{ref}.{p} ({cname}) strap on {net} reads as mode {sorted(modes)} ({where}); the datasheet "
                             f"allows only mode(s) {allowed} on this pin", "error"))
    return findings


def rail_voltage(net: str, rails: dict | None = None) -> tuple[float, float, float] | None:
    """(min, nominal, max) volts for a net: from `rails` if given, else read from its name (P12V -> 12 V +-10 %)."""
    if rails and net in rails:
        v = rails[net]
        if isinstance(v, (int, float)):
            return (float(v) * 0.95, float(v), float(v) * 1.05)
        return tuple(float(x) for x in v)  # type: ignore[return-value]
    m = re.search(r"(?:^|_|P|\+)(\d+)V(\d*)(?:_|$)", net) or re.search(r"(?:^|_)(\d+)P(\d+)V?(?:_|$)", net)
    if not m:
        m = re.search(r"(\d+)V(\d+)", net)
    if not m:
        return None
    v = float(f"{m.group(1)}.{m.group(2) or 0}")
    return (v * 0.9, v, v * 1.1)   # ASSUMED +-10 % when no rail tolerance is given


def check_dividers(ref: str, cname: str, spec: dict, comps: dict, caps_rs: list[dict], rails: dict | None = None,
                   windows: dict | None = None) -> tuple[list[tuple], list[dict]]:
    """Each threshold pin's trip voltage from its divider, against abs max, the rail, and any required window.

    A divider is a resistor from the pin's net up to a rail and one (or more) down to ground. The trip voltage
    on the rail is threshold * (Rtop + Rbot) / Rbot, spread over the threshold's min/max and `r_tol` (1 %).
    A pin tied straight to a rail is checked against abs max and the threshold directly.
    """
    pins = comps[ref]["pins"]
    findings: list[tuple] = []
    rows: list[dict] = []
    for d in spec.get("dividers") or ():
        pin = str(d["pin"])
        net = pins.get(pin, "")
        if not net:
            continue
        name = str(d.get("name", f"pin {pin} threshold"))
        th = [float(x) for x in d["threshold_v"]]
        th_min, th_max = min(th), max(th)
        abs_max = d.get("abs_max_v")
        r_tol = float(d.get("r_tol", 0.01))
        want = (windows or {}).get(ref, {}).get(pin) or (windows or {}).get(ref) or d.get("window_v")
        direct = rail_voltage(net, rails)
        ups = [r for r in caps_rs if r["kind"] == "R" and _other(r, net) is not None and not GND_RE.search(_other(r, net) or "")]
        downs = [r for r in caps_rs if r["kind"] == "R" and GND_RE.search(_other(r, net) or "")]
        if not ups and not downs and direct:
            if abs_max is not None and direct[2] > float(abs_max):
                findings.append((f"pin_contracts:divider:{ref}.{pin}:abs_max",
                                 f"{ref}.{pin} ({cname} {name}) is tied straight to {net} (up to {direct[2]:.2f} V), over its "
                                 f"{float(abs_max):g} V abs max. Drive it from a divider", "error"))
            if direct[0] < th_max:
                findings.append((f"pin_contracts:divider:{ref}.{pin}:never_trips",
                                 f"{ref}.{pin} ({cname} {name}) is tied to {net} ({direct[0]:.2f} V min), below its "
                                 f"{th_max:g} V threshold", "error"))
            rows.append({"ref": ref, "pin": pin, "net": net, "direct": True})
            continue
        if not ups or not downs:
            if d.get("divider_required", True):
                findings.append((f"pin_contracts:divider:{ref}.{pin}:missing",
                                 f"{ref}.{pin} ({cname} {name}) on {net} has {'no pull-up to a rail' if not ups else 'no resistor to ground'}, "
                                 "so its trip point isn't set", "error"))
            continue
        if any(r["value"] is None for r in ups + downs):
            findings.append((f"pin_contracts:divider:{ref}.{pin}:unreadable",
                             f"{ref}.{pin} ({cname} {name}): a divider resistor's value can't be read", "error"))
            continue
        src_nets = {_other(r, net) for r in ups}
        src = sorted(src_nets)[0]
        rail = rail_voltage(src, rails)
        rt = 1.0 / sum(1.0 / r["value"] for r in ups)
        rb = 1.0 / sum(1.0 / r["value"] for r in downs)
        k_lo = (rt * (1 - r_tol) + rb * (1 + r_tol)) / (rb * (1 + r_tol))
        k_hi = (rt * (1 + r_tol) + rb * (1 - r_tol)) / (rb * (1 - r_tol))
        trip = (th_min * k_lo, th_max * k_hi)
        row = {"ref": ref, "pin": pin, "net": net, "source": src, "r_top": rt, "r_bot": rb,
               "trip_v": [round(trip[0], 3), round(trip[1], 3)], "name": name}
        rows.append(row)
        if len(src_nets) > 1:
            findings.append((f"pin_contracts:divider:{ref}.{pin}:sources",
                             f"{ref}.{pin} ({cname} {name}) is pulled up from more than one net: {sorted(src_nets)}", "warning"))
        if rail is None:
            findings.append((f"pin_contracts:divider:{ref}.{pin}:rail_unknown",
                             f"{ref}.{pin} ({cname} {name}): trips at {trip[0]:.2f}-{trip[1]:.2f} V on {src}, but {src}'s "
                             "voltage isn't known. Give it under pin_contracts: rails", "warning"))
            continue
        if abs_max is not None:
            v_pin = rail[2] * rb * (1 + r_tol) / (rt * (1 - r_tol) + rb * (1 + r_tol))
            if v_pin > float(abs_max):
                findings.append((f"pin_contracts:divider:{ref}.{pin}:abs_max",
                                 f"{ref}.{pin} ({cname} {name}) reaches {v_pin:.2f} V at {src}'s {rail[2]:.2f} V maximum, over "
                                 f"its {float(abs_max):g} V abs max", "error"))
        if trip[1] > rail[0]:
            findings.append((f"pin_contracts:divider:{ref}.{pin}:above_rail",
                             f"{ref}.{pin} ({cname} {name}) trips at up to {trip[1]:.2f} V, above {src}'s {rail[0]:.2f} V minimum: "
                             "the part may never turn on (or reset never releases) at low line", "error"))
        if want:
            lo, hi = float(want[0]), float(want[1])
            if trip[0] < lo - 1e-9 or trip[1] > hi + 1e-9:
                findings.append((f"pin_contracts:divider:{ref}.{pin}:window",
                                 f"{ref}.{pin} ({cname} {name}) trips at {trip[0]:.2f}-{trip[1]:.2f} V on {src}; the design "
                                 f"asks for {lo:g}-{hi:g} V", "error"))
    return findings, rows
