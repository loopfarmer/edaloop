"""A board description from an existing schematic: the way in for a design that wasn't written as a description.

The RF path is found, not asked for: the longest route between two connectors that a signal can take. Chokes, shunts and rails
aren't part of it. What a netlist can't say is left out rather than guessed. A load's current, for one, is marked so that a build
refuses until a person supplies it.
"""
from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

from . import toolchain

GROUND = re.compile(r"^(GND|AGND|DGND|PGND|VSS|0|GROUND)$", re.I)
RAIL = re.compile(r"^(VDD|VCC|VBUS|V\+|\+?\d+V\d*|VIN|VBAT|V[0-9].*)$", re.I)
# A part of a net's name, split where a hierarchy joins its pieces, that names a supply: "branch.dsa-VDD", "+5V/1", or an atopile
# power interface's high side, which it calls hv ("hv", "vin-hv", "power-hv-6"), or a part that starts with a voltage ("3V3_LO1_2").
# Underscores don't split, so RF_IN stays whole.
RAIL_PART = re.compile(r"^(?:HV|VDD\w*|VCC\w*|VBUS|VIN|VBAT|V\+|\+?\d+V\d*(?:_\w*)?)$", re.I)
RF_PORT = re.compile(r"\bSMA\b|SMA_|U\.?FL|MMCX|\bBNC\b|IPEX|ANTENNA|\bANT\b|\d\.\dGHZ"   # not SMB: that's also a diode package
                     r"|(?<![A-Z0-9])N[-_ ]?(?:TYPE|FEM(?:ALE)?|MALE|JACK|PLUG|BULKHEAD)(?![A-Z0-9])|TYPE[-_ ]?N(?![A-Z0-9])", re.I)
CONNECTOR_REF = re.compile(r"^J\d")     # JP is a header or a jumper
# A header's reference: J, or P, CN or CON as many boards name theirs (HackRF's P22 is its I2S header). Only to tell a multi-pin header,
# which a signal doesn't pass through, from a part it does. A path's ends are still found by CONNECTOR_REF and RF_PORT.
HEADER_REF = re.compile(r"^(?:J|P|CN|CON)\d")
ACTIVE = ("U", "IC", "X", "Q")
# An inductor's or resistor's reference: L1, R12, FB3 (a ferrite bead). Not LIM1, LED2, LNA1, RT1 or RLM1, which are other parts.
INDUCTOR_REF = re.compile(r"^(L|FB)\d")
RESISTOR_REF = re.compile(r"^R\d")
NEEDED = "REQUIRED"
SEARCH_LIMIT = 200_000
MAX_RF_NET_PINS = 6
# A net named for logic: a clock, a serial bus, a strobe, an enable or a mute. A signal path doesn't run along one, whatever it joins.
DIGITAL_NET = re.compile(r"(?:^|[^A-Z0-9])(?:S?CLK|SCL|SDA|SPI|I2C|MOSI|MISO|COPI|CIPO|PICO|POCI|SDI|SDO|CS|CSB|CE|SS|GPIO\d*|IO\d+|LE|PS|DATA|DAT|CTRL|CTL|EN|ENABLE|"
                         r"MUTE|RST|RESET|IRQ|UART|RXD|TXD|PWM|SYNC|LVDS|JESD|LD|LOCK|STROBE|PTT)\d*(?=$|[^A-Z0-9])"
                         # Or marked active low, as "!TX_AMP_PWR", "/frontend/!ANT_BIAS" or KiCad's overbar "~{RESET}": a level, not a signal.
                         r"|(?:^|/)(?:!|~\{)", re.I)
# A net named for a no-connect, as atopile names one that joins two parts' NC pins: it carries nothing.
NO_CONNECT = re.compile(r"(?:^|[./\-])(?:NC|N\.C\.|NO_?CONNECT)\d*$", re.I)
# A part that is logic or a clock: an FPGA, a processor, a shift register, a clock distributor or an oscillator. A path neither runs
# through one nor ends at one as at a radio, even when an RF-looking net reaches it, such as a clock chip's reference input.
DIGITAL_PART = re.compile(r"FPGA|CPLD|\bMCU\b|MICROCONTROLLER|PROCESSOR|^XC[A-Z]?\d|^EP\d|^10M\d|^ICE40|^LFE\d|^STM32F|^ATMEGA|^ATSAM|"
                          r"^RP2040|^PIC\d|^LPC\d{3,4}|^MSP430|^(?:SN|TC|NC|MC|NL|MM)?74[A-Z]{1,5}\d|SHIFT.?REG|^LMK0|^SI53\d|^CDCE|^HMC7044|^AD95\d\d|CLOCK|JITTER|"
                          r"OCXO|TCXO|VCXO|\bXO\b|OSCILLATOR", re.I)


# KiCad's escapes in a saved net name: a label typed "+5V/1" is stored as "+5V{slash}1", since "/" is its sheet separator, and
# read back as "+5V/1". A description holds the name a drawn label gives back, so that the drawn schematic matches it.
KICAD_ESCAPES = {"{slash}": "/", "{backslash}": "\\", "{colon}": ":", "{dblquote}": '"', "{quote}": "'", "{lt}": "<", "{gt}": ">",
                 "{tab}": "\t", "{return}": "\n", "{space}": " ", "{comma}": ","}
_ESCAPE = re.compile("|".join(re.escape(k) for k in KICAD_ESCAPES))


def kicad_name(name: str) -> str:
    """A net name as KiCad shows it, with its file escapes undone."""
    return _ESCAPE.sub(lambda m: KICAD_ESCAPES[m.group(0)], name)


class DescribeError(Exception):
    pass


