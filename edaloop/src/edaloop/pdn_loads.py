"""Rail load currents worked out from the design, instead of typed into each rail by hand.

A carrier board's 1.0 V and 2.5 V PHY rails failed their power audit until someone set each rail's
current by hand; the next part change would have needed the same edit again. Here a person states what
each part draws from each rail, once, and each rail's loads follow from the board:

    power:
      part_currents:                      # amps from each rail: a datasheet maximum, stated by a person
        U8: {GBE_RAIL10: 0.26, GBE_RAIL25: 0.06, VADJ_1V8: 0.03}
        "DP83867*": {VDDIO: 0.03}         # or by MPN pattern, for every part with that MPN
      regulators:
        U24: {in: P3V3_SYS, out: GBE_RAIL25, kind: ldo}
        U2:  {in: P12V_IN, out: P3V3_SYS, kind: buck, efficiency: 0.88}
      rails:
        - {net: GBE_RAIL25, source: U24.5, loads: auto}

A regulator on a rail draws what its output's loads draw: the same current through an LDO, and
I_out * V_out / (V_in * efficiency) into a switcher. Each part's current is split evenly over its pads on
the rail. A part on the rail with no stated current is named, and counted as 0 A, so a missing number
reads as a gap and never as a light load.
"""
from __future__ import annotations

import fnmatch
import re

PASSIVE_RE = re.compile(r"^(?:R|C|L|FB|TP|NT|H|MH|FID)\d", re.I)


def _part_mpns(board) -> dict[str, str]:
    from .pcbfile import _children
    out = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        ref = mpn = val = ""
        for pr in _children(fp, "property"):
            if len(pr) >= 3:
                if pr[1] == "Reference":
                    ref = str(pr[2])
                elif pr[1] == "Value":
                    val = str(pr[2])
                elif str(pr[1]).upper() in ("MPN", "PART_NUMBER", "MFG_PN"):
                    mpn = str(pr[2])
        if ref:
            out[ref] = mpn or val
    return out


def _part_current(ref: str, mpn: str, net: str, table: dict) -> float | None:
    if ref in table and net in (table[ref] or {}):
        return float(table[ref][net])
    for key, row in table.items():
        if key != ref and any(ch in key for ch in "*?[") and fnmatch.fnmatchcase(mpn, key) and net in (row or {}):
            return float(row[net])
    return None


def _volts(net: str, cfg: dict) -> float | None:
    from .contract_rules import rail_voltage
    rv = rail_voltage(net, cfg.get("rail_voltages"))
    return rv[1] if rv else None


def rail_loads(board, net: str, cfg: dict, *, source: str = "", _stack: tuple = ()) -> tuple[dict[str, float], list[str], list[str]]:
    """({"REF.PAD": amps}, refs with no stated current, notes) for one rail, following regulators downstream."""
    table = cfg.get("part_currents") or {}
    regs = cfg.get("regulators") or {}
    mpns = _part_mpns(board)
    by_ref: dict[str, list[str]] = {}
    for p in board.all_pads():
        ref, _, num = p["name"].partition(".")
        if p["net"] == net and num:
            by_ref.setdefault(ref, []).append(p["name"])
    src_ref = source.partition(".")[0]
    loads: dict[str, float] = {}
    unknown: list[str] = []
    notes: list[str] = []
    for ref, pads in sorted(by_ref.items()):
        if ref == src_ref or PASSIVE_RE.match(ref):
            continue
        reg = regs.get(ref)
        amps = None
        if reg and reg.get("out") == net:
            continue                       # it feeds this rail
        if reg and reg.get("in") == net:
            out = str(reg["out"])
            if out in _stack:
                notes.append(f"{ref}: regulator loop through {out}, not followed")
                continue
            sub, sub_unknown, sub_notes = rail_loads(board, out, cfg, source=f"{ref}.", _stack=(*_stack, net))
            unknown += [u for u in sub_unknown if u not in unknown]
            notes += sub_notes
            i_out = sum(sub.values())
            kind = str(reg.get("kind", "ldo")).lower()
            if kind == "ldo":
                amps = i_out
            else:
                v_in, v_out = _volts(net, cfg), _volts(out, cfg)
                eff = float(reg.get("efficiency", 0.85))
                if not v_in or not v_out:
                    notes.append(f"{ref}: {net} or {out} has no known voltage, so its input current is taken as its output's")
                    amps = i_out
                else:
                    amps = i_out * v_out / (v_in * eff)
            amps += float(reg.get("iq_a", 0.0))
            notes.append(f"{ref} ({kind}) draws {amps:.3f} A for {i_out:.3f} A on {out}")
        if amps is None:
            amps = _part_current(ref, mpns.get(ref, ""), net, table)
        if amps is None:
            unknown.append(ref)
            continue
        for pad in pads:
            loads[pad] = loads.get(pad, 0.0) + amps / len(pads)
    return loads, unknown, notes
