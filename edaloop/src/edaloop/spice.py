"""SPICE benches built from the real schematic, with every model accounted for.

The netlist comes from KiCad, so a bench can't drift from the design. Each part
must resolve to a model, and each model records where it came from. A part with
no model fails the bench, since silently dropping it would simulate some other
circuit. `open` is allowed, but it needs a stated reason, which appears in the
evidence.

circuitRF covers S-parameters and harmonic balance. This covers what it lacks:
DC bias, transient and noise.
"""
from __future__ import annotations

import fnmatch
import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import pcbfile, toolchain
from . import pin_map as pin_map_mod

LIBRARY = Path(__file__).parent / "spice_models"
_VALUE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(p|n|u|µ|m|k|K|M|R|G)?(\d*)\s*(F|H|Ω|ohm|Ohm)?\b", re.I)
_SPICE_SUFFIX = {"p": "p", "n": "n", "u": "u", "µ": "u", "m": "m", "k": "k", "K": "k", "M": "Meg", "G": "G", "R": ""}
_MEAS = re.compile(r"^\s*([a-z_][a-z0-9_]*)\s*=\s*([-+0-9.eE]+)", re.I | re.M)
_FAILED = re.compile(r"^\s*([a-z_][a-z0-9_]*)\s*=?\s*failed", re.I | re.M)
ROUND_TRIP_ZERO_OHM = 1e-3      # a 0R link stays a real element so that its nets stay distinct
DEFAULT_GROUND_ALIASES = frozenset({"GND", "GROUND", "0", "AGND", "PGND", "DGND", "GND_RF", "RF_GND", "SGND"})


class BenchError(Exception):
    pass


@dataclass
class Part:
    ref: str
    value: str
    mpn: str
    pins: dict[str, str]      # pin number -> net