def read_netlist(path: Path, *, pin_maps: dict | None = None) -> tuple[dict, dict]:
    """Parts and nets from a KiCad XML netlist, resolving KiCad 11 pin-to-pad maps when present."""
    from . import pin_map as pin_map_mod

    root = ET.parse(path).getroot()
    parts = {}
    local_maps: dict[str, dict[str, list[str]]] = {}
    for comp in root.find("components"):
        ref = comp.get("ref")
        fields = {f.get("name"): (f.text or "") for f in (comp.find("fields") if comp.find("fields") is not None else [])}
        entry = {"value": comp.findtext("value") or "", "footprint": comp.findtext("footprint") or ""}
        mpn = fields.get("MPN") or fields.get("Partnumber") or fields.get("Manufacturer Part Number")
        if mpn:
            entry["mpn"] = mpn
        raw_pm = fields.get("Pin_Map") or fields.get("pin_map") or fields.get("pin_to_pad")
        if raw_pm:
            local_maps[ref] = pin_map_mod._parse_property_pin_map(raw_pm)
        props = {p.get("name") for p in comp.findall("property")}
        if "dnp" in props:
            entry["dnp"] = True
        parts[ref] = entry
    merged_maps = pin_map_mod.merge_pin_maps(local_maps, pin_maps)
    nets = {}
    for net in root.find("nets"):
        members = []
        for n in net:
            ref = str(n.get("ref"))
            pin = str(n.get("pin"))
            mapped_pads = pin_map_mod.resolve_pin_to_pad(ref, pin, merged_maps)
            for pad_num in mapped_pads:
                members.append(f"{ref}.{pad_num}")
                role = pin_role(n.get("pinfunction"), n.get("pintype"))
                if role and ref in parts:
                    parts[ref].setdefault(PIN_ROLES, {})[pad_num] = role
        nets[kicad_name(net.get("name").lstrip("/"))] = members
    return parts, nets


PIN_ROLES = "pin_roles"     # a part's input and output pins, as its symbol names them, for the search only: taken off before a description is written
# A pin a signal enters by: an input, a mixer's LO or a reference input. Or one it leaves by: an output. A synthesiser's two outputs
# and a mixer's RF and LO inputs are each a pair of ports a signal doesn't go between.
_IN_PIN = re.compile(r"^(?:RF_?|IF_?)?IN(?:[+-]|_?[PNAB]|\d)?$|^LO(?:_?IN)?(?:[+-]|_?[PN])?$|^REF_?IN(?:[+-]|_?[PN])?$", re.I)
_OUT_PIN = re.compile(r"^(?:RF_?|IF_?)?OUT[A-D]?(?:[+-]|_?[PN]|\d)?$", re.I)


def pin_role(function: str | None, pintype: str | None) -> str | None:
    """"in" or "out" for a pin whose symbol says which it is, by its electrical type or its name. None for a bidirectional or passive pin
    whose name says nothing, such as a switch's RF1."""
    kind = str(pintype or "").split("+")[0]
    if kind in ("input", "output"):
        return "in" if kind == "input" else "out"
    name = str(function or "").strip()
    if _IN_PIN.match(name):
        return "in"
    if _OUT_PIN.match(name):
        return "out"
    return None


