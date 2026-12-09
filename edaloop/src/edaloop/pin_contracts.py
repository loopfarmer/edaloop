"""Data-driven pin-contract & netlist-continuity verification.

Catches fatal wiring errors that pass KiCad ERC=0 / DRC=0 / parity=0 — such as
RF balun signals landed on NC pins, regulator EN vs MODE pins swapped, adjustable
supervisors wired without SENSE dividers or under-driven MR pins, shorted/missing
decoupling/feedback pins, or shared DSA latch-enable collisions.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import datasheets as datasheets_mod
from . import pin_map as pin_map_mod
from .pcbfile import Board, _child

# Built-in verified datasheet pin contracts, keyed by compiled MPN regex.
# Custom contracts passed via `edaloop.yaml` under `pin_contracts:` merge on top.
BUILTIN_CONTRACTS: list[tuple[str, dict[str, Any]]] = [
    (
        r"TCM1-63AX",
        {
            "name": "Mini-Circuits TCM1-63AX+ 1:1 RF Balun",
            "expected_pads": 6,
            "roles": {
                "rf_pri": ["3"],
                "pri_gnd": ["2"],
                "rf_sec": ["4", "6"],
                "nc": ["1", "5"],
            },
            "rf_ports": ["3", "4", "6"],
        },
    ),
    (
        r"TPS6281[0-3]",
        {
            "name": "TI TPS6281x-Q1 RWY-9 Buck Converter",
            "expected_pads": 9,
            "roles": {
                "mode": ["1"],
                "vin": ["2"],
                "sw": ["3"],
                "gnd": ["4", "9"],
                "fb": ["5"],
                "en": ["8"],
            },
            "en_must_not_land_on": ["mode"],
            "fb_must_not_short_vout": True,
        },
    ),
    (
        r"TPS389001",
        {
            "name": "TI TPS389001 Adjustable Voltage Supervisor",
            "expected_pads": 6,
            "roles": {
                "sense": ["1"],
                "gnd": ["2"],
                "mr": ["3"],
                "vdd": ["4"],
                "ct": ["5"],
                "reset": ["6"],
            },
            "vitp_v": 1.157,
            "mr_vih_ratio": 0.7,
        },
    ),
    (
        r"TPS25947",
        {
            "name": "TI TPS25947 eFuse",
            "roles": {
                "ilm": ["ILIM", "ILM"],
            },
            "no_i2c_pin": True,
            "ilm_requires_resistor": True,
            # SLVSFC9C Table 5-1 and 6.5: EN/UVLO is pin 1 (RPW), 6.5 V abs max, UVLO rising 1.183/1.20/1.223 V.
            "dividers": [{"pin": "1", "threshold_v": [1.183, 1.20, 1.223], "abs_max_v": 6.5, "name": "EN/UVLO rising"}],
        },
    ),
    (
        r"DP83867\w*RGZ",
        {
            # SNLS484J Table 5-1 (VQFN-48): VDDA2P5 3/9, VDD1P0 6/24/31/42, VDDIO 19/30/41, VDDA1P8 13/48, RBIAS 12, EP 49.
            "name": "TI DP83867 Gigabit PHY (RGZ VQFN-48)",
            "expected_pads": 49,
            "ep_pad": "49",
            "roles": {
                "gnd": ["49"],
                "supply": ["3", "9", "6", "24", "31", "42", "19", "30", "41"],
                "must_float": ["13", "48"],
            },
            "decoupling": {"per_pin_uf": [1.0, 0.1], "max_mm": 5.0},   # "each pin requires a 1uF and 0.1uF"; 5 mm ASSUMED
            "pin_resistors": {
                "12": {"to": "GND", "ohm": 11000, "tol": 0.01, "what": "RBIAS resistor"},
                "17": {"to": "SUPPLY", "ohm": 2200, "tol": 0.05, "what": "MDIO pull-up", "severity": "warning"},
            },
            # Table 7-5 ratios of VDDIO; note 1: RX_CTRL (pin 38) must be mode 3 or 4. 9 kOhm +-25 % internal pull-down.
            "straps": {"38": {"allowed_modes": [3, 4], "internal_pulldown_ohm": [6750, 11250],
                              "windows": {1: [0.0, 0.098], 2: [0.140, 0.191], 3: [0.225, 0.284], 4: [0.694, 0.888]}}},
        },
    ),
    (
        r"TPS7A53\d*RPS",
        {
            # SBVS297B pin functions (RPS): IN 1/2, EN 3, NR/SS 4, BIAS 5, GND 6/7/12, PG 8, FB 9, OUT 10/11.
            "name": "TI TPS7A53 3A LDO (RPS)",
            "roles": {"in": ["1", "2"], "en": ["3"], "gnd": ["6", "7", "12"], "fb": ["9"], "out": ["10", "11"]},
            "min_cap_uf": {"pins": ["10", "11"], "uf": 47.0,
                           "why": "SBVS297B: a 47 uF or larger ceramic on OUT is required for stability"},
        },
    ),
    (
        r"TLV755\d+P?DBV",
        {
            # TLV755P SOT-23-5 (DBV): IN 1, GND 2, EN 3, NC 4, OUT 5.
            "name": "TI TLV755P 500mA LDO (DBV)",
            "expected_pads": 5,
            "roles": {"in": ["1"], "gnd": ["2"], "en": ["3"], "nc": ["4"], "out": ["5"]},
        },
    ),
    (
        r"TPS3808G01DBV",
        {
            # TPS3808 SOT-23-6 (DBV): RESET 1, GND 2, MR 3, CT 4 (may float), SENSE 5, VDD 6. G01: adjustable, 0.405 V.
            "name": "TI TPS3808G01 Adjustable Supervisor (DBV)",
            "expected_pads": 6,
            "roles": {"reset": ["1"], "gnd": ["2"], "mr": ["3"], "float_ok": ["4"], "sense": ["5"], "supply": ["6"]},
            # ASSUMED +-2 % around the 0.405 V nominal; check the datasheet's VIT limits before relying on the window.
            "dividers": [{"pin": "5", "threshold_v": [0.397, 0.405, 0.413], "name": "SENSE threshold",
                          "divider_required": False}],
        },
    ),
    (
        r"PE43711",
        {
            "name": "Peregrine PE43711 Serial/Parallel DSA",
            "unique_le_pin": "LE",
        },
    ),
    (
        r"QPL9547|TQP3M9037",
        {
            "name": "Qorvo 2x2mm DFN-8 LNA",
            "expected_pads": 9,
            "roles": {
                "rf_in": ["2"],
                "rf_out": ["7"],
                "gnd": ["9"],
                "nc": ["1", "3", "4", "5", "6", "8"],
            },
            "rf_ports": ["2", "7"],
        },
    ),
]

_GND_NET_RE = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|GROUND)(?:_.*)?$", re.I)
_EN_NET_RE = re.compile(r"(?:^EN$|_EN$|_EN_|VCCOEN|PWR_EN|RUN_)", re.I)
_VOUT_NET_RE = re.compile(r"^(?:VOUT|P\d+V\d+|V\d+P\d+|\+\d+(?:\.\d+)?V)", re.I)
_VOLT_IN_NET_RE = re.compile(r"(?:^|[_P])(\d+)[PV](\d+)", re.I)
_RF_SIGNAL_RE = re.compile(r"(?:^RF|^ANT|^LNA|^LPF|^MIX|^LO_|^IF_|^ADC_RF|TX_|RX_)", re.I)


def _is_real_net(net: str | None) -> bool:
    if not net:
        return False
    s = str(net).strip()
    return bool(s) and not s.startswith("unconnected-") and s.upper() != "NC"


def _net_voltage_hint(net: str | None) -> float | None:
    if not net:
        return None
    m = _VOLT_IN_NET_RE.search(net)
    if m:
        try:
            return float(f"{m.group(1)}.{m.group(2)}")
        except ValueError:
            return None
    m2 = re.match(r"^[+-]?(\d+(?:\.\d+)?)V", net, re.I)
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return None
    return None


def _match_contract(mpn: str, value: str, custom_contracts: dict | None = None) -> tuple[str, dict] | None:
    text = f"{mpn} {value}".strip()
    if custom_contracts:
        for pat, spec in custom_contracts.items():
            if re.search(str(pat), text, re.I):
                return str(spec.get("name") or pat), spec
    for pat, spec in BUILTIN_CONTRACTS:
        if re.search(pat, text, re.I):
            return str(spec.get("name") or pat), spec
    return None


def extract_board_components(board: Board, parts_meta: dict | None = None) -> tuple[dict[str, dict], dict[str, set[str]]]:
    """Extract {ref: {'mpn','value','footprint','pins': {pin: net}}} and {net: {ref.pin}} from a KiCad Board."""
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    comps: dict[str, dict] = {}
    by_net: dict[str, set[str]] = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        ref = ""
        value = ""
        mpn = ""
        for ch in fp:
            if not isinstance(ch, list) or not ch:
                continue
            if ch[0] == "property" and len(ch) >= 3:
                k, v = str(ch[1]), str(ch[2])
                if k == "Reference":
                    ref = v
                elif k == "Value":
                    value = v
                elif k.upper() in ("MPN", "PART_NUMBER", "PARTNUMBER", "MFG_PN"):
                    mpn = v
            elif ch[0] == "fp_text" and len(ch) >= 3:
                if ch[1] == "reference" and not ref:
                    ref = str(ch[2])
                elif ch[1] == "value" and not value:
                    value = str(ch[2])
        if not ref:
            continue
        meta = (parts_meta or {}).get(ref) or {}
        mpn = mpn or str(meta.get("mpn") or "")
        value = value or str(meta.get("value") or "")
        pins: dict[str, str] = {}
        for ch in fp:
            if isinstance(ch, list) and ch and ch[0] == "pad" and len(ch) >= 2:
                pnum = str(ch[1])
                net_node = _child(ch, "net")
                net_name = ""
                if net_node:
                    raw_n = str(net_node[-1])
                    net_name = str(numbered.get(raw_n, raw_n))
                pins.setdefault(pnum, net_name)
                if net_name:
                    by_net.setdefault(net_name, set()).add(f"{ref}.{pnum}")
        comps[ref] = {"mpn": mpn, "value": value, "footprint": str(fp[1]) if len(fp) > 1 else "", "pins": pins}
    return comps, by_net


def extract_desc_components(desc: dict) -> tuple[dict[str, dict], dict[str, set[str]]]:
    """Extract components and net membership directly from a board description dict."""
    parts = desc.get("parts") or {}
    nets = desc.get("nets") or {}
    comps: dict[str, dict] = {
        ref: {"mpn": str((info or {}).get("mpn") or ""), "value": str((info or {}).get("value") or ""), "footprint": "", "pins": {}}
        for ref, info in parts.items()
    }
    by_net: dict[str, set[str]] = {}
    for net, members in nets.items():
        for mem in members or []:
            s = str(mem)
            by_net.setdefault(str(net), set()).add(s)
            ref, dot, pin = s.partition(".")
            if ref and dot and pin:
                comps.setdefault(ref, {"mpn": "", "value": "", "footprint": "", "pins": {}})["pins"][pin] = str(net)
    return comps, by_net


def parse_ibis_pins(ibis_path: Path) -> dict:
    """Extract pin roles (`nc`, `power`, `gnd`) and `[Diff Pin]` pairs from an IBIS model file."""
    text = Path(ibis_path).read_text(errors="replace")
    roles: dict[str, list[str]] = {"nc": [], "power": [], "gnd": []}
    diff_pairs: list[tuple[str, str]] = []
    comp_name = Path(ibis_path).stem
    section = ""
    for raw in text.splitlines():
        line = raw.split("|", 1)[0].strip()
        if not line:
            continue
        m_sec = re.match(r"^\[([^\]]+)\]\s*(.*)$", line)
        if m_sec:
            section = m_sec.group(1).strip().lower()
            if section == "component" and m_sec.group(2).strip():
                comp_name = m_sec.group(2).strip()
            continue
        parts = line.split()
        if section == "pin" and len(parts) >= 3:
            pnum, model = parts[0], parts[2].upper()
            if model == "NC":
                roles["nc"].append(pnum)
            elif model == "POWER":
                roles["power"].append(pnum)
            elif model == "GND":
                roles["gnd"].append(pnum)
        elif section == "diff pin" and len(parts) >= 2:
            diff_pairs.append((parts[0], parts[1]))
    return {"name": comp_name, "roles": roles, "diff_pairs": diff_pairs}


def extract_symbol_pin_types(sym_paths: list[Path]) -> dict[str, dict[str, str]]:
    """Parse KiCad `.kicad_sym` files and return `{symbol_name: {pin_number: electrical_type}}`."""
    if not sym_paths:
        return {}
    from .scripts.kicad_pcb import sexp as _sexp

    out: dict[str, dict[str, str]] = {}
    for sp in sym_paths:
        p = Path(sp)
        if not p.is_file():
            continue
        try:
            tree = _sexp(p.read_text(errors="replace"))[0]
        except (OSError, ValueError, IndexError):
            continue

        for top_sym in (c for c in tree if isinstance(c, list) and c and c[0] == "symbol"):
            top_name = str(top_sym[1]) if len(top_sym) > 1 else ""
            pmap = out.setdefault(top_name, {})
            for item in top_sym:
                if not isinstance(item, list) or not item:
                    continue
                if item[0] == "pin" and len(item) > 1:
                    etype = str(item[1])
                    num = next((str(s[1]) for s in item if isinstance(s, list) and len(s) >= 2 and s[0] == "number"), "")
                    if num:
                        pmap[num] = etype
                elif item[0] == "symbol":
                    for sub in item:
                        if isinstance(sub, list) and sub and sub[0] == "pin" and len(sub) > 1:
                            etype = str(sub[1])
                            num = next((str(s[1]) for s in sub if isinstance(s, list) and len(s) >= 2 and s[0] == "number"), "")
                            if num:
                                pmap[num] = etype
    return out


def audit_pin_contracts(
    board: Board | None = None,
    chains: list | None = None,
    parts_meta: dict | None = None,
    custom_contracts: dict | None = None,
    desc: dict | None = None,
    sym_paths: list[Path] | None = None,
    ibis_paths: list[Path] | dict[str, Path] | None = None,
    pin_maps: dict[str, dict[str, list[str]]] | None = None,
    datasheet_specs: dict[str, datasheets_mod.DatasheetSpec] | None = None,
    rails: dict | None = None,
    divider_windows: dict | None = None,
    extra_dividers: list[dict] | None = None,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit components and RF chains against datasheets / user pin contracts.

    Returns (metrics_dict, findings_list) where findings are (id, message, severity).
    """
    if desc is not None and board is None:
        comps, by_net = extract_desc_components(desc)
    elif board is not None:
        comps, by_net = extract_board_components(board, parts_meta=parts_meta)
    else:
        raise ValueError("either board or desc is required")

    auto_maps = pin_map_mod.extract_pin_maps(board.path) if board is not None else {}
    effective_maps = pin_map_mod.merge_pin_maps(auto_maps, pin_maps)

    findings: list[tuple[str, str, str]] = []
    matched: dict[str, str] = {}
    dsa_le_nets: dict[str, list[str]] = {}
    provenance_used: dict[str, dict[str, str]] = {}

    # Merge DatasheetSpec and IBIS contracts before applying user overrides.
    merged_custom: dict[str, dict] = {}
    for mpn, dspec in (datasheet_specs or {}).items():
        merged_custom[re.escape(mpn)] = datasheets_mod.to_pin_contract(dspec)
    if custom_contracts:
        merged_custom.update(custom_contracts)
    if isinstance(ibis_paths, dict):
        for pat, ip in ibis_paths.items():
            merged_custom.setdefault(str(pat), parse_ibis_pins(Path(ip)))
    elif isinstance(ibis_paths, (list, tuple)):
        for ip in ibis_paths:
            parsed = parse_ibis_pins(Path(ip))
            merged_custom.setdefault(re.escape(parsed["name"]), parsed)

    sym_types = extract_symbol_pin_types(list(sym_paths or ()))
    driver_nets: dict[str, list[str]] = {}

    for ref, info in sorted(comps.items()):
        pins = info["pins"]
        m = _match_contract(info["mpn"], info["value"], custom_contracts=merged_custom)
        if not m:
            continue
        cname, spec = m
        matched[ref] = cname
        if spec.get("provenance"):
            provenance_used[ref] = dict(spec["provenance"])
        roles = spec.get("roles") or {}

        exp = spec.get("expected_pads")
        numbered = [k for k in pins if k]   # unnumbered pads are paste or mask apertures, not pins
        if exp and len(numbered) > 0 and len(numbered) != int(exp):
            # Ignore placeholder 2-pad/generic stand-ins only if user explicitly overrode; otherwise flag mismatch.
            findings.append((
                f"pin_contracts:pad_count:{ref}",
                f"{ref} ({cname}) has {len(numbered)} numbered pad(s), expected {exp} per datasheet package contract",
                "error",
            ))

        def _pads_for(pin_id: str, _ref: str = ref) -> list[str]:
            return pin_map_mod.resolve_pin_to_pad(_ref, str(pin_id), effective_maps)

        # 1. NC pins must never carry a connected signal/power/ground net
        for p in roles.get("nc") or []:
            for pp in _pads_for(str(p)):
                net = pins.get(pp)
                if _is_real_net(net):
                    findings.append((
                        f"pin_contracts:nc_wired:{ref}.{pp}",
                        f"{ref}.{pp} ({cname}) is a No-Connect pin wired to net '{net}'",
                        "error",
                    ))

        # 2. Primary GND / ground pins must connect to a ground net (or never carry RF signal)
        for role_name in ("gnd", "pri_gnd"):
            for p in roles.get(role_name) or []:
                for pp in _pads_for(str(p)):
                    if pp not in pins:
                        continue
                    net = pins.get(pp, "")
                    if not _is_real_net(net):
                        findings.append((
                            f"pin_contracts:role_mismatch:{ref}.{pp}",
                            f"{ref}.{pp} ({cname}) {role_name} pin is floating/unconnected",
                            "error",
                        ))
                    elif role_name == "pri_gnd" and _RF_SIGNAL_RE.search(net) and not _GND_NET_RE.search(net):
                        findings.append((
                            f"pin_contracts:role_mismatch:{ref}.{pp}",
                            f"{ref}.{pp} ({cname}) {role_name} return pin is wired to RF net '{net}' instead of ground",
                        "error",
                    ))

        # 3. Regulator EN vs MODE pin swap check & FB direct-short check
        if spec.get("en_must_not_land_on"):
            for bad_role in spec["en_must_not_land_on"]:
                for p in roles.get(bad_role) or []:
                    net = pins.get(str(p), "")
                    if net and _EN_NET_RE.search(net):
                        en_pins = ", ".join(str(x) for x in roles.get("en") or [])
                        findings.append((
                            f"pin_contracts:role_mismatch:{ref}.{p}",
                            f"{ref}.{p} ({cname}) {bad_role.upper()} pin is wired to enable net '{net}' "
                            f"(enable belongs on pin(s) {en_pins})",
                            "error",
                        ))
        if spec.get("fb_must_not_short_vout"):
            sw_nets = {pins.get(str(sp), "") for sp in roles.get("sw") or []}
            for p in roles.get("fb") or []:
                fb_net = pins.get(str(p), "")
                if _is_real_net(fb_net) and (_VOUT_NET_RE.search(fb_net) or fb_net in sw_nets):
                    findings.append((
                        f"pin_contracts:role_mismatch:{ref}.{p}",
                        f"{ref}.{p} ({cname}) FB pin is tied directly to output/switch net '{fb_net}' without a resistor divider",
                        "error",
                    ))

        # 4. Supervisor threshold / MR logic-level check
        vitp = spec.get("vitp_v")
        if vitp is not None:
            for p in roles.get("sense") or []:
                snet = pins.get(str(p), "")
                sv = _net_voltage_hint(snet)
                if sv is not None and sv < float(vitp) - 0.001:
                    findings.append((
                        f"pin_contracts:role_mismatch:{ref}.{p}",
                        f"{ref}.{p} ({cname}) SENSE tied directly to {sv:.2f} V rail '{snet}', below VITP={vitp:.3f} V "
                        f"(reset will never release)",
                        "error",
                    ))
            ratio = float(spec.get("mr_vih_ratio", 0.7))
            vdd_vals = [_net_voltage_hint(pins.get(str(vp), "")) for vp in roles.get("vdd") or []]
            vdd_v = next((v for v in vdd_vals if v is not None), None)
            for p in roles.get("mr") or []:
                mnet = pins.get(str(p), "")
                mv = _net_voltage_hint(mnet)
                if vdd_v and mv is not None and mv < vdd_v * ratio - 0.05:
                    findings.append((
                        f"pin_contracts:role_mismatch:{ref}.{p}",
                        f"{ref}.{p} ({cname}) MR driven from '{mnet}' (~{mv:.2f} V) below VIH={vdd_v * ratio:.2f} V (for VDD={vdd_v:.2f} V)",
                        "error",
                    ))

        # 5. eFuse no I2C pin + ILIM resistor check
        if spec.get("no_i2c_pin"):
            for pnum, net in pins.items():
                if net and "I2C" in net.upper():
                    findings.append((
                        f"pin_contracts:role_mismatch:{ref}.{pnum}",
                        f"{ref}.{pnum} ({cname}) has no I2C interface but is wired to '{net}'",
                        "error",
                    ))
        if spec.get("ilm_requires_resistor"):
            for p in roles.get("ilm") or []:
                if str(p) in pins:
                    inet = pins[str(p)]
                    if not _is_real_net(inet) or _GND_NET_RE.search(inet):
                        findings.append((
                            f"pin_contracts:role_mismatch:{ref}.{p}",
                            f"{ref}.{p} ({cname}) ILIM pin must connect via current-limit resistor, not '{inet or 'NC'}'",
                            "error",
                        ))

        # 6. DSA unique LE per device
        le_pin = spec.get("unique_le_pin")
        if le_pin:
            for pnum, net in pins.items():
                if (str(pnum) == str(le_pin) or "LE" in str(net).upper()) and _is_real_net(net):
                    dsa_le_nets.setdefault(net, []).append(f"{ref}.{pnum}")
                    break

        # 7. Passive/active RF port sanity on contracted RF two-port devices
        if spec.get("rf_ports"):
            for rp in spec["rf_ports"]:
                rnet = pins.get(str(rp), "")
                is_sec = str(rp) in [str(x) for x in (roles.get("rf_sec") or [])]
                if str(rp) in pins and not _is_real_net(rnet):
                    if is_sec or any(_is_real_net(pins.get(str(op), "")) for op in spec["rf_ports"]):
                        findings.append((
                            f"pin_contracts:chain_continuity:{ref}.{rp}",
                            f"{ref}.{rp} ({cname}) RF port is floating/unconnected",
                            "error",
                        ))
                elif str(rp) in pins and _GND_NET_RE.search(rnet) and not is_sec:
                    findings.append((
                        f"pin_contracts:chain_continuity:{ref}.{rp}",
                        f"{ref}.{rp} ({cname}) required RF signal port is shorted to ground '{rnet}'",
                        "error",
                    ))

    # 7b. Neighbourhood rules: exposed pad, supply decoupling, required resistors, straps, output caps, dividers.
    from . import contract_rules
    pads_by_name = {p["name"]: p for p in board.all_pads()} if board is not None else {}
    caps_rs = contract_rules.passives(comps)
    divider_rows: list[dict] = []
    for ref, cname in sorted(matched.items()):
        spec = _match_contract(comps[ref]["mpn"], comps[ref]["value"], custom_contracts=merged_custom)[1]
        findings.extend(contract_rules.check_component(ref, cname, spec, comps, pads_by_name, caps_rs))
        d_find, d_rows = contract_rules.check_dividers(ref, cname, spec, comps, caps_rs, rails=rails, windows=divider_windows)
        findings.extend(d_find)
        divider_rows.extend(d_rows)
    # Dividers named in edaloop.yaml for parts with no built-in contract (or to add one a contract lacks).
    for d in extra_dividers or ():
        ref = str(d.get("ref", ""))
        if ref not in comps:
            findings.append((f"pin_contracts:divider:{ref}:missing_part",
                             f"pin_contracts: dividers names {ref or '(no ref)'}, which isn't on the board", "error"))
            continue
        d_find, d_rows = contract_rules.check_dividers(ref, comps[ref]["value"] or ref, {"dividers": [d]}, comps, caps_rs,
                                                       rails=rails, windows=divider_windows)
        findings.extend(d_find)
        divider_rows.extend(d_rows)

    for net, refs in sorted(dsa_le_nets.items()):
        if len(refs) > 1:
            findings.append((
                f"pin_contracts:shared_le:{net}",
                f"Multiple DSAs ({', '.join(refs)}) share latch-enable net '{net}'",
                "error",
            ))

    # 8. Chain endpoint continuity against actual pads and NC pins
    for row in chains or []:
        net, (ra, pa), (rb, pb) = row[0], row[1], row[2]
        for ref, pin in ((ra, pa), (rb, pb)):
            pad_key = f"{ref}.{pin}"
            if ref not in comps:
                findings.append((
                    f"pin_contracts:chain_continuity:{net}:{pad_key}",
                    f"RF chain net '{net}' endpoint {pad_key} references missing component {ref}",
                    "error",
                ))
                continue
            actual_net = comps[ref]["pins"].get(str(pin))
            if actual_net is None:
                findings.append((
                    f"pin_contracts:chain_continuity:{net}:{pad_key}",
                    f"RF chain net '{net}' endpoint {pad_key} has no such pad on {ref}",
                    "error",
                ))
            elif actual_net != net:
                findings.append((
                    f"pin_contracts:chain_continuity:{net}:{pad_key}",
                    f"RF chain net '{net}' expects pad {pad_key}, but schematic/PCB netlist connects it to '{actual_net or 'unconnected'}'",
                    "error",
                ))

    # 9. Automated symbol pin-type rules (KiCad `.kicad_sym` no_connect, power_in, multi-output driver collision)
    if sym_types:
        for ref, info in sorted(comps.items()):
            cand_keys = [info["value"], info["mpn"], ref]
            pmap = None
            for k in cand_keys:
                if not k:
                    continue
                if k in sym_types:
                    pmap = sym_types[k]
                    break
                hit = next((v for sname, v in sym_types.items() if sname.endswith(f"_{k}") or sname == f"{ref}_{k}"), None)
                if hit:
                    pmap = hit
                    break
            if not pmap:
                continue
            for pnum, etype in sorted(pmap.items()):
                for phys_pin in pin_map_mod.resolve_pin_to_pad(ref, str(pnum), effective_maps):
                    net = info["pins"].get(phys_pin, "")
                    if etype == "no_connect" and _is_real_net(net):
                        findings.append((
                            f"pin_contracts:nc_wired:{ref}.{phys_pin}",
                            f"{ref}.{phys_pin} is marked no_connect in schematic symbol but wired to '{net}'",
                            "error",
                        ))
                    elif etype == "power_in" and phys_pin in info["pins"] and not _is_real_net(net):
                        findings.append((
                            f"pin_contracts:unpowered_pin:{ref}.{phys_pin}",
                            f"{ref}.{phys_pin} power_in pin is floating/unconnected",
                            "error",
                        ))
                    elif etype in ("output", "power_out") and _is_real_net(net):
                        driver_nets.setdefault(net, []).append(f"{ref}.{phys_pin} ({etype})")

        for net, drivers in sorted(driver_nets.items()):
            if len(drivers) > 1:
                findings.append((
                    f"pin_contracts:driver_collision:{net}",
                    f"Net '{net}' has multiple driven output pins tied together: {', '.join(drivers)}",
                    "error",
                ))

    metrics = {
        "components_checked": len(comps),
        "contracts_matched": matched,
        "provenance": provenance_used,
        "chains_checked": len(chains or []),
        "dividers": divider_rows,
        "error_count": sum(1 for _, _, sev in findings if sev == "error"),
    }
    return metrics, findings