def read_netlist(schematic: Path, out: Path) -> list[Part]:
    """The design as KiCad exports it, so that a bench can't disagree with the schematic."""
    cli = toolchain.paths()["kicad_cli"]
    r = toolchain.run([cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", out, schematic], timeout=300)
    if r.returncode != 0 or not out.exists():
        raise BenchError(f"netlist export failed: {r.stderr.strip()[-300:]}")
    root = ET.parse(out).getroot()
    parts: dict[str, Part] = {}
    for comp in root.find("components"):
        fields = {f.get("name"): (f.text or "") for f in (comp.find("fields") if comp.find("fields") is not None else [])}
        mpn = fields.get("MPN") or fields.get("Partnumber") or fields.get("Manufacturer Part Number") or comp.findtext("value") or ""
        parts[comp.get("ref")] = Part(comp.get("ref"), comp.findtext("value") or "", mpn, {})
    for net in root.find("nets"):
        name = net.get("name").lstrip("/")
        for node in net:
            parts[node.get("ref")].pins[node.get("pin")] = name
    return list(parts.values())


def parse_value(text: str) -> str | None:
    """A KiCad value as a SPICE number: 100nF to 100n, 1k0 to 1.0k, 4R7 to 4.7, 0R to 0."""
    m = _VALUE.match(text)
    if not m:
        return None
    whole, prefix, frac = m.group(1), m.group(2), m.group(3)
    number = f"{whole}.{frac}" if frac else whole
    if prefix is None:
        return number
    key = prefix if prefix in _SPICE_SUFFIX else prefix.lower() if prefix.lower() in _SPICE_SUFFIX else "R"
    return number + _SPICE_SUFFIX[key]


def load_registry(extra: Path | None = None) -> dict:
    """Vendor and behavioural models, by part number. A project's own entries win."""
    registry = yaml.safe_load((LIBRARY / "index.yaml").read_text())["models"]
    for entry in registry.values():
        entry["file"] = str(LIBRARY / Path(entry["file"]).expanduser())   # an absolute path stays as it is
    if extra and extra.exists():
        for mpn, entry in (yaml.safe_load(extra.read_text()) or {}).get("models", {}).items():
            entry["file"] = str(extra.parent / entry["file"])
            registry[mpn] = entry
    return registry


def _node(net: str, ground_nets: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None) -> str:
    aliases = DEFAULT_GROUND_ALIASES if ground_nets is None else {str(g).upper() for g in ground_nets}
    return "0" if net.upper() in aliases else re.sub(r"[^A-Za-z0-9_]", "_", net)


def _format_options(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, dict):
        out = []
        for k, v in raw.items():
            if v is True:
                out.append(str(k))
            elif v not in (False, None):
                out.append(f"{k}={v}")
        return out
    return [str(x) for x in raw]


def _has_noise(lines: list[str]) -> bool:
    return any(re.match(r"^\s*\.?noise\b", ln, re.I) for ln in lines)


def extract_schematic_groups(schematic: Path) -> dict[str, set[str]]:
    """Parse KiCad `.kicad_sch` `(group "name" (members ...))` declarations -> refdes sets."""
    p = Path(schematic)
    if not p.exists():
        return {}
    root = pcbfile.parse_sexpr(p.read_text(errors="replace"))
    if not isinstance(root, list):
        return {}
    uuid_to_ref: dict[str, str] = {}
    for sym in pcbfile._children(root, "symbol"):
        uid = pcbfile._val(sym, "uuid", "")
        ref = ""
        for pr in pcbfile._children(sym, "property"):
            if len(pr) >= 3 and pr[1] == "Reference":
                ref = str(pr[2])
                break
        if uid and ref:
            uuid_to_ref[str(uid)] = ref
    groups: dict[str, set[str]] = {}
    for grp in pcbfile._children(root, "group"):
        if len(grp) < 2:
            continue
        gname = str(grp[1])
        mnode = pcbfile._child(grp, "members") or []
        refs = {uuid_to_ref[str(m)] for m in mnode[1:] if str(m) in uuid_to_ref}
        if refs:
            groups[gname] = refs
    return groups


def filter_parts_for_view(
    parts: list[Part],
    *,
    bench: dict | None = None,
    schematic_groups: dict[str, set[str]] | None = None,
    variant: str | None = None,
    variant_defs: dict | None = None,
) -> tuple[list[Part], list[dict[str, str]]]:
    """Select active SPICE view parts (by schematic `groups:`) and auto-exclude DNP/mechanicals with logs."""
    from .jobset import resolve_variant_parts

    exclusions: list[dict[str, str]] = []
    wanted_groups = [str(g) for g in ((bench or {}).get("groups") or ())]
    allowed_refs: set[str] | None = None
    if wanted_groups and schematic_groups:
        allowed_refs = set()
        for g in wanted_groups:
            allowed_refs |= schematic_groups.get(g, set())
        allowed_refs |= {str(r) for r in ((bench or {}).get("include_refs") or ())}

    var_by_ref: dict[str, dict] = {}
    if variant and variant_defs:
        raw = [{"ref": p.ref, "value": p.value, "mpn": p.mpn} for p in parts]
        for vp in resolve_variant_parts(raw, variant, variant_defs):
            var_by_ref[vp["ref"]] = vp

    kept: list[Part] = []
    for part in parts:
        vmeta = var_by_ref.get(part.ref, {})
        if vmeta.get("dnp"):
            exclusions.append({"ref": part.ref, "reason": f"DNP in variant '{variant}'"})
            continue
        if re.match(r"^(?:FID|MH|H|TP)\d*$", part.ref, re.I) or "FIDUCIAL" in part.value.upper():
            exclusions.append({"ref": part.ref, "reason": "non-electrical fiducial/mounting/testpoint"})
            continue
        if allowed_refs is not None and part.ref not in allowed_refs:
            exclusions.append({"ref": part.ref, "reason": f"outside simulation group view {wanted_groups}"})
            continue
        if vmeta and (vmeta.get("value") != part.value or vmeta.get("mpn") != part.mpn):
            kept.append(Part(part.ref, str(vmeta.get("value", part.value)), str(vmeta.get("mpn", part.mpn)), dict(part.pins)))
        else:
            kept.append(part)
    return kept, exclusions


def simulation_coverage(all_groups: dict[str, set[str]], benches: list[dict]) -> dict:
    """Measure what fraction of schematic component groups are exercised by declared SPICE benches."""
    covered = set()
    for b in benches:
        for g in b.get("groups") or ():
            if g in all_groups:
                covered.add(str(g))
    all_names = sorted(all_groups)
    uncovered = [g for g in all_names if g not in covered]
    pct = round(100.0 * len(covered) / len(all_names), 1) if all_names else 100.0
    return {"total_groups": len(all_names), "covered_groups": sorted(covered), "uncovered_groups": uncovered, "coverage_pct": pct}


def bench_template(kind: str, **params) -> dict:
    """Build a ready-to-run bench dict tailored to ngspice-47 features (`noise`, `pss`, or `sequencer`)."""
    name = str(params.get("name") or kind)
    if kind == "noise":
        out_node = str(params.get("output", "out"))
        src = str(params.get("source", "Vin"))
        sweep = str(params.get("sweep", "dec 10 1Meg 100Meg"))
        inline = list(params.get("inline_models") or [])
        table = params.get("table")
        if table:
            pts = " ".join(f"({x:g},{y:g})" for x, y in table["points"])
            inline.append(f"{table.get('name', 'Etable')} {table['out']} 0 TABLE {{V({table['ctrl']})}} = {pts}")
        return {
            "name": name,
            "klu": False,
            "inline_models": inline,
            "stimulus": list(params.get("stimulus") or []),
            "analysis": [],
            "measure": [
                ".control",
                f"noise v({out_node}) {src} {sweep}",
                "setplot noise2",
                "let onoise_rms = onoise_total",
                "print onoise_rms",
                "quit",
                ".endc",
            ],
        }
    if kind == "pss":
        node = str(params.get("node", "out"))
        f0 = str(params.get("freq", "1Meg"))
        tstab = str(params.get("tstab", "1u"))
        points = int(params.get("points", 64))
        harmonics = int(params.get("harmonics", 10))
        sc_iter = int(params.get("sc_iter", 50))
        tstep = str(params.get("tstep", "10u"))
        return {
            "name": name,
            "save": [f"v({node})"],
            "stimulus": list(params.get("stimulus") or []),
            "analysis": [],
            "measure": [
                ".control",
                f"pss {f0} {tstab} {node} {points} {harmonics} {tstep} {sc_iter} uic",
                f"let vpp = vecmax(v({node})) - vecmin(v({node}))",
                "print vpp",
                "quit",
                ".endc",
            ],
        }
    if kind == "sequencer":
        tstep = str(params.get("tstep", "10u"))
        tstop = str(params.get("tstop", "10m"))
        rails = [str(r) for r in (params.get("rails") or ["rail1", "rail2"])]
        save = ["nointernals", *(f"v({r})" for r in rails)]
        return {
            "name": name,
            "klu": True,
            "save": save,
            "stimulus": list(params.get("stimulus") or []),
            "analysis": [f".tran {tstep} {tstop}"],
            "measure": list(params.get("measure") or []),
        }
    if kind == "xspice_noise":
        out_node = str(params.get("output", "out"))
        src = str(params.get("source", "Vin"))
        sweep = str(params.get("sweep", "dec 10 100 10Meg"))
        return {
            "name": name,
            "klu": False,
            "kicad_compat": True,
            "stimulus": list(params.get("stimulus") or []),
            "analysis": [f".noise v({out_node}) {src} {sweep}"],
            "measure": [".control", "setplot noise2", "print onoise_total", "quit", ".endc"],
        }
    if kind == "vdmos_switching":
        tstep = str(params.get("tstep", "5n"))
        tstop = str(params.get("tstop", "5u"))
        sw_node = str(params.get("sw_node", "sw"))
        return {
            "name": name,
            "klu": True,
            "kicad_compat": True,
            "save": [f"v({sw_node})"],
            "stimulus": list(params.get("stimulus") or []),
            "analysis": [f".tran {tstep} {tstop}"],
            "measure": [f".meas tran v_overshoot max v({sw_node})"],
        }
    raise BenchError(f"unknown bench template kind {kind!r}")


def resolve(part: Part, overrides: dict, registry: dict) -> dict:
    """The model for one part. Order: explicit override, registry by part number, then value."""
    rule = overrides.get(part.ref)
    if rule is None:
        rule = next((v for k, v in overrides.items() if fnmatch.fnmatch(part.value, k)), None)
    if rule is not None:
        kind = rule["kind"]
        if kind == "open":
            if not rule.get("reason"):
                raise BenchError(f"{part.ref}: an open model needs a reason")
            return {"kind": "open", "provenance": "excluded", "note": rule["reason"]}
        if kind == "value":
            return {"kind": "value", "value": str(rule["value"]), "provenance": "stated", "note": rule.get("reason", "")}
        if kind == "subckt":
            return {**rule, "provenance": rule.get("provenance", "project")}
        raise BenchError(f"{part.ref}: unknown model kind {kind}")
    if part.mpn in registry:
        return {"kind": "subckt", **registry[part.mpn]}
    if part.ref[0] in "RCL":
        value = parse_value(part.value)
        if value is not None:
            return {"kind": "value", "value": value, "provenance": "ideal, from schematic value", "note": ""}
    return {"kind": "missing", "provenance": "none", "note": ""}


def build_deck(
    title: str,
    parts: list[Part],
    models: dict[str, dict],
    bench: dict,
    *,
    spice_cfg: dict | None = None,
    pin_maps: dict[str, dict[str, list[str]]] | None = None,
    exclusions: list[dict[str, str]] | None = None,
) -> str:
    ground_nets = bench.get("ground_nets") if bench.get("ground_nets") is not None else (spice_cfg or {}).get("ground_nets")
    analysis_lines = [str(x) for x in bench.get("analysis", [])]
    measure_lines = [str(x) for x in bench.get("measure", [])]
    is_noise = _has_noise(analysis_lines + measure_lines)
    opts = ["noacct"]
    for tok in _format_options((spice_cfg or {}).get("options")) + _format_options(bench.get("options")):
        if is_noise and tok.lower() == "klu":
            continue
        if tok not in opts:
            opts.append(tok)
    want_klu = bench["klu"] if "klu" in bench else bool((spice_cfg or {}).get("klu", False))
    if want_klu and not is_noise and "klu" not in [o.lower() for o in opts]:
        opts.append("klu")
    lines = [f"* {title}", ".option " + " ".join(opts)]
    if bench.get("kicad_compat") or (spice_cfg or {}).get("kicad_compat"):
        lines.append("* ngspice-47 newcompat.ki: KiCad global/local ground compatibility")
        lines.append(".option ngbehavior=ki")
    for ex in exclusions or ():
        lines.append(f"* excluded {ex['ref']}: {ex['reason']}")
    save = bench.get("save") if bench.get("save") is not None else (spice_cfg or {}).get("save")
    if save:
        save_str = " ".join(str(x) for x in save) if isinstance(save, (list, tuple)) else str(save)
        lines.append(f".save {save_str}")
    includes = sorted({m["file"] for m in models.values() if m["kind"] == "subckt"})
    lines += [f'.include "{f}"' for f in includes]
    for raw in [*(spice_cfg or {}).get("inline_models", []), *bench.get("inline_models", []), *bench.get("subckts", [])]:
        lines.append(str(raw))
    for part in parts:
        model = models[part.ref]
        if model["kind"] == "open":
            lines.append(f"* {part.ref} excluded: {model['note']}")
        elif model["kind"] == "value":
            nodes = [_node(part.pins[k], ground_nets) for k in sorted(part.pins)]
            if len(nodes) != 2:
                raise BenchError(f"{part.ref}: a value model needs 2 connected pins, found {len(nodes)}")
            value = model["value"]
            if part.ref[0] == "R" and re.fullmatch(r"0(\.0*)?", value):
                value = str(ROUND_TRIP_ZERO_OHM)
            lines.append(f"{part.ref[0]}{part.ref} {nodes[0]} {nodes[1]} {value}")
        else:
            order = model["pins"]            # the model's pin order, as design pin names
            resolved_nodes = []
            missing = []
            for p in order:
                cands = [str(p), *pin_map_mod.resolve_pin_to_pad(part.ref, str(p), pin_maps)]
                hit = next((part.pins[c] for c in cands if c in part.pins), None)
                if hit is None:
                    missing.append(p)
                else:
                    resolved_nodes.append(_node(hit, ground_nets))
            if missing:
                raise BenchError(f"{part.ref}: pins {missing} of its model are not in the design")
            nodes = " ".join(resolved_nodes)
            if model.get("device"):
                lines.append(f"{model['device']}{part.ref} {nodes} {model['model']}")
            else:
                lines.append(f"X{part.ref} {nodes} {model['subckt']}")
    lines += [str(x) for x in bench.get("stimulus", [])]
    lines += analysis_lines
    lines += measure_lines
    lines.append(".end")
    return "\n".join(lines) + "\n"


def run_deck(deck: str, workdir: Path, name: str, timeout: int = 300) -> dict:
    """Run ngspice in batch mode. Returns measurements, or raises if it can't be trusted."""
    workdir.mkdir(parents=True, exist_ok=True)
    cir = workdir / f"{name}.cir"
    log = workdir / f"{name}.log"
    cir.write_text(deck)
    r = toolchain.run([toolchain.paths()["ngspice"], "-b", "-o", log, cir], cwd=workdir, timeout=timeout)
    text = log.read_text(errors="replace") if log.exists() else ""
    fatal = [ln for ln in text.splitlines() if re.search(r"^\s*(error|.*fatal|.*singular matrix|.*no convergence|.*timestep too small)", ln, re.I)]
    if r.returncode != 0 or fatal:
        raise BenchError(f"ngspice failed (exit {r.returncode}): {' | '.join(fatal[:3]) or r.stderr.strip()[-200:]}")
    values = {m.group(1).lower(): float(m.group(2)) for m in _MEAS.finditer(text)
              if re.fullmatch(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", m.group(2))}
    failed = [m.group(1).lower() for m in _FAILED.finditer(text)]
    return {"values": values, "failed": failed, "log": str(log), "deck_sha256": hashlib.sha256(deck.encode()).hexdigest()}