def read_board(path: Path, shared: dict | None = None) -> tuple[dict, dict]:
    """The same from a routed or compiled board, for a design with no schematic to read, such as an atopile build.

    A numbered pad on no net gets the name KiCad gives an unconnected pin, since on a board that's all an empty net can mean.
    A reference that more than one footprint carries, such as a stitching via drawn as a footprint, isn't one part, so
    those footprints are left out, and counted by reference in `shared`.
    """
    import collections

    from .pcbfile import Board, _child

    tree = Board(path).tree
    numbered = {x[1]: x[2] for x in tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    # KiCad 5 called a footprint `module`, and before KiCad 8 its reference and value were `fp_text`, not properties.
    footprints = [x for x in tree if isinstance(x, list) and x and x[0] in ("footprint", "module")]
    texts = {"reference": "Reference", "value": "Value"}

    def properties(fp: list) -> dict:
        found = {texts[x[1]]: x[2] for x in fp if isinstance(x, list) and x[0] == "fp_text" and len(x) > 2 and x[1] in texts}
        return found | {x[1]: x[2] for x in fp if isinstance(x, list) and x[0] == "property" and len(x) > 2}

    count = collections.Counter(properties(fp).get("Reference") for fp in footprints)
    parts, nets = {}, {}
    for fp in footprints:
        props = properties(fp)
        ref = props.get("Reference")
        if not ref or ref.startswith(("REF", "#")):
            continue
        if count[ref] > 1:
            if shared is not None:
                shared[ref] = count[ref]
            continue
        entry = {"value": props.get("Value", ""), "footprint": fp[1]}
        mpn = props.get("MPN") or props.get("Partnumber") or props.get("Manufacturer Part Number")
        if mpn:
            entry["mpn"] = mpn
        attr = _child(fp, "attr")
        if attr and "dnp" in attr[1:]:
            entry["dnp"] = True
        parts[ref] = entry
        seen = set()
        for pad in (x for x in fp if isinstance(x, list) and x[0] == "pad"):
            number = str(pad[1])
            layers = _child(pad, "layers")
            if not number or number in seen or not any(str(lyr).endswith(".Cu") for lyr in (layers[1:] if layers else [])):
                continue
            seen.add(number)
            function, kind = _child(pad, "pinfunction"), _child(pad, "pintype")
            role = pin_role(function[1] if function and len(function) > 1 else None, kind[1] if kind and len(kind) > 1 else None)
            if role:
                entry.setdefault(PIN_ROLES, {})[number] = role
            n = _child(pad, "net")
            name = kicad_name(str(numbered.get(n[-1], n[-1]))) if n else ""
            nets.setdefault(name or f"unconnected-({ref}-Pad{number})", []).append(f"{ref}.{number}")
    return parts, nets


def is_rail(net: str) -> bool:
    """A supply: named like one, whole or in one of its hierarchy's parts."""
    return bool(RAIL.match(net)) or any(RAIL_PART.match(x) for x in re.split(r"[./\-]", net) if x)


def likely_rails(nets: dict, chain: list, known: list[str]) -> list[str]:
    """Nets that look like supplies: named like one, or with a capacitor to ground on them. Only a list to start from, as a netlist can't give currents."""
    rf = {row[0] for row in chain}
    caps_to_ground = set()
    for net, members in nets.items():
        if GROUND.match(net):
            caps_to_ground |= {m.split(".")[0] for m in members if m.startswith("C")}
    out = []
    for net, members in nets.items():
        if net in rf or net in known or GROUND.match(net) or len(members) < 2:
            continue
        if is_rail(net) or any(m.split(".")[0] in caps_to_ground for m in members):
            out.append(net)
    return sorted(out)


def board_facts(path: Path, chain: list) -> dict:
    """What a board can say that a schematic can't: its stackup, its RF track width, and how close its designer set neighbouring
    parts on the RF path. Leaves out what it doesn't hold."""
    from .pcbfile import Board, _child, _val
    from .thermal import _stack

    board = Board(path)
    facts: dict = {}
    setup = _child(board.tree, "setup")
    stackup = _child(setup, "stackup") if setup else None
    if stackup:
        layers, gaps = _stack(board)
        rows = [x for x in stackup if isinstance(x, list) and x and x[0] == "layer" and str(_val(x, "type") or "") not in ("copper", "") and _val(x, "epsilon_r")]
        if len(layers) >= 2 and rows:
            facts["stackup"] = {"copper_um": [round(x["thickness_um"], 2) for x in layers], "dielectric_mm": [round(g, 4) for g in gaps],
                                "epsilon_r": float(_val(rows[0], "epsilon_r")), "loss_tangent": float(_val(rows[0], "loss_tangent") or 0.02)}
    nets = {row[0] for row in chain}
    lengths: dict[float, float] = {}
    for t in board.tracks:
        if t.kind == "segment" and t.net in nets:
            lengths[t.width] = lengths.get(t.width, 0.0) + abs(t.end[0] - t.start[0]) + abs(t.end[1] - t.start[1])
    if lengths:
        facts["rf_line_width_mm"] = max(lengths, key=lengths.get)
    tight = _row_gaps(board, chain)
    if tight:
        facts["row_gap"] = min(tight)
    clearance = project_clearance(Path(path).with_suffix(".kicad_pro"))
    if clearance is not None:
        facts["clearance"] = clearance
    return facts


def project_clearance(project: Path) -> float | None:
    """The Default net class's clearance in a KiCad project file, in mm: the copper-to-copper rule its designer drew the board
    to. None where there's no project or it doesn't say."""
    try:
        classes = json.loads(project.read_text())["net_settings"]["classes"]
        value = next(float(c["clearance"]) for c in classes if c.get("name") == "Default")
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return None
    return value if value > 0 else None


def _row_gaps(board, chain: list) -> list[tuple[float, str, str]]:
    """How far apart neighbouring parts on the RF path sit, courtyard to courtyard, in mm, as the placer's `gap_mm` measures it:
    (gap, part, part) for each hop between two parts. A footprint with no courtyard gets the one export_footprints would give it,
    its pads' box and 0.25 mm. Pairs whose courtyards overlap are left out: one of the two covers more than its part, as a two-SMA
    kit's single box does."""
    pads = board.all_pads()
    yards = board.courtyards()
    box: dict = {}
    origin = {}
    for q in pads:
        ref = q["name"].split(".")[0]
        x0, y0, x1, y1 = q["x"] - q["hw"], q["y"] - q["hh"], q["x"] + q["hw"], q["y"] + q["hh"]
        o = box.get(ref)
        box[ref] = (min(o[0], x0), min(o[1], y0), max(o[2], x1), max(o[3], y1)) if o else (x0, y0, x1, y1)
        origin[ref] = (q["fx"], q["fy"])

    def yard(ref):
        if origin.get(ref) in yards:
            return yards[origin[ref]]
        a = box[ref]
        return (a[0] - 0.25, a[1] - 0.25, a[2] + 0.25, a[3] + 0.25)
    out = []
    for _net, a, z in chain:
        ra, rz = a.split(".")[0], z.split(".")[0]
        if ra == rz or ra not in box or rz not in box:
            continue
        A, Z = yard(ra), yard(rz)
        gap = max(Z[0] - A[2], A[0] - Z[2], Z[1] - A[3], A[1] - Z[3])
        if gap >= 0:
            out.append((round(gap, 3), ra, rz))
    return out


def filter_inductors(parts: dict, nets: dict, pins: dict[str, dict[str, str]]) -> set[str]:
    """Series inductors that are part of a filter, not chokes: an L whose two nets are signal nets, neither a supply, where one is a
    ladder's node, with a capacitor or inductor to ground and another series capacitor or inductor on it, or both have a capacitor
    or inductor to ground, as a pi section's do. A bias choke's far side has its decoupling capacitor but nothing in series that
    carries RF on, and a choke to a named rail is a choke whatever is beside it. A ferrite bead is never a filter's."""
    def two_pin(ref):
        return ref in parts and len(pins.get(ref) or {}) == 2 and re.match(r"^(C|L)\d", ref)

    def shunt(member):
        ref = member.partition(".")[0]
        return two_pin(ref) and any(GROUND.match(n) for n in pins[ref].values())

    def series(member, own):
        ref = member.partition(".")[0]
        return ref != own and two_pin(ref) and not any(GROUND.match(n) or is_rail(n) for n in pins[ref].values())

    out = set()
    for ref in parts:
        if not re.match(r"^L\d", ref) or len(pins.get(ref) or {}) != 2:
            continue
        sides = list(pins[ref].values())
        if len(set(sides)) != 2 or any(GROUND.match(n) or is_rail(n) for n in sides):
            continue
        shunted = [any(shunt(m) for m in nets.get(n, [])) for n in sides]
        ladder = [shunted[i] and any(series(m, ref) for m in nets.get(n, [])) for i, n in enumerate(sides)]
        if any(ladder) or all(shunted):
            out.add(ref)
    return out


def _blocks_rf(ref: str, part: dict, pins: dict[str, str], passes: set | frozenset = frozenset()) -> bool:
    """A part a signal doesn't pass through: a choke, a real resistor, or anything with a side to ground that's its only other side.
    `passes` holds the series inductors that are a filter's, from `filter_inductors`, which a signal does pass through."""
    named = [n for n in pins.values() if not GROUND.match(n)]
    if len(named) < 2:
        return True
    if INDUCTOR_REF.match(ref):
        return ref not in passes
    if _digital_part(ref, part, pins):
        return True
    if RESISTOR_REF.match(ref):
        value = str(part.get("value", ""))
        # A library often writes the package and part number after the value, as "0R_0603_RCS06030000Z0EA" or "0R/0402", so the
        # first word is read when the whole isn't a resistance. A part not fitted, as "0RNF_0402" or "NF_0R_0402", reads as neither.
        ohms = resistance_ohm(value)
        if ohms is None:
            ohms = resistance_ohm((re.split(r"[\s_/,;]+", value.strip()) or [""])[0])
        if ohms is None:
            # Not a resistance: an attenuator chip, a pi or T pad drawn as one part with its ground pin, passes RF. Anything else is unknown.
            return not (ATTENUATOR.search(value) or (len(set(named)) == 2 and len(named) < len(pins)))
        # A resistor this low between two signal nets is a link, a pad's or a splitter's arm, a bridge's arm or a stability resistor, and
        # the signal goes through it. A bias feed's resistor is higher, or hangs from a rail, which the path never reaches.
        return ohms > SERIES_RF_MAX_OHM
    return False


# The highest series resistor taken to carry the signal. An assumption: a 50 ohm system's resistive parts (a splitter's 16.7 or 50 ohm
# arm, a bridge's 49.9, an attenuator's series arm, a stability resistor of 10 to 50 ohm) sit at or below it, and bias resistors above.
SERIES_RF_MAX_OHM = 100.0
# A part that says it's an attenuator: "3dB", "ATT", "attenuator".
ATTENUATOR = re.compile(r"(?<![A-Z0-9.])\d+(?:\.\d+)?\s?DB(?![A-Z])|ATTENUAT|(?<![A-Z])ATT(?![A-Z])", re.I)
_OHMS = re.compile(r"^(\d+(?:\.\d+)?)\s*([RKME]|OHMS?|Ω)?(\d*)$", re.I)     # E as R: "0E", "4E7"


def resistance_ohm(value: str) -> float | None:
    """A resistor's value in ohm, from "49.9R", "4k7", "1 k", "100", "0R", "0E" or "10 ohm", with a tolerance or a size after it ignored.
    None for anything else, such as a part number."""
    words = str(value or "").replace("Ω", "R").split()
    text = "".join(words[:2]) if len(words) > 1 and re.fullmatch(r"[KkMmRr]|ohms?", words[1], re.I) else (words or [""])[0]
    m = _OHMS.match(text.strip().rstrip("%"))
    if not m or (m[3] and "." in m[1]):
        return None
    unit = (m[2] or "R").upper()
    scale = {"R": 1, "E": 1, "K": 1e3, "M": 1e6}.get(unit[0], 1)
    number = float(f"{m[1]}.{m[3]}") if m[3] else float(m[1])
    return number * scale


def _digital_part(ref: str, part: dict, pins: dict[str, str]) -> bool:
    """Logic, a clock, or a multi-pin header: a control header's pins carry serial lines between boards, not the RF path."""
    if ref.startswith(ACTIVE) and DIGITAL_PART.search(str(part.get("value", ""))):
        return True
    return bool(HEADER_REF.match(ref)) and len(pins) > 3 and not RF_PORT.search(f"{part.get('value', '')} {part.get('footprint', '')}")


def _maybe_rf_end(pins: dict[str, str], usable: set) -> bool:
    """A J that could end an RF path though it doesn't say so: three pins at most, none on a rail, one on a signal net."""
    return len(pins) <= 3 and not any(is_rail(n) for n in pins.values()) and any(n in usable for n in pins.values())


class _Spent(Exception):
    """The chain search ran out of steps."""


PORT_REF = "~PORT"     # a stand-in connector on a named port net: "~" is in no reference KiCad gives a part


def find_chains(parts: dict, nets: dict, pairs: list | None = None, notes: list | None = None, port_nets: list | None = None,
                ends: list | None = None) -> list[list[list[str]]]:
    """Each RF path, as `_find_chains` gives them. `port_nets` names, for a module with no connectors, the nets where each RF path
    enters and leaves it, as [[NET_IN, NET_OUT]]. Each is searched as if a connector sat on it, and the hop to and from that
    connector is then taken off, so a path starts at the pad where it enters the module and ends at the pad where it leaves.
    `ends` gets, for each path returned, {"in": [net, pad], "out": [net, pad]}, or None for a path between connectors."""
    if not port_nets:
        found = _find_chains(parts, nets, pairs, notes)
        if ends is not None:
            ends.extend([None] * len(found))
        return found
    parts, nets, pairs = dict(parts), {n: list(m) for n, m in nets.items()}, [list(p) for p in pairs or []]
    on: dict[str, str] = {}
    for a, b in port_nets:
        if a == b:
            raise DescribeError(f"a port pair needs two nets, and {a} is named twice")
        refs = []
        for net in (a, b):
            if net not in nets:
                raise DescribeError(f"the ports name {net}, which isn't a net on this board")
            if GROUND.match(net):
                raise DescribeError(f"the ports name {net}, which is ground")
            ref = f"{PORT_REF}{len(on) + 1}"
            on[ref] = net
            parts[ref] = {"value": "port"}
            nets[net].append(f"{ref}.1")
            refs.append(ref)
        pairs.append(refs)

    def named(text: str) -> str:
        return re.sub(re.escape(PORT_REF) + r"\d+", lambda m: on.get(m.group(0), m.group(0)), text)

    inner: list[str] = []
    try:
        found = _find_chains(parts, nets, pairs, inner, set(on.values()))
    except DescribeError as e:
        text = str(e).replace(" between connectors through signal parts between the hinted pairs", " between the ports " +
                              "; ".join(f"{a} and {b}" for a, b in port_nets) + " through signal parts")
        raise DescribeError(named(text)) from None
    first = {a for a, _ in port_nets}
    out = []
    for chain in found:
        start, stop = chain[0][1].partition(".")[0], chain[-1][2].partition(".")[0]
        if start not in on and stop not in on:
            out.append(chain)
            if ends is not None:
                ends.append(None)
            continue
        if on.get(start) not in first:
            # Found from the far end: turn it round, so that it runs from the net named first.
            chain = [[net, leave, entry] for net, entry, leave in reversed(chain)]
        net_in, pad_in, net_out, pad_out = chain[0][0], chain[0][2], chain[-1][0], chain[-1][1]
        chain = chain[1:-1]
        if not chain:
            raise DescribeError(f"only {pad_in.partition('.')[0]} lies between the ports {net_in} and {net_out}, and a row needs two parts")
        out.append(chain)
        if ends is not None:
            ends.append({"in": [net_in, pad_in], "out": [net_out, pad_out]})
    if notes is not None:
        notes.extend(named(n).replace("hinted pair", "port pair") for n in inner)
    return out


def _find_chains(parts: dict, nets: dict, pairs: list | None = None, notes: list | None = None, forced: set | None = None) -> list[list[list[str]]]:
    """Each RF path on the board, longest first, with no part shared between two of them. Each is rows of net, entry pin and exit pin.

    The search tries every route between connectors, up to SEARCH_LIMIT steps in all. A board with many connectors and
    small signal nets has more routes than that, and a path cut short would wander through logic, so the search refuses
    and names the connector pairs it can join. `pairs` says which connectors each path runs between, as a person knows
    them: a path then ends only at its start's partner, each pair has a SEARCH_LIMIT of its own, and a pair whose routes
    still can't all be tried gets its shortest route, recorded in `notes`."""
    pins: dict[str, dict[str, str]] = {r: {} for r in parts}
    for net, members in nets.items():
        for member in members:
            ref, _, pin = member.partition(".")
            if ref in pins:
                pins[ref][pin] = net
    # A part that says it's an RF connector or antenna, whatever its reference. On a schematic with no such word, any J.
    ports = sorted((r for r, p in parts.items() if RF_PORT.search(f"{p.get('value', '')} {p.get('footprint', '')}")), key=lambda r: (len(r), r))
    connectors = ports or sorted((r for r in parts if CONNECTOR_REF.match(r)), key=lambda r: (len(r), r))
    partner: dict[str, set] = {}
    for a, b in pairs or []:
        partner.setdefault(str(a), set()).add(str(b))
        partner.setdefault(str(b), set()).add(str(a))
    unknown = sorted(r for r in partner if r not in parts)
    if unknown:
        raise DescribeError(f"the chains hint names {', '.join(unknown)}, which aren't parts on this board")
    if partner:
        connectors = sorted(set(connectors) | set(partner), key=lambda r: (len(r), r))
    # A control or power bus joins many parts, and a signal doesn't travel along one.
    # A net that reaches a pin of logic, such as a processor's GPIO driving an RF switch's control pin, carries logic too, whatever its name.
    logic = {r for r, p in parts.items() if r.startswith(ACTIVE) and DIGITAL_PART.search(str(p.get("value", "")))}
    usable = {n for n, m in nets.items() if not GROUND.match(n) and not is_rail(n) and not n.startswith("unconnected-") and len(m) <= MAX_RF_NET_PINS
              and not DIGITAL_NET.search(n) and not NO_CONNECT.search(n) and not any(x.partition(".")[0] in logic for x in m)} | (forced or set())       # a net a person named as a port is RF, whatever its name
    # One footprint can hold two RF ports, as an in-line part with a plug at one end and a jack at the other does. Each of its signal pins on a
    # net of its own is then a port, and a path can run from one to another. Only a part that says it's an RF port counts: a header's pins aren't.
    multi_port = {r for r in ports if len({n for n in pins[r].values() if n in usable}) >= 2}
    passes = filter_inductors(parts, nets, pins)

    def rank(path: list) -> tuple:
        """Longest first, but a filter's series inductor adds no length, and of two paths alike the one through fewer comes first.
        Paths that never pass one rank as they always have. Otherwise a diplexer's arm wins: from an injector's LO port through
        its lowpass and on out through the combining node, a part or two longer than the path from the antenna to the output."""
        through = sum(1 for row in path if row[2].partition(".")[0] in passes)
        return len(path) - through, -through
    # One RF port and a radio: the path ends at the radio, and a series inductor on the way is matching rather than a choke.
    if len(ports) == 1 and not multi_port and not partner:
        # One connector says it's RF. Another J that isn't a supply, such as an antenna's feed studs, may be the
        # path's other end, so a path from the port to one of those comes first, and a radio at the end only after.
        feeds = [r for r in parts if CONNECTOR_REF.match(r) and r not in ports and _maybe_rf_end(pins[r], usable)]
        if feeds:
            try:
                found = find_chains(parts, nets, [[ports[0], f] for f in feeds])
            except DescribeError:
                found = []
            if found:
                if notes is not None:
                    ends = ", ".join(f"{c[0][1].partition('.')[0]} to {c[-1][2].partition('.')[0]}" for c in found)
                    notes.append(f"chains: {ends}, taking {', '.join(feeds)} as RF though {'it says' if len(feeds) == 1 else 'they say'} nothing of it")
                return found
    radio_end = len(connectors) == 1 and bool(ports) and not multi_port
    if len(connectors) < 2 and not radio_end and not multi_port:
        raise DescribeError(f"an RF path needs two connectors, and this has {connectors or 'none'}. For a module whose path enters and "
                            "leaves on nets, name them with --ports NET_IN NET_OUT")
    chains: list = []
    used: set[str] = set()
    steps = [0]
    direct: set = set()     # the (start, end) of each path that is a shortest route, not the longest
    to_radio = [False]      # no path joins two connectors, so each may end at the radio it reaches

    def is_radio(ref: str) -> bool:
        return ref.startswith(ACTIVE) and len(pins[ref]) > 2 and not _digital_part(ref, parts[ref], pins[ref])

    def crosses(ref: str, pin_in: str | None, pin_out: str) -> bool:
        """Whether a signal that entered `ref` at `pin_in` can leave at `pin_out`. Not between two inputs, as from a mixer's RF port
        to its LO port, or between two outputs, as from one of a synthesiser's outputs to another, where the symbol says which they are."""
        roles = (parts[ref].get(PIN_ROLES) or {}) if pin_in is not None else {}
        return not roles.get(pin_in) or roles.get(pin_in) != roles.get(pin_out)

    def shortest(a: str, b: str | None) -> list:
        """The route from a to b through the fewest parts, as chain rows, or [] if there is none. With b None, the route to the radio
        reached last, through the most parts, of the radios a reaches by their fewest."""
        prev: dict = {a: None}
        queue = [a]
        for ref in queue:
            if ref == b:
                break
            entry = prev[ref][3].partition(".")[2] if prev[ref] else None
            for pin, net in pins[ref].items():
                if net not in usable or not crosses(ref, entry, pin):
                    continue
                for member in nets[net]:
                    other, _, _ = member.partition(".")
                    if other in prev or other in used or other not in parts or parts[other].get("dnp"):
                        continue
                    if other != b and (other in connectors or _blocks_rf(other, parts[other], pins[other], passes)):
                        continue
                    prev[other] = (ref, pin, net, member)
                    queue.append(other)
        if b is None:
            b = next((r for r in reversed(queue) if r != a and r not in connectors and is_radio(r)), None)
        if b not in prev:
            return []
        rows, ref = [], b
        while prev[ref]:
            src, pin, net, member = prev[ref]
            rows.append([net, f"{src}.{pin}", member])
            ref = src
        return rows[::-1]

    def reaches_end(start: str) -> bool:
        """Whether any part `walk` could end a path at can be reached from `start` at all, by the same steps it takes, ignoring only its
        rule against coming back to the path. Every route is tried only when one exists: a connector whose neighbourhood holds many
        routes, none of them to another connector, would otherwise spend the search before a radio could end its path."""
        seen, queue = {start}, [start]
        for ref in queue:
            for _pin, net in pins[ref].items():
                if net not in usable:
                    continue
                for member in nets[net]:
                    other = member.partition(".")[0]
                    if other in seen or other in used or other not in parts or parts[other].get("dnp"):
                        continue
                    seen.add(other)
                    if other in connectors:
                        if not partner or other in partner.get(start, ()):
                            return True
                        continue
                    if (radio_end or to_radio[0]) and other.startswith(ACTIVE) and len(pins[other]) > 2 and not _digital_part(other, parts[other], pins[other]):
                        return True
                    if (radio_end and INDUCTOR_REF.match(other) and len([n for n in pins[other].values() if not GROUND.match(n) and not is_rail(n)]) == 2) \
                            or not _blocks_rf(other, parts[other], pins[other], passes):
                        queue.append(other)
        return False

    def spent() -> DescribeError:
        found = [(a, b, len(r)) for i, a in enumerate(connectors) for b in connectors[i + 1:] if (r := shortest(a, b))]
        joined = "; ".join(f"{a}-{b} ({n} hops)" for a, b, n in sorted(found, key=lambda x: x[2])[:12]) or "none"
        return DescribeError(f"more routes between the {len(connectors)} connectors than can be searched. Name the connector pairs each "
                             "RF path runs between with --chains-hint, a YAML list such as [[J1, J2]], or write the chains by hand. "
                             f"Pairs with a route, fewest hops first: {joined}")

    def longest_from(start: str) -> list:
        best: list = []
        if partner:
            steps[0] = 0        # each named pair has a budget of its own

        def walk(ref: str, pin_in: str | None, seen: set, path: list) -> None:
            nonlocal best
            steps[0] += 1
            if steps[0] > SEARCH_LIMIT:
                raise _Spent
            for pin, net in pins[ref].items():
                if pin == pin_in or net not in usable or not crosses(ref, pin_in, pin):
                    continue
                for member in nets[net]:
                    other, _, other_pin = member.partition(".")
                    if other == ref:
                        continue
                    step = [net, f"{ref}.{pin}", member]
                    if other == start and start in multi_port and path and net != path[0][0]:
                        # Back at the footprint it started from, on another of its ports.
                        if rank([*path, step]) > rank(best):
                            best = [*path, step]
                        continue
                    if other in seen or other in used or other not in parts or parts[other].get("dnp"):
                        continue
                    if any(m.partition(".")[0] in seen - {ref} for m in nets[net]):
                        # This net also reaches a part already on the path, so the path has gone out through a part
                        # across two of its nets and come back, as through a GDT across a balanced pair: a shunt, not a hop.
                        continue
                    radio = (radio_end or to_radio[0]) and other.startswith(ACTIVE) and len(pins[other]) > 2 and not _digital_part(other, parts[other], pins[other])
                    if (other in connectors and (not partner or other in partner.get(start, ()))) or radio:
                        if rank([*path, step]) > rank(best):
                            best = [*path, step]
                        if radio and to_radio[0] and other not in connectors:
                            # No connector reached: a radio may end the path, but so may one further on, past an amplifier.
                            walk(other, other_pin, seen | {other}, [*path, step])
                    elif other in connectors:
                        continue        # a connector the hint doesn't pair with this one: a path doesn't run through it
                    elif radio_end and INDUCTOR_REF.match(other) and len([n for n in pins[other].values() if not GROUND.match(n) and not is_rail(n)]) == 2:
                        walk(other, other_pin, seen | {other}, [*path, step])
                    elif not _blocks_rf(other, parts[other], pins[other], passes):
                        walk(other, other_pin, seen | {other}, [*path, step])
        if start not in multi_port and not reaches_end(start):
            return best         # nothing a path could end at lies beyond the parts a signal passes, so there's no route to search
        try:
            walk(start, None, {start}, [])
        except _Spent:
            if not partner and (radio_end or to_radio[0]):
                # No connector to reach, and more routes toward the radios than can be tried: take the most direct route to the
                # radio furthest on, and say so, as for a hinted pair.
                best = shortest(start, None)
                if best:
                    direct.add((start, best[-1][2].partition(".")[0]))
                return best
            if not partner:
                raise spent() from None
            # Every route couldn't be tried, so take the most direct one to a partner, and say so.
            routes = [r for b in sorted(partner.get(start, ())) if b not in used for r in [shortest(start, b)] if r]
            best = min(routes, key=len) if routes else []
            if best:
                direct.add((start, best[-1][2].partition(".")[0]))
        return best
    while True:
        found = [longest_from(c) for c in connectors if c not in used and (not partner or c in partner) and (not to_radio[0] or c in ports)]
        found = [f for f in found if f]
        if not found and not chains and not partner and not to_radio[0] and ports:
            # A transmitter or a receiver whose connectors meet only through logic: each path runs from its connector to its radio.
            to_radio[0] = True
            continue
        if not found:
            break
        best = max(found, key=rank)
        chains.append(best)
        ends = (best[0][1].partition(".")[0], best[-1][2].partition(".")[0])
        if ends in direct and notes is not None:
            notes.append(f"chains: {ends[0]} to {ends[1]} is the most direct route, as there were too many routes to try every one")
        for _, a, b in best:
            used.update((a.partition(".")[0], b.partition(".")[0]))
    if to_radio[0] and chains and notes is not None:
        notes.append("chains: no two connectors are joined by signal parts, so each path ends at the radio it reaches: " +
                     ", ".join(f"{c[0][1].partition('.')[0]} to {c[-1][2].partition('.')[0]}" for c in chains))
    if not chains:
        raise DescribeError("no path between connectors through signal parts" + (" between the hinted pairs" if partner else ""))
    if notes is not None:
        joined = {frozenset((c[0][1].partition(".")[0], c[-1][2].partition(".")[0])) for c in chains}
        for a, b in pairs or []:
            if frozenset((str(a), str(b))) not in joined:
                notes.append(f"chains: no path for the hinted pair {a}-{b} that keeps clear of the parts on the other paths")
    return chains


def load_pairs(path: Path, kind: str = "pairs") -> list[list[str]]:
    """A chains hint: a YAML list of connector pairs, each RF path's two ends, such as [[J1, J2], [J3, J4]]. With `kind` "ports",
    a ports file: the same list of net pairs, each RF path's entry and exit net, such as [[RF_IN, RF_OUT]]."""
    what, example = ("ports file", "net pairs, such as [[RF_IN, RF_OUT]]") if kind == "ports" else ("chains hint", "connector pairs, such as [[J1, J2], [J3, J4]]")
    try:
        data = yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError) as e:
        raise DescribeError(f"couldn't read the {what} {path}: {e}") from None
    if isinstance(data, dict):
        data = data.get(kind)
    if not isinstance(data, list) or not data or not all(isinstance(x, list) and len(x) == 2 and x[0] != x[1] for x in data):
        raise DescribeError(f"the {what} {path} must be a list of {example}")
    return [[str(a), str(b)] for a, b in data]


