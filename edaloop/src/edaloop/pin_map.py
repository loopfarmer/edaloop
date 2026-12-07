"""KiCad 11 Pin-to-Pad Mapping parser, resolver, and S-expression formatter.

KiCad 11 separates logical symbol pins from package-specific physical footprint pads
via `(pin_map (pin "<sym_pin>" (pad "<pad_num>")) ...)` tables (and legacy/fallback
`Pin_Map` properties). This module resolves both directions so symbol-level contracts,
NC pins, schematic netlists, and SPICE node orders match physical PCB pads accurately.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .pcbfile import _child, _children, parse_sexpr


def _parse_pin_map_node(node: list) -> dict[str, list[str]]:
    """Extract `{symbol_pin: [pad_num, ...]}` from a `(pin_map ...)` or `(pad_map ...)` S-expr node."""
    mapping: dict[str, list[str]] = {}
    for item in node[1:]:
        if not isinstance(item, list) or len(item) < 2:
            continue
        tag = str(item[0])
        if tag in ("pin", "map"):
            sym_pin = str(item[1])
            pads: list[str] = []
            for sub in item[2:]:
                if isinstance(sub, list) and sub and sub[0] in ("pad", "pads"):
                    pads.extend(str(p) for p in sub[1:])
                elif isinstance(sub, str) and not pads:
                    pads.append(sub)
            if pads:
                mapping.setdefault(sym_pin, [])
                for p in pads:
                    if p not in mapping[sym_pin]:
                        mapping[sym_pin].append(p)
        elif isinstance(item[0], str) and len(item) == 2 and isinstance(item[1], str):
            sym_pin, pad = str(item[0]), str(item[1])
            mapping.setdefault(sym_pin, [])
            if pad not in mapping[sym_pin]:
                mapping[sym_pin].append(pad)
    return mapping


def _parse_property_pin_map(raw: str) -> dict[str, list[str]]:
    """Parse `Pin_Map` / `pin_map` property string (`JSON` dict or `pin:pad,pin:pad`)."""
    txt = str(raw).strip()
    if not txt:
        return {}
    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                out: dict[str, list[str]] = {}
                for k, v in obj.items():
                    pads = [str(x) for x in v] if isinstance(v, (list, tuple)) else [str(v)]
                    out[str(k)] = pads
                return out
        except json.JSONDecodeError:
            pass
    out = {}
    for token in re.split(r"[;,\s]+", txt):
        if ":" in token:
            k, _, v = token.partition(":")
        elif "=" in token:
            k, _, v = token.partition("=")
        else:
            continue
        k, v = k.strip(), v.strip()
        if k and v:
            out.setdefault(k, []).append(v)
    return out


def extract_pin_maps(path: Path | str) -> dict[str, dict[str, list[str]]]:
    """Extract `{ref_or_symbol: {symbol_pin: [pad_num, ...]}}` from `.kicad_sch`, `.kicad_sym`, or `.kicad_pcb`."""
    p = Path(path)
    if not p.exists():
        return {}
    text = p.read_text(errors="replace")
    if not text.strip():
        return {}
    root = parse_sexpr(text)
    if not isinstance(root, list):
        return {}

    result: dict[str, dict[str, list[str]]] = {}
    kind = str(root[0]) if root else ""
    nodes: list[list] = []
    if kind == "kicad_pcb":
        nodes = _children(root, "footprint")
    elif kind == "kicad_sch":
        nodes = _children(root, "symbol")
    elif kind == "kicad_symbol_lib":
        nodes = _children(root, "symbol")

    for node in nodes:
        ref = ""
        prop_map: dict[str, list[str]] = {}
        for prop in _children(node, "property"):
            if len(prop) < 3:
                continue
            pname, pval = str(prop[1]), str(prop[2])
            if pname == "Reference":
                ref = pval
            elif pname.lower() in ("pin_map", "pin_to_pad", "pad_map"):
                prop_map.update(_parse_property_pin_map(pval))
        if not ref and len(node) >= 2 and isinstance(node[1], str):
            ref = str(node[1])
        merged: dict[str, list[str]] = dict(prop_map)
        for tag in ("pin_map", "pad_map", "pin_to_pad"):
            sub = _child(node, tag)
            if sub is not None:
                for k, v in _parse_pin_map_node(sub).items():
                    merged.setdefault(k, [])
                    for pad in v:
                        if pad not in merged[k]:
                            merged[k].append(pad)
        if ref and merged:
            result[ref] = merged
    return result


def merge_pin_maps(*sources: dict[str, dict[str, list[str] | str]] | None) -> dict[str, dict[str, list[str]]]:
    """Merge multiple pin-map dictionaries; later sources override earlier ones per component ref."""
    merged: dict[str, dict[str, list[str]]] = {}
    for src in sources:
        if not src:
            continue
        for ref, m in src.items():
            target = merged.setdefault(str(ref), {})
            for sym_pin, pads in m.items():
                pad_list = [str(x) for x in pads] if isinstance(pads, (list, tuple)) else [str(pads)]
                target[str(sym_pin)] = pad_list
    return merged


def resolve_pin_to_pad(
    ref: str,
    symbol_pin: str,
    mappings: dict[str, dict[str, list[str] | str]] | None,
) -> list[str]:
    """Map a logical `symbol_pin` on `ref` to physical PCB pad number(s), falling back to `[symbol_pin]`."""
    sp = str(symbol_pin)
    if not mappings or ref not in mappings:
        return [sp]
    entry = mappings[ref].get(sp)
    if entry is None:
        return [sp]
    return [str(x) for x in entry] if isinstance(entry, (list, tuple)) else [str(entry)]


def resolve_pad_to_pin(
    ref: str,
    pad_number: str,
    mappings: dict[str, dict[str, list[str] | str]] | None,
) -> str:
    """Reverse-map a physical `pad_number` on `ref` back to its logical schematic pin identifier."""
    pn = str(pad_number)
    if not mappings or ref not in mappings:
        return pn
    for sym_pin, pads in mappings[ref].items():
        pad_list = [str(x) for x in pads] if isinstance(pads, (list, tuple)) else [str(pads)]
        if pn in pad_list:
            return str(sym_pin)
    return pn


def format_pin_map_sexp(mapping: dict[str, str | list[str]]) -> str:
    """Format a `{symbol_pin: pad_or_pads}` table into KiCad 11 `(pin_map ...)` S-expression text."""
    entries = []
    for sym_pin in sorted(mapping):
        raw = mapping[sym_pin]
        pads = [str(x) for x in raw] if isinstance(raw, (list, tuple)) else [str(raw)]
        pad_forms = " ".join(f'(pad "{p}")' for p in pads)
        entries.append(f'(pin "{sym_pin}" {pad_forms})')
    return "(pin_map " + " ".join(entries) + ")"