def describe(netlist: Path, name: str, band_mhz: list[float], source: str = "", pairs: list | None = None, ports: list | None = None,
             ground: str | None = None) -> dict:
    shared: dict[str, int] = {}
    parts, nets = read_board(netlist, shared) if Path(netlist).suffix == ".kicad_pcb" else read_netlist(netlist)
    renamed = []
    if ground and ground != "GND":
        # A module whose ground has another name, as an atopile layout's power interface calls it lv. A build pours GND.
        if ground not in nets:
            raise DescribeError(f"the ground named, {ground}, isn't a net on this board")
        if "GND" in nets:
            raise DescribeError(f"the board has a GND net already, so {ground} can't be renamed to it")
        nets["GND"] = nets.pop(ground)
        ports = [["GND" if n == ground else n for n in pair] for pair in ports or []] or None
        renamed.append(f"nets: {ground} is the ground, renamed GND")
    # The carrier nets KiCad makes for an unconnected pin mean the pin is open.
    opens = []
    kept = {}
    named = {n for pair in ports or [] for n in pair}
    for net, members in nets.items():
        if net not in named and (net.startswith("unconnected-") or net.startswith("Net-(") and len(members) == 1):
            opens += members
        else:
            kept[net] = members
    notes: list[str] = []
    ends: list = []
    channels = find_chains(parts, kept, pairs, notes, ports, ends)
    chain = [row for channel in channels for row in channel]
    footprints = {r: p.pop("footprint") for r, p in parts.items()}
    for p in parts.values():
        p.pop(PIN_ROLES, None)
    missing = [r for r, f in footprints.items() if not f]
    if missing:
        raise DescribeError(f"no footprint on {missing}. Assign them in the schematic first")
    # A feed choke on the last RF net, and any rail it reaches, are what the description can say about power.
    rails = []
    seen_rails = set()
    for channel in channels:
        last_net = channel[-1][0]
        for member in kept[last_net]:
            ref, _, pin = member.partition(".")
            if INDUCTOR_REF.match(ref):
                for net, members in kept.items():
                    # A series inductor in the path has an RF net on its far side, and that isn't a rail it feeds from.
                    if net != last_net and net not in seen_rails and net not in {row[0] for row in chain} and any(m.startswith(ref + ".") for m in members):
                        seen_rails.add(net)
                        feed = next(m for m in members if m.startswith(ref + "."))
                        loads = {m: NEEDED for m in members if not m.startswith(ref + ".") and not m.startswith("C")}
                        rails.append({"net": net, "source": feed, "loads": loads, "max_drop_mv": 50})
    models = {}
    for ref in parts:
        if ref.startswith("J") or ref.startswith("FL") or parts[ref].get("dnp"):
            models[ref] = {"kind": "open", "reason": "no DC path modelled: connector, RF filter or not fitted"}
    facts = board_facts(Path(netlist), chain) if Path(netlist).suffix == ".kicad_pcb" else {}
    assumed = [k for k in ("stackup", "rf_line_width_mm") if k not in facts] + renamed + notes
    if shared:
        assumed.append("parts: left out footprints that share a reference, so aren't one part: " +
                       ", ".join(f"{r} x{n}" for r, n in sorted(shared.items(), key=lambda x: -x[1])))
    description = {
        "name": name,
        "summary": f"Described from {source or Path(netlist).name}. {len(channels)} RF path(s), the first: " +
                   " > ".join([*([ends[0]["in"][0]] if ends[0] else []), channels[0][0][1].split(".")[0], *[c[2].split(".")[0] for c in channels[0]],
                               *([ends[0]["out"][0]] if ends[0] else [])]),
        "band_mhz": band_mhz, "supply_v": 5.0,
        "stackup": facts.get("stackup") or {"copper_um": [35, 15.2, 15.2, 35], "dielectric_mm": [0.2104, 1.065, 0.2104], "epsilon_r": 4.3, "loss_tangent": 0.02},
        "rf_line_width_mm": facts.get("rf_line_width_mm", 0.36),
        "assumed": assumed,
        "likely_rails": likely_rails(kept, chain, [x["net"] for x in rails]),
        "parts": parts, "nets": kept, "open_pins": sorted(opens), "chain": chain,
        # Where a path enters and leaves a module with no connectors: the net and the pad on it, for each path between ports.
        **({"ports": [e for e in ends if e]} if any(ends) else {}),
        "spice": {"models": models, "bench": {"name": "bias", "stimulus": [f"Vcable {chain[-1][0]} 0 DC 5"],
                                               "measure": [".control", "op", "let i_total_ma = -i(vcable)*1000", "print i_total_ma", "quit", ".endc"]},
                  "expect": {}},
        "layout": {"axis": "x", "line": 30.0, "gap_mm": DEFAULT_GAP_MM, "pour_clearance_mm": 0.3, "footprints": footprints,
                   "ground": {"fence_pitch_mm": 4.0, "stitch_pitch_mm": 4.0}},
        "project": {"eps_eff": 3.25, "rails": rails},
    }
    if facts.get("row_gap"):
        gap, a, z = facts["row_gap"]
        # The tightest the board's designer set two neighbours on the path, rounded down to 0.05 mm, and never looser than the default.
        measured = min(DEFAULT_GAP_MM, math.floor(gap / 0.05 + 1e-9) * 0.05)
        if measured < DEFAULT_GAP_MM:
            description["layout"]["gap_mm"] = round(measured, 2)
            assumed.append(f"layout: gap_mm {measured:.2f} from the board, where the tightest neighbours on the RF path, {a} and {z}, sit "
                           f"{gap:.2f} mm apart, courtyard to courtyard")
    from .boardgen import DEFAULT_CLEARANCE_MM
    if facts.get("clearance") is not None and round(facts["clearance"], 4) != DEFAULT_CLEARANCE_MM:
        # The board's own rule, not edaloop's default: a part whose own pads sit closer than the default, as lna915's SAW filter's
        # do at 0.145 mm, can't pass DRC under it however it's placed.
        description["layout"]["clearance_mm"] = round(facts["clearance"], 4)
        assumed.append(f"layout: clearance_mm {round(facts['clearance'], 4)} from the board's project, its Default net class, in place of "
                       f"edaloop's {DEFAULT_CLEARANCE_MM} mm. Check that your fabricator makes it")
    return description


DEFAULT_GAP_MM = 0.5      # courtyard to courtyard between neighbours on the RF path, unless the board shows a tighter one




IMPORTED = "imported"


def export_board_footprints(board: Path, folder: Path) -> Path:
    """Copy every footprint a board uses into `folder`/imported.pretty, at rest and with a courtyard, and return the
    library. A board imported from EAGLE names footprints with no `library:` prefix, so these copies are the only
    library its parts can be placed from. Needs KiCad's Python."""
    lib = Path(folder) / f"{IMPORTED}.pretty"
    r = toolchain.kicad_op("export_footprints", board, lib, timeout=300)
    if r.returncode != 0 or not lib.is_dir():
        raise DescribeError(f"couldn't copy the board's footprints: {(r.stdout + r.stderr).strip()[-300:]}")
    return lib


def imported_names(footprints: dict) -> dict:
    """Each part's footprint, renamed into the imported library: `imported:<name>`, with any old library dropped."""
    return {ref: f"{IMPORTED}:" + str(fp).split(":")[-1] for ref, fp in footprints.items()}


def board_footprints(board: Path, description: dict, out: Path, replace: bool = True) -> dict | None:
    """When the board names footprints the placer can't load, copy them from the board beside the description and
    point the description at the copies. None when every footprint already resolves, and the description is unchanged.
    With `replace` false, a folder already there is left alone and the footprints aren't copied."""
    from . import boardgen
    unresolved = boardgen.unresolved_footprints(description, [])
    if not unresolved:
        return None
    folder = Path(out).parent / f"{Path(out).stem}_footprints"
    if not replace and (folder.exists() or folder.is_symlink()):
        return {"unresolved": len(unresolved), "copied": False,
                "problem": f"{len(unresolved)} parts name footprints the placer can't load, and {folder.name} is already there, "
                           "so they weren't copied into it. Name another output file"}
    made = not folder.exists()
    try:
        lib = export_board_footprints(board, folder)
    except (DescribeError, toolchain.ToolMissing) as e:
        if made:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        return {"unresolved": len(unresolved), "copied": False,
                "problem": f"{len(unresolved)} parts name footprints the placer can't load, and copying them from the board failed: {e}. "
                           "Name library footprints in layout.footprints before building"}
    renamed = imported_names(description["layout"]["footprints"])
    absent = sorted({fp for fp in renamed.values() if not (lib / (fp.split(":", 1)[1] + ".kicad_mod")).is_file()})
    if absent:
        raise DescribeError(f"the board's footprint copies are missing {', '.join(absent[:10])}")
    description["layout"]["footprints"] = renamed
    rel = folder.name
    return {"unresolved": len(unresolved), "copied": True, "library": str(lib), "footprints": len(set(renamed.values())),
            "build": f"edaloop build {Path(out).name} -o board --footprints {rel}"}


def describe_schematic(schematic: Path, name: str, band_mhz: list[float], out: Path, work: Path, replace_footprints: bool = True,
                       pairs: list | None = None, ports: list | None = None, ground: str | None = None) -> dict:
    """Write the description from a schematic, through KiCad's netlist, or straight from a board's pads."""
    from .project import FILE
    if Path(out).name == FILE or Path(out).resolve().name == FILE:
        # edaloop.yaml holds a person's requirements and waivers. A description is a different file.
        raise DescribeError(f"won't write a description over {FILE}: it holds a person's requirements and waivers. Name another file")
    if Path(schematic).suffix == ".kicad_pcb":
        netlist = Path(schematic)
    else:
        netlist = work / "describe_netlist.xml"
        work.mkdir(parents=True, exist_ok=True)
        r = toolchain.run([toolchain.paths()["kicad_cli"], "sch", "export", "netlist", "--format", "kicadxml", "-o", netlist, schematic], timeout=120)
        if r.returncode != 0 or not netlist.exists():
            raise DescribeError(f"couldn't export a netlist: {r.stderr.strip()[-300:]}")
    description = describe(netlist, name, band_mhz, Path(schematic).name, pairs, ports, ground)
    copied = board_footprints(Path(schematic), description, Path(out), replace_footprints) if Path(schematic).suffix == ".kicad_pcb" else None
    head = "# Written by `edaloop describe`. Check the RF path, and supply anything marked REQUIRED.\n"
    if copied and copied["copied"]:
        head += (f"# Its footprints are copies from {Path(schematic).name}, in {Path(copied['library']).parent.name}/. "
                 f"Build with: {copied['build']}\n")
    out.write_text(head + yaml.safe_dump(description, sort_keys=False, width=120))
    needed = [f"project.rails.{x['net']}.loads.{k}" for x in description["project"]["rails"] for k, v in x["loads"].items() if v == NEEDED]
    return {"written": str(out), "chain": description["summary"], "channels": sum(1 for row in description["chain"] if row[2].startswith("J")) + len(description.get("ports") or []), "required": needed, "assumed": description["assumed"], "likely_rails": description["likely_rails"], "parts": len(description["parts"]), "nets": len(description["nets"]),
            **({"board_footprints": copied} if copied else {})}
